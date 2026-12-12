"""Mechanical enforcement tests for ``dev.law/bounded-historical-projection-builds``.

Covers:
- Zero historical builds for healthy head and retained coordinates.
- At most one build per evicted coordinate per logical read across sequential
  paginated query/claim-batch pages, missing-ID fallback, and repeated reads at
  two world sizes with >= 20 generations between target and head.
- Exact answer, refusal and logical-digest parity against cold reconstruction
  (including Line-derived / based_on Claims).
- Single-flight in-flight sharing for concurrent readers of the same compatible
  snapshot (both with cache enabled and with cache disabled).
- Active distinct builds cap, bounded waiting, waiter saturation, wait timeout,
  and concurrent cheap head/retained reads unaffected by saturated builds.
- Single oversized build cannot bypass temporary byte or memory/tree caps
  (mid-build SQLite max_page_count & pre-read tree byte enforcement).
- Short-lived cache TTL expiry, LRU eviction, oversize-for-cache immediate
  deletion, cancellation cleanup, abandoned reader finalization, crash-orphan
  sweep, and zero leaked trusted-stamp / verified-piece metadata.
- Instance, compiler, trust (tampered ephemeral piece refusal), never silently
  substituting head, and per-caller C14 access boundaries.
"""

from __future__ import annotations

import fcntl
import gc
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from cruxible_client.contracts.cas_contracts import BodyAccessContext
from cruxible_client.contracts.claim_reads import ClaimReadBatchRequest
from cruxible_client.contracts.compact_query import QueryRequest
from cruxible_client.contracts.errors import ProjectionIntegrityError, ReadRefusalError
from cruxible_client.contracts.get_reads import GetRequest, GetSubjectCard
from cruxible_core.compiler.assembler import ProjectionAssembler
from cruxible_core.indexes import sqlite as proj_sqlite
from cruxible_core.indexes.mvcc import mvcc_database_path, mvcc_retained_info
from cruxible_core.indexes.projection import AcceptedCoordinate, AcceptedProjectionCoordinate
from cruxible_core.indexes.sqlite import ProjectionEvicted, load_projection_manifest
from cruxible_core.runtime.historical_projections import (
    EPHEMERAL_DIR_PREFIX,
    EPHEMERAL_LOCK_FILE,
    HistoricalProjectionBudget,
    HistoricalProjectionCoordinator,
)
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.runtime.retention import DEFAULT_RETENTION, RetentionSettings
from cruxible_core.service.claims.claim_reads import service_read_claim_batch
from cruxible_core.service.discovery.compact_query import service_playbill_query
from cruxible_core.service.discovery.get import service_playbill_get
from cruxible_core.storage.cas import ContentAddressedBodyStore
from tests.core_support._write_support import KIND, seed_write_surface
from tests.test_floor.test_floor_index import _set, _write

WI1 = f"{KIND}/wi-1"


@pytest.fixture(autouse=True)
def _no_background_git(monkeypatch: pytest.MonkeyPatch) -> None:
    from cruxible_client.contracts.workspace_advertisement import NOT_ATTACHED_ADVERTISEMENT

    monkeypatch.setattr(
        PlaybillInstance, "advertise_workspace", lambda self: NOT_ATTACHED_ADVERTISEMENT
    )


def _projections(instance: PlaybillInstance) -> Path:
    return instance._validated_paths(instance.root, instance.descriptor.storage)["projections"]


def _manifest_oids(instance: PlaybillInstance) -> set[str]:
    return {
        load_projection_manifest(path).git_oid
        for path in _projections(instance).glob("projection-*.json")
    }


def _cold_logical_digest(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    scratch: Path,
) -> str:
    """Reference cold reconstruction using ``cold_claim_digest_resolver``."""
    scratch.mkdir(parents=True, exist_ok=True)
    paths = instance._validated_paths(instance.root, instance.descriptor.storage)
    assembler = ProjectionAssembler(
        instance._ledger,
        accepted=coordinate,
        publication_directory=scratch,
        bodies=ContentAddressedBodyStore(paths["cas"]),
        accepted_coordinates_by_sequence=instance._accepted_coordinates_by_sequence(),
    )
    try:
        req = assembler.request(output_staging_directory=scratch / ".stage-cold-ref")
        return assembler.assemble(req).logical_digest
    finally:
        proj_sqlite.forget_ephemeral_directory_metadata(scratch)


