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
    tmp_path: Path, subject_count: int, monkeypatch: pytest.MonkeyPatch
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

    # Reopening the CAS would allocate three directory descriptors and run landing
    # reconciliation again, even if no historical build is necessary.
    instance._disk_body_store()
    with instance.bind_accepted_projection(evicted_1, allow_historical_build=True):
        pass
    with monkeypatch.context() as patch:

        def no_reopen(*args: Any, **kwargs: Any) -> None:
            pytest.fail("warm historical binds must reuse the instance body store")

        patch.setattr(ContentAddressedBodyStore, "__init__", no_reopen)
        for _ in range(3):
            with instance.bind_accepted_projection(evicted_1, allow_historical_build=True):
                pass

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
    with instance.bind_accepted_projection(evicted_1, allow_historical_build=True) as reused:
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

    # Cleanup removes disk directories AND associated trusted-stamp / verified-gen metadata.
    from cruxible_core.indexes import mvcc as mvcc_module

    cleared = instance.clear_ephemeral_projections()
    assert cleared == 1
    assert list(proj_dir.glob(f"{EPHEMERAL_DIR_PREFIX}*")) == []
    assert coord_mgr.stats().total_temp_bytes == 0
    assert len(proj_sqlite._TRUSTED_STAMPS) == stamps_before
    assert not any(
        isinstance(k[0], str) and EPHEMERAL_DIR_PREFIX in k[0]
        for k in list(mvcc_module._VERIFIED_MVCC_GENS.keys())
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

    entered = threading.Event()
    release = threading.Event()
    orig_assemble = ProjectionAssembler.assemble

    def _gated_assemble(self: ProjectionAssembler, req: Any, *args: Any, **kwargs: Any) -> Any:
        entered.set()
        assert release.wait(timeout=10.0)
        return orig_assemble(self, req, *args, **kwargs)

    monkeypatch.setattr(ProjectionAssembler, "assemble", _gated_assemble)

    def _reader(idx: int) -> list[Any]:
        page = service_playbill_query(
            instance,
            request=QueryRequest(
                kind=KIND,
                select=("title",),
                order_by=("title",),
                at=evicted_1.git_oid,
            ),
        )
        return [row["title"] for row in page.rows if row["subject"] == f"{KIND}/wi-{idx + 1}"]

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
            service_playbill_query,
            instance,
            request=QueryRequest(kind=KIND, select=("title",), at=evicted_1.git_oid),
        )
        assert entered.wait(timeout=10.0)

        # A cancellation after expiry has removed an entry from the cache
        # still has to delete that entry and release the disk reservation.
        expired = tmp_path / "expired"
        expired.mkdir()

        def expire_one(now: float) -> list[tuple[Path, int | None, int]]:
            if not expired.exists():
                return []
            coord_mgr._deleting_bytes += 100
            return [(expired, None, 100)]

        def interrupt(timeout: float) -> None:
            assert not expired.exists()
            assert coord_mgr._deleting_bytes == 0
            raise KeyboardInterrupt

        with monkeypatch.context() as patch:
            patch.setattr(coord_mgr, "_sweep_expired_locked", expire_one)
            patch.setattr(coord_mgr._slot_cond, "wait", interrupt)
            with pytest.raises(KeyboardInterrupt):
                service_playbill_query(
                    instance,
                    request=QueryRequest(kind=KIND, select=("title",), at=evicted_2.git_oid),
                )
        assert not expired.exists()
        assert coord_mgr._deleting_bytes == coord_mgr._active_waiters == 0

        # 2nd distinct coordinate queues in the single waiter slot.
        f2 = pool.submit(
            service_playbill_query,
            instance,
            request=QueryRequest(kind=KIND, select=("title",), at=evicted_2.git_oid),
        )
        deadline = time.monotonic() + 5.0
        while coord_mgr.stats().active_waiters < 1 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert coord_mgr.stats().active_builds == 1
        assert coord_mgr.stats().active_waiters == 1

        # 3rd distinct coordinate exceeds max_waiters=1 -> immediate typed refusal!
        with pytest.raises(ReadRefusalError) as busy_exc:
            service_playbill_query(
                instance,
                request=QueryRequest(kind=KIND, select=("title",), at=evicted_3.git_oid),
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

    assert [row["title"] for row in r1.rows if row["subject"] == WI1] == ["initial-title-0"]
    assert [row["title"] for row in r2.rows if row["subject"] == WI1] == ["revised-at-evicted-2"]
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
            service_playbill_query,
            instance,
            request=QueryRequest(kind=KIND, select=("title",), at=evicted_1.git_oid),
        )
        assert entered.wait(timeout=10.0)
        with pytest.raises(ReadRefusalError) as timeout_exc:
            service_playbill_query(
                instance,
                request=QueryRequest(kind=KIND, select=("title",), at=evicted_1.git_oid),
            )
        assert timeout_exc.value.error_code == "cruxible.read.historical_build_wait_timeout"
        assert timeout_exc.value.http_status == 503
        assert timeout_exc.value.context.get("retryable") is True
        release.set()
        r1 = f1.result(timeout=15.0)
    assert [row["title"] for row in r1.rows if row["subject"] == WI1] == ["initial-title-0"]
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
        with instance.bind_accepted_projection(evicted_1, allow_historical_build=True):
            pass
    assert disk_exc.value.error_code == "cruxible.read.historical_build_temp_budget_exceeded"
    assert disk_exc.value.http_status == 503
    assert disk_exc.value.context.get("single_build") is True
    assert disk_exc.value.context.get("retryable") is False
    assert tiny_disk_mgr.stats().builds_refused_temp_budget == 1
    assert tiny_disk_mgr.stats().total_temp_bytes == 0
    assert list(proj_dir.glob(f"{EPHEMERAL_DIR_PREFIX}*")) == []
    assert len(proj_sqlite._TRUSTED_STAMPS) == stamps_before

    # 2. Single build exceeds max_build_memory_bytes (refused pre-read from tree inventory
    #    on wide queries, and also refused on exact direct-ledger reads with zero bypass).
    tiny_mem_mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(max_build_memory_bytes=1024)
    )
    instance.set_historical_projection_coordinator(tiny_mem_mgr)
    with pytest.raises(ReadRefusalError) as mem_exc:
        service_playbill_query(instance, request=QueryRequest(kind=KIND, at=evicted_1.git_oid))
    assert mem_exc.value.error_code == "cruxible.read.historical_build_memory_budget_exceeded"
    assert mem_exc.value.http_status == 503
    assert mem_exc.value.context.get("retryable") is False
    assert tiny_mem_mgr.stats().builds_refused_memory_budget == 1
    assert tiny_mem_mgr.stats().direct_ledger_refusals == 1
    assert tiny_mem_mgr.stats().total_temp_bytes == 0
    assert list(proj_dir.glob(f"{EPHEMERAL_DIR_PREFIX}*")) == []
    assert len(proj_sqlite._TRUSTED_STAMPS) == stamps_before
    with pytest.raises(ReadRefusalError) as exact_mem_exc:
        service_playbill_get(
            instance, request=GetRequest(ref=WI1, at=evicted_1.git_oid), access=access
        )
    assert exact_mem_exc.value.error_code == "cruxible.read.historical_build_memory_budget_exceeded"
    assert exact_mem_exc.value.http_status == 503
    assert tiny_mem_mgr.stats().direct_ledger_refusals == 2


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

    with instance.bind_accepted_projection(evicted_1, allow_historical_build=True) as h1:
        dir_1 = h1.manifest_path.parent
        assert dir_1.exists()
    assert dir_1.exists()  # cached within TTL

    # Re-read before TTL expires -> cache hit, same directory, 0 new builds.
    now[0] = 105.0
    with instance.bind_accepted_projection(evicted_1, allow_historical_build=True) as h1b:
        assert h1b.manifest_path.parent == dir_1
    assert mgr.stats().builds_started == 1
    assert mgr.stats().cache_hits == 1

    # Building evicted_2 evicts idle evicted_1 via LRU (cache_max_entries=1).
    with instance.bind_accepted_projection(evicted_2, allow_historical_build=True) as h2:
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
    with instance.bind_accepted_projection(evicted_1, allow_historical_build=True) as h_big:
        big_dir = h_big.manifest_path.parent
        assert big_dir.exists()
    assert not big_dir.exists()
    assert small_cache_mgr.stats().cached_snapshots == 0

    # 3. Abandoned reader (never calls .close()) is cleaned up by deferred GC reaper
    #    even without any further coordinator requests.
    no_cache_mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(cache_max_bytes=0)
    )
    instance.set_historical_projection_coordinator(no_cache_mgr)
    leaked_handle = instance.bind_accepted_projection(evicted_1, allow_historical_build=True)
    abandoned_dir = leaked_handle.manifest_path.parent
    assert abandoned_dir.exists()
    del leaked_handle
    gc.collect()
    reap_deadline = time.monotonic() + 5.0
    while abandoned_dir.exists() and time.monotonic() < reap_deadline:
        time.sleep(0.01)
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
    shared_mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(direct_ledger_exact_lookups=False)
    )
    instance_a.set_historical_projection_coordinator(shared_mgr)
    instance_b.set_historical_projection_coordinator(shared_mgr)

    # 1. Two instances sharing one coordinator stay strictly isolated.
    with instance_a.bind_accepted_projection(evicted_a, allow_historical_build=True) as ha:
        dir_a = ha.manifest_path.parent
        piece_a = ha.piece_paths[0]
    with instance_b.bind_accepted_projection(evicted_b, allow_historical_build=True) as hb:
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
        instance_a.bind_accepted_projection(evicted_a, allow_historical_build=True)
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
    with instance.bind_accepted_projection(evicted_1, allow_historical_build=True):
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

    with instance.bind_accepted_projection(evicted_1, allow_historical_build=True) as active_handle:
        assert tight_mgr.stats().active_snapshot_bytes == one_size
        # 2nd distinct coordinate cannot fit alongside active_handle -> typed refusal, never head!
        with pytest.raises(ReadRefusalError) as exc:
            with instance.bind_accepted_projection(evicted_2, allow_historical_build=True):
                pass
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

    mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(direct_ledger_exact_lookups=False)
    )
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


