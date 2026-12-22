"""Tests for explicit-algorithm v2 approval and runtime-credential mint envelopes.

Covers:
- Frozen v1 byte and digest preservation for ApprovalAttestation and RuntimeCredentialPrincipalProof
- Explicit-algorithm v2 Ed25519 and offline-verifiable WebAuthn ES256 envelopes
- Strict algorithm matching (no downgrade or cross-algorithm substitution)
- End-to-end governed proposal approval with offline WebAuthn ES256 + cold ledger replay
- End-to-end runtime credential mint/rotate with v1, v2 Ed25519, v2 WebAuthn ES256, and
  cross-envelope replay resistance
"""

from __future__ import annotations

import hashlib
import json
import secrets
import struct
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
from pydantic import ValidationError

from cruxible_client.authoring.signing import (
    LocalEd25519ApprovalSigner,
    sign_runtime_credential_mint,
    sign_runtime_credential_mint_v2,
)
from cruxible_client.contracts.attestations import (
    ApprovalAttestation,
    ApprovalAttestationV2,
    ApprovalStatement,
    approval_digest,
    approval_statement_bytes,
    parse_approval_attestation,
    webauthn_approval_challenge,
)
from cruxible_client.contracts.canonical import canonical_bytes
from cruxible_client.contracts.documents import (
    DocumentAuthority,
    DocumentLifecycle,
    DocumentShell,
)
from cruxible_client.contracts.errors import ApprovalIntegrityError
from cruxible_client.contracts.runtime_credentials import (
    RuntimeCredentialMintStatement,
    RuntimeCredentialPrincipalProof,
    RuntimeCredentialPrincipalProofV2,
    parse_runtime_credential_proof,
    runtime_credential_mint_statement_bytes,
    verify_runtime_credential_proof,
    webauthn_runtime_credential_challenge,
)
from cruxible_client.contracts.temporal import format_datetime, utc_now
from cruxible_client.contracts.types import PrincipalRecord
from cruxible_client.contracts.webauthn import (
    WebAuthnAssertionEvidence,
    WebAuthnCredentialBinding,
    b64url_encode,
    p256_public_key_hex_from_public_key,
)
from cruxible_client.transport.http import CruxibleClient
from cruxible_core.governance.keys import generate_client_principal_key
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.runtime.permissions import PermissionMode, reset_permissions
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from cruxible_core.server.app import create_app
from cruxible_core.server.credentials import (
    get_runtime_credential_store,
    reset_runtime_credential_store,
)
from cruxible_core.server.registry import get_registry, reset_registry
from cruxible_core.service.authoring.documents import (
    service_propose_playbill_document,
    service_submit_playbill_approval,
)
from cruxible_core.service.proposals.review import service_prepare_playbill_approval
from cruxible_core.storage.cas import BodyAccessContext
from tests.test_governance._webauthn import sign_es256


def _make_p256_principal(
    principal_id: str,
    *,
    rp_id: str = "app.cruxible.ai",
    origin: str = "https://app.cruxible.ai",
    require_user_verification: bool = True,
) -> tuple[ec.EllipticCurvePrivateKey, PrincipalRecord]:
    private = ec.generate_private_key(ec.SECP256R1())
    pub_hex = p256_public_key_hex_from_public_key(private.public_key())
    binding = WebAuthnCredentialBinding(
        rp_id=rp_id,
        origin=origin,
        credential_id=b64url_encode(f"cred-{principal_id}".encode()),
        require_user_verification=require_user_verification,
    )
    record = PrincipalRecord(
        principal_id=principal_id,
        algorithm="webauthn-es256-v1",
        public_key=pub_hex,
        kind="ordinary",
        webauthn=binding,
    )
    return private, record


