"""Tests for governed daemon key succession, crash recovery, replay, and HTTP/CLI surfaces."""

from __future__ import annotations

import hashlib
import json
import struct
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from cruxible_client.authoring.signing import LocalEd25519ApprovalSigner
from cruxible_client.contracts.attestations import (
    ApprovalAttestationV2,
    ApprovalStatement,
    webauthn_approval_challenge,
)
from cruxible_client.contracts.documents import (
    DocumentAuthority,
    DocumentLifecycle,
    DocumentShell,
)
from cruxible_client.contracts.errors import SigningKeyError
from cruxible_client.contracts.laws import (
    ACCEPTANCE_LAWS,
    PRINCIPAL_LIFECYCLE_LAW,
    PRINCIPAL_LIFECYCLE_LAW_V6,
)
from cruxible_client.contracts.principal_rendering import render_principal
from cruxible_client.contracts.types import PrincipalRecord
from cruxible_client.contracts.webauthn import (
    WebAuthnAssertionEvidence,
    WebAuthnCredentialBinding,
    b64url_encode,
    p256_public_key_hex_from_public_key,
)
from cruxible_client.transport.http import CruxibleClient
from cruxible_core.governance.keys import (
    ALLOWED_SIGNERS_FILE,
    DAEMON_PRIVATE_KEY_FILE,
    DAEMON_PUBLIC_KEY_FILE,
    DAEMON_STAGED_DIR,
    generate_client_principal_key,
    remove_staged_daemon_key,
    validate_daemon_key_files,
)
from cruxible_core.governance.principal_lifecycle import evaluate_principal_lifecycle
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.runtime.permissions import reset_permissions
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from cruxible_core.server.app import create_app
from cruxible_core.server.credentials import reset_runtime_credential_store
from cruxible_core.server.registry import get_registry, reset_registry
from cruxible_core.service.authoring.documents import (
    service_propose_daemon_key_rotation,
    service_propose_playbill_document,
    service_propose_playbill_principal_change,
    service_submit_playbill_approval,
)
from cruxible_core.service.proposals.review import service_prepare_playbill_approval
from cruxible_core.storage.cas import BodyAccessContext

_TS = "2026-12-12T16:00:00.000000Z"


def _make_p256_principal(principal_id: str) -> tuple[ec.EllipticCurvePrivateKey, PrincipalRecord]:
    private = ec.generate_private_key(ec.SECP256R1())
    pub_hex = p256_public_key_hex_from_public_key(private.public_key())
    return (
        private,
        PrincipalRecord(
            principal_id=principal_id,
            algorithm="webauthn-es256-v1",
            public_key=pub_hex,
            kind="ordinary",
            webauthn=WebAuthnCredentialBinding(
                rp_id="app.cruxible.ai",
                origin="https://app.cruxible.ai",
                credential_id=b64url_encode(f"cred-{principal_id}".encode()),
            ),
        ),
    )


def _sign_webauthn_approval(
    private_key: ec.EllipticCurvePrivateKey,
    principal: PrincipalRecord,
    statement: ApprovalStatement,
) -> ApprovalAttestationV2:
    assert principal.webauthn is not None
    auth_data = (
        hashlib.sha256(principal.webauthn.rp_id.encode("ascii")).digest()
        + bytes([0x05])
        + struct.pack(">I", 1)
    )
    client_data_raw = json.dumps(
        {
            "type": "webauthn.get",
            "challenge": webauthn_approval_challenge(statement),
            "origin": principal.webauthn.origin,
            "crossOrigin": False,
        },
        separators=(",", ":"),
    ).encode("utf-8")
    sig = private_key.sign(
        auth_data + hashlib.sha256(client_data_raw).digest(),
        ec.ECDSA(hashes.SHA256()),
    )
    return ApprovalAttestationV2(
        signer_id=statement.signer_id,
        signing_semantic_root=statement.signing_semantic_root,
        payload_digest=statement.payload_digest,
        algorithm="webauthn-es256-v1",
        signature=b64url_encode(sig),
        webauthn=WebAuthnAssertionEvidence(
            credential_id=principal.webauthn.credential_id,
            authenticator_data=b64url_encode(auth_data),
            client_data_json=b64url_encode(client_data_raw),
        ),
    )


def _propose_doc(
    instance: PlaybillInstance,
    *,
    name: str,
    actor_id: str,
) -> str:
    body = instance.store_document_body(f"Document {name}\n".encode())
    inspection = service_propose_playbill_document(
        instance,
        shell=DocumentShell(
            identity=f"document:{name}",
            document_kind="design",
            title=name,
            media_type="text/plain",
            body_digest=body.digest,
            authority=DocumentAuthority(required_tier="graph_write"),
            governance_scope=("project:playbill",),
            lifecycle=DocumentLifecycle(revision=1),
        ),
        actor_id=actor_id,
        proposal_name=f"doc-{name}",
        timestamp=_TS,
    )
    return str(inspection.proposal.admission.proposal_id)


