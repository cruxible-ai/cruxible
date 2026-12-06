"""Regression tests for Track A MVCC review findings A1 through A6."""

from __future__ import annotations

import os
import sqlite3
import threading
from pathlib import Path
from typing import Any

import pytest

from cruxible_client.contracts.cas_contracts import BodyAccessContext
from cruxible_client.contracts.errors import ProjectionIntegrityError
from cruxible_client.contracts.get_reads import GetRequest, GetSubjectCard
from cruxible_core.indexes import mvcc as mvcc_module
from cruxible_core.indexes.mvcc import (
    MVCCReadConnection,
    bind_mvcc_generation,
    evict_mvcc_generation,
    mvcc_database_path,
    mvcc_retained_info,
)
from cruxible_core.indexes.projection import MVCCProjectionPiece
from cruxible_core.indexes.sqlite import ProjectionEvicted, ProjectionPool
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.runtime.retention import RetentionSettings
from cruxible_core.service.discovery.get import service_playbill_get
from tests.core_support._write_support import KIND, seed_write_surface
from tests.test_floor.test_floor_index import _set, _write

WI1 = f"{KIND}/wi-1"
ACCESS = BodyAccessContext(principal_id="reader", can_read_body=True)


def _projections_dir(instance: PlaybillInstance) -> Path:
    return instance._validated_paths(instance.root, instance.descriptor.storage)["projections"]


def _title_at(instance: PlaybillInstance, *, at: str | None = None) -> list[Any]:
    response = service_playbill_get(
        instance,
        request=GetRequest(ref=WI1, at=at),
        access=ACCESS,
    )
    assert isinstance(response.card, GetSubjectCard)
    return [claim.value for claim in response.card.claims if claim.predicate == "title"]


@pytest.mark.parametrize("action", ["rollback", "commit", "sql_rollback", "sql_commit"])
def test_a1_bound_handle_rollback_and_commit_never_leak_newer_generation(
    tmp_path: Path, action: str
) -> None:
    """A bound head handle must stay pinned to its generation after rollback() or commit()."""
    instance, _owner = seed_write_surface(tmp_path)
    _write(instance, _set(WI1, "title", "before"))
    before_coord = instance.accepted_coordinate()

    with instance.bind_accepted_projection(before_coord) as handle:
        conn = handle.typed.connection
        assert isinstance(conn, MVCCReadConnection)
        assert conn.head_fast_path is True

        before_rows = conn.execute(
            "SELECT literal_text FROM claims WHERE predicate = ?",
            (f"{KIND}.title",),
        ).fetchall()
        assert [row[0] for row in before_rows] == ["before"]

        if action == "rollback":
            conn.rollback()
        elif action == "commit":
            conn.commit()
        elif action == "sql_rollback":
            conn.execute("ROLLBACK")
        else:
            conn.execute("COMMIT")

        # Writer accepts a new generation while the handle is still checked out.
        _write(instance, _set(WI1, "title", "after"))
        assert _title_at(instance) == ["after"]

        # Both direct execute() and cursor().execute() must still see "before".
        after_rows = conn.execute(
            "SELECT literal_text FROM claims WHERE predicate = ?",
            (f"{KIND}.title",),
        ).fetchall()
        assert [row[0] for row in after_rows] == ["before"]

        cur = conn.cursor()
        cursor_rows = cur.execute(
            "SELECT literal_text FROM claims WHERE predicate = ?",
            (f"{KIND}.title",),
        ).fetchall()
        assert [row[0] for row in cursor_rows] == ["before"]

        meta = conn.execute("SELECT git_oid FROM generation_metadata").fetchall()
        assert [row[0] for row in meta] == [before_coord.git_oid]