@pytest.mark.parametrize("subject_count", [4, 40])
def test_line_derived_input_claim_digests_reconstruct_and_match_cold_oracle(
    tmp_path: Path,
    subject_count: int,
) -> None:
    """Genuine derivation Claim with input_claim_digests matches cold oracle at evicted gen."""
    from cruxible_client.contracts.claim_types import (
        claim_type_digest,
        claim_type_path,
        parse_claim_type,
        render_claim_type,
    )
    from cruxible_client.contracts.claims import (
        claim_artifact_digest,
        claim_path,
        parse_claim,
        render_claim,
    )
    from tests.core_support._identity_support import accept_tree
    from tests.test_claims.test_claim_retirement import _accept_historical_derivation_tree

    instance, _owner = seed_write_surface(tmp_path)
    assert instance.retention == DEFAULT_RETENTION
    # Allow derivation role on the title ClaimType so a genuine derivation Claim can be accepted.
    ct_path = claim_type_path(f"{KIND}.title")
    ct = parse_claim_type(
        instance.tree_at(instance.accepted_coordinate().git_oid)[ct_path], path=ct_path
    )
    ct_v2 = ct.model_copy(
        update={
            "permitted_roles": ("derivation", "observation"),
            "lifecycle": ct.lifecycle.model_copy(
                update={"predecessor_digest": claim_type_digest(ct).tagged}
            ),
        }
    )
    accept_tree(instance, {ct_path: render_claim_type(ct_v2)}, name="allow-derivation-title")
    _write(
        instance,
        _set(WI1, "title", "root-v1"),
        _set(f"{KIND}/wi-2", "title", "derived-v0"),
        *(_set(f"{KIND}/wi-{idx}", "title", f"other-{idx}") for idx in range(3, subject_count + 1)),
    )

    with instance.bind_accepted_projection(instance.accepted_coordinate()) as h:
        rows = h.typed.connection.execute(
            "SELECT subject_path, identity FROM claims WHERE lifecycle='live' AND predicate=?",
            (f"{KIND}.title",),
        ).fetchall()
        claims_by_subject = {str(r[0]): str(r[1]) for r in rows}
    root_id = claims_by_subject[f"subjects/{KIND}/wi-1.json"].removeprefix("Claim:")
    der_id = claims_by_subject[f"subjects/{KIND}/wi-2.json"].removeprefix("Claim:")

    tree = dict(instance.tree_at(instance.accepted_coordinate().git_oid))
    root_claim = parse_claim(tree[claim_path(root_id)], path=claim_path(root_id))
    root_v1_digest = claim_artifact_digest(root_claim).tagged
    der_path = claim_path(der_id)
    der_claim = parse_claim(tree[der_path], path=der_path)
    derived_v1 = der_claim.model_copy(
        update={
            "statement": der_claim.statement.model_copy(update={"role": "derivation"}),
            "backing": der_claim.backing.model_copy(
                update={
                    "input_claim_digests": (root_v1_digest,),
                    "reducer_digest": "sha256:" + "8" * 64,
                }
            ),
            "lifecycle": der_claim.lifecycle.model_copy(
                update={"predecessor_digest": claim_artifact_digest(der_claim).tagged}
            ),
        }
    )
    tree[der_path] = render_claim(derived_v1)
    _accept_historical_derivation_tree(instance, tree)

    # Revise upstream Claim so root_v1_digest is no longer in the live claims table at target!
    # This forces typed_state to invoke resolve_digest(root_v1_digest) via accepted_history_reader.
    _write(instance, _set(WI1, "title", "root-v2-superseding"))
    evicted_target = instance.accepted_coordinate()

    for idx in range(21):
        _write(instance, _set(WI1, "title", f"root-later-{idx}"))
    instance.evict_projection_pieces()
    assert evicted_target.git_oid not in _manifest_oids(instance)

    mgr = HistoricalProjectionCoordinator()
    instance.set_historical_projection_coordinator(mgr)
    cold_digest = _cold_logical_digest(instance, evicted_target, tmp_path / "cold-derived")
    with instance.bind_accepted_projection(evicted_target, allow_historical_build=True) as handle:
        assert handle.manifest.logical_digest == cold_digest
        pin_rows = handle.typed.connection.execute(
            "SELECT source_identity, edge_kind, ordinal, target_identity, target_digest, "
            "resolution_status "
            "FROM pins WHERE source_identity=? AND edge_kind='consumed_claim_input'",
            (f"Claim:{der_id}",),
        ).fetchall()
        assert [(r[0], r[1], r[2], r[3], r[4], r[5]) for r in pin_rows] == [
            (
                f"Claim:{der_id}",
                "consumed_claim_input",
                0,
                f"Claim:{root_id}",
                root_v1_digest,
                "resolved",
            )
        ]
    instance.clear_ephemeral_projections()


def test_concurrent_distinct_builds_cannot_double_spend_temp_byte_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two simultaneous distinct builds cannot both reserve the same max_temp_bytes budget."""
    instance, evicted_1, evicted_2, _ret = _build_evicted_world(
        tmp_path, subject_count=4, post_generations=21
    )
    proj_dir = _projections(instance)
    # Budget fits 1 build, NOT 2 concurrent builds.
    cap = 4 * 1024 * 1024
    mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(
            max_active_builds=2,
            max_temp_bytes=cap,
            max_single_build_bytes=cap,
            cache_max_bytes=0,
        )
    )
    instance.set_historical_projection_coordinator(mgr)

    entered = threading.Event()
    release = threading.Event()
    orig_assemble = ProjectionAssembler.assemble

    def _gated_assemble(self: ProjectionAssembler, req: Any, *args: Any, **kwargs: Any) -> Any:
        if req.git_oid == evicted_1.git_oid:
            entered.set()
            assert release.wait(timeout=10.0)
        return orig_assemble(self, req, *args, **kwargs)

    monkeypatch.setattr(ProjectionAssembler, "assemble", _gated_assemble)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(
            service_playbill_query,
            instance,
            request=QueryRequest(kind=KIND, select=("title",), at=evicted_1.git_oid),
        )
        assert entered.wait(timeout=10.0)
        assert mgr.stats().reserved_staging_bytes == cap
        # While Build 1 holds the atomic reservation, Build 2 cannot double-spend the budget.
        with pytest.raises(ReadRefusalError) as exc:
            with instance.bind_accepted_projection(evicted_2, allow_historical_build=True):
                pass
        assert exc.value.error_code == "cruxible.read.historical_build_temp_budget_exceeded"
        assert exc.value.context.get("single_build") is False
        assert exc.value.context.get("retryable") is True
        release.set()
        res1 = f1.result(timeout=15.0)
    assert [row["title"] for row in res1.rows if row["subject"] == WI1] == ["initial-title-0"]
    assert mgr.stats().peak_temp_bytes <= cap
    assert mgr.stats().total_temp_bytes == 0
    assert list(proj_dir.glob(f"{EPHEMERAL_DIR_PREFIX}*")) == []


def test_sub_page_budget_rejected_before_sqlite_and_publication_overhead_bounded(
    tmp_path: Path,
) -> None:
    """Budgets below minimum page+overhead reject before creating directories or SQLite."""
    instance, evicted_1, _evicted_2, _ret = _build_evicted_world(
        tmp_path, subject_count=3, post_generations=21
    )
    proj_dir = _projections(instance)

    for tiny in (1024, 4096, 32 * 1024):
        mgr = HistoricalProjectionCoordinator(
            budget=HistoricalProjectionBudget(
                max_single_build_bytes=tiny,
                max_temp_bytes=10 * 1024 * 1024,
            )
        )
        instance.set_historical_projection_coordinator(mgr)
        with pytest.raises(ReadRefusalError) as exc:
            with instance.bind_accepted_projection(evicted_1, allow_historical_build=True):
                pass
        assert exc.value.error_code == "cruxible.read.historical_build_temp_budget_exceeded"
        assert exc.value.context.get("single_build") is True
        assert mgr.stats().builds_started == 0
        assert list(proj_dir.glob(f"{EPHEMERAL_DIR_PREFIX}*")) == []


def test_memory_bound_accounts_for_working_set_and_long_history(tmp_path: Path) -> None:
    """Working-set amplification and long history length cannot bypass max_build_memory_bytes."""
    instance, evicted_1, _evicted_2, _ret = _build_evicted_world(
        tmp_path, subject_count=3, post_generations=21
    )
    proj_dir = _projections(instance)
    paths = instance._validated_paths(instance.root, instance.descriptor.storage)
    raw_tree_bytes = sum(
        int(e.size or 0) for e in instance._ledger.list_tree_with_sizes(evicted_1.git_oid)
    )
    assert raw_tree_bytes > 0

    # 1. Budget above raw_tree_bytes but below amplified working set -> refused pre-read!
    amplified_mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(max_build_memory_bytes=raw_tree_bytes + 512 * 1024)
    )
    with pytest.raises(ReadRefusalError) as amp_exc:
        amplified_mgr.bind_historical_projection(
            directory=proj_dir,
            coordinate=evicted_1,
            ledger=instance._ledger,
            bodies=ContentAddressedBodyStore(paths["cas"]),
            accepted_coordinates_by_sequence=instance._accepted_coordinates_by_sequence,
            history_generations=25,
        )
    assert amp_exc.value.error_code == "cruxible.read.historical_build_memory_budget_exceeded"
    assert list(proj_dir.glob(f"{EPHEMERAL_DIR_PREFIX}*")) == []

    # 2. Small target tree with long subsequent history (50,000 generations -> ~50 MiB overhead)
    #    refused cleanly even when amplified tree alone fits comfortably in 20 MiB!
    long_hist_mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(max_build_memory_bytes=20 * 1024 * 1024)
    )
    with pytest.raises(ReadRefusalError) as hist_exc:
        long_hist_mgr.bind_historical_projection(
            directory=proj_dir,
            coordinate=evicted_1,
            ledger=instance._ledger,
            bodies=ContentAddressedBodyStore(paths["cas"]),
            accepted_coordinates_by_sequence=instance._accepted_coordinates_by_sequence,
            history_generations=50_000,
        )
    assert hist_exc.value.error_code == "cruxible.read.historical_build_memory_budget_exceeded"
    assert list(proj_dir.glob(f"{EPHEMERAL_DIR_PREFIX}*")) == []


def test_abandoned_handle_releases_fds_and_holds_and_gc_does_not_deadlock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Abandoned cyclic handle frees MVCC pins/dirs without deadlocking under lock."""
    import errno as _errno

    from cruxible_core.indexes import mvcc as proj_mvcc

    instance, evicted_1, _evicted_2, _ret = _build_evicted_world(
        tmp_path, subject_count=3, post_generations=21
    )
    proj_dir = _projections(instance)

    trigger_gc = [False]

    def _gc_triggering_clock() -> float:
        if trigger_gc[0]:
            trigger_gc[0] = False
            gc.collect()
        return time.monotonic()

    mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(cache_max_bytes=0),
        clock=_gc_triggering_clock,
    )
    instance.set_historical_projection_coordinator(mgr)

    handle = instance.bind_accepted_projection(evicted_1, allow_historical_build=True)
    abandoned_dir = handle.manifest_path.parent
    pin_key = handle._mvcc_pin_key
    assert pin_key is not None
    mvcc_gen = pin_key[1]
    pin_fd = proj_mvcc._MVCC_PINS._fds[pin_key]
    assert proj_mvcc.mvcc_pin_count(abandoned_dir, mvcc_gen) == 1
    # Create a reference cycle so only cyclic gc.collect() collects the handle!
    cycle: list[Any] = [handle]
    setattr(handle, "_test_cycle", cycle)
    del handle, cycle

    # Trigger cyclic GC *inside* mgr.stats() while mgr._lock is held -> must not deadlock!
    trigger_gc[0] = True
    done = threading.Event()
    stats_box: list[Any] = []

    def _call_stats() -> None:
        stats_box.append(mgr.stats())
        done.set()

    t = threading.Thread(target=_call_stats, daemon=True)
    t.start()
    assert done.wait(timeout=5.0), "Deadlock detected when cyclic GC ran while holding lock!"
    t.join(timeout=2.0)

    # Pin FD, MVCC pin registry, and directory must all drain via the deferred reaper!
    reap_deadline = time.monotonic() + 5.0
    while (
        abandoned_dir.exists() or proj_mvcc.mvcc_pin_count(abandoned_dir, mvcc_gen) != 0
    ) and time.monotonic() < reap_deadline:
        time.sleep(0.01)
    with pytest.raises(OSError) as fd_exc:
        os.fstat(pin_fd)
    assert fd_exc.value.errno == _errno.EBADF
    assert proj_mvcc.mvcc_pin_count(abandoned_dir, mvcc_gen) == 0
    assert not abandoned_dir.exists()
    assert mgr.stats().total_temp_bytes == 0
    assert list(proj_dir.glob(f"{EPHEMERAL_DIR_PREFIX}*")) == []

    # Also verify failure inside attach_sources releases pins and coordinator entry.
    def _boom(*_args: Any, **_kwargs: Any) -> None:
        raise ProjectionIntegrityError("simulated attach_sources failure")

    monkeypatch.setattr(proj_sqlite.ProjectionHandle, "require_source_authentication", _boom)
    with pytest.raises(ProjectionIntegrityError, match="simulated attach_sources failure"):
        instance.bind_accepted_projection(evicted_1, allow_historical_build=True)
    assert mgr.stats().total_temp_bytes == 0
    assert list(proj_dir.glob(f"{EPHEMERAL_DIR_PREFIX}*")) == []