def _approve_ed25519(
    instance: PlaybillInstance,
    *,
    proposal_id: str,
    signer_id: str,
    private_key_path: Path,
    activate: bool = True,
):
    challenge = service_prepare_playbill_approval(
        instance,
        proposal_id=proposal_id,
        signer_id=signer_id,
        access=BodyAccessContext(principal_id=signer_id, can_read_body=True),
    )
    signer = LocalEd25519ApprovalSigner.from_key(
        signer_id=signer_id,
        private_key_path=private_key_path,
        forbidden_roots=(),
    )
    attestation = signer.sign_v2(challenge.statement)
    return service_submit_playbill_approval(
        instance,
        proposal_id=proposal_id,
        attestation=attestation,
        authenticated_submitter=signer_id,
        activate_when_complete=activate,
        may_activate=activate,
    )


def test_governed_daemon_key_succession_multi_rotation_replay_and_historical_projections(
    tmp_path: Path,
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
        instance_id="inst_daemon_rot",
        client_principals=(owner.principal, approver),
        workspace_roots=(),
        require_independent_approval=True,
        install_base_kit=False,
    )
    cred_dir = instance_root / instance.descriptor.storage.credentials
    k0 = instance.trust_root.daemon_public_key
    assert validate_daemon_key_files(cred_dir) == k0

    # Dry-run rotation writes zero staged key files.
    preview = service_propose_daemon_key_rotation(
        instance,
        actor_id="owner",
        proposal_name="preview-daemon-rot",
        timestamp=_TS,
        dry_run=True,
    )
    assert preview.status == "would_propose"
    staged_dir = cred_dir / DAEMON_STAGED_DIR
    assert not staged_dir.exists() or list(staged_dir.iterdir()) == []

    # 1. Propose K0 -> K1 rotation; active key stays K0 until activation.
    rot1 = service_propose_daemon_key_rotation(
        instance,
        actor_id="owner",
        proposal_name="daemon-rotate-1",
        timestamp=_TS,
    )
    rot1_id = str(rot1.proposal.admission.proposal_id)
    assert validate_daemon_key_files(cred_dir) == k0

    # 2. An ordinary document proposed & settled BEFORE rotation activates is signed by K0.
    doc0_id = _propose_doc(instance, name="before-rot", actor_id="owner")
    ch_doc0 = service_prepare_playbill_approval(
        instance,
        proposal_id=doc0_id,
        signer_id="approver-passkey",
        access=BodyAccessContext(principal_id="approver-passkey", can_read_body=True),
    )
    r_doc0 = service_submit_playbill_approval(
        instance,
        proposal_id=doc0_id,
        attestation=_sign_webauthn_approval(approver_key, approver, ch_doc0.statement),
        authenticated_submitter="approver-passkey",
        activate_when_complete=True,
        may_activate=True,
    )
    assert r_doc0.activation is not None and r_doc0.activation.status == "accepted"
    gen1_oid = r_doc0.activation.accepted_coordinate.git_oid  # type: ignore[union-attr]
    assert instance._ledger.verify_commit_with_public_key(
        gen1_oid, principal_id="daemon", public_key_hex=k0
    )

    # 3. Approve rot1 (proposer owner + independent WebAuthn approver).
    # Because gen 1 moved the head, submitting rot1 recompiles it at head, then we approve it.
    recompiled = _approve_ed25519(
        instance,
        proposal_id=rot1_id,
        signer_id="owner",
        private_key_path=owner.private_key_path,
        activate=False,
    )
    landed_rot1_id = str(getattr(recompiled, "proposal_id", rot1_id))
    r_rot1_a = _approve_ed25519(
        instance,
        proposal_id=landed_rot1_id,
        signer_id="owner",
        private_key_path=owner.private_key_path,
        activate=False,
    )
    assert r_rot1_a.activation is None
    assert r_rot1_a.approvals_remaining == 1

    ch_rot1_web = service_prepare_playbill_approval(
        instance,
        proposal_id=landed_rot1_id,
        signer_id="approver-passkey",
        access=BodyAccessContext(principal_id="approver-passkey", can_read_body=True),
    )
    r_rot1_b = service_submit_playbill_approval(
        instance,
        proposal_id=landed_rot1_id,
        attestation=_sign_webauthn_approval(approver_key, approver, ch_rot1_web.statement),
        authenticated_submitter="approver-passkey",
        activate_when_complete=True,
        may_activate=True,
    )
    assert r_rot1_b.activation is not None and r_rot1_b.activation.status == "accepted"
    rot1_oid = r_rot1_b.activation.accepted_coordinate.git_oid  # type: ignore[union-attr]

    # Rotation commit itself (gen 2) is signed by parent daemon key K0,
    # and active custody is now atomically promoted to K1 (with staged copy removed).
    k1 = instance.accepted_history()[-1].principals.require_active("daemon").public_key
    assert k1 != k0
    assert validate_daemon_key_files(cred_dir) == k1
    assert list(staged_dir.iterdir()) == []
    assert instance._ledger.verify_commit_with_public_key(
        rot1_oid, principal_id="daemon", public_key_hex=k0
    )
    assert not instance._ledger.verify_commit_with_public_key(
        rot1_oid, principal_id="daemon", public_key_hex=k1
    )

    # 4. Next generation (gen 3) is signed by K1, NOT K0!
    doc1_id = _propose_doc(instance, name="after-rot-1", actor_id="owner")
    ch_doc1 = service_prepare_playbill_approval(
        instance,
        proposal_id=doc1_id,
        signer_id="approver-passkey",
        access=BodyAccessContext(principal_id="approver-passkey", can_read_body=True),
    )
    r_doc1 = service_submit_playbill_approval(
        instance,
        proposal_id=doc1_id,
        attestation=_sign_webauthn_approval(approver_key, approver, ch_doc1.statement),
        authenticated_submitter="approver-passkey",
        activate_when_complete=True,
        may_activate=True,
    )
    assert r_doc1.activation is not None and r_doc1.activation.status == "accepted"
    gen3_oid = r_doc1.activation.accepted_coordinate.git_oid  # type: ignore[union-attr]
    assert instance._ledger.verify_commit_with_public_key(
        gen3_oid, principal_id="daemon", public_key_hex=k1
    )
    assert not instance._ledger.verify_commit_with_public_key(
        gen3_oid, principal_id="daemon", public_key_hex=k0
    )

    # 5. Rotate a second time (K1 -> K2) and settle gen 5 signed by K2!
    rot2 = service_propose_daemon_key_rotation(
        instance,
        actor_id="owner",
        proposal_name="daemon-rotate-2",
        timestamp=_TS,
    )
    rot2_id = str(rot2.proposal.admission.proposal_id)
    _approve_ed25519(
        instance,
        proposal_id=rot2_id,
        signer_id="owner",
        private_key_path=owner.private_key_path,
        activate=False,
    )
    ch_rot2_web = service_prepare_playbill_approval(
        instance,
        proposal_id=rot2_id,
        signer_id="approver-passkey",
        access=BodyAccessContext(principal_id="approver-passkey", can_read_body=True),
    )
    r_rot2 = service_submit_playbill_approval(
        instance,
        proposal_id=rot2_id,
        attestation=_sign_webauthn_approval(approver_key, approver, ch_rot2_web.statement),
        authenticated_submitter="approver-passkey",
        activate_when_complete=True,
        may_activate=True,
    )
    assert r_rot2.activation is not None and r_rot2.activation.status == "accepted"
    rot2_oid = r_rot2.activation.accepted_coordinate.git_oid  # type: ignore[union-attr]
    k2 = instance.accepted_history()[-1].principals.require_active("daemon").public_key
    assert k2 not in {k0, k1}
    assert validate_daemon_key_files(cred_dir) == k2
    assert instance._ledger.verify_commit_with_public_key(
        rot2_oid, principal_id="daemon", public_key_hex=k1
    )

    doc2_id = _propose_doc(instance, name="after-rot-2", actor_id="owner")
    ch_doc2 = service_prepare_playbill_approval(
        instance,
        proposal_id=doc2_id,
        signer_id="approver-passkey",
        access=BodyAccessContext(principal_id="approver-passkey", can_read_body=True),
    )
    r_doc2 = service_submit_playbill_approval(
        instance,
        proposal_id=doc2_id,
        attestation=_sign_webauthn_approval(approver_key, approver, ch_doc2.statement),
        authenticated_submitter="approver-passkey",
        activate_when_complete=True,
        may_activate=True,
    )
    assert r_doc2.activation is not None and r_doc2.activation.status == "accepted"
    gen5_oid = r_doc2.activation.accepted_coordinate.git_oid  # type: ignore[union-attr]
    assert instance._ledger.verify_commit_with_public_key(
        gen5_oid, principal_id="daemon", public_key_hex=k2
    )

    # 6. Cold reopen from disk (full replay from genesis K0 -> K1 -> K2)!
    # TrustRoot still pins genesis K0; Descriptor still pins genesis K0; head daemon is K2.
    assert instance.trust_root.daemon_public_key == k0
    assert instance.descriptor.daemon_public_key == k0
    reopened = PlaybillInstance.open(instance_root, trust_root=instance.trust_root)
    assert reopened.accepted_coordinate().git_oid == gen5_oid
    assert reopened.accepted_history()[-1].principals.require_active("daemon").public_key == k2

    # 7. Historical projections across ALL key epochs (K0, K1, K2) verify and bind cleanly!
    for gen in reopened.accepted_history():
        coord = reopened.coordinate_for_oid(gen.oid)
        with reopened.bind_accepted_projection(coord) as proj:
            daemon_in_proj = proj.typed.principal("daemon", active=True)
            assert daemon_in_proj is not None
            assert daemon_in_proj.public_key == gen.principals.require_active("daemon").public_key

    # 8. Replay with checkpoint written across K0 -> K1 -> K2 succeeds cleanly.
    reopened.flush_replay_checkpoint()
    reopened_ckpt = PlaybillInstance.open(instance_root, trust_root=instance.trust_root)
    assert reopened_ckpt.accepted_coordinate().git_oid == gen5_oid