def _build_evicted_world(
    tmp_path: Path,
    *,
    subject_count: int = 8,
    post_generations: int = 21,
) -> tuple[
    PlaybillInstance,
    AcceptedProjectionCoordinate,
    AcceptedProjectionCoordinate,
    AcceptedProjectionCoordinate,
]:
    """Create a default-retention (8) world with two evicted targets >= 20 gens behind head."""
    instance, _owner = seed_write_surface(tmp_path)
    assert instance.retention == DEFAULT_RETENTION
    assert instance.retention.generations == 8

    # Populate initial subjects in one write.
    changes = []
    for idx in range(subject_count):
        ref = f"{KIND}/wi-{idx + 1}"
        changes.append(_set(ref, "title", f"initial-title-{idx}"))
        changes.append(_set(ref, "status", "ready"))
    _write(instance, *changes)

    # Record a derived Claim citing an upstream Claim via based_on so the historical
    # coordinate exercises cutoff-bounded Claim-digest resolution during reconstruction.
    with instance.bind_accepted_projection(instance.accepted_coordinate()) as handle:
        upstream_claims = handle.list_claims(include_retired=False)
    upstream_id = upstream_claims[0].envelope.identity
    _write(
        instance,
        {
            "op": "set",
            "subject": f"{KIND}/wi-derived",
            "field": "title",
            "value": "derived-at-evicted",
            "based_on": [upstream_id],
        },
    )
    evicted_1 = instance.accepted_coordinate()

    _write(instance, _set(WI1, "title", "revised-at-evicted-2"), _set(WI1, "status", "blocked"))
    evicted_2 = instance.accepted_coordinate()

    retained_coord = evicted_2
    for step in range(post_generations):
        _write(
            instance,
            _set(WI1, "title", f"later-title-{step}"),
            _set(WI1, "status", "done" if step % 2 == 0 else "ready"),
        )
        if step == post_generations - 3:
            retained_coord = instance.accepted_coordinate()

    with instance.accepted_history_reader() as history:
        head_seq = history.sequence
    with instance.accepted_history_reader(at=AcceptedCoordinate.from_internal(evicted_1)) as h1:
        seq_1 = h1.sequence
    with instance.accepted_history_reader(at=AcceptedCoordinate.from_internal(evicted_2)) as h2:
        seq_2 = h2.sequence
    assert head_seq - seq_1 >= 20
    assert head_seq - seq_2 >= 20

    # Confirm both targets are genuinely evicted from retained MVCC storage.
    for coord in (evicted_1, evicted_2):
        assert coord.git_oid not in _manifest_oids(instance)
        with pytest.raises(ProjectionEvicted):
            instance.bind_retained_accepted_projection(coord)

    return instance, evicted_1, evicted_2, retained_coord


