"""Projection pieces past retention are evicted, manifest first, and rebuilt on a miss."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from cruxible_core.indexes import projection_retention
from cruxible_core.indexes.projection import AcceptedProjectionCoordinate
from cruxible_core.indexes.sqlite import load_projection_manifest
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.runtime.retention import RetentionSettings
from tests.core_support._write_support import KIND, seed_write_surface
from tests.test_floor.test_floor_index import _set, _write

WI1 = f"{KIND}/wi-1"


@pytest.fixture(autouse=True)
def _no_background_git(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the advisory workspace refresh, and the Git it forks, off a background thread.

    A child forked on another thread shares every piece hold open at that
    instant until it execs, so an eviction in that window finds the piece held
    by another process and leaves it for the next open, as designed. These
    tests pin exact retention outcomes, so no write starts that thread here.
    """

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


def _pieces(instance: PlaybillInstance) -> set[str]:
    directory = _projections(instance)
    found = {path.name for path in directory.glob("piece-*.sqlite")}
    if (directory / "projection.sqlite3").is_file():
        found.add("projection.sqlite3")
    return found


def _coordinate(instance: PlaybillInstance, generation: int) -> AcceptedProjectionCoordinate:
    with instance.accepted_history_reader() as history:
        oid = history.generation(generation).git_oid
    return instance.coordinate_for_oid(oid)


def _history_oids(instance: PlaybillInstance) -> list[str]:
    with instance.accepted_history_reader() as history:
        return [history.generation(item).git_oid for item in range(history.sequence + 1)]


def _referenced_pieces(instance: PlaybillInstance) -> set[str]:
    return {
        piece.name
        for path in _projections(instance).glob("projection-*.json")
        for piece in load_projection_manifest(path).pieces
    }


def test_activation_keeps_the_head_and_the_last_generations_only(tmp_path: Path) -> None:
    instance, _owner = seed_write_surface(tmp_path)
    instance.retention = RetentionSettings(generations=2)
    for value in ("ready", "blocked", "done", "ready"):
        _write(instance, _set(WI1, "status", value))
    oids = _history_oids(instance)
    # A write holds its base while it activates, so that generation goes on
    # the next pass; nothing older than the window and the base is left.
    assert _manifest_oids(instance) <= set(oids[-3:])
    instance.evict_projection_pieces()
    assert _manifest_oids(instance) == set(oids[-2:])
    # Every piece left is one a kept manifest names: none is orphaned.
    assert _pieces(instance) == _referenced_pieces(instance)


def test_an_evicted_coordinate_rebuilds_when_bound_and_is_evicted_again(tmp_path: Path) -> None:
    instance, _owner = seed_write_surface(tmp_path)
    instance.retention = RetentionSettings(generations=1)
    _write(instance, _set(WI1, "status", "ready"))
    _write(instance, _set(WI1, "status", "blocked"))
    with instance.accepted_history_reader() as history:
        head = history.sequence
    # The head's parent is always kept (a read binds it while the next
    # serving pointer is published): the grandparent is the first evicted.
    behind = _coordinate(instance, head - 2)
    instance.evict_projection_pieces()
    assert behind.git_oid not in _manifest_oids(instance)
    assert _history_oids(instance)[head - 1] in _manifest_oids(instance)
    with instance.bind_accepted_projection(behind, allow_historical_build=True) as projection:
        assert projection.accepted.git_oid == behind.git_oid
        ephemeral_dir = projection.manifest_path.parent
        assert ephemeral_dir.name.startswith(".stage-ephemeral-")
        assert behind.git_oid not in _manifest_oids(instance)
    instance.clear_ephemeral_projections()
    assert not ephemeral_dir.exists()
    _write(instance, _set(WI1, "status", "done"))
    instance.evict_projection_pieces()
    assert behind.git_oid not in _manifest_oids(instance)
    assert _pieces(instance) == _referenced_pieces(instance) == {"projection.sqlite3"}
    assert list(_projections(instance).glob("piece-*.sqlite")) == []


