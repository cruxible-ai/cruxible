"""End-to-end tests for W3A-1 sdk-attestation-signer-parity.

Verifies the public top-level Claim attestation signer (``cx.attestation_signer()``
and top-level ``cruxible_client`` exports), defaulted ``signer=`` on ``cx.attest(...)``,
uncontended ``(Ref(Model, id), field=...)`` resolution, contended-slot refusal with
``CLM-...`` disambiguation guidance, strict separation from ``cx.signer()``, and
real local Ed25519 signing + submission + readback without importing ``advanced``.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path
from typing import ClassVar, Literal

import pytest
from fastapi.testclient import TestClient

from cruxible_client import (
    ClaimAttestationSigner,
    Cruxible,
    CruxibleClient,
    LocalClaimAttestationKeyUnavailable,
    LocalEd25519ClaimAttestationSigner,
    Ref,
    Subject,
)
from cruxible_client.contracts.errors import ReadRefusalError
from cruxible_core.governance.keys import generate_client_principal_key
from cruxible_core.runtime.permissions import reset_permissions
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from cruxible_core.server.app import create_app
from cruxible_core.server.credentials import reset_runtime_credential_store
from cruxible_core.server.registry import get_registry, reset_registry


class Waiver(Subject):
    kind: ClassVar[str] = "w3a_att.waiver"
    status: Literal["active", "revoked"] | None = None
    tags: list[str] = []


@pytest.fixture
def attestation_sdk_world(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Initialized HTTP daemon with an operator principal key outside workspace and state root."""
    state = tmp_path / "server-state"
    monkeypatch.setenv("CRUXIBLE_STATE_ROOT", str(state))
    monkeypatch.delenv("CRUXIBLE_SERVER_AUTH", raising=False)
    monkeypatch.delenv("CRUXIBLE_SERVER_TOKEN", raising=False)
    monkeypatch.delenv("CRUXIBLE_PRINCIPAL_KEY", raising=False)
    monkeypatch.delenv("CRUXIBLE_PRINCIPAL_ID", raising=False)
    reset_permissions()
    reset_registry()
    reset_runtime_credential_store()
    get_playbill_manager().clear()
    registered = get_registry().create_governed_instance_with_id("inst_w3a_att")
    instance_id = registered.record.instance_id
    managed = Path(registered.record.location)
    owner = generate_client_principal_key(
        tmp_path / "owner-custody",
        principal_id="operator",
        kind="ordinary",
        forbidden_roots=(managed, state),
    )
    reviewer = generate_client_principal_key(
        tmp_path / "reviewer-custody",
        principal_id="reviewer",
        kind="ordinary",
        forbidden_roots=(managed, state),
    )
    workspace = tmp_path / "ws"
    workspace.mkdir(parents=True, exist_ok=True)
    with TestClient(create_app()) as http_client:
        initialized = http_client.post(
            f"/api/v1/{instance_id}/init",
            json={
                "require_independent_approval": False,
                "principals": [
                    owner.principal.model_dump(mode="json"),
                    reviewer.principal.model_dump(mode="json"),
                ],
            },
        )
        assert initialized.status_code == 200, initialized.text
        transport = CruxibleClient(base_url="http://testserver")
        transport._client._client = http_client  # type: ignore[attr-defined]  # noqa: SLF001
        cx = Cruxible._from_client(  # noqa: SLF001
            transport,
            instance_id=instance_id,
            workspace=workspace,
            clock=lambda: datetime(2026, 12, 14, 12, tzinfo=UTC),
        )
        with cx.tx(because="Seed waiver vocabulary and initial Claims") as tx:
            tx.schema(Waiver)
            tx.put(Waiver(id="adv-1", status="active", tags=["sec", "release"]))
        assert tx.receipt is not None and tx.receipt.status == "accepted"
        yield cx, owner, reviewer, workspace, state
    get_playbill_manager().clear()
    reset_runtime_credential_store()
    reset_registry()
    reset_permissions()


