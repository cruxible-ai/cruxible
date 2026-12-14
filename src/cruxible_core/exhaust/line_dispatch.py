"""Individual retained dispatch transitions and their rebuildable unresolved set.

The journal owns sessions, coverage, and pending/admitted transitions. SQLite
only locates active sessions and unresolved occurrences; its replay offset is
not a work-completion cursor. Only the dispatch writer emits admission completion.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cruxible_client.contracts.line_dispatch import LineEnablement, LineTriggerVersion
from cruxible_client.contracts.projection import AcceptedCoordinate
from cruxible_client.contracts.temporal import format_datetime, parse_datetime
from cruxible_core.exhaust.backends import LocalJournalBackend
from cruxible_core.exhaust.payloads import UnavailablePayload, read_payload
from cruxible_core.exhaust.records import (
    LINE_DISPATCH_JOURNAL_FAMILY,
    JournalStreamIdentityV1,
)
from cruxible_core.exhaust.writer import ProcedureExhaustWriter
from cruxible_core.governance.actor_context import GovernedActorContext
from cruxible_core.indexes.keyset import rows_before
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.storage.cas import BodyAccessContext
from cruxible_core.storage.preview_fence import is_previewing

_LOCK = threading.RLock()
_FENCE = "line-dispatch-local-v1"
#: Disposable SQLite projection schema version; bumped whenever tables, indexes,
#: or tally triggers change so older projections rebuild cleanly from the journal.
_PROJECTION_VERSION = 5
OUTSTANDING_OBLIGATION_STATES: tuple[str, ...] = (
    "pending",
    "proposal_open",
    "review_required",
    "failed",
)
VALID_OBLIGATION_STATES: frozenset[str] = frozenset(
    (
        *OUTSTANDING_OBLIGATION_STATES,
        "settled",
        "no_changes",
        "reviewed",
        "closed",
    )
)
_SCHEMA = """
CREATE TABLE IF NOT EXISTS progress (singleton INTEGER PRIMARY KEY, sequence INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS sessions (
 session_id TEXT PRIMARY KEY, line_id TEXT NOT NULL, epoch INTEGER NOT NULL,
 active INTEGER NOT NULL, payload TEXT NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS active_session ON sessions(line_id,epoch) WHERE active=1;
CREATE INDEX IF NOT EXISTS sessions_active ON sessions(active);
-- Exact versions ever enabled: next clears upgrade findings with a keyed probe,
-- independent of enablement history size. Built once on projection format change.
CREATE INDEX IF NOT EXISTS sessions_version
 ON sessions(line_id,json_extract(payload,'$.line_artifact_digest'));
-- Latest session per Line: line_arm_health and single-Line latest reads stay O(L),
-- independent of historical session count S.
CREATE TABLE IF NOT EXISTS latest_sessions (
 line_id TEXT PRIMARY KEY, session_id TEXT NOT NULL, payload TEXT NOT NULL) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS pending (
 line_id TEXT NOT NULL, epoch INTEGER NOT NULL, occurrence_id TEXT NOT NULL,
 disposition TEXT NOT NULL, eligible_at TEXT NOT NULL, payload TEXT NOT NULL, run_id TEXT,
 session_id TEXT, trigger_id TEXT,
 obligation_state TEXT NOT NULL DEFAULT 'pending',
 proposal_id TEXT,
 gate_code TEXT,
 repair TEXT,
 written_coordinate TEXT,
 line_name TEXT,
 PRIMARY KEY(line_id,epoch,occurrence_id));
CREATE INDEX IF NOT EXISTS unresolved
 ON pending(line_id,eligible_at,occurrence_id) WHERE disposition='pending';
CREATE INDEX IF NOT EXISTS armed_work
 ON pending(session_id,eligible_at,occurrence_id) WHERE disposition='pending';
CREATE INDEX IF NOT EXISTS outstanding_by_line
 ON pending(line_id,obligation_state,eligible_at,occurrence_id)
 WHERE obligation_state IN ('pending','proposal_open','review_required','failed');
CREATE INDEX IF NOT EXISTS pending_state_pending
 ON pending(line_id,eligible_at,occurrence_id)
 WHERE obligation_state='pending';
CREATE INDEX IF NOT EXISTS pending_state_review
 ON pending(line_id,eligible_at,occurrence_id)
 WHERE obligation_state='review_required';
CREATE INDEX IF NOT EXISTS pending_state_failed
 ON pending(line_id,eligible_at,occurrence_id)
 WHERE obligation_state='failed';
CREATE INDEX IF NOT EXISTS pending_state_proposal
 ON pending(line_id,eligible_at,occurrence_id)
 WHERE obligation_state='proposal_open';
CREATE INDEX IF NOT EXISTS open_proposal_obligations
 ON pending(line_id,proposal_id)
 WHERE obligation_state='proposal_open' AND proposal_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS pending_proposal_by_id
 ON pending(proposal_id,line_id,epoch,occurrence_id)
 WHERE obligation_state='proposal_open' AND proposal_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS pending_by_run ON pending(run_id) WHERE run_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS pending_by_trigger ON pending(line_id,epoch,trigger_id,eligible_at);
CREATE TABLE IF NOT EXISTS obligation_tallies (
 line_id TEXT NOT NULL, obligation_state TEXT NOT NULL,
 cnt INTEGER NOT NULL CHECK(cnt >= 0),
 PRIMARY KEY(line_id, obligation_state)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS line_names (
 line_id TEXT PRIMARY KEY, line_name TEXT NOT NULL) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS reconcile_cursors (
 line_id TEXT PRIMARY KEY,
 accepted_sequence INTEGER NOT NULL,
 withdrawals_stamp TEXT NOT NULL) WITHOUT ROWID;
CREATE TRIGGER IF NOT EXISTS pending_tally_insert AFTER INSERT ON pending
 WHEN new.obligation_state IN ('pending','proposal_open','review_required','failed') BEGIN
 INSERT INTO obligation_tallies VALUES(new.line_id, new.obligation_state, 1)
  ON CONFLICT(line_id, obligation_state) DO UPDATE SET cnt=cnt+1;
END;
CREATE TRIGGER IF NOT EXISTS pending_tally_update_dec AFTER UPDATE OF obligation_state ON pending
 WHEN old.obligation_state != new.obligation_state
  AND old.obligation_state IN ('pending','proposal_open','review_required','failed') BEGIN
 UPDATE obligation_tallies SET cnt=cnt-1
  WHERE line_id=old.line_id AND obligation_state=old.obligation_state;
 DELETE FROM obligation_tallies
  WHERE line_id=old.line_id AND obligation_state=old.obligation_state AND cnt=0;
END;
CREATE TRIGGER IF NOT EXISTS pending_tally_update_inc AFTER UPDATE OF obligation_state ON pending
 WHEN old.obligation_state != new.obligation_state
  AND new.obligation_state IN ('pending','proposal_open','review_required','failed') BEGIN
 INSERT INTO obligation_tallies VALUES(new.line_id, new.obligation_state, 1)
  ON CONFLICT(line_id, obligation_state) DO UPDATE SET cnt=cnt+1;
END;
CREATE TRIGGER IF NOT EXISTS pending_tally_delete AFTER DELETE ON pending
 WHEN old.obligation_state IN ('pending','proposal_open','review_required','failed') BEGIN
 UPDATE obligation_tallies SET cnt=cnt-1
  WHERE line_id=old.line_id AND obligation_state=old.obligation_state;
 DELETE FROM obligation_tallies
  WHERE line_id=old.line_id AND obligation_state=old.obligation_state AND cnt=0;
END;
CREATE TABLE IF NOT EXISTS evaluated (
 line_id TEXT NOT NULL, epoch INTEGER NOT NULL, since TEXT NOT NULL, until TEXT NOT NULL,
 since_us INTEGER NOT NULL, until_us INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS evaluated_by_line ON evaluated(line_id,epoch);
CREATE INDEX IF NOT EXISTS evaluated_by_line_until ON evaluated(line_id,epoch,until_us);
-- Maintained uncovered restart gaps per (Line, epoch): strictly pairwise disjoint
-- half-open intervals [since_us, until_us) indexed by (line_id, epoch, since_us, until_us)
-- so both line_attention and _cover_gaps overlap lookups stay O(log G + matches).
CREATE TABLE IF NOT EXISTS coverage_gaps (
 line_id TEXT NOT NULL, epoch INTEGER NOT NULL, since TEXT NOT NULL, until TEXT NOT NULL,
 since_us INTEGER NOT NULL, until_us INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS coverage_gaps_by_line
 ON coverage_gaps(line_id,epoch,since_us,until_us);
CREATE TABLE IF NOT EXISTS open_proposals (
 line_id TEXT NOT NULL, node_id TEXT NOT NULL, proposal_id TEXT NOT NULL,
 signature TEXT NOT NULL, superseded TEXT, PRIMARY KEY(line_id,node_id));
-- What the activity feed lists, one row per transition it names (by journal
-- position), newest first through activity_recent; each Line's name and last
-- enablement state, which says whether a transition changed it; and the last
-- transition the rows were derived from, which may trail progress when a
-- binary that keeps no activity rows applied transitions: those are derived
-- on the next open.
CREATE TABLE IF NOT EXISTS activity (
 sequence INTEGER PRIMARY KEY, at TEXT NOT NULL, event TEXT NOT NULL, line TEXT,
 fields TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS activity_recent ON activity(at, sequence);
CREATE TABLE IF NOT EXISTS activity_lines (
 line_id TEXT PRIMARY KEY, line TEXT NOT NULL, state TEXT);
CREATE TABLE IF NOT EXISTS activity_progress (
 singleton INTEGER PRIMARY KEY, sequence INTEGER NOT NULL);
"""
#: Transitions derived per transaction when activity rows trail the projection:
#: the write lock is released between chunks, so a concurrent opener waits for
#: one chunk, never the whole journal.
_ACTIVITY_CHUNK = 512


@dataclass(frozen=True)
class DispatchActivity:
    """One dispatch transition the activity feed lists, at its journal position.

    ``event`` is ``occurrence_due``, ``occurrence_lapsed``,
    ``line_state_changed`` or ``record_unavailable`` (a transition whose
    payload is lost); ``fields`` are that event's own.
    """

    position: int
    recorded_at: str
    event: str
    line: str | None
    fields: dict[str, Any]


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _utc_microseconds(value: datetime) -> int:
    delta = value.astimezone(UTC) - _EPOCH
    return (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds


def _activity_mark(conn: sqlite3.Connection) -> int:
    """The last transition the activity rows were derived from (0 before any)."""

    row = conn.execute("SELECT sequence FROM activity_progress WHERE singleton=1").fetchone()
    return 0 if row is None else int(row[0])


def _line_state(conn: sqlite3.Connection, line_id: str) -> tuple[str | None, str | None]:
    row = conn.execute(
        "SELECT line,state FROM activity_lines WHERE line_id=?", (line_id,)
    ).fetchone()
    return (None, None) if row is None else (row[0], row[1])


def _format_refusal_repair(refusal: object) -> str | None:
    """Format a serialized ProcedureAdmissionRefusal's concrete repair instructions."""

    if not isinstance(refusal, dict):
        return None
    repair = refusal.get("repair")
    if isinstance(repair, str):
        return repair.strip() or None
    if not isinstance(repair, dict):
        return None
    command = repair.get("command")
    if isinstance(command, str) and command.strip():
        return command.strip()
    operation = repair.get("operation")
    if isinstance(operation, str) and operation.strip():
        return operation.strip()
    hand_edit = repair.get("hand_edit")
    if isinstance(hand_edit, dict):
        required = hand_edit.get("required_change")
        target = hand_edit.get("target")
        if isinstance(required, str) and required.strip():
            cleaned = required.strip()
            return f"{cleaned} ({target})" if isinstance(target, str) and target else cleaned
    return None


def _note_activity(
    conn: sqlite3.Connection, event: dict[str, Any] | None, sequence: int, at: str
) -> None:
    """Record the activity row one transition names, if it names one.

    A pending occurrence is due work, a lapsed tick is listed, and a session,
    stop or rollover is listed only when it changes the Line's enablement
    state, read as the ``lines`` section reads it: an active segment is
    ``running``; a stopped one is ``disabled`` when deliberately disabled or
    stopped with no reason, else ``stopped``. A daemon restart's rollover
    leaves a running Line running. ``None`` is a transition whose payload is
    lost. Every transition moves the activity high-water mark, and one at or
    below it was derived already: its row is never written again.
    """

    if sequence <= _activity_mark(conn):
        return
    conn.execute("INSERT OR REPLACE INTO activity_progress VALUES(1,?)", (sequence,))

    def note(name: str, line: str | None, fields: dict[str, Any]) -> None:
        conn.execute(
            "INSERT OR IGNORE INTO activity VALUES(?,?,?,?,?)",
            (
                sequence,
                at,
                name,
                line,
                json.dumps({key: value for key, value in fields.items() if value is not None}),
            ),
        )

    if event is None:
        note("record_unavailable", None, {})
        return
    kind, data = event["kind"], event["data"]
    if kind == "pending":
        line_id, line = data["line_identity_digest"], data["line"]
        conn.execute(
            "INSERT INTO activity_lines VALUES(?,?,NULL) ON CONFLICT(line_id) "
            "DO UPDATE SET line=excluded.line",
            (line_id, line),
        )
        occurrence = data["occurrence"]
        note(
            "occurrence_due",
            line,
            {
                "trigger": data.get("trigger"),
                "occurrence": occurrence["occurrence_id"],
                "eligible_at": occurrence["eligible_at"],
            },
        )
    elif kind == "closed" and data["status"] == "lapsed":
        line, _state = _line_state(conn, data["line_id"])
        if line is not None:
            note("occurrence_lapsed", line, {"occurrence": data["occurrence_id"]})
    elif kind in {"session", "stop", "rollover"}:
        segment = data["opened"] if kind == "rollover" else data
        reason = segment.get("stop_reason") if kind == "stop" else None
        state = (
            "running"
            if kind != "stop"
            else "disabled"
            if reason in {None, "disabled"}
            else "stopped"
        )
        line_id, line = segment["line_id"], segment["line"]
        _known, previous = _line_state(conn, line_id)
        conn.execute("INSERT OR REPLACE INTO activity_lines VALUES(?,?,?)", (line_id, line, state))
        if previous != state:
            note(
                "line_state_changed",
                line,
                {
                    "previous": previous,
                    "state": state,
                    "reason": reason,
                    "detail": segment.get("detail") if kind == "stop" else None,
                },
            )


@dataclass(frozen=True)
class LineOpenProposal:
    """The proposal a Line's terminal last submitted, and what its change was.

    ``signature`` is the change signature (``line_change_signature``) a later
    run of the Line compares its own change against; ``superseded`` is the
    proposal this one withdrew in its place, if any. The record stays after
    the proposal settles: a later run reads the proposal's status, not this.
    """

    line_id: str
    node_id: str
    proposal_id: str
    signature: str
    superseded: str | None = None


def dispatch_root(instance: PlaybillInstance) -> Path:
    return instance.root / instance.descriptor.storage.exhaust / "line-dispatch"


class LineDispatchStore:
    """The Line dispatch journal and its disposable SQLite projection.

    Inside a preview (``previewing()``, rule R12) the store writes nothing: the
    projection is an in-memory copy of the one on disk, caught up from the
    journal the same way, and a transition the commit would record is applied
    to that copy only, never appended to the journal.
    """

    def __init__(self, instance: PlaybillInstance):
        self.instance = instance
        self.root = dispatch_root(instance)
        if not is_previewing():
            self.root.mkdir(mode=0o700, exist_ok=True)
        self.journal = LocalJournalBackend(self.root) if self.root.is_dir() else None
        self.stream = JournalStreamIdentityV1(
            instance_id=instance.descriptor.instance_id,
            journal_family=LINE_DISPATCH_JOURNAL_FAMILY,
            stream_id="lines",
        )
        self.path = self.root / "dispatch.sqlite3"
        self._preview_sequence = 0

    def _open_projection(self) -> sqlite3.Connection:
        if not is_previewing():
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
    def locked(self) -> Iterator[sqlite3.Connection]:
        with _LOCK:
            if self.path.is_symlink():
                raise ValueError("dispatch projection must be a regular file")
            conn = self._open_projection()
            conn.row_factory = sqlite3.Row
            try:
                # This is a disposable projection, never a migration of authority.
                version = conn.execute("PRAGMA user_version").fetchone()[0]
                if version != _PROJECTION_VERSION:
                    conn.executescript(
                        "BEGIN IMMEDIATE; "
                        "DROP TABLE IF EXISTS pending; DROP TABLE IF EXISTS sessions; "
                        "DROP TABLE IF EXISTS latest_sessions; "
                        "DROP TABLE IF EXISTS progress; DROP TABLE IF EXISTS evaluated; "
                        "DROP TABLE IF EXISTS coverage_gaps; "
                        "DROP TABLE IF EXISTS open_proposals; DROP TABLE IF EXISTS activity; "
                        "DROP TABLE IF EXISTS activity_lines; "
                        "DROP TABLE IF EXISTS activity_progress; "
                        "DROP TABLE IF EXISTS obligation_tallies; "
                        "DROP TABLE IF EXISTS line_names; "
                        "DROP TABLE IF EXISTS reconcile_watermarks; "
                        "DROP TABLE IF EXISTS reconcile_cursors;"
                        + _SCHEMA
                        + f"PRAGMA user_version={_PROJECTION_VERSION}; COMMIT;"
                    )
                else:
                    conn.executescript(_SCHEMA)
                if not is_previewing():
                    # Activity rows trailing what the projection applied (a
                    # projection from before them, or transitions an older
                    # binary applied): derive the gap from the journal, a chunk
                    # per transaction. A preview's in-memory copy is discarded,
                    # so it never derives.
                    row = conn.execute("SELECT sequence FROM progress WHERE singleton=1").fetchone()
                    self._derive_activity(conn, through=row[0] if row else 0)
                # Replay under the write lock, from the progress read under it:
                # another process may have advanced the projection since.
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT sequence FROM progress WHERE singleton=1").fetchone()
                if not is_previewing():
                    mark = _activity_mark(conn)
                    if row is not None and mark < row[0]:
                        self._derive_range(conn, mark, row[0])
                start = row[0] + 1 if row else 1
                self._preview_sequence = start - 1
                for stored in (
                    ()
                    if self.journal is None
                    else self.journal.select_records(
                        self.stream, partition_id="dispatch", first_sequence=start
                    )
                ):
                    payload = read_payload(
                        self.instance.body_store(),
                        stored.record.payload_digest,
                        access=BodyAccessContext(
                            principal_id="line-dispatch-projection", can_read_body=True
                        ),
                    )
                    at = str(format_datetime(stored.record.recorded_at))
                    if isinstance(payload, UnavailablePayload):
                        _note_activity(conn, None, stored.record.sequence, at)
                        conn.execute(
                            "INSERT OR REPLACE INTO progress VALUES(1,?)", (stored.record.sequence,)
                        )
                        self._preview_sequence = stored.record.sequence
                        continue
                    if not isinstance(payload, dict):
                        raise ValueError("invalid Line dispatch transition")
                    self._apply(conn, payload, stored.record.sequence, at)
                    self._preview_sequence = stored.record.sequence
                conn.commit()
                yield conn
                conn.commit()
            finally:
                conn.close()

    def _derive_activity(self, conn: sqlite3.Connection, *, through: int) -> None:
        """Derive the activity rows of transitions after the high-water mark, through ``through``.

        One transaction per chunk of ``_ACTIVITY_CHUNK`` transitions, each
        re-reading the mark under the write lock, so concurrent openers share
        the work and none waits for more than one chunk.
        """

        while True:
            conn.execute("BEGIN IMMEDIATE")
            try:
                mark = _activity_mark(conn)
                if mark >= through or self.journal is None:
                    conn.commit()
                    return
                self._derive_range(conn, mark, min(through, mark + _ACTIVITY_CHUNK))
                conn.commit()
            except BaseException:
                conn.rollback()
                raise

    def _derive_range(self, conn: sqlite3.Connection, mark: int, last: int) -> None:
        """Derive transitions ``(mark, last]``, inside the caller's write transaction."""

        if mark == 0:
            conn.execute("DELETE FROM activity")
            conn.execute("DELETE FROM activity_lines")
            conn.execute("DELETE FROM activity_progress")
        if self.journal is None or mark == last:
            return
        for stored in self.journal.select_records(
            self.stream, partition_id="dispatch", first_sequence=mark + 1, last_sequence=last
        ):
            payload = read_payload(
                self.instance.body_store(),
                stored.record.payload_digest,
                access=BodyAccessContext(
                    principal_id="line-dispatch-projection", can_read_body=True
                ),
            )
            _note_activity(
                conn,
                payload if isinstance(payload, dict) else None,
                stored.record.sequence,
                str(format_datetime(stored.record.recorded_at)),
            )
        # The range is covered whole, so the mark always advances.
        conn.execute("INSERT OR REPLACE INTO activity_progress VALUES(1,?)", (last,))

    def _classify_legacy_admitted(
        self, run_id: str
    ) -> tuple[str, str | None, str | None, str | None, str | None]:
        """Classify a pre-Wave-3 ``admitted`` record lacking ``obligation_state``.

        Reads the retained run receipt and live proposal status so rebuilds
        never silently promote failed or proposal-pending runs to ``settled``.
        Unverifiable runs fail closed as ``failed``.
        """

        from cruxible_core.service.procedures.line_dispatch import _obligation_from_run_id

        try:
            obligation_state, proposal_id, gate_code, repair_text, written_coordinate, _ = (
                _obligation_from_run_id(self.instance, run_id)
            )
            return (obligation_state, proposal_id, gate_code, repair_text, written_coordinate)
        except Exception as exc:  # noqa: BLE001 -- fail closed on unverifiable legacy runs
            return (
                "failed",
                None,
                "legacy_run_unverified",
                f"Legacy run {run_id} could not be verified during rebuild ({exc}); "
                "inspect and resolve explicitly.",
                None,
            )

    def _apply(
        self, conn: sqlite3.Connection, event: dict[str, Any], sequence: int, at: str
    ) -> None:
        _note_activity(conn, event, sequence, at)
        kind, data = event["kind"], event["data"]
        if kind in {"session", "coverage", "stop", "rollover"}:
            for segment in (data["stopped"], data["opened"]) if kind == "rollover" else (data,):
                payload_json = json.dumps(segment)
                conn.execute(
                    "INSERT OR REPLACE INTO sessions VALUES(?,?,?,?,?)",
                    (
                        segment["session_id"],
                        segment["line_id"],
                        segment["occurrence_epoch"],
                        int(segment["stops_at"] is None),
                        payload_json,
                    ),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO latest_sessions VALUES(?,?,?)",
                    (segment["line_id"], segment["session_id"], payload_json),
                )
                if isinstance(segment.get("line"), str) and segment["line"]:
                    conn.execute(
                        "INSERT OR REPLACE INTO line_names VALUES(?,?)",
                        (segment["line_id"], segment["line"]),
                    )
            if kind == "rollover":
                self._record_rollover_gap(conn, data["stopped"], data["opened"])
        elif kind == "pending":
            # Re-evaluation and retries cannot replace the exact original binding.
            # The session that matched it, if any: only that armed segment may
            # dispatch it without an explicit call.
            conn.execute(
                "INSERT OR IGNORE INTO pending VALUES("
                "?,?,?,?,?,?,NULL,?,?,'pending',NULL,NULL,NULL,NULL,?)",
                (
                    data["line_identity_digest"],
                    data["occurrence_epoch"],
                    data["occurrence"]["occurrence_id"],
                    "pending",
                    format_datetime(parse_datetime(data["occurrence"]["eligible_at"])),
                    json.dumps(data),
                    data.get("session_id"),
                    data.get("trigger"),
                    data.get("line"),
                ),
            )
            if isinstance(data.get("line"), str) and data["line"]:
                conn.execute(
                    "INSERT OR REPLACE INTO line_names VALUES(?,?)",
                    (data["line_identity_digest"], data["line"]),
                )
        elif kind == "admitted":
            raw_state = data.get("obligation_state")
            proposal_id = data.get("proposal_id")
            gate_code = data.get("gate_code")
            repair_text = data.get("repair")
            written_coordinate = data.get("written_coordinate")
            if raw_state is None:
                (
                    obligation_state,
                    proposal_id,
                    gate_code,
                    repair_text,
                    written_coordinate,
                ) = self._classify_legacy_admitted(str(data["run_id"]))
            else:
                obligation_state = str(raw_state)
            if obligation_state not in VALID_OBLIGATION_STATES:
                raise ValueError("invalid Line obligation state")
            conn.execute(
                "UPDATE pending SET disposition='admitted',run_id=?,obligation_state=?,"
                "proposal_id=?,gate_code=?,repair=?,written_coordinate=? "
                "WHERE line_id=? AND epoch=? AND occurrence_id=?",
                (
                    data["run_id"],
                    obligation_state,
                    proposal_id,
                    gate_code,
                    repair_text,
                    written_coordinate,
                    data["line_id"],
                    data["epoch"],
                    data["occurrence_id"],
                ),
            )
        elif kind == "obligation_updated":
            obligation_state = str(data["obligation_state"])
            if obligation_state not in VALID_OBLIGATION_STATES:
                raise ValueError("invalid Line obligation state")
            conn.execute(
                "UPDATE pending SET obligation_state=?,proposal_id=COALESCE(?,proposal_id),"
                "gate_code=?,repair=?,written_coordinate=COALESCE(?,written_coordinate),"
                "run_id=COALESCE(?,run_id) "
                "WHERE line_id=? AND epoch=? AND occurrence_id=?",
                (
                    obligation_state,
                    data.get("proposal_id"),
                    data.get("gate_code"),
                    data.get("repair"),
                    data.get("written_coordinate"),
                    data.get("run_id"),
                    data["line_id"],
                    data["epoch"],
                    data["occurrence_id"],
                ),
            )
        elif kind == "closed":
            if data["status"] not in {"rejected", "superseded", "lapsed"}:
                raise ValueError("invalid closed occurrence disposition")
            if data["status"] == "rejected":
                refusal = data.get("refusal")
                gate_code = (
                    data.get("gate_code")
                    or (refusal.get("code") if isinstance(refusal, dict) else None)
                    or "dispatch_rejected"
                )
                formatted_refusal_repair = _format_refusal_repair(refusal)
                raw_repair = data.get("repair")
                raw_detail = data.get("detail")
                if formatted_refusal_repair and (not raw_repair or raw_repair == raw_detail):
                    repair_text = formatted_refusal_repair
                else:
                    repair_text = (
                        raw_repair
                        or formatted_refusal_repair
                        or raw_detail
                        or (refusal.get("message") if isinstance(refusal, dict) else None)
                    )
                conn.execute(
                    "UPDATE pending SET disposition='rejected',obligation_state='review_required',"
                    "gate_code=?,repair=? "
                    "WHERE line_id=? AND epoch=? AND occurrence_id=? AND disposition!='admitted'",
                    (
                        gate_code,
                        repair_text,
                        data["line_id"],
                        data["epoch"],
                        data["occurrence_id"],
                    ),
                )
            else:
                conn.execute(
                    "UPDATE pending SET disposition=?,obligation_state='closed' "
                    "WHERE line_id=? AND epoch=? AND occurrence_id=? AND disposition!='admitted'",
                    (data["status"], data["line_id"], data["epoch"], data["occurrence_id"]),
                )
        elif kind == "reconciled":
            # A retry keeps the payload's own session and Trigger; a rebind to a
            # current Trigger carries the evaluation that derived it again.
            conn.execute(
                "UPDATE pending SET disposition='pending',payload=?,session_id=?,trigger_id=?,"
                "obligation_state='pending',proposal_id=NULL,gate_code=NULL,repair=NULL,"
                "written_coordinate=NULL,line_name=COALESCE(?,line_name) "
                "WHERE line_id=? AND epoch=? AND occurrence_id=? AND "
                "disposition!='admitted'",
                (
                    json.dumps(data),
                    data.get("session_id"),
                    data.get("trigger"),
                    data.get("line"),
                    data["line_identity_digest"],
                    data["occurrence_epoch"],
                    data["occurrence"]["occurrence_id"],
                ),
            )
            if isinstance(data.get("line"), str) and data["line"]:
                conn.execute(
                    "INSERT OR REPLACE INTO line_names VALUES(?,?)",
                    (data["line_identity_digest"], data["line"]),
                )
        elif kind == "evaluated":
            # A range explicitly evaluated in full: it covers a restart gap.
            eval_since = parse_datetime(data["since"])
            eval_until = parse_datetime(data["until"])
            assert eval_since is not None and eval_until is not None
            conn.execute(
                "INSERT INTO evaluated VALUES(?,?,?,?,?,?)",
                (
                    data["line_id"],
                    data["epoch"],
                    data["since"],
                    data["until"],
                    _utc_microseconds(eval_since),
                    _utc_microseconds(eval_until),
                ),
            )
            self._cover_gaps(conn, data["line_id"], data["epoch"], eval_since, eval_until)
        elif kind == "open_proposal":
            # The proposal a Line's terminal submitted replaces the one before it.
            conn.execute(
                "INSERT OR REPLACE INTO open_proposals VALUES(?,?,?,?,?)",
                (
                    data["line_id"],
                    data["node_id"],
                    data["proposal_id"],
                    data["signature"],
                    data.get("superseded"),
                ),
            )
        elif kind == "dispatch_refused":
            refusal = data.get("refusal")
            gate_code = refusal.get("code") if isinstance(refusal, dict) else None
            conn.execute(
                "UPDATE pending SET gate_code=?,repair=? "
                "WHERE line_id=? AND epoch=? AND occurrence_id=? AND disposition='pending'",
                (
                    gate_code,
                    data.get("detail"),
                    data["line_id"],
                    data["epoch"],
                    data["occurrence_id"],
                ),
            )
        else:
            raise ValueError("unknown Line dispatch transition")
        conn.execute("INSERT OR REPLACE INTO progress VALUES(1,?)", (sequence,))

    def advance_coverage(self, conn: sqlite3.Connection, session: dict[str, Any]) -> None:
        """Move an active segment's coverage that matched nothing, journaling nothing.

        Coverage that matched nothing (time-only progress, or run-journal
        positions that moved with no new occurrence) is not retained: the
        journal keeps every coverage record that matched, moved a cursor,
        recorded a partial scan, changed the detail or a timed Trigger's first
        reach. A rebuilt projection therefore reads an idle stretch as
        uncovered from the last of those: its positions only lag, so a re-scan
        pages from there and finds nothing new, and a restart rolls over from
        the head and asks the (wider) time gap to be evaluated explicitly.
        """

        payload_json = json.dumps(session)
        conn.execute(
            "UPDATE sessions SET payload=? WHERE session_id=? AND active=1",
            (payload_json, session["session_id"]),
        )
        conn.execute(
            "UPDATE latest_sessions SET payload=? WHERE line_id=? AND session_id=?",
            (payload_json, session["line_id"], session["session_id"]),
        )

    @staticmethod
    def _overlapping_gaps(
        conn: sqlite3.Connection,
        line_id: str,
        epoch: int,
        start_us: int,
        end_us: int,
    ) -> list[tuple[int, str, str, int, int]]:
        """All pairwise-disjoint coverage gaps overlapping ``[start_us, end_us)``.

        Because stored gaps for ``(line_id, epoch)`` are pairwise disjoint, at most
        one gap with ``since_us < start_us`` can extend past ``start_us`` (the one
        with maximum ``since_us < start_us``), and every other overlapping gap lies
        in ``start_us <= since_us < end_us``. Both seeks use ``coverage_gaps_by_line``
        so disjoint evaluations cost O(log G) regardless of unrelated gap count.
        """
        if start_us >= end_us:
            return []
        found: list[tuple[int, str, str, int, int]] = []
        prior = conn.execute(
            "SELECT rowid,since,until,since_us,until_us FROM coverage_gaps "
            "INDEXED BY coverage_gaps_by_line "
            "WHERE line_id=? AND epoch=? AND since_us<? ORDER BY since_us DESC LIMIT 1",
            (line_id, epoch, start_us),
        ).fetchone()
        if prior is not None and int(prior[4]) > start_us:
            found.append(
                (int(prior[0]), str(prior[1]), str(prior[2]), int(prior[3]), int(prior[4]))
            )
        for row in conn.execute(
            "SELECT rowid,since,until,since_us,until_us FROM coverage_gaps "
            "INDEXED BY coverage_gaps_by_line "
            "WHERE line_id=? AND epoch=? AND since_us>=? AND since_us<?",
            (line_id, epoch, start_us, end_us),
        ):
            found.append((int(row[0]), str(row[1]), str(row[2]), int(row[3]), int(row[4])))
        return found

    @staticmethod
    def _record_rollover_gap(
        conn: sqlite3.Connection, stopped: dict[str, Any], opened: dict[str, Any]
    ) -> None:
        if stopped.get("stops_at") is None or stopped.get("stop_reason") is not None:
            return
        gap_since = parse_datetime(stopped["stops_at"])
        gap_until = parse_datetime(opened["starts_at"])
        assert gap_since is not None and gap_until is not None
        if gap_since >= gap_until:
            return
        line_id = stopped["line_id"]
        epoch = stopped["occurrence_epoch"]
        covered_rows = conn.execute(
            "SELECT since,until FROM evaluated INDEXED BY evaluated_by_line_until "
            "WHERE line_id=? AND epoch=? AND until_us>? AND since_us<?",
            (line_id, epoch, _utc_microseconds(gap_since), _utc_microseconds(gap_until)),
        ).fetchall()
        remaining = [(gap_since, gap_until)]
        for raw_since, raw_until in covered_rows:
            start = parse_datetime(raw_since)
            end = parse_datetime(raw_until)
            assert start is not None and end is not None
            remaining = [
                part
                for low, high in remaining
                for part in ((low, min(high, start)), (max(low, end), high))
                if part[0] < part[1]
            ]
            if not remaining:
                return
        for low, high in remaining:
            # Subtract any existing overlapping gaps so coverage_gaps stays strictly
            # pairwise disjoint even under non-monotonic session timestamps.
            pieces = [(low, high)]
            for _rowid, raw_since, raw_until, _s_us, _u_us in LineDispatchStore._overlapping_gaps(
                conn, line_id, epoch, _utc_microseconds(low), _utc_microseconds(high)
            ):
                existing_since = parse_datetime(raw_since)
                existing_until = parse_datetime(raw_until)
                assert existing_since is not None and existing_until is not None
                pieces = [
                    part
                    for p_low, p_high in pieces
                    for part in (
                        (p_low, min(p_high, existing_since)),
                        (max(p_low, existing_until), p_high),
                    )
                    if part[0] < part[1]
                ]
                if not pieces:
                    break
            for p_low, p_high in pieces:
                conn.execute(
                    "INSERT INTO coverage_gaps VALUES(?,?,?,?,?,?)",
                    (
                        line_id,
                        epoch,
                        format_datetime(p_low),
                        format_datetime(p_high),
                        _utc_microseconds(p_low),
                        _utc_microseconds(p_high),
                    ),
                )

    @staticmethod
    def _cover_gaps(
        conn: sqlite3.Connection,
        line_id: str,
        epoch: int,
        eval_since: datetime,
        eval_until: datetime,
    ) -> None:
        if eval_since >= eval_until:
            return
        rows = LineDispatchStore._overlapping_gaps(
            conn, line_id, epoch, _utc_microseconds(eval_since), _utc_microseconds(eval_until)
        )
        for rowid, raw_since, raw_until, _s_us, _u_us in rows:
            gap_since = parse_datetime(raw_since)
            gap_until = parse_datetime(raw_until)
            assert gap_since is not None and gap_until is not None
            if eval_until <= gap_since or eval_since >= gap_until:
                continue
            conn.execute("DELETE FROM coverage_gaps WHERE rowid=?", (rowid,))
            for low, high in (
                (gap_since, min(gap_until, eval_since)),
                (max(gap_since, eval_until), gap_until),
            ):
                if low < high:
                    conn.execute(
                        "INSERT INTO coverage_gaps VALUES(?,?,?,?,?,?)",
                        (
                            line_id,
                            epoch,
                            format_datetime(low),
                            format_datetime(high),
                            _utc_microseconds(low),
                            _utc_microseconds(high),
                        ),
                    )

    def append(
        self,
        conn: sqlite3.Connection,
        kind: str,
        data: dict[str, Any],
        *,
        actor: GovernedActorContext,
        now: datetime,
    ) -> None:
        event = {"tag": "playbill-line-dispatch-transition-v1", "kind": kind, "data": data}
        if is_previewing():
            # What the commit would record, applied to this preview's in-memory
            # projection only: no journal record and no body are written.
            self._preview_sequence += 1
            self._apply(conn, event, self._preview_sequence, str(format_datetime(now)))
            return
        journal = self.journal
        assert journal is not None
        from cruxible_core.storage.material_reservations import ProcedureMaterialReservationStore

        bodies = self.instance.body_store()
        ProcedureMaterialReservationStore(bodies.reservation_root).recover_run_material(
            lambda reservation: journal.select_records(
                self.stream,
                event_kind="line_dispatch_transition",
                payload_digest=reservation.body_digest,
            ),
            bodies=bodies,
            intended_event_kinds=frozenset({"line_dispatch_transition"}),
        )
        head = journal.read_head(self.stream, "dispatch")
        journal.activate_writer(self.stream, "dispatch", fencing_token=_FENCE, expected_head=head)
        stored = ProcedureExhaustWriter(
            journal=journal, bodies=self.instance.body_store(), fencing_token=_FENCE
        ).append(
            stream=self.stream,
            partition_id="dispatch",
            event_kind="line_dispatch_transition",
            accepted_coordinate=AcceptedCoordinate.from_internal(
                self.instance.accepted_coordinate()
            ),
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

    def activity(
        self, *, limit: int, before: tuple[str, int] | None = None
    ) -> tuple[DispatchActivity, ...]:
        """The newest activity rows, strictly ``before`` an (instant, position) key.

        One range of ``activity_recent``: a page costs its rows, whatever the
        journal holds.
        """

        with self.locked() as conn:
            rows = rows_before(
                conn,
                select="sequence,at,event,line,fields",
                source="activity INDEXED BY activity_recent",
                where="1",
                args=(),
                columns=("at", "sequence"),
                bound=before,
                limit=limit,
            )
        return tuple(
            DispatchActivity(
                position=int(row[0]),
                recorded_at=str(row[1]),
                event=str(row[2]),
                line=None if row[3] is None else str(row[3]),
                fields=json.loads(row[4]),
            )
            for row in rows
        )

    def open_proposal(self, line_id: str, node_id: str) -> LineOpenProposal | None:
        """The proposal this Line's terminal last submitted; one keyed row."""

        with self.locked() as conn:
            row = conn.execute(
                "SELECT proposal_id,signature,superseded FROM open_proposals "
                "WHERE line_id=? AND node_id=?",
                (line_id, node_id),
            ).fetchone()
        if row is None:
            return None
        return LineOpenProposal(
            line_id=line_id,
            node_id=node_id,
            proposal_id=row[0],
            signature=row[1],
            superseded=row[2],
        )

    def record_open_proposal(
        self, record: LineOpenProposal, *, actor: GovernedActorContext, now: datetime
    ) -> None:
        """Record the proposal a Line's terminal submitted; a repeat records nothing."""

        with self.locked() as conn:
            row = conn.execute(
                "SELECT proposal_id,signature,superseded FROM open_proposals "
                "WHERE line_id=? AND node_id=?",
                (record.line_id, record.node_id),
            ).fetchone()
            if row is not None and tuple(row) == (
                record.proposal_id,
                record.signature,
                record.superseded,
            ):
                return
            self.append(
                conn,
                "open_proposal",
                {
                    "line_id": record.line_id,
                    "node_id": record.node_id,
                    "proposal_id": record.proposal_id,
                    "signature": record.signature,
                    "superseded": record.superseded,
                },
                actor=actor,
                now=now,
            )

    @staticmethod
    def arm_view(
        data: dict[str, Any], *, pending_automatic: int = 0, pending_explicit: int = 0
    ) -> LineEnablement:
        stopped = data["stops_at"] is not None and data.get("stop_reason") is not None
        return LineEnablement(
            enablement_id=data["arm_id"],
            line=data["line"],
            line_artifact_digest=data["line_artifact_digest"],
            occurrence_epoch=data["occurrence_epoch"],
            triggers=tuple(
                LineTriggerVersion(trigger=trigger, artifact_digest=digest)
                for trigger, digest in sorted(
                    data.get("trigger_pins", {}).items(), key=lambda item: item[0].encode()
                )
            ),
            state="stopped" if stopped else "enabled",
            enabled_at=data["armed_at"],
            enabled_by=data["armed_by"],
            evaluated_until=data["evaluated_until"],
            stopped_at=data["stops_at"] if stopped else None,
            stop_reason=data.get("stop_reason") if stopped else None,
            detail=data.get("detail"),
            pending_automatic=pending_automatic,
            pending_explicit=pending_explicit,
        )

    def occurrence_states(self, line_id: str, occurrence_ids: tuple[str, ...]) -> dict[str, str]:
        # An occurrence identity already names its Line epoch and Trigger.
        with self.locked() as conn:
            return {
                row[0]: row[1]
                for row in conn.execute(
                    "SELECT occurrence_id,disposition FROM pending WHERE line_id=? "
                    + "AND occurrence_id IN ("
                    + ",".join("?" for _ in occurrence_ids)
                    + ")",
                    (line_id, *occurrence_ids),
                )
            }

    def occurrence_obligations(
        self, line_id: str, occurrence_ids: tuple[str, ...]
    ) -> dict[str, tuple[str, str, str | None]]:
        """Map occurrence_id -> (disposition, obligation_state, proposal_id) in one keyed read."""

        with self.locked() as conn:
            return {
                str(row[0]): (str(row[1]), str(row[2]), None if row[3] is None else str(row[3]))
                for row in conn.execute(
                    "SELECT occurrence_id,disposition,obligation_state,proposal_id "
                    "FROM pending WHERE line_id=? AND occurrence_id IN ("
                    + ",".join("?" for _ in occurrence_ids)
                    + ")",
                    (line_id, *occurrence_ids),
                )
            }
