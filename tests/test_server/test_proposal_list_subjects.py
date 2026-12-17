"""Decision Deck metadata is a page of index lookups, independent of review."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from cruxible_core.proposals.proposal_evidence import ProposalEvidenceStore
from tests.test_server.test_tx_and_plain_reads import Mitigation, Premise, _make_sdk


def test_list_summarizes_open_claim_subjects_without_review(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    http, iid, _ = playbill_http
    cx = _make_sdk(http, iid, tmp_path / "work")
    with cx.tx(because="Install two kinds.") as seed:
        seed.schema(Mitigation, Premise)
    cx.refresh()
    with cx.tx(because="Draft multiple fields on three subjects.", accept="never") as tx:
        tx.put(Mitigation(id="m1", owner="sales", active=True))
        tx.put(Mitigation(id="m2", owner="ops", active=False))
        tx.put(Premise(id="p1", statement="New premise", valid=True))
    assert tx.receipt and tx.receipt.proposal_id

    def unexpected(*args: object, **kwargs: object) -> None:
        raise AssertionError("listing indexed subjects opened a candidate")

    monkeypatch.setattr(ProposalEvidenceStore, "read_candidate", unexpected)
    page = cx._client.list_proposals(iid, status="open")
    card = next(x for x in page.entries if x.proposal_id == tx.receipt.proposal_id)
    assert card.actor_id == "operator" and card.admitted_at and card.status == "open"
    assert card.affected_subject_count == 3
    assert card.affected_subject_kinds == ("mitigation", "premise")
    closed = cx._client.list_proposals(iid, status="settled")
    assert closed.entries
    for entry in closed.entries:
        assert "affected_subject_count" not in entry.model_dump()
        assert "affected_subject_kinds" not in entry.model_dump()