def test_a_held_coordinate_survives_eviction_until_its_handle_closes(tmp_path: Path) -> None:
    instance, _owner = seed_write_surface(tmp_path)
    instance.retention = RetentionSettings(generations=1)
    _write(instance, _set(WI1, "status", "ready"))
    behind = instance.accepted_coordinate()
    _write(instance, _set(WI1, "status", "blocked"))
    handle = instance.bind_accepted_projection(behind)
    try:
        _write(instance, _set(WI1, "status", "done"))
        instance.evict_projection_pieces()
        assert behind.git_oid in _manifest_oids(instance)
        assert handle.typed is not None
    finally:
        handle.close()
    assert len(instance.evict_projection_pieces()) == 1
    assert behind.git_oid not in _manifest_oids(instance)


def test_open_evicts_past_retention_and_an_evicted_base_rebuilds_when_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cruxible_core.runtime import retention

    instance, _owner = seed_write_surface(tmp_path)
    for value in ("ready", "blocked", "done"):
        _write(instance, _set(WI1, "status", value))
    oids = _history_oids(instance)
    behind = instance.coordinate_for_oid(oids[-3])
    assert oids[-3] in _manifest_oids(instance)
    # Reopening under a one-generation window keeps the head and its parent
    # (read while the next serving pointer is published): an open proposal is
    # evaluated at the head, and an older base is rebuilt on a read.
    monkeypatch.setattr(retention, "DEFAULT_RETENTION", RetentionSettings(generations=1))
    monkeypatch.setattr(
        "cruxible_core.runtime.instance.DEFAULT_RETENTION", RetentionSettings(generations=1)
    )
    reopened = PlaybillInstance.open(instance.root, trust_root=instance.trust_root)
    assert reopened.accepted_coordinate() == instance.accepted_coordinate()
    assert _manifest_oids(reopened) == {oids[-2], oids[-1]}
    assert _pieces(reopened) == _referenced_pieces(reopened)
    with reopened.bind_accepted_projection(behind, allow_historical_build=True) as projection:
        assert projection.accepted.git_oid == behind.git_oid


def test_an_activation_during_a_pass_never_loses_the_new_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading
    import time

    instance, _owner = seed_write_surface(tmp_path)
    for value in ("ready", "blocked", "done"):
        _write(instance, _set(WI1, "status", value))
    before = instance.accepted_coordinate()
    evict = projection_retention.evict_mvcc_generation
    writers: list[threading.Thread] = []

    def interleaved(directory: Path, name: str, sequence: int, **keywords: Any) -> Any:
        if not writers:
            # Another request accepts a generation while this pass runs.
            writer = threading.Thread(target=_write, args=(instance, _set(WI1, "title", "New")))
            writers.append(writer)
            writer.start()
            deadline = time.monotonic() + 60
            while instance.accepted_coordinate() == before and time.monotonic() < deadline:
                time.sleep(0.01)
            assert instance.accepted_coordinate() != before
        return evict(directory, name, sequence, **keywords)

    monkeypatch.setattr(projection_retention, "evict_mvcc_generation", interleaved)
    instance.retention = RetentionSettings(generations=1)
    instance.evict_projection_pieces()
    writers[0].join(60)
    head = instance.accepted_coordinate()
    assert head != before and head.git_oid in _manifest_oids(instance)
    with instance.bind_accepted_projection(head) as projection:
        assert projection.accepted.git_oid == head.git_oid


def test_a_bind_holds_its_piece_and_one_evicted_before_its_hold_rebuilds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    instance, _owner = seed_write_surface(tmp_path)
    for value in ("ready", "blocked"):
        _write(instance, _set(WI1, "status", value))
    behind = _coordinate(instance, 1)
    directory = _projections(instance)
    handle = instance.bind_accepted_projection(behind)
    name = handle.manifest_path.name
    try:
        # A held piece refuses the exclusive lock eviction takes, in any process.
        with projection_retention.retention_lock(directory):
            assert projection_retention.evict_projection(directory, name) is False
        assert behind.git_oid in _manifest_oids(instance)
    finally:
        handle.close()
    # Evicted between the manifest check and the MVCC generation pin: rebinds via ephemeral rebuild.
    from cruxible_core.indexes import mvcc as mvcc_module

    bind_mvcc = mvcc_module.bind_mvcc_generation
    evicted: list[bool] = []

    def evict_first(*args: Any, **kwargs: Any) -> Any:
        if not evicted:
            with projection_retention.retention_lock(directory):
                evicted.append(bool(projection_retention.evict_projection(directory, name)))
        return bind_mvcc(*args, **kwargs)

    monkeypatch.setattr(mvcc_module, "bind_mvcc_generation", evict_first)
    with instance.bind_accepted_projection(behind, allow_historical_build=True) as projection:
        assert evicted == [True]
        assert projection.accepted.git_oid == behind.git_oid
        ephemeral_dir = projection.manifest_path.parent
    instance.clear_ephemeral_projections()
    assert not ephemeral_dir.exists()
    assert behind.git_oid not in _manifest_oids(instance)


