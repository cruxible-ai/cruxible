"""Leases outside a queue do not change its lookup cost."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest

from cruxible_core.exhaust import work_leases as store


def test_lease_work_is_keyed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "work.sqlite"
    connect = sqlite3.connect
    steps = 0

    def count() -> int:
        nonlocal steps
        steps += 1
        return 0

    def measure(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        db = connect(*args, **kwargs)
        db.set_progress_handler(count, 1)
        return db

    monkeypatch.setattr(sqlite3, "connect", measure)
    work = []
    for size in (40, 4000):
        with store.reservation(path) as (db, _):
            db.executemany(
                "INSERT OR IGNORE INTO work_leases VALUES (?,'p','2025','9999','token')",
                [(str(i),) for i in range(size)],
            )
        steps = 0
        assert list(store.active_work_leases(path, ["25", "missing"])) == ["25"]
        with store.reservation(path) as (db, instant):
            row = store.current(db, "25", store.stamp(instant))
            assert row.lease and row.lease.principal_id == "p"
            store.replace(db, row)
        work.append(steps)
    assert work[1] <= work[0] * 1.1