def test_daemon_key_succession_crash_recovery_and_negative_guards(tmp_path: Path) -> None:
    keys_dir = tmp_path / "client-keys"
    owner = generate_client_principal_key(
        keys_dir,
        principal_id="owner",
        kind="ordinary",
        forbidden_roots=(),
    )
    recovery = generate_client_principal_key(
        keys_dir,
        principal_id="recovery",
        kind="recovery",
        forbidden_roots=(),
    )
    instance_root = tmp_path / "managed-instance"
    instance = PlaybillInstance.initialize(
        instance_root,
        instance_id="inst_daemon_guard",
        client_principals=(owner.principal, recovery.principal),
        workspace_roots=(),
        require_independent_approval=False,
        install_base_kit=False,
    )
    cred_dir = instance_root / instance.descriptor.storage.credentials
    k0 = instance.trust_root.daemon_public_key
    k0_priv_bytes = (cred_dir / DAEMON_PRIVATE_KEY_FILE).read_bytes()
    k0_pub_bytes = (cred_dir / DAEMON_PUBLIC_KEY_FILE).read_bytes()
    k0_allowed_bytes = (cred_dir / ALLOWED_SIGNERS_FILE).read_bytes()

    # Negative 1: proposing an unstaged random daemon public key is refused at admission.
    random_pub = Ed25519PrivateKey.generate().public_key().public_bytes_raw().hex()
    with pytest.raises(SigningKeyError, match="staged daemon"):
        service_propose_playbill_principal_change(
            instance,
            principal=PrincipalRecord(
                principal_id="daemon",
                public_key=random_pub,
                kind="daemon",
            ),
            actor_id="owner",
            proposal_name="unstaged-daemon",
            timestamp=_TS,
        )

    # Negative 2: removing staged key before settlement refuses activation (never bricks!).
    staged_prop = service_propose_daemon_key_rotation(
        instance,
        actor_id="owner",
        proposal_name="vanishing-staged-key",
        timestamp=_TS,
    )
    vanishing_id = str(staged_prop.proposal.admission.proposal_id)
    staged_files = list((cred_dir / DAEMON_STAGED_DIR).glob("*.ed25519"))
    assert len(staged_files) == 1
    staged_pub_hex = staged_files[0].name.removesuffix(".ed25519")
    remove_staged_daemon_key(cred_dir, staged_pub_hex)
    with pytest.raises(SigningKeyError, match="staged daemon"):
        _approve_ed25519(
            instance,
            proposal_id=vanishing_id,
            signer_id="owner",
            private_key_path=owner.private_key_path,
            activate=True,
        )
    # Active key is still K0 and instance is unharmed.
    assert validate_daemon_key_files(cred_dir) == k0

    # Negative 3: revoking daemon or no-op daemon rotation is refused by principal_lifecycle.
    head = instance.accepted_history()[-1]
    revoked_daemon = PrincipalRecord(
        principal_id="daemon", public_key=k0, kind="daemon", status="revoked"
    )
    ev_revoke = evaluate_principal_lifecycle(
        candidate_content=render_principal(revoked_daemon),
        parent_content=render_principal(head.principals.require_active("daemon")),
        principals=head.principals,
        candidate_tree=instance.tree_at(head.oid),
        current=instance.accepted_coordinate(),
        path="principals/daemon.json",
        actor_id="owner",
    )
    assert ev_revoke.action is None
    ev_noop = evaluate_principal_lifecycle(
        candidate_content=render_principal(head.principals.require_active("daemon")),
        parent_content=render_principal(head.principals.require_active("daemon")),
        principals=head.principals,
        candidate_tree=instance.tree_at(head.oid),
        current=instance.accepted_coordinate(),
        path="principals/daemon.json",
        actor_id="owner",
    )
    assert ev_noop.action is None

    # Historical revision 6 law stays installed and reproduces rev-6 refusal of daemon rotation.
    assert PRINCIPAL_LIFECYCLE_LAW != PRINCIPAL_LIFECYCLE_LAW_V6
    hist_v6 = ACCEPTANCE_LAWS.require_historical(
        identifier=PRINCIPAL_LIFECYCLE_LAW_V6.identifier,
        digest=PRINCIPAL_LIFECYCLE_LAW_V6.digest,
    )
    assert hist_v6.coordinate == PRINCIPAL_LIFECYCLE_LAW_V6
    new_daemon = PrincipalRecord(principal_id="daemon", public_key=random_pub, kind="daemon")
    ev_v6 = evaluate_principal_lifecycle(
        candidate_content=render_principal(new_daemon),
        parent_content=render_principal(head.principals.require_active("daemon")),
        principals=head.principals,
        candidate_tree=instance.tree_at(head.oid),
        current=instance.accepted_coordinate(),
        path="principals/daemon.json",
        actor_id="owner",
        allow_daemon_rotation=False,
        allow_webauthn=False,
    )
    assert ev_v6.action is None

    # Positive: recovery principal can propose and sign daemon key succession!
    rot_rec = service_propose_daemon_key_rotation(
        instance,
        actor_id="recovery",
        proposal_name="recovery-daemon-rot",
        timestamp=_TS,
    )
    rot_rec_id = str(rot_rec.proposal.admission.proposal_id)
    r_rec = _approve_ed25519(
        instance,
        proposal_id=rot_rec_id,
        signer_id="recovery",
        private_key_path=recovery.private_key_path,
        activate=True,
    )
    assert r_rec.activation is not None and r_rec.activation.status == "accepted"
    k1 = instance.accepted_history()[-1].principals.require_active("daemon").public_key
    assert k1 != k0
    k1_priv_bytes = (cred_dir / DAEMON_PRIVATE_KEY_FILE).read_bytes()
    k1_pub_bytes = (cred_dir / DAEMON_PUBLIC_KEY_FILE).read_bytes()

    # Simulate crash right after main advanced to K1 BEFORE active custody swap:
    # put K0 back in active files and leave K1 in staged/.
    (cred_dir / DAEMON_PRIVATE_KEY_FILE).write_bytes(k0_priv_bytes)
    (cred_dir / DAEMON_PUBLIC_KEY_FILE).write_bytes(k0_pub_bytes)
    (cred_dir / ALLOWED_SIGNERS_FILE).write_bytes(k0_allowed_bytes)
    staged_dir = cred_dir / DAEMON_STAGED_DIR
    staged_dir.mkdir(mode=0o700, exist_ok=True)
    staged_priv = staged_dir / f"{k1}.ed25519"
    staged_pub = staged_dir / f"{k1}.ed25519.pub"
    staged_priv.write_bytes(k1_priv_bytes)
    staged_priv.chmod(0o600)
    staged_pub.write_bytes(k1_pub_bytes)
    staged_pub.chmod(0o644)

    recovered_after_crash = PlaybillInstance.open(instance_root, trust_root=instance.trust_root)
    assert validate_daemon_key_files(cred_dir) == k1
    assert not staged_priv.exists()

    # Simulate a crash MIDWAY through custody swap (private key is already K1,
    # allowed_signers is still K0, and staged K1 is still present): reopen completes promotion.
    (cred_dir / DAEMON_PRIVATE_KEY_FILE).write_bytes(k1_priv_bytes)
    (cred_dir / DAEMON_PUBLIC_KEY_FILE).write_bytes(k0_pub_bytes)
    (cred_dir / ALLOWED_SIGNERS_FILE).write_bytes(k0_allowed_bytes)
    staged_priv.write_bytes(k1_priv_bytes)
    staged_priv.chmod(0o600)
    staged_pub.write_bytes(k1_pub_bytes)
    staged_pub.chmod(0o644)
    recovered_mid_swap = PlaybillInstance.open(instance_root, trust_root=instance.trust_root)
    assert validate_daemon_key_files(cred_dir) == k1
    assert not staged_priv.exists()
    assert recovered_mid_swap.accepted_history()[-1].sequence == 1

    # Tampered active daemon key without staged recovery refuses to open.
    (cred_dir / DAEMON_PRIVATE_KEY_FILE).write_bytes(k0_priv_bytes)
    (cred_dir / DAEMON_PUBLIC_KEY_FILE).write_bytes(k0_pub_bytes)
    (cred_dir / ALLOWED_SIGNERS_FILE).write_bytes(k0_allowed_bytes)
    with pytest.raises(SigningKeyError, match="does not match the active daemon principal"):
        PlaybillInstance.open(instance_root, trust_root=instance.trust_root)
    assert recovered_after_crash.accepted_history()[-1].sequence == 1


