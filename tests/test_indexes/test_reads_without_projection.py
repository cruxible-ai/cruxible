"""Tests for ``dev.roadmap_item/reads-without-projection`` (direct-ledger historical reads).

Verifies:
- Narrow point reads (``get CLM-...``, ``detail="evidence"``) serve evicted historical
  generations directly from the accepted ledger tree without building or retaining any
  projection piece, with exact Claim/coordinate/value/citation parity.
- General direct-ledger reads (``prefer_direct_ledger=True``) match projected reads across
  Subject cards, Claim details, paginated queries, and Claim batch/value reads with zero
  ephemeral projection builds or disk writes.
- Automatic fallback from projection memory/temp budget exceedance emits a fallback notice
  BEFORE slow blob reads, surfaces the notice in response metadata, and returns the exact
  historical result at the requested coordinate (never HEAD).
- Strict bounds on BOTH paths: when neither projection nor direct-ledger fits within
  memory or per-input CAS bounds, a typed ``ReadRefusalError`` with a repair line is raised.
- Integrity refusals and C14 restricted-capture withholding semantics match projected reads.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from cruxible_client.contracts.captures import (
    capture_contract_path,
    foreign_source_capture_contract,
    render_capture_contract,
)
from cruxible_client.contracts.cas_contracts import BodyAccessContext
from cruxible_client.contracts.claim_reads import (
    ClaimReadBatchRequest,
    ClaimValuesRequest,
)
from cruxible_client.contracts.compact_query import QueryRequest
from cruxible_client.contracts.errors import ProjectionCoordinateError, ReadRefusalError
from cruxible_client.contracts.get_reads import GetEvidence, GetRequest, GetSubjectCard
from cruxible_client.contracts.projection import AcceptedCoordinate as ClientAcceptedCoordinate
from cruxible_client.contracts.write import SectionEvidence, SetChange, WriteRequest
from cruxible_core.indexes.projection import AcceptedProjectionCoordinate
from cruxible_core.runtime.direct_ledger import estimate_direct_ledger_memory_bytes
from cruxible_core.runtime.historical_projections import (
    EPHEMERAL_DIR_PREFIX,
    HistoricalProjectionBudget,
    HistoricalProjectionCoordinator,
)
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.runtime.retention import RetentionSettings
from cruxible_core.service.authoring.write_verbs import service_playbill_write
from cruxible_core.service.claims.claim_reads import (
    service_read_claim_batch,
    service_read_claim_values,
)
from cruxible_core.service.discovery.compact_query import service_playbill_query
from cruxible_core.service.discovery.get import service_playbill_get
from tests.core_support._identity_support import accept_tree
from tests.core_support._write_support import KIND, caller, seed_write_surface
from tests.test_floor.test_floor_index import _set, _write
from tests.test_service.test_notes import SOURCE, observed

WI1 = f"{KIND}/wi-1"


@pytest.fixture(autouse=True)
def _no_background_git(monkeypatch: pytest.MonkeyPatch) -> None:
    from cruxible_client.contracts.workspace_advertisement import NOT_ATTACHED_ADVERTISEMENT

    monkeypatch.setattr(
        PlaybillInstance, "advertise_workspace", lambda self: NOT_ATTACHED_ADVERTISEMENT
    )


def _projections(instance: PlaybillInstance) -> Path:
    return instance._validated_paths(instance.root, instance.descriptor.storage)["projections"]


def _build_evicted_fixture(
    tmp_path: Path,
    *,
    subject_count: int = 5,
    extra_generations: int = 5,
) -> tuple[PlaybillInstance, AcceptedProjectionCoordinate, str]:
    """Create a small instance with an evicted target coordinate and a cited Claim."""
    instance, _owner = seed_write_surface(tmp_path)
    instance.retention = RetentionSettings(generations=2)

    changes = []
    for idx in range(subject_count):
        ref = f"{KIND}/wi-{idx + 1}"
        changes.append(_set(ref, "title", f"initial-{idx + 1}"))
        changes.append(_set(ref, "status", "ready" if idx % 2 == 0 else "blocked"))
    _write(instance, *changes)

    open_contract = foreign_source_capture_contract(SOURCE).model_copy(
        update={"body_access": "open"}
    )
    accept_tree(
        instance,
        {
            capture_contract_path(open_contract.identity.name): render_capture_contract(
                open_contract
            )
        },
        name="open-source",
    )
    res = service_playbill_write(
        instance,
        request=WriteRequest(
            because="Cited historical evidence at evicted target",
            changes=(
                SetChange(
                    subject=WI1,
                    field="title",
                    value="evicted-cited-title",
                    evidence=SectionEvidence(
                        file=SOURCE,
                        section=("Reason",),
                        observation=observed(b"# Reason\nHistoricalPassageBody\n", ("Reason",)),
                    ),
                ),
            ),
        ),
        caller=caller(),
    )
    assert res.status == "accepted", res
    evicted = instance.accepted_coordinate()

    card = service_playbill_get(
        instance,
        request=GetRequest(ref=WI1, at=evicted.git_oid),
        access=BodyAccessContext(principal_id="reader", can_read_body=True),
    ).card
    assert isinstance(card, GetSubjectCard)
    cited_claim_id = next(c.claim for c in card.claims if c.predicate == "title")

    for step in range(extra_generations):
        _write(instance, _set(WI1, "title", f"later-head-title-{step}"))
    instance.evict_projection_pieces()

    assert not instance.has_retained_projection(evicted)
    return instance, evicted, cited_claim_id


def test_narrow_point_read_serves_evicted_claim_without_projection_build(
    tmp_path: Path,
) -> None:
    """Narrow ``get CLM-... detail=evidence`` serves directly with zero projection builds."""
    instance, evicted, claim_id = _build_evicted_fixture(tmp_path)
    access = BodyAccessContext(principal_id="reader", can_read_body=True)

    # First obtain the projected oracle result by explicitly binding an ephemeral projection.
    oracle_mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(cache_max_bytes=0)
    )
    instance.set_historical_projection_coordinator(oracle_mgr)
    with instance.bind_accepted_projection(evicted):
        projected = service_playbill_get(
            instance,
            request=GetRequest(ref=claim_id, detail="evidence", at=evicted.git_oid),
            access=access,
        )
    assert oracle_mgr.stats().builds_started == 1
    assert isinstance(projected.evidence, GetEvidence)
    assert projected.evidence.value == "evicted-cited-title"

    # Now read the evicted coordinate without any retained/cached projection.
    direct_mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(cache_max_bytes=0)
    )
    instance.set_historical_projection_coordinator(direct_mgr)
    before_files = sorted(p.name for p in _projections(instance).iterdir())

    direct_full = service_playbill_get(
        instance,
        request=GetRequest(ref=claim_id, detail="evidence", at=evicted.git_oid),
        access=access,
    )
    direct_short = service_playbill_get(
        instance,
        request=GetRequest(ref=claim_id[:16], detail="evidence", at=evicted.git_oid),
        access=access,
    )

    assert direct_mgr.stats().builds_started == 0
    assert direct_mgr.stats().direct_ledger_reads == 2
    assert sorted(p.name for p in _projections(instance).iterdir()) == before_files
    assert list(_projections(instance).glob(f"{EPHEMERAL_DIR_PREFIX}*")) == []

    assert direct_full.model_dump(mode="json", exclude={"evaluation_time"}) == projected.model_dump(
        mode="json", exclude={"evaluation_time"}
    )
    assert direct_short.evidence == projected.evidence
    assert direct_short.coordinate == projected.coordinate


def test_general_direct_ledger_parity_for_get_query_pagination_and_claim_reads(
    tmp_path: Path,
) -> None:
    """``prefer_direct_ledger=True`` matches projected reads with zero projection builds."""
    instance, evicted, claim_id = _build_evicted_fixture(tmp_path, subject_count=6)
    access = BodyAccessContext(principal_id="reader", can_read_body=True)

    # Projected reference baseline (cached for fast comparison).
    proj_mgr = HistoricalProjectionCoordinator()
    instance.set_historical_projection_coordinator(proj_mgr)

    proj_subject = service_playbill_get(
        instance,
        request=GetRequest(ref=WI1, detail="summary", at=evicted.git_oid),
        access=access,
    )
    proj_field = service_playbill_get(
        instance,
        request=GetRequest(ref=f"{WI1}#title", detail="summary", at=evicted.git_oid),
        access=access,
    )
    proj_claim_proof = service_playbill_get(
        instance,
        request=GetRequest(ref=claim_id, detail="proof", at=evicted.git_oid),
        access=access,
    )
    fixed_eval_time = "2026-12-13T00:00:00Z"
    proj_page1 = service_playbill_query(
        instance,
        request=QueryRequest(
            kind=KIND,
            select=("title", "status"),
            order_by=("title",),
            limit=2,
            at=evicted.git_oid,
            evaluation_time=fixed_eval_time,
        ),
    )
    assert proj_page1.next_cursor is not None
    proj_page2 = service_playbill_query(
        instance,
        request=QueryRequest(
            kind=KIND,
            select=("title", "status"),
            order_by=("title",),
            limit=2,
            cursor=proj_page1.next_cursor,
            at=evicted.git_oid,
            evaluation_time=fixed_eval_time,
        ),
    )
    proj_batch = service_read_claim_batch(
        instance,
        request=ClaimReadBatchRequest(
            at=evicted.git_oid, subject_paths=(f"subjects/{KIND}/wi-1.json",)
        ),
        access=access,
    )
    client_at = ClientAcceptedCoordinate(
        git_oid=evicted.git_oid,
        semantic_root=evicted.semantic_root,
        generation_root=evicted.generation_root,
        compiler_digest=evicted.compiler.rule_digest,
    )
    proj_values = service_read_claim_values(
        instance,
        request=ClaimValuesRequest(at=client_at, subject_paths=(f"subjects/{KIND}/wi-1.json",)),
    )
    instance.clear_ephemeral_projections()

    # Forced direct-ledger mode: ZERO projection builds allowed!
    direct_mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(prefer_direct_ledger=True, cache_max_bytes=0)
    )
    instance.set_historical_projection_coordinator(direct_mgr)

    direct_subject = service_playbill_get(
        instance,
        request=GetRequest(ref=WI1, detail="summary", at=evicted.git_oid),
        access=access,
    )
    direct_field = service_playbill_get(
        instance,
        request=GetRequest(ref=f"{WI1}#title", detail="summary", at=evicted.git_oid),
        access=access,
    )
    direct_claim_proof = service_playbill_get(
        instance,
        request=GetRequest(ref=claim_id, detail="proof", at=evicted.git_oid),
        access=access,
    )
    direct_page1 = service_playbill_query(
        instance,
        request=QueryRequest(
            kind=KIND,
            select=("title", "status"),
            order_by=("title",),
            limit=2,
            at=evicted.git_oid,
            evaluation_time=fixed_eval_time,
        ),
    )
    direct_page2 = service_playbill_query(
        instance,
        request=QueryRequest(
            kind=KIND,
            select=("title", "status"),
            order_by=("title",),
            limit=2,
            cursor=direct_page1.next_cursor,
            at=evicted.git_oid,
            evaluation_time=fixed_eval_time,
        ),
    )
    direct_batch = service_read_claim_batch(
        instance,
        request=ClaimReadBatchRequest(
            at=evicted.git_oid, subject_paths=(f"subjects/{KIND}/wi-1.json",)
        ),
        access=access,
    )
    direct_values = service_read_claim_values(
        instance,
        request=ClaimValuesRequest(at=client_at, subject_paths=(f"subjects/{KIND}/wi-1.json",)),
    )

    assert direct_mgr.stats().builds_started == 0
    assert list(_projections(instance).glob(f"{EPHEMERAL_DIR_PREFIX}*")) == []

    # Exact semantic parity (ignoring the additive direct-ledger notice metadata).
    assert direct_subject.card == proj_subject.card
    assert direct_subject.coordinate == proj_subject.coordinate
    assert direct_subject.notices

    assert direct_field.card == proj_field.card
    assert direct_field.coordinate == proj_field.coordinate

    assert isinstance(direct_claim_proof.proof, dict)
    assert isinstance(proj_claim_proof.proof, dict)
    assert {
        k: v for k, v in direct_claim_proof.proof.items() if k != "admission_evaluation_time"
    } == {k: v for k, v in proj_claim_proof.proof.items() if k != "admission_evaluation_time"}
    assert direct_claim_proof.coordinate == proj_claim_proof.coordinate

    assert direct_page1.rows == proj_page1.rows
    assert direct_page1.next_cursor == proj_page1.next_cursor
    assert direct_page1.receipt.coordinate == proj_page1.receipt.coordinate
    assert any("direct ledger" in note for note in direct_page1.notes)

    assert direct_page2.rows == proj_page2.rows
    assert direct_page2.next_cursor == proj_page2.next_cursor
    assert direct_page2.receipt.coordinate == proj_page2.receipt.coordinate

    assert direct_batch.model_dump(
        mode="json", exclude={"evaluation_time"}
    ) == proj_batch.model_dump(mode="json", exclude={"evaluation_time"})
    assert direct_values.model_dump(
        mode="json", exclude={"evaluation_time"}
    ) == proj_values.model_dump(mode="json", exclude={"evaluation_time"})


def test_budget_fallback_emits_notice_before_blob_reads_and_never_substitutes_head(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Temp or memory projection budget refusal falls back, notifies first, and serves target."""
    instance, evicted, _claim_id = _build_evicted_fixture(tmp_path)
    access = BodyAccessContext(principal_id="reader", can_read_body=True)

    events: list[str] = []
    notices_seen: list[str] = []

    orig_blobs_at = PlaybillInstance.blobs_at

    def _recording_blobs_at(self: PlaybillInstance, git_oid: str, paths: Any) -> dict[str, bytes]:
        if git_oid == evicted.git_oid:
            events.append("blobs_at")
        return orig_blobs_at(self, git_oid, paths)

    monkeypatch.setattr(PlaybillInstance, "blobs_at", _recording_blobs_at)

    def _on_notice(msg: str) -> None:
        events.append("notice")
        notices_seen.append(msg)

    # 1. Temp budget too small for SQLite projection piece -> automatic fallback to direct ledger.
    temp_mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(
            max_single_build_bytes=64 * 1024,
            max_temp_bytes=10 * 1024 * 1024,
            cache_max_bytes=0,
        ),
        on_fallback_notice=_on_notice,
    )
    instance.set_historical_projection_coordinator(temp_mgr)

    res = service_playbill_get(
        instance,
        request=GetRequest(ref=WI1, detail="summary", at=evicted.git_oid),
        access=access,
    )
    assert isinstance(res.card, GetSubjectCard)
    assert [c.value for c in res.card.claims if c.predicate == "title"] == ["evicted-cited-title"]
    assert res.coordinate.git_oid == evicted.git_oid[:12]
    assert res.notices
    assert any("direct ledger" in n for n in res.notices)
    assert notices_seen
    # Notice MUST be emitted BEFORE any direct-ledger blob scanning begins!
    assert "notice" in events and "blobs_at" in events
    assert events.index("notice") < events.index("blobs_at")
    assert temp_mgr.stats().direct_ledger_fallbacks == 1
    assert list(_projections(instance).glob(f"{EPHEMERAL_DIR_PREFIX}*")) == []

    # 2. Memory budget below full projection estimate (which includes changesets/ + cards/)
    #    but above scoped direct-ledger estimate -> query falls back automatically with notice.
    events.clear()
    notices_seen.clear()
    all_entries = instance._ledger.list_tree_with_sizes(evicted.git_oid)
    scoped_entries = [e for e in all_entries if not e.path.startswith(("changesets/", "cards/"))]
    scoped_bytes = sum(int(e.size or 0) for e in scoped_entries)
    claim_count = sum(1 for e in scoped_entries if e.path.startswith("claims/"))
    direct_est = estimate_direct_ledger_memory_bytes(
        scanned_bytes=scoped_bytes,
        claim_count=claim_count,
        history_generations=len(instance._recovered.history),
        narrow=False,
    )
    # Full projection build estimates ~10.8 MiB (> direct_est + 3 MiB), while the scoped
    # direct-ledger read (including its throwaway in-memory SQLite pages) fits comfortably.
    mid_budget = direct_est + 3 * 1024 * 1024
    mem_mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(
            max_build_memory_bytes=mid_budget,
            cache_max_bytes=0,
        ),
        on_fallback_notice=_on_notice,
    )
    instance.set_historical_projection_coordinator(mem_mgr)

    qres = service_playbill_query(
        instance,
        request=QueryRequest(kind=KIND, select=("title",), limit=10, at=evicted.git_oid),
    )
    assert qres.receipt.coordinate.git_oid == evicted.git_oid
    titles = {row["subject"]: row["title"] for row in qres.rows}
    assert titles[WI1] == "evicted-cited-title"
    assert any("direct ledger" in note for note in qres.notes)
    assert notices_seen
    assert events.index("notice") < events.index("blobs_at")
    assert mem_mgr.stats().builds_refused_memory_budget >= 1
    assert mem_mgr.stats().direct_ledger_fallbacks == 1