def test_each_pass_handles_only_the_generations_that_crossed_the_cutoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cruxible_core.runtime import instance as instance_module

    instance, _owner = seed_write_surface(tmp_path)
    instance.retention = RetentionSettings(generations=2)
    for value in ("ready", "blocked", "done", "ready"):
        _write(instance, _set(WI1, "status", value))
    tried: list[str] = []
    evict = instance_module.evict_or_wait

    def counted(directory: Path, name: str, sequence: int, **keywords: Any) -> Any:
        tried.append(name)
        return evict(directory, name, sequence, **keywords)

    monkeypatch.setattr(instance_module, "evict_or_wait", counted)
    for value in ("blocked", "done", "ready"):
        tried.clear()
        _write(instance, _set(WI1, "status", value))
        # One generation leaves the window per acceptance, whatever the history.
        assert len(tried) == 1
    tried.clear()
    # No acceptance and no release since: nothing to try.
    assert instance.evict_projection_pieces() == ()
    assert tried == []


def test_a_held_population_is_tried_again_only_as_its_holds_are_released(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cruxible_core.indexes import mvcc as mvcc_module
    from cruxible_core.runtime import instance as instance_module

    instance, _owner = seed_write_surface(tmp_path)
    _write(instance, _set(WI1, "status", "ready"))
    instance.retention = RetentionSettings(generations=1)
    instance.evict_projection_pieces()
    directory = _projections(instance)
    dkey = mvcc_module._dir_key(directory)
    tried: list[str] = []

    def counted(directory: Path, name: str, sequence: int, **_keywords: Any) -> Any:
        tried.append(name)
        return "absent"

    monkeypatch.setattr(instance_module, "evict_or_wait", counted)
    probes: dict[int, list[int]] = {}
    for size in (64, 512):
        held = [
            (10_000 + size * 10 + index, f"projection-held-{size}-{index}.json")
            for index in range(size)
        ]
        # Each generation is pinned here and was skipped as pinned at an earlier pass.
        for gen, name in held:
            with mvcc_module._MVCC_PINS._lock:
                mvcc_module._MVCC_PINS._counts[(dkey, gen)] = 1
            assert mvcc_module._MVCC_PINS.is_pinned_here(
                directory, gen, wait_manifest=name, sequence=0
            )
        counts: list[int] = []
        for _pass in range(3):
            tried.clear()
            instance.evict_projection_pieces()
            counts.append(len(tried))
        # Released pins are what make a generation worth trying again: exactly those.
        for gen, _name in held[:5]:
            mvcc_module._MVCC_PINS.release((dkey, gen))
        tried.clear()
        instance.evict_projection_pieces()
        counts.append(len(tried))
        assert sorted(tried) == sorted(name for _gen, name in held[:5])
        for gen, _name in held[5:]:
            mvcc_module._MVCC_PINS.release((dkey, gen))
        mvcc_module.released_mvcc_manifests(directory)
        probes[size] = counts
    assert probes[64] == probes[512] == [0, 0, 0, 5]


def test_a_piece_another_process_holds_waits_for_the_next_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import fcntl
    import os

    from cruxible_core.runtime import retention

    instance, _owner = seed_write_surface(tmp_path)
    _write(instance, _set(WI1, "status", "ready"))
    behind = instance.accepted_coordinate()
    with instance.bind_accepted_projection(behind) as handle:
        manifest_path = handle.manifest_path
        mvcc_gen = handle.manifest.pieces[0].mvcc_gen
    # A shared flock no handle in this process counts: another process's MVCC pin.
    pin_path = manifest_path.parent / f".mvcc-pin-{mvcc_gen}.lock"
    descriptor = os.open(pin_path, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(descriptor, fcntl.LOCK_SH)
    try:
        instance.retention = RetentionSettings(generations=1)
        # Two acceptances: the head's parent is always kept, so the second
        # takes behind past the cutoff while another process holds it.
        _write(instance, _set(WI1, "status", "blocked"))
        _write(instance, _set(WI1, "status", "done"))
        assert behind.git_oid in _manifest_oids(instance)
        tried: list[str] = []
        evict = projection_retention.evict_mvcc_generation

        def counted(directory: Path, name: str, sequence: int, **keywords: Any) -> Any:
            tried.append(name)
            return evict(directory, name, sequence, **keywords)

        monkeypatch.setattr(projection_retention, "evict_mvcc_generation", counted)
        # Not retried pass after pass while it stays held.
        assert instance.evict_projection_pieces() == ()
        assert tried == []
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)
    monkeypatch.setattr(retention, "DEFAULT_RETENTION", RetentionSettings(generations=1))
    monkeypatch.setattr(
        "cruxible_core.runtime.instance.DEFAULT_RETENTION", RetentionSettings(generations=1)
    )
    # The next open reads the directory once and evicts it.
    reopened = PlaybillInstance.open(instance.root, trust_root=instance.trust_root)
    assert behind.git_oid not in _manifest_oids(reopened)


@pytest.mark.parametrize("boundary", ["before_load", "during_read"])
def test_a_manifest_evicted_before_its_hold_rebinds_by_rebuilding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, boundary: str
) -> None:
    from cruxible_core.indexes import sqlite

    instance, _owner = seed_write_surface(tmp_path)
    for value in ("ready", "blocked"):
        _write(instance, _set(WI1, "status", value))
    behind = _coordinate(instance, 1)
    directory = _projections(instance)
    with instance.bind_accepted_projection(behind) as handle:
        name = handle.manifest_path.name
    evicted: list[bool] = []

    def evict_once() -> None:
        if not evicted:
            evicted.append(False)
            with projection_retention.retention_lock(directory):
                evicted[0] = bool(projection_retention.evict_projection(directory, name))

    if boundary == "before_load":
        # After the bind's presence check, before it reads the manifest.
        load = sqlite.load_projection_manifest

        def evicting_load(path: Path) -> Any:
            if path.name == name:
                evict_once()
            return load(path)

        monkeypatch.setattr(sqlite, "load_projection_manifest", evicting_load)
    else:
        # After the loader's regular-file check, as it reads the bytes.
        read_bytes = Path.read_bytes

        def evicting_read(path: Path) -> bytes:
            if path.name == name and not evicted:
                evict_once()
            return read_bytes(path)

        monkeypatch.setattr(Path, "read_bytes", evicting_read)
    with instance.bind_accepted_projection(behind, allow_historical_build=True) as projection:
        assert evicted == [True]
        assert projection.accepted.git_oid == behind.git_oid
        ephemeral_dir = projection.manifest_path.parent
    instance.clear_ephemeral_projections()
    assert not ephemeral_dir.exists()
    assert behind.git_oid not in _manifest_oids(instance)