def test_http_daemon_key_rotation_route_end_to_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_root = tmp_path / "state"
    keys_dir = tmp_path / "keys"
    state_root.mkdir(mode=0o700)
    monkeypatch.setenv("CRUXIBLE_STATE_ROOT", str(state_root))
    monkeypatch.delenv("CRUXIBLE_SERVER_AUTH", raising=False)
    monkeypatch.delenv("CRUXIBLE_SERVER_TOKEN", raising=False)
    reset_registry()
    get_playbill_manager().clear()
    reset_permissions()
    reset_runtime_credential_store()
    try:
        owner = generate_client_principal_key(
            keys_dir,
            principal_id="owner",
            kind="ordinary",
            forbidden_roots=(state_root,),
        )
        registered = get_registry().create_governed_instance_with_id("inst_http_daemon_rot")
        instance_id = registered.record.instance_id
        instance = get_playbill_manager().initialize(
            instance_id,
            client_principals=(owner.principal,),
            operating_profile="local",
            require_independent_approval=False,
        )
        k0 = instance.trust_root.daemon_public_key

        with TestClient(
            create_app(),
            headers={"X-Cruxible-Principal-Id": "owner"},
        ) as http_client:
            client = CruxibleClient(base_url="http://testserver")
            client._client = http_client  # type: ignore[assignment]

            preview = client.propose_daemon_key_rotation(
                instance_id,
                proposal_name="http-rot-1",
                dry_run=True,
            )
            assert preview.status == "would_propose"

            proposed = client.propose_daemon_key_rotation(
                instance_id,
                proposal_name="http-rot-1",
            )
            assert isinstance(proposed.proposal, dict)
            proposal_id = str(proposed.proposal["admission"]["proposal_id"])

            signer = LocalEd25519ApprovalSigner.from_key(
                signer_id="owner",
                private_key_path=owner.private_key_path,
                forbidden_roots=(state_root,),
            )
            receipt = client.approve_proposal(
                instance_id,
                proposal_id,
                signer_id="owner",
                signer=lambda stmt: signer.sign_v2(
                    ApprovalStatement.model_validate(stmt)
                ).model_dump(mode="json"),
            )
            assert receipt.tag == "playbill-approval-receipt-v1"
            assert receipt.activation is not None and receipt.activation.status == "accepted"

            orient = client.orient(instance_id, section="principals")
            assert orient.principals is not None
            daemon = next(p for p in orient.principals if p.principal_id == "daemon")
            assert daemon.public_key != k0
    finally:
        reset_runtime_credential_store()
        reset_permissions()
        get_playbill_manager().clear()
        reset_registry()