def test_shutdown_close_forbids_cache_repopulation_and_timer_reaps_idle_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In-flight builds finishing after close() never cache; real TTL timer auto-reaps idle."""
    instance, evicted_1, evicted_2, _ret = _build_evicted_world(
        tmp_path, subject_count=3, post_generations=21
    )
    proj_dir = _projections(instance)

    # 1. Two gated in-flight builds finishing after close() leave 0 cached snapshots.
    mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(max_active_builds=2, cache_ttl_seconds=30.0)
    )
    instance.set_historical_projection_coordinator(mgr)
    both_entered = threading.Barrier(3)
    release = threading.Event()
    orig_assemble = ProjectionAssembler.assemble

    def _gated(self: ProjectionAssembler, req: Any, *args: Any, **kwargs: Any) -> Any:
        both_entered.wait(timeout=10.0)
        assert release.wait(timeout=10.0)
        return orig_assemble(self, req, *args, **kwargs)

    monkeypatch.setattr(ProjectionAssembler, "assemble", _gated)
    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(
            service_playbill_query,
            instance,
            request=QueryRequest(kind=KIND, select=("title",), at=evicted_1.git_oid),
        )
        f2 = pool.submit(
            service_playbill_query,
            instance,
            request=QueryRequest(kind=KIND, select=("title",), at=evicted_2.git_oid),
        )
        both_entered.wait(timeout=10.0)
        mgr.close()
        release.set()
        f1.result(timeout=15.0)
        f2.result(timeout=15.0)

    assert mgr.stats().cached_snapshots == 0
    assert mgr.stats().total_temp_bytes == 0
    assert list(proj_dir.glob(f"{EPHEMERAL_DIR_PREFIX}*")) == []

    # 2. Real-clock automatic idle TTL expiry reaps directory without any further calls.
    monkeypatch.setattr(ProjectionAssembler, "assemble", orig_assemble)
    auto_mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(cache_ttl_seconds=0.15)
    )
    instance.set_historical_projection_coordinator(auto_mgr)
    with instance.bind_accepted_projection(evicted_1, allow_historical_build=True) as h:
        auto_dir = h.manifest_path.parent
    assert auto_dir.exists()
    deadline = time.monotonic() + 3.0
    # The timer releases the byte charge under lock after removing the directory.
    while (auto_dir.exists() or auto_mgr.stats().total_temp_bytes) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not auto_dir.exists()
    assert auto_mgr.stats().total_temp_bytes == 0
    auto_mgr.close()


def test_interrupted_waiter_and_midflight_cancel_do_not_strand_pending_waiters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An exception from Condition.wait() or mid-flight cancel never strands pending_waiters."""
    instance, evicted_1, _evicted_2, _ret = _build_evicted_world(
        tmp_path, subject_count=3, post_generations=21
    )
    proj_dir = _projections(instance)
    paths = instance._validated_paths(instance.root, instance.descriptor.storage)
    mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(cache_max_bytes=0, wait_timeout_seconds=10.0)
    )
    instance.set_historical_projection_coordinator(mgr)

    entered = threading.Event()
    release = threading.Event()
    orig_assemble = ProjectionAssembler.assemble

    def _gated(self: ProjectionAssembler, req: Any, *args: Any, **kwargs: Any) -> Any:
        entered.set()
        assert release.wait(timeout=10.0)
        return orig_assemble(self, req, *args, **kwargs)

    monkeypatch.setattr(ProjectionAssembler, "assemble", _gated)

    cancel_w2 = threading.Event()

    def _run_builder() -> Path:
        with mgr.bind_historical_projection(
            directory=proj_dir,
            coordinate=evicted_1,
            ledger=instance._ledger,
            bodies=ContentAddressedBodyStore(paths["cas"]),
            accepted_coordinates_by_sequence=instance._accepted_coordinates_by_sequence,
            history_reader_factory=lambda at_c: instance.accepted_history_reader(at=at_c),
        ) as h:
            return h.manifest_path.parent

    def _run_cancelled_waiter() -> None:
        mgr.bind_historical_projection(
            directory=proj_dir,
            coordinate=evicted_1,
            ledger=instance._ledger,
            bodies=ContentAddressedBodyStore(paths["cas"]),
            accepted_coordinates_by_sequence=instance._accepted_coordinates_by_sequence,
            cancel_event=cancel_w2,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        fb = pool.submit(_run_builder)
        assert entered.wait(timeout=10.0)
        fw = pool.submit(_run_cancelled_waiter)
        deadline = time.monotonic() + 5.0
        while mgr.stats().active_waiters < 1 and time.monotonic() < deadline:
            time.sleep(0.01)
        cancel_w2.set()
        with pytest.raises(ReadRefusalError) as c_exc:
            fw.result(timeout=5.0)
        assert c_exc.value.error_code == "cruxible.read.historical_build_wait_timeout"
        release.set()
        built_dir = fb.result(timeout=15.0)

    assert not built_dir.exists()
    assert mgr.stats().active_waiters == 0
    assert mgr.stats().total_temp_bytes == 0
    assert list(proj_dir.glob(f"{EPHEMERAL_DIR_PREFIX}*")) == []

    # Now simulate Condition.wait() raising an exception AFTER the builder already published
    # entry with pending_waiters=1, verifying the finally block releases pending_waiters.
    entered.clear()
    release.clear()
    injected_error = RuntimeError("simulated waiter interruption")

    class _InterruptingCondition:
        def __init__(self, inner: threading.Condition) -> None:
            self._inner = inner

        def wait(self, timeout: float | None = None) -> bool:
            self._inner.wait(timeout=timeout)
            raise injected_error

        def notify_all(self) -> None:
            self._inner.notify_all()

    orig_cond = threading.Condition

    def _patched_cond(lock: Any = None) -> Any:
        return _InterruptingCondition(orig_cond(lock))

    with ThreadPoolExecutor(max_workers=2) as pool:
        fb2 = pool.submit(_run_builder)
        assert entered.wait(timeout=10.0)
        # Swap condition on the active in-flight build so the joining waiter raises on wakeup.
        with mgr._lock:
            inflight_obj = next(iter(mgr._inflight.values()))
            inflight_obj.condition = _patched_cond(mgr._lock)
        fw2 = pool.submit(
            mgr.bind_historical_projection,
            directory=proj_dir,
            coordinate=evicted_1,
            ledger=instance._ledger,
            bodies=ContentAddressedBodyStore(paths["cas"]),
            accepted_coordinates_by_sequence=instance._accepted_coordinates_by_sequence,
        )
        deadline = time.monotonic() + 5.0
        while mgr.stats().active_waiters < 1 and time.monotonic() < deadline:
            time.sleep(0.01)
        release.set()
        built_dir_2 = fb2.result(timeout=15.0)
        with pytest.raises(RuntimeError, match="simulated waiter interruption"):
            fw2.result(timeout=5.0)

    assert not built_dir_2.exists()
    assert mgr.stats().active_waiters == 0
    assert mgr.stats().total_temp_bytes == 0
    assert list(proj_dir.glob(f"{EPHEMERAL_DIR_PREFIX}*")) == []


def test_delayed_or_evicted_cursor_pagination_rebuilds_cleanly_with_exact_parity(
    tmp_path: Path,
) -> None:
    """If cache evicts between cursor pages, subsequent pages rebuild cleanly with exact parity."""
    instance, evicted_1, evicted_2, _ret = _build_evicted_world(
        tmp_path, subject_count=8, post_generations=21
    )
    mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(cache_max_entries=1, cache_ttl_seconds=30.0)
    )
    instance.set_historical_projection_coordinator(mgr)

    # Uninterrupted reference pagination.
    expected_ids: list[str] = []
    cur: str | None = None
    while True:
        page = service_playbill_query(
            instance, request=QueryRequest(kind=KIND, at=evicted_1.git_oid, limit=3, cursor=cur)
        )
        expected_ids.extend(str(r["subject"]) for r in page.rows)
        if not page.truncated or page.next_cursor is None:
            break
        cur = page.next_cursor
    assert mgr.stats().builds_started == 1

    # Interleaved eviction between pages: page 1 -> read evicted_2 (evicts evicted_1) -> page 2+.
    mgr.clear()
    got_ids: list[str] = []
    cur = None
    page_num = 0
    while True:
        page = service_playbill_query(
            instance, request=QueryRequest(kind=KIND, at=evicted_1.git_oid, limit=3, cursor=cur)
        )
        got_ids.extend(str(r["subject"]) for r in page.rows)
        page_num += 1
        if page_num == 1:
            # Force LRU eviction of evicted_1 before page 2.
            with instance.bind_accepted_projection(evicted_2, allow_historical_build=True):
                pass
        if not page.truncated or page.next_cursor is None:
            break
        cur = page.next_cursor

    assert got_ids == expected_ids
    mgr.clear()
    assert list(_projections(instance).glob(f"{EPHEMERAL_DIR_PREFIX}*")) == []