@pytest.mark.parametrize("subject_count", [6, 20])
def test_law_bounded_historical_reads_two_scales_reuse_parity_and_cleanup(
    tmp_path: Path, subject_count: int
) -> None:
    """Zero builds for head/retained; <= 1 build across paginated, missing & derived reads."""
    instance, evicted_1, _evicted_2, retained_coord = _build_evicted_world(
        tmp_path, subject_count=subject_count, post_generations=21
    )
    coord_mgr = HistoricalProjectionCoordinator()
    instance.set_historical_projection_coordinator(coord_mgr)
    proj_dir = _projections(instance)
    db_path = mvcc_database_path(proj_dir)
    db_stat_before = db_path.stat()
    retained_before = mvcc_retained_info(proj_dir)
    manifests_before = _manifest_oids(instance)
    stamps_before = len(proj_sqlite._TRUSTED_STAMPS)
    access = BodyAccessContext(principal_id="reader", can_read_body=True)

    # 1. Head and retained reads require ZERO historical builds.
    head_card = service_playbill_get(instance, request=GetRequest(ref=WI1), access=access)
    assert isinstance(head_card.card, GetSubjectCard)
    retained_page = service_playbill_query(
        instance, request=QueryRequest(kind=KIND, at=retained_coord.git_oid, limit=3)
    )
    assert len(retained_page.rows) == 3
    assert coord_mgr.stats().builds_started == 0

    # 2. Paginated query across multiple sequential pages at evicted_1 -> at most 1 build.
    seen_ids: list[str] = []
    cursor: str | None = None
    pages = 0
    while True:
        page = service_playbill_query(
            instance,
            request=QueryRequest(kind=KIND, at=evicted_1.git_oid, limit=3, cursor=cursor),
        )
        pages += 1
        seen_ids.extend(str(row["subject"]) for row in page.rows)
        if not page.truncated or page.next_cursor is None:
            break
        cursor = page.next_cursor
    assert pages >= 3
    assert f"{KIND}/wi-derived" in seen_ids
    assert coord_mgr.stats().builds_started == 1
    assert coord_mgr.stats().cache_hits >= pages - 1

    # 3. Sequential claim-batch pagination + missing-ID fallback + repeated get -> 1 build.
    batch_cursor: str | None = None
    batch_pages = 0
    subject_paths = tuple(f"subjects/{KIND}/wi-{i + 1}.json" for i in range(subject_count))
    collected_claims = []
    while True:
        batch = service_read_claim_batch(
            instance,
            request=ClaimReadBatchRequest(
                at=evicted_1.git_oid,
                subject_paths=subject_paths,
                limit=4,
                cursor=batch_cursor,
            ),
            access=access,
        )
        batch_pages += 1
        collected_claims.extend(batch.claims)
        if not batch.truncated or batch.cursor is None:
            break
        batch_cursor = batch.cursor
    assert batch_pages >= 3
    assert len(collected_claims) >= subject_count * 2

    # Missing ID fallback sequence: empty read_claim_batch followed by get -> ref_not_found.
    empty_batch = service_read_claim_batch(
        instance,
        request=ClaimReadBatchRequest(
            at=evicted_1.git_oid,
            subject_paths=(f"subjects/{KIND}/does-not-exist.json",),
        ),
        access=access,
    )
    assert empty_batch.claims == ()
    with pytest.raises(ReadRefusalError) as missing_exc:
        service_playbill_get(
            instance,
            request=GetRequest(ref=f"{KIND}/does-not-exist", at=evicted_1.git_oid),
            access=access,
        )
    assert missing_exc.value.error_code == "cruxible.get.ref_not_found"

    # Repeated get of derived + ordinary subjects at evicted_1.
    derived_card = service_playbill_get(
        instance,
        request=GetRequest(ref=f"{KIND}/wi-derived", at=evicted_1.git_oid),
        access=access,
    )
    assert isinstance(derived_card.card, GetSubjectCard)
    assert [c.value for c in derived_card.card.claims if c.predicate == "title"] == [
        "derived-at-evicted"
    ]
    orig_card = service_playbill_get(
        instance, request=GetRequest(ref=WI1, at=evicted_1.git_oid), access=access
    )
    assert isinstance(orig_card.card, GetSubjectCard)
    assert [c.value for c in orig_card.card.claims if c.predicate == "title"] == ["initial-title-0"]

    # Exact parity against cold reference reconstruction (including derived based_on claims).
    cold_digest = _cold_logical_digest(instance, evicted_1, tmp_path / "cold-ref")
    with instance.bind_accepted_projection(evicted_1) as reused:
        assert reused.manifest.logical_digest == cold_digest

    # Still only ONE build across ALL paginated, batch, missing, repeated and derived reads!
    stats = coord_mgr.stats()
    assert stats.builds_started == 1
    assert stats.builds_completed == 1
    assert stats.active_builds == 0
    assert stats.cached_snapshots == 1
    assert stats.cached_bytes > 0
    assert stats.peak_temp_bytes >= stats.cached_bytes
    assert stats.recent_events[-1].reason == "evicted_historical_read"

    # Retained storage was never mutated.
    db_stat_after = db_path.stat()
    assert (db_stat_after.st_dev, db_stat_after.st_ino, db_stat_after.st_size) == (
        db_stat_before.st_dev,
        db_stat_before.st_ino,
        db_stat_before.st_size,
    )
    assert mvcc_retained_info(proj_dir) == retained_before
    assert _manifest_oids(instance) == manifests_before

    # Cleanup removes disk directories AND associated trusted-stamp / verified-piece metadata.
    cleared = instance.clear_ephemeral_projections()
    assert cleared == 1
    assert list(proj_dir.glob(f"{EPHEMERAL_DIR_PREFIX}*")) == []
    assert coord_mgr.stats().total_temp_bytes == 0
    assert len(proj_sqlite._TRUSTED_STAMPS) == stamps_before
    assert not any(
        isinstance(k[0], str) and EPHEMERAL_DIR_PREFIX in k[0]
        for k in list(proj_sqlite._VERIFIED_PIECES.keys())
    )