def _sign_webauthn_bytes(
    *,
    private_key: ec.EllipticCurvePrivateKey,
    principal: PrincipalRecord,
    statement_bytes: bytes,
    challenge: str,
    flags: int = 0x05,
    origin_override: str | None = None,
    rp_id_override: str | None = None,
    credential_id_override: str | None = None,
    legacy_high_s: bool = False,
) -> tuple[WebAuthnAssertionEvidence, str]:
    assert principal.webauthn is not None
    rp_id = rp_id_override or principal.webauthn.rp_id
    origin = origin_override or principal.webauthn.origin
    cred_id = credential_id_override or principal.webauthn.credential_id
    auth_data = (
        hashlib.sha256(rp_id.encode("ascii")).digest() + bytes([flags]) + struct.pack(">I", 1)
    )
    client_data_raw = json.dumps(
        {
            "type": "webauthn.get",
            "challenge": challenge,
            "origin": origin,
            "crossOrigin": False,
        },
        separators=(",", ":"),
    ).encode("utf-8")
    signed_data = auth_data + hashlib.sha256(client_data_raw).digest()
    der_sig = sign_es256(private_key, signed_data, legacy_high_s=legacy_high_s)
    return (
        WebAuthnAssertionEvidence(
            credential_id=cred_id,
            authenticator_data=b64url_encode(auth_data),
            client_data_json=b64url_encode(client_data_raw),
        ),
        b64url_encode(der_sig),
    )


def _sign_webauthn_approval(
    *,
    private_key: ec.EllipticCurvePrivateKey,
    principal: PrincipalRecord,
    statement: ApprovalStatement,
    flags: int = 0x05,
    origin_override: str | None = None,
    rp_id_override: str | None = None,
    legacy_high_s: bool = False,
) -> ApprovalAttestationV2:
    evidence, sig = _sign_webauthn_bytes(
        private_key=private_key,
        principal=principal,
        statement_bytes=approval_statement_bytes(statement),
        challenge=webauthn_approval_challenge(statement),
        flags=flags,
        origin_override=origin_override,
        rp_id_override=rp_id_override,
        legacy_high_s=legacy_high_s,
    )
    return ApprovalAttestationV2(
        signer_id=statement.signer_id,
        signing_semantic_root=statement.signing_semantic_root,
        payload_digest=statement.payload_digest,
        algorithm="webauthn-es256-v1",
        signature=sig,
        webauthn=evidence,
    )


def _sign_webauthn_mint_proof(
    *,
    private_key: ec.EllipticCurvePrivateKey,
    principal: PrincipalRecord,
    statement: RuntimeCredentialMintStatement,
    flags: int = 0x05,
    origin_override: str | None = None,
) -> RuntimeCredentialPrincipalProofV2:
    evidence, sig = _sign_webauthn_bytes(
        private_key=private_key,
        principal=principal,
        statement_bytes=runtime_credential_mint_statement_bytes(statement),
        challenge=webauthn_runtime_credential_challenge(statement),
        flags=flags,
        origin_override=origin_override,
    )
    return RuntimeCredentialPrincipalProofV2(
        statement=statement,
        algorithm="webauthn-es256-v1",
        signature=sig,
        webauthn=evidence,
    )


