"""End-to-end tests for W4C high-level SDK glue (leases, evidence-only review, source landings)."""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from cruxible_client import Cruxible, cite
from cruxible_client.authoring.approval import ApprovalReviewMismatch
from cruxible_client.authoring.sdk import ProcedureRun
from cruxible_client.contracts import ProcedureRunState, WorkLeasePolicy
from cruxible_client.contracts.principals import PRINCIPAL_ID_HEADER
from cruxible_client.contracts.write import SelfEvidence
from tests.test_server.test_source_summary_disclosure import (
    OPEN_CONTRACT,
    OPEN_PAYLOAD,
    _seed_open_and_restricted_sources,
)
from tests.test_server.test_tx_and_plain_reads import Mitigation, _make_sdk


def test_sdk_work_leases_and_next_display(
    playbill_http: tuple[TestClient, str, Path],
    tmp_path: Path,
) -> None:
    http, iid, _ = playbill_http
    cx = _make_sdk(http, iid, tmp_path / "ws")

    http.headers[PRINCIPAL_ID_HEADER] = "reviewer"
    with cx.tx(because="Queue one proposal for operator review.", accept="never") as tx:
        tx.schema(Mitigation)
    del http.headers[PRINCIPAL_ID_HEADER]

    assert cx.get_work_lease_policy() == WorkLeasePolicy()
    updated = cx.set_work_lease_policy(
        WorkLeasePolicy(default_ttl_seconds=120, max_ttl_seconds=600)
    )
    assert updated == WorkLeasePolicy(default_ttl_seconds=120, max_ttl_seconds=600)
    assert cx.get_work_lease_policy() == updated

    initial = cx.next(skip_workspace_scan=True)
    assert initial.items
    assert initial.leased_count == 0
    item_id = initial.items[0].item_id

    claimed = cx.next_claim(item_id, ttl_seconds=120)
    assert claimed.item_id == item_id
    assert claimed.lease is not None
    assert claimed.lease.principal_id == "operator"
    assert claimed.lease_token is not None

    hidden = cx.next(skip_workspace_scan=True)
    assert hidden.leased_count == 1
    assert all(row.item_id != item_id for row in hidden.items)
    assert "Leased: 1 item hidden by active leases." in str(hidden)

    shown = cx.next(include_claimed=True, skip_workspace_scan=True)
    assert shown.leased_count == 1
    assert shown.include_claimed is True
    matching = [row for row in shown.items if row.item_id == item_id]
    assert len(matching) == 1
    assert matching[0].lease == claimed.lease
    assert "[leased by operator until " in str(shown)
    assert "Leased: 1 item active in queue (included)." in str(shown)
    assert "hidden by active leases." not in str(shown)

    empty_delta = cx.next(
        since_result_digest=shown.result_digest,
        include_claimed=True,
        skip_workspace_scan=True,
    )
    assert empty_delta.is_delta is True and empty_delta.items == ()
    assert empty_delta.leased_count == 1
    assert "No changes since the requested queue digest." in str(empty_delta)
    assert "Leased: 1 item active in queue (included)." in str(empty_delta)

    renewed = cx.next_renew(item_id, ttl_seconds=240, lease_token=claimed.lease_token)
    assert renewed.lease is not None
    assert renewed.lease.acquired_at == claimed.lease.acquired_at

    released = cx.next_release(item_id, lease_token=claimed.lease_token)
    assert released.lease is None

    restored = cx.next(skip_workspace_scan=True)
    assert restored.leased_count == 0
    assert any(row.item_id == item_id for row in restored.items)