@pytest.mark.parametrize("cache_bytes", [0, 64 * 1024 * 1024])
def test_concurrent_readers_same_coordinate_share_single_inflight_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cache_bytes: int
) -> None:
    """4 concurrent readers of the same evicted snapshot trigger exactly 1 build and share it."""
    instance, evicted_1, _evicted_2, _retained = _build_evicted_world(
        tmp_path, subject_count=4, post_generations=21
    )
    coord_mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(cache_max_bytes=cache_bytes)
    )
    instance.set_historical_projection_coordinator(coord_mgr)
    access = BodyAccessContext(principal_id="reader", can_read_body=True)

    entered = threading.Event()
    release = threading.Event()
    orig_assemble = ProjectionAssembler.assemble

    def _gated_assemble(self: ProjectionAssembler, req: Any, *args: Any, **kwargs: Any) -> Any:
        entered.set()
        assert release.wait(timeout=10.0)
        return orig_assemble(self, req, *args, **kwargs)

    monkeypatch.setattr(ProjectionAssembler, "assemble", _gated_assemble)

    def _reader(idx: int) -> list[Any]:
        card = service_playbill_get(
            instance,
            request=GetRequest(ref=f"{KIND}/wi-{idx + 1}", at=evicted_1.git_oid),
            access=access,
        )
        assert isinstance(card.card, GetSubjectCard)
        return [c.value for c in card.card.claims if c.predicate == "title"]

    with ThreadPoolExecutor(max_workers=4) as pool:
        f0 = pool.submit(_reader, 0)
        assert entered.wait(timeout=10.0)
        others = [pool.submit(_reader, i) for i in range(1, 4)]
        # Wait until all 3 followers are queued on the in-flight build.
        deadline = time.monotonic() + 5.0
        while coord_mgr.stats().active_waiters < 3 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert coord_mgr.stats().active_builds == 1
        assert coord_mgr.stats().active_waiters == 3
        release.set()
        results = [f0.result(timeout=15.0), *(f.result(timeout=15.0) for f in others)]

    assert results == [[f"initial-title-{i}"] for i in range(4)]
    stats = coord_mgr.stats()
    assert stats.builds_started == 1
    assert stats.builds_completed == 1
    assert stats.inflight_shares == 3
    assert stats.active_waiters == 0
    if cache_bytes == 0:
        assert stats.total_temp_bytes == 0
        assert list(_projections(instance).glob(f"{EPHEMERAL_DIR_PREFIX}*")) == []
    else:
        assert stats.cached_snapshots == 1
        instance.clear_ephemeral_projections()
        assert list(_projections(instance).glob(f"{EPHEMERAL_DIR_PREFIX}*")) == []


def test_distinct_build_cap_bounded_waiting_and_concurrent_cheap_head_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cap active distinct builds, bound waiters/timeout, and never block head/retained reads."""
    instance, evicted_1, evicted_2, retained_coord = _build_evicted_world(
        tmp_path, subject_count=4, post_generations=21
    )
    # Create a 3rd distinct evicted coordinate by tightening retention temporarily? No, we already
    # have genesis + evicted_1 + evicted_2! Use gen 1 as a 3rd distinct evicted coordinate.
    with instance.accepted_history_reader() as history:
        evicted_3 = instance.coordinate_for_oid(history.generation(1).git_oid)
    assert evicted_3.git_oid not in _manifest_oids(instance)

    coord_mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(
            max_active_builds=1,
            max_waiters=1,
            wait_timeout_seconds=5.0,
            cache_max_bytes=0,
        )
    )
    instance.set_historical_projection_coordinator(coord_mgr)
    access = BodyAccessContext(principal_id="reader", can_read_body=True)

    entered = threading.Event()
    release = threading.Event()
    orig_assemble = ProjectionAssembler.assemble

    def _gated_assemble(self: ProjectionAssembler, req: Any, *args: Any, **kwargs: Any) -> Any:
        if req.git_oid == evicted_1.git_oid:
            entered.set()
            assert release.wait(timeout=10.0)
        return orig_assemble(self, req, *args, **kwargs)

    monkeypatch.setattr(ProjectionAssembler, "assemble", _gated_assemble)

    with ThreadPoolExecutor(max_workers=3) as pool:
        f1 = pool.submit(
            service_playbill_get,
            instance,
            request=GetRequest(ref=WI1, at=evicted_1.git_oid),
            access=access,
        )
        assert entered.wait(timeout=10.0)

        # 2nd distinct coordinate queues in the single waiter slot.
        f2 = pool.submit(
            service_playbill_get,
            instance,
            request=GetRequest(ref=WI1, at=evicted_2.git_oid),
            access=access,
        )
        deadline = time.monotonic() + 5.0
        while coord_mgr.stats().active_waiters < 1 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert coord_mgr.stats().active_builds == 1
        assert coord_mgr.stats().active_waiters == 1

        # 3rd distinct coordinate exceeds max_waiters=1 -> immediate typed refusal!
        with pytest.raises(ReadRefusalError) as busy_exc:
            service_playbill_get(
                instance,
                request=GetRequest(ref=WI1, at=evicted_3.git_oid),
                access=access,
            )
        assert busy_exc.value.error_code == "cruxible.read.historical_build_busy"
        assert busy_exc.value.http_status == 503
        assert busy_exc.value.context.get("retryable") is True
        assert busy_exc.value.repair_line

        # Meanwhile, cheap head and retained reads complete immediately with ZERO waiting!
        t0 = time.perf_counter()
        head_res = service_playbill_get(instance, request=GetRequest(ref=WI1), access=access)
        retained_res = service_playbill_get(
            instance, request=GetRequest(ref=WI1, at=retained_coord.git_oid), access=access
        )
        head_elapsed = time.perf_counter() - t0
        assert isinstance(head_res.card, GetSubjectCard)
        assert isinstance(retained_res.card, GetSubjectCard)
        assert head_elapsed < 2.0

        release.set()
        r1 = f1.result(timeout=15.0)
        r2 = f2.result(timeout=15.0)

    assert isinstance(r1.card, GetSubjectCard)
    assert isinstance(r2.card, GetSubjectCard)
    assert [c.value for c in r1.card.claims if c.predicate == "title"] == ["initial-title-0"]
    assert [c.value for c in r2.card.claims if c.predicate == "title"] == ["revised-at-evicted-2"]
    stats = coord_mgr.stats()
    assert stats.peak_active_builds == 1
    assert stats.builds_refused_busy == 1
    assert stats.active_builds == 0
    assert stats.active_waiters == 0
    assert list(_projections(instance).glob(f"{EPHEMERAL_DIR_PREFIX}*")) == []


def test_wait_timeout_refusal_and_clean_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Waiters past wait_timeout_seconds refuse cleanly without leaking or head substitution."""
    instance, evicted_1, _evicted_2, _retained = _build_evicted_world(
        tmp_path, subject_count=3, post_generations=21
    )
    coord_mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(
            wait_timeout_seconds=0.08,
            cache_max_bytes=0,
        )
    )
    instance.set_historical_projection_coordinator(coord_mgr)
    access = BodyAccessContext(principal_id="reader", can_read_body=True)

    entered = threading.Event()
    release = threading.Event()
    orig_assemble = ProjectionAssembler.assemble

    def _slow_assemble(self: ProjectionAssembler, req: Any, *args: Any, **kwargs: Any) -> Any:
        entered.set()
        assert release.wait(timeout=10.0)
        return orig_assemble(self, req, *args, **kwargs)

    monkeypatch.setattr(ProjectionAssembler, "assemble", _slow_assemble)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(
            service_playbill_get,
            instance,
            request=GetRequest(ref=WI1, at=evicted_1.git_oid),
            access=access,
        )
        assert entered.wait(timeout=10.0)
        with pytest.raises(ReadRefusalError) as timeout_exc:
            service_playbill_get(
                instance,
                request=GetRequest(ref=WI1, at=evicted_1.git_oid),
                access=access,
            )
        assert timeout_exc.value.error_code == "cruxible.read.historical_build_wait_timeout"
        assert timeout_exc.value.http_status == 503
        assert timeout_exc.value.context.get("retryable") is True
        release.set()
        r1 = f1.result(timeout=15.0)
    assert isinstance(r1.card, GetSubjectCard)
    stats = coord_mgr.stats()
    assert stats.builds_refused_timeout == 1
    assert stats.active_waiters == 0
    assert stats.total_temp_bytes == 0
    assert list(_projections(instance).glob(f"{EPHEMERAL_DIR_PREFIX}*")) == []