def test_frozen_v1_approval_and_mint_envelopes_preserve_exact_bytes_and_digests() -> None:
    key = Ed25519PrivateKey.generate()
    pub_hex = key.public_key().public_bytes_raw().hex()
    statement = ApprovalStatement(
        signer_id="alice",
        signing_semantic_root="sha256:" + "1" * 64,
        payload_digest="sha256:" + "2" * 64,
    )
    sig_hex = key.sign(approval_statement_bytes(statement)).hex()
    v1 = ApprovalAttestation(**statement.model_dump(mode="json"), sig=sig_hex)
    v1_json = json.loads(canonical_bytes(v1.model_dump(mode="json")))
    assert v1_json == {
        "payload_digest": "sha256:" + "2" * 64,
        "sig": sig_hex,
        "signer_id": "alice",
        "signing_semantic_root": "sha256:" + "1" * 64,
        "tag": "playbill-attest-v1",
    }
    assert parse_approval_attestation(v1_json) == v1

    v2 = ApprovalAttestationV2(
        signer_id="alice",
        signing_semantic_root="sha256:" + "1" * 64,
        payload_digest="sha256:" + "2" * 64,
        algorithm="ed25519-v1",
        signature=sig_hex,
    )
    v2_json = json.loads(canonical_bytes(v2.model_dump(mode="json")))
    assert "webauthn" not in v2_json
    assert v2_json["tag"] == "cruxible-attest-v2"
    assert v2_json["algorithm"] == "ed25519-v1"
    assert parse_approval_attestation(v2_json) == v2
    # V1 and V2 have distinct domain-separated ApprovalDigests.
    assert approval_digest(v1) != approval_digest(v2)

    # Frozen v1 RuntimeCredentialPrincipalProof stays byte-identical (no tag/algorithm fields).
    issued_at = format_datetime(utc_now())
    assert issued_at is not None
    mint_stmt = RuntimeCredentialMintStatement(
        instance_id="inst_1",
        principal_id="alice",
        permission_mode="governed_write",
        label="alice",
        issued_at=issued_at,
        nonce=secrets.token_hex(16),
    )
    mint_sig = key.sign(runtime_credential_mint_statement_bytes(mint_stmt)).hex()
    mint_v1 = RuntimeCredentialPrincipalProof(statement=mint_stmt, signature=mint_sig)
    assert set(mint_v1.model_dump(mode="json")) == {"statement", "signature"}
    assert parse_runtime_credential_proof(mint_v1.model_dump(mode="json")) == mint_v1
    assert verify_runtime_credential_proof(mint_v1, public_key=pub_hex)

    mint_v2 = RuntimeCredentialPrincipalProofV2(
        statement=mint_stmt,
        algorithm="ed25519-v1",
        signature=mint_sig,
    )
    assert parse_runtime_credential_proof(mint_v2.model_dump(mode="json")) == mint_v2
    assert verify_runtime_credential_proof(mint_v2, public_key=pub_hex)


def test_v2_envelope_model_validation_rejects_mismatched_fields() -> None:
    ed_sig = "ab" * 64
    _, passkey_principal = _make_p256_principal("bob")
    assert passkey_principal.webauthn is not None
    fake_evidence = WebAuthnAssertionEvidence(
        credential_id=passkey_principal.webauthn.credential_id,
        authenticator_data=b64url_encode(b"\x01" * 37),
        client_data_json=b64url_encode(b"{}"),
    )
    with pytest.raises(ValidationError, match="must not carry webauthn"):
        ApprovalAttestationV2(
            signer_id="alice",
            signing_semantic_root="sha256:" + "1" * 64,
            payload_digest="sha256:" + "2" * 64,
            algorithm="ed25519-v1",
            signature=ed_sig,
            webauthn=fake_evidence,
        )
    with pytest.raises(ValidationError, match="requires webauthn"):
        ApprovalAttestationV2(
            signer_id="bob",
            signing_semantic_root="sha256:" + "1" * 64,
            payload_digest="sha256:" + "2" * 64,
            algorithm="webauthn-es256-v1",
            signature=b64url_encode(b"\x30\x06\x02\x01\x01\x02\x01\x01"),
        )


