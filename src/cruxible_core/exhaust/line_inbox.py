"""The Line inbox: retained postings and dispositions, and their rebuildable index.

The journal owns every transition: a ``posted`` batch (what one terminal of one
run posted) and a ``disposition`` (an agent's decision about one item). SQLite
is a disposable projection of that journal, caught up from its last applied
sequence on every open, and never accepted state.

An item is keyed by its dedupe key (payload digest, Line and posting node).
Posting an existing key creates nothing new: it counts the sighting, keeps its
Captures in a bounded window, and keeps the item's status and decision (an
identical re-sighting is not new work; only a new dedupe key is). A posting is
identified by its run, node and item key, so a run that delivers the same
terminal twice (recovery) counts once.

Every read is keyed: an item by id, a page by recency through an index, and the
unread volume per Line from a maintained count -- none of them grows with the
inbox's history.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import sqlite3
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import TypeAdapter

from cruxible_client.contracts.canonical import (
    CanonicalValue,
    Sha256Value,
    canonical_bytes,
    typed_digest,
)
from cruxible_client.contracts.errors import ReadRefusalError
from cruxible_client.contracts.line_inbox import (
    INBOX_ITEM_MAX_BYTES,
    INBOX_RECENT_DISPOSITIONS,
    INBOX_RECENT_SIGHTINGS,
    InboxDisposition,
    InboxItemEnvelope,
    InboxItemStatus,
    InboxSighting,
    inbox_item_id,
    inbox_payload_preview,
)
from cruxible_client.contracts.projection import AcceptedCoordinate
from cruxible_client.contracts.read_values import ShownValue
from cruxible_client.contracts.temporal import format_datetime, parse_datetime
from cruxible_core.exhaust.backends import LocalJournalBackend
from cruxible_core.exhaust.events import emit_event
from cruxible_core.exhaust.payloads import UnavailablePayload, read_payload
from cruxible_core.exhaust.records import (
    LINE_INBOX_JOURNAL_FAMILY,
    JournalStreamIdentityV1,
)
from cruxible_core.exhaust.writer import ProcedureExhaustWriter
from cruxible_core.governance.actor_context import GovernedActorContext
from cruxible_core.indexes.keyset import rows_before
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.storage.cas import BodyAccessContext
from cruxible_core.storage.preview_fence import is_previewing

_LOCK = threading.RLock()
_FENCE = "line-inbox-local-v1"
_PARTITION = "inbox"
_EVENT_TAG = "cruxible-line-inbox-transition-v1"
_DISPOSITION: TypeAdapter[InboxDisposition] = TypeAdapter(InboxDisposition)
_PREVIEW: TypeAdapter[ShownValue] = TypeAdapter(ShownValue)
#: The projection's layout; a projection written under another one is rebuilt
#: from the journal, which it only ever caches.
#: 4: an identical re-sighting keeps its decision; older projections replay once.
#: 5: the activity rows (new items and decisions, by journal position).
#: 6: each posting says whether it made a new item (``created``); a layout-5
#: projection gains the column in place, its earlier rows unknown (NULL).
#: 7: a terminal's posting is one batch (``posting_batches``) citing a run-free
#: body of its items; a layout-6 projection gains the table in place.
#: 8: a batch is one sighting of its group (``inbox_groups``); an item names its
#: group and is not rewritten when the group is sighted again. Gained in place.
#: 9: a group's window keeps only sightings in posting order (out-of-order
#: batches fold into members). A layout-8 projection, which only unreleased
#: builds wrote and which may have lost first/latest sightings, is replayed
#: from the journal; layouts 5-7 gain the group tables in place.
_SCHEMA_VERSION = 9
_TABLES = (
    "progress",
    "items",
    "postings",
    "posting_batches",
    "mixed_postings",
    "inbox_groups",
    "group_status",
    "unread",
    "dispositions",
    "incomplete",
    "activity",
)
#: One terminal's posted items, less the run and instant they were posted at:
#: a terminal posting the same items again cites the body it stored before.
POSTING_ITEMS_BODY = "cruxible-inbox-posting-items-v1"
_BATCH_FIELDS = ("run_id", "node_id", "posted_at")
_SCHEMA = """
CREATE TABLE IF NOT EXISTS incomplete (singleton INTEGER PRIMARY KEY, payload_digest TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS progress (singleton INTEGER PRIMARY KEY, sequence INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS items (
 item_id TEXT PRIMARY KEY, line TEXT NOT NULL, status TEXT NOT NULL, last_seen TEXT NOT NULL,
 envelope TEXT NOT NULL, preview TEXT NOT NULL, payload TEXT NOT NULL,
 group_digest TEXT, group_base INTEGER);
CREATE TABLE IF NOT EXISTS dispositions (
 item_id TEXT NOT NULL, ordinal INTEGER NOT NULL, record TEXT NOT NULL,
 PRIMARY KEY(item_id, ordinal)) WITHOUT ROWID;
-- A partial index also covers items posted before this index existed.
CREATE INDEX IF NOT EXISTS unread_producer
 ON items(json_extract(envelope,'$.first_sighting.run_id')) WHERE status='unread';
-- A mixed batch can introduce a review obligation while re-sighting older
-- unread items. Keep only those additional dependencies, never a row per
-- member on repeated identical batches (which introduce no obligation).
CREATE TABLE IF NOT EXISTS mixed_postings (
 run_id TEXT NOT NULL, item_id TEXT NOT NULL, unread INTEGER NOT NULL,
 PRIMARY KEY(run_id,item_id)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS mixed_unread ON mixed_postings(run_id) WHERE unread=1;
CREATE INDEX IF NOT EXISTS mixed_by_item ON mixed_postings(item_id);
CREATE INDEX IF NOT EXISTS items_recent ON items(last_seen, item_id);
CREATE INDEX IF NOT EXISTS items_status ON items(status, last_seen, item_id);
CREATE INDEX IF NOT EXISTS items_line ON items(line, last_seen, item_id);
CREATE INDEX IF NOT EXISTS items_line_status ON items(line, status, last_seen, item_id);
CREATE INDEX IF NOT EXISTS items_group ON items(group_digest, item_id);
CREATE INDEX IF NOT EXISTS items_ungrouped ON items(group_digest, last_seen, item_id);
CREATE INDEX IF NOT EXISTS items_group_status ON items(group_digest, status, item_id);
-- created: 1 when the posting made a new item, 0 for a re-sighting, NULL when
-- the projection recorded it before it kept the difference.
CREATE TABLE IF NOT EXISTS postings (
 run_id TEXT NOT NULL, node_id TEXT NOT NULL, item_key TEXT NOT NULL, item_id TEXT NOT NULL,
 created INTEGER, PRIMARY KEY(run_id, node_id, item_key)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS unread (line TEXT PRIMARY KEY, count INTEGER NOT NULL);
-- One row per posted batch (one terminal of one run): what makes a recovered
-- delivery count once, and the run's posted and new counts, with no row per
-- item a run re-sighted.
-- One group per distinct batch of items (its run-free items body): each batch
-- is one sighting of its group, kept here once (its count, newest instant and
-- bounded window), never once per item. An item names the group it was last
-- posted in and the group's count when it joined; its envelope as read adds
-- the group's sightings since (``_effective``).
CREATE TABLE IF NOT EXISTS inbox_groups (
 group_digest TEXT PRIMARY KEY, line TEXT NOT NULL, last_seen TEXT NOT NULL,
 occurrences INTEGER NOT NULL, recent TEXT NOT NULL) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS groups_recent ON inbox_groups(last_seen, group_digest);
CREATE INDEX IF NOT EXISTS groups_line ON inbox_groups(line, last_seen, group_digest);
-- How many of each group's items hold each status, with the group's newest
-- instant: a status-filtered page walks only groups holding that status.
CREATE TABLE IF NOT EXISTS group_status (
 group_digest TEXT NOT NULL, status TEXT NOT NULL, line TEXT NOT NULL,
 members INTEGER NOT NULL, last_seen TEXT NOT NULL,
 PRIMARY KEY(group_digest, status)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS group_status_recent ON group_status(status, last_seen, group_digest);
CREATE INDEX IF NOT EXISTS group_status_line
 ON group_status(line, status, last_seen, group_digest);
CREATE TABLE IF NOT EXISTS posting_batches (
 run_id TEXT NOT NULL, node_id TEXT NOT NULL, items INTEGER NOT NULL, created INTEGER NOT NULL,
 PRIMARY KEY(run_id, node_id)) WITHOUT ROWID;
-- What the activity feed lists: each new item and each decision, by journal
-- position (a posting batch's items in order), newest first through activity_recent.
CREATE TABLE IF NOT EXISTS activity (
 sequence INTEGER NOT NULL, ordinal INTEGER NOT NULL, at TEXT NOT NULL, event TEXT NOT NULL,
 fields TEXT NOT NULL, PRIMARY KEY(sequence, ordinal)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS activity_recent ON activity(at, sequence, ordinal);
"""


class InboxUnavailable(ReadRefusalError):
    """An inbox prerequisite was lost; neither reads nor writes may assume completeness."""

    def __init__(self, payload_digest: str) -> None:
        self.payload = UnavailablePayload(payload_digest)
        super().__init__(
            "cruxible.inbox.unavailable",
            "Inbox journal payload is unavailable; its projection is incomplete",
            http_status=409,
            repair_line="Restore the payload and rebuild the inbox projection",
            context={"availability": "unavailable", "payload_digest": payload_digest},
        )


class InboxItemNotFound(LookupError):
    """No inbox item has this id, or a selector prefix names none or several."""

    def __init__(self, selector: str, *, ambiguous: bool = False) -> None:
        super().__init__(selector)
        self.selector = selector
        self.ambiguous = ambiguous


@dataclass(frozen=True)
class InboxActivity:
    """One inbox transition the activity feed lists, at its journal position.

    ``event`` is ``inbox_posted`` (a new item), ``inbox_disposed`` or
    ``record_unavailable`` (the lost payload the inbox stopped at); ``fields``
    are that event's own. ``ordinal`` orders the items of one posting.
    """

    position: int
    ordinal: int
    recorded_at: str
    event: str
    fields: dict[str, Any]


def _note_activity(
    conn: sqlite3.Connection,
    position: tuple[int, int],
    at: str,
    event: str,
    fields: dict[str, Any],
) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO activity VALUES(?,?,?,?,?)",
        (*position, at, event, canonical_bytes(fields).decode("utf-8")),
    )


@dataclass(frozen=True)
class InboxPosting:
    """One item one terminal of one run posts, with what the daemon attached to it."""

    line: str
    procedure: str
    procedure_artifact_digest: str
    run_id: str
    node_id: str
    item_key: str
    payload: CanonicalValue
    source_capture_digests: tuple[str, ...]
    posted_at: datetime
    #: What the item's dedupe key reads, when its terminal declares a
    #: dedupe_key (those fields of the payload); absent, the whole payload.
    dedupe_payload: CanonicalValue | None = None
    #: A core finding may dedupe across its producing nodes while keeping their attribution.
    dedupe_node_id: str | None = None
    #: Core diagnostic findings are posted only once, including across runs.
    only_if_new: bool = False


@dataclass(frozen=True)
class StoredInboxItem:
    """One item whole: its payload and its most recent dispositions, newest first."""

    envelope: InboxItemEnvelope
    payload: CanonicalValue
    recent_dispositions: tuple[InboxDisposition, ...]


@dataclass(frozen=True)
class InboxPageEntry:
    """One listed item: its envelope and the bounded preview made when it was posted."""

    envelope: InboxItemEnvelope
    preview: ShownValue


def _sighting_order(sighting: InboxSighting) -> tuple[datetime, str]:
    return sighting.posted_at, sighting.run_id


def _instant(value: str) -> datetime:
    parsed = parse_datetime(value)
    if parsed is None:
        raise ValueError("Line inbox transition carries no instant")
    return parsed


def inbox_payload_digest(payload: CanonicalValue) -> str:
    return "sha256:" + hashlib.sha256(canonical_bytes(payload)).hexdigest()


def inbox_dedupe_key(*, line: str, node_id: str, payload_digest: str) -> str:
    """The item a posting lands in: the same payload, from the same terminal of the same Line.

    Evidence is not part of it. A Line that re-reads its source gets a new
    Capture every run, so a key over the Captures would post the same finding
    again on every tick; each sighting keeps its own Captures instead. The node
    is part of it: two ``post_inbox`` terminals of one Procedure are two
    authored reasons to post, and the same payload under each is a different
    message to whoever judges it.
    """

    return typed_digest(
        Sha256Value,
        "cruxible-line-inbox-dedupe-v1",
        {"line": line, "node_id": node_id, "payload_digest": payload_digest},
    ).tagged


def inbox_root(instance: PlaybillInstance) -> Path:
    return instance.root / instance.descriptor.storage.exhaust / "line-inbox"


def _encode_cursor(last_seen: str, group: str, item_id: str) -> str:
    return base64.urlsafe_b64encode(canonical_bytes([last_seen, group, item_id])).decode("ascii")


def decode_inbox_cursor(cursor: str) -> tuple[str, str, str]:
    try:
        value = json.loads(base64.urlsafe_b64decode(cursor.encode("ascii")))
    except (ValueError, binascii.Error, UnicodeError) as exc:
        raise ValueError("inbox cursor is not one this list returned") from exc
    if (
        not isinstance(value, list)
        or len(value) != 3
        or not all(isinstance(item, str) for item in value)
    ):
        raise ValueError("inbox cursor is not one this list returned")
    return value[0], value[1], value[2]


class LineInboxStore:
    """The Line inbox journal and its disposable SQLite projection.

    Inside a preview (``previewing()``) the store writes nothing: the projection
    is an in-memory copy of the one on disk, and a transition is applied to that
    copy only, never appended to the journal.
    """

    def __init__(self, instance: PlaybillInstance):
        self.instance = instance
        self.root = inbox_root(instance)
        self.path = self.root / "inbox.sqlite3"
        self.stream = JournalStreamIdentityV1(
            instance_id=instance.descriptor.instance_id,
            journal_family=LINE_INBOX_JOURNAL_FAMILY,
            stream_id="inbox",
        )
        self._preview_sequence = 0

    def _journal(self, *, create: bool) -> LocalJournalBackend | None:
        if create and not is_previewing():
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        return LocalJournalBackend(self.root) if self.root.is_dir() else None

    def _open_projection(self) -> sqlite3.Connection:
        if not is_previewing() and self.root.is_dir():
            return sqlite3.connect(self.path)
        conn = sqlite3.connect(":memory:")
        if self.path.is_file():
            source = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True)
            try:
                source.backup(conn)
            finally:
                source.close()
        return conn

    @contextmanager
    def locked(self, *, create: bool = False) -> Iterator[sqlite3.Connection]:
        """The projection, caught up from the journal; ``create`` makes the store's root."""

        with _LOCK:
            journal = self._journal(create=create)
            if self.path.is_symlink():
                raise ValueError("inbox projection must be a regular file")
            conn = self._open_projection()
            conn.row_factory = sqlite3.Row
            try:
                version = conn.execute("PRAGMA user_version").fetchone()[0]
                if version == 5:
                    # Additive: keep the projection rather than replay the journal.
                    self._add_created_column(conn)
                elif version in (6, 7):
                    # Additive: the group columns; new tables are created below.
                    self._add_group_columns(conn)
                    conn.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")
                elif version != _SCHEMA_VERSION:
                    # Disposable: drop it and replay the journal from the start.
                    for table in _TABLES:
                        conn.execute(f"DROP TABLE IF EXISTS {table}")
                    conn.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")
                conn.executescript(_SCHEMA)
                missing = conn.execute(
                    "SELECT payload_digest FROM incomplete WHERE singleton=1"
                ).fetchone()
                if missing is not None:
                    raise InboxUnavailable(missing[0])
                row = conn.execute("SELECT sequence FROM progress WHERE singleton=1").fetchone()
                start = row[0] + 1 if row else 1
                self._preview_sequence = start - 1
                for stored in (
                    ()
                    if journal is None
                    else journal.select_records(
                        self.stream, partition_id=_PARTITION, first_sequence=start
                    )
                ):
                    payload = read_payload(
                        self.instance.body_store(),
                        stored.record.payload_digest,
                        access=BodyAccessContext(
                            principal_id="line-inbox-projection", can_read_body=True
                        ),
                    )
                    at = str(format_datetime(stored.record.recorded_at))
                    if isinstance(payload, UnavailablePayload):
                        # Stop before applying any dependents. Persist a single
                        # incomplete marker so warm reads never scan the tail
                        # or claim a complete projection from the surviving rows.
                        conn.execute(
                            "INSERT OR REPLACE INTO incomplete VALUES(1,?)", (payload.digest,)
                        )
                        _note_activity(
                            conn, (stored.record.sequence, 0), at, "record_unavailable", {}
                        )
                        conn.commit()
                        raise InboxUnavailable(payload.digest)
                    if not isinstance(payload, dict) or payload.get("tag") != _EVENT_TAG:
                        raise ValueError("invalid Line inbox transition")
                    self._apply(conn, payload, stored.record.sequence, at)
                    self._preview_sequence = stored.record.sequence
                conn.commit()
                yield conn
                conn.commit()
            finally:
                conn.close()

    @staticmethod
    def _add_created_column(conn: sqlite3.Connection) -> None:
        """Layout 5 to 6 in one transaction: the column and the version move together.

        Idempotent as well: a column an earlier stopped upgrade left behind is
        kept, not added twice.
        """

        conn.execute("BEGIN IMMEDIATE")
        try:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(postings)")}
            if "created" not in columns:
                conn.execute("ALTER TABLE postings ADD COLUMN created INTEGER")
            LineInboxStore._add_group_columns(conn)
            conn.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")
        except BaseException:
            conn.rollback()
            raise
        conn.commit()

    @staticmethod
    def _add_group_columns(conn: sqlite3.Connection) -> None:
        """An item's group and the group's count when it joined (idempotent)."""

        columns = {row[1] for row in conn.execute("PRAGMA table_info(items)")}
        if columns and "group_digest" not in columns:
            conn.execute("ALTER TABLE items ADD COLUMN group_digest TEXT")
        if columns and "group_base" not in columns:
            conn.execute("ALTER TABLE items ADD COLUMN group_base INTEGER")

    # -- projection --------------------------------------------------------

    def _apply(
        self, conn: sqlite3.Connection, event: dict[str, Any], sequence: int, at: str
    ) -> None:
        kind, data = event["kind"], event["data"]
        if kind == "posted" and "items_digest" in data:
            items = self._batch_items(data)
            if conn.execute(
                "SELECT 1 FROM posting_batches WHERE run_id=? AND node_id=?",
                (data["run_id"], data["node_id"]),
            ).fetchone():
                items = []  # The same run delivered this terminal already.
            created = 0
            group = str(data["items_digest"])
            held = self._group(conn, group)
            joined = (0 if held is None else held[0]) + 1
            group_seen = conn.execute(
                "SELECT last_seen FROM inbox_groups WHERE group_digest=?", (group,)
            ).fetchone()
            # A recovered batch posted before the group's latest sighting
            # (F-006) is folded into each member's own envelope instead: the
            # group's window then only ever holds sightings in posting order,
            # so its newest entries and an item's first sighting stay exact.
            # Paid once per out-of-order batch, sized by that batch.
            backdated = group_seen is not None and _instant(data["posted_at"]) < _instant(
                group_seen[0]
            )
            if items:
                # The batch is one sighting of its group: one row, not one per
                # item. The newest sightings are kept by the group's own count
                # (``n``): an item reads those after the count it joined at.
                window = (
                    list(held[1])
                    if backdated and held is not None
                    else [
                        {"n": joined, "run_id": data["run_id"], "posted_at": data["posted_at"]},
                        *([] if held is None else held[1]),
                    ][:INBOX_RECENT_SIGHTINGS]
                )
                seen = (
                    str(group_seen[0])
                    if backdated and group_seen is not None
                    else format_datetime(_instant(data["posted_at"]))
                )
                conn.execute(
                    "INSERT OR REPLACE INTO inbox_groups VALUES(?,?,?,?,?)",
                    (group, items[0]["line"], seen, joined, json.dumps(window, sort_keys=True)),
                )
                conn.execute(
                    "UPDATE group_status SET last_seen=? WHERE group_digest=?", (seen, group)
                )
            for ordinal, posting in enumerate(items):
                if backdated and self._sight_member(conn, posting, group=group, joined=joined):
                    continue
                if self._apply_posting(conn, posting, batch=True, group=(group, joined)):
                    created += 1
                    _note_activity(
                        conn,
                        (sequence, ordinal),
                        at,
                        "inbox_posted",
                        {
                            "item": posting["item_id"],
                            "line": posting["line"],
                            "procedure": posting["procedure"],
                            "run": posting["run_id"],
                        },
                    )
            if 0 < created < len(items):
                conn.executemany(
                    "INSERT OR IGNORE INTO mixed_postings SELECT ?, item_id, 1 FROM items "
                    "WHERE item_id=? AND status='unread' "
                    "AND json_extract(envelope,'$.first_sighting.run_id') != ?",
                    ((data["run_id"], item["item_id"], data["run_id"]) for item in items),
                )
            if items:
                conn.execute(
                    "INSERT INTO posting_batches VALUES(?,?,?,?)",
                    (data["run_id"], data["node_id"], len(items), created),
                )

        elif kind == "posted":
            for ordinal, posting in enumerate(data["items"]):
                if self._apply_posting(conn, posting):
                    _note_activity(
                        conn,
                        (sequence, ordinal),
                        at,
                        "inbox_posted",
                        {
                            "item": posting["item_id"],
                            "line": posting["line"],
                            "procedure": posting["procedure"],
                            "run": posting["run_id"],
                        },
                    )
        elif kind == "disposition":
            line = self._apply_disposition(conn, data)
            _note_activity(
                conn,
                (sequence, 0),
                at,
                "inbox_disposed",
                {
                    "item": data["item_id"],
                    "line": line,
                    "disposition": data["disposition"]["disposition"],
                },
            )
        else:
            raise ValueError("unknown Line inbox transition")
        conn.execute("INSERT OR REPLACE INTO progress VALUES(1,?)", (sequence,))

    @staticmethod
    def _bump_unread(conn: sqlite3.Connection, line: str, delta: int) -> None:
        conn.execute(
            "INSERT INTO unread(line,count) VALUES(?,?) "
            "ON CONFLICT(line) DO UPDATE SET count=count+excluded.count",
            (line, delta),
        )
        conn.execute("DELETE FROM unread WHERE line=? AND count<=0", (line,))

    def _batch_items(self, data: dict[str, Any]) -> list[dict[str, Any]]:
        """A batch's items, each with the run, node and instant the batch names."""

        content = self.instance.body_store().read(
            str(data["items_digest"]),
            access=BodyAccessContext(principal_id="line-inbox-projection", can_read_body=True),
        )
        body = json.loads(content)
        if (
            not isinstance(body, dict)
            or body.get("tag") != POSTING_ITEMS_BODY
            or canonical_bytes(body) != content
            or len(body["items"]) != data["count"]
        ):
            raise ValueError("invalid Line inbox posting batch")
        shared: dict[str, Any] = {field: data[field] for field in _BATCH_FIELDS}
        if "captures" in body:
            shared["source_capture_digests"] = body["captures"]
        return [{**item, **shared} for item in body["items"]]

    @staticmethod
    def _group(conn: sqlite3.Connection, digest: str) -> tuple[int, list[dict[str, Any]]] | None:
        row = conn.execute(
            "SELECT occurrences,recent FROM inbox_groups WHERE group_digest=?", (digest,)
        ).fetchone()
        return None if row is None else (int(row[0]), json.loads(row[1]))

    def _effective(
        self, conn: sqlite3.Connection, envelope: str, group: str | None, base: int | None
    ) -> InboxItemEnvelope:
        """An item's envelope as read: its stored one, plus its group's sightings since it joined.

        Each such sighting stands on the Captures the item's own joining
        sighting did (the group is one items body, Captures included). An item
        with no sighting since it joined reads its stored envelope, and the
        group's window is not decoded.
        """

        current = InboxItemEnvelope.model_validate_json(envelope)
        if group is None or base is None:
            return current
        counted = conn.execute(
            "SELECT occurrences FROM inbox_groups WHERE group_digest=?", (group,)
        ).fetchone()
        since = 0 if counted is None else int(counted[0]) - base
        if since <= 0:
            return current
        held = self._group(conn, group)
        assert held is not None
        captures = current.recent_sightings[0].source_capture_digests
        sightings = [
            InboxSighting(
                run_id=item["run_id"],
                posted_at=_instant(item["posted_at"]),
                source_capture_digests=captures,
            )
            for item in held[1]
            if int(item["n"]) > base
        ]
        recent = sorted((*current.recent_sightings, *sightings), key=_sighting_order, reverse=True)[
            :INBOX_RECENT_SIGHTINGS
        ]
        first = min((current.first_sighting, *sightings), key=_sighting_order)
        return InboxItemEnvelope.model_validate(
            {
                **current.model_dump(),
                "occurrences": current.occurrences + since,
                "first_sighting": first.model_dump(),
                "recent_sightings": [item.model_dump() for item in recent],
                "recurred_since_disposition": current.recurred_since_disposition
                + (since if current.disposition is not None else 0),
            }
        )

    @staticmethod
    def _count_status(conn: sqlite3.Connection, group: str | None, status: str, delta: int) -> None:
        """Move one item of ``group`` into (+1) or out of (-1) ``status``'s count."""

        if group is None:
            return
        seen = conn.execute(
            "SELECT last_seen,line FROM inbox_groups WHERE group_digest=?", (group,)
        ).fetchone()
        conn.execute(
            "INSERT INTO group_status VALUES(?,?,?,?,?) ON CONFLICT(group_digest,status) "
            "DO UPDATE SET members=members+excluded.members",
            (
                group,
                status,
                "" if seen is None else seen[1],
                delta,
                "" if seen is None else seen[0],
            ),
        )
        conn.execute(
            "DELETE FROM group_status WHERE group_digest=? AND status=? AND members<=0",
            (group, status),
        )

    def _read_envelope(self, conn: sqlite3.Connection, item_id: str) -> InboxItemEnvelope | None:
        row = conn.execute(
            "SELECT envelope,group_digest,group_base FROM items WHERE item_id=?", (item_id,)
        ).fetchone()
        return None if row is None else self._effective(conn, row[0], row[1], row[2])

    def _fold(self, conn: sqlite3.Connection, item_id: str) -> None:
        """Write an item's group sightings into its own envelope (before it changes)."""

        row = conn.execute(
            "SELECT envelope,group_digest,group_base FROM items WHERE item_id=?", (item_id,)
        ).fetchone()
        if row is None or row[1] is None:
            return
        held = self._group(conn, row[1])
        effective = self._effective(conn, row[0], row[1], row[2])
        conn.execute(
            "UPDATE items SET envelope=?,last_seen=?,group_base=? WHERE item_id=?",
            (
                effective.model_dump_json(),
                format_datetime(effective.last_sighting.posted_at),
                row[2] if held is None else held[0],
                item_id,
            ),
        )

    @staticmethod
    def _first_sighting(
        conn: sqlite3.Connection, current: InboxItemEnvelope, sighting: InboxSighting
    ) -> InboxSighting:
        first = min(current.first_sighting, sighting, key=_sighting_order)
        if first != current.first_sighting and current.status == "unread":
            # Recovery can move the earliest sighting backwards. Keep the
            # displaced producer waiting on this item until its disposition.
            conn.execute(
                "INSERT OR IGNORE INTO mixed_postings VALUES(?,?,1)",
                (current.first_sighting.run_id, current.item_id),
            )
        return first

    def _sight_member(
        self, conn: sqlite3.Connection, posting: dict[str, Any], *, group: str, joined: int
    ) -> bool:
        """Fold an out-of-order sighting into a group member's own envelope (F-006).

        The member's group sightings so far are folded in first (counting this
        one: the group's count includes it), then this one's instant is applied
        by when its run posted; its base moves to the group's new count, so the
        group's window is never read for it. False when the
        item is not a member of ``group`` (the ordinary path applies it).
        """

        item_id = posting["item_id"]
        member = conn.execute(
            "SELECT group_digest FROM items WHERE item_id=?", (item_id,)
        ).fetchone()
        if member is None or member[0] != group:
            return False
        self._fold(conn, item_id)
        row = conn.execute("SELECT envelope FROM items WHERE item_id=?", (item_id,)).fetchone()
        current = InboxItemEnvelope.model_validate_json(row[0])
        sighting = InboxSighting(
            run_id=posting["run_id"],
            posted_at=_instant(posting["posted_at"]),
            source_capture_digests=tuple(posting["source_capture_digests"]),
        )
        recent = sorted((*current.recent_sightings, sighting), key=_sighting_order, reverse=True)[
            :INBOX_RECENT_SIGHTINGS
        ]
        # The fold counted this sighting already (the group's count includes
        # it); only its instant is folded here.
        updated = InboxItemEnvelope.model_validate(
            {
                **current.model_dump(),
                "first_sighting": self._first_sighting(conn, current, sighting).model_dump(),
                "recent_sightings": [item.model_dump() for item in recent],
            }
        )
        conn.execute(
            "UPDATE items SET envelope=?,last_seen=?,group_base=? WHERE item_id=?",
            (
                updated.model_dump_json(),
                format_datetime(updated.last_sighting.posted_at),
                joined,
                item_id,
            ),
        )
        return True

    def _apply_posting(
        self,
        conn: sqlite3.Connection,
        posting: dict[str, Any],
        *,
        batch: bool = False,
        group: tuple[str, int] | None = None,
    ) -> bool:
        """Apply one posting; ``True`` when it made a new item, not a sighting of one.

        A posting of a batch (``batch``) writes no posting row: its batch's row
        is what makes a redelivery count once. An item already in the batch's
        ``group`` is not touched: the group's one sighting row counts it. An
        item new to the group has its earlier sightings folded in first, then
        joins the group.
        """

        item_id = posting["item_id"]
        if group is not None:
            member = conn.execute(
                "SELECT group_digest,status FROM items WHERE item_id=?", (item_id,)
            ).fetchone()
            if member is not None and member[0] == group[0]:
                return False  # sighted through its group's one row
            if member is not None:
                self._fold(conn, item_id)
                self._count_status(conn, member[0], member[1], -1)
                self._count_status(conn, group[0], member[1], 1)
        row = conn.execute(
            "SELECT envelope,status FROM items WHERE item_id=?", (item_id,)
        ).fetchone()
        if not batch:
            # The posting row keeps what applying it learns: a new item or a sighting.
            cursor = conn.execute(
                "INSERT OR IGNORE INTO postings VALUES(?,?,?,?,?)",
                (
                    posting["run_id"],
                    posting["node_id"],
                    posting["item_key"],
                    item_id,
                    int(row is None),
                ),
            )
            if cursor.rowcount == 0:
                return False  # The same run delivered this item already.
        sighting = InboxSighting(
            run_id=posting["run_id"],
            posted_at=_instant(posting["posted_at"]),
            source_capture_digests=tuple(posting["source_capture_digests"]),
        )
        if row is None:
            envelope = InboxItemEnvelope(
                item_id=item_id,
                status="unread",
                line=posting["line"],
                procedure=posting["procedure"],
                procedure_artifact_digest=posting["procedure_artifact_digest"],
                node_id=posting["node_id"],
                occurrences=1,
                first_sighting=sighting,
                recent_sightings=(sighting,),
                dedupe_key=posting["dedupe_key"],
                payload_digest=posting["payload_digest"],
                payload_bytes=len(canonical_bytes(posting["payload"])),
            )
            conn.execute(
                "INSERT INTO items(item_id,line,status,last_seen,envelope,preview,payload) "
                "VALUES(?,?,?,?,?,?,?)",
                (
                    item_id,
                    envelope.line,
                    "unread",
                    format_datetime(sighting.posted_at),
                    envelope.model_dump_json(),
                    # The list reads this bounded preview, never the whole payload.
                    _PREVIEW.dump_json(inbox_payload_preview(posting["payload"])).decode(),
                    canonical_bytes(posting["payload"]).decode("utf-8"),
                ),
            )
            self._bump_unread(conn, envelope.line, 1)
            if group is not None:
                conn.execute(
                    "UPDATE items SET group_digest=?,group_base=? WHERE item_id=?",
                    (*group, item_id),
                )
                self._count_status(conn, group[0], "unread", 1)
            return True
        current = InboxItemEnvelope.model_validate_json(row["envelope"])
        # A sighting may land out of order (a recovered run); the first and the
        # bounded recent window are kept by when each run posted.
        recent = sorted((*current.recent_sightings, sighting), key=_sighting_order, reverse=True)[
            :INBOX_RECENT_SIGHTINGS
        ]
        first = self._first_sighting(conn, current, sighting)
        # An identical re-sighting is counted and keeps its decision: the same
        # dedupe key is the same payload, so re-judging it would scale with
        # the run count, not with what changed. Only a new key is new work.
        updated = InboxItemEnvelope.model_validate(
            {
                **current.model_dump(),
                "occurrences": current.occurrences + 1,
                "first_sighting": first.model_dump(),
                "recent_sightings": [item.model_dump() for item in recent],
                "recurred_since_disposition": current.recurred_since_disposition
                + (current.disposition is not None),
            }
        )
        conn.execute(
            "UPDATE items SET last_seen=?,envelope=?,group_digest=?,group_base=? WHERE item_id=?",
            (
                format_datetime(updated.last_sighting.posted_at),
                updated.model_dump_json(),
                None if group is None else group[0],
                None if group is None else group[1],
                item_id,
            ),
        )
        return False

    def _apply_disposition(self, conn: sqlite3.Connection, data: dict[str, Any]) -> str:
        """Record one decision: the current one in the envelope, each as its own row.

        Returns the item's Line.
        """

        item_id = data["item_id"]
        disposition = _DISPOSITION.validate_python(data["disposition"])
        self._fold(conn, item_id)
        row = conn.execute(
            "SELECT envelope,status FROM items WHERE item_id=?", (item_id,)
        ).fetchone()
        if row is None:
            raise ValueError("Line inbox disposition names no posted item")
        current = InboxItemEnvelope.model_validate_json(row["envelope"])
        updated = InboxItemEnvelope.model_validate(
            {
                **current.model_dump(),
                "status": disposition.disposition,
                "disposition": disposition.model_dump(),
                "disposition_count": current.disposition_count + 1,
                "recurred_since_disposition": 0,
            }
        )
        conn.execute(
            "INSERT INTO dispositions VALUES(?,?,?)",
            (item_id, updated.disposition_count, disposition.model_dump_json()),
        )
        conn.execute(
            "UPDATE items SET status=?,envelope=? WHERE item_id=?",
            (disposition.disposition, updated.model_dump_json(), item_id),
        )
        member = conn.execute(
            "SELECT group_digest FROM items WHERE item_id=?", (item_id,)
        ).fetchone()
        if (
            member is not None
            and member[0] is not None
            and row["status"] != disposition.disposition
        ):
            self._count_status(conn, member[0], row["status"], -1)
            self._count_status(conn, member[0], disposition.disposition, 1)
        if row["status"] == "unread":
            self._bump_unread(conn, current.line, -1)
            conn.execute("UPDATE mixed_postings SET unread=0 WHERE item_id=?", (item_id,))
        return current.line

    # -- writes ------------------------------------------------------------

    def _append(
        self,
        conn: sqlite3.Connection,
        kind: str,
        data: dict[str, Any],
        *,
        actor: GovernedActorContext,
        now: datetime,
        coordinate: AcceptedCoordinate,
    ) -> None:
        event = {"tag": _EVENT_TAG, "kind": kind, "data": data}
        if is_previewing():
            self._preview_sequence += 1
            self._apply(conn, event, self._preview_sequence, str(format_datetime(now)))
            return
        journal = self._journal(create=True)
        assert journal is not None
        from cruxible_core.storage.material_reservations import ProcedureMaterialReservationStore

        bodies = self.instance.body_store()
        ProcedureMaterialReservationStore(bodies.reservation_root).recover_run_material(
            lambda reservation: journal.select_records(
                self.stream,
                event_kind="line_inbox_transition",
                payload_digest=reservation.body_digest,
            ),
            bodies=bodies,
            intended_event_kinds=frozenset({"line_inbox_transition"}),
        )
        head = journal.read_head(self.stream, _PARTITION)
        journal.activate_writer(self.stream, _PARTITION, fencing_token=_FENCE, expected_head=head)
        stored = ProcedureExhaustWriter(
            journal=journal, bodies=bodies, fencing_token=_FENCE
        ).append(
            stream=self.stream,
            partition_id=_PARTITION,
            event_kind="line_inbox_transition",
            accepted_coordinate=coordinate,
            definition_digest=self.stream.identity_digest,
            actor_context=actor,
            recorded_at=now,
            payload=event,
            expected_head=head,
        )
        self._apply(
            conn, event, stored.record.sequence, str(format_datetime(stored.record.recorded_at))
        )
        conn.commit()

    def post(
        self,
        postings: Sequence[InboxPosting],
        *,
        actor: GovernedActorContext,
        now: datetime,
        coordinate: AcceptedCoordinate,
    ) -> tuple[str, ...]:
        """Post one terminal's items; return each one's dedupe key, in order.

        A posting this run already delivered is not journaled again.
        """

        keys: list[str] = []
        fresh: list[dict[str, Any]] = []
        new_items: set[str] = set()
        with self.locked(create=True) as conn:
            for posting in postings:
                size = len(canonical_bytes(posting.payload))
                if size > INBOX_ITEM_MAX_BYTES:
                    raise ValueError(
                        f"an inbox item may be at most {INBOX_ITEM_MAX_BYTES} canonical bytes, "
                        f"not {size}"
                    )
                payload_digest = inbox_payload_digest(posting.payload)
                captures = tuple(sorted(set(posting.source_capture_digests)))
                key = inbox_dedupe_key(
                    line=posting.line,
                    node_id=posting.dedupe_node_id or posting.node_id,
                    payload_digest=(
                        payload_digest
                        if posting.dedupe_payload is None
                        else inbox_payload_digest(posting.dedupe_payload)
                    ),
                )
                keys.append(key)
                item_id = inbox_item_id(key)
                if posting.only_if_new and (
                    item_id in new_items
                    or conn.execute("SELECT 1 FROM items WHERE item_id=?", (item_id,)).fetchone()
                    is not None
                ):
                    continue
                seen = conn.execute(
                    "SELECT 1 FROM postings WHERE run_id=? AND node_id=? AND item_key=? "
                    "UNION ALL SELECT 1 FROM posting_batches WHERE run_id=? AND node_id=?",
                    (
                        posting.run_id,
                        posting.node_id,
                        posting.item_key,
                        posting.run_id,
                        posting.node_id,
                    ),
                ).fetchone()
                if seen is not None:
                    continue
                new_items.add(item_id)
                fresh.append(
                    {
                        "item_id": inbox_item_id(key),
                        "dedupe_key": key,
                        "payload_digest": payload_digest,
                        "payload": posting.payload,
                        "line": posting.line,
                        "procedure": posting.procedure,
                        "procedure_artifact_digest": posting.procedure_artifact_digest,
                        "run_id": posting.run_id,
                        "node_id": posting.node_id,
                        "item_key": posting.item_key,
                        "posted_at": format_datetime(posting.posted_at),
                        "source_capture_digests": list(captures),
                    }
                )
            if fresh:
                self._append(
                    conn,
                    "posted",
                    self._posted_data(fresh),
                    actor=actor,
                    now=now,
                    coordinate=coordinate,
                )
        if fresh:
            emit_event(
                self.instance,
                "inbox_added",
                actor_principal_id=actor.actor_id,
                detail={"item_id": fresh[0]["item_id"], "count": len(fresh)},
            )
        return tuple(keys)

    def _posted_data(self, fresh: list[dict[str, Any]]) -> dict[str, Any]:
        """One terminal's posting: a batch citing its items as a run-free body.

        The items one terminal of one run posts share the run, node and
        instant; less those, a terminal posting the same items again (an
        unchanged run re-sighting them) reproduces the body it stored before,
        and the journal record is the batch alone. Postings that do not share
        them are journaled inline, as before.
        """

        shared = {field: fresh[0][field] for field in _BATCH_FIELDS}
        if any(item[field] != shared[field] for item in fresh for field in _BATCH_FIELDS):
            return {"items": fresh}
        # Findings routed from one run all stand on the Captures it decoded:
        # that list is held once for the batch, not once per item.
        captures = fresh[0]["source_capture_digests"]
        common = all(item["source_capture_digests"] == captures for item in fresh)
        omitted = (*_BATCH_FIELDS, "source_capture_digests") if common else _BATCH_FIELDS
        body = canonical_bytes(
            {
                "tag": POSTING_ITEMS_BODY,
                **({"captures": captures} if common else {}),
                "items": [
                    {key: value for key, value in item.items() if key not in omitted}
                    for item in fresh
                ],
            }
        )
        digest = self.instance.body_store().store(body, journal_payload=True).digest
        return {**shared, "items_digest": digest, "count": len(fresh)}

    def record_disposition(
        self,
        item_id: str,
        disposition: InboxDisposition,
        *,
        actor: GovernedActorContext,
        now: datetime,
        coordinate: AcceptedCoordinate,
    ) -> tuple[InboxItemEnvelope, bool]:
        """Record one disposition; a repeat of the item's current decision records nothing."""

        with self.locked(create=True) as conn:
            current = self._read_envelope(conn, item_id)
            if current is None:
                raise InboxItemNotFound(item_id)
            if current.status != "unread" and _same_decision(current.disposition, disposition):
                return current, False
            self._append(
                conn,
                "disposition",
                {"item_id": item_id, "disposition": disposition.model_dump(mode="json")},
                actor=actor,
                now=now,
                coordinate=coordinate,
            )
            updated = self._read_envelope(conn, item_id)
            assert updated is not None
            return updated, True

    # -- reads -------------------------------------------------------------

    def resolve(self, selector: str) -> str:
        """The one item id a full id, dedupe key or ``INB-`` prefix names."""

        candidate = (
            "INB-" + selector.removeprefix("sha256:")
            if selector.startswith("sha256:")
            else selector
        )
        with self.locked() as conn:
            rows = conn.execute(
                "SELECT item_id FROM items WHERE item_id>=? AND item_id<? ORDER BY item_id LIMIT 2",
                (candidate, candidate + "~"),
            ).fetchall()
        if len(rows) != 1:
            raise InboxItemNotFound(selector, ambiguous=len(rows) > 1)
        return str(rows[0][0])

    def get(self, item_id: str) -> StoredInboxItem:
        """One item: its envelope, whole payload (bounded at posting) and latest decisions."""

        with self.locked() as conn:
            row = conn.execute(
                "SELECT envelope,payload,group_digest,group_base FROM items WHERE item_id=?",
                (item_id,),
            ).fetchone()
            if row is None:
                raise InboxItemNotFound(item_id)
            envelope = self._effective(conn, row[0], row[2], row[3])
            recent = conn.execute(
                "SELECT record FROM dispositions WHERE item_id=? ORDER BY ordinal DESC LIMIT ?",
                (item_id, INBOX_RECENT_DISPOSITIONS),
            ).fetchall()
        return StoredInboxItem(
            envelope=envelope,
            payload=json.loads(row["payload"]),
            recent_dispositions=tuple(_DISPOSITION.validate_json(item[0]) for item in recent),
        )

    def page(
        self,
        *,
        line: str | None,
        status: InboxItemStatus | None,
        limit: int,
        cursor: str | None,
    ) -> tuple[tuple[InboxPageEntry, ...], str | None]:
        """One page, most recently posted first; a full page returns the next cursor.

        A page reads each item's envelope and its bounded preview only, never
        the payload, so its work is bounded by the page size.
        """

        clauses: list[str] = []
        params: list[object] = []
        if line is not None:
            clauses.append("i.line=?")
            params.append(line)
        if status is not None:
            clauses.append("i.status=?")
            params.append(status)
        bound: tuple[str, str, str] | None = None
        if cursor is not None:
            bound = decode_inbox_cursor(cursor)
        # Two keyed streams, merged on (seen, group, item): an item outside any
        # group is ordered by its own last sighting; one in a group by the
        # group's (its sightings since it joined are the group's), its group,
        # then its id. Each stream walks its index and reads at most a page.
        streams = (
            (
                "i.last_seen",
                "''",
                "items i INDEXED BY items_ungrouped",
                "i.group_digest IS NULL",
            ),
            (
                "g.last_seen",
                "g.group_digest",
                f"inbox_groups g INDEXED BY {'groups_recent' if line is None else 'groups_line'} "
                "CROSS JOIN items i INDEXED BY items_group ON i.group_digest=g.group_digest",
                "1" if line is None else "g.line=?",
            ),
        )
        if status is not None:
            # Only groups holding an item of this status are walked.
            streams = (
                streams[0],
                (
                    "gs.last_seen",
                    "gs.group_digest",
                    "group_status gs INDEXED BY "
                    f"{'group_status_recent' if line is None else 'group_status_line'} "
                    "CROSS JOIN items i INDEXED BY items_group_status "
                    "ON i.group_digest=gs.group_digest AND i.status=gs.status",
                    "gs.status=?" if line is None else "gs.line=? AND gs.status=?",
                ),
            )
        rows: list[Any] = []
        with self.locked() as conn:
            for seen, member, source, kind in streams:
                where = [kind, *clauses]
                leads: dict[str, list[object]] = {
                    "gs.status=?": [status],
                    "gs.line=? AND gs.status=?": [line, status],
                    "g.line=?": [line],
                }
                lead = leads.get(kind, [])
                args = lead + list(params)
                if bound is not None:
                    where.append(f"({seen},{member},i.item_id)<(?,?,?)")
                    args.extend(bound)
                rows.extend(
                    conn.execute(
                        f"SELECT i.item_id,{seen} AS seen,{member} AS member,i.envelope,"
                        f"i.preview,i.group_digest,i.group_base FROM {source} "
                        f"WHERE {' AND '.join(where)} "
                        f"ORDER BY {seen} DESC, {member} DESC, i.item_id DESC LIMIT ?",
                        (*args, limit + 1),
                    ).fetchall()
                )
            rows.sort(key=lambda row: (row["seen"], row["member"], row["item_id"]), reverse=True)
            more = len(rows) > limit
            rows = rows[:limit]
            items = tuple(
                InboxPageEntry(
                    envelope=self._effective(
                        conn, row["envelope"], row["group_digest"], row["group_base"]
                    ),
                    preview=_PREVIEW.validate_json(row["preview"]),
                )
                for row in rows
            )
        next_cursor = (
            _encode_cursor(rows[-1]["seen"], rows[-1]["member"], rows[-1]["item_id"])
            if more and rows
            else None
        )
        return items, next_cursor

    def activity(
        self, *, limit: int, before: tuple[str, int, int] | None = None
    ) -> tuple[InboxActivity, ...]:
        """The newest activity rows, strictly ``before`` an (instant, position, ordinal) key.

        One range of ``activity_recent``: a page costs its rows. An incomplete
        inbox still answers: its rows up to the lost payload, then that
        payload's own ``record_unavailable`` row, never the records after it.
        """

        def page(conn: sqlite3.Connection) -> list[Any]:
            return rows_before(
                conn,
                select="sequence,ordinal,at,event,fields",
                source="activity INDEXED BY activity_recent",
                where="1",
                args=(),
                columns=("at", "sequence", "ordinal"),
                bound=before,
                limit=limit,
            )

        try:
            with self.locked() as conn:
                rows = page(conn)
        except InboxUnavailable:
            with _LOCK:
                conn = self._open_projection()
                try:
                    rows = page(conn)
                finally:
                    conn.close()
        return tuple(
            InboxActivity(
                position=int(row[0]),
                ordinal=int(row[1]),
                recorded_at=str(row[2]),
                event=str(row[3]),
                fields=json.loads(row[4]),
            )
            for row in rows
        )

    def producing_runs(self, item: InboxItemEnvelope) -> tuple[str, ...]:
        """The producer and any mixed runs waiting on this specific item."""
        with self.locked() as conn:
            mixed = conn.execute(
                "SELECT run_id FROM mixed_postings WHERE item_id=?", (item.item_id,)
            )
            return (item.first_sighting.run_id, *(row[0] for row in mixed))

    def has_unread_posts(self, run_id: str) -> bool:
        """One indexed existence probe per source, regardless of inbox size."""
        with self.locked() as conn:
            return (
                conn.execute(
                    "SELECT 1 FROM items INDEXED BY unread_producer WHERE status='unread' "
                    "AND json_extract(envelope,'$.first_sighting.run_id')=? "
                    "UNION ALL SELECT 1 FROM mixed_postings INDEXED BY mixed_unread "
                    "WHERE run_id=? AND unread=1 LIMIT 1",
                    (run_id, run_id),
                ).fetchone()
                is not None
            )

    def posted_by_run(self, run_id: str) -> tuple[int, int | None]:
        """How many items one run posted, and how many of them were new items.

        The rest re-sighted an item already in the inbox. The second count is
        ``None`` when a posting predates the projection keeping the difference.
        One index range, the same one the total reads.
        """

        if not self.root.is_dir():
            return 0, 0
        with self.locked() as conn:
            row = conn.execute(
                "SELECT COUNT(*), COUNT(created), COALESCE(SUM(created), 0) "
                "FROM postings WHERE run_id=?",
                (run_id,),
            ).fetchone()
            batched = conn.execute(
                "SELECT COALESCE(SUM(items), 0), COALESCE(SUM(created), 0) "
                "FROM posting_batches WHERE run_id=?",
                (run_id,),
            ).fetchone()
        total, known, new = int(row[0]), int(row[1]), int(row[2])
        total, known = total + int(batched[0]), known + int(batched[0])
        new += int(batched[1])
        return total, new if known == total else None

    def unread_by_line(self) -> tuple[tuple[str, int], ...]:
        """Each Line with unread items and how many, by Line."""

        if not self.root.is_dir():
            return ()
        with self.locked() as conn:
            return tuple(
                (str(row[0]), int(row[1]))
                for row in conn.execute("SELECT line,count FROM unread ORDER BY line")
            )


def _same_decision(current: InboxDisposition | None, new: InboxDisposition) -> bool:
    if current is None or current.disposition != new.disposition:
        return False
    ignore = {"actor_id", "decided_at"}
    return current.model_dump(mode="json", exclude=ignore) == new.model_dump(
        mode="json", exclude=ignore
    )


__all__ = [
    "InboxActivity",
    "InboxItemNotFound",
    "InboxUnavailable",
    "InboxPageEntry",
    "InboxPosting",
    "LineInboxStore",
    "StoredInboxItem",
    "decode_inbox_cursor",
    "inbox_dedupe_key",
    "inbox_payload_digest",
    "inbox_root",
]
