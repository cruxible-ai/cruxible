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
    with instance.bind_accepted_projection(evicted, allow_historical_build=True):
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


def test_evicted_claim_evidence_rationale_with_and_without_attachment_builds_no_projection(
    tmp_path: Path,
) -> None:
    """Evicted ``detail=evidence`` rationale matches projected oracle with 0 projection builds."""

    from cruxible_core.service.evidence.attachments import active_claim_evidence_attachments

    instance, _owner = seed_write_surface(tmp_path)
    instance.retention = RetentionSettings(generations=2)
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
    w1 = service_playbill_write(
        instance,
        request=WriteRequest(
            because="First inline rationale.",
            changes=(
                SetChange(
                    subject=WI1,
                    field="title",
                    value="evicted-attached-title",
                    evidence=SectionEvidence(
                        file=SOURCE,
                        section=("Reason",),
                        observation=observed(b"# Reason\nInitial passage\n", ("Reason",)),
                    ),
                ),
            ),
            full_ids=True,
        ),
        caller=caller(),
    )
    assert w1.status == "accepted", w1
    claim_id = w1.changes[0].claim
    assert claim_id is not None
    evicted_inline = instance.accepted_coordinate()
    assert active_claim_evidence_attachments(instance, evicted_inline, f"Claim:{claim_id}") == ()

    w2 = service_playbill_write(
        instance,
        request=WriteRequest(
            because="Attached follow-up rationale.",
            changes=(
                SetChange(
                    subject=WI1,
                    field="title",
                    value="evicted-attached-title",
                    evidence=SectionEvidence(
                        file=SOURCE,
                        section=("Update",),
                        observation=observed(b"# Update\nFollow-up passage\n", ("Update",)),
                    ),
                ),
            ),
            full_ids=True,
        ),
        caller=caller(),
    )
    assert w2.status == "accepted", w2
    evicted_attached = instance.accepted_coordinate()
    assert (
        len(active_claim_evidence_attachments(instance, evicted_attached, f"Claim:{claim_id}")) == 1
    )

    for step in range(4):
        _write(instance, _set(f"{KIND}/wi-2", "title", f"evict-push-{step}"))
    instance.evict_projection_pieces()
    assert not instance.has_retained_projection(evicted_inline)
    assert not instance.has_retained_projection(evicted_attached)

    access = BodyAccessContext(principal_id="reader", can_read_body=True)
    for coord, expected_rationale in (
        (evicted_inline, "First inline rationale."),
        (evicted_attached, "Attached follow-up rationale."),
    ):
        oracle_mgr = HistoricalProjectionCoordinator(
            budget=HistoricalProjectionBudget(cache_max_bytes=0)
        )
        instance.set_historical_projection_coordinator(oracle_mgr)
        with instance.bind_accepted_projection(coord, allow_historical_build=True):
            projected = service_playbill_get(
                instance,
                request=GetRequest(ref=claim_id, detail="evidence", at=coord.git_oid),
                access=access,
            )
        assert oracle_mgr.stats().builds_started == 1
        assert isinstance(projected.evidence, GetEvidence)
        assert projected.evidence.rationale == expected_rationale

        direct_mgr = HistoricalProjectionCoordinator(
            budget=HistoricalProjectionBudget(cache_max_bytes=0)
        )
        instance.set_historical_projection_coordinator(direct_mgr)
        before_files = sorted(p.name for p in _projections(instance).iterdir())
        direct = service_playbill_get(
            instance,
            request=GetRequest(ref=claim_id, detail="evidence", at=coord.git_oid),
            access=access,
        )
        assert direct_mgr.stats().builds_started == 0
        assert direct_mgr.stats().direct_ledger_reads == 1
        assert sorted(p.name for p in _projections(instance).iterdir()) == before_files
        assert list(_projections(instance).glob(f"{EPHEMERAL_DIR_PREFIX}*")) == []
        assert isinstance(direct.evidence, GetEvidence)
        assert direct.evidence.rationale == expected_rationale
        assert direct.model_dump(mode="json", exclude={"evaluation_time"}) == projected.model_dump(
            mode="json", exclude={"evaluation_time"}
        )


def test_general_direct_ledger_parity_for_get_query_pagination_and_claim_reads(
    tmp_path: Path,
) -> None:
    """``prefer_direct_ledger=True`` matches projected reads with zero projection builds."""
    instance, evicted, claim_id = _build_evicted_fixture(tmp_path, subject_count=6)
    access = BodyAccessContext(principal_id="reader", can_read_body=True)

    # Projected reference baseline (explicitly built via MVCC ephemeral projection).
    proj_mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(direct_ledger_exact_lookups=False)
    )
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
    assert proj_mgr.stats().builds_started == 1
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

    # 1. Temp budget too small for SQLite projection piece on a wide historical query ->
    #    automatic fallback from ephemeral projection build to direct ledger.
    temp_mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(
            max_single_build_bytes=64 * 1024,
            max_temp_bytes=10 * 1024 * 1024,
            cache_max_bytes=0,
        ),
        on_fallback_notice=_on_notice,
    )
    instance.set_historical_projection_coordinator(temp_mgr)

    temp_qres = service_playbill_query(
        instance,
        request=QueryRequest(kind=KIND, select=("title",), limit=10, at=evicted.git_oid),
    )
    assert temp_qres.receipt.coordinate.git_oid == evicted.git_oid
    temp_titles = {row["subject"]: row["title"] for row in temp_qres.rows}
    assert temp_titles[WI1] == "evicted-cited-title"
    assert any("direct ledger" in note for note in temp_qres.notes)
    assert notices_seen
    # Notice MUST be emitted BEFORE any direct-ledger blob scanning begins!
    assert "notice" in events and "blobs_at" in events
    assert events.index("notice") < events.index("blobs_at")
    assert temp_mgr.stats().builds_refused_temp_budget >= 1
    assert temp_mgr.stats().direct_ledger_fallbacks == 1
    assert list(_projections(instance).glob(f"{EPHEMERAL_DIR_PREFIX}*")) == []

    # 1b. Evicted GET (`detail="dependents"`, wide path) under temp budget cap ->
    #     automatic fallback emits notice BEFORE blob reads and serves evicted coordinate.
    events.clear()
    notices_seen.clear()
    get_dep = service_playbill_get(
        instance,
        request=GetRequest(ref=WI1, detail="dependents", at=evicted.git_oid),
        access=BodyAccessContext(principal_id="reader", can_read_body=True),
    )
    assert get_dep.coordinate.git_oid == evicted.git_oid[:12]
    assert any("direct ledger" in note for note in get_dep.notices)
    assert notices_seen
    assert "notice" in events and "blobs_at" in events
    assert events.index("notice") < events.index("blobs_at")
    assert temp_mgr.stats().builds_refused_temp_budget >= 2
    assert temp_mgr.stats().direct_ledger_fallbacks == 2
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


def test_direct_ledger_point_reads_stay_o1_in_blob_reads_across_two_sizes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Point reads (evidence, Subject summary, Claim reads) read O(1) blobs at two sizes."""
    from cruxible_client.contracts.accepted_attestations import (
        attestation_path,
        render_accepted_attestation,
    )
    from cruxible_client.contracts.claim_attestations import claim_attestation_v2_envelope_digest
    from cruxible_core.service.claims.claims import service_get_playbill_claim
    from tests.test_claims.test_claim_attestation_service import _request

    def _measure_size(subdir: str, subject_count: int) -> dict[str, int]:
        work_dir = tmp_path / subdir
        work_dir.mkdir(parents=True)
        instance, owner = seed_write_surface(work_dir)
        instance.retention = RetentionSettings(generations=2)

        changes = []
        for idx in range(subject_count):
            ref = f"{KIND}/wi-{idx + 1}"
            changes.append(_set(ref, "title", f"initial-{idx + 1}"))
            changes.append(_set(ref, "status", "ready" if idx % 2 == 0 else "blocked"))
        json_subject_ref = f"{KIND}/sbom.json"
        changes.append(_set(json_subject_ref, "title", "sbom-doc"))
        _write(instance, *changes)

        # Attach accepted attestations across every Subject's title Claim so attestations/
        # also grows 6x between small and large instances.
        att_files: dict[str, bytes] = {}
        target_claim_id: str | None = None
        for idx in range(subject_count):
            ref = f"{KIND}/wi-{idx + 1}"
            card = service_playbill_get(
                instance,
                request=GetRequest(ref=ref, full_ids=True),
                access=BodyAccessContext(principal_id="reader", can_read_body=True),
            ).card
            assert isinstance(card, GetSubjectCard)
            cid = next(c.claim for c in card.claims if c.predicate == "title")
            if idx == 0:
                target_claim_id = cid
            env = _request(
                instance, owner, cid, work_dir / f"att-{idx}", stance="support"
            ).attestation
            att_files[attestation_path(claim_attestation_v2_envelope_digest(env))] = (
                render_accepted_attestation(env)
            )
        accept_tree(instance, att_files, name=f"attestations-{subdir}")
        evicted = instance.accepted_coordinate()
        assert target_claim_id is not None

        for step in range(4):
            _write(instance, _set(WI1, "title", f"post-evict-{step}"))
        instance.evict_projection_pieces()
        assert not instance.has_retained_projection(evicted)

        # Ensure history.sqlite3 is warm before counting read-path Git blob fetches.
        with instance.accepted_history_reader():
            pass

        mgr = HistoricalProjectionCoordinator(
            budget=HistoricalProjectionBudget(prefer_direct_ledger=True, cache_max_bytes=0)
        )
        instance.set_historical_projection_coordinator(mgr)
        access = BodyAccessContext(principal_id="reader", can_read_body=True)

        blob_reads = 0
        orig_blobs_at = PlaybillInstance.blobs_at

        def _counting_blobs_at(
            self: PlaybillInstance, git_oid: str, paths: Any
        ) -> dict[str, bytes]:
            nonlocal blob_reads
            res = orig_blobs_at(self, git_oid, paths)
            if git_oid == evicted.git_oid:
                blob_reads += len(res)
            return res

        monkeypatch.setattr(PlaybillInstance, "blobs_at", _counting_blobs_at)

        counts: dict[str, int] = {}

        blob_reads = 0
        ev_res = service_playbill_get(
            instance,
            request=GetRequest(ref=target_claim_id, detail="evidence", at=evicted.git_oid),
            access=access,
        )
        assert isinstance(ev_res.evidence, GetEvidence)
        assert len(ev_res.evidence.attestations) == 1
        counts["narrow_evidence"] = blob_reads

        blob_reads = 0
        subj_res = service_playbill_get(
            instance,
            request=GetRequest(ref=WI1, detail="summary", at=evicted.git_oid),
            access=access,
        )
        assert isinstance(subj_res.card, GetSubjectCard)
        counts["subject_summary"] = blob_reads

        blob_reads = 0
        canonical_subj_res = service_playbill_get(
            instance,
            request=GetRequest(
                ref=f"subjects/{KIND}/wi-1.json", detail="summary", at=evicted.git_oid
            ),
            access=access,
        )
        assert isinstance(canonical_subj_res.card, GetSubjectCard)
        counts["subject_canonical_path"] = blob_reads

        blob_reads = 0
        json_subj_res = service_playbill_get(
            instance,
            request=GetRequest(ref=json_subject_ref, detail="summary", at=evicted.git_oid),
            access=access,
        )
        assert isinstance(json_subj_res.card, GetSubjectCard)
        counts["subject_json_suffix"] = blob_reads

        from cruxible_core.indexes.projection import AcceptedCoordinate as InternalCoordinate

        blob_reads = 0
        claim_res = service_get_playbill_claim(
            instance,
            identity=f"Claim:{target_claim_id}",
            at=InternalCoordinate.from_internal(evicted),
        )
        assert claim_res.envelope["identity"] == f"Claim:{target_claim_id}"
        counts["get_claim"] = blob_reads

        blob_reads = 0
        batch_res = service_read_claim_batch(
            instance,
            request=ClaimReadBatchRequest(
                at=evicted.git_oid,
                claim_ids=(f"Claim:{target_claim_id}",),
            ),
            access=access,
        )
        assert len(batch_res.claims) == 1
        counts["claim_batch_id"] = blob_reads

        blob_reads = 0
        client_at = ClientAcceptedCoordinate(
            git_oid=evicted.git_oid,
            semantic_root=evicted.semantic_root,
            generation_root=evicted.generation_root,
            compiler_digest=evicted.compiler.rule_digest,
        )
        values_res = service_read_claim_values(
            instance,
            request=ClaimValuesRequest(
                at=client_at,
                subject_paths=(f"subjects/{KIND}/wi-1.json",),
            ),
        )
        assert values_res.values
        counts["claim_values_subject"] = blob_reads

        assert mgr.stats().builds_started == 0
        return counts

    small = _measure_size("small", subject_count=4)
    large = _measure_size("large", subject_count=24)

    for key in (
        "narrow_evidence",
        "subject_summary",
        "subject_canonical_path",
        "subject_json_suffix",
        "get_claim",
        "claim_batch_id",
        "claim_values_subject",
    ):
        assert large[key] == small[key], (
            f"{key} grew with instance size: small={small} large={large}"
        )

    from cruxible_core.runtime.direct_ledger import scope_for_get

    canonical_scope = scope_for_get(GetRequest(ref="subjects/dev.item/abc.json", detail="summary"))
    assert canonical_scope.target_subject_paths == frozenset({"subjects/dev.item/abc.json"})
    json_id_scope = scope_for_get(GetRequest(ref="dev.item/abc.json", detail="summary"))
    assert json_id_scope.target_subject_paths == frozenset({"subjects/dev.item/abc.json.json"})


def test_direct_ledger_shares_coordinator_build_slot_admission_and_memory_temp_store(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Direct-ledger reads enforce shared ``max_active_builds`` and ``PRAGMA temp_store=MEMORY``."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from cruxible_core.runtime import direct_ledger as dl_mod

    instance, evicted, _claim_id = _build_evicted_fixture(tmp_path)
    access = BodyAccessContext(principal_id="reader", can_read_body=True)

    # 1. Verify PRAGMA temp_store = MEMORY (2) on the direct-ledger SQLite handle.
    scope = dl_mod.scope_for_get(GetRequest(ref=WI1, detail="summary", at=evicted.git_oid))
    with dl_mod.direct_ledger_projection_context(
        instance, evicted, scope=scope, fallback_reason="direct_ledger_preferred"
    ):
        handle = dl_mod.active_direct_ledger_handle(instance, evicted)
        assert handle is not None
        assert tuple(handle.typed.connection.execute("PRAGMA temp_store").fetchone()) == (2,)

    # 2. Verify concurrent direct-ledger reads share max_active_builds / max_waiters admission.
    mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(
            prefer_direct_ledger=True,
            max_active_builds=1,
            max_waiters=0,
            wait_timeout_seconds=5.0,
            cache_max_bytes=0,
        )
    )
    instance.set_historical_projection_coordinator(mgr)

    entered = threading.Event()
    release = threading.Event()
    orig_build = dl_mod._build_scoped_in_memory_handle

    def _gated_build(*args: Any, **kwargs: Any) -> Any:
        entered.set()
        assert release.wait(timeout=10.0)
        return orig_build(*args, **kwargs)

    monkeypatch.setattr(dl_mod, "_build_scoped_in_memory_handle", _gated_build)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(
            service_playbill_get,
            instance,
            request=GetRequest(ref=WI1, detail="summary", at=evicted.git_oid),
            access=access,
        )
        assert entered.wait(timeout=10.0)
        assert mgr.stats().active_builds == 1

        # Second concurrent direct-ledger read refuses (max_active_builds=1, max_waiters=0).
        with pytest.raises(ReadRefusalError) as busy_exc:
            service_playbill_get(
                instance,
                request=GetRequest(ref=WI1, detail="summary", at=evicted.git_oid),
                access=access,
            )
        assert busy_exc.value.error_code == "cruxible.read.historical_build_busy"
        assert busy_exc.value.http_status == 503

        # Ephemeral projection acquisition ALSO sees the slot occupied by the direct-ledger build.
        with pytest.raises(ReadRefusalError) as proj_busy:
            with instance.bind_accepted_projection(evicted, allow_historical_build=True):
                pass
        assert proj_busy.value.error_code == "cruxible.read.historical_build_busy"

        release.set()
        res = first.result(timeout=10.0)
    assert isinstance(res.card, GetSubjectCard)
    stats = mgr.stats()
    assert stats.active_builds == 0
    assert stats.peak_active_builds == 1
    assert stats.builds_refused_busy >= 2
    assert stats.peak_estimated_sqlite_memory_bytes > 0


def test_direct_ledger_canonical_prefixes_and_evicted_named_query_parity(
    tmp_path: Path,
) -> None:
    """Canonical ``ARTIFACT_KINDS`` prefixes preserve evicted named ``QueryDefinition`` reads."""
    from cruxible_client.contracts.claim_types import parse_claim_type
    from cruxible_client.contracts.query.definitions import (
        query_definition_path,
        render_query_definition,
    )
    from cruxible_core.compiler.projection_artifacts import ARTIFACT_KINDS
    from cruxible_core.runtime.direct_ledger import _ALL_SEMANTIC_PREFIXES
    from tests.core_support._knowledge_loop_support import work_item_query

    assert "query-definitions" in _ALL_SEMANTIC_PREFIXES
    assert "procedure-mandates" in _ALL_SEMANTIC_PREFIXES
    assert "exhaust-promotions" in _ALL_SEMANTIC_PREFIXES
    assert "changesets" not in _ALL_SEMANTIC_PREFIXES
    assert "queries" not in _ALL_SEMANTIC_PREFIXES
    assert "mandates" not in _ALL_SEMANTIC_PREFIXES
    assert "promotions" not in _ALL_SEMANTIC_PREFIXES
    for entry in ARTIFACT_KINDS.entries():
        if entry.kind == "changeset":
            continue
        lead = entry.pattern.pattern.removeprefix("^").split("/", 1)[0].removesuffix("$")
        lead = lead.replace("\\.", ".")
        assert lead in _ALL_SEMANTIC_PREFIXES, entry.kind

    instance, _owner = seed_write_surface(tmp_path)
    instance.retention = RetentionSettings(generations=2)
    _write(instance, _set(WI1, "title", "named-query-target"), _set(WI1, "status", "ready"))

    tree = instance.tree_at(instance.accepted_coordinate().git_oid)
    ct_path = next(p for p in tree if p.startswith("claim-types/") and p.endswith("/title.json"))
    ct = parse_claim_type(tree[ct_path], path=ct_path)
    qdef = work_item_query(claim_type=ct)
    accept_tree(
        instance,
        {query_definition_path(qdef.identity.name): render_query_definition(qdef)},
        name="accept-named-query",
    )
    evicted = instance.accepted_coordinate()

    for step in range(4):
        _write(instance, _set(WI1, "title", f"later-title-{step}"))
    instance.evict_projection_pieces()
    assert not instance.has_retained_projection(evicted)

    fixed_time = "2026-12-13T00:00:00Z"
    proj_mgr = HistoricalProjectionCoordinator()
    instance.set_historical_projection_coordinator(proj_mgr)
    projected = service_playbill_query(
        instance,
        request=QueryRequest(
            name=qdef.identity.name, at=evicted.git_oid, evaluation_time=fixed_time
        ),
    )
    instance.clear_ephemeral_projections()

    direct_mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(prefer_direct_ledger=True, cache_max_bytes=0)
    )
    instance.set_historical_projection_coordinator(direct_mgr)
    direct = service_playbill_query(
        instance,
        request=QueryRequest(
            name=qdef.identity.name, at=evicted.git_oid, evaluation_time=fixed_time
        ),
    )
    assert direct_mgr.stats().builds_started == 0
    assert direct.rows == projected.rows
    assert direct.receipt.coordinate == projected.receipt.coordinate


def test_direct_ledger_claim_ref_semantics_and_wrong_shard_path_parity(
    tmp_path: Path,
) -> None:
    """Qualified, abbreviated, malformed batch IDs and wrong-shard paths match projected reads."""
    from cruxible_client.contracts.claims import claim_path
    from cruxible_client.contracts.errors import ClaimNotFoundError

    instance, evicted, short_claim_id = _build_evicted_fixture(tmp_path)
    access = BodyAccessContext(principal_id="reader", can_read_body=True)
    full_card = service_playbill_get(
        instance,
        request=GetRequest(ref=WI1, at=evicted.git_oid, full_ids=True),
        access=access,
    ).card
    assert isinstance(full_card, GetSubjectCard)
    claim_id = next(c.claim for c in full_card.claims if c.predicate == "title")
    assert claim_id.startswith(short_claim_id)
    canonical_path = claim_path(claim_id)
    bad_shard = "ff" if claim_id[4:6] != "ff" else "00"
    wrong_shard_path = f"claims/{bad_shard}/{claim_id}.json"

    proj_mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(direct_ledger_exact_lookups=False)
    )
    instance.set_historical_projection_coordinator(proj_mgr)
    proj_qualified = service_read_claim_batch(
        instance,
        request=ClaimReadBatchRequest(at=evicted.git_oid, claim_ids=(f"Claim:{claim_id}",)),
        access=access,
    )
    proj_abbrev = service_read_claim_batch(
        instance,
        request=ClaimReadBatchRequest(at=evicted.git_oid, claim_ids=(claim_id[:16],)),
        access=access,
    )
    proj_canonical_get = service_playbill_get(
        instance,
        request=GetRequest(ref=canonical_path, detail="evidence", at=evicted.git_oid),
        access=access,
    )
    assert proj_mgr.stats().builds_started == 1
    instance.clear_ephemeral_projections()

    direct_mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(prefer_direct_ledger=True, cache_max_bytes=0)
    )
    instance.set_historical_projection_coordinator(direct_mgr)

    # 1. Qualified Claim:CLM-... and abbreviated prefixes resolve cleanly (no ClaimFormatError).
    direct_qualified = service_read_claim_batch(
        instance,
        request=ClaimReadBatchRequest(at=evicted.git_oid, claim_ids=(f"Claim:{claim_id}",)),
        access=access,
    )
    direct_abbrev = service_read_claim_batch(
        instance,
        request=ClaimReadBatchRequest(at=evicted.git_oid, claim_ids=(claim_id[:16],)),
        access=access,
    )
    direct_qual_abbrev = service_read_claim_batch(
        instance,
        request=ClaimReadBatchRequest(at=evicted.git_oid, claim_ids=(f"Claim:{claim_id[:16]}",)),
        access=access,
    )
    assert direct_qualified.model_dump(mode="json", exclude={"evaluation_time"}) == (
        proj_qualified.model_dump(mode="json", exclude={"evaluation_time"})
    )
    assert direct_abbrev.model_dump(mode="json", exclude={"evaluation_time"}) == (
        proj_abbrev.model_dump(mode="json", exclude={"evaluation_time"})
    )
    assert direct_qual_abbrev.model_dump(mode="json", exclude={"evaluation_time"}) == (
        proj_abbrev.model_dump(mode="json", exclude={"evaluation_time"})
    )

    # 2. Malformed / too-short batch ID raises ClaimNotFoundError (not ClaimFormatError).
    with pytest.raises(ClaimNotFoundError):
        service_read_claim_batch(
            instance,
            request=ClaimReadBatchRequest(at=evicted.git_oid, claim_ids=("CLM-zz",)),
            access=access,
        )

    # 3. Canonical Claim path resolves; wrong-shard path is REFUSED (never silently rewritten).
    direct_canonical = service_playbill_get(
        instance,
        request=GetRequest(ref=canonical_path, detail="evidence", at=evicted.git_oid),
        access=access,
    )
    assert direct_canonical.evidence == proj_canonical_get.evidence
    for detail in ("evidence", "summary"):
        with pytest.raises(ReadRefusalError) as bad_path_exc:
            service_playbill_get(
                instance,
                request=GetRequest(ref=wrong_shard_path, detail=detail, at=evicted.git_oid),
                access=access,
            )
        assert bad_path_exc.value.error_code == "cruxible.get.ref_not_found"
        assert bad_path_exc.value.http_status == 404
    assert direct_mgr.stats().builds_started == 0


def test_direct_ledger_preserves_historical_pair_facts_on_evicted_subject_reads(
    tmp_path: Path,
) -> None:
    """W3B R2 #2: evicted Subject cards and detail='pairs' retain pair facts identically to MVCC."""
    from tests.core_support._pair_world import (
        COMPONENT,
        EXPOSURE,
        VULN,
        create,
        pair_world,
    )
    from tests.core_support._pair_world import write as pair_write

    instance = pair_world(tmp_path)
    instance.retention = RetentionSettings(generations=2)
    pair_write(
        instance,
        create("c1", COMPONENT, "pkg:pypi/requests@2.31.0"),
        create("v0", VULN, "CVE-2024-0"),
        create(
            "e0",
            EXPOSURE,
            {"component": {"created": "c1"}, "vulnerability": {"created": "v0"}},
        ),
        {
            "op": "set",
            "subject": {"created": "e0"},
            "field": "justification",
            "value": "vulnerable_code_not_present",
        },
        because="Seed component, vulnerability, and exposure pair fact.",
    )
    evicted = instance.accepted_coordinate()
    comp_ref = f"{COMPONENT}/pkg-pypi-requests-2.31.0"

    for idx in range(4):
        pair_write(
            instance,
            create(f"vx{idx}", VULN, f"CVE-2025-{idx}"),
            because=f"Advance generation {idx}.",
        )
    instance.evict_projection_pieces()
    assert not instance.has_retained_projection(evicted)

    access = BodyAccessContext(principal_id="reader", can_read_body=True)
    fixed_time = "2026-12-13T00:00:00Z"

    proj_mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(direct_ledger_exact_lookups=False)
    )
    instance.set_historical_projection_coordinator(proj_mgr)
    proj_summary = service_playbill_get(
        instance,
        request=GetRequest(
            ref=comp_ref, detail="summary", at=evicted.git_oid, evaluation_time=fixed_time
        ),
        access=access,
    )
    proj_pairs = service_playbill_get(
        instance,
        request=GetRequest(
            ref=comp_ref, detail="pairs", at=evicted.git_oid, evaluation_time=fixed_time
        ),
        access=access,
    )
    assert proj_mgr.stats().builds_started == 1
    instance.clear_ephemeral_projections()

    direct_mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(prefer_direct_ledger=True, cache_max_bytes=0)
    )
    instance.set_historical_projection_coordinator(direct_mgr)
    direct_summary = service_playbill_get(
        instance,
        request=GetRequest(
            ref=comp_ref, detail="summary", at=evicted.git_oid, evaluation_time=fixed_time
        ),
        access=access,
    )
    direct_pairs = service_playbill_get(
        instance,
        request=GetRequest(
            ref=comp_ref, detail="pairs", at=evicted.git_oid, evaluation_time=fixed_time
        ),
        access=access,
    )

    assert isinstance(proj_summary.card, GetSubjectCard) and proj_summary.card.pairs
    assert isinstance(direct_summary.card, GetSubjectCard)
    assert direct_summary.card.pairs == proj_summary.card.pairs
    assert proj_pairs.pairs is not None and proj_pairs.pairs.groups
    assert direct_pairs.pairs == proj_pairs.pairs
    assert direct_mgr.stats().builds_started == 0