def test_single_oversized_build_refused_for_disk_and_memory_with_full_cleanup(
    tmp_path: Path,
) -> None:
    """A single oversized build cannot bypass disk/staging or memory/tree limits."""
    instance, evicted_1, _evicted_2, _retained = _build_evicted_world(
        tmp_path, subject_count=4, post_generations=21
    )
    proj_dir = _projections(instance)
    stamps_before = len(proj_sqlite._TRUSTED_STAMPS)
    access = BodyAccessContext(principal_id="reader", can_read_body=True)

    # 1. Single build exceeds max_single_build_bytes (enforced mid-build by PRAGMA max_page_count).
    tiny_disk_mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(
            max_single_build_bytes=64 * 1024,  # 64 KiB (< ~1.2 MiB projection piece)
            max_temp_bytes=10 * 1024 * 1024,
        )
    )
    instance.set_historical_projection_coordinator(tiny_disk_mgr)
    with pytest.raises(ReadRefusalError) as disk_exc:
        service_playbill_get(
            instance, request=GetRequest(ref=WI1, at=evicted_1.git_oid), access=access
        )
    assert disk_exc.value.error_code == "cruxible.read.historical_build_temp_budget_exceeded"
    assert disk_exc.value.http_status == 503
    assert disk_exc.value.context.get("single_build") is True
    assert disk_exc.value.context.get("retryable") is False
    assert tiny_disk_mgr.stats().builds_refused_temp_budget == 1
    assert tiny_disk_mgr.stats().total_temp_bytes == 0
    assert list(proj_dir.glob(f"{EPHEMERAL_DIR_PREFIX}*")) == []
    assert len(proj_sqlite._TRUSTED_STAMPS) == stamps_before

    # 2. Single build exceeds max_build_memory_bytes (refused pre-read from tree inventory).
    tiny_mem_mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(max_build_memory_bytes=1024)
    )
    instance.set_historical_projection_coordinator(tiny_mem_mgr)
    with pytest.raises(ReadRefusalError) as mem_exc:
        service_playbill_get(
            instance, request=GetRequest(ref=WI1, at=evicted_1.git_oid), access=access
        )
    assert mem_exc.value.error_code == "cruxible.read.historical_build_memory_budget_exceeded"
    assert mem_exc.value.http_status == 503
    assert mem_exc.value.context.get("retryable") is False
    assert tiny_mem_mgr.stats().builds_refused_memory_budget == 1
    assert tiny_mem_mgr.stats().total_temp_bytes == 0
    assert list(proj_dir.glob(f"{EPHEMERAL_DIR_PREFIX}*")) == []
    assert len(proj_sqlite._TRUSTED_STAMPS) == stamps_before