def test_sqlite_full_survives_secondary_savepoint_errors() -> None:
    import sqlite3

    from cruxible_core.runtime.historical_projections import _is_sqlite_full

    # SQLite automatically rolls back the entire transaction on SQLITE_FULL.
    # A later rollback to the now missing savepoint masks the original error.
    db = sqlite3.connect(":memory:")
    try:
        db.execute("CREATE TABLE records (payload BLOB)")
        db.execute("PRAGMA max_page_count=2")
        db.execute("SAVEPOINT populate_citations")
        with pytest.raises(sqlite3.Error, match="no such savepoint") as failure:
            try:
                db.execute("INSERT INTO records VALUES (zeroblob(1048576))")
            except sqlite3.Error:
                db.execute("ROLLBACK TO populate_citations")
        assert _is_sqlite_full(failure.value)
        unrelated = sqlite3.OperationalError("database is locked")
        unrelated.__context__ = unrelated
        assert not _is_sqlite_full(unrelated)
    finally:
        db.close()


def test_unreadable_historical_directory_is_not_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cruxible_core.runtime import historical_projections as hp

    def deny(path: Path) -> None:
        raise PermissionError("unreadable")

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", deny)
        with pytest.raises(PermissionError, match="unreadable"):
            hp._directory_size(tmp_path)
    assert hp._directory_size(tmp_path / "vanished") == 0


def test_eviction_plans_minimal_reclaim_and_charges_until_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cruxible_core.runtime import historical_projections as hp

    mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(max_temp_bytes=300), clock=lambda: 0.0
    )
    for i in range(3):
        path = tmp_path / str(i)
        path.mkdir()
        (path / "piece").write_bytes(bytes(100))
        key = hp.HistoricalSnapshotKey("i", str(tmp_path), "repo", "sha1", str(i), "s", "g", "c", 1)
        entry = hp._SnapshotEntry(key, path, path / "manifest", None, 100, 0, 0, 0.0, 0.0)
        mgr._ready[key] = entry
        mgr._entries[id(entry)] = entry
        mgr._live_dirs.add(path)
    pending: list[tuple[Path, int | None, int]] = []
    with mgr._lock:
        mgr._evict_cache_for_bytes_locked(90, pending)
        # A second pass within the same plan must account for scheduled work.
        mgr._evict_cache_for_bytes_locked(100, pending)
    assert pending == [(tmp_path / "0", None, 100)]
    assert mgr.stats().total_temp_bytes == 300

    with monkeypatch.context() as patch:
        patch.setattr(hp.shutil, "rmtree", lambda *args, **kwargs: None)
        mgr._perform_cleanups(pending)
        assert mgr.stats().total_temp_bytes == 300
        assert mgr._deleting_bytes == 100
    mgr.sweep_expired()
    assert not (tmp_path / "0").exists()
    assert mgr._deleting_bytes == 0
    assert mgr.stats().total_temp_bytes == 200
    mgr.clear()
    assert mgr.stats().total_temp_bytes == 0