def test_sdk_proposal_review_evidence_only_full_and_paged(
    playbill_http: tuple[TestClient, str, Path],
    tmp_path: Path,
) -> None:
    http, iid, _ = playbill_http
    ws = tmp_path / "ws"
    cx = _make_sdk(http, iid, ws)
    (ws / "spec.md").write_text("# Spec\n\nPrimary external citation text.\n", encoding="utf-8")

    prose = "Author opinion that must stay hidden in evidence_only mode."
    rationale = "Persuasive proposal rationale that must stay hidden."
    with cx.tx(because=rationale, accept="never") as tx:
        tx.schema(Mitigation)
        tx.put(Mitigation(id="one", owner="ops", active=True), cite=SelfEvidence(self=prose))
        tx.put(Mitigation(id="two", owner="ops", active=False), cite=cite("spec.md:3"))
    assert tx.receipt and tx.receipt.proposal_id
    handle = cx.proposal(tx.receipt.proposal_id)

    full_default = handle.review()
    full_evidence = handle.review(evidence_only=True)
    assert full_default.details.rationale == rationale
    assert full_evidence.details.rationale is None
    assert rationale not in full_evidence.summary.model_dump_json()
    assert prose not in full_evidence.summary.model_dump_json()
    assert "Primary external citation text." in full_evidence.summary.model_dump_json()
    assert full_evidence.candidate_digest == full_default.candidate_digest

    page1 = handle.review(limit=1, evidence_only=True)
    assert page1.summary.rationale is None
    assert rationale not in page1.summary.model_dump_json()
    assert prose not in page1.summary.model_dump_json()
    assert page1.next_cursor is not None

    with pytest.raises(ApprovalReviewMismatch, match="evidence_only"):
        handle.review(limit=1, cursor=page1.next_cursor, evidence_only=False)

    page2 = handle.review(limit=1, cursor=page1.next_cursor, evidence_only=True)
    assert page2.summary.rationale is None
    assert prose not in page2.summary.model_dump_json()


def test_sdk_sources_landings(
    playbill_http: tuple[TestClient, str, Path],
    tmp_path: Path,
) -> None:
    http, iid, _ = playbill_http
    open_digest, _, _ = _seed_open_and_restricted_sources(http, iid, tmp_path)
    cx = _make_sdk(http, iid, tmp_path / "ws")

    second = cx._client.admit_source_capture(
        iid,
        "src-open",
        {
            "capture_contract": OPEN_CONTRACT,
            "observed_at": "2025-01-01T00:00:00Z",
            "content_base64": base64.b64encode(b'{"v":2}').decode("ascii"),
        },
    )
    page1 = cx.sources.landings("src-open", limit=1)
    assert page1.source_id == "src-open"
    assert len(page1.landings) == 1
    assert page1.landings[0].ref == f"Capture:{second.capture_digest}"
    assert page1.next_cursor is not None

    page2 = cx.sources.landings("src-open", limit=5, cursor=page1.next_cursor)
    assert len(page2.landings) == 1
    assert page2.landings[0].ref == f"Capture:{open_digest}"
    assert page2.landings[0].size == len(OPEN_PAYLOAD)
    assert page2.next_cursor is None


def test_procedure_run_handle_exposes_mandate_name(
    playbill_http: tuple[TestClient, str, Path],
    tmp_path: Path,
) -> None:
    http, iid, _ = playbill_http
    cx: Cruxible = _make_sdk(http, iid, tmp_path / "ws")
    coord = cx.coordinate.model_dump(mode="json")
    raw_state: dict[str, Any] = {
        "run_id": "RUN-0001",
        "mandate_name": "settle-demo",
        "procedure_identity": {"kind": "procedure", "name": "demo"},
        "procedure_artifact_digest": "sha256:" + "1" * 64,
        "bound_coordinate": coord,
        "head_at_admission": coord,
        "lane": "current",
        "evaluation_time": "2026-12-16T00:00:00Z",
        "status": "succeeded",
        "pending_inputs": [],
        "outcomes": [],
        "next_operation": {},
    }
    state = ProcedureRunState.model_validate(raw_state)
    run = ProcedureRun(cx, state)
    assert run.mandate_name == "settle-demo"
