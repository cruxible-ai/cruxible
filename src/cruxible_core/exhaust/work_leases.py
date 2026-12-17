"""Exclusive work reservations. The clock and the writer lock belong to the daemon."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from itertools import islice
from pathlib import Path

from cruxible_client.contracts.next_reads import WorkLease, WorkLeaseResult

_SCHEMA = """
CREATE TABLE IF NOT EXISTS work_leases (
 item_id TEXT PRIMARY KEY, principal_id TEXT NOT NULL, acquired_at TEXT NOT NULL,
 expires_at TEXT NOT NULL, lease_token TEXT NOT NULL
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS work_leases_expiry ON work_leases(expires_at);
"""


def now() -> datetime:
    return datetime.now(UTC)


def stamp(instant: datetime) -> str:
    return instant.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _expire(db: sqlite3.Connection, at: str) -> None:
    # Even resolved items (which by definition aren't seen on reads) age out.
    db.execute(
        "DELETE FROM work_leases WHERE item_id IN (SELECT item_id FROM work_leases "
        "WHERE expires_at <= ? ORDER BY expires_at LIMIT 16)",
        (at,),
    )


@contextmanager
def reservation(path: Path) -> Iterator[tuple[sqlite3.Connection, datetime]]:
    """Serialize the check and update, sampling time only after acquiring the writer lock."""
    with closing(sqlite3.connect(path, timeout=30)) as db, db:
        db.executescript(_SCHEMA)
        db.execute("BEGIN IMMEDIATE")
        instant = now()
        _expire(db, stamp(instant))
        yield db, instant


def current(db: sqlite3.Connection, item_id: str, at: str) -> WorkLeaseResult:
    row = db.execute(
        "SELECT principal_id, acquired_at, expires_at, lease_token FROM work_leases "
        "WHERE item_id=? AND expires_at>?",
        (item_id, at),
    ).fetchone()
    if row is None:
        return WorkLeaseResult(item_id=item_id)
    return WorkLeaseResult(
        item_id=item_id,
        lease=WorkLease(principal_id=row[0], acquired_at=row[1], expires_at=row[2]),
        lease_token=row[3],
    )


def replace(db: sqlite3.Connection, result: WorkLeaseResult) -> None:
    lease = result.lease
    if lease is None:
        db.execute("DELETE FROM work_leases WHERE item_id=?", (result.item_id,))
    else:
        db.execute(
            "INSERT OR REPLACE INTO work_leases VALUES (?,?,?,?,?)",
            (
                result.item_id,
                lease.principal_id,
                lease.acquired_at,
                lease.expires_at,
                result.lease_token,
            ),
        )


def active_work_leases(path: Path, items: Iterable[str]) -> dict[str, WorkLease]:
    """One snapshot, primary-key seeks on queue IDs only. No store until the first write."""
    if not path.exists():
        return {}
    active: dict[str, WorkLease] = {}
    with closing(sqlite3.connect(path, timeout=30)) as db, db:
        db.execute("BEGIN")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='work_leases'").fetchone():
            return {}  # raced the first writer before schema creation
        at = stamp(now())
        it = iter(items)
        while keys := tuple(islice(it, 500)):
            marks = ",".join("?" for _ in keys)
            for key, holder, start, end in db.execute(
                "SELECT item_id,principal_id,acquired_at,expires_at FROM work_leases "
                f"WHERE item_id IN ({marks})",
                keys,
            ):
                if end > at:
                    active[key] = WorkLease(principal_id=holder, acquired_at=start, expires_at=end)
        if db.execute("SELECT 1 FROM work_leases WHERE expires_at<=? LIMIT 1", (at,)).fetchone():
            db.commit()  # don't upgrade a stale read lock
            _expire(db, at)
    return active