def test_ttl_lru_oversize_for_cache_abandoned_reader_and_orphan_sweep(
    tmp_path: Path,
) -> None:
    """Verify TTL, LRU, oversize-for-cache deletion, abandoned reader & orphan sweep."""
    instance, evicted_1, evicted_2, _retained = _build_evicted_world(
        tmp_path, subject_count=4, post_generations=21
    )
    proj_dir = _projections(instance)
    now = [100.0]

    # 1. TTL expiry & LRU entry bound with fake clock.
    mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(
            cache_max_entries=1,
            cache_ttl_seconds=10.0,
        ),
        clock=lambda: now[0],
    )
    instance.set_historical_projection_coordinator(mgr)

    with instance.bind_accepted_projection(evicted_1) as h1:
        dir_1 = h1.manifest_path.parent
        assert dir_1.exists()
    assert dir_1.exists()  # cached within TTL

    # Re-read before TTL expires -> cache hit, same directory, 0 new builds.
    now[0] = 105.0
    with instance.bind_accepted_projection(evicted_1) as h1b:
        assert h1b.manifest_path.parent == dir_1
    assert mgr.stats().builds_started == 1
    assert mgr.stats().cache_hits == 1

    # Building evicted_2 evicts idle evicted_1 via LRU (cache_max_entries=1).
    with instance.bind_accepted_projection(evicted_2) as h2:
        dir_2 = h2.manifest_path.parent
    assert not dir_1.exists()
    assert dir_2.exists()
    assert mgr.stats().cache_evictions_lru >= 1

    # Advance past TTL -> evicted_2 is swept cleanly.
    now[0] = 120.0
    assert mgr.sweep_expired() == 1
    assert not dir_2.exists()
    assert mgr.stats().total_temp_bytes == 0

    # 2. Oversized for cache (fits in max_single_build_bytes, exceeds cache_max_bytes) ->
    #    succeeds for active reader and deletes immediately on close.
    small_cache_mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(
            max_single_build_bytes=64 * 1024 * 1024,
            cache_max_bytes=16 * 1024,
            cache_max_entries=4,
            cache_ttl_seconds=30.0,
        )
    )
    instance.set_historical_projection_coordinator(small_cache_mgr)
    with instance.bind_accepted_projection(evicted_1) as h_big:
        big_dir = h_big.manifest_path.parent
        assert big_dir.exists()
    assert not big_dir.exists()
    assert small_cache_mgr.stats().cached_snapshots == 0

    # 3. Abandoned reader (never calls .close()) is cleaned up by weakref finalizer.
    no_cache_mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(cache_max_bytes=0)
    )
    instance.set_historical_projection_coordinator(no_cache_mgr)
    leaked_handle = instance.bind_accepted_projection(evicted_1)
    abandoned_dir = leaked_handle.manifest_path.parent
    assert abandoned_dir.exists()
    del leaked_handle
    gc.collect()
    assert not abandoned_dir.exists()
    assert no_cache_mgr.stats().total_temp_bytes == 0

    # 4. Crash-orphan startup sweep removes unlocked orphans while preserving live locked dirs.
    orphan_dir = proj_dir / f"{EPHEMERAL_DIR_PREFIX}orphan000001"
    orphan_dir.mkdir(mode=0o700)
    (orphan_dir / EPHEMERAL_LOCK_FILE).write_bytes(b"")
    live_foreign_dir = proj_dir / f"{EPHEMERAL_DIR_PREFIX}live00000002"
    live_foreign_dir.mkdir(mode=0o700)
    live_lock = live_foreign_dir / EPHEMERAL_LOCK_FILE
    lfd = os.open(live_lock, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lfd, fcntl.LOCK_SH)
        removed = no_cache_mgr.sweep_orphaned_ephemeral_dirs(proj_dir)
        assert removed == 1
        assert not orphan_dir.exists()
        assert live_foreign_dir.exists()
    finally:
        os.close(lfd)
        # Now unlocked -> next sweep removes it too.
        assert no_cache_mgr.sweep_orphaned_ephemeral_dirs(proj_dir) == 1
        assert not live_foreign_dir.exists()