@pytest.mark.parametrize("legacy_high_s", [False, True])
def test_webauthn_es256_approval_end_to_end_and_offline_cold_replay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    legacy_high_s: bool,
) -> None:
    keys_dir = tmp_path / "client-keys"
    owner = generate_client_principal_key(
        keys_dir,
        principal_id="owner",
        kind="ordinary",
        forbidden_roots=(),
    )
    approver_key, approver = _make_p256_principal("approver-passkey")
    instance_root = tmp_path / "managed-instance"
    instance = PlaybillInstance.initialize(
        instance_root,
        instance_id="inst_webauthn_e2e",
        client_principals=(owner.principal, approver),
        workspace_roots=(),
        require_independent_approval=True,
        install_base_kit=False,
    )

    # Propose an ordinary Document as owner (requires independent approval).
    timestamp = "2026-12-12T15:00:00.000000Z"
    body = instance.store_document_body(b"Approved via hardware passkey.\n")
    proposed = service_propose_playbill_document(
        instance,
        shell=DocumentShell(
            identity="document:runbook-notes",
            document_kind="design",
            title="Runbook Notes",
            media_type="text/plain",
            body_digest=body.digest,
            authority=DocumentAuthority(required_tier="graph_write"),
            governance_scope=("project:playbill",),
            lifecycle=DocumentLifecycle(revision=1),
        ),
        actor_id="owner",
        proposal_name="add-runbook-notes",
        timestamp=timestamp,
    )
    proposal_id = proposed.proposal.admission.proposal_id

    # Prepare challenge for the WebAuthn passkey approver.
    challenge = service_prepare_playbill_approval(
        instance,
        proposal_id=proposal_id,
        signer_id="approver-passkey",
        access=BodyAccessContext(principal_id="approver-passkey", can_read_body=True),
    )
    assert challenge.signer_principal == approver

    # Negative 1: v1 Ed25519 envelope targeting the WebAuthn principal is refused (no downgrade).
    fake_v1 = ApprovalAttestation(
        **challenge.statement.model_dump(mode="json"),
        sig="00" * 64,
    )
    with pytest.raises(ApprovalIntegrityError, match="requires an ed25519-v1 principal"):
        service_submit_playbill_approval(
            instance,
            proposal_id=proposal_id,
            attestation=fake_v1,
            authenticated_submitter="approver-passkey",
            activate_when_complete=True,
            may_activate=True,
        )

    # Negative 2: v2 Ed25519 envelope targeting the WebAuthn principal is refused.
    fake_v2_ed = ApprovalAttestationV2(
        signer_id=challenge.statement.signer_id,
        signing_semantic_root=challenge.statement.signing_semantic_root,
        payload_digest=challenge.statement.payload_digest,
        algorithm="ed25519-v1",
        signature="00" * 64,
    )
    with pytest.raises(ApprovalIntegrityError, match="does not match principal algorithm"):
        service_submit_playbill_approval(
            instance,
            proposal_id=proposal_id,
            attestation=fake_v2_ed,
            authenticated_submitter="approver-passkey",
            activate_when_complete=True,
            may_activate=True,
        )

    # Negative 3: WebAuthn assertion from wrong origin or without UV flag is refused.
    bad_origin = _sign_webauthn_approval(
        private_key=approver_key,
        principal=approver,
        statement=challenge.statement,
        origin_override="https://phishing.cruxible.ai",
    )
    with pytest.raises(ApprovalIntegrityError, match="origin"):
        service_submit_playbill_approval(
            instance,
            proposal_id=proposal_id,
            attestation=bad_origin,
            authenticated_submitter="approver-passkey",
            activate_when_complete=True,
            may_activate=True,
        )
    no_uv = _sign_webauthn_approval(
        private_key=approver_key,
        principal=approver,
        statement=challenge.statement,
        flags=0x01,  # UP without UV
    )
    with pytest.raises(ApprovalIntegrityError, match="User Verified"):
        service_submit_playbill_approval(
            instance,
            proposal_id=proposal_id,
            attestation=no_uv,
            authenticated_submitter="approver-passkey",
            activate_when_complete=True,
            may_activate=True,
        )

    # Positive: valid WebAuthn ES256 v2 approval settles and activates the proposal!
    valid_webauthn = _sign_webauthn_approval(
        private_key=approver_key,
        principal=approver,
        statement=challenge.statement,
        legacy_high_s=legacy_high_s,
    )

    def submit():
        return service_submit_playbill_approval(
            instance,
            proposal_id=proposal_id,
            attestation=valid_webauthn,
            authenticated_submitter="approver-passkey",
            activate_when_complete=True,
            may_activate=True,
        )

    if legacy_high_s:
        from cruxible_core.service.authoring import documents

        with pytest.raises(ApprovalIntegrityError, match="low-S"):
            submit()
        assert not instance.proposal_evidence().read_approvals(challenge.statement.payload_digest)
        # Produce a real signed generation under the pre-guard submission rule.
        # Both reopens and all subsequent settlements use the normal verifier.
        verifier = documents.verify_approval

        def historical_verifier(*args, **kwargs):
            kwargs.pop("require_low_s", None)
            return verifier(*args, **kwargs)

        with monkeypatch.context() as old:
            old.setattr(documents, "verify_approval", historical_verifier)
            receipt = submit()
    else:
        receipt = submit()
    assert receipt.tag == "playbill-approval-receipt-v1"
    assert receipt.activation is not None
    assert receipt.activation.status == "accepted"
    settled_coord = receipt.activation.accepted_coordinate
    assert settled_coord is not None

    # Cold offline replay: discard in-memory state and reopen from disk with TrustRoot only!
    reopened = PlaybillInstance.open(instance_root, trust_root=instance.trust_root)
    assert reopened.accepted_coordinate().git_oid == settled_coord.git_oid
    assert reopened.accepted_coordinate().semantic_root == settled_coord.semantic_root
    assert reopened.accepted_coordinate().generation_root == settled_coord.generation_root
    replayed_head = reopened.accepted_history()[-1]
    assert replayed_head.record is not None
    assert len(replayed_head.record.approvals) == 1
    assert isinstance(replayed_head.record.approvals[0].attestation, ApprovalAttestationV2)
    assert replayed_head.record.approvals[0].attestation.algorithm == "webauthn-es256-v1"
    assert replayed_head.record.approvals[0].attestation == valid_webauthn

    # Also verify a v2 Ed25519 approval works end-to-end on the same instance.
    signer_v2 = LocalEd25519ApprovalSigner.from_key(
        signer_id="owner",
        private_key_path=owner.private_key_path,
        forbidden_roots=(),
    )
    body2 = reopened.store_document_body(b"Approved via v2 Ed25519.\n")
    proposed2 = service_propose_playbill_document(
        reopened,
        shell=DocumentShell(
            identity="document:second-doc",
            document_kind="design",
            title="Second Doc",
            media_type="text/plain",
            body_digest=body2.digest,
            authority=DocumentAuthority(required_tier="graph_write"),
            governance_scope=("project:playbill",),
            lifecycle=DocumentLifecycle(revision=1),
        ),
        actor_id="approver-passkey",
        proposal_name="add-second-doc",
        timestamp=timestamp,
    )
    challenge2 = service_prepare_playbill_approval(
        reopened,
        proposal_id=proposed2.proposal.admission.proposal_id,
        signer_id="owner",
        access=BodyAccessContext(principal_id="owner", can_read_body=True),
    )
    attestation_v2_ed = signer_v2.sign_v2(challenge2.statement)
    receipt2 = service_submit_playbill_approval(
        reopened,
        proposal_id=proposed2.proposal.admission.proposal_id,
        attestation=attestation_v2_ed,
        authenticated_submitter="owner",
        activate_when_complete=True,
        may_activate=True,
    )
    assert receipt2.tag == "playbill-approval-receipt-v1"
    assert receipt2.activation is not None and receipt2.activation.status == "accepted"

    # Reopen once more to confirm mixed v2 WebAuthn + v2 Ed25519 history replays cleanly.
    reopened2 = PlaybillInstance.open(instance_root, trust_root=instance.trust_root)
    assert reopened2.accepted_history()[-1].sequence == 2


