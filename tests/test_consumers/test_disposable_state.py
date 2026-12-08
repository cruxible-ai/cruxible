from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from cruxible_core.consumers.state import DisposableState

_SCHEMA = "CREATE TABLE rows (id INTEGER PRIMARY KEY);"


def test_concurrent_first_opens_of_a_fresh_state_do_not_race(tmp_path: Path) -> None:
    """Orient and next opening one consumer's state for the first time must not collide."""
    instance = SimpleNamespace(
        root=str(tmp_path), descriptor=SimpleNamespace(storage=SimpleNamespace(exhaust="exhaust"))
    )
    errors: list[BaseException] = []
    start = threading.Barrier(8)

    def open_once(index: int) -> None:
        state = DisposableState(f"next/race-{index % 2}", _SCHEMA)
        try:
            start.wait()
            with state.open(instance):
                pass
        except BaseException as exc:  # noqa: BLE001 - collect for the assertion
            errors.append(exc)

    threads = [threading.Thread(target=open_once, args=(i,)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert (tmp_path / "exhaust" / "next" / "race-0" / "state.sqlite3").is_file()


def test_disposable_state_caches_schema_check_and_rebuilds_on_external_tamper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3

    from cruxible_core.consumers import state as state_module

    instance = SimpleNamespace(
        root=str(tmp_path), descriptor=SimpleNamespace(storage=SimpleNamespace(exhaust="exhaust"))
    )
    state = DisposableState("next/cache", _SCHEMA)
    checks = 0
    real_schema_rows = state_module._schema_rows

    def counted(conn: sqlite3.Connection) -> list[tuple[object, ...]]:
        nonlocal checks
        checks += 1
        return real_schema_rows(conn)

    monkeypatch.setattr(state_module, "_schema_rows", counted)
    with state.open(instance) as conn:
        assert conn is not None
        conn.execute("INSERT INTO rows VALUES (1)")
    assert checks == 1

    # Repeated opens against the unchanged file skip sqlite_master schema inspection.
    for _ in range(4):
        with state.open(instance, create=False) as conn:
            assert conn is not None
            assert conn.execute("SELECT id FROM rows").fetchall() == [(1,)]
    assert checks == 1

    # An external schema change updates the file stat and forces a rebuild.
    path = state.path(instance)
    with sqlite3.connect(path) as raw:
        raw.execute("DROP TABLE rows")
        raw.execute("CREATE TABLE wrong (x TEXT)")
    with state.open(instance) as conn:
        assert conn is not None
        assert conn.execute("SELECT id FROM rows").fetchall() == []
    assert checks == 2


def test_consumer_runner_wakes_immediately_from_idle_backoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    from cruxible_core.consumers import runner as runner_module
    from cruxible_core.consumers.runner import ConsumerRunner

    ticks = threading.Event()
    count = 0

    def list_instances() -> tuple[object, ...]:
        nonlocal count
        count += 1
        if count >= 2:
            ticks.set()
        return ()

    monkeypatch.setattr(
        runner_module, "get_registry", lambda: SimpleNamespace(list_instances=list_instances)
    )
    runner = ConsumerRunner(SimpleNamespace(), kinds=())
    runner.start()
    try:
        # Wait for the initial tick, then wake immediately instead of sleeping 1s+.
        deadline = time.monotonic() + 2.0
        while count < 1 and time.monotonic() < deadline:
            time.sleep(0.01)
        t0 = time.monotonic()
        runner.wake()
        assert ticks.wait(timeout=0.5), "ConsumerRunner.wake() did not wake the idle loop"
        assert time.monotonic() - t0 < 0.5
    finally:
        runner.close()


def test_disposable_state_bounds_wal_journal_size_and_checkpoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DisposableState sets journal_size_limit=4 MiB and runs periodic WAL checkpoints."""
    from cruxible_core.consumers import state as state_module
    from cruxible_core.indexes.history.history_index import (
        WORKING_WAL_CHECKPOINT_STRIDE,
        WORKING_WAL_JOURNAL_SIZE_LIMIT,
    )

    instance = SimpleNamespace(
        root=str(tmp_path), descriptor=SimpleNamespace(storage=SimpleNamespace(exhaust="exhaust"))
    )
    state = DisposableState(
        "next/wal_bounds", "CREATE TABLE items (id INTEGER PRIMARY KEY, body TEXT);"
    )
    key = state.path(instance).resolve()

    assert WORKING_WAL_JOURNAL_SIZE_LIMIT == 4 * 1024 * 1024
    assert WORKING_WAL_CHECKPOINT_STRIDE == 16

    with state.open(instance) as conn:
        assert conn is not None
        assert conn.execute("PRAGMA journal_size_limit").fetchone() == (
            WORKING_WAL_JOURNAL_SIZE_LIMIT,
        )
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("INSERT INTO items VALUES (1, ?)", ("x" * 2048,))

    import sqlite3

    wal_path = key.with_name(key.name + "-wal")
    keeper = sqlite3.connect(key, isolation_level=None)
    try:
        keeper.execute("SELECT count(*) FROM items").fetchone()
        monkeypatch.setattr(state_module, "WORKING_WAL_CHECKPOINT_STRIDE", 100)
        for idx in range(2, 10):
            with state.open(instance) as conn:
                assert conn is not None
                conn.execute("INSERT INTO items VALUES (?, ?)", (idx, "x" * 2048))
        assert state._wal_commits[key] == 9
        # Second open connection prevents SQLite from deleting the WAL on close.
        assert wal_path.exists() and wal_path.stat().st_size > 4096

        # Force over-limit branch with a tiny limit and check WAL truncation while open.
        monkeypatch.setattr(state_module, "WORKING_WAL_JOURNAL_SIZE_LIMIT", 1)
        with state.open(instance) as conn:
            assert conn is not None
            conn.execute("PRAGMA journal_size_limit=4096")
            conn.execute("INSERT INTO items VALUES (?, ?)", (10, "y" * 8192))

        assert wal_path.exists() and wal_path.stat().st_size <= 4096
    finally:
        keeper.close()