def test_eviction_deletes_the_manifest_before_its_piece(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cruxible_core.indexes import mvcc as mvcc_module

    instance, _owner = seed_write_surface(tmp_path)
    _write(instance, _set(WI1, "status", "ready"))
    _write(instance, _set(WI1, "status", "blocked"))
    directory = _projections(instance)
    seen: list[tuple[int, bool]] = []
    fsync = mvcc_module._fsync_directory

    def observed(path: Path) -> None:
        info = mvcc_module.mvcc_retained_info(directory)
        seen.append(
            (
                len(list(directory.glob("projection-*.json"))),
                (directory / "projection.sqlite3").is_file() and info is not None,
            )
        )
        fsync(path)

    monkeypatch.setattr(mvcc_module, "_fsync_directory", observed)
    instance.retention = RetentionSettings(generations=1)
    before_manifests = len(list(directory.glob("projection-*.json")))
    # The head and its parent stay; projection.sqlite3 is never unlinked.
    assert len(instance.evict_projection_pieces()) == before_manifests - 2
    assert seen
    assert seen[0] == (before_manifests - 1, True)
    assert (directory / "projection.sqlite3").is_file()
    assert list(directory.glob("piece-*.sqlite")) == []


def test_an_activation_hashes_its_new_piece_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cruxible_core.indexes import mvcc as mvcc_module
    from cruxible_core.ledger import activation as activation_module

    instance, _owner = seed_write_surface(tmp_path)
    full_scans: list[int] = []
    cold_stages: list[int] = []
    orig_scan = mvcc_module.compute_mvcc_table_sums
    orig_cold = activation_module.stage_mvcc_cold_successor

    def counted_scan(*args: Any, **kwargs: Any) -> Any:
        full_scans.append(1)
        return orig_scan(*args, **kwargs)

    def counted_cold(*args: Any, **kwargs: Any) -> Any:
        cold_stages.append(1)
        return orig_cold(*args, **kwargs)

    monkeypatch.setattr(mvcc_module, "compute_mvcc_table_sums", counted_scan)
    monkeypatch.setattr(activation_module, "stage_mvcc_cold_successor", counted_cold)
    _write(instance, _set(WI1, "status", "ready"))
    # Under MVCC, incremental activation commits a WAL delta with incremental
    # logical accumulators and performs zero full-table scans or cold rebuilds.
    assert full_scans == []
    assert cold_stages == []


def test_a_manifest_read_that_found_it_evicted_rebinds_even_once_rebuilt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    instance, _owner = seed_write_surface(tmp_path)
    for value in ("ready", "blocked"):
        _write(instance, _set(WI1, "status", value))
    behind = _coordinate(instance, 1)
    with instance.bind_accepted_projection(behind) as handle:
        manifest = handle.manifest_path
    read_bytes = Path.read_bytes
    interleaved: list[bool] = []

    def evicted_then_rebuilt(path: Path) -> bytes:
        if path == manifest and not interleaved:
            interleaved.append(True)
            with projection_retention.retention_lock(path.parent):
                assert projection_retention.evict_projection(path.parent, path.name)
            try:
                read_bytes(path)
            except FileNotFoundError as gone:
                # Another reader binds the evicted coordinate (ephemeral rebuild)
                # before this read's failure is classified; the read still retries.
                with instance.bind_accepted_projection(
                    behind, allow_historical_build=True
                ) as rebuilt:
                    assert rebuilt.accepted.git_oid == behind.git_oid
                raise gone
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", evicted_then_rebuilt)
    with instance.bind_accepted_projection(behind, allow_historical_build=True) as projection:
        assert interleaved == [True]
        assert projection.accepted.git_oid == behind.git_oid


def test_a_present_malformed_manifest_is_refused_not_rebuilt(tmp_path: Path) -> None:
    from cruxible_core.indexes import mvcc as mvcc_module
    from cruxible_core.indexes import sqlite

    instance, _owner = seed_write_surface(tmp_path)
    for value in ("ready", "blocked"):
        _write(instance, _set(WI1, "status", value))
    behind = _coordinate(instance, 1)
    with instance.bind_accepted_projection(behind) as handle:
        manifest = handle.manifest_path
        mvcc_gen = handle.manifest.pieces[0].mvcc_gen
    manifest.chmod(0o600)
    manifest.write_bytes(b"{}")
    with pytest.raises(sqlite.ProjectionIntegrityError) as refused:
        instance.bind_accepted_projection(behind)
    assert not isinstance(refused.value, sqlite.ProjectionEvicted)
    assert not mvcc_module._MVCC_PINS.is_pinned_here(manifest.parent, mvcc_gen)


def test_rapid_writes_stay_within_default_retention_budget_and_evicted_at_reads_rebuild(
    tmp_path: Path,
) -> None:
    """25 rapid writes under default retention (8) bound piece count and disk, and --at rebuilds."""

    from cruxible_client.contracts.cas_contracts import BodyAccessContext
    from cruxible_client.contracts.get_reads import GetRequest, GetSubjectCard
    from cruxible_core.runtime.retention import DEFAULT_RETENTION
    from cruxible_core.service.discovery.get import service_playbill_get

    instance, _owner = seed_write_surface(tmp_path)
    assert instance.retention == DEFAULT_RETENTION
    assert instance.retention.generations == 8

    _write(instance, _set(WI1, "title", "early-title-0"))
    early = instance.accepted_coordinate()
    for index in range(1, 25):
        _write(instance, _set(WI1, "title", f"title-{index}"))

    directory = _projections(instance)
    pieces = list(directory.glob("piece-*.sqlite"))
    assert pieces == []
    assert _pieces(instance) == _referenced_pieces(instance) == {"projection.sqlite3"}
    total_bytes = sum(path.stat().st_size for path in directory.iterdir() if path.is_file())
    assert total_bytes <= 25 * 1024 * 1024, f"projections/ too large: {total_bytes} bytes"
    assert early.git_oid not in _manifest_oids(instance)

    # Historical --at read against an evicted generation rebuilds into an ephemeral DB.
    access = BodyAccessContext(principal_id="reader", can_read_body=True)
    historical = service_playbill_get(
        instance,
        request=GetRequest(ref=WI1, at=early.git_oid),
        access=access,
    )
    assert isinstance(historical.card, GetSubjectCard)
    titles = [claim.value for claim in historical.card.claims if claim.predicate == "title"]
    assert titles == ["early-title-0"]
    assert early.git_oid not in _manifest_oids(instance)
    instance.clear_ephemeral_projections()
    assert list(directory.glob(".stage-ephemeral-*")) == []

    head = service_playbill_get(instance, request=GetRequest(ref=WI1), access=access)
    assert isinstance(head.card, GetSubjectCard)
    head_titles = [claim.value for claim in head.card.claims if claim.predicate == "title"]
    assert head_titles == ["title-24"]


def test_transient_external_hold_is_retried_once_on_next_acceptance(tmp_path: Path) -> None:
    """A piece transiently held outside this process clears on the next write without polling."""

    import fcntl
    import os

    instance, _owner = seed_write_surface(tmp_path)
    _write(instance, _set(WI1, "status", "ready"))
    behind = instance.accepted_coordinate()
    with instance.bind_accepted_projection(behind) as handle:
        manifest_path = handle.manifest_path
        mvcc_gen = handle.manifest.pieces[0].mvcc_gen

    pin_path = manifest_path.parent / f".mvcc-pin-{mvcc_gen}.lock"
    descriptor = os.open(pin_path, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(descriptor, fcntl.LOCK_SH)
    try:
        instance.retention = RetentionSettings(generations=1)
        _write(instance, _set(WI1, "status", "blocked"))
        _write(instance, _set(WI1, "status", "done"))
        assert behind.git_oid in _manifest_oids(instance)
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)

    # No new acceptance yet: not polled while head is unchanged.
    assert instance.evict_projection_pieces() == ()
    assert behind.git_oid in _manifest_oids(instance)

    # Next acceptance triggers the single deferred retry and evicts the released piece.
    _write(instance, _set(WI1, "status", "ready"))
    assert behind.git_oid not in _manifest_oids(instance)
    assert _pieces(instance) == _referenced_pieces(instance)


def test_released_pieces_with_cutoff_preserves_newer_entries(tmp_path: Path) -> None:
    """Draining released pins through an older cutoff must never discard newer releases."""

    from cruxible_core.indexes import mvcc as mvcc_module

    directory = tmp_path / "projections"
    directory.mkdir()
    dkey = mvcc_module._dir_key(directory)
    older = directory / "projection-older.json"
    newer = directory / "projection-newer.json"
    for gen, manifest, sequence in ((30, older, 3), (50, newer, 5)):
        with mvcc_module._MVCC_PINS._lock:
            mvcc_module._MVCC_PINS._counts[(dkey, gen)] = 1
        assert mvcc_module._MVCC_PINS.is_pinned_here(
            directory, gen, wait_manifest=manifest.name, sequence=sequence
        )
        mvcc_module._MVCC_PINS.release((dkey, gen))

    assert mvcc_module.released_mvcc_manifests(directory, through=3) == {older.name: 3}
    assert mvcc_module.released_mvcc_manifests(directory, through=4) == {}
    assert mvcc_module.released_mvcc_manifests(directory, through=5) == {newer.name: 5}
    assert mvcc_module.released_mvcc_manifests(directory) == {}


def test_write_checks_an_explicit_evicted_read_coordinate(tmp_path: Path) -> None:
    instance, _ = seed_write_surface(tmp_path)
    instance.retention = RetentionSettings(generations=2)
    early = instance.accepted_coordinate()
    for title in ("later", "latest", "current"):
        _write(instance, _set(WI1, "title", title))
    instance.evict_projection_pieces()
    assert early.git_oid not in _manifest_oids(instance)
    _write(
        instance,
        {"op": "add", "subject": WI1, "field": "labels", "value": "urgent"},
        at=early.git_oid,
    )