def test_cyclic_gc_finalizer_never_deadlocks_under_held_locks_and_drains_without_requests(
    tmp_path: Path,
) -> None:
    """GC finalization takes zero locks under held locks and drains abandoned handles."""
    import errno as _errno

    from cruxible_core.derived import memo as derived_memo
    from cruxible_core.indexes import mvcc as proj_mvcc

    instance, evicted_1, _evicted_2, retained_coord = _build_evicted_world(
        tmp_path, subject_count=3, post_generations=21
    )
    proj_dir = _projections(instance)
    mgr = HistoricalProjectionCoordinator(budget=HistoricalProjectionBudget(cache_max_bytes=0))
    instance.set_historical_projection_coordinator(mgr)

    def _run_gc_while_holding(lock: threading.Lock, label: str) -> None:
        done = threading.Event()
        err: list[BaseException] = []

        def _worker() -> None:
            try:
                with lock:
                    gc.collect()
            except BaseException as exc:
                err.append(exc)
            finally:
                done.set()

        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        assert done.wait(timeout=5.0), f"Deadlock during cyclic GC while holding {label}!"
        t.join(timeout=2.0)
        if err:
            raise err[0]

    def _wait_until(predicate: Any, label: str, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        while not predicate() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert predicate(), f"Timed out waiting for deferred drain: {label}"

    # 1. Exact R2 reproducer: _MEMO_LOCK held while coordinator lock is available, plus
    #    _MVCC_PINS._lock, _KNOWN_STAMPS_LOCK, and _TRUSTED_STAMPS_LOCK. Verify autonomous
    #    drain with ZERO further calls.
    for lock, label in (
        (derived_memo._MEMO_LOCK, "_MEMO_LOCK"),
        (proj_mvcc._MVCC_PINS._lock, "_MVCC_PINS._lock"),
        (proj_mvcc._KNOWN_STAMPS_LOCK, "_KNOWN_STAMPS_LOCK"),
        (proj_sqlite._TRUSTED_STAMPS_LOCK, "_TRUSTED_STAMPS_LOCK"),
    ):
        handle = instance.bind_accepted_projection(evicted_1, allow_historical_build=True)
        abandoned_dir = handle.manifest_path.parent
        pin_key = handle._mvcc_pin_key
        assert pin_key is not None
        mvcc_gen = pin_key[1]
        pin_fd = proj_mvcc._MVCC_PINS._fds[pin_key]
        cycle: list[Any] = [handle]
        setattr(handle, "_test_cycle", cycle)
        del handle, cycle

        _run_gc_while_holding(lock, label)

        # Do NOT call any coordinator method before checking autonomous drain.
        _wait_until(lambda d=abandoned_dir: not d.exists(), f"{label}: ephemeral dir removal")
        _wait_until(
            lambda d=abandoned_dir, g=mvcc_gen: proj_mvcc.mvcc_pin_count(d, g) == 0,
            f"{label}: _MVCC_PINS release",
        )
        with pytest.raises(OSError) as fd_exc:
            os.fstat(pin_fd)
        assert fd_exc.value.errno == _errno.EBADF
        # The reaper removes the directory before publishing the accounting
        # change under the coordinator lock. stats() is a read-only snapshot.
        _wait_until(lambda: mgr.stats().total_temp_bytes == 0, f"{label}: accounting drain")
        assert not any(
            isinstance(k[0], str) and str(abandoned_dir) in k[0]
            for k in list(proj_mvcc._VERIFIED_MVCC_GENS.keys())
        )
        assert proj_mvcc._dir_key(abandoned_dir) not in proj_mvcc._KNOWN_STAMPS

    # 2. Abandoned cyclic retained MVCC handle under _MVCC_PINS._lock must not deadlock and must
    #    release its MVCC pin autonomously with no further requests.
    mvcc_handle = instance.bind_accepted_projection(retained_coord)
    pin_key = mvcc_handle._mvcc_pin_key
    assert pin_key is not None
    mvcc_gen = pin_key[1]
    assert proj_mvcc.mvcc_pin_count(proj_dir, mvcc_gen) >= 1
    mvcc_cycle: list[Any] = [mvcc_handle]
    setattr(mvcc_handle, "_test_cycle", mvcc_cycle)
    del mvcc_handle, mvcc_cycle

    _run_gc_while_holding(proj_mvcc._MVCC_PINS._lock, "_MVCC_PINS._lock")
    _wait_until(
        lambda: proj_mvcc.mvcc_pin_count(proj_dir, mvcc_gen) == 0,
        "_MVCC_PINS release",
    )

    # 3. Explicit close() stays synchronous and deterministic (no polling needed).
    explicit_handle = instance.bind_accepted_projection(evicted_1, allow_historical_build=True)
    explicit_dir = explicit_handle.manifest_path.parent
    exp_pin_key = explicit_handle._mvcc_pin_key
    assert exp_pin_key is not None
    exp_pin_fd = proj_mvcc._MVCC_PINS._fds[exp_pin_key]
    assert explicit_dir.exists()
    explicit_handle.close()
    assert not explicit_dir.exists()
    with pytest.raises(OSError) as fd_exc:
        os.fstat(exp_pin_fd)
    assert fd_exc.value.errno == _errno.EBADF
    assert proj_mvcc.mvcc_pin_count(explicit_dir, exp_pin_key[1]) == 0
    assert mgr.stats().total_temp_bytes == 0


def test_oversized_cas_promotion_output_refused_before_read_and_matches_oracle_within_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Small Git tree pointing to large CAS promotion output refuses before read/parse."""
    from cruxible_client.contracts.artifacts import ArtifactIdentity, ArtifactPin
    from cruxible_client.contracts.canonical import canonical_bytes
    from cruxible_core.exhaust import (
        PROCEDURE_EXHAUST_JOURNAL_FAMILY,
        ExhaustPromotionV1,
        ExhaustReceiptSetManifestV1,
        JournalStreamIdentityV1,
        LocalJournalBackend,
        ProcedureExhaustWriter,
        exhaust_promotion_path,
        exhaust_receipt_set_manifest_digest,
        render_exhaust_promotion,
    )
    from cruxible_core.service.procedures.procedures import (
        ExhaustReducerRegistry,
        LocalExhaustPromotionVerifier,
    )
    from tests.core_support._support import initialize_local
    from tests.support.procedures import procedure_members
    from tests.support.queries import subject_query_members
    from tests.test_indexes.test_resolution_contracts import (
        NOW,
        _accept_tree,
        _accepted,
        _actor,
        _digest,
    )

    payload_text = "p" * 260_000

    class _LargeOutputReducer:
        reducer_digest = _digest("large-promo-reducer")

        def reduce(self, records: Any) -> dict[str, Any]:
            return {
                "event_count": len(records),
                "events": [item.event_kind for item in records],
                "payload": payload_text,
            }

    from cruxible_client.contracts.procedures.artifacts import (
        AcceptedProcedure,
        procedure_artifact_digest,
    )
    from cruxible_core.procedures.reference_binding import authored_procedure

    instance, owner = initialize_local(tmp_path)
    instance.retention = RetentionSettings(generations=2)
    base_procedure = authored_procedure(_accepted())
    accepted_procedure = AcceptedProcedure(
        path="procedures/measured-procedure.json",
        procedure=base_procedure,
        artifact_digest=procedure_artifact_digest(base_procedure).tagged,
    )
    _accept_tree(
        instance,
        owner,
        {
            **instance.tree_at(instance.accepted_coordinate().git_oid),
            **procedure_members(base_procedure),
            **subject_query_members(
                "state", "measure-arm-health", "measure-node-health", "measure-unit-health"
            ),
        },
        timestamp="2026-08-17T15:00:00.000000Z",
        proposal_name="promotion-procedure",
    )

    journal_root = tmp_path / "promotion-journal"
    journal_root.mkdir()
    journal = LocalJournalBackend(journal_root)
    bodies = instance.body_store()
    stream = JournalStreamIdentityV1(
        instance_id=instance.descriptor.instance_id,
        journal_family=PROCEDURE_EXHAUST_JOURNAL_FAMILY,
        stream_id="procedures",
    )
    journal.activate_writer(
        stream,
        "runs",
        fencing_token="writer",
        expected_head=journal.read_head(stream, "runs"),
    )
    writer = ProcedureExhaustWriter(journal=journal, bodies=bodies, fencing_token="writer")
    coord_now = AcceptedCoordinate.from_internal(instance.accepted_coordinate())
    for index in range(2):
        writer.append(
            stream=stream,
            partition_id="runs",
            event_kind="node_fired",
            accepted_coordinate=coord_now,
            procedure_artifact_digest=accepted_procedure.artifact_digest,
            definition_digest=accepted_procedure.procedure.definition_digest,
            actor_context=_actor(),
            recorded_at=NOW,
            payload={"node_id": f"node-{index}", "verdict": "succeeded"},
            run_id="run-big",
            admission_binding_digest=_digest("admission"),
        )
    records = journal.all_records(stream, "runs")
    manifest = ExhaustReceiptSetManifestV1(
        stream_id=stream.stream_id,
        partition_id="runs",
        first_sequence=1,
        last_sequence=2,
        record_digests=tuple(item.record_digest for item in records),
        payload_digests=tuple(item.record.payload_digest for item in records),
    )
    reducer = _LargeOutputReducer()
    output = {
        "event_count": len(records),
        "events": [item.record.event_kind for item in records],
        "payload": payload_text,
    }
    output_bytes = canonical_bytes(output)
    assert len(output_bytes) > 250_000
    output_digest = bodies.store(output_bytes).digest
    manifest_digest = exhaust_receipt_set_manifest_digest(manifest)
    bodies.store(canonical_bytes(manifest.model_dump(mode="json")))
    pins = tuple(
        sorted(
            (
                ArtifactPin(
                    role="procedure",
                    target=ArtifactIdentity(
                        kind="Procedure", name=accepted_procedure.procedure.identity.name
                    ),
                    artifact_digest=accepted_procedure.artifact_digest,
                ),
                ArtifactPin(
                    role="reducer",
                    target=ArtifactIdentity(kind="ExhaustReducer", name="large-output"),
                    artifact_digest=reducer.reducer_digest,
                ),
                ArtifactPin(
                    role="receipt-set-manifest",
                    target=ArtifactIdentity(kind="ReceiptSetManifest", name="run-big"),
                    artifact_digest=manifest_digest,
                ),
            ),
            key=lambda pin: (
                pin.role.encode(),
                pin.target.qualified.encode(),
                pin.artifact_digest.encode(),
            ),
        )
    )
    promotion = ExhaustPromotionV1(
        identity=ArtifactIdentity(kind="ExhaustPromotion", name="run-big"),
        stream_id=stream.stream_id,
        partition_id="runs",
        first_sequence=1,
        last_sequence=2,
        chain_head_digest=records[-1].record_digest,
        receipt_set_manifest_digest=manifest_digest,
        reducer_digest=reducer.reducer_digest,
        output_digest=output_digest,
        bound_generation_digests=(coord_now.generation_root,),
        pins=pins,
    )
    verifier = LocalExhaustPromotionVerifier(
        instance_id=instance.descriptor.instance_id,
        journal=journal,
        bodies=bodies,
        reducers=ExhaustReducerRegistry({reducer.reducer_digest: reducer}),
    )
    instance = PlaybillInstance.open(
        instance.root,
        trust_root=instance.trust_root,
        promotion_verifier=verifier,
    )
    instance.retention = RetentionSettings(generations=2)
    _accept_tree(
        instance,
        owner,
        {
            **instance.tree_at(instance.accepted_coordinate().git_oid),
            exhaust_promotion_path(promotion.identity.name): render_exhaust_promotion(promotion),
        },
        timestamp="2026-08-17T16:00:00.000000Z",
        proposal_name="run-big-promotion",
    )
    evicted_promo = instance.accepted_coordinate()

    # Advance past retention so evicted_promo is evicted from MVCC storage.
    for step in range(4):
        _accept_tree(
            instance,
            owner,
            {
                **instance.tree_at(instance.accepted_coordinate().git_oid),
                **subject_query_members(f"advance-query-{step}"),
            },
            timestamp=f"2026-08-17T17:0{step}:00.000000Z",
            proposal_name=f"advance-{step}",
        )
    instance.evict_projection_pieces()
    assert evicted_promo.git_oid not in _manifest_oids(instance)
    proj_dir = _projections(instance)
    stamps_before = len(proj_sqlite._TRUSTED_STAMPS)

    read_digests: list[str] = []
    orig_read = ContentAddressedBodyStore.read

    def _spy_read(self: ContentAddressedBodyStore, digest: str, *, access: Any) -> bytes:
        read_digests.append(digest)
        return orig_read(self, digest, access=access)

    monkeypatch.setattr(ContentAddressedBodyStore, "read", _spy_read)

    # 1. Explicit per-input bound refuses BEFORE reading/parsing promotion output.
    per_input_mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(
            max_promotion_output_bytes=64 * 1024,
            cache_max_bytes=0,
        )
    )
    instance.set_historical_projection_coordinator(per_input_mgr)
    with pytest.raises(ReadRefusalError) as input_exc:
        instance.bind_accepted_projection(evicted_promo, allow_historical_build=True)
    assert input_exc.value.error_code == "cruxible.read.historical_build_memory_budget_exceeded"
    assert input_exc.value.http_status == 503
    assert input_exc.value.context.get("limit_kind") == "max_promotion_output_bytes"
    assert input_exc.value.context.get("retryable") is False
    assert output_digest not in read_digests
    assert per_input_mgr.stats().builds_refused_memory_budget == 1
    assert per_input_mgr.stats().total_temp_bytes == 0
    assert list(proj_dir.glob(f"{EPHEMERAL_DIR_PREFIX}*")) == []
    assert len(proj_sqlite._TRUSTED_STAMPS) == stamps_before

    # 2. Cumulative working-set memory bound also refuses BEFORE reading/parsing even
    #    when per-input max_promotion_output_bytes allows the 260 KiB payload.
    from cruxible_core.runtime import historical_projections as hp

    read_digests.clear()
    tree_bytes = sum(
        int(e.size or 0) for e in instance._ledger.list_tree_with_sizes(evicted_promo.git_oid)
    )
    assert tree_bytes < len(output_bytes)  # Git tree is smaller than the external CAS body
    gen_count = len(instance._accepted_coordinates_by_sequence())
    tree_only_est = hp.estimate_build_memory_bytes(
        tree_bytes=tree_bytes, history_generations=gen_count
    )
    with_promo_est = hp.estimate_build_memory_bytes(
        tree_bytes=tree_bytes,
        history_generations=gen_count,
        promotion_output_bytes=len(output_bytes),
    )
    assert with_promo_est > tree_only_est + 2 * 1024 * 1024
    tight_mem_mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(
            max_build_memory_bytes=(tree_only_est + with_promo_est) // 2,
            max_promotion_output_bytes=16 * 1024 * 1024,
            cache_max_bytes=0,
        )
    )
    instance.set_historical_projection_coordinator(tight_mem_mgr)
    with pytest.raises(ReadRefusalError) as mem_exc:
        instance.bind_accepted_projection(evicted_promo, allow_historical_build=True)
    assert mem_exc.value.error_code == "cruxible.read.historical_build_memory_budget_exceeded"
    assert mem_exc.value.context.get("limit_kind") == "max_build_memory_bytes"
    assert output_digest not in read_digests
    assert tight_mem_mgr.stats().builds_refused_memory_budget == 1
    assert tight_mem_mgr.stats().total_temp_bytes == 0
    assert list(proj_dir.glob(f"{EPHEMERAL_DIR_PREFIX}*")) == []

    # 3. Within budget: reconstructs cleanly, matches cold oracle, and distinguishes
    #    estimated working memory from measured process RSS in diagnostics.
    read_digests.clear()
    ok_mgr = HistoricalProjectionCoordinator(budget=HistoricalProjectionBudget(cache_max_bytes=0))
    instance.set_historical_projection_coordinator(ok_mgr)
    cold_digest = _cold_logical_digest(instance, evicted_promo, tmp_path / "cold-promo")
    read_digests.clear()
    with instance.bind_accepted_projection(evicted_promo, allow_historical_build=True) as handle:
        assert read_digests.count(output_digest) == 1
        assert handle.manifest.logical_digest == cold_digest
        facts = handle.typed.facts(
            "cruxible.procedure.track_record",
            identity=accepted_procedure.procedure.identity.qualified,
        )
        assert len(facts) == 1
        assert facts[0].value["output"] == output
    stats = ok_mgr.stats()
    assert stats.peak_promotion_output_bytes >= len(output_bytes)
    assert stats.peak_estimated_memory_bytes > stats.peak_estimated_sqlite_memory_bytes > 0
    built_event = next(e for e in stats.recent_events if e.outcome == "built")
    assert built_event.promotion_output_bytes == len(output_bytes)
    assert built_event.estimated_memory_bytes > built_event.estimated_sqlite_memory_bytes > 0
    # Estimated working memory and OS measured process RSS are tracked separately.
    assert built_event.measured_process_rss_bytes == stats.last_measured_process_rss_bytes
    assert built_event.measured_process_rss_bytes is None or (
        built_event.measured_process_rss_bytes > 0
    )
    assert list(proj_dir.glob(f"{EPHEMERAL_DIR_PREFIX}*")) == []


def test_many_distinct_citation_envelopes_bounded_without_duplicate_reads_and_match_oracle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bound per-envelope and cumulative retained citations; avoid duplicate CAS reads."""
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
    contract = foreign_source_capture_contract(SOURCE)
    accept_tree(
        instance,
        {capture_contract_path(contract.identity.name): render_capture_contract(contract)},
        name="workspace-citations-contract",
    )

    # Create 16 distinct small Capture envelopes cited by 16 Claims in one generation.
    changes = []
    for idx in range(16):
        heading = f"Section-{idx}"
        body = f"# {heading}\nEvidence payload {idx} {'a' * 120}\n".encode()
        changes.append(
            SetChange(
                subject=f"{KIND}/wi-cit-{idx}",
                field="title",
                value=f"cited-{idx}",
                evidence=SectionEvidence(
                    file=SOURCE,
                    section=(heading,),
                    observation=observed(body, (heading,)),
                ),
            )
        )
    res_write = service_playbill_write(
        instance,
        request=WriteRequest(because="16 distinct cited sections", changes=tuple(changes)),
        caller=caller(),
    )
    assert res_write.status == "accepted", res_write
    evicted_cited = instance.accepted_coordinate()

    for idx in range(5):
        _write(instance, _set(WI1, "title", f"later-cit-{idx}"))
    instance.evict_projection_pieces()
    assert evicted_cited.git_oid not in _manifest_oids(instance)
    proj_dir = _projections(instance)
    stamps_before = len(proj_sqlite._TRUSTED_STAMPS)

    read_counts: dict[str, int] = {}
    orig_read = ContentAddressedBodyStore.read

    def _counting_read(self: ContentAddressedBodyStore, digest: str, *, access: Any) -> bytes:
        read_counts[digest] = read_counts.get(digest, 0) + 1
        return orig_read(self, digest, access=access)

    monkeypatch.setattr(ContentAddressedBodyStore, "read", _counting_read)

    # 1. Single oversized Capture envelope refused BEFORE reading/parsing.
    single_env_mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(
            max_citation_envelope_bytes=128,
            cache_max_bytes=0,
        )
    )
    instance.set_historical_projection_coordinator(single_env_mgr)
    with pytest.raises(ReadRefusalError) as env_exc:
        instance.bind_accepted_projection(evicted_cited, allow_historical_build=True)
    assert env_exc.value.error_code == "cruxible.read.historical_build_memory_budget_exceeded"
    assert env_exc.value.context.get("limit_kind") == "max_citation_envelope_bytes"
    assert read_counts == {}
    assert single_env_mgr.stats().builds_refused_memory_budget == 1
    assert single_env_mgr.stats().total_temp_bytes == 0
    assert list(proj_dir.glob(f"{EPHEMERAL_DIR_PREFIX}*")) == []
    assert len(proj_sqlite._TRUSTED_STAMPS) == stamps_before

    # 2. Individually small Capture envelopes accumulating past max_retained_citation_bytes
    #    refuse cleanly before scanning all 16 envelopes, with full cleanup.
    read_counts.clear()
    retained_cap_mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(
            max_citation_envelope_bytes=4 * 1024 * 1024,
            max_retained_citation_bytes=12 * 1024,
            cache_max_bytes=0,
        )
    )
    instance.set_historical_projection_coordinator(retained_cap_mgr)
    with pytest.raises(ReadRefusalError) as ret_exc:
        instance.bind_accepted_projection(evicted_cited, allow_historical_build=True)
    assert ret_exc.value.error_code == "cruxible.read.historical_build_memory_budget_exceeded"
    assert ret_exc.value.context.get("limit_kind") == "max_retained_citation_bytes"
    assert 0 < len(read_counts) < 16
    assert retained_cap_mgr.stats().builds_refused_memory_budget == 1
    assert retained_cap_mgr.stats().total_temp_bytes == 0
    assert list(proj_dir.glob(f"{EPHEMERAL_DIR_PREFIX}*")) == []
    assert len(proj_sqlite._TRUSTED_STAMPS) == stamps_before

    # 3. Within budget: exact parity with cold oracle AND every Capture envelope is read
    #    at most once across populate_citations + refresh_backlinks (zero duplicate reads).
    read_counts.clear()
    ok_mgr = HistoricalProjectionCoordinator(budget=HistoricalProjectionBudget(cache_max_bytes=0))
    instance.set_historical_projection_coordinator(ok_mgr)
    with instance.bind_accepted_projection(evicted_cited, allow_historical_build=True) as handle:
        ephemeral_digest = handle.manifest.logical_digest
        backlink_count = handle.typed.connection.execute(
            "SELECT COUNT(*) FROM backlinks WHERE relation='cites'"
        ).fetchone()[0]
    assert backlink_count == 16
    assert len(read_counts) >= 16
    assert all(count == 1 for count in read_counts.values()), f"duplicate CAS reads: {read_counts}"
    stats = ok_mgr.stats()
    assert stats.peak_retained_citation_bytes >= 16 * 2048
    assert list(proj_dir.glob(f"{EPHEMERAL_DIR_PREFIX}*")) == []

    monkeypatch.setattr(ContentAddressedBodyStore, "read", orig_read)
    cold_digest = _cold_logical_digest(instance, evicted_cited, tmp_path / "cold-cited")
    assert ephemeral_digest == cold_digest