def test_trust_tamper_refusal_instance_isolation_and_c14_access_boundary(
    tmp_path: Path,
) -> None:
    """Preserve instance isolation, integrity checks on tampered ephemeral files, and C14 access."""
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    instance_a, evicted_a, _evicted_a2, _ret_a = _build_evicted_world(
        tmp_path / "a", subject_count=3, post_generations=21
    )
    instance_b, evicted_b, _evicted_b2, _ret_b = _build_evicted_world(
        tmp_path / "b", subject_count=3, post_generations=21
    )
    shared_mgr = HistoricalProjectionCoordinator()
    instance_a.set_historical_projection_coordinator(shared_mgr)
    instance_b.set_historical_projection_coordinator(shared_mgr)

    # 1. Two instances sharing one coordinator stay strictly isolated.
    with instance_a.bind_accepted_projection(evicted_a) as ha:
        dir_a = ha.manifest_path.parent
        piece_a = ha.piece_paths[0]
    with instance_b.bind_accepted_projection(evicted_b) as hb:
        dir_b = hb.manifest_path.parent
    assert dir_a != dir_b
    assert shared_mgr.stats().builds_started == 2

    # 2. Tampering with a cached ephemeral piece on disk is caught by bind_projection
    #    (never silently served), invalidates the cached entry, and cleans it up.
    piece_a.chmod(0o600)
    with open(piece_a, "r+b") as fh:
        fh.seek(0)
        fh.write(b"CORRUPTED_BYTES!")
    with pytest.raises(ProjectionIntegrityError):
        instance_a.bind_accepted_projection(evicted_a)
    assert not dir_a.exists()

    # 3. C14 access boundary: two callers with different BodyAccessContext share the same
    #    reconstructed historical snapshot without leaking restricted access posture.
    shared_mgr.clear()
    unrestricted = BodyAccessContext(
        principal_id="reader-a", can_read_body=True, can_read_restricted=True
    )
    restricted = BodyAccessContext(
        principal_id="reader-b", can_read_body=False, can_read_restricted=False
    )
    r_full = service_playbill_get(
        instance_a, request=GetRequest(ref=WI1, at=evicted_a.git_oid), access=unrestricted
    )
    r_restr = service_playbill_get(
        instance_a, request=GetRequest(ref=WI1, at=evicted_a.git_oid), access=restricted
    )
    assert isinstance(r_full.card, GetSubjectCard)
    assert isinstance(r_restr.card, GetSubjectCard)
    assert [c.value for c in r_full.card.claims if c.predicate == "title"] == ["initial-title-0"]
    assert [c.value for c in r_restr.card.claims if c.predicate == "title"] == ["initial-title-0"]
    assert shared_mgr.stats().builds_started == 3  # 2 initial + 1 fresh rebuild after tamper
    assert shared_mgr.stats().cache_hits >= 1

    # 4. Compiler-coordinate boundary: distinct compiler_digest keys never collide.
    from cruxible_core.runtime.historical_projections import HistoricalSnapshotKey

    k1 = HistoricalSnapshotKey.for_coordinate(_projections(instance_a), evicted_a)
    k2 = HistoricalSnapshotKey(
        instance_id=k1.instance_id,
        publication_directory=k1.publication_directory,
        repository_path=k1.repository_path,
        git_object_format=k1.git_object_format,
        git_oid=k1.git_oid,
        semantic_root=k1.semantic_root,
        generation_root=k1.generation_root,
        compiler_digest="sha256:" + "0" * 64,
        schema_version=k1.schema_version,
    )
    assert k1 != k2
    shared_mgr.clear()


def test_aggregate_temp_byte_budget_protects_active_reader_and_refuses_second_build(
    tmp_path: Path,
) -> None:
    """When an active snapshot uses > half of max_temp_bytes, a 2nd build refuses cleanly."""
    instance, evicted_1, evicted_2, _ret = _build_evicted_world(
        tmp_path, subject_count=4, post_generations=21
    )
    # Measure one snapshot's exact size first.
    probe_mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(cache_max_bytes=0)
    )
    instance.set_historical_projection_coordinator(probe_mgr)
    with instance.bind_accepted_projection(evicted_1):
        one_size = probe_mgr.stats().active_snapshot_bytes
    assert one_size > 0

    # Set max_temp_bytes to fit 1 snapshot comfortably, but NOT 2 simultaneous snapshots.
    tight_cap = int(one_size * 1.4)
    tight_mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(
            max_active_builds=2,
            max_temp_bytes=tight_cap,
            max_single_build_bytes=tight_cap,
            cache_max_bytes=0,
        )
    )
    instance.set_historical_projection_coordinator(tight_mgr)
    access = BodyAccessContext(principal_id="reader", can_read_body=True)

    with instance.bind_accepted_projection(evicted_1) as active_handle:
        assert tight_mgr.stats().active_snapshot_bytes == one_size
        # 2nd distinct coordinate cannot fit alongside active_handle -> typed refusal, never head!
        with pytest.raises(ReadRefusalError) as exc:
            service_playbill_get(
                instance, request=GetRequest(ref=WI1, at=evicted_2.git_oid), access=access
            )
        assert exc.value.error_code == "cruxible.read.historical_build_temp_budget_exceeded"
        assert exc.value.http_status == 503
        assert exc.value.context.get("retryable") is True
        # Active reader's handle and snapshot remain intact.
        assert active_handle.manifest_path.exists()

    # Once active reader releases, evicted_2 now fits and succeeds cleanly.
    assert tight_mgr.stats().total_temp_bytes == 0
    r2 = service_playbill_get(
        instance, request=GetRequest(ref=WI1, at=evicted_2.git_oid), access=access
    )
    assert isinstance(r2.card, GetSubjectCard)
    assert [c.value for c in r2.card.claims if c.predicate == "title"] == ["revised-at-evicted-2"]
    assert list(_projections(instance).glob(f"{EPHEMERAL_DIR_PREFIX}*")) == []


