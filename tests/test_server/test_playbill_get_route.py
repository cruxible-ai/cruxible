"""POST /get serves the get read and its coded refusals."""

from __future__ import annotations

import base64
from pathlib import Path

from fastapi.testclient import TestClient

from cruxible_client.contracts.attestations import ApprovalStatement
from cruxible_client.contracts.documents import DocumentAuthority, DocumentLifecycle, DocumentShell
from cruxible_core.ledger.signing import LocalEd25519ApprovalSigner
from tests.test_server.test_playbill_procedure_measurements import (  # noqa: F401
    owned_playbill_http,
)

_BODY = b"# Design\n\nServed through get.\n"


def _accept_document(client: TestClient, instance_id: str, key: Path) -> None:
    stored = client.post(
        f"/api/v1/{instance_id}/bodies",
        json={"content_base64": base64.b64encode(_BODY).decode("ascii")},
    )
    assert stored.status_code == 200, stored.text
    shell = DocumentShell(
        identity="document:design",
        document_kind="design",
        title="Cruxible design",
        media_type="text/markdown",
        body_digest=stored.json()["digest"],
        authority=DocumentAuthority(required_tier="graph_write"),
        governance_scope=("project:playbill",),
        lifecycle=DocumentLifecycle(revision=1),
    )
    proposed = client.post(
        f"/api/v1/{instance_id}/documents/proposals",
        json={
            "shell": shell.model_dump(mode="json"),
            "proposal_name": "design",
            # This test walks the explicit approve and activate lifecycle.
            "accept": "never",
        },
    )
    assert proposed.status_code == 200, proposed.text
    proposal_id = proposed.json()["proposal"]["admission"]["proposal_id"]
    challenge = client.post(
        f"/api/v1/{instance_id}/proposals/{proposal_id}/approval-challenge",
        json={"signer_id": "reviewer", "include_body": True},
    ).json()
    signer = LocalEd25519ApprovalSigner.open(
        signer_id="reviewer",
        private_key_path=key,
        expected_public_key=challenge["signer_principal"]["public_key"],
        forbidden_roots=(),
    )
    attestation = signer.sign(ApprovalStatement.model_validate(challenge["statement"]))
    approved = client.post(
        f"/api/v1/{instance_id}/proposals/{proposal_id}/approvals",
        json={"attestation": attestation.model_dump(mode="json")},
    )
    assert approved.status_code == 200, approved.text
    activated = approved.json()["activation"]
    assert activated["status"] == "accepted", approved.text


def test_get_serves_cards_details_and_coded_refusals(
    playbill_http: tuple[TestClient, str, Path],
) -> None:
    client, instance_id, key = playbill_http
    _accept_document(client, instance_id, key)
    url = f"/api/v1/{instance_id}/get"

    card = client.post(url, json={"ref": "Document:design"})
    body = client.post(
        url, json={"ref": "document:design", "detail": "body", "range": {"start": 0, "end": 8}}
    )
    missing = client.post(url, json={"ref": "Document:desig"})
    unsupported = client.post(url, json={"ref": "Document:design", "detail": "evidence"})
    why = client.post(url, json={"ref": "Document:design", "detail": "why"})
    malformed = client.post(url, json={"ref": "Document:design", "range": {"start": 0, "end": 8}})

    assert card.status_code == 200, card.text
    payload = card.json()
    assert payload["kind"] == "document" and payload["ref"] == "Document:design"
    assert payload["card"]["title"] == "Cruxible design"
    assert payload["card"]["size"] == len(_BODY)
    # Absent sections are omitted, not null.
    assert "evidence" not in payload and "proof" not in payload
    # A summary names its coordinate compactly; the full one only when asked.
    assert set(payload["coordinate"]) == {"git_oid", "generation"}
    assert len(payload["coordinate"]["git_oid"]) == 12
    assert "accepted_coordinate" not in payload and "truncated" not in payload
    pinned = client.post(url, json={"ref": "Document:design", "full_coordinate": True}).json()
    proof = client.post(url, json={"ref": "Document:design", "detail": "proof"}).json()
    assert pinned["accepted_coordinate"] == proof["accepted_coordinate"]
    assert pinned["accepted_coordinate"]["git_oid"].startswith(payload["coordinate"]["git_oid"])
    assert body.status_code == 200, body.text
    assert body.json()["body"]["text"] == _BODY[:8].decode()

    assert missing.status_code == 404, missing.text
    refusal = missing.json()
    assert refusal["error_code"] == "cruxible.get.ref_not_found"
    assert refusal["context"]["candidates"] == ["Document:design"]
    assert refusal["repair"] == {
        "operation": "cruxible.get",
        "arguments": {"ref": "Document:design"},
    }
    assert "nearest: Document:design" in refusal["message"]

    # A Document explains why it is accepted; with body permission (the
    # default admin tier here) its source maps onto its body.
    assert why.status_code == 200, why.text
    assert why.json()["why"]["source_mapping"] is not None
    assert unsupported.status_code == 400, unsupported.text
    assert unsupported.json()["error_code"] == "cruxible.get.detail_unsupported"
    assert unsupported.json()["context"]["allowed"] == [
        "summary",
        "why",
        "history",
        "proof",
        "body",
    ]
    assert malformed.status_code == 422, malformed.text
    assert any("range applies only to detail" in item for item in malformed.json()["errors"])