def test_sqlite_memory_journal_and_temp_work_included_in_admission_and_midbuild_estimates(
    tmp_path: Path,
) -> None:
    """SQLite in-memory journal/temp/cache estimates gate admission and mid-build DB growth."""
    from cruxible_core.runtime import historical_projections as hp

    instance, evicted_1, _evicted_2, _ret = _build_evicted_world(
        tmp_path, subject_count=6, post_generations=21
    )
    proj_dir = _projections(instance)
    paths = instance._validated_paths(instance.root, instance.descriptor.storage)
    raw_tree_bytes = sum(
        int(e.size or 0) for e in instance._ledger.list_tree_with_sizes(evicted_1.git_oid)
    )
    gen_count = len(instance._accepted_coordinates_by_sequence())
    non_sqlite_est = (
        hp._BASE_BUILD_MEMORY_BYTES
        + raw_tree_bytes * hp._TREE_MEMORY_AMPLIFICATION
        + gen_count * hp._PER_GENERATION_MEMORY_BYTES
    )
    admission_est = hp.estimate_build_memory_bytes(
        tree_bytes=raw_tree_bytes, history_generations=gen_count
    )
    sqlite_est = hp.estimate_sqlite_memory_bytes(tree_bytes=raw_tree_bytes)
    assert admission_est == non_sqlite_est + sqlite_est
    assert sqlite_est >= 3 * 1024 * 1024

    # 1. Budget above non-SQLite working set (base + amplified tree + history) but below
    #    admission estimate including SQLite memory journal/temp/cache -> refused pre-read!
    sqlite_admit_mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(
            max_build_memory_bytes=non_sqlite_est + 512 * 1024,
            cache_max_bytes=0,
        )
    )
    with pytest.raises(ReadRefusalError) as admit_exc:
        sqlite_admit_mgr.bind_historical_projection(
            directory=proj_dir,
            coordinate=evicted_1,
            ledger=instance._ledger,
            bodies=ContentAddressedBodyStore(paths["cas"]),
            accepted_coordinates_by_sequence=instance._accepted_coordinates_by_sequence,
            history_generations=gen_count,
        )
    assert admit_exc.value.error_code == "cruxible.read.historical_build_memory_budget_exceeded"
    assert "sqlite" in str(admit_exc.value).lower()
    assert sqlite_admit_mgr.stats().builds_refused_memory_budget == 1
    assert sqlite_admit_mgr.stats().peak_estimated_sqlite_memory_bytes == sqlite_est
    assert list(proj_dir.glob(f"{EPHEMERAL_DIR_PREFIX}*")) == []

    # 2. Measure the actual SQLite piece size and verify mid-build SQLite DB/temp/journal
    #    growth refuses cleanly when admission passes but actual DB size pushes the
    #    SQLite working-set estimate above max_build_memory_bytes.
    probe_mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(cache_max_bytes=0)
    )
    instance.set_historical_projection_coordinator(probe_mgr)
    with instance.bind_accepted_projection(evicted_1, allow_historical_build=True) as handle:
        actual_piece_bytes = handle.piece_paths[0].stat().st_size
    probe_stats = probe_mgr.stats()
    # Compute the working-set estimate right before SQLite's actual DB pages push
    # SQLite memory journal/temp accounting past the budget (accounting for any
    # seed citations already present at evicted_1).
    pre_db_est = (
        hp.estimate_build_memory_bytes(
            tree_bytes=raw_tree_bytes,
            history_generations=gen_count,
            retained_citation_bytes=probe_stats.peak_retained_citation_bytes,
        )
        + 64 * 1024
    )
    full_db_est = hp.estimate_build_memory_bytes(
        tree_bytes=raw_tree_bytes,
        history_generations=gen_count,
        retained_citation_bytes=probe_stats.peak_retained_citation_bytes,
        sqlite_db_bytes=actual_piece_bytes,
    )
    assert full_db_est > pre_db_est

    mid_budget = (pre_db_est + full_db_est) // 2
    mid_mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(
            max_build_memory_bytes=mid_budget,
            cache_max_bytes=0,
        )
    )
    with pytest.raises(ReadRefusalError) as mid_exc:
        mid_mgr.bind_historical_projection(
            directory=proj_dir,
            coordinate=evicted_1,
            ledger=instance._ledger,
            bodies=ContentAddressedBodyStore(paths["cas"]),
            accepted_coordinates_by_sequence=instance._accepted_coordinates_by_sequence,
            history_generations=gen_count,
        )
    assert mid_exc.value.error_code == "cruxible.read.historical_build_memory_budget_exceeded"
    assert "sqlite" in str(mid_exc.value).lower()
    assert mid_mgr.stats().builds_refused_memory_budget == 1
    assert mid_mgr.stats().total_temp_bytes == 0
    assert list(proj_dir.glob(f"{EPHEMERAL_DIR_PREFIX}*")) == []


