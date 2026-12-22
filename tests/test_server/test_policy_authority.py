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
from cruxible_client.contracts.recompilation import ProposalRecompiled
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
_REVIEWER = {**_GRAPH, PRINCIPAL_ID_HEADER: "reviewer"}


def _signed_review(http: TestClient, url: str, key: Path) -> dict[str, object]:
    response = http.post(
        f"{url}/approval-challenge", json={"signer_id": "reviewer"}, headers=_REVIEWER
    )
    assert response.status_code == 200, response.text
    challenge = response.json()
    signer = LocalEd25519ApprovalSigner.open(
        signer_id="reviewer",
        private_key_path=key,
        expected_public_key=challenge["signer_principal"]["public_key"],
        forbidden_roots=(),
    )
    signed = signer.sign(ApprovalStatement.model_validate(challenge["statement"]))
    return {"attestation": signed.model_dump(mode="json")}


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
    approved = http.post(f"{url}/approvals", json=_signed_review(http, url, key), headers=_REVIEWER)
    assert approved.status_code == 200, approved.text
    assert approved.json()["not_activated"] == "activation_not_permitted", approved.text
    assert http.post(f"{url}/activate", headers=_REVIEWER).status_code == 403
    assert instance.accepted_coordinate() == head
    assert http.post(f"{url}/activate").json()["status"] == "accepted"


def test_graph_approval_returns_the_moved_provider_for_admin_activation(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    from cruxible_client.contracts.authoring.inputs import (
        CaptureContractInput,
        CaptureContractInputRecord,
    )
    from cruxible_client.contracts.write import WriteRequest
    from tests.test_providers.test_single_proposal_pipeline_code import (
        W3CTicket,
        _build_cas_python_bundle,
    )
    from tests.test_server.test_tx_and_plain_reads import _make_sdk

    http, iid, key = playbill_http
    base = f"/api/v1/{iid}"
    cx = _make_sdk(http, iid, tmp_path / "work")
    with cx.tx(because="Seed the pipeline input") as seed:
        seed.add_definitions(
            CaptureContractInput(
                kind="capture_contract",
                capture_contract=CaptureContractInputRecord(
                    name="w3c.feed_raw", shape="http_response", grade="observed"
                ),
            )
        )
        seed.schema(W3CTicket)
    source = b"def reduce_tickets(feed):\n    return []\n"
    cx._client.store_body(iid, source)
    definitions = _build_cas_python_bundle(
        cx,
        provider_name="w3c_move",
        proc_name="w3c.move_pipe",
        line_name="w3c.move_line",
        source_bytes=source,
    )
    proposed = cx._client.write(
        iid, request=WriteRequest(definitions=definitions, because="Review code", accept="never")
    )
    assert proposed.proposal is not None
    pid = proposed.proposal.proposal_id
    url = f"{base}/proposals/{pid}"
    signed = _signed_review(http, url, key)
    moved = http.post(f"{base}/write", json={"because": "Change limits", "definitions": [_RUNTIME]})
    assert moved.json()["status"] == "accepted", moved.text
    instance = get_playbill_manager().get(iid)
    head = instance.accepted_coordinate()
    approved = http.post(f"{url}/approvals", json=signed, headers=_REVIEWER)
    assert approved.status_code == 200, approved.text
    successor = ProposalRecompiled.model_validate(approved.json())
    assert successor.status == "ready_to_activate" and successor.members_identical
    assert successor.proposal_id and successor.proposal_id != pid
    assert instance.accepted_coordinate() == head
    assert successor.candidate_digest is not None
    assert instance.proposal_evidence().read_approvals(successor.candidate_digest) == ()
    target = f"{base}/proposals/{successor.proposal_id}/activate"
    assert http.post(target, headers=_REVIEWER).status_code == 403
    assert instance.accepted_coordinate() == head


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