def test_a2_concurrent_bind_and_evict_never_deletes_pinned_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Eviction holds LOCK_EX through SQLite delete and manifest removal; no TOCTOU."""
    instance, _owner = seed_write_surface(tmp_path)
    instance.retention = RetentionSettings(generations=20)
    directory = _projections_dir(instance)

    targets: list[tuple[Any, str, int, Path, Any]] = []
    for idx in range(10):
        label = f"race-title-{idx:02d}"
        _write(instance, _set(WI1, "title", label))
        coord = instance.accepted_coordinate()
        with instance.bind_accepted_projection(coord) as handle:
            piece = handle.manifest.pieces[0]
            assert isinstance(piece, MVCCProjectionPiece)
            targets.append((coord, label, piece.mvcc_gen, handle.manifest_path, handle.manifest))

    # Advance head beyond all target generations so every target is evictable.
    _write(instance, _set(WI1, "title", "final-head"))

    # Part 1: Deterministic overlap where eviction is mid-flight holding LOCK_EX
    # and a concurrent reader tries to bind the same generation.
    coord0, _label0, gen0, mpath0, manifest0 = targets[0]
    evict_in_cs = threading.Event()
    release_evict = threading.Event()
    orig_fsync = mvcc_module._fsync_directory

    def pausing_fsync(path: Path) -> None:
        if path == directory and not evict_in_cs.is_set():
            evict_in_cs.set()
            release_evict.wait(timeout=10.0)
        orig_fsync(path)

    monkeypatch.setattr(mvcc_module, "_fsync_directory", pausing_fsync)
    evict_result: list[str] = []
    bind_error: list[BaseException] = []
    bind_meta_rows: list[int] = []

    def run_evict() -> None:
        evict_result.append(evict_mvcc_generation(directory, mpath0.name, 1, mvcc_gen=gen0))

    def run_bind() -> None:
        assert evict_in_cs.wait(timeout=10.0)
        # Start bind while evictor still holds LOCK_EX, then release evictor shortly after.
        timer = threading.Timer(0.05, release_evict.set)
        timer.start()
        try:
            wrapped, pin_key, _vkey, _db = bind_mvcc_generation(
                directory,
                manifest_path=mpath0,
                manifest=manifest0,
                expected=coord0,
                mvcc_gen=gen0,
            )
            try:
                rows = wrapped.execute("SELECT git_oid FROM generation_metadata").fetchall()
                bind_meta_rows.append(len(rows))
            finally:
                wrapped.close()
                mvcc_module.release_mvcc_pin(pin_key)
        except BaseException as exc:
            bind_error.append(exc)
        finally:
            timer.cancel()
            release_evict.set()

    t_evict = threading.Thread(target=run_evict)
    t_bind = threading.Thread(target=run_bind)
    t_evict.start()
    t_bind.start()
    t_evict.join(timeout=15.0)
    t_bind.join(timeout=15.0)

    assert evict_result == ["evicted"]
    assert bind_meta_rows == []
    assert len(bind_error) == 1 and isinstance(bind_error[0], ProjectionEvicted)

    # Restore original fsync before concurrent barrier race iterations.
    monkeypatch.setattr(mvcc_module, "_fsync_directory", orig_fsync)

    # Part 2: Concurrent bind vs evict race across multiple generations.
    for coord, label, gen, mpath, manifest in targets[1:]:
        barrier = threading.Barrier(2)
        outcome_box: list[str] = []
        bound_box: list[tuple[list[str], list[str]]] = []
        err_box: list[BaseException] = []

        def evict_worker(
            _mname: str = mpath.name,
            _gen: int = gen,
            _barrier: threading.Barrier = barrier,
            _out: list[str] = outcome_box,
        ) -> None:
            _barrier.wait(timeout=10.0)
            _out.append(evict_mvcc_generation(directory, _mname, 1, mvcc_gen=_gen))

        def bind_worker(
            _coord: Any = coord,
            _mpath: Path = mpath,
            _manifest: Any = manifest,
            _gen: int = gen,
            _barrier: threading.Barrier = barrier,
            _bound: list[tuple[list[str], list[str]]] = bound_box,
            _errs: list[BaseException] = err_box,
        ) -> None:
            _barrier.wait(timeout=10.0)
            try:
                wrapped, pin_key, _vkey, _db = bind_mvcc_generation(
                    directory,
                    manifest_path=_mpath,
                    manifest=_manifest,
                    expected=_coord,
                    mvcc_gen=_gen,
                )
            except BaseException as exc:
                _errs.append(exc)
                return
            try:
                meta = [
                    str(r[0])
                    for r in wrapped.execute("SELECT git_oid FROM generation_metadata").fetchall()
                ]
                titles = [
                    str(r[0])
                    for r in wrapped.execute(
                        "SELECT literal_text FROM claims WHERE predicate = ?",
                        (f"{KIND}.title",),
                    ).fetchall()
                ]
                _bound.append((meta, titles))
            finally:
                wrapped.close()
                mvcc_module.release_mvcc_pin(pin_key)

        te = threading.Thread(target=evict_worker)
        tb = threading.Thread(target=bind_worker)
        te.start()
        tb.start()
        te.join(timeout=15.0)
        tb.join(timeout=15.0)

        assert len(outcome_box) == 1
        if bound_box:
            # Reader won: generation_metadata must have 1 row and eviction must NOT have evicted.
            assert err_box == []
            assert bound_box[0] == ([coord.git_oid], [label])
            assert outcome_box[0] in ("waiting", "held_elsewhere")
        else:
            # Evictor won: reader must see ProjectionEvicted, never 0 rows in generation_metadata.
            assert outcome_box[0] == "evicted"
            assert len(err_box) == 1 and isinstance(err_box[0], ProjectionEvicted)


def test_a3_eviction_order_and_cold_reconciliation_of_orphaned_sqlite_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SQLite generation row is deleted before manifest unlink, and cold pass reconciles orphans."""
    from cruxible_core.runtime import retention

    instance, _owner = seed_write_surface(tmp_path)
    instance.retention = RetentionSettings(generations=10)
    directory = _projections_dir(instance)

    coords: list[tuple[Any, int, Path]] = []
    for idx in range(5):
        _write(instance, _set(WI1, "title", f"a3-title-{idx}"))
        coord = instance.accepted_coordinate()
        with instance.bind_accepted_projection(coord) as handle:
            piece = handle.manifest.pieces[0]
            assert isinstance(piece, MVCCProjectionPiece)
            coords.append((coord, piece.mvcc_gen, handle.manifest_path))

    # Part 1: Verify evict_mvcc_generation deletes SQLite row BEFORE unlinking manifest.
    _coord0, gen0, mpath0 = coords[0]
    row_present_when_manifest_unlinked: list[bool] = []
    orig_unlink = Path.unlink

    def spy_unlink(self: Path, missing_ok: bool = False) -> None:
        if self == mpath0:
            info = mvcc_retained_info(directory)
            assert info is not None
            gens = {entry["mvcc_gen"] for entry in info["generations"]}
            row_present_when_manifest_unlinked.append(gen0 in gens)
        orig_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", spy_unlink)
    outcome = evict_mvcc_generation(directory, mpath0.name, 1, mvcc_gen=gen0)
    monkeypatch.setattr(Path, "unlink", orig_unlink)
    assert outcome == "evicted"
    assert row_present_when_manifest_unlinked == [False]

    # Part 2: Simulate a crash that unlinked the manifest before deleting the SQLite row.
    _coord1, gen1, mpath1 = coords[1]
    assert mpath1.exists()
    mpath1.unlink()
    assert not mpath1.exists()

    info_before = mvcc_retained_info(directory)
    assert info_before is not None
    assert gen1 in {entry["mvcc_gen"] for entry in info_before["generations"]}
    assert info_before["min_retained_gen"] <= gen1

    # Reopen triggers cold retention pass; orphaned SQLite row must be reclaimed
    # and min_retained_gen must advance past gen1.
    monkeypatch.setattr(retention, "DEFAULT_RETENTION", RetentionSettings(generations=2))
    monkeypatch.setattr(
        "cruxible_core.runtime.instance.DEFAULT_RETENTION", RetentionSettings(generations=2)
    )
    reopened = PlaybillInstance.open(instance.root, trust_root=instance.trust_root)
    info_after = mvcc_retained_info(_projections_dir(reopened))
    assert info_after is not None
    assert gen1 not in {entry["mvcc_gen"] for entry in info_after["generations"]}
    assert info_after["min_retained_gen"] > gen1