def test_runtime_credential_mint_and_rotate_v1_v2_webauthn_and_replay_protection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_root = tmp_path / "state"
    keys_dir = tmp_path / "keys"
    state_root.mkdir(mode=0o700)
    monkeypatch.setenv("CRUXIBLE_STATE_ROOT", str(state_root))
    monkeypatch.setenv("CRUXIBLE_SERVER_AUTH", "true")
    monkeypatch.delenv("CRUXIBLE_SERVER_TOKEN", raising=False)
    reset_registry()
    get_playbill_manager().clear()
    reset_permissions()
    reset_runtime_credential_store()
    try:
        alice = generate_client_principal_key(
            keys_dir,
            principal_id="alice",
            kind="ordinary",
            forbidden_roots=(state_root,),
        )
        bob_key, bob = _make_p256_principal("bob-passkey")
        registered = get_registry().create_governed_instance_with_id("inst_cred_test")
        instance_id = registered.record.instance_id
        get_playbill_manager().initialize(
            instance_id,
            client_principals=(alice.principal, bob),
            operating_profile="local",
            require_independent_approval=False,
        )
        store = get_runtime_credential_store()
        admin = store.create_credential(
            instance_id=instance_id,
            label="operator-admin",
            permission_mode=PermissionMode.ADMIN,
            created_by="test",
            principal_id=None,
        )
        with TestClient(
            create_app(),
            headers={"Authorization": f"Bearer {admin.token}"},
        ) as http_client:
            client = CruxibleClient(base_url="http://testserver")
            client._client = http_client  # type: ignore[assignment]

            # 1. Mint for Ed25519 principal with frozen V1 proof.
            proof_v1 = sign_runtime_credential_mint(
                instance_id=instance_id,
                principal_id="alice",
                permission_mode="governed_write",
                label="alice-v1",
                private_key_path=alice.private_key_path,
                forbidden_roots=(state_root,),
            )
            minted_v1 = client.create_runtime_credential(
                instance_id,
                principal_id="alice",
                permission_mode="governed_write",
                label="alice-v1",
                principal_proof=proof_v1,
            )
            assert minted_v1.status == "minted"
            assert minted_v1.credential.principal_id == "alice"

            # Cross-envelope replay attack: re-wrapping the exact same signed statement as V2
            # MUST be refused as replayed!
            rewrapped_v2 = RuntimeCredentialPrincipalProofV2(
                statement=proof_v1.statement,
                algorithm="ed25519-v1",
                signature=proof_v1.signature,
            )
            with pytest.raises(Exception, match="already used|replay"):
                client.create_runtime_credential(
                    instance_id,
                    principal_id="alice",
                    permission_mode="governed_write",
                    label="alice-v1",
                    principal_proof=rewrapped_v2,
                )

            # 2. Mint for Ed25519 principal with explicit-algorithm V2 Ed25519 proof.
            proof_v2_ed = sign_runtime_credential_mint_v2(
                instance_id=instance_id,
                principal_id="alice",
                permission_mode="read_only",
                label="alice-v2",
                private_key_path=alice.private_key_path,
                forbidden_roots=(state_root,),
            )
            minted_v2_ed = client.create_runtime_credential(
                instance_id,
                principal_id="alice",
                permission_mode="read_only",
                label="alice-v2",
                principal_proof=proof_v2_ed,
            )
            assert minted_v2_ed.status == "minted"

            # 3. Mint for WebAuthn ES256 principal with V2 WebAuthn proof.
            issued_at = format_datetime(utc_now())
            assert issued_at is not None
            bob_stmt = RuntimeCredentialMintStatement(
                instance_id=instance_id,
                principal_id="bob-passkey",
                permission_mode="graph_write",
                label="bob-passkey",
                issued_at=issued_at,
                nonce=secrets.token_hex(16),
            )
            # Downgrade attempt: v1 proof for WebAuthn principal refused.
            downgrade = RuntimeCredentialPrincipalProof(
                statement=bob_stmt,
                signature="00" * 64,
            )
            with pytest.raises(Exception, match="not valid"):
                client.create_runtime_credential(
                    instance_id,
                    principal_id="bob-passkey",
                    permission_mode="graph_write",
                    label="bob-passkey",
                    principal_proof=downgrade,
                )
            # Wrong origin refused.
            bad_bob_proof = _sign_webauthn_mint_proof(
                private_key=bob_key,
                principal=bob,
                statement=bob_stmt,
                origin_override="https://evil.cruxible.ai",
            )
            with pytest.raises(Exception, match="not valid"):
                client.create_runtime_credential(
                    instance_id,
                    principal_id="bob-passkey",
                    permission_mode="graph_write",
                    label="bob-passkey",
                    principal_proof=bad_bob_proof,
                )

            # Valid WebAuthn ES256 proof succeeds.
            bob_proof = _sign_webauthn_mint_proof(
                private_key=bob_key,
                principal=bob,
                statement=bob_stmt,
            )
            minted_bob = client.create_runtime_credential(
                instance_id,
                principal_id="bob-passkey",
                permission_mode="graph_write",
                label="bob-passkey",
                principal_proof=bob_proof,
            )
            assert minted_bob.status == "minted"
            assert minted_bob.credential.principal_id == "bob-passkey"

            # Replay of WebAuthn proof refused.
            with pytest.raises(Exception, match="already used|replay"):
                client.create_runtime_credential(
                    instance_id,
                    principal_id="bob-passkey",
                    permission_mode="graph_write",
                    label="bob-passkey",
                    principal_proof=bob_proof,
                )

            # 4. Rotate Bob's credential with fresh WebAuthn ES256 proof.
            rot_stmt = RuntimeCredentialMintStatement(
                instance_id=instance_id,
                principal_id="bob-passkey",
                permission_mode="graph_write",
                label="bob-passkey",
                issued_at=issued_at,
                nonce=secrets.token_hex(16),
            )
            rot_proof = _sign_webauthn_mint_proof(
                private_key=bob_key,
                principal=bob,
                statement=rot_stmt,
            )
            preview = client.rotate_runtime_credential(
                instance_id,
                minted_bob.credential.credential_id,
                principal_proof=rot_proof,
                dry_run=True,
            )
            assert preview.status == "would_rotate"
            assert preview.coordinate is not None
            rotated = client.rotate_runtime_credential(
                instance_id,
                minted_bob.credential.credential_id,
                principal_proof=rot_proof,
                dry_run=False,
                at=preview.coordinate.digest,
            )
            assert rotated.status == "rotated"

            # 5. Cross-upgrade replay guard: a v1 Ed25519 proof previously spent under
            #    0.7.3 (keyed by canonical v1 envelope digest) cannot be replayed on mint,
            #    dry-run mint, or rotation using either v1 or its equivalent v2 envelope.
            legacy_v1_proof = sign_runtime_credential_mint(
                instance_id=instance_id,
                principal_id="alice",
                permission_mode="governed_write",
                label="alice-legacy",
                private_key_path=alice.private_key_path,
                forbidden_roots=(),
            )
            legacy_v2_equiv = RuntimeCredentialPrincipalProofV2(
                statement=legacy_v1_proof.statement,
                algorithm="ed25519-v1",
                signature=legacy_v1_proof.signature,
            )
            legacy_envelope_digest = (
                "sha256:"
                + hashlib.sha256(
                    canonical_bytes(legacy_v1_proof.model_dump(mode="json"))
                ).hexdigest()
            )
            with store._connect() as conn:
                conn.execute(
                    "INSERT INTO runtime_credential_proofs(proof_digest, credential_id, used_at) "
                    "VALUES (?, ?, ?)",
                    (legacy_envelope_digest, "cred_pre_upgrade_073", issued_at),
                )
            for replayed_proof in (legacy_v1_proof, legacy_v2_equiv):
                with pytest.raises(Exception, match="already used|replay"):
                    client.create_runtime_credential(
                        instance_id,
                        principal_id="alice",
                        permission_mode="governed_write",
                        label="alice-legacy",
                        principal_proof=replayed_proof,
                        dry_run=True,
                    )
                with pytest.raises(Exception, match="already used|replay"):
                    client.create_runtime_credential(
                        instance_id,
                        principal_id="alice",
                        permission_mode="governed_write",
                        label="alice-legacy",
                        principal_proof=replayed_proof,
                    )
    finally:
        reset_runtime_credential_store()
        reset_permissions()
        get_playbill_manager().clear()
        reset_registry()


def test_tagless_v1_approval_attestation_parses_through_any_approval_union() -> None:
    parsed = parse_approval_attestation(
        {
            "signer_id": "alice",
            "signing_semantic_root": f"sha256:{'1' * 64}",
            "payload_digest": f"sha256:{'2' * 64}",
            "sig": "3" * 128,
        }
    )
    assert isinstance(parsed, ApprovalAttestation)
    assert parsed.tag == "playbill-attest-v1"
