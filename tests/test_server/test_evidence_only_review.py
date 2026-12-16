"""Evidence-only review is a presentation choice across HTTP and MCP."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from cruxible_client import cite
from cruxible_client.contracts.proposal_summary import ProposalReviewSummary
from cruxible_client.contracts.write import SelfEvidence
from cruxible_core.mcp import handlers
from tests.test_server.test_tx_and_plain_reads import Mitigation, _make_sdk


def test_evidence_only_review(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    http, instance_id, _ = playbill_http
    ws = tmp_path / "workspace"
    cx = _make_sdk(http, instance_id, ws)
    (ws / "spec.md").write_text("# Policy\n\nIndependent file evidence.\n")
    prose = "A persuasive personal opinion that should never bias a reviewer."
    rationale = "I am certain you will approve this."
    with cx.tx(because=rationale, accept="never") as tx:
        tx.schema(Mitigation)
        tx.put(Mitigation(id="one", owner="ops", active=True), cite=SelfEvidence(self=prose))
        tx.put(Mitigation(id="two", owner="ops", active=False), cite=cite("spec.md:3"))
    assert tx.receipt and tx.receipt.proposal_id
    proposal = tx.receipt.proposal_id
    client = cx._client
    monkeypatch.setattr(handlers, "_get_client", lambda: client)
    for detail in (False, True):
        default = client.review_proposal(instance_id, proposal, detail=detail)
        filtered = handlers.handle_playbill_review(
            instance_id, proposal, include_body=None, groups=True, detail=detail, evidence_only=True
        )
        assert default.rationale and rationale in default.model_dump_json()
        assert filtered.rationale is None
        assert rationale not in filtered.model_dump_json()
        assert prose not in filtered.model_dump_json()
        assert filtered.blast_radius == default.blast_radius
        assert filtered.candidate_digest == default.candidate_digest
        if isinstance(default, ProposalReviewSummary):
            assert isinstance(filtered, ProposalReviewSummary)
            assert prose in default.model_dump_json()
            assert "Independent file evidence." in filtered.model_dump_json()
            assert filtered.approval_requirements == default.approval_requirements
            assert [x.change for x in default.changes] == [x.change for x in filtered.changes]
            assert "self_source" in filtered.model_dump_json()
        else:
            assert not isinstance(filtered, ProposalReviewSummary)
            assert default.members == filtered.members
            assert default.governance == filtered.governance
        again = client.review_proposal(instance_id, proposal, detail=detail, evidence_only=False)
        assert again.model_dump_json() == default.model_dump_json()