def test_a4_unannounced_same_inode_retired_row_tamper_not_bypassed_by_head_verify(
    tmp_path: Path,
) -> None:
    """Verifying an unaffected head after unannounced same-inode drift must not bless old gens."""
    instance, _owner = seed_write_surface(tmp_path)
    instance.retention = RetentionSettings(generations=8)
    directory = _projections_dir(instance)
    db_path = mvcc_database_path(directory)

    _write(instance, _set(WI1, "title", "hist-v1"))
    hist_coord = instance.accepted_coordinate()
    _write(instance, _set(WI1, "title", "head-v2"))
    head_coord = instance.accepted_coordinate()

    # Verify and warm both head and historical generation proofs in this process.
    with instance.bind_accepted_projection(head_coord) as h_head:
        assert h_head.manifest.git_oid == head_coord.git_oid
    with instance.bind_accepted_projection(hist_coord) as h_hist:
        assert h_hist.manifest.git_oid == hist_coord.git_oid

    orig_stat = os.stat(db_path)

    # Externally mutate a retired row in-place on the same inode (structurally valid SQLite;
    # head rows remain untouched).
    raw = sqlite3.connect(db_path)
    try:
        cur = raw.execute(
            "UPDATE _mvcc_claims SET literal_text = 'tampered-v1' "
            "WHERE until_gen IS NOT NULL AND literal_text = 'hist-v1'"
        )
        assert cur.rowcount == 1
        raw.commit()
        assert raw.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    finally:
        raw.close()

    after_stat = os.stat(db_path)
    assert (after_stat.st_dev, after_stat.st_ino) == (orig_stat.st_dev, orig_stat.st_ino)

    # Verifying the unaffected head succeeds, but must invalidate prior proofs for other gens.
    with instance.bind_accepted_projection(head_coord) as head_again:
        rows = head_again.typed.connection.execute(
            "SELECT literal_text FROM claims WHERE predicate = ?",
            (f"{KIND}.title",),
        ).fetchall()
        assert [row[0] for row in rows] == ["head-v2"]

    # Binding the historical generation MUST re-verify its logical digest and detect tampering.
    with pytest.raises(ProjectionIntegrityError):
        instance.bind_accepted_projection(hist_coord)


