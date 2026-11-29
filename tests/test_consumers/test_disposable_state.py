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
