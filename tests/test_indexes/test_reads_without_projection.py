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
            with instance.bind_accepted_projection(evicted):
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
    from cruxible_client.contracts.accepted_attestations import (
        attestation_path,
        render_accepted_attestation,
    )
    from cruxible_client.contracts.claim_attestations import claim_attestation_v2_envelope_digest
    from cruxible_client.contracts.claims import claim_path
    from cruxible_client.contracts.compact_query import QueryFilterEq
    from tests.test_claims.test_claim_attestation_service import _request

    fixed_eval_time = "2026-12-13T00:00:00Z"
    access = BodyAccessContext(principal_id="reader", can_read_body=True)

    def _normalize_payload(obj: Any) -> Any:
        raw = obj.model_dump(mode="json", exclude={"evaluation_time"})
        if isinstance(raw, dict):
            proof = raw.get("proof")
            if isinstance(proof, dict) and "admission_evaluation_time" in proof:
                raw["proof"] = {k: v for k, v in proof.items() if k != "admission_evaluation_time"}
            why = raw.get("why")
            if isinstance(why, dict) and "evaluation_time" in why:
                raw["why"] = {k: v for k, v in why.items() if k != "evaluation_time"}
        return raw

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

        # Seed pre-T19 population with real cited evidence on wi-1 and wi-2 plus unrelated subjects
        # and a `.json`-suffixed Subject ID.
        changes: list[Any] = [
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
        ]
        for idx in range(2, subject_count):
            ref = f"{KIND}/wi-{idx + 1}"
            changes.append(
                SetChange(subject=ref, field="title", value=f"pre-t19-adv-{idx + 1:03d}")
            )
            changes.append(
                SetChange(
                    subject=ref,
                    field="status",
                    value="ready" if idx % 2 == 0 else "blocked",
                )
            )
        seed_res = service_playbill_write(
            instance,
            request=WriteRequest(
                because=f"Seed pre-T19 population ({subject_count} subjects)",
                changes=tuple(changes),
            ),
            caller=caller(),
        )
        assert seed_res.status == "accepted", seed_res

        # Attach accepted attestations across every Subject's title Claim so attestations/
        # scales linearly with subject_count.
        att_files: dict[str, bytes] = {}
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
            att_files[attestation_path(claim_attestation_v2_envelope_digest(env))] = (
                render_accepted_attestation(env)
            )
        accept_tree(instance, att_files, name=f"pre-t19-attestations-{subdir}")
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

        proj_dir = _projections(instance)
        assert not instance.has_retained_projection(evicted)
        assert instance.has_retained_projection(retained_coord)
        assert not instance.historical_projections.has_cached_snapshot(proj_dir, evicted)

        # Warm history.sqlite3 before counting read-path Git blob fetches.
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

        blob_reads = 0
        orig_blobs_at = PlaybillInstance.blobs_at
        orig_blob_at = PlaybillInstance.blob_at

        def _counting_blobs_at(
            self: PlaybillInstance, git_oid: str, paths: Any
        ) -> dict[str, bytes]:
            nonlocal blob_reads
            res = orig_blobs_at(self, git_oid, paths)
            if git_oid == evicted.git_oid:
                blob_reads += len(res)
            return res

        def _counting_blob_at(self: PlaybillInstance, git_oid: str, path: str) -> bytes | None:
            nonlocal blob_reads
            res = orig_blob_at(self, git_oid, path)
            if git_oid == evicted.git_oid and res is not None:
                blob_reads += 1
            return res

        proj_files_before = sorted(p.name for p in proj_dir.iterdir())
        stats_before = instance.historical_projections.stats()

        direct_outputs: dict[str, Any] = {}
        blob_counts: dict[str, int] = {}
        with monkeypatch.context() as patch:
            patch.setattr(PlaybillInstance, "blobs_at", _counting_blobs_at)
            patch.setattr(PlaybillInstance, "blob_at", _counting_blob_at)
            for name, fn in lookups:
                blob_reads = 0
                direct_outputs[name] = fn()
                blob_counts[name] = blob_reads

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
        with instance.bind_accepted_projection(evicted):
            ref_mid = instance.historical_projections.stats()
            assert ref_mid.builds_started - ref_before.builds_started == 1
            for name, fn in lookups:
                expected = fn()
                assert _normalize_payload(direct_outputs[name]) == _normalize_payload(expected), (
                    f"Parity mismatch on {name}"
                )
        instance.clear_ephemeral_projections()
        assert list(proj_dir.glob(f"{EPHEMERAL_DIR_PREFIX}*")) == []

        summary = {
            "builds_started": builds_delta,
            "direct_ledger_reads": direct_delta,
            "total_temp_bytes": stats_after.total_temp_bytes,
            "peak_estimated_memory_bytes": stats_after.peak_estimated_memory_bytes,
            "total_blob_reads": sum(blob_counts.values()),
        }
        return blob_counts, summary

    small_counts, small_summary = _run_world("small", subject_count=6, extra_generations=6)
    large_counts, large_summary = _run_world("large", subject_count=30, extra_generations=24)

    assert small_summary["builds_started"] == 0
    assert large_summary["builds_started"] == 0
    assert small_summary["total_temp_bytes"] == 0
    assert large_summary["total_temp_bytes"] == 0
    for name in small_counts:
        assert large_counts[name] == small_counts[name], (
            f"Lookup {name} blob reads grew across sizes: "
            f"small={small_counts[name]} large={large_counts[name]}"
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
    with p_inst.bind_accepted_projection(p_evicted):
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

    with a_inst.bind_accepted_projection(a_evicted):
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