def test_a5_historical_artifact_digest_lookup_is_o1_across_retired_rows(
    tmp_path: Path,
) -> None:
    """Historical artifact_digest lookup must stay O(1) at 100 vs 1,000 retired Claim rows."""
    # 1. End-to-end PlaybillInstance check: retained historical handle uses
    # _mvcc_claims_by_digest_retired (never scanning _mvcc_claims_retired).
    e2e_dir = tmp_path / "e2e"
    e2e_dir.mkdir()
    instance, _owner = seed_write_surface(e2e_dir)
    instance.retention = RetentionSettings(generations=8)
    _write(instance, *[_set(f"{KIND}/item-{i:03d}", "title", f"v1-{i}") for i in range(15)])
    hist_coord = instance.accepted_coordinate()
    _write(instance, *[_set(f"{KIND}/item-{i:03d}", "title", f"v2-{i}") for i in range(15)])

    with instance.bind_accepted_projection(hist_coord) as hist_handle:
        conn = hist_handle.typed.connection
        assert isinstance(conn, MVCCReadConnection)
        assert conn.head_fast_path is False
        target = conn.execute(
            "SELECT identity, artifact_digest FROM claims WHERE predicate = ? AND literal_text = ?",
            (f"{KIND}.title", "v1-7"),
        ).fetchone()
        assert target is not None
        target_identity, target_digest = str(target[0]), str(target[1])

        sql = "SELECT identity FROM claims WHERE artifact_digest = ?"
        plan = [str(r[3]) for r in conn.execute(f"EXPLAIN QUERY PLAN {sql}", (target_digest,))]
        joined = " | ".join(plan)
        assert "_mvcc_claims_by_digest_retired" in joined, (
            f"expected _mvcc_claims_by_digest_retired in plan: {joined}"
        )
        assert "_mvcc_claims_retired" not in joined, (
            f"unexpected scan over _mvcc_claims_retired in plan: {joined}"
        )
        assert not any(d.startswith("SCAN _mvcc_") for d in plan), (
            f"unexpected full table scan in plan: {joined}"
        )
        rows = conn.execute(sql, (target_digest,)).fetchall()
        assert [str(r[0]) for r in rows] == [target_identity]

    # 2. Exact 100 vs 1,000 retired rows VM step guard on the real MVCC schema,
    # synthetic sqlite_stat1 hints, and temporal TEMP VIEWs.
    def measure_vm_steps(count: int) -> int:
        raw = sqlite3.connect(":memory:")
        try:
            raw.executescript(mvcc_module.mvcc_complete_schema_sql())
            mvcc_module._seed_stat1(raw)
            raw.executemany(
                "INSERT INTO main._str_dict(id, val, refs) VALUES (?, ?, ?)",
                [
                    (1, "playbill-claim-v1", count * 2),
                    (2, "ClaimType:title", count * 2),
                    (3, "sha256:" + "1" * 64, count * 2),
                    (4, f"subjects/{KIND}/item.json", count * 2),
                    (5, "subject", count * 2),
                    (6, f"{KIND}.title", count * 2),
                    (7, "assertion", count * 2),
                ],
            )
            insert_sql = (
                "INSERT INTO main._mvcc_claims("
                "since_gen, until_gen, identity, path, format_tag, artifact_digest, "
                "revision, lifecycle, statement_digest, claim_type_identity, claim_type_digest, "
                "subject_path, subject_selector_scheme, subject_selector_value, predicate, "
                "role, object_kind, literal_type, literal_text"
                ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
            )
            claim_rows: list[tuple[Any, ...]] = []
            for i in range(count):
                ident = f"Claim:item-{i:04d}"
                path = f"claims/item-{i:04d}.json"
                stmt = bytes.fromhex(f"{i:064x}")
                # Retired at gen 2 (visible at gen 1).
                claim_rows.append(
                    (
                        1,
                        2,
                        ident,
                        path,
                        1,
                        f"sha256:{i:064x}",
                        1,
                        "live",
                        stmt,
                        2,
                        3,
                        4,
                        5,
                        f"{KIND}/item-{i:04d}",
                        6,
                        7,
                        "literal",
                        "string",
                        f"v1-{i}",
                    )
                )
                # Live replacement at gen 2.
                claim_rows.append(
                    (
                        2,
                        None,
                        ident,
                        path,
                        1,
                        f"sha256:{i + 100000:064x}",
                        2,
                        "live",
                        stmt,
                        2,
                        3,
                        4,
                        5,
                        f"{KIND}/item-{i:04d}",
                        6,
                        7,
                        "literal",
                        "string",
                        f"v2-{i}",
                    )
                )
            raw.executemany(insert_sql, claim_rows)
            raw.commit()

            temp_count = mvcc_module._install_temp_views(
                raw, mvcc_gen=1, head_fast_path=False, include_left_join=True
            )
            raw.commit()
            wrapped = MVCCReadConnection(
                raw,
                db_path=tmp_path / f"mem-{count}.sqlite3",
                mvcc_gen=1,
                head_fast_path=False,
                expected_temp_count=temp_count,
                snapshot_open=False,
            )
            target_idx = count // 2
            digest = f"sha256:{target_idx:064x}"
            lookup_sql = "SELECT identity FROM claims WHERE artifact_digest = ?"
            plan = [
                str(r[3]) for r in wrapped.execute(f"EXPLAIN QUERY PLAN {lookup_sql}", (digest,))
            ]
            assert "_mvcc_claims_by_digest_retired" in " | ".join(plan), plan
            assert "_mvcc_claims_retired" not in " | ".join(plan), plan

            steps = 0

            def count_step() -> int:
                nonlocal steps
                steps += 1
                return 0

            raw.set_progress_handler(count_step, 1)
            try:
                found = wrapped.execute(lookup_sql, (digest,)).fetchall()
            finally:
                raw.set_progress_handler(None, 0)
            assert [str(r[0]) for r in found] == [f"Claim:item-{target_idx:04d}"]
            return steps
        finally:
            raw.close()

    steps_100 = measure_vm_steps(100)
    steps_1000 = measure_vm_steps(1000)

    # Strictly O(1) across a 10x increase in retired rows (was 682 -> 6,082 before A5).
    assert steps_1000 <= max(int(steps_100 * 1.25), steps_100 + 20), (
        f"historical artifact_digest lookup scaled with retired rows: "
        f"100 -> {steps_100} steps, 1000 -> {steps_1000} steps"
    )