def test_both_paths_strictly_bounded_and_integrity_refusal_never_masked(
    tmp_path: Path,
) -> None:
    """When neither projection nor direct-ledger fits bounds, return typed refusal with repair."""
    instance, evicted, claim_id = _build_evicted_fixture(tmp_path)
    access = BodyAccessContext(principal_id="reader", can_read_body=True)

    # 1. Tiny memory budget refuses BOTH projection and direct-ledger general read.
    tiny_mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(max_build_memory_bytes=1024, cache_max_bytes=0)
    )
    instance.set_historical_projection_coordinator(tiny_mgr)
    with pytest.raises(ReadRefusalError) as mem_exc:
        service_playbill_get(
            instance,
            request=GetRequest(ref=WI1, detail="summary", at=evicted.git_oid),
            access=access,
        )
    assert mem_exc.value.error_code == "cruxible.read.historical_build_memory_budget_exceeded"
    assert mem_exc.value.http_status == 503
    assert mem_exc.value.repair_line
    assert mem_exc.value.context.get("direct_ledger_attempted") is True
    assert tiny_mgr.stats().direct_ledger_refusals >= 1

    # 2. Tiny per-envelope CAS cap refuses narrow point read instead of bypassing admission.
    tiny_cas_mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(max_citation_envelope_bytes=16, cache_max_bytes=0)
    )
    instance.set_historical_projection_coordinator(tiny_cas_mgr)
    with pytest.raises(ReadRefusalError) as cas_exc:
        service_playbill_get(
            instance,
            request=GetRequest(ref=claim_id, detail="evidence", at=evicted.git_oid),
            access=access,
        )
    assert cas_exc.value.error_code == "cruxible.read.historical_build_memory_budget_exceeded"
    assert cas_exc.value.http_status == 503
    assert cas_exc.value.context.get("limit_kind") == "max_citation_envelope_bytes"

    # 3. Unknown / tampered coordinate raises typed refusal and never falls back to HEAD.
    normal_mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(prefer_direct_ledger=True, cache_max_bytes=0)
    )
    instance.set_historical_projection_coordinator(normal_mgr)
    with pytest.raises((ReadRefusalError, ProjectionCoordinateError)):
        service_playbill_get(
            instance,
            request=GetRequest(ref=claim_id, detail="evidence", at="0" * 40),
            access=access,
        )