def test_default_production_routing_18_cold_t19_lookups_two_sizes_zero_builds_o1_and_mvcc_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unmodified production default routing serves 18 cold T19 lookups with 0 builds, O(1) blobs,
    bounded memory/temp bytes, and exact value/proof/citation parity against an MVCC projection.

    Mechanical enforcement anchor for ``dev.law/bounded-historical-projection-builds`` and
    ``dev.roadmap_item/reads-without-projection`` on unmodified ``PlaybillInstance`` defaults.
    """
    from datetime import UTC, datetime

    from cruxible_client.contracts.accepted_attestations import (
        attestation_path,
        render_accepted_attestation,
    )
    from cruxible_client.contracts.claim_attestations import claim_attestation_v2_envelope_digest
    from cruxible_client.contracts.claims import claim_path
    from cruxible_client.contracts.compact_query import QueryFilterEq
    from tests.test_claims.test_claim_attestation_service import _request

    fixed_eval_time = "2026-12-13T00:00:00Z"
    fixed_eval_dt = datetime(2026, 12, 13, 0, 0, tzinfo=UTC)
    access = BodyAccessContext(principal_id="reader", can_read_body=True)

    def _normalize_payload(obj: Any) -> Any:
        # Under pinned fixed_eval_time, compare evaluation_time, proof.admission_evaluation_time,
        # and why.evaluation_time directly with zero stripping.
        return obj.model_dump(mode="json")

    def _run_world(
        subdir: str, *, subject_count: int, extra_generations: int
    ) -> tuple[dict[str, int], dict[str, int]]:
        work_dir = tmp_path / subdir
        work_dir.mkdir(parents=True)
        instance, owner = seed_write_surface(work_dir)
        instance.retention = RetentionSettings(generations=2)

        # Verify unmodified production default coordinator (no override, no budget bypass).
        assert instance._historical_projections is None
        default_budget = instance.historical_projections.budget
        assert default_budget == HistoricalProjectionBudget()
        assert default_budget.direct_ledger_exact_lookups is True
        assert default_budget.prefer_direct_ledger is False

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
            name=f"open-source-{subdir}",
        )

        # Seed target Subjects (`wi-1`, `wi-2`, `sbom.json`) in their own bounded ChangeSet
        # separately from the scaling background population so target ChangeSet sizes are
        # size-invariant across the two scale points (testing true O(1) read work).
        target_changes: tuple[Any, ...] = (
            SetChange(
                subject=WI1,
                field="title",
                value="pre-t19-adv-001",
                evidence=SectionEvidence(
                    file=SOURCE,
                    section=("Reason",),
                    observation=observed(b"# Reason\nPreT19LegacyPassageAlpha\n", ("Reason",)),
                ),
            ),
            SetChange(subject=WI1, field="status", value="ready"),
            SetChange(
                subject=f"{KIND}/wi-2",
                field="title",
                value="pre-t19-adv-002",
                evidence=SectionEvidence(
                    file=SOURCE,
                    section=("Detail",),
                    observation=observed(b"# Detail\nPreT19LegacyPassageBeta\n", ("Detail",)),
                ),
            ),
            SetChange(subject=f"{KIND}/wi-2", field="status", value="blocked"),
            SetChange(subject=f"{KIND}/sbom.json", field="title", value="pre-t19-sbom"),
        )
        seed_target = service_playbill_write(
            instance,
            request=WriteRequest(
                because="Seed pre-T19 target subjects",
                changes=target_changes,
            ),
            caller=caller(),
        )
        assert seed_target.status == "accepted", seed_target

        bg_changes: list[Any] = []
        for idx in range(2, subject_count):
            ref = f"{KIND}/wi-{idx + 1}"
            bg_changes.append(
                SetChange(subject=ref, field="title", value=f"pre-t19-adv-{idx + 1:03d}")
            )
            bg_changes.append(
                SetChange(
                    subject=ref,
                    field="status",
                    value="ready" if idx % 2 == 0 else "blocked",
                )
            )
        if bg_changes:
            seed_bg = service_playbill_write(
                instance,
                request=WriteRequest(
                    because=f"Seed pre-T19 background population ({subject_count - 2} subjects)",
                    changes=tuple(bg_changes),
                ),
                caller=caller(),
            )
            assert seed_bg.status == "accepted", seed_bg

        # Attach accepted attestations across every Subject's title Claim so attestations/
        # scales linearly with subject_count (target attestations in their own ChangeSet
        # so the target attestation ChangeSet size stays constant across scale points).
        target_att_files: dict[str, bytes] = {}
        bg_att_files: dict[str, bytes] = {}
        claim_id_1: str | None = None
        claim_id_2: str | None = None
        for idx in range(subject_count):
            ref = f"{KIND}/wi-{idx + 1}"
            card = service_playbill_get(
                instance,
                request=GetRequest(ref=ref, full_ids=True),
                access=access,
            ).card
            assert isinstance(card, GetSubjectCard)
            cid = next(c.claim for c in card.claims if c.predicate == "title")
            if idx == 0:
                claim_id_1 = cid
            elif idx == 1:
                claim_id_2 = cid
            env = _request(
                instance, owner, cid, work_dir / f"att-{idx}", stance="support"
            ).attestation
            att_path_val = attestation_path(claim_attestation_v2_envelope_digest(env))
            att_bytes = render_accepted_attestation(env)
            if idx < 2:
                target_att_files[att_path_val] = att_bytes
            else:
                bg_att_files[att_path_val] = att_bytes
        if bg_att_files:
            accept_tree(instance, bg_att_files, name=f"pre-t19-bg-attestations-{subdir}")
        accept_tree(instance, target_att_files, name=f"pre-t19-target-attestations-{subdir}")
        evicted = instance.accepted_coordinate()
        assert claim_id_1 is not None and claim_id_2 is not None

        # T19-style post-migration revisions advancing well past retention.
        retained_coord = evicted
        for step in range(extra_generations):
            _write(
                instance,
                _set(WI1, "title", f"post-t19-migrated-{step}"),
                _set(f"{KIND}/wi-2", "title", f"post-t19-wi2-{step}"),
            )
            if step == extra_generations - 2:
                retained_coord = instance.accepted_coordinate()
        instance.evict_projection_pieces()

        # Reopen a fresh unmodified PlaybillInstance so no seeding-phase in-memory
        # caches leak into cold read measurements; warm history.sqlite3 once.
        instance._accepted_history_index.close()
        instance = PlaybillInstance.open(instance.root, trust_root=instance.trust_root)
        instance.retention = RetentionSettings(generations=2)
        assert instance._historical_projections is None
        assert instance.historical_projections.budget == HistoricalProjectionBudget()
        proj_dir = _projections(instance)
        assert not instance.has_retained_projection(evicted)
        assert instance.has_retained_projection(retained_coord)
        assert not instance.historical_projections.has_cached_snapshot(proj_dir, evicted)

        with instance.accepted_history_reader():
            pass

        client_at = ClientAcceptedCoordinate(
            git_oid=evicted.git_oid,
            semantic_root=evicted.semantic_root,
            generation_root=evicted.generation_root,
            compiler_digest=evicted.compiler.rule_digest,
        )

        # 18 distinct cold/evicted T19-pattern exact lookups.
        lookups: list[tuple[str, Any]] = [
            (
                "01_get_subject_summary",
                lambda: service_playbill_get(
                    instance,
                    request=GetRequest(
                        ref=WI1,
                        detail="summary",
                        at=evicted.git_oid,
                        evaluation_time=fixed_eval_time,
                    ),
                    access=access,
                ),
            ),
            (
                "02_get_subject_canonical_path",
                lambda: service_playbill_get(
                    instance,
                    request=GetRequest(
                        ref=f"subjects/{KIND}/wi-1.json",
                        detail="summary",
                        at=evicted.git_oid,
                        evaluation_time=fixed_eval_time,
                    ),
                    access=access,
                ),
            ),
            (
                "03_get_subject_qualified",
                lambda: service_playbill_get(
                    instance,
                    request=GetRequest(
                        ref=f"Subject:{KIND}/wi-2",
                        detail="summary",
                        at=evicted.git_oid,
                        evaluation_time=fixed_eval_time,
                    ),
                    access=access,
                ),
            ),
            (
                "04_get_subject_json_suffix",
                lambda: service_playbill_get(
                    instance,
                    request=GetRequest(
                        ref=f"{KIND}/sbom.json",
                        detail="summary",
                        at=evicted.git_oid,
                        evaluation_time=fixed_eval_time,
                    ),
                    access=access,
                ),
            ),
            (
                "05_get_subject_slot_summary",
                lambda: service_playbill_get(
                    instance,
                    request=GetRequest(
                        ref=f"{WI1}#title",
                        detail="summary",
                        at=evicted.git_oid,
                        evaluation_time=fixed_eval_time,
                    ),
                    access=access,
                ),
            ),
            (
                "06_get_subject_evidence",
                lambda: service_playbill_get(
                    instance,
                    request=GetRequest(
                        ref=WI1,
                        detail="evidence",
                        at=evicted.git_oid,
                        evaluation_time=fixed_eval_time,
                    ),
                    access=access,
                ),
            ),
            (
                "07_get_subject_proof",
                lambda: service_playbill_get(
                    instance,
                    request=GetRequest(
                        ref=WI1,
                        detail="proof",
                        at=evicted.git_oid,
                        evaluation_time=fixed_eval_time,
                    ),
                    access=access,
                ),
            ),
            (
                "08_get_subject_why",
                lambda: service_playbill_get(
                    instance,
                    request=GetRequest(
                        ref=WI1,
                        detail="why",
                        at=evicted.git_oid,
                        evaluation_time=fixed_eval_time,
                    ),
                    access=access,
                ),
            ),
            (
                "09_get_claim_evidence_full",
                lambda: service_playbill_get(
                    instance,
                    request=GetRequest(
                        ref=claim_id_1,
                        detail="evidence",
                        at=evicted.git_oid,
                        full_coordinate=True,
                        full_ids=True,
                        evaluation_time=fixed_eval_time,
                    ),
                    access=access,
                ),
            ),
            (
                "10_get_claim_evidence_qualified",
                lambda: service_playbill_get(
                    instance,
                    request=GetRequest(
                        ref=f"Claim:{claim_id_1}",
                        detail="evidence",
                        at=evicted.git_oid,
                        full_coordinate=True,
                        full_ids=True,
                        evaluation_time=fixed_eval_time,
                    ),
                    access=access,
                ),
            ),
            (
                "11_get_claim_evidence_abbrev",
                lambda: service_playbill_get(
                    instance,
                    request=GetRequest(
                        ref=claim_id_1[:16],
                        detail="evidence",
                        at=evicted.git_oid,
                        full_coordinate=True,
                        full_ids=True,
                        evaluation_time=fixed_eval_time,
                    ),
                    access=access,
                ),
            ),
            (
                "12_get_claim_evidence_canonical_path",
                lambda: service_playbill_get(
                    instance,
                    request=GetRequest(
                        ref=claim_path(claim_id_1),
                        detail="evidence",
                        at=evicted.git_oid,
                        full_coordinate=True,
                        full_ids=True,
                        evaluation_time=fixed_eval_time,
                    ),
                    access=access,
                ),
            ),
            (
                "13_get_claim_summary",
                lambda: service_playbill_get(
                    instance,
                    request=GetRequest(
                        ref=claim_id_1,
                        detail="summary",
                        at=evicted.git_oid,
                        full_coordinate=True,
                        full_ids=True,
                        evaluation_time=fixed_eval_time,
                    ),
                    access=access,
                ),
            ),
            (
                "14_get_claim_proof",
                lambda: service_playbill_get(
                    instance,
                    request=GetRequest(
                        ref=claim_id_1,
                        detail="proof",
                        at=evicted.git_oid,
                        full_coordinate=True,
                        full_ids=True,
                        evaluation_time=fixed_eval_time,
                    ),
                    access=access,
                ),
            ),
            (
                "15_claim_batch_subject",
                lambda: service_read_claim_batch(
                    instance,
                    request=ClaimReadBatchRequest(
                        at=evicted.git_oid,
                        subject_paths=(f"subjects/{KIND}/wi-1.json",),
                        evaluation_time=fixed_eval_dt,
                    ),
                    access=access,
                ),
            ),
            (
                "16_claim_batch_qualified_and_abbrev",
                lambda: service_read_claim_batch(
                    instance,
                    request=ClaimReadBatchRequest(
                        at=evicted.git_oid,
                        claim_ids=(f"Claim:{claim_id_1}", claim_id_2[:16]),
                        evaluation_time=fixed_eval_dt,
                    ),
                    access=access,
                ),
            ),
            (
                "17_claim_values_subject",
                lambda: service_read_claim_values(
                    instance,
                    request=ClaimValuesRequest(
                        at=client_at,
                        subject_paths=(f"subjects/{KIND}/wi-1.json",),
                        evaluation_time=fixed_eval_dt,
                    ),
                ),
            ),
            (
                "18_exact_query_subject_id",
                lambda: service_playbill_query(
                    instance,
                    request=QueryRequest(
                        kind=KIND,
                        where=(QueryFilterEq(field="subject_id", eq="wi-1"),),
                        select=("title", "status"),
                        at=evicted.git_oid,
                        evaluation_time=fixed_eval_time,
                    ),
                ),
            ),
        ]
        assert len(lookups) == 18

        # Healthy head & retained-window reads must incur 0 builds and 0 direct-ledger reads.
        ctrl_before = instance.historical_projections.stats()
        head_card = service_playbill_get(
            instance, request=GetRequest(ref=WI1, detail="summary"), access=access
        )
        assert isinstance(head_card.card, GetSubjectCard)
        assert [c.value for c in head_card.card.claims if c.predicate == "title"] == [
            f"post-t19-migrated-{extra_generations - 1}"
        ]
        ret_card = service_playbill_get(
            instance,
            request=GetRequest(ref=WI1, detail="summary", at=retained_coord.git_oid),
            access=access,
        )
        assert isinstance(ret_card.card, GetSubjectCard)
        ctrl_after = instance.historical_projections.stats()
        assert ctrl_after.builds_started - ctrl_before.builds_started == 0
        assert ctrl_after.direct_ledger_reads - ctrl_before.direct_ledger_reads == 0

        from cruxible_core.ledger.git import GitLedger
        from cruxible_core.storage import capture_metadata as cm_mod
        from cruxible_core.storage.cas import ContentAddressedBodyStore

        counters: dict[str, int] = {
            "git_blob_oids": 0,
            "git_blob_bytes": 0,
            "list_tree_calls": 0,
            "list_tree_entries": 0,
            "blob_refs_at_calls": 0,
            "read_tree_calls": 0,
            "immutable_tree_at_calls": 0,
            "cas_reads": 0,
            "cas_bytes": 0,
        }
        orig_read_blobs = GitLedger.read_blobs
        orig_list_tree = GitLedger.list_tree_with_sizes
        orig_blob_refs_at = GitLedger.blob_refs_at
        orig_read_tree = GitLedger.read_tree
        orig_immutable_tree = PlaybillInstance.immutable_tree_at
        orig_cas_verified = ContentAddressedBodyStore._verified_bytes

        def _counting_read_blobs(self: GitLedger, oids: Any) -> dict[str, bytes]:
            res = orig_read_blobs(self, oids)
            counters["git_blob_oids"] += len(res)
            counters["git_blob_bytes"] += sum(len(raw) for raw in res.values())
            return res

        def _counting_list_tree(self: GitLedger, oid: str, *args: Any, **kwargs: Any) -> Any:
            res = orig_list_tree(self, oid, *args, **kwargs)
            counters["list_tree_calls"] += 1
            counters["list_tree_entries"] += len(res)
            return res

        def _counting_blob_refs_at(self: GitLedger, oid: str) -> Any:
            counters["blob_refs_at_calls"] += 1
            return orig_blob_refs_at(self, oid)

        def _counting_read_tree(self: GitLedger, oid: str) -> dict[str, bytes]:
            counters["read_tree_calls"] += 1
            return orig_read_tree(self, oid)

        def _counting_immutable_tree(self: PlaybillInstance, oid: str) -> Any:
            counters["immutable_tree_at_calls"] += 1
            return orig_immutable_tree(self, oid)

        def _counting_cas_verified(
            self: ContentAddressedBodyStore, digest: str, *args: Any, **kwargs: Any
        ) -> bytes:
            raw = orig_cas_verified(self, digest, *args, **kwargs)
            counters["cas_reads"] += 1
            counters["cas_bytes"] += len(raw)
            return raw

        proj_files_before = sorted(p.name for p in proj_dir.iterdir())
        stats_before = instance.historical_projections.stats()

        direct_outputs: dict[str, Any] = {}
        lookup_metrics: dict[str, dict[str, int]] = {}
        with monkeypatch.context() as patch:
            patch.setattr(GitLedger, "read_blobs", _counting_read_blobs)
            patch.setattr(GitLedger, "list_tree_with_sizes", _counting_list_tree)
            patch.setattr(GitLedger, "blob_refs_at", _counting_blob_refs_at)
            patch.setattr(GitLedger, "read_tree", _counting_read_tree)
            patch.setattr(PlaybillInstance, "immutable_tree_at", _counting_immutable_tree)
            patch.setattr(ContentAddressedBodyStore, "_verified_bytes", _counting_cas_verified)
            for name, fn in lookups:
                # Start every single lookup genuinely cold (no cross-lookup memo masking).
                instance._blob_bytes_memo.clear()
                instance.claim_law_memo.clear()
                instance.query_vocabulary_memo.clear()
                instance.parsed_claim_memo.clear()
                instance.admission_artifact_memo.clear()
                cm_mod._ENVELOPES.clear()
                for k in counters:
                    counters[k] = 0
                direct_outputs[name] = fn()
                lookup_metrics[name] = dict(counters)

        stats_after = instance.historical_projections.stats()
        builds_delta = stats_after.builds_started - stats_before.builds_started
        direct_delta = stats_after.direct_ledger_reads - stats_before.direct_ledger_reads
        assert builds_delta == 0, (
            f"Expected 0 full builds under default routing, got {builds_delta}"
        )
        assert stats_after.builds_completed - stats_before.builds_completed == 0
        assert direct_delta == 18, f"Expected 18 direct-ledger reads, got {direct_delta}"
        assert stats_after.total_temp_bytes == 0
        assert stats_after.peak_estimated_memory_bytes <= default_budget.max_build_memory_bytes
        assert sorted(p.name for p in proj_dir.iterdir()) == proj_files_before
        assert list(proj_dir.glob(f"{EPHEMERAL_DIR_PREFIX}*")) == []
        for name, m in lookup_metrics.items():
            assert m["blob_refs_at_calls"] == 0, f"{name} enumerated full tree via blob_refs_at"
            assert m["read_tree_calls"] == 0, f"{name} materialized full tree via read_tree"
            assert m["immutable_tree_at_calls"] == 0, (
                f"{name} eagerly materialized immutable_tree_at"
            )

        # Sanity-check pre-T19 values, citations, and attestations were served (never HEAD).
        ev_full = direct_outputs["09_get_claim_evidence_full"]
        assert isinstance(ev_full.evidence, GetEvidence)
        assert ev_full.evidence.value == "pre-t19-adv-001"
        assert len(ev_full.evidence.captures) == 1
        assert ev_full.evidence.captures[0].passage is not None
        assert "PreT19LegacyPassageAlpha" in ev_full.evidence.captures[0].passage
        assert len(ev_full.evidence.attestations) == 1
        assert direct_outputs["18_exact_query_subject_id"].rows[0]["title"] == "pre-t19-adv-001"

        # Now build a genuine MVCC reference projection on evicted and verify 100% parity
        # across all 18 lookups (values, coordinates, proofs, citations, attestations).
        ref_before = instance.historical_projections.stats()
        with instance.bind_accepted_projection(evicted, allow_historical_build=True):
            ref_mid = instance.historical_projections.stats()
            assert ref_mid.builds_started - ref_before.builds_started == 1
            for name, fn in lookups:
                expected = fn()
                assert _normalize_payload(direct_outputs[name]) == _normalize_payload(expected), (
                    f"Parity mismatch on {name}"
                )
        instance.clear_ephemeral_projections()
        instance._accepted_history_index.close()
        assert list(proj_dir.glob(f"{EPHEMERAL_DIR_PREFIX}*")) == []

        summary = {
            "builds_started": builds_delta,
            "direct_ledger_reads": direct_delta,
            "total_temp_bytes": stats_after.total_temp_bytes,
            "peak_estimated_memory_bytes": stats_after.peak_estimated_memory_bytes,
            "total_git_blob_oids": sum(m["git_blob_oids"] for m in lookup_metrics.values()),
            "total_git_blob_bytes": sum(m["git_blob_bytes"] for m in lookup_metrics.values()),
            "total_list_tree_calls": sum(m["list_tree_calls"] for m in lookup_metrics.values()),
            "total_list_tree_entries": sum(m["list_tree_entries"] for m in lookup_metrics.values()),
            "total_cas_reads": sum(m["cas_reads"] for m in lookup_metrics.values()),
            "total_cas_bytes": sum(m["cas_bytes"] for m in lookup_metrics.values()),
        }
        return lookup_metrics, summary

    small_counts, small_summary = _run_world("small", subject_count=6, extra_generations=6)
    large_counts, large_summary = _run_world("large", subject_count=30, extra_generations=24)

    assert small_summary["builds_started"] == 0
    assert large_summary["builds_started"] == 0
    assert small_summary["total_temp_bytes"] == 0
    assert large_summary["total_temp_bytes"] == 0
    prefix_lookups = {
        "11_get_claim_evidence_abbrev",
        "16_claim_batch_qualified_and_abbrev",
    }
    for name in small_counts:
        exact_keys = (
            "git_blob_oids",
            "list_tree_calls",
            "blob_refs_at_calls",
            "read_tree_calls",
            "immutable_tree_at_calls",
            "cas_reads",
            "cas_bytes",
        )
        for metric_key in exact_keys:
            assert large_counts[name][metric_key] == small_counts[name][metric_key], (
                f"Lookup {name} {metric_key} grew across sizes: "
                f"small={small_counts[name][metric_key]} large={large_counts[name][metric_key]}"
            )
        if name in prefix_lookups:
            # Prefix lookups inspect a single 1/256th hex shard (`claims/<2hex>`),
            # so entry count is bounded by O(claims / 256) while blob reads stay O(1).
            assert large_counts[name]["list_tree_entries"] <= (
                small_counts[name]["list_tree_entries"] + 4
            ), (
                f"Lookup {name} shard list_tree_entries grew excessively: "
                f"small={small_counts[name]['list_tree_entries']} "
                f"large={large_counts[name]['list_tree_entries']}"
            )
        else:
            assert (
                large_counts[name]["list_tree_entries"] == small_counts[name]["list_tree_entries"]
            ), (
                f"Lookup {name} list_tree_entries grew across sizes: "
                f"small={small_counts[name]['list_tree_entries']} "
                f"large={large_counts[name]['list_tree_entries']}"
            )
        # Raw blob input bytes stay strictly O(1) (identical or within tiny metadata jitter).
        assert large_counts[name]["git_blob_bytes"] <= small_counts[name]["git_blob_bytes"] + 512, (
            f"Lookup {name} git_blob_bytes grew across sizes: "
            f"small={small_counts[name]['git_blob_bytes']} "
            f"large={large_counts[name]['git_blob_bytes']}"
        )


def test_default_production_routing_pairs_c14_attachments_sql_and_oversized_refusal(
    tmp_path: Path,
) -> None:
    """Default production routing preserves pairs, C14, W3D attachments, SQL, and 503 refusals."""
    from cruxible_client.contracts.authoring.models import (
        SnapshotSelectionObservation,
        SnapshotSelectionSelector,
    )
    from cruxible_client.contracts.compact_query import QueryFilterEq
    from cruxible_client.contracts.sources import SnapshotSourceSpec
    from cruxible_client.contracts.sql_read import SqlReadRequest
    from cruxible_core.service.discovery.sql_read import service_playbill_sql
    from tests.core_support._pair_world import (
        COMPONENT,
        EXPOSURE,
        VULN,
        create,
        pair_world,
    )
    from tests.core_support._pair_world import write as pair_write

    access = BodyAccessContext(principal_id="reader", can_read_body=True)
    fixed_time = "2026-12-13T00:00:00Z"

    # 1. Evicted Subject detail="pairs" + card under unmodified default routing -> 0 builds.
    pair_dir = tmp_path / "pairs"
    pair_dir.mkdir()
    p_inst = pair_world(pair_dir)
    p_inst.retention = RetentionSettings(generations=2)
    assert p_inst._historical_projections is None
    pair_write(
        p_inst,
        create("c1", COMPONENT, "pkg:pypi/requests@2.31.0"),
        create("v0", VULN, "CVE-2024-0"),
        create(
            "e0",
            EXPOSURE,
            {"component": {"created": "c1"}, "vulnerability": {"created": "v0"}},
        ),
        {
            "op": "set",
            "subject": {"created": "e0"},
            "field": "justification",
            "value": "vulnerable_code_not_present",
        },
        because="Seed exposure pair.",
    )
    p_evicted = p_inst.accepted_coordinate()
    comp_ref = f"{COMPONENT}/pkg-pypi-requests-2.31.0"
    for idx in range(4):
        pair_write(p_inst, create(f"vx{idx}", VULN, f"CVE-2025-{idx}"), because=f"Advance {idx}.")
    p_inst.evict_projection_pieces()
    assert not p_inst.has_retained_projection(p_evicted)

    p_before = p_inst.historical_projections.stats()
    d_sum = service_playbill_get(
        p_inst,
        request=GetRequest(
            ref=comp_ref, detail="summary", at=p_evicted.git_oid, evaluation_time=fixed_time
        ),
        access=access,
    )
    d_pairs = service_playbill_get(
        p_inst,
        request=GetRequest(
            ref=comp_ref, detail="pairs", at=p_evicted.git_oid, evaluation_time=fixed_time
        ),
        access=access,
    )
    p_after = p_inst.historical_projections.stats()
    assert p_after.builds_started - p_before.builds_started == 0
    with p_inst.bind_accepted_projection(p_evicted, allow_historical_build=True):
        m_sum = service_playbill_get(
            p_inst,
            request=GetRequest(
                ref=comp_ref, detail="summary", at=p_evicted.git_oid, evaluation_time=fixed_time
            ),
            access=access,
        )
        m_pairs = service_playbill_get(
            p_inst,
            request=GetRequest(
                ref=comp_ref, detail="pairs", at=p_evicted.git_oid, evaluation_time=fixed_time
            ),
            access=access,
        )
    assert isinstance(d_sum.card, GetSubjectCard) and isinstance(m_sum.card, GetSubjectCard)
    assert d_sum.card.pairs == m_sum.card.pairs
    assert d_pairs.pairs == m_pairs.pairs
    p_inst.clear_ephemeral_projections()

    # 2. W3D ClaimEvidenceAttachment + C14 restricted withholding under unmodified default routing.
    att_dir = tmp_path / "attachments"
    att_dir.mkdir()
    a_inst, _owner = seed_write_surface(att_dir)
    a_inst.retention = RetentionSettings(generations=2)
    assert a_inst._historical_projections is None

    def _stage_snap(source_id: str, payload: bytes) -> tuple[dict[str, Any], dict[str, Any]]:
        import hashlib

        digest = "sha256:" + hashlib.sha256(payload).hexdigest()
        a_inst.body_store().store(payload)
        src = {
            "source_id": source_id,
            "spec": SnapshotSourceSpec(body_digest=digest, byte_length=len(payload)).model_dump(
                mode="json"
            ),
        }
        obs = SnapshotSelectionObservation(
            source_id=source_id,
            source_content_digest=digest,
            source_byte_length=len(payload),
            selector=SnapshotSelectionSelector(mode="whole"),
            selected_bytes_digest=digest,
        )
        ev = {
            "kind": "snapshot",
            "source_id": source_id,
            "whole": True,
            "observation": obs.model_dump(mode="json"),
        }
        return src, ev

    src1, ev1 = _stage_snap("snap.att-base", b"base-evidence-bytes\n")
    src2, ev2 = _stage_snap("snap.att-extra", b"attached-evidence-bytes\n")
    w_base = service_playbill_write(
        a_inst,
        request=WriteRequest.model_validate(
            {
                "because": "Seed base cited Claim.",
                "sources": [src1],
                "changes": [
                    {
                        "op": "set",
                        "subject": WI1,
                        "field": "status",
                        "value": "ready",
                        "evidence": ev1,
                    }
                ],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert w_base.status == "accepted", w_base
    att_claim_id = w_base.changes[0].claim
    assert att_claim_id is not None

    w_extra = service_playbill_write(
        a_inst,
        request=WriteRequest.model_validate(
            {
                "because": "Attach second citation via W3D ClaimEvidenceAttachment.",
                "sources": [src2],
                "changes": [
                    {
                        "op": "set",
                        "subject": WI1,
                        "field": "status",
                        "value": "ready",
                        "evidence": ev2,
                    }
                ],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert w_extra.status == "accepted", w_extra
    a_evicted = a_inst.accepted_coordinate()
    for step in range(4):
        _write(a_inst, _set(WI1, "title", f"later-att-{step}"))
    a_inst.evict_projection_pieces()
    assert not a_inst.has_retained_projection(a_evicted)

    a_before = a_inst.historical_projections.stats()
    d_att_ev = service_playbill_get(
        a_inst,
        request=GetRequest(
            ref=att_claim_id,
            detail="evidence",
            at=a_evicted.git_oid,
            full_ids=True,
            full_coordinate=True,
            evaluation_time=fixed_time,
        ),
        access=access,
    )
    d_att_card = service_playbill_get(
        a_inst,
        request=GetRequest(
            ref=WI1,
            detail="summary",
            at=a_evicted.git_oid,
            full_ids=True,
            evaluation_time=fixed_time,
        ),
        access=access,
    )
    a_after = a_inst.historical_projections.stats()
    assert a_after.builds_started - a_before.builds_started == 0
    assert isinstance(d_att_ev.evidence, GetEvidence)
    assert len(d_att_ev.evidence.captures) == 2

    with a_inst.bind_accepted_projection(a_evicted, allow_historical_build=True):
        m_att_ev = service_playbill_get(
            a_inst,
            request=GetRequest(
                ref=att_claim_id,
                detail="evidence",
                at=a_evicted.git_oid,
                full_ids=True,
                full_coordinate=True,
                evaluation_time=fixed_time,
            ),
            access=access,
        )
        m_att_card = service_playbill_get(
            a_inst,
            request=GetRequest(
                ref=WI1,
                detail="summary",
                at=a_evicted.git_oid,
                full_ids=True,
                evaluation_time=fixed_time,
            ),
            access=access,
        )
    assert d_att_ev.model_dump(mode="json", exclude={"evaluation_time"}) == m_att_ev.model_dump(
        mode="json", exclude={"evaluation_time"}
    )
    assert d_att_card.model_dump(mode="json", exclude={"evaluation_time"}) == m_att_card.model_dump(
        mode="json", exclude={"evaluation_time"}
    )
    a_inst.clear_ephemeral_projections()

    # 2b. C14 restricted-capture withholding under unmodified production default routing (0 builds).
    c14_dir = tmp_path / "c14_default"
    c14_dir.mkdir()
    c14_inst, _c14_owner = seed_write_surface(c14_dir)
    c14_inst.retention = RetentionSettings(generations=2)
    assert c14_inst._historical_projections is None
    sealed = foreign_source_capture_contract(SOURCE).model_copy(
        update={"body_access": "restricted"}
    )
    accept_tree(
        c14_inst,
        {capture_contract_path(sealed.identity.name): render_capture_contract(sealed)},
        name="sealed-default-routing",
    )
    c14_write = service_playbill_write(
        c14_inst,
        request=WriteRequest(
            because="Restricted evidence under default routing",
            changes=(
                SetChange(
                    subject=WI1,
                    field="status",
                    value="ready",
                    evidence=SectionEvidence(
                        file=SOURCE,
                        section=("Reason",),
                        observation=observed(b"# Reason\nTopSecretDefaultRouting\n", ("Reason",)),
                    ),
                ),
            ),
        ),
        caller=caller(),
    )
    assert c14_write.status == "accepted", c14_write
    c14_evicted = c14_inst.accepted_coordinate()
    c14_card = service_playbill_get(
        c14_inst,
        request=GetRequest(ref=WI1, at=c14_evicted.git_oid, full_ids=True),
        access=access,
    ).card
    assert isinstance(c14_card, GetSubjectCard)
    c14_claim_id = next(c.claim for c in c14_card.claims if c.predicate == "status")
    for step in range(4):
        _write(c14_inst, _set(WI1, "title", f"c14-later-{step}"))
    c14_inst.evict_projection_pieces()
    assert not c14_inst.has_retained_projection(c14_evicted)

    keyholder = BodyAccessContext(
        principal_id="keyholder", can_read_body=True, can_read_restricted=True
    )
    unprivileged = BodyAccessContext(
        principal_id="reader", can_read_body=True, can_read_restricted=False
    )
    c14_before = c14_inst.historical_projections.stats()
    c14_priv = service_playbill_get(
        c14_inst,
        request=GetRequest(ref=c14_claim_id, detail="evidence", at=c14_evicted.git_oid),
        access=keyholder,
    )
    c14_unpriv = service_playbill_get(
        c14_inst,
        request=GetRequest(ref=c14_claim_id, detail="evidence", at=c14_evicted.git_oid),
        access=unprivileged,
    )
    c14_batch_req = ClaimReadBatchRequest(
        at=c14_evicted.git_oid, subject_paths=(f"subjects/{KIND}/wi-1.json",)
    )
    c14_batch_priv = service_read_claim_batch(c14_inst, request=c14_batch_req, access=keyholder)
    c14_batch_unpriv = service_read_claim_batch(
        c14_inst, request=c14_batch_req, access=unprivileged
    )
    c14_after = c14_inst.historical_projections.stats()
    assert c14_after.builds_started - c14_before.builds_started == 0
    assert isinstance(c14_priv.evidence, GetEvidence)
    assert isinstance(c14_unpriv.evidence, GetEvidence)
    assert any(
        cap.passage and "TopSecretDefaultRouting" in cap.passage
        for cap in c14_priv.evidence.captures
    )
    assert all(
        cap.passage is None and cap.byte_length is None for cap in c14_unpriv.evidence.captures
    )
    assert c14_batch_priv.withheld is None
    assert c14_batch_unpriv.withheld is not None
    assert sealed.identity.qualified in c14_batch_unpriv.withheld.capture_kinds

    # 3. Evicted SQL + intact oversized-query refusal under default production routing policy
    #    (direct_ledger_exact_lookups=True, prefer_direct_ledger=False, NO budget bypass).
    ov_dir = tmp_path / "oversized"
    ov_dir.mkdir()
    ov_inst, ov_evicted, ov_claim_id = _build_evicted_fixture(
        ov_dir, subject_count=40, extra_generations=5
    )

    # First verify SQL at evicted coordinate under completely unmodified default routing.
    assert ov_inst._historical_projections is None
    sql_res = service_playbill_sql(
        ov_inst,
        request=SqlReadRequest(
            sql=(
                "SELECT subject_id, literal_text FROM subjects s "
                "JOIN claims c ON c.subject_path = s.path "
                "WHERE s.subject_id = 'wi-1' AND c.predicate = ? AND c.lifecycle = 'live'"
            ),
            params=(f"{KIND}.title",),
            at=ov_evicted.git_oid,
        ),
        can_read_restricted=True,
    )
    assert sql_res.coordinate.git_oid == ov_evicted.git_oid
    assert sql_res.rows == ({"subject_id": "wi-1", "literal_text": "evicted-cited-title"},)
    ov_inst.clear_ephemeral_projections()

    # Now constrain max_build_memory_bytes so full-kind query and SQL exceed budget while exact
    # point reads remain comfortably within budget under default routing policy.
    tight_mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(
            max_build_memory_bytes=6 * 1024 * 1024,
            cache_max_bytes=0,
        )
    )
    assert tight_mgr.budget.direct_ledger_exact_lookups is True
    assert tight_mgr.budget.prefer_direct_ledger is False
    ov_inst.set_historical_projection_coordinator(tight_mgr)

    # Exact lookups succeed with 0 full projection builds even under tight memory budget!
    ex_ev = service_playbill_get(
        ov_inst,
        request=GetRequest(ref=ov_claim_id, detail="evidence", at=ov_evicted.git_oid),
        access=access,
    )
    assert isinstance(ex_ev.evidence, GetEvidence)
    assert ex_ev.evidence.value == "evicted-cited-title"

    ex_card = service_playbill_get(
        ov_inst,
        request=GetRequest(ref=WI1, detail="summary", at=ov_evicted.git_oid),
        access=access,
    )
    assert isinstance(ex_card.card, GetSubjectCard)
    assert [c.value for c in ex_card.card.claims if c.predicate == "title"] == [
        "evicted-cited-title"
    ]

    ex_query = service_playbill_query(
        ov_inst,
        request=QueryRequest(
            kind=KIND,
            where=(QueryFilterEq(field="subject_id", eq="wi-1"),),
            select=("title",),
            at=ov_evicted.git_oid,
        ),
    )
    assert ex_query.rows[0]["title"] == "evicted-cited-title"
    assert tight_mgr.stats().builds_started == 0

    # Oversized wide query and SQL MUST STILL refuse with 503 (never bypass budget or serve HEAD)!
    with pytest.raises(ReadRefusalError) as wide_q_exc:
        service_playbill_query(
            ov_inst,
            request=QueryRequest(kind=KIND, select=("title",), at=ov_evicted.git_oid),
        )
    assert wide_q_exc.value.error_code == "cruxible.read.historical_build_memory_budget_exceeded"
    assert wide_q_exc.value.http_status == 503

    with pytest.raises(ReadRefusalError) as wide_sql_exc:
        service_playbill_sql(
            ov_inst,
            request=SqlReadRequest(
                sql="SELECT subject_id FROM subjects",
                at=ov_evicted.git_oid,
            ),
            can_read_restricted=True,
        )
    assert wide_sql_exc.value.error_code == "cruxible.read.historical_build_memory_budget_exceeded"
    assert wide_sql_exc.value.http_status == 503
    assert tight_mgr.stats().total_temp_bytes == 0
    assert list(_projections(ov_inst).glob(f"{EPHEMERAL_DIR_PREFIX}*")) == []


# ---------------------------------------------------------------------------
# R1 regression suite (Findings #1–#9 + C14 access-order)
# ---------------------------------------------------------------------------


def test_prior_history_checkpoint_rebuilds_attachment_and_nested_claim_object_links_on_reopen(
    tmp_path: Path,
) -> None:
    """Finding #1: a valid pre-v2 history checkpoint rebuilds missing links on reopen."""
    import hashlib
    import json
    import sqlite3

    from cruxible_client.contracts.authoring.models import (
        SnapshotSelectionObservation,
        SnapshotSelectionSelector,
    )
    from cruxible_client.contracts.projection import AcceptedCoordinate
    from cruxible_client.contracts.sources import SnapshotSourceSpec
    from cruxible_core.indexes.history import history_index as history_mod
    from tests.core_support._pair_world import COMPONENT, VULN, accepted, create, pair_world
    from tests.core_support._pair_world import write as pair_write

    access = BodyAccessContext(principal_id="reader", can_read_body=True)
    fixed_time = "2026-12-13T00:00:00Z"

    inst = pair_world(tmp_path)
    inst.retention = RetentionSettings(generations=2)
    assert inst._historical_projections is None

    def _stage_snap(source_id: str, payload: bytes) -> tuple[dict[str, Any], dict[str, Any]]:
        digest = "sha256:" + hashlib.sha256(payload).hexdigest()
        inst.body_store().store(payload)
        src = {
            "source_id": source_id,
            "spec": SnapshotSourceSpec(body_digest=digest, byte_length=len(payload)).model_dump(
                mode="json"
            ),
        }
        obs = SnapshotSelectionObservation(
            source_id=source_id,
            source_content_digest=digest,
            source_byte_length=len(payload),
            selector=SnapshotSelectionSelector(mode="whole"),
            selected_bytes_digest=digest,
        )
        ev = {
            "kind": "snapshot",
            "source_id": source_id,
            "whole": True,
            "observation": obs.model_dump(mode="json"),
        }
        return src, ev

    # Seed subjects and a nested `NoneClaimObject(of=SubjectClaimObject)` Claim (`affected_by`).
    accepted(
        pair_write(
            inst,
            create("c1", COMPONENT, "pkg:pypi/r1-lib@1.0.0"),
            create("v1", VULN, "CVE-2026-1001"),
            because="Seed component and vulnerability for nested object test.",
        )
    )
    comp_ref = f"{COMPONENT}/pkg-pypi-r1-lib-1.0.0"
    vuln_ref = f"{VULN}/cve-2026-1001"
    vuln_path = f"subjects/{vuln_ref}.json"
    nested_out = accepted(
        pair_write(
            inst,
            {
                "op": "add",
                "subject": comp_ref,
                "field": "affected_by",
                "value": {"none": vuln_ref},
            },
            because="Seed nested NoneClaimObject(of=SubjectClaimObject).",
        )
    )
    assert any(c.op == "add" for c in nested_out.changes)

    # Seed a snapshot-cited Claim + W3D ClaimEvidenceAttachment on `comp_ref`.
    src1, ev1 = _stage_snap("snap.r1-base", b"r1-base-body\n")
    src2, ev2 = _stage_snap("snap.r1-extra", b"r1-extra-body\n")
    att_base = accepted(
        pair_write(
            inst,
            {
                "op": "add",
                "subject": comp_ref,
                "field": "semantic.alias",
                "value": "r1-reviewed-alias",
                "evidence": ev1,
            },
            sources=[src1],
            full_ids=True,
            because="Seed snapshot-cited alias Claim.",
        )
    )
    att_claim_id = att_base.changes[0].claim
    assert att_claim_id is not None

    accepted(
        pair_write(
            inst,
            {
                "op": "add",
                "subject": comp_ref,
                "field": "semantic.alias",
                "value": "r1-reviewed-alias",
                "evidence": ev2,
            },
            sources=[src2],
            full_ids=True,
            because="Attach second citation via W3D ClaimEvidenceAttachment.",
        )
    )
    evicted = inst.accepted_coordinate()

    for idx in range(4):
        accepted(
            pair_write(
                inst, create(f"vx{idx}", VULN, f"CVE-2026-9{idx}"), because=f"Advance {idx}."
            )
        )
    inst.evict_projection_pieces()
    assert not inst.has_retained_projection(evicted)

    # Ensure history.sqlite3 is materialized, then simulate a valid pre-v2 checkpoint
    # missing both `claim_evidence_claim` and the nested `claim_object` link!
    with inst.accepted_history_reader():
        pass
    history_path = inst._accepted_history_index.path
    stamp_path = history_path.with_name(history_path.name + ".verified.json")
    inst._accepted_history_index.close()
    inst.clear_ephemeral_projections()

    conn = sqlite3.connect(history_path)
    try:
        conn.execute("DELETE FROM artifact_links WHERE link_kind = 'claim_evidence_claim'")
        conn.execute(
            "DELETE FROM artifact_links WHERE link_kind = 'claim_object' AND target_key = ?",
            (vuln_path,),
        )
        conn.commit()
        recorded = json.loads(stamp_path.read_text())
        head_seq = int(recorded["ready"][0])
        # Compute a valid v1 chain using the pre-upgrade seed ("sha256:" + "0" * 64).
        v1_digest = "sha256:" + "0" * 64
        for seq in range(head_seq + 1):
            v1_digest = history_mod._generation_rows_digest(conn, v1_digest, seq)
        recorded["chain"] = v1_digest
        stamp_path.write_text(json.dumps(recorded, sort_keys=True))
    finally:
        conn.close()

    # Reopen an unmodified PlaybillInstance: stale v1 checkpoint MUST fail verification,
    # rebuild `artifact_links`, and restore BOTH link families with 0 projection builds.
    reopened = PlaybillInstance.open(inst.root, trust_root=inst.trust_root)
    reopened.retention = RetentionSettings(generations=2)
    try:
        assert reopened._historical_projections is None
        with reopened.accepted_history_reader(at=AcceptedCoordinate.from_internal(evicted)) as hist:
            restored_att = hist.linked_paths(
                target_keys=(f"Claim:{att_claim_id}",),
                link_kinds=("claim_evidence_claim",),
            )
            restored_nested = hist.linked_paths(
                target_keys=(vuln_path,),
                link_kinds=("claim_object",),
            )
        assert restored_att, "claim_evidence_claim links must be restored on reopen"
        assert restored_nested, "nested NoneClaimObject.of claim_object links must be restored"

        before = reopened.historical_projections.stats()
        d_ev = service_playbill_get(
            reopened,
            request=GetRequest(
                ref=att_claim_id,
                detail="evidence",
                at=evicted.git_oid,
                full_ids=True,
                evaluation_time=fixed_time,
            ),
            access=access,
        )
        d_vuln = service_playbill_get(
            reopened,
            request=GetRequest(
                ref=vuln_ref,
                detail="summary",
                at=evicted.git_oid,
                full_ids=True,
                evaluation_time=fixed_time,
            ),
            access=access,
        )
        after = reopened.historical_projections.stats()
        assert after.builds_started - before.builds_started == 0
        assert isinstance(d_ev.evidence, GetEvidence)
        assert len(d_ev.evidence.captures) == 2

        with reopened.bind_accepted_projection(evicted, allow_historical_build=True):
            m_ev = service_playbill_get(
                reopened,
                request=GetRequest(
                    ref=att_claim_id,
                    detail="evidence",
                    at=evicted.git_oid,
                    full_ids=True,
                    evaluation_time=fixed_time,
                ),
                access=access,
            )
            m_vuln = service_playbill_get(
                reopened,
                request=GetRequest(
                    ref=vuln_ref,
                    detail="summary",
                    at=evicted.git_oid,
                    full_ids=True,
                    evaluation_time=fixed_time,
                ),
                access=access,
            )
        assert d_ev.model_dump(mode="json") == m_ev.model_dump(mode="json")
        assert d_vuln.model_dump(mode="json") == m_vuln.model_dump(mode="json")
    finally:
        reopened.clear_ephemeral_projections()
        reopened._accepted_history_index.close()