def test_attestation_signer_parity_default_and_slot_disambiguation(
    attestation_sdk_world,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real local signing via top-level API, default signer=, (Ref, field=), and readback."""
    cx, owner, reviewer, workspace, state = attestation_sdk_world

    # 1. Explicit key lookup returns the public LocalEd25519ClaimAttestationSigner.
    explicit_signer = cx.attestation_signer("operator", key=owner.private_key_path)
    assert isinstance(explicit_signer, LocalEd25519ClaimAttestationSigner)
    assert explicit_signer.signer == "operator"
    assert explicit_signer.signing_key_id == owner.principal.public_key_digest
    assert explicit_signer.public_key == owner.principal.public_key
    assert not hasattr(explicit_signer, "sign")  # distinct from ApprovalSigner

    # 2. Strict distinction from proposal ApprovalSigner (`cx.signer()`).
    approval_signer = cx.signer("operator", key=owner.private_key_path)
    with pytest.raises(TypeError, match="ClaimAttestationSigner.*ApprovalSigner"):
        cx.attest(
            Ref(Waiver, "adv-1"),
            field="status",
            stance="support",
            signer=approval_signer,  # type: ignore[arg-type]
        )

    # 3. Default `signer=` uses cx.attestation_signer() from environment (`CRUXIBLE_PRINCIPAL_KEY`).
    monkeypatch.setenv("CRUXIBLE_PRINCIPAL_KEY", str(owner.private_key_path))
    monkeypatch.setenv("CRUXIBLE_PRINCIPAL_ID", "operator")
    default_signer: ClaimAttestationSigner = cx.attestation_signer()
    assert default_signer.signer == "operator"
    assert default_signer.signing_key_id == owner.principal.public_key_digest

    # 4. Uncontended `(Ref(Model, id), field=...)` lookup with defaulted signer= signs, appends,
    # and reads back via `cx.get(..., detail="evidence")`.
    first = cx.attest(
        Ref(Waiver, "adv-1"),
        field="status",
        stance="support",
        because="Verified active waiver directly against current runbook.",
    )
    assert first.tag == "playbill-claim-attestation-append-result-v1"
    assert first.partition_sequence == 1

    # Explicit signer= on examined_existing is idempotent across retries.
    second = cx.attest(
        Ref(Waiver, "adv-1"),
        field="status",
        stance="support",
        signer=explicit_signer,
    )
    assert second.partition_sequence == 2
    retry = cx.attest(
        Ref(Waiver, "adv-1"),
        field="status",
        stance="support",
        signer=explicit_signer,
    )
    assert retry.partition_sequence == second.partition_sequence

    # Readback confirms the real signed attestations are persisted on the Claim.
    status_claim = cx.get(Waiver, "adv-1").claims("status")[0]
    evidence_card = cx.get(status_claim.claim_id, detail="evidence")
    attestations = evidence_card.value.attestations  # type: ignore[attr-defined]
    assert len(attestations) == 2
    assert all(a.principal == "operator" and a.stance == "support" for a in attestations)
    assert {a.basis for a in attestations} == {"new_capture", "examined_existing"}

    # 5. Contended / multi-claim slot (`tags` has 2 live Claims) refuses and lists CLM-... IDs.
    with pytest.raises(ReadRefusalError) as contended_err:
        cx.attest(Ref(Waiver, "adv-1"), field="tags", stance="support")
    assert contended_err.value.error_code == "cruxible.get.ref_ambiguous"
    assert len(contended_err.value.candidates) == 2
    assert all(c.startswith("CLM-") for c in contended_err.value.candidates)
    assert "CLM-" in str(contended_err.value)
    assert "cx.attest(" in (contended_err.value.context.get("repair_line") or "")

    # Disambiguating with a listed explicit CLM-... ID succeeds!
    target_claim_id = contended_err.value.candidates[0]
    disambiguated = cx.attest(target_claim_id, stance="support")
    assert disambiguated.partition_sequence == 1

    # Explicit ClaimRef also works cleanly.
    claim_card = cx.get(target_claim_id)
    from_claim_ref = cx.attest(claim_card.ref, stance="support")
    assert from_claim_ref.partition_sequence == disambiguated.partition_sequence

    # 6. Custody & validation guards.
    ws_key = workspace / "leaked.ed25519"
    ws_key.write_bytes(owner.private_key_path.read_bytes())
    os.chmod(ws_key, 0o600)
    with pytest.raises(LocalClaimAttestationKeyUnavailable, match="forbidden root"):
        cx.attestation_signer("operator", key=ws_key)

    state_key = state / "leaked-state.ed25519"
    state_key.write_bytes(owner.private_key_path.read_bytes())
    os.chmod(state_key, 0o600)
    with pytest.raises(LocalClaimAttestationKeyUnavailable, match="forbidden root"):
        cx.attestation_signer("operator", key=state_key)

    with pytest.raises(ValueError, match="requires field="):
        cx.attest(Ref(Waiver, "adv-1"), stance="support")
    with pytest.raises(TypeError, match="Waiver has no field 'missing'"):
        cx.attest(Ref(Waiver, "adv-1"), field="missing", stance="support")
    with pytest.raises(ValueError, match="field= cannot be combined with a ClaimRef"):
        cx.attest(claim_card.ref, field="tags", stance="support")

    # Wrong key for the authenticated actor refuses before signing anything.
    wrong_signer = cx.attestation_signer("reviewer", key=reviewer.private_key_path)
    with pytest.raises(ValueError, match="differs from the authenticated caller"):
        cx.attest(Ref(Waiver, "adv-1"), field="status", stance="support", signer=wrong_signer)