def test_cancelled_build_wakes_waiters_and_cleans_up_temp_dir(tmp_path: Path) -> None:
    """Cancelling a build via cancel_event aborts cleanly and deletes all temp state."""
    instance, evicted_1, _evicted_2, _ret = _build_evicted_world(
        tmp_path, subject_count=3, post_generations=21
    )
    mgr = HistoricalProjectionCoordinator()
    cancel = threading.Event()
    cancel.set()
    proj_dir = _projections(instance)
    paths = instance._validated_paths(instance.root, instance.descriptor.storage)
    with pytest.raises(ReadRefusalError) as exc:
        mgr.bind_historical_projection(
            directory=proj_dir,
            coordinate=evicted_1,
            ledger=instance._ledger,
            bodies=ContentAddressedBodyStore(paths["cas"]),
            accepted_coordinates_by_sequence=instance._accepted_coordinates_by_sequence,
            cancel_event=cancel,
        )
    assert exc.value.error_code == "cruxible.read.historical_build_wait_timeout"
    assert list(proj_dir.glob(f"{EPHEMERAL_DIR_PREFIX}*")) == []
    assert mgr.stats().total_temp_bytes == 0


def test_shared_evicted_snapshot_enforces_c14_restricted_capture_withholding(
    tmp_path: Path,
) -> None:
    """Unprivileged and keyholder readers sharing one evicted snapshot get exact C14 enforcement."""
    from cruxible_client.contracts.captures import (
        capture_contract_path,
        foreign_source_capture_contract,
        render_capture_contract,
    )
    from cruxible_client.contracts.write import SectionEvidence, SetChange, WriteRequest
    from cruxible_core.service.authoring.write_verbs import service_playbill_write
    from tests.core_support._identity_support import accept_tree
    from tests.core_support._write_support import caller
    from tests.test_service.test_notes import SOURCE, observed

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
            because="Restricted file citation at historical coordinate",
            changes=(
                SetChange(
                    subject=WI1,
                    field="status",
                    value="ready",
                    evidence=SectionEvidence(
                        file=SOURCE,
                        section=("Reason",),
                        observation=observed(b"# Reason\nTopSecretPayload\n", ("Reason",)),
                    ),
                ),
            ),
        ),
        caller=caller(),
    )
    assert res_write.status == "accepted", res_write
    evicted = instance.accepted_coordinate()

    for idx in range(5):
        _write(instance, _set(WI1, "title", f"later-{idx}"))
    instance.evict_projection_pieces()
    assert evicted.git_oid not in _manifest_oids(instance)

    mgr = HistoricalProjectionCoordinator()
    instance.set_historical_projection_coordinator(mgr)
    keyholder = BodyAccessContext(
        principal_id="keyholder", can_read_body=True, can_read_restricted=True
    )
    unprivileged = BodyAccessContext(
        principal_id="reader", can_read_body=True, can_read_restricted=False
    )

    # Keyholder triggers the single historical build; unprivileged reuses the exact same snapshot.
    req = ClaimReadBatchRequest(at=evicted.git_oid, subject_paths=(f"subjects/{KIND}/wi-1.json",))
    full_batch = service_read_claim_batch(instance, request=req, access=keyholder)
    restricted_batch = service_read_claim_batch(instance, request=req, access=unprivileged)

    assert full_batch.withheld is None
    assert restricted_batch.withheld is not None
    assert sealed.identity.qualified in restricted_batch.withheld.capture_kinds
    assert mgr.stats().builds_started == 1
    assert mgr.stats().cache_hits == 1
    instance.clear_ephemeral_projections()
    assert list(_projections(instance).glob(f"{EPHEMERAL_DIR_PREFIX}*")) == []