@pytest.mark.parametrize(
    "pragma_sql",
    [
        "PRAGMA query_only=ON",
        "/* comment */ PRAGMA query_only = ON",
        "-- leading line comment\nPRAGMA query_only=ON",
    ],
)
def test_a6_pragma_query_only_does_not_poison_pooled_connection(
    tmp_path: Path, pragma_sql: str
) -> None:
    """PRAGMA query_only=ON marks the connection non-reusable so later TEMP overlays succeed."""
    instance, _owner = seed_write_surface(tmp_path)
    _write(instance, _set(WI1, "title", "clean-pool"))
    head = instance.accepted_coordinate()

    # 1. Process-wide _READER_POOL path.
    with instance.bind_accepted_projection(head) as handle1:
        conn1 = handle1.typed.connection
        assert isinstance(conn1, MVCCReadConnection)
        conn1.execute(pragma_sql)
        assert conn1.is_pool_clean_for_reuse() is False
        assert conn1.is_pool_clean() is False

    with instance.bind_accepted_projection(head) as handle2:
        conn2 = handle2.typed.connection
        assert isinstance(conn2, MVCCReadConnection)
        conn2.prepare_overlay_base()
        conn2.execute("CREATE TEMP TABLE overlay_probe(x INTEGER)")
        conn2.execute("INSERT INTO overlay_probe VALUES (42)")
        assert [tuple(r) for r in conn2.execute("SELECT x FROM overlay_probe").fetchall()] == [
            (42,)
        ]

    # 2. Request-scoped ProjectionPool path.
    pool = ProjectionPool()
    try:
        h_a = instance.bind_accepted_projection(head)
        pool.adopt(("head", head), h_a, owner=instance)
        conn_a = h_a.typed.connection
        assert isinstance(conn_a, MVCCReadConnection)
        conn_a.cursor().execute(pragma_sql)
        h_a.close()
        assert pool.take(("head", head)) is None

        h_b = instance.bind_accepted_projection(head)
        pool.adopt(("head", head), h_b, owner=instance)
        conn_b = h_b.typed.connection
        assert isinstance(conn_b, MVCCReadConnection)
        conn_b.prepare_overlay_base()
        conn_b.execute("CREATE TEMP TABLE overlay_probe_pool(x INTEGER)")
        assert conn_b.execute("SELECT count(*) FROM overlay_probe_pool").fetchone()[0] == 0
    finally:
        pool.close()


