"""Core 0.8 W4B tests for ``dev.roadmap_item/sdk-bounded-proposal-review``.

Covers bounded page-by-page SDK proposal review and ``dev.law/per-change-cost-invariant-at-scale``:
- Page-by-page iteration across value changes and definitions without downloading full proposals
- Preserving zero-arg ``proposal.review()`` (W4A ``resolved`` + ``policy_deltas``)
- Locking exact ``candidate_digest`` across pages and refusing mixed/moved candidates
- Preserving cryptographic & governance approval safeguards for both ``reviewed=page`` and
  ``candidate_digest=page.candidate_digest``
- Two-size bounded-cost scale regression (20 vs 200 changes, fixed page ``limit=10``) measuring
  ``sql_vm_steps``, ``sql_statements``, ``git_blob_reads``, ``payload_bytes``, and ``python_calls``
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal

import pytest
from fastapi.testclient import TestClient

from cruxible_client import (
    ClaimPolicy,
    Cruxible,
    Field,
    ResolvedReviewedProposal,
    ReviewedProposalPage,
    Subject,
)
from cruxible_client.authoring.approval import ApprovalReviewMismatch
from cruxible_client.contracts.cas_contracts import BodyAccessContext
from cruxible_client.contracts.errors import ReviewedCandidateChanged
from cruxible_client.contracts.write import SelfEvidence, SetChange, WriteRequest
from cruxible_client.transport.http import CruxibleClient
from cruxible_core.runtime.playbill_api import get_playbill_manager
from cruxible_core.service.proposals import summary as summary_mod
from cruxible_core.service.proposals.summary import service_review_summary
from tests.test_scale._counters import (
    HttpPayloadCounter,
    counting,
    measure_python_calls,
    trace_sqlite,
)
from tests.test_server.conftest import _fresh_playbill_http


class RecordItem(Subject):
    kind = "w4b.rec"
    status: Annotated[
        Literal["open", "closed"] | None,
        Field(policy=ClaimPolicy(conflict_result="refuse")),
    ] = None


def _make_world(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    require_independent_approval: bool = False,
) -> tuple[Any, TestClient, Cruxible, CruxibleClient, str, Path, Path]:
    gen = _fresh_playbill_http(
        tmp_path / "server",
        monkeypatch,
        require_independent_approval=require_independent_approval,
    )
    test_client, instance_id, reviewer_key = next(gen)
    http_client = CruxibleClient(base_url="http://testserver")
    http_client._client._client = test_client  # type: ignore[attr-defined]  # noqa: SLF001
    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    cx = Cruxible._from_client(  # noqa: SLF001
        http_client,
        instance_id=instance_id,
        workspace=workspace,
        clock=lambda: datetime(2026, 12, 14, 12, 0, tzinfo=UTC),
    )
    return gen, test_client, cx, http_client, instance_id, workspace, reviewer_key


def _close_world(gen: Any) -> None:
    try:
        next(gen)
    except StopIteration:
        pass


def test_bounded_proposal_review_paging_and_zero_arg_compatibility(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gen, _tc, cx, http_client, instance_id, _ws, _key = _make_world(tmp_path, monkeypatch)
    try:
        with cx.tx(because="Seed RecordItem schema") as tx:
            tx.schema(RecordItem)

        # Create a proposal with 15 subjects (subject + id claim + status claim = 45 changes).
        changes = tuple(
            SetChange(subject=f"w4b.rec/r-{i:03d}", field="status", value="open") for i in range(15)
        )
        outcome = http_client.write(
            instance_id,
            request=WriteRequest(
                changes=changes, because="Batch create 15 records", accept="never"
            ),
        )
        assert outcome.proposal is not None
        proposal = cx.proposal(outcome.proposal.proposal_id)

        # Zero-arg review() preserves full ResolvedReviewedProposal behavior.
        full = proposal.review()
        assert isinstance(full, ResolvedReviewedProposal)
        assert full.candidate_digest.startswith("sha256:")

        # Paged review iterates through every change with limit=10 and locks candidate_digest.
        page1 = proposal.review(limit=10)
        assert isinstance(page1, ReviewedProposalPage)
        assert page1.proposal_id == outcome.proposal.proposal_id
        assert page1.candidate_digest == full.candidate_digest
        assert page1.change_count == 45
        assert len(page1.changes) == 10
        assert page1.truncated is True
        assert page1.next_cursor is not None
        assert page1.items == (*page1.changes, *page1.definitions)
        assert str(page1)

        collected_changes = list(page1.changes)
        collected_defs = list(page1.definitions)
        cursor = page1.next_cursor
        pages_seen = 1
        while cursor is not None:
            nxt = proposal.review(
                limit=10,
                cursor=cursor,
                candidate_digest=page1.candidate_digest,
            )
            assert isinstance(nxt, ReviewedProposalPage)
            assert nxt.candidate_digest == page1.candidate_digest
            assert nxt.proposal_id == page1.proposal_id
            collected_changes.extend(nxt.changes)
            collected_defs.extend(nxt.definitions)
            cursor = nxt.next_cursor
            pages_seen += 1

        assert pages_seen == 5  # 10 + 10 + 10 + 10 + 5 = 45
        assert len(collected_changes) == 45
        # Every change is distinct (no duplicates across page boundaries).
        seen_keys = [
            (ch.change.op, ch.change.subject, ch.change.field, ch.change.claim)
            for ch in collected_changes
        ]
        assert len(seen_keys) == len(set(seen_keys))
        assert len(collected_defs) == page1.definition_count

        # Zero-arg review() with W4A policy_deltas still works on a schema revision proposal.
        class RecordItemEdited(Subject):
            kind = "w4b.rec"
            status: Annotated[
                Literal["open", "closed"] | None,
                Field(policy=ClaimPolicy(conflict_result="unresolved")),
            ] = None

        with cx.tx(because="Relax conflict policy", accept="never") as tx_schema:
            tx_schema.schema(RecordItemEdited)
        assert tx_schema.receipt is not None and tx_schema.receipt.proposal_id is not None
        schema_prop = cx.proposal(tx_schema.receipt.proposal_id)
        schema_full = schema_prop.review()
        assert isinstance(schema_full, ResolvedReviewedProposal)
        assert "w4b.rec.status" in schema_full.resolved
        assert any(
            d.field == "resolution_policy.conflict_result" for d in schema_full.policy_deltas
        )

        schema_page = schema_prop.review(limit=5)
        assert isinstance(schema_page, ReviewedProposalPage)
        assert schema_page.candidate_digest == schema_full.candidate_digest
        assert schema_page.definition_count >= 1
        assert len(schema_page.definitions) == schema_page.definition_count
        assert schema_page.next_cursor is None
    finally:
        _close_world(gen)


def test_bounded_proposal_review_refuses_mixed_candidates_and_bad_cursors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gen, _tc, cx, http_client, instance_id, _ws, _key = _make_world(tmp_path, monkeypatch)
    try:
        with cx.tx(because="Seed schema") as tx:
            tx.schema(RecordItem)

        def _make_prop(tag: str) -> Any:
            changes = tuple(
                SetChange(subject=f"w4b.rec/{tag}-{i:02d}", field="status", value="open")
                for i in range(6)
            )
            out = http_client.write(
                instance_id,
                request=WriteRequest(changes=changes, because=f"Propose {tag}", accept="never"),
            )
            assert out.proposal is not None
            return cx.proposal(out.proposal.proposal_id)

        prop_a = _make_prop("alpha")
        prop_b = _make_prop("beta")

        page_a1 = prop_a.review(limit=5)
        page_b1 = prop_b.review(limit=5)
        assert page_a1.next_cursor is not None
        assert page_a1.candidate_digest != page_b1.candidate_digest

        # 1. Wrong candidate_digest on page 1 refuses with ReviewedCandidateChanged.
        with pytest.raises(ReviewedCandidateChanged) as mismatch_p1:
            prop_a.review(limit=5, candidate_digest=page_b1.candidate_digest)
        assert mismatch_p1.value.reviewed_candidate_digest == page_b1.candidate_digest
        assert mismatch_p1.value.current_candidate_digest == page_a1.candidate_digest

        # 2. Wrong candidate_digest on zero-arg review() also refuses loudly.
        with pytest.raises(ReviewedCandidateChanged):
            prop_a.review(candidate_digest=page_b1.candidate_digest)

        # 3. Cursor from proposal A passed to proposal B refuses immediately (client-side).
        with pytest.raises(ApprovalReviewMismatch, match="mixed proposals or candidates"):
            prop_b.review(limit=5, cursor=page_a1.next_cursor)

        # 4. Cursor from proposal A paired with proposal B's candidate_digest refuses immediately.
        with pytest.raises(ApprovalReviewMismatch, match="mixed candidates"):
            prop_a.review(
                limit=5,
                cursor=page_a1.next_cursor,
                candidate_digest=page_b1.candidate_digest,
            )

        # 5. Simulated server-side candidate drift between page 1 and page 2 refuses loudly!
        real_review = cx._client.review_proposal

        def _drifted_review(*args: Any, **kwargs: Any) -> Any:
            summary = real_review(*args, **kwargs)
            return summary.model_copy(update={"candidate_digest": page_b1.candidate_digest})

        monkeypatch.setattr(cx._client, "review_proposal", _drifted_review)
        with pytest.raises(ReviewedCandidateChanged) as drifted:
            prop_a.review(
                limit=5,
                cursor=page_a1.next_cursor,
                candidate_digest=page_a1.candidate_digest,
            )
        assert drifted.value.reviewed_candidate_digest == page_a1.candidate_digest
        assert drifted.value.current_candidate_digest == page_b1.candidate_digest

        # 6. Malformed cursor, malformed digest, and invalid limits refuse cleanly.
        monkeypatch.setattr(cx._client, "review_proposal", real_review)
        with pytest.raises(ApprovalReviewMismatch, match="Invalid proposal review cursor"):
            prop_a.review(limit=5, cursor="not-valid-base64!!!")
        with pytest.raises(ApprovalReviewMismatch, match="sha256:<64 lowercase hex>"):
            prop_a.review(limit=5, candidate_digest="not-a-digest")
        for bad_limit in (0, -5, True, 999):
            with pytest.raises(ValueError, match="review\\(\\) limit"):
                prop_a.review(limit=bad_limit)  # type: ignore[arg-type]
    finally:
        _close_world(gen)


def test_bounded_proposal_review_preserves_approval_safeguards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both ``reviewed=page`` and ``candidate_digest=page.candidate_digest`` enforce binding."""
    gen, test_client, cx, http_client, instance_id, workspace, reviewer_key = _make_world(
        tmp_path, monkeypatch, require_independent_approval=True
    )
    try:
        signer = cx.signer("reviewer", key=reviewer_key)

        # Seed schema (requires reviewer approval under require_independent_approval=True).
        with cx.tx(because="Seed RecordItem schema", accept="never") as tx_schema:
            tx_schema.schema(RecordItem)
        assert tx_schema.receipt is not None and tx_schema.receipt.proposal_id is not None
        schema_prop = cx.proposal(tx_schema.receipt.proposal_id)
        schema_page = schema_prop.review(limit=5)
        schema_receipt = schema_prop.approve(signer=signer, reviewed=schema_page)
        assert schema_receipt.activation is not None

        # Proposal 1: approve via `reviewed=page1`.
        with cx.tx(because="Propose rec-1", accept="never") as tx1:
            tx1.put(RecordItem(id="rec-1", status="open"))
        assert tx1.receipt is not None and tx1.receipt.proposal_id is not None
        prop1 = cx.proposal(tx1.receipt.proposal_id)
        p1_page = prop1.review(limit=2)
        assert isinstance(p1_page, ReviewedProposalPage)

        # Proposal 2: approve via `candidate_digest=page.candidate_digest`.
        with cx.tx(because="Propose rec-2", accept="never") as tx2:
            tx2.put(RecordItem(id="rec-2", status="closed"))
        assert tx2.receipt is not None and tx2.receipt.proposal_id is not None
        prop2 = cx.proposal(tx2.receipt.proposal_id)
        p2_page = prop2.review(limit=2)

        # Safeguard 1: missing both reviewed and candidate_digest refuses.
        with pytest.raises(ApprovalReviewMismatch, match="requires either reviewed"):
            prop1.approve(signer=signer)

        # Safeguard 2: page from prop2 cannot approve prop1.
        with pytest.raises(ApprovalReviewMismatch, match="different SDK session"):
            prop1.approve(signer=signer, reviewed=p2_page)

        # Safeguard 3: page from a different SDK session cannot approve prop1.
        other_http = CruxibleClient(base_url="http://testserver")
        other_http._client._client = test_client  # type: ignore[attr-defined]  # noqa: SLF001
        other_cx = Cruxible._from_client(other_http, instance_id=instance_id, workspace=workspace)  # noqa: SLF001
        other_page = other_cx.proposal(prop1.proposal_id).review(limit=2)
        with pytest.raises(ApprovalReviewMismatch, match="different SDK session"):
            prop1.approve(signer=signer, reviewed=other_page)

        # Safeguard 4: conflicting reviewed + candidate_digest refuses.
        with pytest.raises(ApprovalReviewMismatch, match="disagrees with candidate_digest"):
            prop1.approve(
                signer=signer,
                reviewed=p1_page,
                candidate_digest=p2_page.candidate_digest,
            )

        # Safeguard 5: wrong candidate_digest refuses without signing.
        with pytest.raises(ReviewedCandidateChanged):
            prop1.approve(signer=signer, candidate_digest=p2_page.candidate_digest)

        # Approve & land prop1 via reviewed=p1_page.
        r1 = prop1.approve(signer=signer, reviewed=p1_page)
        assert r1.activation is not None
        assert cx.get(RecordItem, "rec-1").status == "open"

        # Now accepted state moved since prop2 was proposed -> approving prop2 bound to
        # its old candidate_digest MUST refuse with ReviewedCandidateChanged (recompiled)!
        with pytest.raises(ReviewedCandidateChanged) as stale_err:
            prop2.approve(signer=signer, candidate_digest=p2_page.candidate_digest)
        successor_id = stale_err.value.current_proposal_id
        assert successor_id != prop2.proposal_id

        # Review the recompiled successor by page and approve via candidate_digest=!
        succ_prop = cx.proposal(successor_id)
        succ_page = succ_prop.review(limit=2)
        r2 = succ_prop.approve(signer=signer, candidate_digest=succ_page.candidate_digest)
        assert r2.activation is not None
        assert cx.get(RecordItem, "rec-2").status == "closed"
    finally:
        _close_world(gen)