def test_default_routing_retired_id_shadowed_by_live_alias_and_key_with_incoming_and_pairs_parity(
    tmp_path: Path,
) -> None:
    """Finding #2: live alias/key beats retired ID and retains cross-kind incoming & pair facts."""
    from cruxible_client.contracts.compact_query import QueryFilterEq
    from tests.core_support._pair_world import (
        COMPONENT,
        EXPOSURE,
        INVENTORY,
        OCCURRENCE,
        VULN,
        accepted,
        create,
        pair_world,
    )
    from tests.core_support._pair_world import write as pair_write

    access = BodyAccessContext(principal_id="reader", can_read_body=True)
    fixed_time = "2026-12-13T00:00:00Z"

    inst = pair_world(tmp_path)
    inst.retention = RetentionSettings(generations=2)
    assert inst._historical_projections is None

    # Create old component `pkg-pypi-oldlib-1.0.0`, live survivor `pkg-pypi-newlib-2.0.0`,
    # a cross-kind incoming occurrence + exposure pair targeting the survivor, then retire
    # the old component and alias the survivor with the retired component's ID!
    accepted(
        pair_write(
            inst,
            create("old_c", COMPONENT, "pkg:pypi/oldlib@1.0.0"),
            create("new_c", COMPONENT, "pkg:pypi/newlib@2.0.0"),
            create("inv1", INVENTORY, "prod-cluster"),
            create("v1", VULN, "CVE-2026-2001"),
            create(
                "occ1",
                OCCURRENCE,
                {"inventory": {"created": "inv1"}, "component": {"created": "new_c"}},
            ),
            {
                "op": "set",
                "subject": {"created": "occ1"},
                "field": "scope",
                "value": "required",
            },
            create(
                "exp1",
                EXPOSURE,
                {"component": {"created": "new_c"}, "vulnerability": {"created": "v1"}},
            ),
            {
                "op": "set",
                "subject": {"created": "exp1"},
                "field": "justification",
                "value": "vulnerable_code_not_present",
            },
            because="Seed old + surviving component with cross-kind incoming & pair facts.",
        )
    )
    old_id = "pkg-pypi-oldlib-1.0.0"
    new_id = "pkg-pypi-newlib-2.0.0"
    old_ref = f"{COMPONENT}/{old_id}"
    new_ref = f"{COMPONENT}/{new_id}"

    # Retire old component and attach its ID as a live semantic.alias on the survivor.
    accepted(
        pair_write(
            inst,
            {"op": "retire", "target": old_ref},
            {
                "op": "add",
                "subject": new_ref,
                "field": "semantic.alias",
                "value": old_id,
            },
            {
                "op": "add",
                "subject": new_ref,
                "field": "semantic.alias",
                "value": "legacy-alias-only",
            },
            because="Merge old component into survivor via alias + retire.",
        )
    )
    evicted = inst.accepted_coordinate()

    for idx in range(4):
        accepted(
            pair_write(
                inst, create(f"vx{idx}", VULN, f"CVE-2026-8{idx}"), because=f"Advance {idx}."
            )
        )
    inst.evict_projection_pieces()
    assert not inst.has_retained_projection(evicted)

    # Check 3 shorthand routes on unmodified default routing:
    # (a) retired ID shadowed by live alias (`sec.component/pkg-pypi-oldlib-1.0.0`)
    # (b) missing ID resolved via live alias (`sec.component/legacy-alias-only`)
    # (c) single-key text lookup (`sec.component/pkg:pypi/newlib@2.0.0`)
    before = inst.historical_projections.stats()
    d_shadow_card = service_playbill_get(
        inst,
        request=GetRequest(
            ref=old_ref, detail="summary", at=evicted.git_oid, evaluation_time=fixed_time
        ),
        access=access,
    )
    d_shadow_pairs = service_playbill_get(
        inst,
        request=GetRequest(
            ref=old_ref, detail="pairs", at=evicted.git_oid, evaluation_time=fixed_time
        ),
        access=access,
    )
    d_alias_card = service_playbill_get(
        inst,
        request=GetRequest(
            ref=f"{COMPONENT}/legacy-alias-only",
            detail="summary",
            at=evicted.git_oid,
            evaluation_time=fixed_time,
        ),
        access=access,
    )
    d_key_card = service_playbill_get(
        inst,
        request=GetRequest(
            ref=f"{COMPONENT}/pkg:pypi/newlib@2.0.0",
            detail="summary",
            at=evicted.git_oid,
            evaluation_time=fixed_time,
        ),
        access=access,
    )
    d_shadow_query = service_playbill_query(
        inst,
        request=QueryRequest(
            kind=COMPONENT,
            where=(QueryFilterEq(field="subject_id", eq=old_id),),
            select=("purl",),
            at=evicted.git_oid,
            evaluation_time=fixed_time,
        ),
    )
    after = inst.historical_projections.stats()
    assert after.builds_started - before.builds_started == 0

    assert isinstance(d_shadow_card.card, GetSubjectCard)
    assert d_shadow_card.ref == new_ref, "Live alias must beat retired ID"
    assert d_shadow_card.card.incoming_count >= 2, "Cross-kind incoming links must be preserved"
    assert d_shadow_card.card.pairs, "Pair facts must be preserved on alias resolution"
    assert d_shadow_pairs.pairs
    assert d_alias_card.ref == new_ref
    assert d_key_card.ref == new_ref
    assert [row["subject"] for row in d_shadow_query.rows] == [new_ref]

    with inst.bind_accepted_projection(evicted, allow_historical_build=True):
        m_shadow_card = service_playbill_get(
            inst,
            request=GetRequest(
                ref=old_ref, detail="summary", at=evicted.git_oid, evaluation_time=fixed_time
            ),
            access=access,
        )
        m_shadow_pairs = service_playbill_get(
            inst,
            request=GetRequest(
                ref=old_ref, detail="pairs", at=evicted.git_oid, evaluation_time=fixed_time
            ),
            access=access,
        )
        m_alias_card = service_playbill_get(
            inst,
            request=GetRequest(
                ref=f"{COMPONENT}/legacy-alias-only",
                detail="summary",
                at=evicted.git_oid,
                evaluation_time=fixed_time,
            ),
            access=access,
        )
        m_key_card = service_playbill_get(
            inst,
            request=GetRequest(
                ref=f"{COMPONENT}/pkg:pypi/newlib@2.0.0",
                detail="summary",
                at=evicted.git_oid,
                evaluation_time=fixed_time,
            ),
            access=access,
        )
        m_shadow_query = service_playbill_query(
            inst,
            request=QueryRequest(
                kind=COMPONENT,
                where=(QueryFilterEq(field="subject_id", eq=old_id),),
                select=("purl",),
                at=evicted.git_oid,
                evaluation_time=fixed_time,
            ),
        )
    assert d_shadow_card.model_dump(mode="json") == m_shadow_card.model_dump(mode="json")
    assert d_shadow_pairs.model_dump(mode="json") == m_shadow_pairs.model_dump(mode="json")
    assert d_alias_card.model_dump(mode="json") == m_alias_card.model_dump(mode="json")
    assert d_key_card.model_dump(mode="json") == m_key_card.model_dump(mode="json")
    assert d_shadow_query.rows == m_shadow_query.rows
    inst.clear_ephemeral_projections()