def test_recheck2a_retained_commit_cursor_cursor_executescript_and_scope_trust_epoch(
    tmp_path: Path,
) -> None:
    """Re-Check 2A A1, A4, A6: retained COMMIT cursor, cursor.executescript, scope epoch."""
    import os

    from cruxible_client.contracts.errors import ProjectionIntegrityError
    from cruxible_core.indexes.mvcc import mvcc_database_path

    instance, _owner = seed_write_surface(tmp_path)
    _write(instance, _set(WI1, "title", "before"))
    gen1 = instance.accepted_coordinate()

    # A1: retaining cursor returned by conn.execute("COMMIT") must still read "before".
    with instance.bind_accepted_projection(gen1) as handle1:
        conn1 = handle1.typed.connection
        assert isinstance(conn1, MVCCReadConnection)
        retained_cur = conn1.execute("COMMIT")
        _write(instance, _set(WI1, "title", "after"))
        sql = "SELECT literal_text FROM claims WHERE predicate = ?"
        assert [row[0] for row in conn1.execute(sql, (f"{KIND}.title",)).fetchall()] == ["before"]
        assert [row[0] for row in retained_cur.execute(sql, (f"{KIND}.title",)).fetchall()] == [
            "before"
        ]

    # A6: conn.cursor().executescript("PRAGMA query_only=ON") must poison pool reuse.
    gen2 = instance.accepted_coordinate()
    with instance.bind_accepted_projection(gen2) as handle2:
        conn2 = handle2.typed.connection
        assert isinstance(conn2, MVCCReadConnection)
        conn2.cursor().executescript("PRAGMA query_only=ON")
        assert conn2.is_pool_clean_for_reuse() is False

    # A4: within one projection_scope, same-inode stamp drift must not reuse an epoch-1 handle.
    db_path = mvcc_database_path(instance.root / "projections")
    with instance.projection_scope():
        with instance.bind_accepted_projection(gen1) as hist1:
            hist1_conn = hist1.typed.connection
            assert isinstance(hist1_conn, MVCCReadConnection)
            epoch_before = hist1_conn._trust_epoch  # noqa: SLF001
        st = db_path.stat()
        new_ns = st.st_mtime_ns + 5_000_000_000
        os.utime(db_path, ns=(st.st_atime_ns, new_ns))
        with instance.bind_accepted_projection(gen2) as head_h:
            head_conn = head_h.typed.connection
            assert isinstance(head_conn, MVCCReadConnection)
            assert head_conn._trust_epoch > epoch_before  # noqa: SLF001
        with instance.bind_accepted_projection(gen1) as hist2:
            hist2_conn = hist2.typed.connection
            assert isinstance(hist2_conn, MVCCReadConnection)
            assert hist2_conn is not hist1_conn
            assert hist2_conn._trust_epoch > epoch_before  # noqa: SLF001
        with pytest.raises(ProjectionIntegrityError):
            hist1.require_source_authentication()