def test_direct_ledger_enforces_c14_restricted_capture_withholding(tmp_path: Path) -> None:
    """Both narrow and general direct-ledger reads preserve C14 restricted withholding."""
    instance, _owner = seed_write_surface(tmp_path)
    instance.retention = RetentionSettings(generations=2)
    sealed = foreign_source_capture_contract(SOURCE).model_copy(
        update={"body_access": "restricted"}
    )
    accept_tree(
        instance,
        {capture_contract_path(sealed.identity.name): render_capture_contract(sealed)},
        name="sealed-source",
    )
    res_write = service_playbill_write(
        instance,
        request=WriteRequest(
            because="Restricted evidence at evicted coordinate",
            changes=(
                SetChange(
                    subject=WI1,
                    field="status",
                    value="ready",
                    evidence=SectionEvidence(
                        file=SOURCE,
                        section=("Reason",),
                        observation=observed(b"# Reason\nTopSecretDirectLedger\n", ("Reason",)),
                    ),
                ),
            ),
        ),
        caller=caller(),
    )
    assert res_write.status == "accepted", res_write
    evicted = instance.accepted_coordinate()

    card = service_playbill_get(
        instance,
        request=GetRequest(ref=WI1, at=evicted.git_oid),
        access=BodyAccessContext(principal_id="reader", can_read_body=True),
    ).card
    assert isinstance(card, GetSubjectCard)
    claim_id = next(c.claim for c in card.claims if c.predicate == "status")

    for step in range(4):
        _write(instance, _set(WI1, "title", f"post-restricted-{step}"))
    instance.evict_projection_pieces()

    keyholder = BodyAccessContext(
        principal_id="keyholder", can_read_body=True, can_read_restricted=True
    )
    unprivileged = BodyAccessContext(
        principal_id="reader", can_read_body=True, can_read_restricted=False
    )

    mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(prefer_direct_ledger=True, cache_max_bytes=0)
    )
    instance.set_historical_projection_coordinator(mgr)

    # 1. Narrow direct-ledger Claim evidence read
    narrow_priv = service_playbill_get(
        instance,
        request=GetRequest(ref=claim_id, detail="evidence", at=evicted.git_oid),
        access=keyholder,
    )
    narrow_unpriv = service_playbill_get(
        instance,
        request=GetRequest(ref=claim_id, detail="evidence", at=evicted.git_oid),
        access=unprivileged,
    )
    assert isinstance(narrow_priv.evidence, GetEvidence)
    assert isinstance(narrow_unpriv.evidence, GetEvidence)
    assert any(
        cap.passage and "TopSecretDirectLedger" in cap.passage
        for cap in narrow_priv.evidence.captures
    )
    assert all(
        not (cap.passage and "TopSecretDirectLedger" in cap.passage)
        for cap in narrow_unpriv.evidence.captures
    )
    assert all(
        cap.byte_length is None and cap.passage is None for cap in narrow_unpriv.evidence.captures
    )
    assert any(
        cap.byte_length is not None and cap.passage is not None
        for cap in narrow_priv.evidence.captures
    )

    # 2. General direct-ledger Claim batch read
    req = ClaimReadBatchRequest(at=evicted.git_oid, subject_paths=(f"subjects/{KIND}/wi-1.json",))
    batch_priv = service_read_claim_batch(instance, request=req, access=keyholder)
    batch_unpriv = service_read_claim_batch(instance, request=req, access=unprivileged)
    assert batch_priv.withheld is None
    assert batch_unpriv.withheld is not None
    assert sealed.identity.qualified in batch_unpriv.withheld.capture_kinds
    assert mgr.stats().builds_started == 0