def test_failed_cleanup_wakes_slot_waiter_and_scoped_clear_retries_alias(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cruxible_core.runtime import historical_projections as hp

    instance, first, second, _ = _build_evicted_world(tmp_path)
    mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(
            max_active_builds=1, max_single_build_bytes=16 << 20, wait_timeout_seconds=10
        )
    )
    instance.set_historical_projection_coordinator(mgr)
    directory = _projections(instance)
    alias = tmp_path / "publication-alias"
    alias.symlink_to(directory, target_is_directory=True)
    entered, waiting = threading.Event(), threading.Event()
    assemble = ProjectionAssembler.assemble
    wait = mgr._slot_cond.wait
    cleanup = hp._cleanup_ephemeral_directory
    failed: list[Path] = []

    def fail_first(self: ProjectionAssembler, req: Any, *args: Any, **kwargs: Any) -> Any:
        if req.git_oid == first.git_oid:
            entered.set()
            assert waiting.wait(5)
            raise RuntimeError("injected build failure")
        return assemble(self, req, *args, **kwargs)

    def observe_wait(timeout: float) -> bool:
        waiting.set()
        assert wait(timeout=min(timeout, 3)), "slot freed without notifying its waiter"
        return True

    def fail_once(path: Path, fd: int | None = None) -> bool:
        if not failed:
            hp._close_fd(fd)
            failed.append(path)
            return False
        return cleanup(path, fd)

    def build_first() -> None:
        with mgr.bind_historical_projection(
            directory=alias,
            coordinate=first,
            ledger=instance._ledger,
            bodies=instance.body_store(),
            accepted_coordinates_by_sequence=instance._accepted_coordinates_by_sequence,
        ):
            pytest.fail("injected failure was lost")

    monkeypatch.setattr(ProjectionAssembler, "assemble", fail_first)
    monkeypatch.setattr(mgr._slot_cond, "wait", observe_wait)
    monkeypatch.setattr(hp, "_cleanup_ephemeral_directory", fail_once)
    with ThreadPoolExecutor(max_workers=1) as pool:
        builder = pool.submit(build_first)
        assert entered.wait(5)
        with instance.bind_accepted_projection(second, allow_historical_build=True):
            with pytest.raises(RuntimeError, match="injected build failure"):
                builder.result(timeout=5)
            assert failed[0].exists() and mgr.stats().deleting_temp_bytes > 0
            mgr.clear(publication_directory=tmp_path)
            assert failed[0].exists()
            mgr.clear(publication_directory=directory)
            assert not failed[0].exists()
            assert mgr.stats().deleting_temp_bytes == 0
    assert mgr.stats().total_temp_bytes == 0


def test_direct_historical_named_query_reuses_one_build_without_idle_cache(tmp_path: Path) -> None:
    from datetime import datetime

    from cruxible_client.contracts.claim_types import claim_type_path, parse_claim_type
    from cruxible_core.service.discovery.query import service_run_playbill_query
    from tests.core_support._candidate_support import submit_query_definition_candidate
    from tests.core_support._knowledge_loop_support import (
        PREDICATE,
        QUERY_NAME,
        TIMESTAMP,
        accept_proposal,
        work_item_query,
    )

    instance, owner = seed_write_surface(tmp_path)
    _write(instance, _set(WI1, "status", "ready"))
    path = claim_type_path(PREDICATE)
    claim_type = parse_claim_type(
        instance.tree_at(instance.accepted_coordinate().git_oid)[path], path=path
    )
    inspection = submit_query_definition_candidate(
        instance,
        query=work_item_query(claim_type=claim_type),
        actor_id="owner",
        proposal_name="evicted-work-item-query",
        timestamp=TIMESTAMP,
    )
    accept_proposal(instance, owner, inspection)
    original = instance.accepted_coordinate()
    expected = service_run_playbill_query(
        instance, name=QUERY_NAME, evaluation_time=datetime.fromisoformat(TIMESTAMP)
    )
    for i in range(10):
        _write(instance, _set(WI1, "status", "blocked" if i % 2 == 0 else "ready"))
    with pytest.raises(ProjectionEvicted):
        instance.bind_retained_accepted_projection(original)
    mgr = HistoricalProjectionCoordinator(budget=HistoricalProjectionBudget(cache_max_bytes=0))
    instance.set_historical_projection_coordinator(mgr)
    actual = service_run_playbill_query(
        instance,
        name=QUERY_NAME,
        evaluation_time=datetime.fromisoformat(TIMESTAMP),
        at=AcceptedCoordinate.from_internal(original),
    )
    assert actual.result == expected.result
    assert mgr.stats().builds_started == 1
    assert mgr.stats().total_temp_bytes == 0