def test_default_routing_exact_query_with_subject_id_eq_and_ne_matches_mvcc(
    tmp_path: Path,
) -> None:
    """Finding #3: `subject_id eq A AND subject_id ne B` succeeds with 0 builds + MVCC parity."""
    from cruxible_client.contracts.compact_query import QueryFilterEq, QueryFilterNe

    instance, evicted, _claim_id = _build_evicted_fixture(tmp_path)
    assert instance._historical_projections is None
    fixed_time = "2026-12-13T00:00:00Z"

    before = instance.historical_projections.stats()
    d_match = service_playbill_query(
        instance,
        request=QueryRequest(
            kind=KIND,
            where=(
                QueryFilterEq(field="subject_id", eq="wi-1"),
                QueryFilterNe(field="subject_id", ne="wi-2"),
            ),
            select=("title",),
            at=evicted.git_oid,
            evaluation_time=fixed_time,
        ),
    )
    d_empty = service_playbill_query(
        instance,
        request=QueryRequest(
            kind=KIND,
            where=(
                QueryFilterEq(field="subject_id", eq="wi-1"),
                QueryFilterNe(field="subject_id", ne="wi-1"),
            ),
            select=("title",),
            at=evicted.git_oid,
            evaluation_time=fixed_time,
        ),
    )
    with pytest.raises(ReadRefusalError) as d_unknown:
        service_playbill_query(
            instance,
            request=QueryRequest(
                kind=KIND,
                where=(
                    QueryFilterEq(field="subject_id", eq="wi-1"),
                    QueryFilterNe(field="subject_id", ne="wi-does-not-exist"),
                ),
                select=("title",),
                at=evicted.git_oid,
                evaluation_time=fixed_time,
            ),
        )
    after = instance.historical_projections.stats()
    assert after.builds_started - before.builds_started == 0
    assert d_unknown.value.error_code == "cruxible.query.unknown_ref"

    with instance.bind_accepted_projection(evicted, allow_historical_build=True):
        m_match = service_playbill_query(
            instance,
            request=QueryRequest(
                kind=KIND,
                where=(
                    QueryFilterEq(field="subject_id", eq="wi-1"),
                    QueryFilterNe(field="subject_id", ne="wi-2"),
                ),
                select=("title",),
                at=evicted.git_oid,
                evaluation_time=fixed_time,
            ),
        )
        m_empty = service_playbill_query(
            instance,
            request=QueryRequest(
                kind=KIND,
                where=(
                    QueryFilterEq(field="subject_id", eq="wi-1"),
                    QueryFilterNe(field="subject_id", ne="wi-1"),
                ),
                select=("title",),
                at=evicted.git_oid,
                evaluation_time=fixed_time,
            ),
        )
        with pytest.raises(ReadRefusalError) as m_unknown:
            service_playbill_query(
                instance,
                request=QueryRequest(
                    kind=KIND,
                    where=(
                        QueryFilterEq(field="subject_id", eq="wi-1"),
                        QueryFilterNe(field="subject_id", ne="wi-does-not-exist"),
                    ),
                    select=("title",),
                    at=evicted.git_oid,
                    evaluation_time=fixed_time,
                ),
            )
    assert d_match.rows == m_match.rows
    assert d_match.rows[0]["title"] == "evicted-cited-title"
    assert d_empty.rows == m_empty.rows == ()
    assert d_unknown.value.error_code == m_unknown.value.error_code
    assert d_unknown.value.context == m_unknown.value.context
    instance.clear_ephemeral_projections()