def test_cli_principal_rotate_daemon_and_add_webauthn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from click.testing import CliRunner

    from cruxible_core.cli.commands import _common as cli_common
    from cruxible_core.cli.commands import playbill as playbill_cli
    from cruxible_core.cli.main import cli

    state_root = tmp_path / "state"
    keys_dir = tmp_path / "keys"
    state_root.mkdir(mode=0o700)
    monkeypatch.setenv("CRUXIBLE_STATE_ROOT", str(state_root))
    monkeypatch.delenv("CRUXIBLE_SERVER_AUTH", raising=False)
    monkeypatch.delenv("CRUXIBLE_SERVER_TOKEN", raising=False)
    reset_registry()
    get_playbill_manager().clear()
    reset_permissions()
    reset_runtime_credential_store()
    try:
        owner = generate_client_principal_key(
            keys_dir,
            principal_id="owner",
            kind="ordinary",
            forbidden_roots=(state_root,),
        )
        registered = get_registry().create_governed_instance_with_id("inst_cli_sig")
        instance_id = registered.record.instance_id
        get_playbill_manager().initialize(
            instance_id,
            client_principals=(owner.principal,),
            operating_profile="local",
            require_independent_approval=False,
        )
        _, passkey = _make_p256_principal("web-approver")
        assert passkey.webauthn is not None

        with TestClient(
            create_app(),
            headers={"X-Cruxible-Principal-Id": "owner"},
        ) as http_client:
            client = CruxibleClient(base_url="http://testserver")
            client._client = http_client  # type: ignore[assignment]
            monkeypatch.setenv("CRUXIBLE_INSTANCE_ID", instance_id)
            monkeypatch.setattr(cli_common, "_get_client", lambda: client)
            monkeypatch.setattr(playbill_cli, "require_authoring_compatibility", lambda _c: None)

            runner = CliRunner()
            # 1. Refuses --key-dir on `principal rotate daemon`.
            bad_rot = runner.invoke(
                cli,
                [
                    "principal",
                    "rotate",
                    "daemon",
                    "--key-dir",
                    str(tmp_path / "unused"),
                    "--name",
                    "bad-rot",
                ],
            )
            assert bad_rot.exit_code != 0
            assert "daemon-managed custody" in bad_rot.output

            # 2. Succeeds on `principal rotate daemon --name ... --json`.
            good_rot = runner.invoke(
                cli,
                ["principal", "rotate", "daemon", "--name", "cli-daemon-rot", "--json"],
            )
            assert good_rot.exit_code == 0, good_rot.output
            rot_payload = json.loads(good_rot.stdout)
            assert rot_payload["proposal"]["evaluation"]["verdict"] == "candidate"

            # 3. Refuses --key-dir with --algorithm webauthn-es256-v1.
            bad_add = runner.invoke(
                cli,
                [
                    "principal",
                    "add",
                    "web-approver",
                    "--algorithm",
                    "webauthn-es256-v1",
                    "--key-dir",
                    str(tmp_path / "unused"),
                    "--public-key",
                    passkey.public_key,
                    "--rp-id",
                    passkey.webauthn.rp_id,
                    "--origin",
                    passkey.webauthn.origin,
                    "--credential-id",
                    passkey.webauthn.credential_id,
                ],
            )
            assert bad_add.exit_code != 0
            assert "--key-dir is not used" in bad_add.output

            # 4. Succeeds on `principal add --algorithm webauthn-es256-v1 ... --json`.
            good_add = runner.invoke(
                cli,
                [
                    "principal",
                    "add",
                    "web-approver",
                    "--algorithm",
                    "webauthn-es256-v1",
                    "--public-key",
                    passkey.public_key,
                    "--rp-id",
                    passkey.webauthn.rp_id,
                    "--origin",
                    passkey.webauthn.origin,
                    "--credential-id",
                    passkey.webauthn.credential_id,
                    "--json",
                ],
            )
            assert good_add.exit_code == 0, good_add.output
            add_payload = json.loads(good_add.stdout)
            assert add_payload["proposal"]["evaluation"]["verdict"] == "candidate"
    finally:
        reset_runtime_credential_store()
        reset_permissions()
        get_playbill_manager().clear()
        reset_registry()


