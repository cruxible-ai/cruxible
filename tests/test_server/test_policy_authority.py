"""Live policy authority is separate from each frozen candidate's approval law."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from cruxible_client.contracts.attestations import ApprovalStatement
from cruxible_client.contracts.principals import (
    EFFECTIVE_PERMISSION_MODE_HEADER,
    PRINCIPAL_ID_HEADER,
)
from cruxible_client.contracts.proposal_summary import ProposalReviewSummary
from cruxible_core.ledger.signing import LocalEd25519ApprovalSigner
from cruxible_core.runtime.playbill_manager import get_playbill_manager

_APPROVAL = {
    "kind": "approval_policy",
    "approval_policy": {"mode": "independent_approval_required"},
}
_RUNTIME = {
    "kind": "procedure_runtime_policy",
    "procedure_runtime_policy": {"provider_output_bytes_cap": 2097152},
}
_GRAPH = {EFFECTIVE_PERMISSION_MODE_HEADER: "graph_write"}


@pytest.mark.parametrize("definition", [_APPROVAL, _RUNTIME])
def test_policy_authoring_and_activation_are_admin_only(
    playbill_http: tuple[TestClient, str, Path], definition: dict[str, object]
) -> None:
    http, iid, _key = playbill_http
    base = f"/api/v1/{iid}"
    instance = get_playbill_manager().get(iid)
    head = instance.accepted_coordinate()
    admissions = instance.proposal_evidence().list_admissions()
    request = {"because": "Revise governance", "definitions": [definition], "accept": "never"}
    for mode in ("governed_write", "graph_write"):
        for preview in (True, False):
            refused = http.post(
                f"{base}/write",
                json={**request, "dry_run": preview},
                headers={EFFECTIVE_PERMISSION_MODE_HEADER: mode},
            )
            assert refused.status_code == 403, refused.text
            assert "ADMIN" in refused.text
    assert instance.proposal_evidence().list_admissions() == admissions

    submitted = http.post(f"{base}/write", json=request)
    assert submitted.status_code == 200 and submitted.json().get("proposal"), submitted.text
    pid = submitted.json()["proposal"]["proposal_id"]
    url = f"{base}/proposals/{pid}"
    for detail in (False, False, True):
        review = http.post(f"{url}/review", json={"detail": detail}, headers=_GRAPH)
        assert review.status_code == 200, review.text
        assert review.json()["requires_admin"] is True
        if not detail:
            summary = ProposalReviewSummary.model_validate(review.json())
            assert "[ADMIN REQUIRED]" in str(summary)
            assert "executable Provider code" not in str(summary)
    denied = http.post(f"{url}/activate", headers=_GRAPH)
    assert denied.status_code == 403, denied.text
    assert instance.accepted_coordinate() == head
    accepted = http.post(f"{url}/activate")
    assert accepted.status_code == 200 and accepted.json()["status"] == "accepted", accepted.text


def test_graph_approval_cannot_auto_activate_a_policy_downgrade(
    playbill_http: tuple[TestClient, str, Path],
) -> None:
    http, iid, key = playbill_http
    base = f"/api/v1/{iid}"
    tightened = http.post(
        f"{base}/write", json={"because": "Require review", "definitions": [_APPROVAL]}
    )
    assert tightened.json()["status"] == "accepted", tightened.text
    instance = get_playbill_manager().get(iid)
    head = instance.accepted_coordinate()
    downgrade = {
        "because": "Restore solo mode",
        "definitions": [
            {"kind": "approval_policy", "approval_policy": {"mode": "self_approval_allowed"}}
        ],
    }
    assert http.post(f"{base}/write", json=downgrade, headers=_GRAPH).status_code == 403
    submitted = http.post(f"{base}/write", json=downgrade)
    assert submitted.status_code == 200 and submitted.json().get("proposal"), submitted.text
    pid = submitted.json()["proposal"]["proposal_id"]
    url = f"{base}/proposals/{pid}"
    headers = {**_GRAPH, PRINCIPAL_ID_HEADER: "reviewer"}
    challenge = http.post(
        f"{url}/approval-challenge",
        json={"signer_id": "reviewer"},
        headers=headers,
    ).json()
    signer = LocalEd25519ApprovalSigner.open(
        signer_id="reviewer",
        private_key_path=key,
        expected_public_key=challenge["signer_principal"]["public_key"],
        forbidden_roots=(),
    )
    signed = signer.sign(ApprovalStatement.model_validate(challenge["statement"]))
    approved = http.post(
        f"{url}/approvals", json={"attestation": signed.model_dump(mode="json")}, headers=headers
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["not_activated"] == "activation_not_permitted", approved.text
    assert http.post(f"{url}/activate", headers=headers).status_code == 403
    assert instance.accepted_coordinate() == head
    assert http.post(f"{url}/activate").json()["status"] == "accepted"


def test_policy_readmission_requires_admin_before_superseding_source(
    playbill_http: tuple[TestClient, str, Path],
) -> None:
    http, iid, _ = playbill_http
    base = f"/api/v1/{iid}"
    submitted = http.post(
        f"{base}/write",
        json={"because": "Change limits", "definitions": [_RUNTIME], "accept": "never"},
    )
    pid = submitted.json()["proposal"]["proposal_id"]
    moved = http.post(
        f"{base}/write", json={"because": "Require review", "definitions": [_APPROVAL]}
    )
    assert moved.json()["status"] == "accepted", moved.text
    evidence = get_playbill_manager().get(iid).proposal_evidence()
    admissions = evidence.list_admissions()
    for action in ("readmit", "activate"):
        refused = http.post(f"{base}/proposals/{pid}/{action}", json={}, headers=_GRAPH)
        assert refused.status_code == 403, refused.text
        assert evidence.read_withdrawal(pid) is None
        assert evidence.list_admissions() == admissions