def test_narrow_direct_ledger_enforces_attachment_law_integrity_and_live_freshness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding #4: narrow evidence verifies attachment law evidence & live freshness."""
    import hashlib
    from datetime import UTC, datetime, timedelta

    from cruxible_client.contracts.authoring.models import (
        SnapshotSelectionObservation,
        SnapshotSelectionSelector,
    )
    from cruxible_client.contracts.claim_types import (
        ClaimEvidenceFreshness,
        ClaimFreshnessDuration,
        claim_type_path,
        render_claim_type,
    )
    from cruxible_client.contracts.errors import ProposalIntegrityError
    from cruxible_client.contracts.sources import SnapshotSourceSpec
    from cruxible_core.indexes.history.history_index import HistoryReader
    from tests.core_support._write_support import _claim_type as write_claim_type

    access = BodyAccessContext(principal_id="reader", can_read_body=True)
    inst, _owner = seed_write_surface(tmp_path)
    inst.retention = RetentionSettings(generations=2)
    assert inst._historical_projections is None

    # Install a ClaimType with a 1-hour freshness horizon so live freshness_expirations run.
    fresh_pred = f"{KIND}.fresh_note"
    fresh_ct = write_claim_type("fresh_note", value_type={"type": "string"}).model_copy(
        update={
            "evidence_freshness": ClaimEvidenceFreshness(
                stale_after=ClaimFreshnessDuration(microseconds=3_600_000_000)
            )
        }
    )
    accept_tree(inst, {claim_type_path(fresh_pred): render_claim_type(fresh_ct)}, name="fresh-ct")

    def _stage_snap(source_id: str, payload: bytes) -> tuple[dict[str, Any], dict[str, Any]]:
        digest = "sha256:" + hashlib.sha256(payload).hexdigest()
        inst.body_store().store(payload)
        src = {
            "source_id": source_id,
            "spec": SnapshotSourceSpec(body_digest=digest, byte_length=len(payload)).model_dump(
                mode="json"
            ),
        }
        obs = SnapshotSelectionObservation(
            source_id=source_id,
            source_content_digest=digest,
            source_byte_length=len(payload),
            selector=SnapshotSelectionSelector(mode="whole"),
            selected_bytes_digest=digest,
        )
        ev = {
            "kind": "snapshot",
            "source_id": source_id,
            "whole": True,
            "observation": obs.model_dump(mode="json"),
        }
        return src, ev

    src1, ev1 = _stage_snap("snap.fresh-1", b"fresh-base\n")
    src2, ev2 = _stage_snap("snap.fresh-2", b"fresh-attached\n")
    w1 = service_playbill_write(
        inst,
        request=WriteRequest.model_validate(
            {
                "because": "Seed freshness-bound Claim.",
                "sources": [src1],
                "changes": [
                    {
                        "op": "set",
                        "subject": WI1,
                        "field": "fresh_note",
                        "value": "verified-ok",
                        "evidence": ev1,
                    }
                ],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert w1.status == "accepted", w1
    claim_id = w1.changes[0].claim
    assert claim_id is not None

    w2 = service_playbill_write(
        inst,
        request=WriteRequest.model_validate(
            {
                "because": "Attach second freshness-bound citation.",
                "sources": [src2],
                "changes": [
                    {
                        "op": "set",
                        "subject": WI1,
                        "field": "fresh_note",
                        "value": "verified-ok",
                        "evidence": ev2,
                    }
                ],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert w2.status == "accepted", w2
    evicted = inst.accepted_coordinate()

    for step in range(4):
        _write(inst, _set(WI1, "title", f"post-fresh-{step}"))
    inst.evict_projection_pieces()
    assert not inst.has_retained_projection(evicted)

    # (a) Normal narrow read at both current and post-expiration times matches MVCC with 0 builds.
    now = datetime.now(UTC)
    for eval_t in (now + timedelta(minutes=10), now + timedelta(hours=3)):
        eval_iso = eval_t.strftime("%Y-%m-%dT%H:%M:%SZ")
        before = inst.historical_projections.stats()
        d_res = service_playbill_get(
            inst,
            request=GetRequest(
                ref=claim_id,
                detail="evidence",
                at=evicted.git_oid,
                full_ids=True,
                evaluation_time=eval_iso,
            ),
            access=access,
        )
        after = inst.historical_projections.stats()
        assert after.builds_started - before.builds_started == 0
        with inst.bind_accepted_projection(evicted, allow_historical_build=True):
            m_res = service_playbill_get(
                inst,
                request=GetRequest(
                    ref=claim_id,
                    detail="evidence",
                    at=evicted.git_oid,
                    full_ids=True,
                    evaluation_time=eval_iso,
                ),
                access=access,
            )
        inst.clear_ephemeral_projections()
        assert d_res.model_dump(mode="json") == m_res.model_dump(mode="json")

    # (a2) Even when content re-observations exist in the instance (like B4 Starlette),
    #      narrow direct-ledger evaluation MUST NOT bind an accepted projection!
    from cruxible_core.evidence.claim_reobservations import ReobservationReader

    eval_iso = (now + timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    with monkeypatch.context() as patch:
        patch.setattr(ReobservationReader, "content_observed", lambda _self: True)
        before_reobs = inst.historical_projections.stats()
        d_reobs = service_playbill_get(
            inst,
            request=GetRequest(
                ref=claim_id,
                detail="evidence",
                at=evicted.git_oid,
                full_ids=True,
                evaluation_time=eval_iso,
            ),
            access=access,
        )
        after_reobs = inst.historical_projections.stats()
    assert after_reobs.builds_started - before_reobs.builds_started == 0
    assert isinstance(d_reobs.evidence, GetEvidence)
    assert len(d_reobs.evidence.captures) == 2

    # (b) Missing attachment law evidence MUST raise ProposalIntegrityError identically to MVCC!
    orig_member_locations = HistoryReader.member_locations

    def _missing_att_law(self: HistoryReader, paths: Any) -> dict[str, tuple[Any, ...]]:
        res = orig_member_locations(self, paths)
        return {p: (() if p.startswith("claim-evidence/") else locs) for p, locs in res.items()}

    with monkeypatch.context() as patch:
        patch.setattr(HistoryReader, "member_locations", _missing_att_law)
        with pytest.raises(ProposalIntegrityError, match="no law evidence"):
            service_playbill_get(
                inst,
                request=GetRequest(
                    ref=claim_id,
                    detail="evidence",
                    at=evicted.git_oid,
                    full_ids=True,
                ),
                access=access,
            )
        with inst.bind_accepted_projection(evicted, allow_historical_build=True):
            with pytest.raises(ProposalIntegrityError, match="no law evidence"):
                service_playbill_get(
                    inst,
                    request=GetRequest(
                        ref=claim_id,
                        detail="evidence",
                        at=evicted.git_oid,
                        full_ids=True,
                    ),
                    access=access,
                )
        inst.clear_ephemeral_projections()

    # (c) Attachment freshness expiration referencing a capture whose envelope is unavailable
    #     raises `cruxible.claim.evidence_freshness_invalid` identically to MVCC!
    from cruxible_client.contracts.claim_verdicts import CaptureVerdictEvidence
    from cruxible_core.service.evidence import attachments as att_mod

    orig_read_att_law = att_mod._read_attachment_law_evidence_at
    fake_digest = "sha256:" + "f" * 64

    def _forged_extra_freshness(
        instance_arg: Any, hist: Any, records: Any, att_path: str, loc: Any
    ) -> Any:
        parsed = orig_read_att_law(instance_arg, hist, records, att_path, loc)
        extra = parsed.verdict_captures[0].model_copy(
            update={"capture_digest": fake_digest, "admission": "direct"}
        )
        return parsed.model_copy(update={"verdict_captures": (*parsed.verdict_captures, extra)})

    assert isinstance(CaptureVerdictEvidence, type)
    with monkeypatch.context() as patch:
        patch.setattr(att_mod, "_read_attachment_law_evidence_at", _forged_extra_freshness)
        with pytest.raises(ProposalIntegrityError, match="evidence_freshness_invalid"):
            service_playbill_get(
                inst,
                request=GetRequest(
                    ref=claim_id,
                    detail="evidence",
                    at=evicted.git_oid,
                    full_ids=True,
                ),
                access=access,
            )
        with inst.bind_accepted_projection(evicted, allow_historical_build=True):
            with pytest.raises(ProposalIntegrityError, match="evidence_freshness_invalid"):
                service_playbill_get(
                    inst,
                    request=GetRequest(
                        ref=claim_id,
                        detail="evidence",
                        at=evicted.git_oid,
                        full_ids=True,
                    ),
                    access=access,
                )
        inst.clear_ephemeral_projections()


def test_narrow_direct_ledger_enforces_coordinator_slot_and_mapped_body_memory_cap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding #5: narrow reads obey coordinator slot limits & pre-read mapped-body memory caps."""
    import hashlib
    import threading

    from cruxible_client.contracts.authoring.models import (
        SnapshotSelectionObservation,
        SnapshotSelectionSelector,
    )
    from cruxible_client.contracts.sources import SnapshotSourceSpec
    from cruxible_core.service.discovery import get as get_mod
    from cruxible_core.storage import read_positions as rp_mod

    access = BodyAccessContext(principal_id="reader", can_read_body=True)

    # Part A: Concurrent narrow readers compete for the coordinator's single build/direct slot.
    slot_dir = tmp_path / "slot"
    slot_dir.mkdir()
    s_inst, s_evicted, s_claim_id = _build_evicted_fixture(slot_dir)
    slot_mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(
            max_active_builds=1,
            wait_timeout_seconds=0.15,
            cache_max_bytes=0,
        )
    )
    s_inst.set_historical_projection_coordinator(slot_mgr)

    entered = threading.Event()
    release = threading.Event()
    orig_claim_ev = get_mod._claim_evidence

    def _blocking_evidence(*args: Any, **kwargs: Any) -> Any:
        entered.set()
        assert release.wait(timeout=5.0)
        return orig_claim_ev(*args, **kwargs)

    first_out: list[Any] = []
    first_err: list[BaseException] = []

    def _worker() -> None:
        try:
            first_out.append(
                service_playbill_get(
                    s_inst,
                    request=GetRequest(ref=s_claim_id, detail="evidence", at=s_evicted.git_oid),
                    access=access,
                )
            )
        except BaseException as exc:  # noqa: BLE001
            first_err.append(exc)

    with monkeypatch.context() as patch:
        patch.setattr(get_mod, "_claim_evidence", _blocking_evidence)
        thread = threading.Thread(target=_worker)
        thread.start()
        assert entered.wait(timeout=5.0)
        try:
            with pytest.raises(ReadRefusalError) as busy_exc:
                service_playbill_get(
                    s_inst,
                    request=GetRequest(ref=s_claim_id, detail="evidence", at=s_evicted.git_oid),
                    access=access,
                )
            assert busy_exc.value.http_status == 503
            assert busy_exc.value.error_code == "cruxible.read.historical_build_wait_timeout"
        finally:
            release.set()
            thread.join(timeout=5.0)
    assert not first_err, first_err
    assert len(first_out) == 1
    assert slot_mgr.stats().builds_started == 0

    # Slot is cleanly released afterward.
    after_res = service_playbill_get(
        s_inst,
        request=GetRequest(ref=s_claim_id, detail="evidence", at=s_evicted.git_oid),
        access=access,
    )
    assert isinstance(after_res.evidence, GetEvidence)
    assert slot_mgr.stats().builds_started == 0

    # Part B: Tiny Capture envelope pointing to a large 3 MiB mapped CAS body MUST refuse
    # BEFORE `read_body` loads it into memory when `max_build_memory_bytes` is 2 MiB!
    body_dir = tmp_path / "mapped_body"
    body_dir.mkdir()
    b_inst, _owner = seed_write_surface(body_dir)
    b_inst.retention = RetentionSettings(generations=2)
    large_payload = b"MappedPrefixLine\n" + (b"x" * (3 * 1024 * 1024))
    large_digest = "sha256:" + hashlib.sha256(large_payload).hexdigest()
    b_inst.body_store().store(large_payload)
    src = {
        "source_id": "snap.huge-body",
        "spec": SnapshotSourceSpec(
            body_digest=large_digest, byte_length=len(large_payload)
        ).model_dump(mode="json"),
    }
    obs = SnapshotSelectionObservation(
        source_id="snap.huge-body",
        source_content_digest=large_digest,
        source_byte_length=len(large_payload),
        selector=SnapshotSelectionSelector(mode="whole"),
        selected_bytes_digest=large_digest,
    )
    w_big = service_playbill_write(
        b_inst,
        request=WriteRequest.model_validate(
            {
                "because": "Cite tiny span of a 3 MiB mapped body.",
                "sources": [src],
                "changes": [
                    {
                        "op": "set",
                        "subject": WI1,
                        "field": "title",
                        "value": "large-body-claim",
                        "evidence": {
                            "kind": "snapshot",
                            "source_id": "snap.huge-body",
                            "whole": True,
                            "observation": obs.model_dump(mode="json"),
                        },
                    }
                ],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert w_big.status == "accepted", w_big
    big_claim_id = w_big.changes[0].claim
    assert big_claim_id is not None
    b_evicted = b_inst.accepted_coordinate()
    for step in range(4):
        _write(b_inst, _set(WI1, "title", f"post-big-{step}"))
    b_inst.evict_projection_pieces()
    assert not b_inst.has_retained_projection(b_evicted)

    # Under default budget, the excerpt succeeds with 0 builds.
    ok_res = service_playbill_get(
        b_inst,
        request=GetRequest(ref=big_claim_id, detail="evidence", at=b_evicted.git_oid),
        access=access,
    )
    assert isinstance(ok_res.evidence, GetEvidence)
    assert ok_res.evidence.captures[0].passage is not None
    assert "MappedPrefixLine" in ok_res.evidence.captures[0].passage

    # Under a 2 MiB memory cap (larger than the <2 KiB envelope, smaller than 3 MiB body),
    # mapped body allocation MUST refuse 503 BEFORE `read_body` is called!
    tight_mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(
            max_build_memory_bytes=2 * 1024 * 1024,
            cache_max_bytes=0,
        )
    )
    b_inst.set_historical_projection_coordinator(tight_mgr)
    body_reads: list[str] = []
    orig_read_body = rp_mod.read_body

    def _spy_read_body(store: Any, digest: str, *args: Any, **kwargs: Any) -> bytes:
        body_reads.append(digest)
        return orig_read_body(store, digest, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(rp_mod, "read_body", _spy_read_body)
        with pytest.raises(ReadRefusalError) as mem_exc:
            service_playbill_get(
                b_inst,
                request=GetRequest(ref=big_claim_id, detail="evidence", at=b_evicted.git_oid),
                access=access,
            )
    assert mem_exc.value.http_status == 503
    assert mem_exc.value.error_code == "cruxible.read.historical_build_memory_budget_exceeded"
    assert large_digest not in body_reads, "Oversized mapped body must be refused BEFORE read_body"


def test_partial_direct_ledger_never_pollutes_shared_query_vocabulary_memo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding #6: partial scoped handles use request-local vocab and never touch shared memo."""
    import threading

    from cruxible_client.contracts.artifacts import ArtifactIdentity, ArtifactLifecycle
    from cruxible_client.contracts.compact_query import QueryFilterEq
    from cruxible_client.contracts.subjects import (
        SubjectShell,
        render_subject,
        subject_path,
    )
    from cruxible_core.proposals import proposals as proposals_mod
    from cruxible_core.proposals.proposals import ProposalAdmissionRequest
    from cruxible_core.service.authoring.documents import service_activate_playbill_proposal
    from cruxible_core.service.discovery import compact_query as cq_mod
    from cruxible_core.service.discovery import query_vocabulary as qv_mod
    from tests.core_support._write_support import OWNER

    inst, _owner = seed_write_surface(tmp_path)
    inst.retention = RetentionSettings(generations=2)
    assert inst._historical_projections is None

    # Accept an undeclared grandfathered Subject kind `legacy.orphan` that exists ONLY in
    # `subjects/`, not in `subject-kinds/` or `claim-types/`.
    orphan_kind = "legacy.orphan"
    orphan = SubjectShell(
        identity=ArtifactIdentity(kind="Subject", name=f"{orphan_kind}/o-1"),
        subject_kind=orphan_kind,
        subject_id="o-1",
        lifecycle=ArtifactLifecycle(),
    )
    base = inst.accepted_coordinate()
    tree = dict(inst.tree_at(base.git_oid))
    tree[subject_path(orphan_kind, "o-1")] = render_subject(orphan)
    with monkeypatch.context() as patch_gf:
        patch_gf.setattr(proposals_mod, "candidate_identity_issues", lambda *_a, **_k: ())
        submitted = inst.proposal_service().submit(
            actor=OWNER,
            request=ProposalAdmissionRequest(
                target_ref="refs/proposals/owner/grandfathered-orphan",
                proposed_base_oid=base.git_oid,
            ),
            candidate_tree=tree,
            timestamp="2026-12-13T00:00:00.000000Z",
        )
        assert submitted.candidate is not None, submitted.evaluation
        act = service_activate_playbill_proposal(
            inst, proposal_id=submitted.admission.proposal_id, activated_by="owner"
        )
        assert act.status == "accepted", act
    evicted = inst.accepted_coordinate()
    for step in range(4):
        _write(inst, _set(WI1, "title", f"post-vocab-{step}"))
    inst.evict_projection_pieces()
    assert not inst.has_retained_projection(evicted)

    vocab_key = (
        evicted.git_oid,
        evicted.semantic_root,
        evicted.generation_root,
        evicted.compiler.rule_digest,
    )
    inst.query_vocabulary_memo.clear()

    # Concurrently interleave a partial exact query (seeing only `project.work_item/wi-1`)
    # and a memo probe + complete MVCC `load_query_vocabulary`.
    entered_partial = threading.Event()
    allow_partial_exit = threading.Event()
    orig_load_vocab = qv_mod.load_query_vocabulary

    def _wrapped_load_vocab(instance_arg: Any, coord_arg: Any) -> Any:
        result = orig_load_vocab(instance_arg, coord_arg)
        if coord_arg == evicted and orphan_kind not in result.kinds:
            entered_partial.set()
            assert allow_partial_exit.wait(timeout=5.0)
        return result

    partial_res: list[Any] = []
    partial_err: list[BaseException] = []

    def _partial_reader() -> None:
        try:
            partial_res.append(
                service_playbill_query(
                    inst,
                    request=QueryRequest(
                        kind=KIND,
                        where=(QueryFilterEq(field="subject_id", eq="wi-1"),),
                        select=("title",),
                        at=evicted.git_oid,
                    ),
                )
            )
        except BaseException as exc:  # noqa: BLE001
            partial_err.append(exc)

    with monkeypatch.context() as patch:
        patch.setattr(qv_mod, "load_query_vocabulary", _wrapped_load_vocab)
        patch.setattr(cq_mod, "load_query_vocabulary", _wrapped_load_vocab)
        t = threading.Thread(target=_partial_reader)
        t.start()
        assert entered_partial.wait(timeout=5.0)
        try:
            # While the partial direct-ledger reader is active, shared memo MUST remain empty!
            assert inst.query_vocabulary_memo.get(vocab_key) is None
            # Concurrent complete MVCC reader populates full vocabulary including `legacy.orphan`.
            with inst.historical_read(evicted):
                full_vocab = orig_load_vocab(inst, evicted)
            assert orphan_kind in full_vocab.kinds
            assert KIND in full_vocab.kinds
        finally:
            allow_partial_exit.set()
            t.join(timeout=5.0)
    assert not partial_err, partial_err
    assert len(partial_res) == 1
    # Partial reader exiting MUST NOT pop or overwrite the shared memo entry!
    cached_after = inst.query_vocabulary_memo.get(vocab_key)
    assert cached_after is not None
    assert orphan_kind in cached_after.kinds
    inst.clear_ephemeral_projections()


def test_default_routing_undotted_subject_kind_json_ids_zero_builds_and_mvcc_parity(
    tmp_path: Path,
) -> None:
    """Finding #7: `pkg/foo.json`, `Subject:pkg/foo.json`, and `pkg/foo.json#title` route direct."""
    from cruxible_client.contracts.artifacts import ArtifactIdentity, ArtifactLifecycle
    from cruxible_client.contracts.claim_types import claim_type_path, render_claim_type
    from cruxible_client.contracts.subjects import (
        SubjectShell,
        render_subject,
        subject_path,
    )
    from tests.core_support._identity_support import identity_claim_type

    access = BodyAccessContext(principal_id="reader", can_read_body=True)
    fixed_time = "2026-12-13T00:00:00Z"

    inst, _owner_key = seed_write_surface(tmp_path)
    inst.retention = RetentionSettings(generations=2)
    assert inst._historical_projections is None

    # Declare an undotted SubjectKind `pkg` (keyed by `pkg.slug` via `accept_tree`)
    # alongside a `pkg.title` ClaimType and a `.json`-suffixed Subject `pkg/foo.json`.
    pkg_title = identity_claim_type(
        "title",
        value_type={"type": "string"},
        canonical_form=("nfkc", "trim"),
        predicate="pkg.title",
        subject_kinds=("pkg",),
    )
    pkg_subj = SubjectShell(
        identity=ArtifactIdentity(kind="Subject", name="pkg/foo.json"),
        subject_kind="pkg",
        subject_id="foo.json",
        lifecycle=ArtifactLifecycle(),
    )
    accept_tree(
        inst,
        {
            claim_type_path("pkg.title"): render_claim_type(pkg_title),
            subject_path("pkg", "foo.json"): render_subject(pkg_subj),
        },
        name="pkg-foo",
    )
    w_pkg = service_playbill_write(
        inst,
        request=WriteRequest.model_validate(
            {
                "because": "Set title on undotted pkg Subject with .json suffix ID.",
                "changes": [
                    {
                        "op": "set",
                        "subject": "pkg/foo.json",
                        "field": "title",
                        "value": "sbom-manifest-v1",
                    },
                ],
            }
        ),
        caller=caller(),
    )
    assert w_pkg.status == "accepted", w_pkg
    evicted = inst.accepted_coordinate()
    for step in range(4):
        _write(inst, _set(WI1, "title", f"post-pkg-{step}"))
    inst.evict_projection_pieces()
    assert not inst.has_retained_projection(evicted)

    refs = ("pkg/foo.json", "Subject:pkg/foo.json", "pkg/foo.json#title")
    before = inst.historical_projections.stats()
    direct_results = [
        service_playbill_get(
            inst,
            request=GetRequest(
                ref=ref, detail="summary", at=evicted.git_oid, evaluation_time=fixed_time
            ),
            access=access,
        )
        for ref in refs
    ]
    after = inst.historical_projections.stats()
    assert after.builds_started - before.builds_started == 0

    # Also verify a real raw artifact path (`subject-kinds/pkg.json`) resolves as SubjectKind
    # rather than misrouting as a Subject!
    sk_res = service_playbill_get(
        inst,
        request=GetRequest(
            ref="subject-kinds/pkg.json",
            detail="summary",
            at=evicted.git_oid,
            evaluation_time=fixed_time,
        ),
        access=access,
    )
    assert sk_res.kind == "subject_kind"

    with inst.bind_accepted_projection(evicted, allow_historical_build=True):
        mvcc_results = [
            service_playbill_get(
                inst,
                request=GetRequest(
                    ref=ref, detail="summary", at=evicted.git_oid, evaluation_time=fixed_time
                ),
                access=access,
            )
            for ref in refs
        ]
    for ref, d_out, m_out in zip(refs, direct_results, mvcc_results, strict=True):
        assert d_out.model_dump(mode="json") == m_out.model_dump(mode="json"), ref
    inst.clear_ephemeral_projections()


def test_default_routing_subject_summary_preserves_changed_since_cited_from_unrelated_subject(
    tmp_path: Path,
) -> None:
    """Finding #8: Subject summary keeps `changed_since_cited` across unrelated Subjects."""
    from tests.test_service.test_notes import SOURCE as NOTE_SOURCE
    from tests.test_service.test_notes import about as note_about
    from tests.test_service.test_notes import observed as note_observed

    access = BodyAccessContext(principal_id="reader", can_read_body=True)
    fixed_time = "2026-12-13T00:00:00Z"
    wi2 = f"{KIND}/wi-2"

    # Case A: Newer observation on an UNRELATED Subject via a Claim citing the same section.
    claim_dir = tmp_path / "by_claim"
    claim_dir.mkdir()
    c_inst, _ = seed_write_surface(claim_dir)
    c_inst.retention = RetentionSettings(generations=2)
    assert c_inst._historical_projections is None
    w1 = service_playbill_write(
        c_inst,
        request=WriteRequest(
            because="Note about WI1 at older section bytes.",
            changes=(note_about(WI1, text=b"# Reason\nOlder words\n"),),
        ),
        caller=caller(),
    )
    assert w1.status == "accepted", w1
    w2 = service_playbill_write(
        c_inst,
        request=WriteRequest(
            because="Unrelated WI2 Claim cites newer section bytes.",
            changes=(
                SetChange(
                    subject=wi2,
                    field="status",
                    value="ready",
                    evidence=SectionEvidence(
                        file=NOTE_SOURCE,
                        section=("Reason",),
                        observation=note_observed(b"# Reason\nNewer words via claim\n"),
                    ),
                ),
            ),
        ),
        caller=caller(),
    )
    assert w2.status == "accepted", w2
    c_evicted = c_inst.accepted_coordinate()
    for step in range(4):
        _write(c_inst, _set(wi2, "title", f"later-claim-drift-{step}"))
    c_inst.evict_projection_pieces()
    assert not c_inst.has_retained_projection(c_evicted)

    c_before = c_inst.historical_projections.stats()
    d_card_c = service_playbill_get(
        c_inst,
        request=GetRequest(
            ref=WI1, detail="summary", at=c_evicted.git_oid, evaluation_time=fixed_time
        ),
        access=access,
    )
    c_after = c_inst.historical_projections.stats()
    assert c_after.builds_started - c_before.builds_started == 0
    assert isinstance(d_card_c.card, GetSubjectCard)
    assert len(d_card_c.card.notes) == 1
    assert d_card_c.card.notes[0].drift == "changed_since_cited"
    with c_inst.bind_accepted_projection(c_evicted, allow_historical_build=True):
        m_card_c = service_playbill_get(
            c_inst,
            request=GetRequest(
                ref=WI1, detail="summary", at=c_evicted.git_oid, evaluation_time=fixed_time
            ),
            access=access,
        )
    assert d_card_c.model_dump(mode="json") == m_card_c.model_dump(mode="json")
    c_inst.clear_ephemeral_projections()

    # Case B: Newer observation on an UNRELATED Subject via a W3D ClaimEvidenceAttachment
    # attached to an existing Claim on WI2 citing newer bytes of the same section.
    att_dir = tmp_path / "by_attachment"
    att_dir.mkdir()
    n_inst, _ = seed_write_surface(att_dir)
    n_inst.retention = RetentionSettings(generations=2)
    assert n_inst._historical_projections is None
    nw1 = service_playbill_write(
        n_inst,
        request=WriteRequest(
            because="Note about WI1 and initial Claim on WI2 at older section bytes.",
            changes=(
                note_about(WI1, text=b"# Reason\nOlder section bytes\n"),
                SetChange(
                    subject=wi2,
                    field="status",
                    value="ready",
                    evidence=SectionEvidence(
                        file=NOTE_SOURCE,
                        section=("Reason",),
                        observation=note_observed(b"# Reason\nOlder section bytes\n"),
                    ),
                ),
            ),
        ),
        caller=caller(),
    )
    assert nw1.status == "accepted", nw1
    nw2 = service_playbill_write(
        n_inst,
        request=WriteRequest(
            because="Attach newer section observation via W3D attachment on unrelated WI2.",
            changes=(
                SetChange(
                    subject=wi2,
                    field="status",
                    value="ready",
                    evidence=SectionEvidence(
                        file=NOTE_SOURCE,
                        section=("Reason",),
                        observation=note_observed(b"# Reason\nNewer bytes via W3D attachment\n"),
                    ),
                ),
            ),
        ),
        caller=caller(),
    )
    assert nw2.status == "accepted", nw2
    n_evicted = n_inst.accepted_coordinate()
    for step in range(4):
        _write(n_inst, _set(wi2, "title", f"later-note-drift-{step}"))
    n_inst.evict_projection_pieces()
    assert not n_inst.has_retained_projection(n_evicted)

    n_before = n_inst.historical_projections.stats()
    d_card_n = service_playbill_get(
        n_inst,
        request=GetRequest(
            ref=WI1, detail="summary", at=n_evicted.git_oid, evaluation_time=fixed_time
        ),
        access=access,
    )
    n_after = n_inst.historical_projections.stats()
    assert n_after.builds_started - n_before.builds_started == 0
    assert isinstance(d_card_n.card, GetSubjectCard)
    assert len(d_card_n.card.notes) == 1
    assert d_card_n.card.notes[0].drift == "changed_since_cited"
    with n_inst.bind_accepted_projection(n_evicted, allow_historical_build=True):
        m_card_n = service_playbill_get(
            n_inst,
            request=GetRequest(
                ref=WI1, detail="summary", at=n_evicted.git_oid, evaluation_time=fixed_time
            ),
            access=access,
        )
    assert d_card_n.model_dump(mode="json") == m_card_n.model_dump(mode="json")
    n_inst.clear_ephemeral_projections()


def test_narrow_direct_ledger_resolves_c14_access_before_reading_capture_envelopes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Access-order check: C14 withholding resolves strictly before any Capture envelope read."""
    from cruxible_core.service.evidence.body_access import CaptureAccessResolver
    from cruxible_core.storage import capture_metadata as cm_mod
    from cruxible_core.storage import read_positions as rp_mod

    inst, _owner = seed_write_surface(tmp_path)
    inst.retention = RetentionSettings(generations=2)
    assert inst._historical_projections is None

    sealed = foreign_source_capture_contract(SOURCE).model_copy(
        update={"body_access": "restricted"}
    )
    accept_tree(
        inst,
        {capture_contract_path(sealed.identity.name): render_capture_contract(sealed)},
        name="sealed-access-order",
    )
    res_write = service_playbill_write(
        inst,
        request=WriteRequest(
            because="Restricted evidence for access-order verification.",
            changes=(
                SetChange(
                    subject=WI1,
                    field="status",
                    value="ready",
                    evidence=SectionEvidence(
                        file=SOURCE,
                        section=("Reason",),
                        observation=observed(b"# Reason\nRestrictedAccessOrderBody\n", ("Reason",)),
                    ),
                ),
            ),
        ),
        caller=caller(),
    )
    assert res_write.status == "accepted", res_write
    evicted = inst.accepted_coordinate()
    card = service_playbill_get(
        inst,
        request=GetRequest(ref=WI1, at=evicted.git_oid),
        access=BodyAccessContext(principal_id="reader", can_read_body=True),
    ).card
    assert isinstance(card, GetSubjectCard)
    claim_id = next(c.claim for c in card.claims if c.predicate == "status")

    for step in range(4):
        _write(inst, _set(WI1, "title", f"post-access-order-{step}"))
    inst.evict_projection_pieces()
    assert not inst.has_retained_projection(evicted)

    order: list[str] = []
    body_reads: list[str] = []
    orig_withheld = CaptureAccessResolver.withheld
    orig_cap_env = cm_mod.capture_envelope
    orig_read_body = rp_mod.read_body

    def _rec_withheld(self: Any, digests: Any, acc: Any) -> Any:
        order.append("withheld")
        return orig_withheld(self, digests, acc)

    def _rec_cap_env(store: Any, digest: str, *args: Any, **kwargs: Any) -> Any:
        order.append("capture_envelope")
        return orig_cap_env(store, digest, *args, **kwargs)

    def _rec_read_body(store: Any, digest: str, *args: Any, **kwargs: Any) -> bytes:
        body_reads.append(digest)
        return orig_read_body(store, digest, *args, **kwargs)

    fixed_time = "2026-12-13T00:00:00Z"
    unprivileged = BodyAccessContext(
        principal_id="reader", can_read_body=True, can_read_restricted=False
    )
    with monkeypatch.context() as patch:
        patch.setattr(CaptureAccessResolver, "withheld", _rec_withheld)
        patch.setattr(cm_mod, "capture_envelope", _rec_cap_env)
        patch.setattr(rp_mod, "read_body", _rec_read_body)
        before = inst.historical_projections.stats()
        d_ev = service_playbill_get(
            inst,
            request=GetRequest(
                ref=claim_id, detail="evidence", at=evicted.git_oid, evaluation_time=fixed_time
            ),
            access=unprivileged,
        )
        after = inst.historical_projections.stats()

    assert after.builds_started - before.builds_started == 0
    assert order, "Expected C14 access resolution event"
    assert order[0] == "withheld", f"C14 withheld check must run BEFORE capture_envelope: {order}"
    assert not body_reads, (
        f"Restricted body must never be read for unprivileged caller: {body_reads}"
    )
    assert isinstance(d_ev.evidence, GetEvidence)
    assert len(d_ev.evidence.captures) == 1
    assert d_ev.evidence.captures[0].passage is None
    assert d_ev.evidence.captures[0].byte_length is None
    with inst.bind_accepted_projection(evicted, allow_historical_build=True):
        m_ev = service_playbill_get(
            inst,
            request=GetRequest(
                ref=claim_id, detail="evidence", at=evicted.git_oid, evaluation_time=fixed_time
            ),
            access=unprivileged,
        )
    assert d_ev.model_dump(mode="json") == m_ev.model_dump(mode="json")
    inst.clear_ephemeral_projections()


# ---------------------------------------------------------------------------
# R2 regression suite (Findings #1–#7; Finding #8 enforced in 18-lookup test)
# ---------------------------------------------------------------------------


def test_narrow_direct_ledger_replay_skips_unindexed_withheld_capture_envelope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2 #1: replay availability MUST NOT read unindexed withheld Capture envelopes."""
    from cruxible_core.service.evidence import evidence as evidence_mod
    from cruxible_core.storage import capture_metadata as cm_mod
    from cruxible_core.storage.capture_envelope_index import CaptureEnvelopeIndex
    from cruxible_core.storage.cas import ContentAddressedBodyStore

    inst, _owner = seed_write_surface(tmp_path)
    inst.retention = RetentionSettings(generations=2)
    assert inst._historical_projections is None

    sealed = foreign_source_capture_contract(SOURCE).model_copy(
        update={"body_access": "restricted"}
    )
    accept_tree(
        inst,
        {capture_contract_path(sealed.identity.name): render_capture_contract(sealed)},
        name="sealed-unindexed-replay",
    )
    res_write = service_playbill_write(
        inst,
        request=WriteRequest(
            because="Restricted evidence for unindexed replay test.",
            changes=(
                SetChange(
                    subject=WI1,
                    field="status",
                    value="ready",
                    evidence=SectionEvidence(
                        file=SOURCE,
                        section=("Reason",),
                        observation=observed(b"# Reason\nUnindexedRestrictedSecret\n", ("Reason",)),
                    ),
                ),
            ),
        ),
        caller=caller(),
    )
    assert res_write.status == "accepted", res_write
    evicted = inst.accepted_coordinate()
    card = service_playbill_get(
        inst,
        request=GetRequest(ref=WI1, at=evicted.git_oid, full_ids=True),
        access=BodyAccessContext(principal_id="reader", can_read_body=True),
    ).card
    assert isinstance(card, GetSubjectCard)
    claim_id = next(c.claim for c in card.claims if c.predicate == "status")

    for step in range(4):
        _write(inst, _set(WI1, "title", f"post-unindexed-{step}"))
    inst.evict_projection_pieces()
    assert not inst.has_retained_projection(evicted)

    # Simulate an unindexed restricted Capture (absent from capture_envelopes index).
    envelope_reads: list[str] = []
    cas_byte_reads: list[str] = []
    orig_cm_env = cm_mod.capture_envelope
    orig_ev_env = evidence_mod.capture_envelope
    orig_cas_bytes = ContentAddressedBodyStore._verified_bytes

    def _spy_cm_env(store: Any, digest: str, *args: Any, **kwargs: Any) -> Any:
        envelope_reads.append(f"cm:{digest}")
        return orig_cm_env(store, digest, *args, **kwargs)

    def _spy_ev_env(store: Any, digest: str, *args: Any, **kwargs: Any) -> Any:
        envelope_reads.append(f"ev:{digest}")
        return orig_ev_env(store, digest, *args, **kwargs)

    def _spy_cas_bytes(
        self: ContentAddressedBodyStore, digest: str, *args: Any, **kwargs: Any
    ) -> bytes:
        cas_byte_reads.append(digest)
        return orig_cas_bytes(self, digest, *args, **kwargs)

    unprivileged = BodyAccessContext(
        principal_id="reader", can_read_body=True, can_read_restricted=False
    )
    with monkeypatch.context() as patch:
        patch.setattr(CaptureEnvelopeIndex, "contracts_of", lambda _self, _digests: {})
        patch.setattr(cm_mod, "capture_envelope", _spy_cm_env)
        patch.setattr(evidence_mod, "capture_envelope", _spy_ev_env)
        patch.setattr(ContentAddressedBodyStore, "_verified_bytes", _spy_cas_bytes)
        before = inst.historical_projections.stats()
        res = service_playbill_get(
            inst,
            request=GetRequest(
                ref=claim_id,
                detail="evidence",
                at=evicted.git_oid,
                evaluation_time="2026-12-13T00:00:00Z",
            ),
            access=unprivileged,
        )
        after = inst.historical_projections.stats()

    assert after.builds_started - before.builds_started == 0
    assert isinstance(res.evidence, GetEvidence)
    assert res.evidence.captures == ()
    assert not envelope_reads, (
        f"Unindexed withheld Capture envelope must never be read in replay: {envelope_reads}"
    )
    assert not cas_byte_reads, (
        f"Unindexed withheld Capture bytes must never be read from CAS: {cas_byte_reads}"
    )


def test_mapped_passage_excerpt_stays_bounded_with_overlapping_large_spans_under_4mib_cap(
    tmp_path: Path,
) -> None:
    """R2 #2: overlapping 1 MiB mapped spans decode incrementally without exceeding a 4 MiB cap."""
    import hashlib
    import tracemalloc

    from cruxible_client.contracts.authoring.models import (
        SnapshotSelectionObservation,
        SnapshotSelectionSelector,
    )
    from cruxible_client.contracts.claims import claim_path, parse_claim
    from cruxible_client.contracts.proposal_summary import REVIEW_CITED_TEXT_MAX_CHARS
    from cruxible_client.contracts.semantic import ContentSpan, SourceMapping
    from cruxible_client.contracts.sources import SnapshotSourceSpec
    from cruxible_core.service.proposals.review_view import _bounded_excerpt

    # Unit parity checks on edge cases against reference join/decode/strip/slice.
    def _ref_excerpt(body: bytes, ranges: list[tuple[int, int]], limit: int) -> tuple[str, bool]:
        text = " ... ".join(body[s:e].decode("utf-8", "replace").strip() for s, e in ranges)
        cut = len(text) > limit
        return (text[:limit].rstrip() if cut else text), cut

    utf8_body = ("  héllo " + "🌍" * 1500 + "   world  ").encode("utf-8")
    ws_body = b"abc" + (b" " * 10_000)
    ws_end_body = b"abc" + (b" " * 10_000) + b"z"
    for sample_body, sample_ranges, sample_lim in (
        (utf8_body, [(0, len(utf8_body))], 600),
        (utf8_body, [(0, 4096), (4090, len(utf8_body))], 600),
        (ws_body, [(0, len(ws_body))], 600),
        (ws_end_body, [(0, len(ws_end_body))], 600),
        (b"01234     ", [(0, 5), (5, 10)], 10),
        (b"01234x", [(0, 5), (5, 6)], 10),
        (b"0123456789", [(0, 10), (10, 10)], 10),
        (b"a     b", [(0, 1), (1, 6), (6, 7)], 20),
    ):
        assert _bounded_excerpt(sample_body, sample_ranges, max_chars=sample_lim) == _ref_excerpt(
            sample_body, sample_ranges, sample_lim
        )

    # End-to-end narrow direct-ledger read on a 1 MiB body with 12 overlapping full-body spans.
    inst, _owner = seed_write_surface(tmp_path)
    inst.retention = RetentionSettings(generations=2)
    payload = b"ExcerptStartMarker:" + (b"A" * (1024 * 1024 - 19))
    body_digest = "sha256:" + hashlib.sha256(payload).hexdigest()
    inst.body_store().store(payload)
    src = {
        "source_id": "snap.overlap-1mib",
        "spec": SnapshotSourceSpec(body_digest=body_digest, byte_length=len(payload)).model_dump(
            mode="json"
        ),
    }
    obs = SnapshotSelectionObservation(
        source_id="snap.overlap-1mib",
        source_content_digest=body_digest,
        source_byte_length=len(payload),
        selector=SnapshotSelectionSelector(mode="whole"),
        selected_bytes_digest=body_digest,
    )
    w_res = service_playbill_write(
        inst,
        request=WriteRequest.model_validate(
            {
                "because": "Seed 1 MiB body for overlapping span excerpt test.",
                "sources": [src],
                "changes": [
                    {
                        "op": "set",
                        "subject": WI1,
                        "field": "title",
                        "value": "overlap-body-claim",
                        "evidence": {
                            "kind": "snapshot",
                            "source_id": "snap.overlap-1mib",
                            "whole": True,
                            "observation": obs.model_dump(mode="json"),
                        },
                    }
                ],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert w_res.status == "accepted", w_res
    claim_id = w_res.changes[0].claim
    assert claim_id is not None
    evicted = inst.accepted_coordinate()
    for step in range(4):
        _write(inst, _set(WI1, "title", f"post-overlap-{step}"))
    inst.evict_projection_pieces()
    assert not inst.has_retained_projection(evicted)

    # Inject 12 distinct overlapping ~1 MiB spans on the Claim's source_mappings during read.
    from cruxible_core.service.evidence import attachments as att_mod

    overlapping_spans = tuple(
        ContentSpan(content_digest=body_digest, start_byte=i, end_byte=len(payload) - i)
        for i in range(12)
    )
    orig_with_att = att_mod.claim_with_active_attachments

    def _with_12_overlapping_spans(
        inst_arg: Any, coord_arg: Any, claim_arg: Any, *args: Any, **kwargs: Any
    ) -> Any:
        merged = orig_with_att(inst_arg, coord_arg, claim_arg, *args, **kwargs)
        if merged.identity.name == claim_id:
            new_backing = merged.backing.model_copy(
                update={
                    "source_mappings": (
                        SourceMapping(
                            subject=merged.statement.subject,
                            spans=overlapping_spans,
                        ),
                    )
                }
            )
            return merged.model_copy(update={"backing": new_backing})
        return merged

    # Verify parse_claim helper works cleanly and measure peak RAM under a 4 MiB cap.
    assert parse_claim is not None and claim_path(claim_id)
    mgr_4mib = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(
            max_build_memory_bytes=4 * 1024 * 1024,
            cache_max_bytes=0,
        )
    )
    inst.set_historical_projection_coordinator(mgr_4mib)
    access = BodyAccessContext(principal_id="reader", can_read_body=True)

    orig_attr = att_mod.claim_with_active_attachments
    att_mod.claim_with_active_attachments = _with_12_overlapping_spans
    try:
        tracemalloc.start()
        try:
            tracemalloc.reset_peak()
            res = service_playbill_get(
                inst,
                request=GetRequest(ref=claim_id, detail="evidence", at=evicted.git_oid),
                access=access,
            )
            _cur, peak_bytes = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
    finally:
        att_mod.claim_with_active_attachments = orig_attr

    assert mgr_4mib.stats().builds_started == 0
    assert isinstance(res.evidence, GetEvidence)
    assert len(res.evidence.captures) == 1
    cap = res.evidence.captures[0]
    assert cap.passage is not None
    assert cap.passage_truncated is True
    assert len(cap.passage) == REVIEW_CITED_TEXT_MAX_CHARS
    assert cap.passage.startswith("ExcerptStartMarker:AAAA")
    assert peak_bytes < 4 * 1024 * 1024, (
        f"Overlapping 12x 1 MiB spans exceeded 4 MiB peak allocation: {peak_bytes} bytes"
    )


def test_narrow_direct_ledger_ledger_backed_replay_enforces_memory_budget_before_blob_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2 #3: ledger-backed replay charges blob size against budget strictly BEFORE blob_at."""
    from cruxible_client.contracts.projection import AcceptedCoordinate
    from cruxible_client.contracts.semantic import SemanticAddress
    from cruxible_client.contracts.source_references import LedgerSourceReference
    from cruxible_core.ledger.git import GitLedger, GitTreeEntry
    from cruxible_core.storage import capture_metadata as cm_mod

    inst, evicted, claim_id = _build_evicted_fixture(tmp_path)
    tight_mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(
            max_build_memory_bytes=4 * 1024 * 1024,
            cache_max_bytes=0,
        )
    )
    inst.set_historical_projection_coordinator(tight_mgr)

    fake_source_path = "documents/huge-ledger-replay-source.json"
    fake_source = LedgerSourceReference(
        address=SemanticAddress.whole_artifact(fake_source_path),
        coordinate=AcceptedCoordinate.from_internal(evicted),
    )

    orig_cap_env = cm_mod.capture_envelope
    orig_list_tree = GitLedger.list_tree_with_sizes
    orig_blob_at = PlaybillInstance.blob_at
    blob_at_paths: list[str] = []

    def _ledger_backed_envelope(store: Any, digest: str, *args: Any, **kwargs: Any) -> Any:
        env = orig_cap_env(store, digest, *args, **kwargs)
        return env.model_copy(update={"source": fake_source})

    def _5mib_tree_entry(self: GitLedger, oid: str, *args: Any, **kwargs: Any) -> Any:
        paths = kwargs.get("paths")
        if paths and fake_source_path in paths:
            return (
                GitTreeEntry(
                    path=fake_source_path,
                    oid="1" * 40,
                    mode="100644",
                    object_type="blob",
                    size=5 * 1024 * 1024,
                ),
            )
        return orig_list_tree(self, oid, *args, **kwargs)

    def _spy_blob_at(self: PlaybillInstance, oid: str, path: str) -> bytes | None:
        blob_at_paths.append(path)
        return orig_blob_at(self, oid, path)

    access = BodyAccessContext(principal_id="reader", can_read_body=True)
    with monkeypatch.context() as patch:
        patch.setattr(cm_mod, "capture_envelope", _ledger_backed_envelope)
        patch.setattr(GitLedger, "list_tree_with_sizes", _5mib_tree_entry)
        patch.setattr(PlaybillInstance, "blob_at", _spy_blob_at)
        with pytest.raises(ReadRefusalError) as mem_exc:
            service_playbill_get(
                inst,
                request=GetRequest(ref=claim_id, detail="evidence", at=evicted.git_oid),
                access=access,
            )

    assert mem_exc.value.http_status == 503
    assert mem_exc.value.error_code == "cruxible.read.historical_build_memory_budget_exceeded"
    assert fake_source_path not in blob_at_paths, (
        "Oversized 5 MiB ledger replay blob MUST be refused BEFORE instance.blob_at"
    )
    assert tight_mgr.stats().builds_started == 0


def test_raw_artifact_get_documents_path_succeeds_under_preferred_direct_and_temp_fallback(
    tmp_path: Path,
) -> None:
    """R2 #4: `documents/guide.json` resolves on exact, preferred direct, AND temp fallback."""
    import hashlib

    from cruxible_client.contracts.documents import (
        DocumentAuthority,
        DocumentLifecycle,
        DocumentShell,
        document_path,
        render_document,
    )

    inst, _owner = seed_write_surface(tmp_path)
    inst.retention = RetentionSettings(generations=2)
    doc_body = b"# Release Guide\nVerified raw document content.\n"
    doc_digest = "sha256:" + hashlib.sha256(doc_body).hexdigest()
    inst.body_store().store(doc_body)
    shell = DocumentShell(
        identity="document:guide",
        document_kind="guide",
        title="Release Guide",
        media_type="text/markdown",
        body_digest=doc_digest,
        authority=DocumentAuthority(required_tier="governed_write"),
        governance_scope=("document:guide",),
        lifecycle=DocumentLifecycle(revision=1),
    )
    doc_path = document_path("guide")
    assert doc_path == "documents/guide.json"
    accept_tree(inst, {doc_path: render_document(shell)}, name="seed-guide-doc")
    evicted = inst.accepted_coordinate()

    for step in range(4):
        _write(inst, _set(WI1, "title", f"post-doc-{step}"))
    inst.evict_projection_pieces()
    assert not inst.has_retained_projection(evicted)

    access = BodyAccessContext(principal_id="reader", can_read_body=True)
    fixed_time = "2026-12-13T00:00:00Z"

    # Reference MVCC result on evicted coordinate.
    with inst.bind_accepted_projection(evicted, allow_historical_build=True):
        mvcc_doc = service_playbill_get(
            inst,
            request=GetRequest(
                ref=doc_path, detail="summary", at=evicted.git_oid, evaluation_time=fixed_time
            ),
            access=access,
        )
    assert mvcc_doc.kind == "document"
    inst.clear_ephemeral_projections()

    # (a) Default production routing.
    default_doc = service_playbill_get(
        inst,
        request=GetRequest(
            ref=doc_path, detail="summary", at=evicted.git_oid, evaluation_time=fixed_time
        ),
        access=access,
    )
    assert default_doc.model_dump(mode="json") == mvcc_doc.model_dump(mode="json")
    inst.clear_ephemeral_projections()

    # (b) Preferred direct-ledger mode (`prefer_direct_ledger=True`): 0 builds + exact parity!
    pref_mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(prefer_direct_ledger=True, cache_max_bytes=0)
    )
    inst.set_historical_projection_coordinator(pref_mgr)
    pref_doc = service_playbill_get(
        inst,
        request=GetRequest(
            ref=doc_path, detail="summary", at=evicted.git_oid, evaluation_time=fixed_time
        ),
        access=access,
    )
    assert pref_mgr.stats().builds_started == 0
    assert pref_doc.kind == "document"
    assert pref_doc.model_dump(mode="json", exclude={"notices"}) == mvcc_doc.model_dump(
        mode="json", exclude={"notices"}
    )

    # (c) Temp-budget fallback (`max_temp_bytes=1`): falls back with notice + exact parity!
    temp_mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(
            max_temp_bytes=1,
            max_single_build_bytes=1,
            cache_max_bytes=0,
        )
    )
    inst.set_historical_projection_coordinator(temp_mgr)
    fb_doc = service_playbill_get(
        inst,
        request=GetRequest(
            ref=doc_path, detail="summary", at=evicted.git_oid, evaluation_time=fixed_time
        ),
        access=access,
    )
    assert temp_mgr.stats().builds_refused_temp_budget >= 1
    assert temp_mgr.stats().direct_ledger_fallbacks == 1
    assert any("direct ledger" in note for note in fb_doc.notices)
    assert fb_doc.kind == "document"
    assert fb_doc.model_dump(mode="json", exclude={"notices"}) == mvcc_doc.model_dump(
        mode="json", exclude={"notices"}
    )


def test_truncated_section_capture_lookup_never_silently_loses_drift(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2 #5: truncated section lookup falls back or refuses 503, never silently loses drift."""
    from cruxible_core.storage.capture_envelope_index import CaptureEnvelopeIndex
    from tests.test_service.test_notes import SOURCE as NOTE_SOURCE
    from tests.test_service.test_notes import about as note_about
    from tests.test_service.test_notes import observed as note_observed

    access = BodyAccessContext(principal_id="reader", can_read_body=True)
    fixed_time = "2026-12-13T00:00:00Z"
    wi2 = f"{KIND}/wi-2"

    inst, _ = seed_write_surface(tmp_path)
    inst.retention = RetentionSettings(generations=2)
    w1 = service_playbill_write(
        inst,
        request=WriteRequest(
            because="Note about WI1 at older section bytes.",
            changes=(note_about(WI1, text=b"# Reason\nOlder section text\n"),),
        ),
        caller=caller(),
    )
    assert w1.status == "accepted", w1
    w2 = service_playbill_write(
        inst,
        request=WriteRequest(
            because="Unrelated WI2 Claim cites newer section bytes.",
            changes=(
                SetChange(
                    subject=wi2,
                    field="status",
                    value="ready",
                    evidence=SectionEvidence(
                        file=NOTE_SOURCE,
                        section=("Reason",),
                        observation=note_observed(b"# Reason\nNewer section text\n"),
                    ),
                ),
            ),
        ),
        caller=caller(),
    )
    assert w2.status == "accepted", w2
    evicted = inst.accepted_coordinate()
    for step in range(4):
        _write(inst, _set(wi2, "title", f"post-trunc-{step}"))
    inst.evict_projection_pieces()
    assert not inst.has_retained_projection(evicted)

    # Simulate `limit=4096` truncation returning an incomplete capture set `((), False)`.
    with monkeypatch.context() as patch:
        patch.setattr(CaptureEnvelopeIndex, "captures", lambda _self, _digs, **_kw: ((), False))

        # (a) Default production routing falls back cleanly to complete ephemeral reconstruction
        #     and preserves `drift == "changed_since_cited"`.
        before = inst.historical_projections.stats()
        exact_fallback = service_playbill_get(
            inst,
            request=GetRequest(
                ref=WI1, detail="summary", at=evicted.git_oid, evaluation_time=fixed_time
            ),
            access=access,
        )
        after = inst.historical_projections.stats()
        assert after.builds_started - before.builds_started == 1
        assert isinstance(exact_fallback.card, GetSubjectCard)
        assert exact_fallback.card.notes[0].drift == "changed_since_cited"
        inst.clear_ephemeral_projections()

        # (b) Preferred direct-ledger mode refuses 503 instead of silently returning `unknown`!
        pref_mgr = HistoricalProjectionCoordinator(
            budget=HistoricalProjectionBudget(prefer_direct_ledger=True, cache_max_bytes=0)
        )
        inst.set_historical_projection_coordinator(pref_mgr)
        with pytest.raises(ReadRefusalError) as pref_exc:
            service_playbill_get(
                inst,
                request=GetRequest(
                    ref=WI1, detail="summary", at=evicted.git_oid, evaluation_time=fixed_time
                ),
                access=access,
            )
        assert pref_exc.value.http_status == 503
        assert pref_exc.value.error_code == "cruxible.read.historical_build_memory_budget_exceeded"

        # (c) Temp-budget fallback refuses 503 instead of silently returning `unknown`!
        temp_mgr = HistoricalProjectionCoordinator(
            budget=HistoricalProjectionBudget(
                max_temp_bytes=1,
                max_single_build_bytes=1,
                cache_max_bytes=0,
            )
        )
        inst.set_historical_projection_coordinator(temp_mgr)
        with pytest.raises(ReadRefusalError) as fb_exc:
            service_playbill_get(
                inst,
                request=GetRequest(
                    ref=WI1, detail="summary", at=evicted.git_oid, evaluation_time=fixed_time
                ),
                access=access,
            )
        assert fb_exc.value.http_status == 503
        assert fb_exc.value.error_code == "cruxible.read.historical_build_memory_budget_exceeded"


def test_direct_ledger_hint_key_conflict_resolution_scales_linearly_across_two_sizes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2 #6: hint-key conflict check parses candidate Claims in O(N), never O(N^2)."""
    from cruxible_core.runtime import direct_ledger as dl_mod
    from tests.core_support._pair_world import TAG, VULN, accepted, create, pair_world
    from tests.core_support._pair_world import write as pair_write

    access = BodyAccessContext(principal_id="reader", can_read_body=True)

    def _measure(subdir: str, holder_count: int) -> int:
        wd = tmp_path / subdir
        wd.mkdir()
        inst = pair_world(wd)
        inst.retention = RetentionSettings(generations=2)
        accepted(
            pair_write(
                inst,
                *(
                    {
                        "op": "create",
                        "label": f"t{i}",
                        "subject_kind": TAG,
                        "key": "Shared Hint Tag",
                        "create_new": True,
                    }
                    for i in range(holder_count)
                ),
                because=f"Create {holder_count} duplicate hint-key TAG holders.",
            )
        )
        evicted = inst.accepted_coordinate()
        for step in range(4):
            accepted(
                pair_write(
                    inst,
                    create(f"v{step}", VULN, f"CVE-2026-7{step}"),
                    because=f"Advance {step}.",
                )
            )
        inst.evict_projection_pieces()
        assert not inst.has_retained_projection(evicted)
        with inst.accepted_history_reader():
            pass

        orig_parse = dl_mod.parse_claim
        parse_calls = 0

        def _counting_parse(raw: bytes, *, path: str) -> Any:
            nonlocal parse_calls
            parse_calls += 1
            return orig_parse(raw, path=path)

        before = inst.historical_projections.stats()
        with monkeypatch.context() as patch:
            patch.setattr(dl_mod, "parse_claim", _counting_parse)
            with pytest.raises(ReadRefusalError) as direct_exc:
                service_playbill_get(
                    inst,
                    request=GetRequest(ref=f"{TAG}/Shared Hint Tag", at=evicted.git_oid),
                    access=access,
                )
        after = inst.historical_projections.stats()
        assert after.builds_started - before.builds_started == 0
        with inst.bind_accepted_projection(evicted, allow_historical_build=True):
            with pytest.raises(ReadRefusalError) as mvcc_exc:
                service_playbill_get(
                    inst,
                    request=GetRequest(ref=f"{TAG}/Shared Hint Tag", at=evicted.git_oid),
                    access=access,
                )
        assert direct_exc.value.error_code == mvcc_exc.value.error_code
        inst.clear_ephemeral_projections()
        return parse_calls

    small_parses = _measure("hint_small", holder_count=8)
    large_parses = _measure("hint_large", holder_count=40)
    # 5x more holders -> linear O(N) grows ~5x; quadratic O(N^2) would grow ~25x.
    assert large_parses <= small_parses * 7, (
        f"Hint-key conflict check grew super-linearly: small(8)={small_parses}, "
        f"large(40)={large_parses} (ratio={large_parses / max(1, small_parses):.2f}x)"
    )


def test_narrow_direct_ledger_resolves_recursive_provider_closure(
    tmp_path: Path,
) -> None:
    """R2 #7: narrow direct-ledger verdict evaluation resolves transitive providers (A -> B)."""
    from datetime import UTC, datetime

    from cruxible_client.contracts.artifacts import ArtifactIdentity
    from cruxible_client.contracts.claim_verdicts import (
        CaptureVerdictEvidence,
        ClaimAdjudicationRule,
        evaluate_claim_verdict,
    )
    from cruxible_client.contracts.providers import (
        NamedProviderBuild,
        ProviderRuntimeArtifactPayload,
        provider_build_key,
        provider_expected_implementation_records,
        provider_manifest_digest,
        provider_path,
        render_provider,
    )
    from cruxible_core.runtime.direct_ledger import (
        direct_ledger_projection_context,
        scope_for_get,
    )
    from cruxible_core.service.evidence.evidence import accepted_claim_providers
    from tests.test_providers.test_provider_v2 import _bare_v2

    inst, _owner = seed_write_surface(tmp_path)
    inst.retention = RetentionSettings(generations=2)

    def _make_build(
        prov_id: str,
        *,
        domain: str,
        upstream: tuple[ArtifactIdentity, ...] = (),
    ) -> NamedProviderBuild:
        base = _bare_v2()
        manifest = base.runtime_artifact.manifest.model_copy(update={"provider_id": prov_id})
        payload = ProviderRuntimeArtifactPayload(
            provider_id=prov_id,
            status="accepted",
            manifest=manifest,
            manifest_digest=provider_manifest_digest(manifest),
            distribution=base.runtime_artifact.distribution,
            local_env=base.runtime_artifact.local_env,
        )
        bkey = provider_build_key(payload).value
        return NamedProviderBuild(
            identity=ArtifactIdentity(kind="Provider", name=f"{prov_id}/{bkey}"),
            control_domain=domain,
            upstream_provenance=upstream,
            signing_keys=base.signing_keys,
            runtime_artifact=payload,
            implementations=provider_expected_implementation_records(payload),
            operations=base.operations,
            declares=base.declares,
        )

    prov_b = _make_build("prov.root", domain="root-domain")
    prov_a = _make_build("prov.leaf", domain="leaf-domain", upstream=(prov_b.identity,))
    accept_tree(
        inst,
        {
            provider_path(prov_b.identity.name): render_provider(prov_b),
            provider_path(prov_a.identity.name): render_provider(prov_a),
        },
        name="recursive-providers",
    )
    evicted = inst.accepted_coordinate()
    for step in range(4):
        _write(inst, _set(WI1, "title", f"post-prov-{step}"))
    inst.evict_projection_pieces()
    assert not inst.has_retained_projection(evicted)

    # cap_leaf names ONLY prov_a in upstream_provenance (never prov_b directly);
    # evaluate_claim_verdict over the consolidated Path B handle must recursively
    # resolve prov_a -> prov_b and collapse both captures into 1 shared root-domain
    # control component with 0 full builds!
    now = datetime(2026, 12, 13, 0, 0, tzinfo=UTC)
    rule = ClaimAdjudicationRule(
        claim_type_digest="sha256:" + "c" * 64,
        evidence_policy_digest="sha256:" + "d" * 64,
        shell_sensitive=False,
        minimum_supporting_control_domains=2,
    )
    cap_leaf = CaptureVerdictEvidence(
        capture_digest="sha256:" + "1" * 64,
        admission="direct",
        basis_kind="replay_verified",
        producer=prov_a.identity,
        control_domain="leaf-domain",
        upstream_provenance=(prov_a.identity,),
        epistemic_grade="observed",
        provenance_grade="provider-signed",
        observed_at=now,
        current_replay_available=True,
    )
    cap_root = CaptureVerdictEvidence(
        capture_digest="sha256:" + "2" * 64,
        admission="direct",
        basis_kind="replay_verified",
        producer=prov_b.identity,
        control_domain="root-domain",
        upstream_provenance=(),
        epistemic_grade="observed",
        provenance_grade="provider-signed",
        observed_at=now,
        current_replay_available=True,
    )
    before = inst.historical_projections.stats()
    with direct_ledger_projection_context(
        inst,
        evicted,
        scope=scope_for_get(GetRequest(ref="CLM-" + "0" * 32, detail="evidence")),
        fallback_reason="direct_ledger_exact",
        emit_notice=False,
    ):
        direct_providers = accepted_claim_providers(inst, coordinate=evicted)
        direct_verdict = evaluate_claim_verdict(
            claim_statement_digest="sha256:" + "a" * 64,
            rule=rule,
            evaluation_time=now,
            captures=(cap_leaf, cap_root),
            attestations=(),
            providers=direct_providers,
            referent_current=True,
            resolved_authority_basis=(),
        )
    after = inst.historical_projections.stats()
    assert after.builds_started - before.builds_started == 0
    assert prov_a.identity.qualified in direct_providers
    assert prov_b.identity.qualified in direct_providers

    # Compare against MVCC's accepted_claim_providers: both collapse leaf -> root into 1 source!
    with inst.historical_read(evicted):
        mvcc_providers = accepted_claim_providers(inst, coordinate=evicted)
        mvcc_verdict = evaluate_claim_verdict(
            claim_statement_digest="sha256:" + "a" * 64,
            rule=rule,
            evaluation_time=now,
            captures=(cap_leaf, cap_root),
            attestations=(),
            providers=mvcc_providers,
            referent_current=True,
            resolved_authority_basis=(),
        )
    assert direct_verdict.model_dump(mode="json") == mvcc_verdict.model_dump(mode="json")
    assert len(direct_verdict.control_components) == 1
    assert direct_verdict.verdict == "uncovered"
    inst.clear_ephemeral_projections()
