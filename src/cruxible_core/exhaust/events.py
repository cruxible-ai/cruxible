"""Bounded, disposable instance wakeup log. No accepted state depends on it."""

from __future__ import annotations

import json
import re
import secrets
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, get_args

import structlog

from cruxible_client.contracts.events import (
    InstanceEventsResponseV1,
    InstanceEventType,
    InstanceEventV1,
)
from cruxible_core.errors import DataValidationError
from cruxible_core.runtime.events_hub import EVENT_HUB
from cruxible_core.storage.preview_fence import is_previewing

if TYPE_CHECKING:
    from cruxible_core.runtime.instance import PlaybillInstance

_CURSOR = re.compile(r"ev1:([0-9a-f]{12}):(0|[1-9][0-9]{0,18})")
_TYPES = frozenset(get_args(InstanceEventType))
_LOG = structlog.get_logger(__name__)


class InstanceEventRing:
    def __init__(self, root: Path, instance_id: str, *, max_events: int = 2000):
        if max_events < 1:
            raise ValueError("max_events must be positive")
        self.path = root / "events.sqlite3"
        self.instance_id = instance_id
        self.max_events = max_events

    @classmethod
    def for_instance(cls, instance: PlaybillInstance) -> InstanceEventRing:
        return cls(
            instance.root / instance.descriptor.storage.exhaust, instance.descriptor.instance_id
        )

    @contextmanager
    def _open(self, *, write: bool) -> Iterator[tuple[sqlite3.Connection, str]]:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with closing(sqlite3.connect(self.path, timeout=2)) as db, db:
            if db.execute("PRAGMA user_version").fetchone()[0] == 0:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("BEGIN IMMEDIATE")
                db.execute("CREATE TABLE IF NOT EXISTS meta(epoch TEXT NOT NULL)")
                db.execute(
                    "INSERT INTO meta SELECT ? WHERE NOT EXISTS (SELECT 1 FROM meta)",
                    (secrets.token_hex(6),),
                )
                db.execute("""CREATE TABLE IF NOT EXISTS events(
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, event_type TEXT, occurred_at TEXT,
                    proposal_id TEXT, generation_git_oid TEXT, actor_principal_id TEXT,
                    summary TEXT, detail_json TEXT)""")
                db.execute("PRAGMA user_version=1")
                db.commit()
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db, db.execute("SELECT epoch FROM meta").fetchone()[0]

    def append(
        self,
        event_type: InstanceEventType,
        *,
        proposal_id: str | None = None,
        generation_git_oid: str | None = None,
        actor_principal_id: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        label = proposal_id or ""
        if label.startswith("sha256:"):
            label = label.removeprefix("sha256:")[:12]
        if generation_git_oid and (not label or event_type == "generation_accepted"):
            label = generation_git_oid[:12]
        actor = f" by {actor_principal_id}" if actor_principal_id else ""
        summary = " ".join(f"{event_type} {label}{actor}".split())[:240]
        with self._open(write=True) as (db, _):
            seq = db.execute(
                "INSERT INTO events VALUES(NULL,?,?,?,?,?,?,?)",
                (
                    event_type,
                    datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                    proposal_id,
                    generation_git_oid,
                    actor_principal_id,
                    summary,
                    json.dumps(detail or {}, allow_nan=False),
                ),
            ).lastrowid
            assert seq is not None
            db.execute("DELETE FROM events WHERE seq <= ?", (seq - self.max_events,))
        EVENT_HUB.notify(self.instance_id)

    def read_after(
        self, after: str | None, *, types: frozenset[str] | None = None, limit: int = 100
    ) -> InstanceEventsResponseV1:
        if types is not None and (not types or not types <= _TYPES):
            raise DataValidationError("Unknown event type. Use an instance event type.")
        parsed = _CURSOR.fullmatch(after) if after is not None else None
        if after is not None and not parsed:
            raise DataValidationError("Invalid event cursor. Omit after to resume from the head.")
        with self._open(write=False) as (db, epoch):
            head = db.execute("SELECT coalesce(max(seq),0) FROM events").fetchone()[0]
            cursor = f"ev1:{epoch}:{head}"
            if parsed is None:
                return InstanceEventsResponseV1(
                    instance_id=self.instance_id, cursor=cursor, events=()
                )
            seq = int(parsed[2])
            oldest = db.execute("SELECT coalesce(min(seq),1) FROM events").fetchone()[0]
            if parsed[1] != epoch or not oldest - 1 <= seq <= head:
                return InstanceEventsResponseV1(
                    instance_id=self.instance_id, cursor=cursor, events=(), resync_required=True
                )
            query = "SELECT * FROM events WHERE seq > ?"
            if types:
                query += " AND event_type IN (" + ",".join("?" for _ in types) + ")"
            db.row_factory = sqlite3.Row
            rows = db.execute(
                query + " ORDER BY seq LIMIT ?", (seq, *(types or ()), limit + 1)
            ).fetchall()
        events = []
        for row in rows[:limit]:
            fields = dict(row)
            events.append(
                InstanceEventV1(
                    instance_id=self.instance_id,
                    cursor=f"ev1:{epoch}:{row['seq']}",
                    detail=json.loads(fields.pop("detail_json")),
                    **fields,
                )
            )
        has_more = len(rows) > limit
        return InstanceEventsResponseV1(
            instance_id=self.instance_id,
            cursor=events[-1].cursor if has_more else cursor,
            events=tuple(events),
            has_more=has_more,
        )


def emit_event(instance: PlaybillInstance, event_type: InstanceEventType, **fields: Any) -> None:
    try:
        if not is_previewing():
            InstanceEventRing.for_instance(instance).append(event_type, **fields)
    except Exception:
        _LOG.warning("instance_event_failed", event_type=event_type, exc_info=True)