def test_bounded_proposal_review_cost_stays_o_page_across_two_proposal_sizes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two-size bounded-cost scale regression (20 vs 200 changes, fixed page limit=10).

    Verifies ``dev.law/per-change-cost-invariant-at-scale``: fetching ONE fixed page
    from a 10x larger proposal pays O(page) daemon & SDK work rather than O(total changes).
    """
    server_root = tmp_path / "server"
    with trace_sqlite(server_root):
        gen = _fresh_playbill_http(server_root, monkeypatch, require_independent_approval=False)
        test_client, instance_id, _key = next(gen)
        mgr = get_playbill_manager()
        mgr.consumer_runner.close()
        inst = mgr.get(instance_id)
        try:
            # Wrap the ASGI app with HttpPayloadCounter to capture exact wire payload bytes.
            payload_counter = HttpPayloadCounter(test_client.app)
            counting_client = TestClient(payload_counter)
            http_client = CruxibleClient(base_url="http://testserver")
            http_client._client._client = counting_client  # type: ignore[attr-defined]  # noqa: SLF001
            ws = tmp_path / "ws"
            ws.mkdir()
            cx = Cruxible._from_client(http_client, instance_id=instance_id, workspace=ws)  # noqa: SLF001

            with cx.tx(because="Define scale schema") as tx:
                tx.schema(RecordItem)

            # Seed 200 existing records so we measure UPDATE proposals too.
            seed_changes = tuple(
                SetChange(subject=f"w4b.rec/upd-{i:04d}", field="status", value="open")
                for i in range(200)
            )
            http_client.write(
                instance_id,
                request=WriteRequest(changes=seed_changes, because="Seed 200 records"),
            )

            access = BodyAccessContext(principal_id="reviewer", can_read_body=True)
            metrics: dict[tuple[str, int], dict[str, int]] = {}

            class _SummaryJsonSpy:
                """Count exact UTF-8 bytes passed to ``json.loads`` inside ``summary.py``."""

                def __init__(self, wrapped: Any) -> None:
                    self._wrapped = wrapped
                    self.total_decode_bytes = 0
                    self.metadata_decode_bytes = 0
                    self.cold_keys_decoded: set[str] = set()

                def loads(self, raw: str | bytes | bytearray, *args: Any, **kwargs: Any) -> Any:
                    size = len(raw.encode("utf-8")) if isinstance(raw, str) else len(bytes(raw))
                    self.total_decode_bytes += size
                    parsed = self._wrapped.loads(raw, *args, **kwargs)
                    if isinstance(parsed, dict):
                        if "change_count" in parsed or "required_tier" in parsed:
                            self.metadata_decode_bytes += size
                        for cold_key in (
                            "cited_captures",
                            "blast_radius_targets",
                            "blast_radius_resolved",
                        ):
                            if cold_key in parsed:
                                self.cold_keys_decoded.add(cold_key)
                    return parsed

                def __getattr__(self, name: str) -> Any:
                    return getattr(self._wrapped, name)

            for kind_label in ("create", "update"):
                for size in (20, 200):
                    if kind_label == "create":
                        changes = tuple(
                            SetChange(
                                subject=f"w4b.rec/new-{size}-{i:04d}",
                                field="status",
                                value="open",
                                evidence=SelfEvidence(
                                    self=f"Distinct citation for create {size}-{i:04d}"
                                ),
                            )
                            for i in range(size)
                        )
                    else:
                        changes = tuple(
                            SetChange(
                                subject=f"w4b.rec/upd-{i:04d}",
                                field="status",
                                value="closed",
                            )
                            for i in range(size)
                        )
                    out = http_client.write(
                        instance_id,
                        request=WriteRequest(
                            changes=changes,
                            because=f"Propose {kind_label} {size}",
                            accept="never",
                        ),
                    )
                    assert out.proposal is not None
                    pid = out.proposal.proposal_id
                    prop = cx.proposal(pid)

                    # Fetch page 1 (populates the candidate's disposable review projection once).
                    page1 = prop.review(limit=10)
                    assert page1.next_cursor is not None
                    assert len(page1.changes) == 10

                    # Confirm cold review_builds.metadata genuinely scales with proposal size
                    # (distinct citations for CREATE; blast-radius targets for UPDATE).
                    cache_key = f"{page1.candidate_digest};{pid}"
                    with sqlite3.connect(inst.proposal_review_projection_path()) as conn:
                        cold_row = conn.execute(
                            "SELECT metadata FROM review_builds WHERE candidate=?",
                            (cache_key,),
                        ).fetchone()
                    assert cold_row is not None
                    cold_meta_bytes = len(str(cold_row[0]).encode("utf-8"))
                    cold_meta = json.loads(cold_row[0])
                    if kind_label == "create":
                        assert len(cold_meta["cited_captures"]) >= size
                    else:
                        assert len(cold_meta["blast_radius_targets"]) >= size

                    # 1. Measure warm daemon work & decoded JSON bytes on page 2 (limit=10).
                    json_spy = _SummaryJsonSpy(json)
                    monkeypatch.setattr(summary_mod, "json", json_spy)
                    try:
                        with counting(inst.root, count_python_calls=True) as daemon_win:
                            service_review_summary(
                                inst,
                                proposal_id=pid,
                                groups=False,
                                changes_from=10,
                                changes_limit=10,
                                include_blast_radius=False,
                                access=access,
                            )
                    finally:
                        monkeypatch.setattr(summary_mod, "json", json)

                    assert json_spy.cold_keys_decoded == set(), (
                        f"Warm page 2 decoded cold metadata keys: {json_spy.cold_keys_decoded}"
                    )
                    assert json_spy.metadata_decode_bytes > 0

                    # 2. Measure end-to-end SDK + HTTP payload_bytes and python_calls for page 2.
                    payload_counter.reset()
                    with measure_python_calls() as sdk_calls:
                        page2 = prop.review(
                            limit=10,
                            cursor=page1.next_cursor,
                            candidate_digest=page1.candidate_digest,
                        )
                    wire = payload_counter.snapshot()
                    assert len(page2.changes) == 10
                    assert page2.candidate_digest == page1.candidate_digest

                    metrics[(kind_label, size)] = {
                        "total_changes": page1.change_count,
                        "cold_meta_bytes": cold_meta_bytes,
                        "decoded_meta_bytes": json_spy.metadata_decode_bytes,
                        "total_json_decode_bytes": json_spy.total_decode_bytes,
                        "sql_statements": daemon_win.counts["sql_statements"],
                        "sql_vm_steps": daemon_win.counts["sql_vm_steps"],
                        "git_blob_reads": daemon_win.counts["git_blob_reads"],
                        "daemon_python_calls": daemon_win.counts["python_calls"],
                        "sdk_python_calls": sdk_calls.calls,
                        "payload_bytes": wire["total_bytes"],
                    }

            for kind_label in ("create", "update"):
                small = metrics[(kind_label, 20)]
                large = metrics[(kind_label, 200)]
                # Cold metadata genuinely grows ~5-10x, yet warm page 2 decodes flat O(1) metadata!
                assert large["cold_meta_bytes"] >= small["cold_meta_bytes"] * 4, (
                    kind_label,
                    small,
                    large,
                )
                assert large["decoded_meta_bytes"] <= small["decoded_meta_bytes"] * 1.15 + 64, (
                    kind_label,
                    small,
                    large,
                )
                assert (
                    large["total_json_decode_bytes"] <= small["total_json_decode_bytes"] * 1.15 + 64
                ), (
                    kind_label,
                    small,
                    large,
                )
                # 10x total changes must NOT grow work on a fixed 10-change warm page!
                assert large["total_changes"] == 10 * small["total_changes"]
                assert small["git_blob_reads"] == 0 and large["git_blob_reads"] == 0
                assert large["sql_statements"] <= small["sql_statements"] * 1.15 + 2, (
                    kind_label,
                    small,
                    large,
                )
                assert large["sql_vm_steps"] <= small["sql_vm_steps"] * 1.2 + 50, (
                    kind_label,
                    small,
                    large,
                )
                assert large["payload_bytes"] <= small["payload_bytes"] * 1.15 + 64, (
                    kind_label,
                    small,
                    large,
                )
                assert large["daemon_python_calls"] <= small["daemon_python_calls"] * 1.15 + 50, (
                    kind_label,
                    small,
                    large,
                )
                assert large["sdk_python_calls"] <= small["sdk_python_calls"] * 1.15 + 50, (
                    kind_label,
                    small,
                    large,
                )
        finally:
            _close_world(gen)


def test_review_cursor_tampering_cross_session_and_lane_drop_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R1 P1 #3: cursors are authenticated and refuse tampered offsets, lane drops, and forging."""
    import base64
    import json

    gen, _tc, cx, http_client, instance_id, ws, _key = _make_world(tmp_path, monkeypatch)
    try:
        with cx.tx(because="Seed cursor security schema") as tx:
            tx.schema(RecordItem)

        seed = tuple(
            SetChange(subject=f"w4b.rec/cur-{i:02d}", field="status", value="open")
            for i in range(25)
        )
        assert (
            http_client.write(
                instance_id,
                request=WriteRequest(changes=seed, because="Seed 25 records"),
            ).status
            == "accepted"
        )

        changes = tuple(
            SetChange(subject=f"w4b.rec/cur-{i:02d}", field="status", value="closed")
            for i in range(25)
        )
        out = http_client.write(
            instance_id,
            request=WriteRequest(changes=changes, because="Propose 25 changes", accept="never"),
        )
        assert out.proposal is not None
        prop = cx.proposal(out.proposal.proposal_id)

        page1 = prop.review(limit=10)
        assert page1.next_cursor is not None
        assert len(page1.changes) == 10
        assert page1.change_count == 25

        # 1. Tampering changes_from (10 -> 9999) while keeping the MAC refuses loudly
        #    (never silently producing an empty terminal page!).
        body_b64, mac_b64 = page1.next_cursor.split(".", 1)
        padded = body_b64 + "=" * (-len(body_b64) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
        assert payload["changes_from"] == 10
        payload["changes_from"] = 9999
        tampered_body = (
            base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
            .decode("ascii")
            .rstrip("=")
        )
        with pytest.raises(ApprovalReviewMismatch, match="Invalid proposal review cursor"):
            prop.review(limit=10, cursor=f"{tampered_body}.{mac_b64}")

        # 2. Unauthenticated legacy v1 cursor payload is refused loudly.
        forged_v1 = base64.urlsafe_b64encode(
            json.dumps(
                {
                    "v": 1,
                    "proposal_id": page1.proposal_id,
                    "candidate_digest": page1.candidate_digest,
                    "changes_from": 9999,
                    "definitions_from": None,
                    "definitions_skip": 0,
                }
            ).encode("utf-8")
        ).decode("ascii")
        with pytest.raises(ApprovalReviewMismatch, match="Invalid proposal review cursor"):
            prop.review(limit=10, cursor=forged_v1)

        # 3. Cursor from a different Cruxible session (different MAC key) is refused loudly.
        other_cx = Cruxible._from_client(http_client, instance_id=instance_id, workspace=ws)  # noqa: SLF001
        with pytest.raises(ApprovalReviewMismatch, match="Invalid proposal review cursor"):
            other_cx.proposal(page1.proposal_id).review(limit=10, cursor=page1.next_cursor)

        # 4. Lane-dropping continuation (include_changes=True -> False) refuses loudly instead
        #    of silently dropping the remaining 15 changes!
        with pytest.raises(ApprovalReviewMismatch, match="Review cursor lane"):
            prop.review(
                limit=10,
                cursor=page1.next_cursor,
                candidate_digest=page1.candidate_digest,
                include_changes=False,
            )

        # 5. Unmodified continuation succeeds cleanly through all 25 changes.
        page2 = prop.review(
            limit=10,
            cursor=page1.next_cursor,
            candidate_digest=page1.candidate_digest,
        )
        assert len(page2.changes) == 10
        assert page2.next_cursor is not None
        page3 = prop.review(
            limit=10,
            cursor=page2.next_cursor,
            candidate_digest=page1.candidate_digest,
        )
        assert len(page3.changes) == 5
        assert page3.next_cursor is None
    finally:
        _close_world(gen)


def test_paged_approval_validates_complete_governance_and_compiler_digest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R1 P1 #4: paged approval refuses missing or mismatched governance/compiler before signing."""
    gen, _tc, cx, http_client, instance_id, _ws, reviewer_key = _make_world(
        tmp_path, monkeypatch, require_independent_approval=True
    )
    try:
        real_signer = cx.signer("reviewer", key=reviewer_key)
        with cx.tx(because="Seed governance approval schema") as tx:
            tx.schema(RecordItem)
        assert tx.receipt is not None and tx.receipt.proposal_id is not None
        schema_prop = cx.proposal(tx.receipt.proposal_id)
        schema_prop.approve(signer=real_signer, reviewed=schema_prop.review(limit=10))

        out = http_client.write(
            instance_id,
            request=WriteRequest(
                changes=(SetChange(subject="w4b.rec/gov-1", field="status", value="open"),),
                because="Propose governed record",
                accept="never",
            ),
        )
        assert out.proposal is not None
        prop = cx.proposal(out.proposal.proposal_id)
        page1 = prop.review(limit=5)

        sign_calls = 0

        class _CountingSigner:
            signer_id = real_signer.signer_id
            public_key = real_signer.public_key

            def sign(self, statement: Any) -> Any:
                nonlocal sign_calls
                sign_calls += 1
                return real_signer.sign(statement)

        counting_signer = _CountingSigner()
        real_prepare = cx._client.prepare_approval

        def _mutate_governance_drop_requirements(challenge: Any) -> Any:
            gov = dict(challenge.review.governance)
            gov.pop("approval_requirements", None)
            return challenge.model_copy(
                update={"review": challenge.review.model_copy(update={"governance": gov})}
            )

        def _mutate_governance_empty(challenge: Any) -> Any:
            return challenge.model_copy(
                update={"review": challenge.review.model_copy(update={"governance": {}})}
            )

        def _mutate_governance_bad_requirements(challenge: Any) -> Any:
            gov = dict(challenge.review.governance)
            gov["approval_requirements"] = []
            return challenge.model_copy(
                update={"review": challenge.review.model_copy(update={"governance": gov})}
            )

        def _mutate_governance_bad_tier(challenge: Any) -> Any:
            gov = dict(challenge.review.governance)
            gov["required_tier"] = "admin"
            return challenge.model_copy(
                update={"review": challenge.review.model_copy(update={"governance": gov})}
            )

        def _mutate_governance_bad_policy(challenge: Any) -> Any:
            gov = dict(challenge.review.governance)
            gov["activation_policy"] = (
                "manual" if gov.get("activation_policy") != "manual" else "snapshot"
            )
            return challenge.model_copy(
                update={"review": challenge.review.model_copy(update={"governance": gov})}
            )

        def _mutate_governance_bad_law_digests(challenge: Any) -> Any:
            gov = dict(challenge.review.governance)
            gov["law_digests"] = {"tampered.law": "sha256:" + "0" * 64}
            return challenge.model_copy(
                update={"review": challenge.review.model_copy(update={"governance": gov})}
            )

        def _mutate_bad_compiler_digest(challenge: Any) -> Any:
            bad_base = challenge.review.settlement_base.model_copy(
                update={"compiler_digest": "sha256:" + "f" * 64}
            )
            return challenge.model_copy(
                update={"review": challenge.review.model_copy(update={"settlement_base": bad_base})}
            )

        mutators = [
            _mutate_governance_drop_requirements,
            _mutate_governance_empty,
            _mutate_governance_bad_requirements,
            _mutate_governance_bad_tier,
            _mutate_governance_bad_policy,
            _mutate_governance_bad_law_digests,
            _mutate_bad_compiler_digest,
        ]
        for mutator in mutators:
            monkeypatch.setattr(
                cx._client,
                "prepare_approval",
                lambda *a, _m=mutator, **kw: _m(real_prepare(*a, **kw)),
            )
            with pytest.raises(ApprovalReviewMismatch):
                prop.approve(signer=counting_signer, reviewed=page1)
            with pytest.raises(ApprovalReviewMismatch):
                prop.approve(signer=counting_signer, candidate_digest=page1.candidate_digest)

        # Page summary mismatch vs candidate (e.g. stale page_summary approval_requirements).
        monkeypatch.setattr(cx._client, "prepare_approval", real_prepare)
        tampered_summary = page1.summary.model_copy(update={"approval_requirements": ()})
        tampered_page = ReviewedProposalPage(
            _owner=page1._owner,  # noqa: SLF001
            _instance_id=page1._instance_id,  # noqa: SLF001
            proposal_id=page1.proposal_id,
            candidate_digest=page1.candidate_digest,
            _summary=tampered_summary.model_dump_json().encode("utf-8"),
            changes=page1.changes,
            definitions=page1.definitions,
            change_count=page1.change_count,
            definition_count=page1.definition_count,
            next_cursor=page1.next_cursor,
            limit=page1.limit,
        )
        with pytest.raises(ApprovalReviewMismatch, match="approval_requirements"):
            prop.approve(signer=counting_signer, reviewed=tampered_page)

        assert sign_calls == 0, "signer.sign() must NEVER run when governance validation fails"

        # Clean unmodified challenge approves and activates cleanly.
        result = prop.approve(signer=counting_signer, reviewed=page1)
        assert sign_calls == 1
        assert result.activation is not None
    finally:
        _close_world(gen)


def test_warm_blast_radius_summary_cache_invalidates_when_head_advances(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R1 P1 #2: warm include_blast_radius=False summary cache stays fresh across head moves."""
    gen, _tc, cx, http_client, instance_id, _ws, _key = _make_world(tmp_path, monkeypatch)
    try:
        with cx.tx(because="Seed blast-radius schema") as tx:
            tx.schema(RecordItem)

        seed = http_client.write(
            instance_id,
            request=WriteRequest(
                changes=(
                    SetChange(subject="w4b.rec/root", field="status", value="open"),
                    SetChange(subject="w4b.rec/dep1", field="status", value="open"),
                ),
                because="Seed root and dep1",
            ),
        )
        assert seed.status == "accepted"

        # Stage a pending revision of root#status.
        staged = http_client.write(
            instance_id,
            request=WriteRequest(
                changes=(SetChange(subject="w4b.rec/root", field="status", value="closed"),),
                because="Propose root revision",
                accept="never",
            ),
        )
        assert staged.proposal is not None
        prop = cx.proposal(staged.proposal.proposal_id)

        # Warm page 1 with include_blast_radius=False -> no dependents initially (cached None).
        p1 = prop.review(limit=5)
        assert p1.summary.blast_radius is None

        # Accept a new dependent Claim citing root#status -> advances accepted head!
        dep_write = http_client.write(
            instance_id,
            request=WriteRequest(
                changes=(
                    SetChange(
                        subject="w4b.rec/dep1",
                        field="status",
                        value="closed",
                        based_on=("w4b.rec/root#status",),
                    ),
                ),
                because="Add downstream dependent on root#status",
            ),
        )
        assert dep_write.status == "accepted"

        # Warm paged review MUST invalidate its head-keyed blast-radius summary cache!
        p2 = prop.review(limit=5)
        assert p2.summary.blast_radius is not None
        assert p2.summary.blast_radius.direct_count == 1
        assert p2.summary.blast_radius.affected_subject_count == 1
    finally:
        _close_world(gen)