def test_in_memory_logical_db_and_row_copies_accounted_in_memory_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In-memory logical staging DB pages and row-copy batches are capped and budgeted."""
    from cruxible_core.compiler import assembler as assembler_mod
    from cruxible_core.runtime import historical_projections as hp

    instance, evicted_1, _evicted_2, _ret = _build_evicted_world(
        tmp_path, subject_count=12, post_generations=21
    )
    proj_dir = _projections(instance)
    paths = instance._validated_paths(instance.root, instance.descriptor.storage)
    raw_tree_bytes = sum(
        int(e.size or 0) for e in instance._ledger.list_tree_with_sizes(evicted_1.git_oid)
    )
    gen_count = len(instance._accepted_coordinates_by_sequence())

    # 1. Probe one build and capture the reported sqlite_memory samples alongside
    #    the persisted piece size.
    observed_mem_samples: list[int] = []
    orig_init = assembler_mod.initialize_mvcc_database

    def spy_init(*args: Any, **kwargs: Any) -> Any:
        cb = kwargs.get("memory_progress_check")
        if cb is not None:

            def wrapped_cb(size: int) -> None:
                observed_mem_samples.append(size)
                cb(size)

            kwargs["memory_progress_check"] = wrapped_cb
        return orig_init(*args, **kwargs)

    monkeypatch.setattr(assembler_mod, "initialize_mvcc_database", spy_init)
    probe_mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(cache_max_bytes=0)
    )
    instance.set_historical_projection_coordinator(probe_mgr)
    with instance.bind_accepted_projection(evicted_1, allow_historical_build=True) as handle:
        actual_piece_bytes = handle.piece_paths[0].stat().st_size
    monkeypatch.undo()

    assert observed_mem_samples, "expected sqlite_memory samples during cold MVCC build"
    peak_mem_sample = max(observed_mem_samples)
    assert peak_mem_sample > 0

    probe_stats = probe_mgr.stats()
    est_without_mem_db = hp.estimate_build_memory_bytes(
        tree_bytes=raw_tree_bytes,
        history_generations=gen_count,
        retained_citation_bytes=probe_stats.peak_retained_citation_bytes,
        sqlite_db_bytes=actual_piece_bytes,
    )
    est_with_mem_db = hp.estimate_build_memory_bytes(
        tree_bytes=raw_tree_bytes,
        history_generations=gen_count,
        retained_citation_bytes=probe_stats.peak_retained_citation_bytes,
        extra_sqlite_memory_bytes=peak_mem_sample,
    )
    assert probe_stats.peak_estimated_memory_bytes >= est_with_mem_db
    assert probe_stats.peak_estimated_memory_bytes > est_without_mem_db

    # 2. A tight budget strictly above the disk-only estimate (which would have
    #    passed without :memory: DB + row-copy accounting) must refuse cleanly.
    tight_budget = (
        est_without_mem_db + (probe_stats.peak_estimated_memory_bytes - est_without_mem_db) // 2
    )
    assert est_without_mem_db < tight_budget < probe_stats.peak_estimated_memory_bytes
    tight_mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(
            max_build_memory_bytes=tight_budget,
            cache_max_bytes=0,
        )
    )
    with pytest.raises(ReadRefusalError) as mem_exc:
        tight_mgr.bind_historical_projection(
            directory=proj_dir,
            coordinate=evicted_1,
            ledger=instance._ledger,
            bodies=ContentAddressedBodyStore(paths["cas"]),
            accepted_coordinates_by_sequence=instance._accepted_coordinates_by_sequence,
            history_generations=gen_count,
        )
    assert mem_exc.value.error_code == "cruxible.read.historical_build_memory_budget_exceeded"
    assert "sqlite" in str(mem_exc.value).lower()
    assert tight_mgr.stats().builds_refused_memory_budget == 1
    assert tight_mgr.stats().total_temp_bytes == 0
    assert list(proj_dir.glob(f"{EPHEMERAL_DIR_PREFIX}*")) == []

    # 3. Verify the :memory: logical DB itself honors PRAGMA max_page_count when
    #    max_database_bytes is too small to hold the logical tables.
    small_disk_mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(
            max_single_build_bytes=hp._PUBLICATION_OVERHEAD_BYTES + 16 * 1024,
            cache_max_bytes=0,
        )
    )
    with pytest.raises(ReadRefusalError) as disk_exc:
        small_disk_mgr.bind_historical_projection(
            directory=proj_dir,
            coordinate=evicted_1,
            ledger=instance._ledger,
            bodies=ContentAddressedBodyStore(paths["cas"]),
            accepted_coordinates_by_sequence=instance._accepted_coordinates_by_sequence,
            history_generations=gen_count,
        )
    assert disk_exc.value.error_code == "cruxible.read.historical_build_temp_budget_exceeded"
    assert "max_page_count" in str(disk_exc.value).lower()
    assert small_disk_mgr.stats().builds_refused_temp_budget == 1
    assert small_disk_mgr.stats().total_temp_bytes == 0
    assert list(proj_dir.glob(f"{EPHEMERAL_DIR_PREFIX}*")) == []


def test_citation_pre_read_memory_budget_includes_resident_logical_sqlite_pages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Citation pre-read/pre-parse memory checks include concurrently resident :memory: DB pages."""
    from cruxible_client.contracts.captures import (
        capture_contract_path,
        foreign_source_capture_contract,
        render_capture_contract,
    )
    from cruxible_client.contracts.write import SectionEvidence, SetChange, WriteRequest
    from cruxible_core.runtime import historical_projections as hp
    from cruxible_core.service.authoring.write_verbs import service_playbill_write
    from tests.core_support._identity_support import accept_tree
    from tests.core_support._write_support import caller
    from tests.test_service.test_notes import SOURCE, observed

    instance, _owner = seed_write_surface(tmp_path)
    instance.retention = RetentionSettings(generations=2)
    contract = foreign_source_capture_contract(SOURCE)
    accept_tree(
        instance,
        {capture_contract_path(contract.identity.name): render_capture_contract(contract)},
        name="workspace-citations-combined-budget",
    )
    changes = []
    for idx in range(16):
        heading = f"CombinedSection-{idx}"
        body = f"# {heading}\nCombined budget payload {idx} {'c' * 4096}\n".encode()
        changes.append(
            SetChange(
                subject=f"{KIND}/wi-cit-comb-{idx}",
                field="title",
                value=f"cited-comb-{idx}",
                evidence=SectionEvidence(
                    file=SOURCE,
                    section=(heading,),
                    observation=observed(body, (heading,)),
                ),
            )
        )
    res_write = service_playbill_write(
        instance,
        request=WriteRequest(
            because="16 cited sections for combined budget", changes=tuple(changes)
        ),
        caller=caller(),
    )
    assert res_write.status == "accepted", res_write
    evicted_cited = instance.accepted_coordinate()
    for idx in range(5):
        _write(instance, _set(WI1, "title", f"later-comb-{idx}"))
    instance.evict_projection_pieces()
    assert evicted_cited.git_oid not in _manifest_oids(instance)
    proj_dir = _projections(instance)

    raw_tree_bytes = sum(
        int(e.size or 0) for e in instance._ledger.list_tree_with_sizes(evicted_cited.git_oid)
    )
    gen_count = len(instance._accepted_coordinates_by_sequence())

    # Capture the live extra_sqlite_memory_bytes observed by input_guard at citation time
    # and the total citation envelope bytes read.
    seen_extra_at_citation: list[int] = []
    seen_envelope_sizes: list[int] = []
    orig_before_cit = hp._HistoricalBuildInputGuard.before_citation_envelope

    def spy_before_cit(self: hp._HistoricalBuildInputGuard, digest: str, bodies: Any) -> None:
        seen_extra_at_citation.append(self.extra_sqlite_memory_bytes)
        size = hp._stat_cas_size(digest, bodies)
        if size is not None:
            seen_envelope_sizes.append(size)
        orig_before_cit(self, digest, bodies)

    monkeypatch.setattr(hp._HistoricalBuildInputGuard, "before_citation_envelope", spy_before_cit)
    probe_mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(cache_max_bytes=0)
    )
    instance.set_historical_projection_coordinator(probe_mgr)
    with instance.bind_accepted_projection(evicted_cited, allow_historical_build=True):
        pass
    monkeypatch.undo()

    assert seen_extra_at_citation and max(seen_extra_at_citation) > 0
    assert seen_envelope_sizes
    pre_citation_mem_db_bytes = max(seen_extra_at_citation)
    peak_retained_citations = probe_mgr.stats().peak_retained_citation_bytes
    max_envelope_bytes = max(seen_envelope_sizes)

    # Budget above BOTH standalone estimates (citations alone without :memory: pages, AND
    # :memory: pages alone without citations) yet strictly below their combined peak at citation
    # pre-read time.
    citations_only_est = (
        hp.estimate_build_memory_bytes(
            tree_bytes=raw_tree_bytes,
            history_generations=gen_count,
            retained_citation_bytes=peak_retained_citations,
        )
        + max_envelope_bytes * hp._CAS_JSON_MEMORY_AMPLIFICATION
    )
    mem_db_only_est = hp.estimate_build_memory_bytes(
        tree_bytes=raw_tree_bytes,
        history_generations=gen_count,
        extra_sqlite_memory_bytes=pre_citation_mem_db_bytes,
    )
    combined_est = (
        hp.estimate_build_memory_bytes(
            tree_bytes=raw_tree_bytes,
            history_generations=gen_count,
            retained_citation_bytes=peak_retained_citations,
            extra_sqlite_memory_bytes=pre_citation_mem_db_bytes,
        )
        + max_envelope_bytes * hp._CAS_JSON_MEMORY_AMPLIFICATION
    )
    standalone_max = max(citations_only_est, mem_db_only_est)
    assert combined_est > standalone_max
    tight_budget = standalone_max + (combined_est - standalone_max) // 2

    read_counts: dict[str, int] = {}
    orig_read = ContentAddressedBodyStore.read

    def counting_read(self: ContentAddressedBodyStore, digest: str, *, access: Any) -> bytes:
        read_counts[digest] = read_counts.get(digest, 0) + 1
        return orig_read(self, digest, access=access)

    monkeypatch.setattr(ContentAddressedBodyStore, "read", counting_read)
    tight_mgr = HistoricalProjectionCoordinator(
        budget=HistoricalProjectionBudget(
            max_build_memory_bytes=tight_budget,
            cache_max_bytes=0,
        )
    )
    instance.set_historical_projection_coordinator(tight_mgr)
    with pytest.raises(ReadRefusalError) as exc:
        instance.bind_accepted_projection(evicted_cited, allow_historical_build=True)
    assert exc.value.error_code == "cruxible.read.historical_build_memory_budget_exceeded"
    assert "capture envelope" in str(exc.value).lower()
    assert "in-memory sqlite staging" in str(exc.value).lower()
    assert len(read_counts) < len(seen_envelope_sizes)
    assert tight_mgr.stats().builds_refused_memory_budget == 1
    assert tight_mgr.stats().total_temp_bytes == 0
    assert list(proj_dir.glob(f"{EPHEMERAL_DIR_PREFIX}*")) == []