def test_get_slot_ref_over_http_serves_claim_details_and_records_ledger_paths(
    owned_playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    monkeypatch: object,
) -> None:
    """``kind/id#field`` works over HTTP across evidence/why/proof/summary/dependents."""

    import pytest

    from cruxible_client.contracts.claims import claim_path
    from cruxible_core.governance.keys import GeneratedKeyMaterial
    from cruxible_core.runtime import playbill_api
    from cruxible_core.runtime.playbill_manager import get_playbill_manager
    from tests.core_support._knowledge_loop_support import seed_claims_into

    assert isinstance(monkeypatch, pytest.MonkeyPatch)
    client, instance_id, key = owned_playbill_http
    instance = get_playbill_manager().get(instance_id)
    reviewer = instance._recovered.head.principals.require_active("reviewer")  # noqa: SLF001
    seed_claims_into(
        instance,
        GeneratedKeyMaterial(
            principal=reviewer, private_key_path=key, public_key_path=key.with_suffix(".pub")
        ),
    )

    recorded: list[tuple[str, tuple[str, ...]]] = []
    orig_record = playbill_api._record_consumed_paths

    def _spy(
        inst_id: str,
        *,
        operation: str,
        coordinate: object,
        paths: tuple[str, ...],
    ) -> None:
        recorded.append((operation, paths))
        orig_record(inst_id, operation=operation, coordinate=coordinate, paths=paths)  # type: ignore[arg-type]

    monkeypatch.setattr(playbill_api, "_record_consumed_paths", _spy)

    url = f"/api/v1/{instance_id}/get"
    slot_ref = "project.work_item/wi-42#status"

    # Subject-level slot details: summary, dependents, history.
    summary = client.post(url, json={"ref": slot_ref, "detail": "summary"})
    assert summary.status_code == 200, summary.text
    assert summary.json()["kind"] == "subject" and summary.json()["ref"] == slot_ref

    dependents = client.post(url, json={"ref": slot_ref, "detail": "dependents"})
    assert dependents.status_code == 200, dependents.text
    assert dependents.json()["kind"] == "subject" and dependents.json()["ref"] == slot_ref

    history = client.post(url, json={"ref": slot_ref, "detail": "history"})
    assert history.status_code == 200, history.text

    # Claim-level slot details: evidence, why, proof (previously crashed with ClaimFormatError).
    evidence = client.post(url, json={"ref": slot_ref, "detail": "evidence"})
    assert evidence.status_code == 200, evidence.text
    ev_body = evidence.json()
    assert ev_body["kind"] == "claim" and ev_body["ref"] == slot_ref
    assert ev_body["evidence"]["value"] == "ready"

    why = client.post(url, json={"ref": slot_ref, "detail": "why"})
    assert why.status_code == 200, why.text
    why_body = why.json()
    assert why_body["kind"] == "claim" and why_body["ref"] == slot_ref
    short_claim_id = why_body["why"]["claim"]["envelope"]["identity"].removeprefix("Claim:")

    proof = client.post(url, json={"ref": slot_ref, "detail": "proof"})
    assert proof.status_code == 200, proof.text
    proof_body = proof.json()
    assert proof_body["kind"] == "claim" and proof_body["ref"] == slot_ref
    claim_id = proof_body["proof"]["envelope"]["identity"].removeprefix("Claim:")
    assert claim_id.startswith(short_claim_id) and len(short_claim_id) == len("CLM-") + 12

    # Consumption logs the exact ledger paths (no "#status" suffix, real claim_path).
    expected_subject_path = "subjects/project.work_item/wi-42.json"
    expected_claim_path = claim_path(claim_id)
    assert recorded == [
        ("playbill.subject.get", (expected_subject_path,)),
        ("playbill.subject.get", (expected_subject_path,)),
        ("playbill.claim.get", (expected_claim_path,)),
        ("playbill.claim.get", (expected_claim_path,)),
        ("playbill.claim.get", (expected_claim_path,)),
    ]