def test_concurrent_mvcc_writer_and_reader_no_spurious_trust_invalidation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Concurrent MVCC writes/compaction and bind_accepted_projection never hit false 500s."""
    instance, _owner = seed_write_surface(tmp_path)
    instance.retention = RetentionSettings(generations=4)
    directory = _projections_dir(instance)
    db_path = mvcc_database_path(directory)

    _write(instance, _set(WI1, "title", "seed-0"))
    # Warm known stamp in this process.
    with instance.bind_accepted_projection(instance.accepted_coordinate()) as warmup:
        assert warmup.manifest.git_oid == instance.accepted_coordinate().git_oid
    epoch_start = mvcc_module._current_trust_epoch_by_key(mvcc_module._dir_key(directory))

    # Part 1: Deterministic overlap where a writer has committed WAL bytes but not yet closed
    # conn or called _record_writer_transition, while a reader calls bind_accepted_projection
    # and mvcc_stamp_check concurrently.
    mid_commit_entered = threading.Event()
    release_writer = threading.Event()
    orig_commit = mvcc_module.commit_mvcc_delta

    def pausing_commit(pub_dir: Path, delta: Any, **kwargs: Any) -> Any:
        orig_hook = kwargs.get("crash_hook")

        def hooked(point: str) -> None:
            if orig_hook is not None:
                orig_hook(point)
            if point == "after:mvcc.commit" and not mid_commit_entered.is_set():
                mid_commit_entered.set()
                release_writer.wait(timeout=10.0)

        kwargs["crash_hook"] = hooked
        return orig_commit(pub_dir, delta, **kwargs)

    monkeypatch.setattr(mvcc_module, "commit_mvcc_delta", pausing_commit)
    monkeypatch.setattr("cruxible_core.indexes.serving.commit_mvcc_delta", pausing_commit)

    before_coord = instance.accepted_coordinate()
    writer_errors: list[BaseException] = []
    reader_errors: list[BaseException] = []
    stamp_ok: list[bool] = []

    def run_paused_write() -> None:
        try:
            _write(instance, _set(WI1, "title", "paused-write"))
        except BaseException as exc:
            writer_errors.append(exc)

    def run_concurrent_reader() -> None:
        assert mid_commit_entered.wait(timeout=10.0)
        timer = threading.Timer(0.05, release_writer.set)
        timer.start()
        try:
            stamp_ok.append(mvcc_module.mvcc_stamp_check(directory, db_path))
            with instance.bind_accepted_projection(before_coord) as handle:
                assert handle.manifest.git_oid == before_coord.git_oid
        except BaseException as exc:
            reader_errors.append(exc)
        finally:
            timer.cancel()
            release_writer.set()

    tw = threading.Thread(target=run_paused_write)
    tr = threading.Thread(target=run_concurrent_reader)
    tw.start()
    tr.start()
    tw.join(timeout=15.0)
    tr.join(timeout=15.0)

    monkeypatch.setattr(mvcc_module, "commit_mvcc_delta", orig_commit)
    monkeypatch.setattr("cruxible_core.indexes.serving.commit_mvcc_delta", orig_commit)

    assert writer_errors == []
    assert reader_errors == []
    assert stamp_ok == [True]
    assert mvcc_module._current_trust_epoch_by_key(mvcc_module._dir_key(directory)) == epoch_start

    # Part 2: Sustained concurrent writer + compaction loop vs multi-threaded reader loop.
    stop_readers = threading.Event()
    loop_writer_errors: list[BaseException] = []
    loop_reader_errors: list[BaseException] = []
    reads_completed = [0]
    reads_lock = threading.Lock()

    def writer_loop() -> None:
        try:
            for idx in range(12):
                _write(instance, _set(WI1, "title", f"concurrent-{idx}"))
                if idx % 3 == 0:
                    mvcc_module.compact_mvcc_retired_rows(directory)
        except BaseException as exc:
            loop_writer_errors.append(exc)
        finally:
            stop_readers.set()

    def reader_loop() -> None:
        while not stop_readers.is_set():
            try:
                coord = instance.accepted_coordinate()
                with instance.bind_accepted_projection(coord) as handle:
                    rows = handle.typed.connection.execute(
                        "SELECT literal_text FROM claims WHERE predicate = ?",
                        (f"{KIND}.title",),
                    ).fetchall()
                    assert len(rows) == 1
                with reads_lock:
                    reads_completed[0] += 1
            except BaseException as exc:
                loop_reader_errors.append(exc)
                return

    writer_thread = threading.Thread(target=writer_loop)
    reader_threads = [threading.Thread(target=reader_loop) for _ in range(3)]
    writer_thread.start()
    for thread in reader_threads:
        thread.start()
    writer_thread.join(timeout=30.0)
    stop_readers.set()
    for thread in reader_threads:
        thread.join(timeout=15.0)

    assert loop_writer_errors == []
    assert loop_reader_errors == []
    assert reads_completed[0] > 0
    assert mvcc_module._current_trust_epoch_by_key(mvcc_module._dir_key(directory)) == epoch_start

    # Part 3: Transient same-process trust-epoch advance during attach_sources retries once
    # cleanly, while real external tampering still raises ProjectionIntegrityError.
    head_coord = instance.accepted_coordinate()
    orig_proj_sources = instance._projection_sources
    injected = [False]

    def bump_epoch_once(handle: Any) -> Any:
        if not injected[0]:
            injected[0] = True
            mvcc_module._invalidate_directory_trust(directory)
        return orig_proj_sources(handle)

    monkeypatch.setattr(instance, "_projection_sources", bump_epoch_once)
    with instance.bind_accepted_projection(head_coord) as retried:
        assert retried.manifest.git_oid == head_coord.git_oid
    assert injected == [True]
    monkeypatch.setattr(instance, "_projection_sources", orig_proj_sources)

    # External tampering with no in-process writer still triggers ProjectionIntegrityError.
    raw = sqlite3.connect(db_path)
    try:
        cur = raw.execute(
            "UPDATE _mvcc_claims SET literal_text = 'external-tamper' "
            "WHERE until_gen IS NULL AND literal_text = 'concurrent-11'"
        )
        assert cur.rowcount == 1
        raw.commit()
    finally:
        raw.close()

    with pytest.raises(ProjectionIntegrityError):
        instance.bind_accepted_projection(head_coord)


def test_in_process_writer_exit_stamp_error_cleans_up_and_preserves_body_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exit stamp read failure decrements active writers, invalidates trust, and avoids masking."""
    from cruxible_core.indexes import mvcc as mvcc_module

    directory = tmp_path / "mvcc-dir"
    directory.mkdir()
    db_path = directory / "state.sqlite3"
    db_path.write_bytes(b"placeholder")
    key = mvcc_module._dir_key(directory)
    orig_stamp = mvcc_module.mvcc_file_stamp

    calls = 0

    def fail_on_exit(path: Path) -> Any:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise PermissionError("stat denied on exit")
        return orig_stamp(path)

    epoch_before = mvcc_module._current_trust_epoch_by_key(key)
    monkeypatch.setattr(mvcc_module, "mvcc_file_stamp", fail_on_exit)
    with pytest.raises(RuntimeError, match="writer body failed"):
        with mvcc_module._in_process_writer(directory, db_path):
            assert mvcc_module._ACTIVE_WRITERS.get(key) == 1
            raise RuntimeError("writer body failed")
    assert mvcc_module._ACTIVE_WRITERS.get(key, 0) == 0
    assert key not in mvcc_module._ACTIVE_WRITER_INODE
    assert key not in mvcc_module._KNOWN_STAMPS
    assert mvcc_module._current_trust_epoch_by_key(key) == epoch_before + 1

    # When the writer body succeeds, the exit stamp error still propagates after cleanup.
    calls = 0
    epoch_mid = mvcc_module._current_trust_epoch_by_key(key)
    with pytest.raises(PermissionError, match="stat denied on exit"):
        with mvcc_module._in_process_writer(directory, db_path):
            assert mvcc_module._ACTIVE_WRITERS.get(key) == 1
    assert mvcc_module._ACTIVE_WRITERS.get(key, 0) == 0
    assert key not in mvcc_module._ACTIVE_WRITER_INODE
    assert mvcc_module._current_trust_epoch_by_key(key) == epoch_mid + 1