def test_staged_daemon_key_cleaned_on_withdraw_and_reject_and_preserved_on_readmit(
    tmp_path: Path,
) -> None:
    from cruxible_core.governance.keys import has_staged_daemon_key
    from cruxible_core.service.proposals.proposals import (
        service_readmit_playbill_proposal,
        service_reject_playbill_proposal,
        service_withdraw_playbill_proposal,
    )

    keys_dir = tmp_path / "client-keys"
    owner = generate_client_principal_key(
        keys_dir,
        principal_id="owner",
        kind="ordinary",
        forbidden_roots=(),
    )
    reviewer = generate_client_principal_key(
        keys_dir,
        principal_id="reviewer",
        kind="ordinary",
        forbidden_roots=(),
    )
    instance_root = tmp_path / "managed-instance"
    instance = PlaybillInstance.initialize(
        instance_root,
        instance_id="inst_daemon_cleanup",
        client_principals=(owner.principal, reviewer.principal),
        workspace_roots=(),
        require_independent_approval=True,
        install_base_kit=False,
    )
    cred_dir = instance_root / instance.descriptor.storage.credentials
    staged_dir = cred_dir / DAEMON_STAGED_DIR

    def _staged_pubkey() -> str:
        pubs = sorted(staged_dir.glob("*.ed25519.pub"))
        assert len(pubs) == 1
        return pubs[0].name.removesuffix(".ed25519.pub")

    # 1. Propose daemon rotation P1: dry-run withdraw keeps staged key; real withdraw removes it.
    rot1 = service_propose_daemon_key_rotation(
        instance,
        actor_id="owner",
        proposal_name="rot-withdraw",
        timestamp=_TS,
    )
    rot1_id = str(rot1.proposal.admission.proposal_id)
    k1 = _staged_pubkey()
    assert has_staged_daemon_key(cred_dir, k1)

    dry_w = service_withdraw_playbill_proposal(
        instance,
        proposal_id=rot1_id,
        actor_id="owner",
        reason="dry run withdraw",
        withdrawn_at=_TS,
        dry_run=True,
    )
    assert dry_w.status == "would_withdraw"
    assert has_staged_daemon_key(cred_dir, k1)

    real_w = service_withdraw_playbill_proposal(
        instance,
        proposal_id=rot1_id,
        actor_id="owner",
        reason="superseded by operator plan",
        withdrawn_at=_TS,
    )
    assert real_w.status == "withdrawn"
    assert not has_staged_daemon_key(cred_dir, k1)
    assert list(staged_dir.iterdir()) == []

    # Discarded key can no longer be proposed via raw principal change.
    with pytest.raises(SigningKeyError):
        service_propose_playbill_principal_change(
            instance,
            principal=PrincipalRecord(
                principal_id="daemon",
                algorithm="ed25519-v1",
                public_key=k1,
                kind="daemon",
                status="active",
            ),
            actor_id="owner",
            proposal_name="repropose-discarded",
            timestamp=_TS,
        )

    # 2. Propose daemon rotation P2 -> dry-run reject keeps staged key -> real reject removes it.
    rot2 = service_propose_daemon_key_rotation(
        instance,
        actor_id="owner",
        proposal_name="rot-reject",
        timestamp=_TS,
    )
    rot2_id = str(rot2.proposal.admission.proposal_id)
    k2 = _staged_pubkey()
    assert has_staged_daemon_key(cred_dir, k2)

    dry_r = service_reject_playbill_proposal(
        instance,
        proposal_id=rot2_id,
        actor_id="reviewer",
        reason="dry run reject",
        rejected_at=_TS,
        dry_run=True,
    )
    assert dry_r.status == "would_reject"
    assert has_staged_daemon_key(cred_dir, k2)

    real_r = service_reject_playbill_proposal(
        instance,
        proposal_id=rot2_id,
        actor_id="reviewer",
        reason="do not rotate now",
        rejected_at=_TS,
    )
    assert real_r.status == "rejected"
    assert not has_staged_daemon_key(cred_dir, k2)
    assert list(staged_dir.iterdir()) == []

    # 3. Propose daemon rotation P3, advance head with an unrelated doc, readmit P3 -> K3 survives
    #    and promotes cleanly on activation.
    rot3 = service_propose_daemon_key_rotation(
        instance,
        actor_id="owner",
        proposal_name="rot-readmit",
        timestamp=_TS,
    )
    rot3_id = str(rot3.proposal.admission.proposal_id)
    k3 = _staged_pubkey()
    assert has_staged_daemon_key(cred_dir, k3)

    doc_id = _propose_doc(instance, name="advance-head", actor_id="owner")
    doc_res = _approve_ed25519(
        instance,
        proposal_id=doc_id,
        signer_id="reviewer",
        private_key_path=reviewer.private_key_path,
        activate=True,
    )
    assert doc_res.activation is not None and doc_res.activation.status == "accepted"

    readmitted = service_readmit_playbill_proposal(
        instance,
        proposal_id=rot3_id,
        actor_id="owner",
    )
    assert readmitted.proposal is not None
    rot3_re_id = str(readmitted.proposal.proposal.admission.proposal_id)
    assert has_staged_daemon_key(cred_dir, k3)

    _approve_ed25519(
        instance,
        proposal_id=rot3_re_id,
        signer_id="owner",
        private_key_path=owner.private_key_path,
        activate=False,
    )
    rot3_res = _approve_ed25519(
        instance,
        proposal_id=rot3_re_id,
        signer_id="reviewer",
        private_key_path=reviewer.private_key_path,
        activate=True,
    )
    assert rot3_res.activation is not None and rot3_res.activation.status == "accepted"
    assert validate_daemon_key_files(cred_dir) == k3
    assert not has_staged_daemon_key(cred_dir, k3)


def test_clean_open_confines_historical_daemon_key_walk_to_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import cruxible_core.runtime.instance as instance_mod

    keys_dir = tmp_path / "client-keys"
    owner = generate_client_principal_key(
        keys_dir,
        principal_id="owner",
        kind="ordinary",
        forbidden_roots=(),
    )
    reviewer = generate_client_principal_key(
        keys_dir,
        principal_id="reviewer",
        kind="ordinary",
        forbidden_roots=(),
    )
    instance_root = tmp_path / "managed-instance"
    instance = PlaybillInstance.initialize(
        instance_root,
        instance_id="inst_clean_open_no_walk",
        client_principals=(owner.principal, reviewer.principal),
        workspace_roots=(),
        require_independent_approval=True,
        install_base_kit=False,
    )
    for idx in range(3):
        doc_id = _propose_doc(instance, name=f"doc-{idx}", actor_id="owner")
        res = _approve_ed25519(
            instance,
            proposal_id=doc_id,
            signer_id="reviewer",
            private_key_path=reviewer.private_key_path,
            activate=True,
        )
        assert res.activation is not None and res.activation.status == "accepted"

    real_recover = instance_mod.recover_instance
    historical_daemon_lookups = 0

    class _CountingPrincipals:
        def __init__(self, inner: object, *, is_historical: bool) -> None:
            self._inner = inner
            self._is_historical = is_historical

        def require_active(self, principal_id: str) -> PrincipalRecord:
            nonlocal historical_daemon_lookups
            if self._is_historical and principal_id == "daemon":
                historical_daemon_lookups += 1
            return self._inner.require_active(principal_id)  # type: ignore[attr-defined,no-any-return]

        def __getattr__(self, name: str) -> object:
            return getattr(self._inner, name)

    def _wrapped_recover(*args: object, **kwargs: object) -> object:
        recovered = real_recover(*args, **kwargs)  # type: ignore[arg-type]
        wrapped_history = tuple(
            gen
            if gen is recovered.head
            else type(gen)(
                **{
                    **gen.__dict__,
                    "principals": _CountingPrincipals(gen.principals, is_historical=True),
                }
            )
            for gen in recovered.history
        )
        object.__setattr__(recovered, "history", wrapped_history)
        return recovered

    monkeypatch.setattr(instance_mod, "recover_instance", _wrapped_recover)
    reopened = PlaybillInstance.open(instance_root, trust_root=instance.trust_root)
    assert reopened.accepted_coordinate().git_oid == instance.accepted_coordinate().git_oid
    assert historical_daemon_lookups == 0


def test_stage_daemon_successor_key_fsyncs_staged_and_parent_credentials_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os

    from cruxible_core.governance import keys as keys_mod

    cred_dir = tmp_path / "credentials"
    cred_dir.mkdir(mode=0o700)
    fsynced_inodes: list[tuple[int, int]] = []
    real_fsync = os.fsync

    def _recording_fsync(fd: int) -> None:
        st = os.fstat(fd)
        fsynced_inodes.append((st.st_dev, st.st_ino))
        real_fsync(fd)

    monkeypatch.setattr(keys_mod.os, "fsync", _recording_fsync)
    staged = keys_mod.stage_daemon_successor_key(cred_dir)
    staged_dir = cred_dir / DAEMON_STAGED_DIR
    cred_stat = cred_dir.stat()
    staged_stat = staged_dir.stat()
    assert (staged_stat.st_dev, staged_stat.st_ino) in fsynced_inodes
    assert (cred_stat.st_dev, cred_stat.st_ino) in fsynced_inodes
    assert staged.private_key_path.exists() and staged.public_key_path.exists()
