"""Disposable record locations and metadata, backed by the retained journal.

Dirty partitions are named before append. Catch-up verifies their suffixes after
an interrupted write; deleting SQLite rebuilds locations without executing work.
No trigger policy or consumer completion is part of this storage index.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from functools import wraps
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, ParamSpec, TypeVar
from uuid import uuid4

from cruxible_client.contracts.canonical import canonical_bytes
from cruxible_client.contracts.content_memo import ValueMemo
from cruxible_client.contracts.errors import CruxibleError, JournalIntegrityError
from cruxible_client.contracts.temporal import format_datetime
from cruxible_core.exhaust.capture_selectors import landing_logical_source
from cruxible_core.exhaust.payloads import UnavailablePayload, read_payload
from cruxible_core.exhaust.records import (
    JournalPartitionHeadV1,
    JournalStreamIdentityV1,
    StoredProcedureJournalRecordV1,
    journal_genesis_digest,
    journal_stream_key,
    journal_stream_strings,
)
from cruxible_core.indexes.keyset import rows_before
from cruxible_core.indexes.resident import ResidentConnections
from cruxible_core.indexes.sql_batch import insert_rows
from cruxible_core.storage.preview_fence import is_previewing
from cruxible_core.storage.read_positions import unpositioned_operation

if TYPE_CHECKING:
    from cruxible_core.exhaust.backends import LocalJournalBackend

#: Stream JSON is repeated on every selected row. It contains only validated
#: frozen scalar fields; its exact bytes, not the row or a file identity, key it.
_STREAM_IDENTITIES: ValueMemo[JournalStreamIdentityV1] = ValueMemo(capacity=4096)


_LOCK = threading.RLock()
_P = ParamSpec("_P")
_R = TypeVar("_R")
#: Bumped whenever a table or index changes shape: an index file written under
#: another version is migrated or rebuilt from the retained journal, which is
#: the authority (this file is a disposable cache).
_SCHEMA_VERSION = 16
_TABLES = (
    "source_capture_landings",
    "capture_source_tallies",
    "capture_unattributed",
    "capture_contract_names",
    "capture_name_progress",
    "capture_selectors",
    "capture_progress",
    "invocation_locators",
    "invocation_pending",
    "proof_locators",
    "proof_pending",
    "open_runs",
    "run_tallies",
    "records",
    "partitions",
    "run_names",
    "partition_names",
    "streams",
    "index_identity",
    "initialized",
)
#: The proof records a Capture citation reads, by the locators each one names.
PROOF_LOCATOR_KINDS = frozenset(
    {
        "provider_invocation_completed",
        "terminal_egress",
        "produced_capture",
        "source_request_derived",
        "source_read",
    }
)
_PROOF_SCHEMA = """
-- The receipt, Capture and Source occurrence each proof record of a run names
-- (proof_locator), keyed under its interned stream and run so one citation's
-- lookup is a range of its own run whatever other runs name the same locator.
CREATE TABLE IF NOT EXISTS proof_locators (
 record_id INTEGER NOT NULL REFERENCES records(id) ON DELETE CASCADE,
 stream_id INTEGER NOT NULL, run_ref INTEGER NOT NULL, locator TEXT NOT NULL,
 PRIMARY KEY(record_id, locator));
CREATE INDEX IF NOT EXISTS proof_by_locator
 ON proof_locators(stream_id, run_ref, locator, record_id);
CREATE TABLE IF NOT EXISTS proof_pending (
 record_id INTEGER PRIMARY KEY REFERENCES records(id) ON DELETE CASCADE,
 stream_id INTEGER NOT NULL, run_ref INTEGER NOT NULL,
 event_kind TEXT NOT NULL, deferred_at TEXT);
CREATE INDEX IF NOT EXISTS proof_pending_run
 ON proof_pending(stream_id, run_ref, deferred_at, record_id);
CREATE INDEX IF NOT EXISTS proof_pending_run_kind
 ON proof_pending(stream_id, run_ref, event_kind, deferred_at, record_id);
"""


def _text(value: object) -> str | None:
    return value if isinstance(value, str) else None


def proof_locators(event_kind: str, payload: object) -> tuple[str, ...]:
    """The locators a proof record names, read leniently: a malformed field names none.

    ``receipt:`` a producer receipt digest, ``capture:`` a produced Capture's
    digest, ``occurrence:`` the Source occurrence path a Provider completion and
    its derived request and Source read share (scoped by the record's run).
    The resolver re-checks every record it reads, so a locator only says where
    to look; a record that names none is never a citation's proof.
    """

    if not isinstance(payload, dict):
        return ()
    found: list[str | None] = []
    if event_kind == "provider_invocation_completed":
        receipt = payload.get("receipt")
        if digest := _text(payload.get("receipt_digest")):
            found.append("receipt:" + digest)
        if isinstance(receipt, dict) and (path := _text(receipt.get("occurrence_path"))):
            found.append("occurrence:" + path)
    elif event_kind == "source_request_derived":
        if path := _text(payload.get("occurrence_path")):
            found.append("occurrence:" + path)
    elif event_kind == "source_read":
        receipt = payload.get("receipt") or payload.get("manifest")
        if isinstance(receipt, dict) and (path := _text(receipt.get("occurrence_path"))):
            found.append("occurrence:" + path)
        if digest := _text(payload.get("receipt_digest")):
            found.append("source_read:" + digest)
    elif event_kind == "produced_capture":
        if capture := _text(payload.get("capture_digest")):
            found.append("capture:" + capture)
    elif event_kind == "terminal_egress":
        receipt = payload.get("receipt")
        if (
            payload.get("verdict") == "delivered"
            and payload.get("kind") == "emit_capture"
            and isinstance(receipt, dict)
        ):
            if digest := _text(receipt.get("producer_receipt_digest")):
                found.append("receipt:" + digest)
            children = receipt.get("children")
            for child in children if isinstance(children, list) else ():
                if isinstance(child, dict) and (capture := _text(child.get("egress_digest"))):
                    found.append("capture:" + capture)
    return tuple(sorted({item for item in found if item}))


_LANDING_SCHEMA = """
-- Landings by logical source. Each projected produced_capture record keeps one
-- capture_selectors row (its interned stream_id, landing instant and whether
-- its envelope could be read); a landing whose payload is lost keeps a
-- capture_unattributed row instead. Triggers keep capture_source_tallies --
-- landings per (stream_id, logical source, contract digest), and under
-- ('', '') per stream_id the landings no source can be read for -- on every
-- insert and delete.
CREATE TABLE IF NOT EXISTS capture_unattributed (
 record_id INTEGER PRIMARY KEY REFERENCES records(id) ON DELETE CASCADE,
 stream_id INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS capture_source_tallies (
 stream_id INTEGER NOT NULL, logical_source TEXT NOT NULL, contract_digest TEXT NOT NULL,
 landings INTEGER NOT NULL CHECK(landings >= 0),
 PRIMARY KEY(stream_id, logical_source, contract_digest)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS capture_source_latest
 ON capture_selectors(stream_id, logical_source, landed_at, record_id)
 WHERE logical_source IS NOT NULL;
CREATE TRIGGER IF NOT EXISTS capture_landing_attributed AFTER INSERT ON capture_selectors
 WHEN new.stream_id IS NOT NULL AND (new.logical_source IS NOT NULL OR new.source_lost=1) BEGIN
 INSERT INTO capture_source_tallies VALUES(new.stream_id, coalesce(new.logical_source, ''),
  CASE WHEN new.logical_source IS NULL THEN '' ELSE new.contract_digest END, 1)
  ON CONFLICT(stream_id, logical_source, contract_digest) DO UPDATE SET landings=landings+1;
END;
CREATE TRIGGER IF NOT EXISTS capture_landing_unattributed AFTER DELETE ON capture_selectors
 WHEN old.stream_id IS NOT NULL AND (old.logical_source IS NOT NULL OR old.source_lost=1) BEGIN
 UPDATE capture_source_tallies SET landings=landings-1 WHERE stream_id=old.stream_id
  AND logical_source=coalesce(old.logical_source, '')
  AND contract_digest=CASE WHEN old.logical_source IS NULL THEN '' ELSE old.contract_digest END;
 DELETE FROM capture_source_tallies WHERE landings=0 AND stream_id=old.stream_id
  AND logical_source=coalesce(old.logical_source, '')
  AND contract_digest=CASE WHEN old.logical_source IS NULL THEN '' ELSE old.contract_digest END;
END;
CREATE TRIGGER IF NOT EXISTS capture_landing_lost AFTER INSERT ON capture_unattributed BEGIN
 INSERT INTO capture_source_tallies VALUES(new.stream_id, '', '', 1)
  ON CONFLICT(stream_id, logical_source, contract_digest) DO UPDATE SET landings=landings+1;
END;
CREATE TRIGGER IF NOT EXISTS capture_landing_found AFTER DELETE ON capture_unattributed BEGIN
 UPDATE capture_source_tallies SET landings=landings-1
  WHERE stream_id=old.stream_id AND logical_source='' AND contract_digest='';
 DELETE FROM capture_source_tallies WHERE landings=0
  AND stream_id=old.stream_id AND logical_source='' AND contract_digest='';
END;
"""
#: The landing rows' immutability guards: every open installs them (idempotently),
#: so an index file written before a guard existed gains it without a schema move.
#: A guard whose definition changed is renamed, and the old name is dropped. An
#: UPDATE guard is unrestricted (no ``UPDATE OF`` column list): a column list
#: does not fire for writes through the rowid, _rowid_ and oid aliases of an
#: INTEGER PRIMARY KEY.
_LANDING_GUARDS = """
CREATE TRIGGER IF NOT EXISTS capture_landing_once BEFORE INSERT ON capture_selectors
 WHEN EXISTS(SELECT 1 FROM capture_selectors WHERE record_id=new.record_id) BEGIN
 SELECT RAISE(ABORT, 'a projected landing is never replaced');
END;
CREATE TRIGGER IF NOT EXISTS capture_landing_sealed BEFORE UPDATE ON capture_selectors
 WHEN old.record_id IS NOT new.record_id
 OR old.logical_source IS NOT new.logical_source OR old.contract_digest IS NOT new.contract_digest
 OR old.stream_id IS NOT new.stream_id OR old.source_lost IS NOT new.source_lost BEGIN
 SELECT RAISE(ABORT, 'a projected landing keeps its record, source, contract and stream');
END;
CREATE TRIGGER IF NOT EXISTS capture_unattributed_once BEFORE INSERT ON capture_unattributed
 WHEN EXISTS(SELECT 1 FROM capture_unattributed WHERE record_id=new.record_id) BEGIN
 SELECT RAISE(ABORT, 'an unattributed landing is never replaced');
END;
CREATE TRIGGER IF NOT EXISTS capture_unattributed_fixed BEFORE UPDATE ON capture_unattributed
 WHEN old.record_id IS NOT new.record_id OR old.stream_id IS NOT new.stream_id BEGIN
 SELECT RAISE(ABORT, 'an unattributed landing keeps its stream');
END;
"""
_RETIRED_LANDING_GUARDS = ("capture_landing_fixed", "capture_landing_frozen")
# Contract-specific locators cannot order all a source's contracts together.
# Install on first open of an existing v16 projection, never rebuild its rows.
_SOURCE_HISTORY_INDEX = """
CREATE INDEX IF NOT EXISTS source_capture_history
 ON source_capture_landings(stream_id, source_id, recorded_at DESC, record_id DESC);
"""
_LANDING_SCHEMA += _LANDING_GUARDS + _SOURCE_HISTORY_INDEX
_SCHEMA = (
    """
CREATE TABLE IF NOT EXISTS initialized (singleton INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS index_identity (singleton INTEGER PRIMARY KEY, identity TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS streams (
 id INTEGER PRIMARY KEY, stream TEXT NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS partition_names (
 id INTEGER PRIMARY KEY, partition_id TEXT NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS run_names (
 id INTEGER PRIMARY KEY, run_id TEXT NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS partitions (
 stream_id INTEGER NOT NULL, part_id INTEGER NOT NULL, end_offset INTEGER NOT NULL,
 sequence INTEGER NOT NULL, digest NOT NULL, signature TEXT NOT NULL,
 PRIMARY KEY(stream_id, part_id));
CREATE TABLE IF NOT EXISTS records (
 id INTEGER PRIMARY KEY AUTOINCREMENT, stream_id INTEGER NOT NULL, part_id INTEGER NOT NULL,
 sequence INTEGER NOT NULL, offset INTEGER NOT NULL, size INTEGER NOT NULL,
 digest NOT NULL, previous NOT NULL, event_kind TEXT NOT NULL,
 run_ref INTEGER, occurrence_id TEXT, payload_digest NOT NULL, recorded_at TEXT NOT NULL,
 UNIQUE(stream_id, part_id, sequence));
CREATE INDEX IF NOT EXISTS records_payload ON records(stream_id, event_kind, payload_digest);
CREATE INDEX IF NOT EXISTS records_run_kind
 ON records(stream_id, run_ref, event_kind, sequence) WHERE run_ref IS NOT NULL;
CREATE TABLE IF NOT EXISTS event_newest (
 stream_id INTEGER NOT NULL, event_kind TEXT NOT NULL,
 recorded_at TEXT NOT NULL, partition_id TEXT NOT NULL, sequence INTEGER NOT NULL,
 record_id INTEGER NOT NULL,
 PRIMARY KEY(stream_id, event_kind, recorded_at, partition_id, sequence)
) WITHOUT ROWID;
CREATE TRIGGER IF NOT EXISTS event_newest_insert AFTER INSERT ON records BEGIN
 INSERT INTO event_newest(stream_id, event_kind, recorded_at, partition_id, sequence, record_id)
  VALUES(new.stream_id, new.event_kind, new.recorded_at,
   (SELECT partition_id FROM partition_names WHERE id=new.part_id),
   new.sequence, new.id);
END;
CREATE TRIGGER IF NOT EXISTS event_newest_delete AFTER DELETE ON records BEGIN
 DELETE FROM event_newest
  WHERE stream_id=old.stream_id AND event_kind=old.event_kind
   AND recorded_at=old.recorded_at
   AND partition_id=(SELECT partition_id FROM partition_names WHERE id=old.part_id)
   AND sequence=old.sequence;
END;
CREATE INDEX IF NOT EXISTS records_occurrence
 ON records(stream_id, part_id, occurrence_id, event_kind, sequence)
 WHERE occurrence_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS capture_selectors (
 record_id INTEGER PRIMARY KEY REFERENCES records(id) ON DELETE CASCADE,
 contract_digest TEXT NOT NULL, logical_source TEXT, contract_identity TEXT,
 stream_id INTEGER, landed_at TEXT, source_lost INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS capture_contract_names (digest TEXT PRIMARY KEY, identity TEXT);
CREATE TABLE IF NOT EXISTS capture_name_progress
 (stream_id INTEGER PRIMARY KEY, record_id INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS capture_name
 ON capture_selectors(contract_identity, logical_source, record_id);
CREATE INDEX IF NOT EXISTS capture_contract ON capture_selectors(contract_digest, record_id);
CREATE INDEX IF NOT EXISTS capture_selectors_stream_record
 ON capture_selectors(stream_id, record_id);
CREATE INDEX IF NOT EXISTS capture_contract_source
 ON capture_selectors(contract_digest, logical_source, record_id) WHERE logical_source IS NOT NULL;
CREATE INDEX IF NOT EXISTS records_kind_position ON records(stream_id, event_kind, id);
CREATE INDEX IF NOT EXISTS records_stream_position ON records(stream_id, id);
CREATE INDEX IF NOT EXISTS records_partition_position
 ON records(stream_id, part_id, event_kind, id) WHERE event_kind='admission_bound';
CREATE TABLE IF NOT EXISTS capture_progress (
 stream_id INTEGER PRIMARY KEY, record_id INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS source_capture_landings (
 record_id INTEGER PRIMARY KEY REFERENCES records(id) ON DELETE CASCADE,
 stream_id INTEGER NOT NULL, source_id TEXT NOT NULL, logical_source TEXT NOT NULL,
 contract_digest TEXT NOT NULL, contract_identity TEXT, capture_digest TEXT NOT NULL,
 recorded_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS source_capture_by_digest
 ON source_capture_landings(stream_id, source_id, capture_digest);
CREATE INDEX IF NOT EXISTS source_capture_latest_digest
 ON source_capture_landings(
  stream_id, source_id, logical_source, contract_digest, recorded_at DESC, record_id DESC);
CREATE INDEX IF NOT EXISTS source_capture_latest_identity
 ON source_capture_landings(
  stream_id, source_id, logical_source, contract_identity, recorded_at DESC, record_id DESC);
"""
    + _LANDING_SCHEMA
    + """-- The Provider invocation each provider_invocation_started record names.
CREATE TABLE IF NOT EXISTS invocation_locators (
 record_id INTEGER PRIMARY KEY REFERENCES records(id) ON DELETE CASCADE,
 invocation_id TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS invocation_by_id ON invocation_locators(invocation_id, record_id);
CREATE TABLE IF NOT EXISTS invocation_pending (
 record_id INTEGER PRIMARY KEY REFERENCES records(id) ON DELETE CASCADE,
 stream_id INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS invocation_pending_stream ON invocation_pending(stream_id, record_id);
"""
    + _PROOF_SCHEMA
    + """-- Admissions whose run has no attempt_finalized record yet, keyed by the
-- admission row: running runs are read without visiting finished ones.
CREATE TABLE IF NOT EXISTS open_runs (
 row_id INTEGER PRIMARY KEY, stream_id INTEGER NOT NULL, part_id INTEGER NOT NULL,
 run_ref INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS open_runs_run ON open_runs(stream_id, run_ref);
CREATE INDEX IF NOT EXISTS open_runs_stream ON open_runs(stream_id, row_id);
CREATE INDEX IF NOT EXISTS open_runs_partition ON open_runs(stream_id, part_id, row_id);
-- Admission counts per partition and, under part_id 0 (never a valid
-- partition_names.id), per stream: a count never visits the admissions it counts.
CREATE TABLE IF NOT EXISTS run_tallies (
 stream_id INTEGER NOT NULL, part_id INTEGER NOT NULL, admitted INTEGER NOT NULL,
 PRIMARY KEY(stream_id, part_id));
-- Triggers keep both current on every insert and delete of an indexed record,
-- including a partition rebuilt after replacement.
CREATE TRIGGER IF NOT EXISTS records_inserted AFTER INSERT ON records
 WHEN new.event_kind IN ('provider_invocation_started','admission_bound','attempt_finalized',
  'provider_invocation_completed','terminal_egress','produced_capture','source_request_derived',
  'source_read')
 BEGIN
 INSERT INTO invocation_pending SELECT new.id, new.stream_id
  WHERE new.event_kind='provider_invocation_started';
 INSERT INTO proof_pending SELECT new.id, new.stream_id, new.run_ref, new.event_kind, NULL
  WHERE new.run_ref IS NOT NULL AND new.event_kind IN ('provider_invocation_completed',
  'terminal_egress','produced_capture','source_request_derived','source_read');
 INSERT INTO run_tallies SELECT new.stream_id,new.part_id,1
  WHERE new.event_kind='admission_bound' AND new.run_ref IS NOT NULL
  ON CONFLICT(stream_id,part_id) DO UPDATE SET admitted=admitted+1;
 INSERT INTO run_tallies SELECT new.stream_id,0,1
  WHERE new.event_kind='admission_bound' AND new.run_ref IS NOT NULL
  ON CONFLICT(stream_id,part_id) DO UPDATE SET admitted=admitted+1;
 INSERT INTO open_runs SELECT new.id,new.stream_id,new.part_id,new.run_ref
  WHERE new.event_kind='admission_bound' AND new.run_ref IS NOT NULL
  AND NOT EXISTS(SELECT 1 FROM records f WHERE f.stream_id=new.stream_id
  AND f.run_ref=new.run_ref AND f.event_kind='attempt_finalized');
 DELETE FROM open_runs WHERE new.event_kind='attempt_finalized' AND new.run_ref IS NOT NULL
  AND stream_id=new.stream_id AND run_ref=new.run_ref;
END;
CREATE TRIGGER IF NOT EXISTS records_unadmitted AFTER DELETE ON records
 WHEN old.event_kind='admission_bound' AND old.run_ref IS NOT NULL BEGIN
 UPDATE run_tallies SET admitted=admitted-1
  WHERE stream_id=old.stream_id AND part_id IN (old.part_id,0);
 DELETE FROM open_runs WHERE row_id=old.id;
END;
CREATE TRIGGER IF NOT EXISTS records_unfinalized AFTER DELETE ON records
 WHEN old.event_kind='attempt_finalized' AND old.run_ref IS NOT NULL BEGIN
 INSERT OR IGNORE INTO open_runs SELECT a.id,a.stream_id,a.part_id,a.run_ref
  FROM records a WHERE a.stream_id=old.stream_id AND a.run_ref=old.run_ref
  AND a.event_kind='admission_bound' AND NOT EXISTS(SELECT 1 FROM records f
  WHERE f.stream_id=old.stream_id AND f.run_ref=old.run_ref AND f.event_kind='attempt_finalized');
END;
"""
)


def journal_locked(function: Callable[_P, _R]) -> Callable[_P, _R]:
    @wraps(function)
    def locked(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        with _LOCK:
            return function(*args, **kwargs)

    return locked


def _statements(conn: sqlite3.Connection, script: str) -> None:
    """Run a schema script statement by statement, inside the caller's transaction."""

    statement = ""
    for line in script.splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            conn.execute(statement)
            statement = ""


def _install_landing_guards(conn: sqlite3.Connection) -> None:
    """Install the landing rows' guards if missing; a no-op (no schema change) when present.

    Every statement is idempotent on its own (DROP ... IF EXISTS, CREATE ... IF
    NOT EXISTS), so processes opening the same file at once never act on what
    another has already changed.
    """

    for name in _RETIRED_LANDING_GUARDS:
        conn.execute(f"DROP TRIGGER IF EXISTS {name}")
    _statements(conn, _LANDING_GUARDS)


def _pack_digest(value: str) -> bytes | str:
    """Pack canonical ``sha256:<64 hex>`` digests to 32-byte BLOBs for index density."""

    if value.startswith("sha256:") and len(value) == 71:
        try:
            return bytes.fromhex(value[7:])
        except ValueError:
            return value
    return value


def _unpack_digest(value: object) -> str:
    if isinstance(value, (bytes, memoryview)):
        return "sha256:" + bytes(value).hex()
    return str(value)


def _intern_stream(conn: sqlite3.Connection, stream_key: str) -> int:
    row = conn.execute("SELECT id FROM streams WHERE stream=?", (stream_key,)).fetchone()
    if row is not None:
        return int(row[0])
    conn.execute("INSERT OR IGNORE INTO streams(stream) VALUES (?)", (stream_key,))
    return int(conn.execute("SELECT id FROM streams WHERE stream=?", (stream_key,)).fetchone()[0])


def _lookup_stream(conn: sqlite3.Connection, stream_key: str) -> int | None:
    row = conn.execute("SELECT id FROM streams WHERE stream=?", (stream_key,)).fetchone()
    return None if row is None else int(row[0])


def _intern_partition(conn: sqlite3.Connection, partition_id: str) -> int:
    row = conn.execute(
        "SELECT id FROM partition_names WHERE partition_id=?", (partition_id,)
    ).fetchone()
    if row is not None:
        return int(row[0])
    conn.execute("INSERT OR IGNORE INTO partition_names(partition_id) VALUES (?)", (partition_id,))
    return int(
        conn.execute(
            "SELECT id FROM partition_names WHERE partition_id=?", (partition_id,)
        ).fetchone()[0]
    )


def _lookup_partition(conn: sqlite3.Connection, partition_id: str) -> int | None:
    row = conn.execute(
        "SELECT id FROM partition_names WHERE partition_id=?", (partition_id,)
    ).fetchone()
    return None if row is None else int(row[0])


def _intern_run(conn: sqlite3.Connection, run_id: str | None) -> int | None:
    if run_id is None:
        return None
    row = conn.execute("SELECT id FROM run_names WHERE run_id=?", (run_id,)).fetchone()
    if row is not None:
        return int(row[0])
    conn.execute("INSERT OR IGNORE INTO run_names(run_id) VALUES (?)", (run_id,))
    return int(conn.execute("SELECT id FROM run_names WHERE run_id=?", (run_id,)).fetchone()[0])


def _lookup_run(conn: sqlite3.Connection, run_id: str) -> int | None:
    row = conn.execute("SELECT id FROM run_names WHERE run_id=?", (run_id,)).fetchone()
    return None if row is None else int(row[0])


def _resolve_stream_arg(conn: sqlite3.Connection, key: str | int) -> int | None:
    if isinstance(key, int):
        return key
    return _lookup_stream(conn, key)


def _locator_event_kinds(locators: Iterable[str]) -> frozenset[str]:
    """Return the subset of ``PROOF_LOCATOR_KINDS`` that can emit any locator in *locators*."""

    kinds: set[str] = set()
    for locator in locators:
        if locator.startswith("source_read:"):
            kinds.add("source_read")
        elif locator.startswith("capture:"):
            kinds.update(("produced_capture", "terminal_egress"))
        elif locator.startswith("receipt:"):
            kinds.update(("provider_invocation_completed", "terminal_egress"))
        else:
            return PROOF_LOCATOR_KINDS
    return frozenset(kinds)


def _present_locators(
    conn: sqlite3.Connection,
    stream_id: int,
    run_ref: int,
    locators: tuple[str, ...],
) -> set[str]:
    """Return the subset of *locators* already indexed in ``proof_locators``."""

    if not locators:
        return set()
    marks = ",".join("?" for _ in locators)
    return {
        str(row[0])
        for row in conn.execute(
            "SELECT DISTINCT locator FROM proof_locators INDEXED BY proof_by_locator "
            f"WHERE stream_id=? AND run_ref=? AND locator IN ({marks})",
            (stream_id, run_ref, *locators),
        )
    }


def _direct_located_rows(
    conn: sqlite3.Connection, key: str | int, run_id: str, locators: tuple[str, ...]
) -> list[sqlite3.Row]:
    """Only the run's records directly naming one of ``locators``, in journal order."""

    if not locators:
        return []
    stream_id = _resolve_stream_arg(conn, key)
    run_ref = _lookup_run(conn, run_id)
    if stream_id is None or run_ref is None:
        return []
    marks = ",".join("?" for _ in locators)
    return conn.execute(
        "SELECT r.*, s.stream AS stream, p.partition_id AS partition_id, rn.run_id AS run_id "
        "FROM records r "
        "JOIN streams s ON s.id=r.stream_id "
        "JOIN partition_names p ON p.id=r.part_id "
        "LEFT JOIN run_names rn ON rn.id=r.run_ref "
        "WHERE r.id IN ("
        "SELECT record_id FROM proof_locators INDEXED BY proof_by_locator "
        f"WHERE stream_id=? AND run_ref=? AND locator IN ({marks})) "
        "ORDER BY p.partition_id, r.sequence",
        (stream_id, run_ref, *locators),
    ).fetchall()


def _cited_rows(
    conn: sqlite3.Connection, key: str | int, run_id: str, locators: tuple[str, ...]
) -> list[sqlite3.Row]:
    """The run's records a citation of these locators reads, in journal order."""

    stream_id = _resolve_stream_arg(conn, key)
    run_ref = _lookup_run(conn, run_id)
    if stream_id is None or run_ref is None:
        return []
    marks = ",".join("?" for _ in locators)
    return conn.execute(
        "WITH cited(record_id) AS (SELECT record_id FROM proof_locators "
        "INDEXED BY proof_by_locator "
        f"WHERE stream_id=? AND run_ref=? AND locator IN ({marks})), "
        "occurrences(locator) AS (SELECT l.locator FROM cited c "
        "JOIN proof_locators l ON l.record_id=c.record_id "
        "AND l.locator >= 'occurrence:' AND l.locator < 'occurrence;') "
        "SELECT r.*, s.stream AS stream, p.partition_id AS partition_id, rn.run_id AS run_id "
        "FROM records r "
        "JOIN streams s ON s.id=r.stream_id "
        "JOIN partition_names p ON p.id=r.part_id "
        "LEFT JOIN run_names rn ON rn.id=r.run_ref "
        "WHERE r.id IN ("
        "SELECT record_id FROM cited "
        "UNION SELECT o.record_id FROM proof_locators o INDEXED BY proof_by_locator "
        "WHERE o.stream_id=? AND o.run_ref=? AND o.locator IN (SELECT locator FROM occurrences) "
        "UNION SELECT a.id FROM records a INDEXED BY records_run_kind "
        "WHERE a.stream_id=? AND a.run_ref=? AND a.event_kind='admission_bound') "
        "ORDER BY p.partition_id, r.sequence",
        (stream_id, run_ref, *locators, stream_id, run_ref, stream_id, run_ref),
    ).fetchall()


def _iter_pending_deferred_range(
    conn: sqlite3.Connection,
    base: str,
    *,
    stream_id: int,
    run_ref: int,
    kind: str,
    lower_exclusive: str | None,
    upper_exclusive: str | None,
    chunk_size: int,
) -> Iterator[sqlite3.Row]:
    """Iterate non-NULL deferred_at rows in native proof_pending_run_kind order via
    exact O(chunk_size) B-tree seeks (current bucket first, then next deferred_at)."""

    last_key: tuple[str, int] | None = None
    while True:
        batch: list[sqlite3.Row] = []
        if last_key is not None:
            batch = conn.execute(
                base
                + "WHERE p.stream_id=? AND p.run_ref=? AND p.event_kind=? "
                + "AND p.deferred_at=? AND p.record_id>? "
                + "ORDER BY p.record_id LIMIT ?",
                (stream_id, run_ref, kind, last_key[0], last_key[1], chunk_size),
            ).fetchall()
        if not batch:
            effective_lower = last_key[0] if last_key is not None else lower_exclusive
            if effective_lower is not None and upper_exclusive is not None:
                batch = conn.execute(
                    base
                    + "WHERE p.stream_id=? AND p.run_ref=? AND p.event_kind=? "
                    + "AND p.deferred_at>? AND p.deferred_at<? "
                    + "ORDER BY p.deferred_at, p.record_id LIMIT ?",
                    (stream_id, run_ref, kind, effective_lower, upper_exclusive, chunk_size),
                ).fetchall()
            elif effective_lower is not None:
                batch = conn.execute(
                    base
                    + "WHERE p.stream_id=? AND p.run_ref=? AND p.event_kind=? "
                    + "AND p.deferred_at>? "
                    + "ORDER BY p.deferred_at, p.record_id LIMIT ?",
                    (stream_id, run_ref, kind, effective_lower, chunk_size),
                ).fetchall()
            elif upper_exclusive is not None:
                batch = conn.execute(
                    base
                    + "WHERE p.stream_id=? AND p.run_ref=? AND p.event_kind=? "
                    + "AND p.deferred_at IS NOT NULL AND p.deferred_at<? "
                    + "ORDER BY p.deferred_at, p.record_id LIMIT ?",
                    (stream_id, run_ref, kind, upper_exclusive, chunk_size),
                ).fetchall()
            else:
                batch = conn.execute(
                    base
                    + "WHERE p.stream_id=? AND p.run_ref=? AND p.event_kind=? "
                    + "AND p.deferred_at IS NOT NULL "
                    + "ORDER BY p.deferred_at, p.record_id LIMIT ?",
                    (stream_id, run_ref, kind, chunk_size),
                ).fetchall()
        if not batch:
            break
        for row in batch:
            last_key = (str(row["_pending_deferred_at"]), int(row["id"]))
            yield row


def _iter_pending_rows_by_kinds(
    conn: sqlite3.Connection,
    stream_id: int,
    run_ref: int,
    *,
    head: str | None,
    event_kinds: frozenset[str],
    chunk_size: int = 8,
    retry: bool = False,
) -> Iterator[sqlite3.Row]:
    """Yield due pending proof records for *event_kinds* via ``proof_pending_run_kind``.

    Uses bounded keyset chunks (``chunk_size=1`` for ``first_match`` lookups) so
    a match near the start never materializes unrelated pending records or
    conflicts with ``DELETE FROM proof_pending`` inside the caller loop.

    Ordering guarantees that re-deferring an unavailable row to ``dest = head or ""``
    can NEVER place it ahead of the cursor in the same pass:
    - When ``head is not None and not retry``: visits ``NULL``, ``< head``, ``> head``
      (skipping ``= head``, where failures land).
    - When ``head is None or retry``: visits ``= dest`` FIRST (monotonic ``record_id``),
      then ``< dest`` (when ``dest != ""``), then ``> dest``, then ``NULL``; any row
      re-deferred to ``dest`` lands strictly behind the cursor.
    """

    base = (
        "SELECT r.*, s.stream AS stream, pn.partition_id AS partition_id, "
        "rn.run_id AS run_id, p.deferred_at AS _pending_deferred_at "
        "FROM proof_pending p INDEXED BY proof_pending_run_kind "
        "JOIN records r ON r.id=p.record_id "
        "JOIN streams s ON s.id=r.stream_id "
        "JOIN partition_names pn ON pn.id=r.part_id "
        "LEFT JOIN run_names rn ON rn.id=r.run_ref "
    )

    def _yield_null(kind: str) -> Iterator[sqlite3.Row]:
        last_id = -1
        while True:
            batch = conn.execute(
                base
                + "WHERE p.stream_id=? AND p.run_ref=? AND p.event_kind=? "
                + "AND p.deferred_at IS NULL AND p.record_id>? "
                + "ORDER BY p.record_id LIMIT ?",
                (stream_id, run_ref, kind, last_id, chunk_size),
            ).fetchall()
            if not batch:
                break
            for row in batch:
                last_id = int(row["id"])
                yield row

    def _yield_exact(kind: str, deferred_val: str) -> Iterator[sqlite3.Row]:
        last_id = -1
        while True:
            batch = conn.execute(
                base
                + "WHERE p.stream_id=? AND p.run_ref=? AND p.event_kind=? "
                + "AND p.deferred_at=? AND p.record_id>? "
                + "ORDER BY p.record_id LIMIT ?",
                (stream_id, run_ref, kind, deferred_val, last_id, chunk_size),
            ).fetchall()
            if not batch:
                break
            for row in batch:
                last_id = int(row["id"])
                yield row

    for kind in sorted(event_kinds):
        if head is None or retry:
            dest = head or ""
            yield from _yield_exact(kind, dest)
            if dest:
                yield from _iter_pending_deferred_range(
                    conn,
                    base,
                    stream_id=stream_id,
                    run_ref=run_ref,
                    kind=kind,
                    lower_exclusive=None,
                    upper_exclusive=dest,
                    chunk_size=chunk_size,
                )
            yield from _iter_pending_deferred_range(
                conn,
                base,
                stream_id=stream_id,
                run_ref=run_ref,
                kind=kind,
                lower_exclusive=dest,
                upper_exclusive=None,
                chunk_size=chunk_size,
            )
            yield from _yield_null(kind)
            continue
        yield from _yield_null(kind)
        yield from _iter_pending_deferred_range(
            conn,
            base,
            stream_id=stream_id,
            run_ref=run_ref,
            kind=kind,
            lower_exclusive=None,
            upper_exclusive=head,
            chunk_size=chunk_size,
        )
        yield from _iter_pending_deferred_range(
            conn,
            base,
            stream_id=stream_id,
            run_ref=run_ref,
            kind=kind,
            lower_exclusive=head,
            upper_exclusive=None,
            chunk_size=chunk_size,
        )


def _pending_rows(
    conn: sqlite3.Connection, key: str | int, run_id: str, *, head: str | None
) -> list[sqlite3.Row]:
    """The run's pending proof records to project now."""

    stream_id = _resolve_stream_arg(conn, key)
    run_ref = _lookup_run(conn, run_id)
    if stream_id is None or run_ref is None:
        return []
    if head is None:
        return conn.execute(
            "SELECT r.*, s.stream AS stream, pn.partition_id AS partition_id, rn.run_id AS run_id "
            "FROM proof_pending p INDEXED BY proof_pending_run "
            "JOIN records r ON r.id=p.record_id "
            "JOIN streams s ON s.id=r.stream_id "
            "JOIN partition_names pn ON pn.id=r.part_id "
            "LEFT JOIN run_names rn ON rn.id=r.run_ref "
            "WHERE p.stream_id=? AND p.run_ref=? "
            "ORDER BY p.record_id",
            (stream_id, run_ref),
        ).fetchall()
    due = (
        "SELECT record_id FROM proof_pending INDEXED BY proof_pending_run "
        "WHERE stream_id=? AND run_ref=? AND deferred_at "
    )
    return conn.execute(
        "SELECT r.*, s.stream AS stream, pn.partition_id AS partition_id, rn.run_id AS run_id "
        "FROM records r "
        "JOIN streams s ON s.id=r.stream_id "
        "JOIN partition_names pn ON pn.id=r.part_id "
        "LEFT JOIN run_names rn ON rn.id=r.run_ref "
        "WHERE r.id IN ("
        + due
        + "IS NULL UNION ALL "
        + due
        + "< ? UNION ALL "
        + due
        + "> ?) ORDER BY r.id",
        (stream_id, run_ref, stream_id, run_ref, head, stream_id, run_ref, head),
    ).fetchall()


def _landing_head(bodies: Any) -> str | None:
    """The body store's landing head as one token, or None when it cannot be read."""

    try:
        head = bodies.landings.head()
        return f"{head.identity}:{head.sequence}"
    except Exception:  # noqa: BLE001 -- no head: every deferred record is retried
        return None


def _rebuild_schema(conn: sqlite3.Connection) -> None:
    """Rebuild an index file of any other schema version from the retained journal.

    The index is derived: its tables are dropped and recreated, and the
    journal refills them. One immediate transaction re-checks the version, so
    concurrent openers rebuild once. A rebuild changes the index identity and
    so invalidates existing page keys.
    """

    conn.execute("BEGIN IMMEDIATE")
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version != _SCHEMA_VERSION:
            for table in _TABLES:
                conn.execute(f"DROP TABLE IF EXISTS {table}")
            _statements(conn, _SCHEMA)
            conn.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _key(stream: JournalStreamIdentityV1) -> str:
    return journal_stream_key(stream)


#: A partition's dirty marker (file name, bytes), by the identity's strings.
_DIRTY_MARKERS: ValueMemo[tuple[str, bytes]] = ValueMemo(capacity=4096)


def _dirty_marker(stream: JournalStreamIdentityV1, partition_id: str) -> tuple[str, bytes]:
    def derive() -> tuple[str, bytes]:
        value = canonical_bytes(
            {"stream": stream.model_dump(mode="json"), "partition_id": partition_id}
        )
        return hashlib.sha256(value).hexdigest(), value

    return _DIRTY_MARKERS.derive((*journal_stream_strings(stream), partition_id), derive)


#: Where a run page stopped: (the index's identity, the admission row's position).
RunLocatorKey = tuple[str, int]


class RunPageInvalidated(Exception):
    """A run page key minted before the index was rebuilt: continue from page one."""


@dataclass(frozen=True)
class RunLocator:
    """One admitted run as the index locates it, without reading any payload."""

    run_id: str
    admitted_at: str
    partition_id: str
    admission_payload_digest: str
    #: The ``attempt_finalized`` payload; ``None`` while the run is running.
    final_payload_digest: str | None
    nodes_done: int
    index_identity: str
    #: The admission record's position in the index: immutable once written.
    row_id: int

    @property
    def finished(self) -> bool:
        return self.final_payload_digest is not None

    @property
    def key(self) -> RunLocatorKey:
        return (self.index_identity, self.row_id)


@dataclass(frozen=True)
class EventLocator:
    """One indexed record as a newest-first event read locates it, without its payload.

    ``position`` is the record's sequence in its partition.
    """

    record_id: int
    recorded_at: str
    partition_id: str
    position: int
    run_id: str | None
    payload_digest: str


#: Landings projected per transaction.
_LANDING_CHUNK = 1024


@dataclass(frozen=True)
class SourceCaptureLanding:
    record_id: int
    recorded_at: str
    run_id: str
    logical_source: str
    contract_digest: str
    capture_digest: str


@dataclass(frozen=True)
class SourceLandings:
    """One logical source: its landings per contract digest and its newest landing's record."""

    source: str
    counts: tuple[tuple[str, int], ...]
    latest: EventLocator


@dataclass(frozen=True)
class SourceLandingPage:
    """A page of sources, the last one when more follow, and the stream's unattributed landings."""

    sources: tuple[SourceLandings, ...]
    stop: str | None
    unattributed: int


def source_landing_page(
    conn: sqlite3.Connection, stream: str | int, *, limit: int, after: str | None
) -> SourceLandingPage:
    """Up to ``limit`` sources after ``after``, from the tallies and one seek per source.

    One walk of ``capture_source_tallies`` in key order, stopped at the first
    row of the source after the page; one ``capture_source_latest`` seek per
    source for its newest landing (latest landing instant, ties to the later
    record); one key read of the stream's unattributed tally.
    """

    stream_id = _resolve_stream_arg(conn, stream)
    if stream_id is None:
        return SourceLandingPage(sources=(), stop=None, unattributed=0)
    page: list[tuple[str, list[tuple[str, int]]]] = []
    more = False
    cursor = conn.execute(
        "SELECT logical_source, contract_digest, landings FROM capture_source_tallies "
        "WHERE stream_id=? AND logical_source>? ORDER BY logical_source, contract_digest",
        (stream_id, "" if after is None else after),
    )
    try:
        for source, contract, count in cursor:
            if not page or page[-1][0] != source:
                if len(page) == limit:
                    more = True
                    break
                page.append((str(source), []))
            page[-1][1].append((str(contract), int(count)))
    finally:
        cursor.close()
    sources: list[SourceLandings] = []
    for source, counts in page:
        row = conn.execute(
            "SELECT r.id,r.recorded_at,pn.partition_id,r.sequence,rn.run_id,r.payload_digest "
            "FROM capture_selectors c INDEXED BY capture_source_latest "
            "JOIN records r ON r.id=c.record_id "
            "JOIN partition_names pn ON pn.id=r.part_id "
            "LEFT JOIN run_names rn ON rn.id=r.run_ref "
            "WHERE c.stream_id=? AND c.logical_source=? "
            "ORDER BY c.landed_at DESC, c.record_id DESC LIMIT 1",
            (stream_id, source),
        ).fetchone()
        sources.append(
            SourceLandings(
                source=source,
                counts=tuple(counts),
                latest=EventLocator(
                    record_id=int(row[0]),
                    recorded_at=str(row[1]),
                    partition_id=str(row[2]),
                    position=int(row[3]),
                    run_id=None if row[4] is None else str(row[4]),
                    payload_digest=_unpack_digest(row[5]),
                ),
            )
        )
    lost = conn.execute(
        "SELECT landings FROM capture_source_tallies "
        "WHERE stream_id=? AND logical_source='' AND contract_digest=''",
        (stream_id,),
    ).fetchone()
    return SourceLandingPage(
        sources=tuple(sources),
        stop=sources[-1].source if more and sources else None,
        unattributed=0 if lost is None else int(lost[0]),
    )


#: This process's resident connection to each journal index file (setup once per
#: open; see ``indexes.resident``), used under ``_LOCK``.
_RESIDENT = ResidentConnections(lock=lambda: _LOCK)


def _after_fork_in_child() -> None:
    # A lock held by another thread at fork time is never released in the child.
    global _LOCK
    _LOCK = threading.RLock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork_in_child)


class JournalIndex:
    def __init__(self, backend: LocalJournalBackend) -> None:
        self.backend = backend
        self.path = backend.root / "event-index.sqlite3"
        self.dirty = backend.root / "index-dirty"

    def _open_preview_memory(self) -> sqlite3.Connection:
        """Open a strictly read-only in-memory snapshot of the journal index during preview.

        Copies any existing index file without creating WAL/SHM sidecars or mutating disk,
        then catches up any dirty markers in memory without unlinking them on disk.
        """
        conn = sqlite3.connect(":memory:", check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            if self.path.is_symlink():
                raise JournalIntegrityError("journal index must be a regular file")
            loaded = False
            if self.path.is_file():
                wal_path = Path(f"{self.path}-wal")
                has_wal = wal_path.exists() and wal_path.stat().st_size > 0
                uri = (
                    f"file:{self.path}?mode=ro"
                    if has_wal
                    else f"file:{self.path}?mode=ro&immutable=1"
                )
                try:
                    source = sqlite3.connect(uri, uri=True, timeout=30.0, check_same_thread=False)
                    try:
                        source.backup(conn)
                    finally:
                        source.close()
                    if conn.execute("PRAGMA user_version").fetchone()[0] == _SCHEMA_VERSION:
                        loaded = True
                except sqlite3.OperationalError:
                    loaded = False
            if not loaded:
                _rebuild_schema(conn)
                if self.backend._streams_root.is_dir():
                    for identity in self.backend._streams_root.glob("*/*/identity.json"):
                        raw = json.loads(identity.read_bytes())
                        self._sync(
                            conn,
                            JournalStreamIdentityV1.model_validate(raw["stream"]),
                            raw["partition_id"],
                        )
            elif self.dirty.exists():
                for marker in self.dirty.iterdir():
                    raw = json.loads(marker.read_bytes())
                    self._sync(
                        conn,
                        JournalStreamIdentityV1.model_validate(raw["stream"]),
                        raw["partition_id"],
                    )
        except BaseException:
            conn.close()
            raise
        return conn

    def _open(self) -> sqlite3.Connection:
        """Connect, migrate and initialize the index file once for this process."""

        import time

        conn = sqlite3.connect(self.path, timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout=30000")
            # SQLite returns SQLITE_BUSY immediately (without waiting on
            # busy_timeout) when concurrent connections switch a DELETE-mode
            # database to WAL at the same instant; retry briefly on lock race.
            for attempt in range(20):
                try:
                    mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
                    if mode != "wal":
                        conn.execute("PRAGMA journal_mode=WAL")
                    break
                except sqlite3.OperationalError as exc:
                    if attempt == 19 or (
                        "locked" not in str(exc).lower() and "busy" not in str(exc).lower()
                    ):
                        raise
                    time.sleep(0.01 * (attempt + 1))
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA foreign_keys=ON")
            if conn.execute("PRAGMA user_version").fetchone()[0] != _SCHEMA_VERSION:
                _rebuild_schema(conn)
            _install_landing_guards(conn)
            conn.execute(_SOURCE_HISTORY_INDEX)
            conn.execute("INSERT OR IGNORE INTO index_identity VALUES(1,?)", (uuid4().hex,))
            if not conn.execute("SELECT 1 FROM initialized").fetchone():
                for identity in self.backend._streams_root.glob("*/*/identity.json"):
                    raw = json.loads(identity.read_bytes())
                    self._sync(
                        conn,
                        JournalStreamIdentityV1.model_validate(raw["stream"]),
                        raw["partition_id"],
                    )
                conn.execute("INSERT INTO initialized VALUES (1)")
            conn.commit()
        except BaseException:
            conn.close()
            raise
        return conn

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        """This process's resident index connection, in one transaction per operation.

        The operation's writes commit when the block exits and roll back when it
        raises; a nested block shares the outer block's transaction. Dirty
        partitions are caught up first, as on every open before.

        Inside ``previewing()`` nothing on disk is created, synced, or unlinked:
        reads run against an in-memory snapshot.
        """

        if is_previewing():
            conn = self._open_preview_memory()
            try:
                yield conn
            finally:
                conn.close()
            return

        with _RESIDENT.transaction(
            self.path,
            self._open,
            not_regular=lambda: JournalIntegrityError("journal index must be a regular file"),
        ) as (conn, outermost):
            if outermost and self.dirty.exists():
                for marker in self.dirty.iterdir():
                    raw = json.loads(marker.read_bytes())
                    self._sync(
                        conn,
                        JournalStreamIdentityV1.model_validate(raw["stream"]),
                        raw["partition_id"],
                    )
                    conn.commit()
                    marker.unlink()
            yield conn

    def mark_dirty(self, stream: JournalStreamIdentityV1, partition_id: str) -> None:
        from cruxible_core.exhaust.backends import _atomic_write

        with _LOCK:
            self.dirty.mkdir(mode=0o700, exist_ok=True)
            name, value = _dirty_marker(stream, partition_id)
            _atomic_write(self.dirty / name, value)

    def clear_dirty(self, stream: JournalStreamIdentityV1, partition_id: str) -> None:
        name, _ = _dirty_marker(stream, partition_id)
        (self.dirty / name).unlink(missing_ok=True)

    def sync_appended(
        self,
        conn: sqlite3.Connection,
        stream: JournalStreamIdentityV1,
        partition_id: str,
        frames: list[tuple[int, int, StoredProcedureJournalRecordV1]],
        *,
        before: tuple[int, ...] | None,
        after: tuple[int, ...] | None,
        directory: Path,
    ) -> None:
        """Index the just-bound group, only if the log proves the exact extension."""
        first, _, _ = frames[0]
        end = frames[-1][0] + frames[-1][1]
        stream_id = _intern_stream(conn, _key(stream))
        part_id = _intern_partition(conn, partition_id)
        prior = conn.execute(
            "SELECT end_offset,sequence,digest FROM partitions WHERE stream_id=? AND part_id=?",
            (stream_id, part_id),
        ).fetchone()
        record = frames[0][2].record
        if (
            after is None
            or after[2] != end
            or (before is not None and before[:2] != after[:2])
            or (prior is None and (first != 0 or record.sequence != 1))
            or (
                prior is not None
                and (
                    prior[0] != first
                    or prior[1] != record.sequence - 1
                    or _unpack_digest(prior[2]) != record.previous_record_digest
                )
            )
        ):
            self._sync(conn, stream, partition_id, directory=directory)
            raise JournalIntegrityError("journal changed during fenced append")
        rows = []
        run_cache: dict[str, int] = {}
        for offset, size, stored in frames:
            item = stored.record
            run_ref: int | None = None
            if item.run_id is not None:
                run_ref = run_cache.get(item.run_id)
                if run_ref is None:
                    run_ref = _intern_run(conn, item.run_id)
                    assert run_ref is not None
                    run_cache[item.run_id] = run_ref
            rows.append(
                (
                    stream_id,
                    part_id,
                    item.sequence,
                    offset,
                    size,
                    _pack_digest(stored.record_digest),
                    _pack_digest(item.previous_record_digest),
                    item.event_kind,
                    run_ref,
                    item.occurrence_id,
                    _pack_digest(item.payload_digest),
                    format_datetime(item.recorded_at),
                )
            )
        insert_rows(
            conn,
            "records(stream_id,part_id,sequence,offset,size,digest,previous,"
            "event_kind,run_ref,occurrence_id,payload_digest,recorded_at)",
            rows,
        )
        last = frames[-1][2]
        conn.execute(
            "INSERT OR REPLACE INTO partitions VALUES(?,?,?,?,?,?)",
            (
                stream_id,
                part_id,
                end,
                last.record.sequence,
                _pack_digest(last.record_digest),
                ":".join(map(str, after)),
            ),
        )

    def _sync(
        self,
        conn: sqlite3.Connection,
        stream: JournalStreamIdentityV1,
        partition_id: str,
        *,
        recover_tail: bool = False,
        directory: Path | None = None,
    ) -> None:
        """Index complete frames; only a locked writer may discard a crash tail."""

        if directory is None:
            directory = self.backend._partition_directory(stream, partition_id, create=False)
        log = directory / "records.log"
        if not log.exists():
            stream_id = _lookup_stream(conn, _key(stream))
            part_id = _lookup_partition(conn, partition_id)
            if (
                stream_id is not None
                and part_id is not None
                and conn.execute(
                    "SELECT 1 FROM partitions WHERE stream_id=? AND part_id=?",
                    (stream_id, part_id),
                ).fetchone()
            ):
                conn.execute(
                    "DELETE FROM records WHERE stream_id=? AND part_id=?",
                    (stream_id, part_id),
                )
                conn.execute(
                    "DELETE FROM partitions WHERE stream_id=? AND part_id=?",
                    (stream_id, part_id),
                )
            return
        stream_id = _intern_stream(conn, _key(stream))
        part_id = _intern_partition(conn, partition_id)
        stat = log.stat()
        signature = (
            f"{stat.st_dev}:{stat.st_ino}:{stat.st_size}:{stat.st_mtime_ns}:{stat.st_ctime_ns}"
        )
        prior = conn.execute(
            "SELECT * FROM partitions WHERE stream_id=? AND part_id=?",
            (stream_id, part_id),
        ).fetchone()
        if (
            prior is not None
            and prior["signature"] == signature
            and (not recover_tail or prior["end_offset"] == stat.st_size)
        ):
            return
        offset, sequence, previous = 0, 0, journal_genesis_digest(stream, partition_id)
        # Only a strict append can reuse the verified prefix. Replacement or an
        # in-place edit rebuilds the partition through the same frame verifier.
        if (
            prior is not None
            and stat.st_size > prior["end_offset"]
            and prior["signature"].split(":")[:2] == signature.split(":")[:2]
        ):
            offset, sequence, previous = (
                prior["end_offset"],
                prior["sequence"],
                _unpack_digest(prior["digest"]),
            )
        else:
            conn.execute(
                "DELETE FROM records WHERE stream_id=? AND part_id=?",
                (stream_id, part_id),
            )
        run_cache_sync: dict[str, int] = {}
        for start, size, stored in self.backend._read_frames(
            directory,
            stream=stream,
            partition_id=partition_id,
            recover_tail=recover_tail,
            tolerate_tail=not recover_tail,
            offset=offset,
            sequence=sequence,
            previous=previous,
        ):
            record = stored.record
            run_ref_sync: int | None = None
            if record.run_id is not None:
                run_ref_sync = run_cache_sync.get(record.run_id)
                if run_ref_sync is None:
                    run_ref_sync = _intern_run(conn, record.run_id)
                    assert run_ref_sync is not None
                    run_cache_sync[record.run_id] = run_ref_sync
            conn.execute(
                "INSERT INTO records(stream_id,part_id,sequence,offset,size,digest,previous,"
                "event_kind,run_ref,occurrence_id,payload_digest,recorded_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    stream_id,
                    part_id,
                    record.sequence,
                    start,
                    size,
                    _pack_digest(stored.record_digest),
                    _pack_digest(record.previous_record_digest),
                    record.event_kind,
                    run_ref_sync,
                    record.occurrence_id,
                    _pack_digest(record.payload_digest),
                    format_datetime(record.recorded_at),
                ),
            )
            offset, sequence, previous = start + size, record.sequence, stored.record_digest
        stat = log.stat()
        signature = (
            f"{stat.st_dev}:{stat.st_ino}:{stat.st_size}:{stat.st_mtime_ns}:{stat.st_ctime_ns}"
        )
        conn.execute(
            "INSERT OR REPLACE INTO partitions VALUES(?,?,?,?,?,?)",
            (stream_id, part_id, offset, sequence, _pack_digest(previous), signature),
        )

    def sync(
        self,
        stream: JournalStreamIdentityV1,
        partition_id: str,
        *,
        recover_tail: bool = False,
    ) -> None:
        with self.connection() as conn:
            self._sync(conn, stream, partition_id, recover_tail=recover_tail)

    def catch_up(self, stream: JournalStreamIdentityV1, partition_ids: Iterable[str]) -> None:
        """Index every record appended to these partitions since their last sync.

        Each partition's sync compares the log's signature first and, on a strict
        append, verifies and indexes only the frames past its last indexed
        offset: an unchanged partition costs one stat, a grown one its new
        records, never the whole journal.
        """

        with self.connection() as conn:
            for partition_id in partition_ids:
                self._sync(conn, stream, partition_id)

    def head(self, stream: JournalStreamIdentityV1, partition_id: str) -> JournalPartitionHeadV1:
        with self.connection() as conn:
            self._sync(conn, stream, partition_id)
            stream_id = _lookup_stream(conn, _key(stream))
            part_id = _lookup_partition(conn, partition_id)
            row = (
                None
                if stream_id is None or part_id is None
                else conn.execute(
                    "SELECT sequence,digest FROM partitions WHERE stream_id=? AND part_id=?",
                    (stream_id, part_id),
                ).fetchone()
            )
            return JournalPartitionHeadV1(
                stream=stream,
                partition_id=partition_id,
                sequence=row[0] if row else 0,
                record_digest=(
                    _unpack_digest(row[1]) if row else journal_genesis_digest(stream, partition_id)
                ),
            )

    def read_row(self, row: sqlite3.Row) -> StoredProcedureJournalRecordV1:
        encoded_stream = row["stream"]
        stream = _STREAM_IDENTITIES.derive(
            encoded_stream, lambda: JournalStreamIdentityV1.model_validate_json(encoded_stream)
        )
        directory = self.backend._partition_directory(stream, row["partition_id"], create=False)
        frames = self.backend._read_frames(
            directory,
            stream=stream,
            partition_id=row["partition_id"],
            recover_tail=False,
            offset=row["offset"],
            sequence=row["sequence"] - 1,
            previous=_unpack_digest(row["previous"]),
        )
        try:
            _, size, stored = next(frames)
            if size != row["size"] or stored.record_digest != _unpack_digest(row["digest"]):
                raise JournalIntegrityError("indexed journal record differs from retained bytes")
            return stored
        except StopIteration as exc:
            raise JournalIntegrityError("indexed journal record is missing") from exc
        finally:
            frames.close()

    def select(
        self,
        stream: JournalStreamIdentityV1,
        *,
        partition_id: str | None = None,
        run_id: str | None = None,
        event_kind: str | None = None,
        occurrence_id: str | None = None,
        payload_digest: str | None = None,
        first_sequence: int | None = None,
        last_sequence: int | None = None,
        descending: bool = False,
        limit: int | None = None,
    ) -> tuple[StoredProcedureJournalRecordV1, ...]:
        with self.connection() as conn:
            if partition_id is not None:
                self._sync(conn, stream, partition_id)
            stream_id = _lookup_stream(conn, _key(stream))
            if stream_id is None:
                return ()
            part_id: int | None = None
            if partition_id is not None:
                part_id = _lookup_partition(conn, partition_id)
                if part_id is None:
                    return ()
            run_ref: int | None = None
            if run_id is not None:
                run_ref = _lookup_run(conn, run_id)
                if run_ref is None:
                    return ()
            where = ["r.stream_id=?"]
            args: list[Any] = [stream_id]
            if part_id is not None:
                where.append("r.part_id=?")
                args.append(part_id)
            if run_ref is not None:
                where.append("r.run_ref=?")
                args.append(run_ref)
            for name, value in (
                ("r.event_kind", event_kind),
                ("r.occurrence_id", occurrence_id),
            ):
                if value is not None:
                    where.append(f"{name}=?")
                    args.append(value)
            if payload_digest is not None:
                where.append("r.payload_digest=?")
                args.append(_pack_digest(payload_digest))
            for op, bound in ((">=", first_sequence), ("<=", last_sequence)):
                if bound is not None:
                    where.append(f"r.sequence{op}?")
                    args.append(bound)
            order = "DESC" if descending else "ASC"
            # An exact payload, occurrence or run is one short index range; without the
            # hint the planner may prefer an index that only serves the order.
            hint = (
                " INDEXED BY records_occurrence"
                if occurrence_id is not None and part_id is not None
                else " INDEXED BY records_run_kind"
                if run_ref is not None
                else " INDEXED BY records_payload"
                if payload_digest is not None and event_kind is not None
                else ""
            )
            sql = (
                f"SELECT r.*, s.stream AS stream, p.partition_id AS partition_id "
                f"FROM records r{hint} "
                f"JOIN streams s ON s.id=r.stream_id "
                f"JOIN partition_names p ON p.id=r.part_id "
                f"WHERE "
                + " AND ".join(where)
                + f" ORDER BY r.sequence {order}, p.partition_id {order}"
            )
            if limit is not None:
                sql += " LIMIT ?"
                args.append(limit)
            return tuple(self.read_row(row) for row in conn.execute(sql, args).fetchall())

    def run_locators(
        self,
        stream: JournalStreamIdentityV1,
        *,
        limit: int,
        partition_id: str | None = None,
        run_id: str | None = None,
        running_only: bool = False,
        after: RunLocatorKey | None = None,
    ) -> tuple[tuple[RunLocator, ...], bool]:
        """Admitted runs, newest admission first: a locator read.

        Index rows only: no payload is read. The order is the admission
        record's position in this index, which never changes once written, so
        a page continues by key and a run that finishes between pages is never
        repeated or skipped. A run's status is a displayed field, never part of
        the order; ``running_only`` filters to runs whose ``attempt_finalized``
        record has not landed. A key minted before the index was rebuilt names
        positions that no longer exist, so it refuses rather than guess.
        """

        with self.connection() as conn:
            identity = conn.execute(
                "SELECT identity FROM index_identity WHERE singleton=1"
            ).fetchone()[0]
            if after is not None and after[0] != identity:
                raise RunPageInvalidated("the run index was rebuilt since this page's first read")
            stream_id = _lookup_stream(conn, _key(stream))
            if stream_id is None:
                return (), False
            part_id: int | None = None
            if partition_id is not None:
                part_id = _lookup_partition(conn, partition_id)
                if part_id is None:
                    return (), False
            run_ref: int | None = None
            if run_id is not None:
                run_ref = _lookup_run(conn, run_id)
                if run_ref is None:
                    return (), False
            where = ["a.stream_id=?", "a.event_kind='admission_bound'", "a.run_ref IS NOT NULL"]
            args: list[Any] = [stream_id]
            if part_id is not None:
                where.append("a.part_id=?")
                args.append(part_id)
            if run_ref is not None:
                where.append("a.run_ref=?")
                args.append(run_ref)
            # Each shape names the index whose range holds exactly its candidates.
            source = "records a INDEXED BY " + (
                "records_run_kind"
                if run_ref is not None
                else "records_partition_position"
                if part_id is not None
                else "records_kind_position"
            )
            if running_only:
                # Only open admissions are visited: finished history is never scanned.
                source = (
                    "open_runs o INDEXED BY "
                    + ("open_runs_partition" if part_id is not None else "open_runs_stream")
                    + " CROSS JOIN records a ON a.id=o.row_id"
                )
                where.append("o.stream_id=?")
                args.append(stream_id)
                if part_id is not None:
                    where.append("o.part_id=?")
                    args.append(part_id)
            final = (
                "(SELECT f.payload_digest FROM records f INDEXED BY records_run_kind "
                "WHERE f.stream_id=a.stream_id AND f.run_ref=a.run_ref "
                "AND f.event_kind='attempt_finalized' "
                "ORDER BY f.sequence DESC LIMIT 1)"
            )
            order = "o.row_id" if running_only else "a.id"
            if after is not None:
                where.append(f"{order}<?")
                args.append(after[1])
            rows = conn.execute(
                f"SELECT a.id AS row_id, rn.run_id AS run_id, a.recorded_at AS admitted_at, "
                f"pn.partition_id AS partition_id, a.payload_digest AS payload_digest, "
                f"{final} AS final_digest, "
                "(SELECT count(*) FROM records n INDEXED BY records_run_kind "
                "WHERE n.stream_id=a.stream_id AND n.run_ref=a.run_ref "
                "AND n.event_kind='node_fired') "
                f"AS nodes FROM {source} "
                f"CROSS JOIN partition_names pn ON pn.id=a.part_id "
                f"CROSS JOIN run_names rn ON rn.id=a.run_ref WHERE "
                + " AND ".join(where)
                + f" ORDER BY {order} DESC LIMIT ?",
                (*args, limit + 1),
            ).fetchall()
        return (
            tuple(
                RunLocator(
                    run_id=row["run_id"],
                    admitted_at=row["admitted_at"],
                    partition_id=row["partition_id"],
                    admission_payload_digest=_unpack_digest(row["payload_digest"]),
                    final_payload_digest=(
                        None if row["final_digest"] is None else _unpack_digest(row["final_digest"])
                    ),
                    nodes_done=int(row["nodes"]),
                    index_identity=str(identity),
                    row_id=int(row["row_id"]),
                )
                for row in rows[:limit]
            ),
            len(rows) > limit,
        )

    def newest_events(
        self,
        stream: JournalStreamIdentityV1,
        *,
        event_kind: str,
        limit: int,
        before: tuple[str, str, int] | None = None,
    ) -> tuple[EventLocator, ...]:
        """One kind's records, newest record instant first: a locator read.

        One direct seek on ``event_newest`` in lexical
        ``(recorded_at, partition_id, sequence)`` order, starting strictly
        ``before`` that key when one is given, so a page costs O(limit) work
        regardless of partition count or timestamp ties.
        """

        if limit <= 0:
            return ()
        with self.connection() as conn:
            stream_id = _lookup_stream(conn, _key(stream))
            if stream_id is None:
                return ()
            rows = rows_before(
                conn,
                select="record_id,recorded_at,partition_id,sequence",
                source="event_newest",
                where="stream_id=? AND event_kind=?",
                args=(stream_id, event_kind),
                columns=("recorded_at", "partition_id", "sequence"),
                bound=before,
                limit=limit,
            )
            if not rows:
                return ()
            rec_ids = [int(row[0]) for row in rows]
            marks = ",".join("?" for _ in rec_ids)
            rec_info = {
                int(rec[0]): (rec[1], rec[2])
                for rec in conn.execute(
                    f"SELECT id, run_ref, payload_digest FROM records WHERE id IN ({marks})",
                    rec_ids,
                )
            }
            run_refs = sorted(
                {int(run_ref) for run_ref, _ in rec_info.values() if run_ref is not None}
            )
            run_marks = ",".join("?" for _ in run_refs)
            run_map = (
                {
                    int(rid): str(rname)
                    for rid, rname in conn.execute(
                        f"SELECT id, run_id FROM run_names WHERE id IN ({run_marks})",
                        run_refs,
                    )
                }
                if run_refs
                else {}
            )
            return tuple(
                EventLocator(
                    record_id=int(row[0]),
                    recorded_at=str(row[1]),
                    partition_id=str(row[2]),
                    position=int(row[3]),
                    run_id=(
                        None
                        if rec_info[int(row[0])][0] is None
                        else run_map[int(rec_info[int(row[0])][0])]
                    ),
                    payload_digest=_unpack_digest(rec_info[int(row[0])][1]),
                )
                for row in rows
            )

    def run_admission_digest(self, stream: JournalStreamIdentityV1, run_id: str) -> str | None:
        """The payload digest of one run's ``admission_bound`` record: one index seek."""

        with self.connection() as conn:
            stream_id = _lookup_stream(conn, _key(stream))
            run_ref = _lookup_run(conn, run_id)
            if stream_id is None or run_ref is None:
                return None
            row = conn.execute(
                "SELECT payload_digest FROM records INDEXED BY records_run_kind "
                "WHERE stream_id=? AND run_ref=? AND event_kind='admission_bound' "
                "ORDER BY sequence LIMIT 1",
                (stream_id, run_ref),
            ).fetchone()
        return None if row is None else _unpack_digest(row[0])

    def running(
        self, stream: JournalStreamIdentityV1, *, page_size: int = 256
    ) -> Iterator[RunLocator]:
        """Every run still running, newest admission first, paged from the open-run set.

        A run that finishes while the caller works through a page (recovery
        finalizing it) never moves the keyset, so nothing repeats or is skipped.
        """

        after: RunLocatorKey | None = None
        while True:
            page, more = self.run_locators(stream, limit=page_size, running_only=True, after=after)
            yield from page
            if not more or not page:
                return
            after = page[-1].key

    def run_ids_with_prefix(
        self, stream: JournalStreamIdentityV1, prefix: str, *, limit: int
    ) -> tuple[str, ...]:
        """Admitted run ids starting with ``prefix``, in id order: a locator read."""

        with self.connection() as conn:
            stream_id = _lookup_stream(conn, _key(stream))
            if stream_id is None:
                return ()
            return tuple(
                str(row[0])
                for row in conn.execute(
                    "SELECT rn.run_id FROM run_names rn "
                    "WHERE rn.run_id>=? AND rn.run_id<? "
                    "AND EXISTS (SELECT 1 FROM records r INDEXED BY records_run_kind "
                    "WHERE r.stream_id=? AND r.run_ref=rn.id AND r.event_kind='admission_bound') "
                    "ORDER BY rn.run_id LIMIT ?",
                    (prefix, prefix + "\uffff", stream_id, limit),
                )
            )

    def run_counts(
        self, stream: JournalStreamIdentityV1, *, partition_id: str | None = None
    ) -> tuple[int, int]:
        """How many runs were admitted, and how many of them are still running.

        Read from the admission tallies and the open-run set the index keeps as
        it indexes records, so the cost follows the runs still running, never
        the runs ever admitted.
        """

        with self.connection() as conn:
            stream_id = _lookup_stream(conn, _key(stream))
            if stream_id is None:
                return 0, 0
            if partition_id is not None:
                part_id = _lookup_partition(conn, partition_id)
                if part_id is None:
                    return 0, 0
                scope_part_id = part_id
            else:
                part_id = None
                scope_part_id = 0
            admitted = conn.execute(
                "SELECT admitted FROM run_tallies WHERE stream_id=? AND part_id=?",
                (stream_id, scope_part_id),
            ).fetchone()
            running = (
                conn.execute(
                    "SELECT count(*) FROM open_runs WHERE stream_id=? AND part_id=?",
                    (stream_id, part_id),
                )
                if part_id is not None
                else conn.execute("SELECT count(*) FROM open_runs WHERE stream_id=?", (stream_id,))
            ).fetchone()
        row = (0 if admitted is None else admitted[0], running[0])
        return int(row[0]), int(row[1])

    def payload_digests(
        self,
        stream: JournalStreamIdentityV1,
        *,
        event_kind: str,
        after: int,
        through: int,
    ) -> tuple[str, ...]:
        """The payload digests of one kind's records in one live-reader range, by position."""

        with self.connection() as conn:
            stream_id = _lookup_stream(conn, _key(stream))
            if stream_id is None:
                return ()
            return tuple(
                _unpack_digest(row[0])
                for row in conn.execute(
                    "SELECT DISTINCT payload_digest FROM records "
                    "INDEXED BY records_kind_position "
                    "WHERE stream_id=? AND event_kind=? AND id>? AND id<=?",
                    (stream_id, event_kind, after, through),
                )
            )

    def kind_after(
        self,
        stream: JournalStreamIdentityV1,
        *,
        event_kind: str,
        after: int,
        limit: int,
    ) -> tuple[str, tuple[tuple[int, StoredProcedureJournalRecordV1], ...]]:
        """One kind's records after a cache position, in append order: a keyed page.

        Returns the index identity with the page. A position is only meaningful
        under the identity it was read with: after a rebuild the caller starts
        again from zero (its own work must be idempotent per record).
        """

        with self.connection() as conn:
            identity = str(
                conn.execute("SELECT identity FROM index_identity WHERE singleton=1").fetchone()[0]
            )
            stream_id = _lookup_stream(conn, _key(stream))
            if stream_id is None:
                return identity, ()
            rows = conn.execute(
                "SELECT r.*, s.stream AS stream, pn.partition_id AS partition_id "
                "FROM records r INDEXED BY records_kind_position "
                "JOIN streams s ON s.id=r.stream_id "
                "JOIN partition_names pn ON pn.id=r.part_id "
                "WHERE r.stream_id=? AND r.event_kind=? AND r.id>? ORDER BY r.id LIMIT ?",
                (stream_id, event_kind, after, limit),
            ).fetchall()
            return identity, tuple((int(row["id"]), self.read_row(row)) for row in rows)

    def positions(
        self, stream: JournalStreamIdentityV1, *, event_kind: str | None = None
    ) -> dict[str, Any]:
        """A disposable live-reader position, never a work-completion authority.

        A new cache identity invalidates live positions after a rebuild. Pending
        work still rebuilds from retained transitions; listeners open a new
        forward range instead of guessing which old cache ordinal was observed.
        With an event kind, the position is that kind's latest record, so a
        reader of one kind does not move for every other record.
        """
        with self.connection() as conn:
            identity = conn.execute(
                "SELECT identity FROM index_identity WHERE singleton=1"
            ).fetchone()[0]
            stream_id = _lookup_stream(conn, _key(stream))
            if stream_id is None:
                return {"generation": identity, "ordinal": 0}
            ordinal = (
                conn.execute(
                    "SELECT coalesce(max(id),0) FROM records WHERE stream_id=?", (stream_id,)
                )
                if event_kind is None
                else conn.execute(
                    "SELECT coalesce(max(id),0) FROM records WHERE stream_id=? AND event_kind=?",
                    (stream_id, event_kind),
                )
            ).fetchone()[0]
            return {"generation": identity, "ordinal": ordinal}

    def appended_partitions(
        self,
        stream: JournalStreamIdentityV1,
        *,
        after: dict[str, Any],
        through: dict[str, Any],
        limit: int,
    ) -> tuple[tuple[str, ...], dict[str, Any] | None]:
        """The partitions that gained a record in one live-reader range, in append order.

        A locator read only: the caller re-reads each partition through its
        verified log. Returns where the page stopped, or None once the range is
        exhausted.
        """
        with self.connection() as conn:
            generation = conn.execute(
                "SELECT identity FROM index_identity WHERE singleton=1"
            ).fetchone()[0]
            if after["generation"] != generation or through["generation"] != generation:
                raise JournalIntegrityError(
                    "live event reader position was invalidated by an index rebuild"
                )
            stream_id = _lookup_stream(conn, _key(stream))
            if stream_id is None:
                return (), None
            rows = conn.execute(
                "SELECT r.id, pn.partition_id "
                "FROM records r JOIN partition_names pn ON pn.id=r.part_id "
                "WHERE r.stream_id=? AND r.id>? AND r.id<=? "
                "ORDER BY r.id LIMIT ?",
                (stream_id, after["ordinal"], through["ordinal"], limit + 1),
            ).fetchall()
        partitions = tuple(dict.fromkeys(row["partition_id"] for row in rows[:limit]))
        if len(rows) > limit:
            return partitions, {"generation": generation, "ordinal": rows[limit - 1]["id"]}
        return partitions, None

    def note_invocation(
        self,
        stream: JournalStreamIdentityV1,
        *,
        partition_id: str,
        sequence: int,
        invocation_id: str,
    ) -> None:
        """Record the invocation a just-appended start names: the writer's own locator.

        The writer holds the payload it appended, so no body is read. A start
        never noted stays pending, and a lookup projects it from its payload.
        """

        with self.connection() as conn:
            self._sync(conn, stream, partition_id)
            stream_id = _lookup_stream(conn, _key(stream))
            part_id = _lookup_partition(conn, partition_id)
            row = (
                None
                if stream_id is None or part_id is None
                else conn.execute(
                    "SELECT id,event_kind FROM records WHERE stream_id=? AND part_id=? "
                    "AND sequence=?",
                    (stream_id, part_id, sequence),
                ).fetchone()
            )
            if row is None or row["event_kind"] != "provider_invocation_started":
                raise JournalIntegrityError("noted invocation start is not indexed")
            conn.execute(
                "INSERT OR REPLACE INTO invocation_locators VALUES (?,?)",
                (row["id"], invocation_id),
            )
            conn.execute("DELETE FROM invocation_pending WHERE record_id=?", (row["id"],))

    def note_proof_locators(
        self,
        stream: JournalStreamIdentityV1,
        *,
        partition_id: str,
        sequence: int,
        locators: tuple[str, ...],
    ) -> None:
        """Record the locators a just-appended proof record names: the writer's own.

        The writer holds the payload it appended, so no body is read. A record
        never noted stays pending, and a lookup of its run projects it.
        """

        with self.connection() as conn:
            self._sync(conn, stream, partition_id)
            stream_id = _lookup_stream(conn, _key(stream))
            part_id = _lookup_partition(conn, partition_id)
            row = (
                None
                if stream_id is None or part_id is None
                else conn.execute(
                    "SELECT id,event_kind,stream_id,run_ref FROM records WHERE stream_id=? "
                    "AND part_id=? AND sequence=?",
                    (stream_id, part_id, sequence),
                ).fetchone()
            )
            if row is None or row["event_kind"] not in PROOF_LOCATOR_KINDS:
                raise JournalIntegrityError("noted proof record is not indexed")
            self._locate(conn, row, locators)

    def note_proof_locators_batch(
        self,
        stream: JournalStreamIdentityV1,
        *,
        items: Iterable[tuple[str, int, tuple[str, ...]]],
    ) -> None:
        """Record locators for a batch of just-appended proof records in one transaction."""

        batch = tuple(items)
        if not batch:
            return
        with self.connection() as conn:
            synced: dict[str, int | None] = {}
            stream_id: int | None = None
            for partition_id, sequence, locators in batch:
                if partition_id not in synced:
                    self._sync(conn, stream, partition_id)
                    if stream_id is None:
                        stream_id = _lookup_stream(conn, _key(stream))
                    synced[partition_id] = _lookup_partition(conn, partition_id)
                part_id = synced[partition_id]
                row = (
                    None
                    if stream_id is None or part_id is None
                    else conn.execute(
                        "SELECT id,event_kind,stream_id,run_ref FROM records WHERE stream_id=? "
                        "AND part_id=? AND sequence=?",
                        (stream_id, part_id, sequence),
                    ).fetchone()
                )
                if row is None or row["event_kind"] not in PROOF_LOCATOR_KINDS:
                    raise JournalIntegrityError("noted proof record is not indexed")
                self._locate(conn, row, locators)

    @staticmethod
    def _locate(conn: sqlite3.Connection, row: sqlite3.Row, locators: tuple[str, ...]) -> None:
        if locators and row["run_ref"] is not None:
            insert_rows(
                conn,
                "proof_locators(record_id,stream_id,run_ref,locator)",
                [(row["id"], row["stream_id"], row["run_ref"], locator) for locator in locators],
                verb="INSERT OR IGNORE",
            )
        conn.execute("DELETE FROM proof_pending WHERE record_id=?", (row["id"],))

    def deferred_proof_event_kinds(
        self,
        stream: JournalStreamIdentityV1,
        *,
        run_id: str,
    ) -> frozenset[str]:
        """Event kinds of proof records still pending/deferred for *run_id* (O(1) per kind)."""

        with self.connection() as conn:
            stream_id = _lookup_stream(conn, _key(stream))
            run_ref = _lookup_run(conn, run_id)
            if stream_id is None or run_ref is None:
                return frozenset()
            present: set[str] = set()
            for kind in sorted(PROOF_LOCATOR_KINDS):
                if (
                    conn.execute(
                        "SELECT 1 FROM proof_pending INDEXED BY proof_pending_run_kind "
                        "WHERE stream_id=? AND run_ref=? AND event_kind=? LIMIT 1",
                        (stream_id, run_ref, kind),
                    ).fetchone()
                    is not None
                ):
                    present.add(kind)
            return frozenset(present)

    def indexed_capture_proof(
        self, stream: JournalStreamIdentityV1, *, run_id: str, digest: str
    ) -> tuple[StoredProcedureJournalRecordV1, ...]:
        """Read an already indexed proof for erasure, failing closed on a miss.

        Writers record locators at append. An untrusted digest must not trigger a
        journal catch-up or a full preview backup. Only a positive match counts,
        re-read from the retained journal. Missing indexes can be repaired first.
        """

        with _LOCK:
            if self.path.is_symlink() or not self.path.is_file():
                return ()
            wal = Path(f"{self.path}-wal")
            active = wal.exists() and wal.stat().st_size > 0
            if active and not Path(f"{self.path}-shm").exists():
                return ()
            mode = "mode=ro" if active else "mode=ro&immutable=1"
            conn = sqlite3.connect(f"{self.path.resolve().as_uri()}?{mode}", uri=True)
            try:
                conn.row_factory = sqlite3.Row
                conn.execute("BEGIN")
                if conn.execute("PRAGMA user_version").fetchone()[0] != _SCHEMA_VERSION:
                    return ()
                rows = _cited_rows(conn, _key(stream), run_id, ("capture:" + digest,))
                return tuple(self.read_row(row) for row in rows)
            finally:
                conn.close()

    def _indexed_end_offsets(self, stream: JournalStreamIdentityV1) -> dict[str, int] | None:
        """Each indexed partition's length, before any catch-up; None without a usable index.

        A catch-up forgets a partition whose log is gone, so whoever must notice a
        lost log reads this first.
        """

        if self.path.is_symlink():
            raise JournalIntegrityError("journal index must be a regular file")
        if not self.path.is_file():
            return None

        def read(conn: sqlite3.Connection) -> dict[str, int] | None:
            if (
                conn.execute("PRAGMA user_version").fetchone()[0] != _SCHEMA_VERSION
                or conn.execute("SELECT 1 FROM initialized").fetchone() is None
            ):
                return None
            stream_id = _lookup_stream(conn, _key(stream))
            if stream_id is None:
                return {}
            return {
                str(row[0]): int(row[1])
                for row in conn.execute(
                    "SELECT pn.partition_id, p.end_offset FROM partitions p "
                    "JOIN partition_names pn ON pn.id=p.part_id WHERE p.stream_id=?",
                    (stream_id,),
                )
            }

        if is_previewing():
            with self._read_only() as conn:
                return read(conn)
        with _RESIDENT.transaction(
            self.path,
            self._open,
            not_regular=lambda: JournalIntegrityError("journal index must be a regular file"),
        ) as (conn, _outermost):
            return read(conn)

    @contextmanager
    def _read_only(self) -> Iterator[sqlite3.Connection]:
        """The index file as it is: no sidecar, catch-up or migration is written."""

        with _LOCK:
            if self.path.is_symlink() or not self.path.is_file():
                raise JournalIntegrityError("journal index is missing or not a regular file")
            wal = Path(f"{self.path}-wal")
            active = wal.exists() and wal.stat().st_size > 0
            if active and not Path(f"{self.path}-shm").exists():
                raise JournalIntegrityError("journal index WAL lacks its SHM file")
            mode = "mode=ro" if active else "mode=ro&immutable=1"
            conn = sqlite3.connect(f"{self.path.resolve().as_uri()}?{mode}", uri=True)
            try:
                conn.row_factory = sqlite3.Row
                conn.execute("BEGIN")
                yield conn
            finally:
                conn.close()

    def _refuse_lost_history(
        self, stream: JournalStreamIdentityV1, sizes: dict[str, int], *, has_records: bool
    ) -> None:
        """Refuse when ``sizes`` (each partition log's length on disk) is short of what was written.

        An empty or absent log is an empty journal only when nothing says otherwise:
        the index, a pending append marker, or a caller holding a record's product.
        """

        indexed = self._indexed_end_offsets(stream)
        for partition_id, end_offset in sorted((indexed or {}).items()):
            if sizes.get(partition_id, 0) < end_offset:
                raise JournalIntegrityError(
                    f"journal partition {partition_id} lost records its index still names"
                )
        empty = sorted(partition_id for partition_id, size in sizes.items() if size == 0)
        if indexed is None and empty:
            raise JournalIntegrityError(
                f"journal partition {empty[0]} is empty and no index shows it always was"
            )
        for partition_id in self._dirty_partitions(stream):
            if sizes.get(partition_id, 0) == 0:
                raise JournalIntegrityError(
                    f"journal partition {partition_id} has a pending append and no records"
                )
        if has_records and not any(sizes.values()):
            raise JournalIntegrityError("the journal of a recorded run is missing")

    def _dirty_partitions(self, stream: JournalStreamIdentityV1) -> tuple[str, ...]:
        """The partitions of ``stream`` whose last append may not be indexed yet."""

        if self.dirty.is_symlink():
            raise JournalIntegrityError("journal dirty marker directory must not be a symlink")
        if not self.dirty.exists():
            return ()
        if not self.dirty.is_dir():
            raise JournalIntegrityError("journal dirty marker directory is invalid")
        found = []
        for marker in self.dirty.iterdir():
            if marker.is_symlink() or not marker.is_file():
                raise JournalIntegrityError("journal dirty marker is invalid")
            raw = json.loads(marker.read_bytes())
            if JournalStreamIdentityV1.model_validate(raw["stream"]) == stream:
                found.append(str(raw["partition_id"]))
        return tuple(sorted(found))

    def indexed_landed_capture_payloads(
        self, stream: JournalStreamIdentityV1, *, has_records: bool = False
    ) -> tuple[tuple[str, str], ...]:
        """Return ``(event_kind, payload_digest)`` for every indexed Capture-landing record.

        Used only by the explicit admin Capture-erasure shared-body check: no
        maintained index maps body digests to uncited run Captures, so this
        walks ``records`` via the existing ``records_kind_position`` index for
        ``produced_capture``, ``terminal_egress``, and ``admission_bound`` records.

        Fails closed with ``JournalIntegrityError`` whenever completeness
        cannot be established (missing/stale/corrupt index during preview,
        pending dirty markers for ``stream``, any partition log whose stat
        signature or byte length disagrees with the indexed partition table, or
        a log lost or shortened since it was indexed). ``has_records`` says the
        caller holds something a run of this stream recorded, so an absent
        journal is a lost one.
        """

        partitions = self.backend.partition_ids(stream)
        expected_logs: dict[str, tuple[int, str]] = {}
        sizes = dict.fromkeys(partitions, 0)
        for partition_id in partitions:
            directory = self.backend._partition_directory(stream, partition_id, create=False)
            log = directory / "records.log"
            if log.is_symlink():
                raise JournalIntegrityError("journal log must be a regular file")
            if not log.exists():
                continue
            stat = log.stat(follow_symlinks=False)
            sizes[partition_id] = stat.st_size
            if stat.st_size == 0:
                continue
            expected_logs[partition_id] = (
                stat.st_size,
                f"{stat.st_dev}:{stat.st_ino}:{stat.st_size}:{stat.st_mtime_ns}:{stat.st_ctime_ns}",
            )
        self._refuse_lost_history(stream, sizes, has_records=has_records)
        if not expected_logs:
            return ()

        def _verify_and_read(conn: sqlite3.Connection) -> tuple[tuple[str, str], ...]:
            if conn.execute("PRAGMA user_version").fetchone()[0] != _SCHEMA_VERSION:
                raise JournalIntegrityError("journal index schema version mismatch")
            if conn.execute("SELECT 1 FROM initialized").fetchone() is None:
                raise JournalIntegrityError("journal index is not initialized")
            if self._dirty_partitions(stream):
                raise JournalIntegrityError(
                    "journal index has unindexed dirty partitions for stream"
                )
            stream_id = _lookup_stream(conn, _key(stream))
            if stream_id is None:
                raise JournalIntegrityError("journal stream is missing from index")
            indexed_parts = {
                str(row["partition_id"]): (int(row["end_offset"]), str(row["signature"]))
                for row in conn.execute(
                    "SELECT pn.partition_id AS partition_id, p.end_offset, p.signature "
                    "FROM partitions p JOIN partition_names pn ON pn.id=p.part_id "
                    "WHERE p.stream_id=?",
                    (stream_id,),
                ).fetchall()
            }
            for partition_id, (size, sig) in expected_logs.items():
                recorded = indexed_parts.get(partition_id)
                if recorded is None or recorded != (size, sig):
                    raise JournalIntegrityError(
                        f"journal partition {partition_id} is not completely indexed"
                    )
            found: list[tuple[str, str]] = []
            for kind in ("produced_capture", "terminal_egress", "admission_bound"):
                rows = conn.execute(
                    "SELECT payload_digest FROM records INDEXED BY records_kind_position "
                    "WHERE stream_id=? AND event_kind=? ORDER BY id ASC",
                    (stream_id, kind),
                ).fetchall()
                for row in rows:
                    found.append((kind, _unpack_digest(row["payload_digest"])))
            return tuple(found)

        if not is_previewing():
            self.catch_up(stream, tuple(expected_logs))
            with self.connection() as conn:
                return _verify_and_read(conn)

        with self._read_only() as conn:
            return _verify_and_read(conn)

    def located_records(
        self,
        stream: JournalStreamIdentityV1,
        *,
        run_id: str,
        locators: tuple[str, ...],
        bodies: Any,
        access: Any,
        retry: bool = False,
        expand: bool = True,
        first_match: bool = False,
    ) -> tuple[tuple[StoredProcedureJournalRecordV1, ...], bool]:
        """The records of one run a citation of these locators reads, plus deferred status."""

        if not locators:
            return (), False
        head = _landing_head(bodies)
        with self.connection() as conn:
            stream_id = _lookup_stream(conn, _key(stream))
            run_ref = _lookup_run(conn, run_id)
            if stream_id is None or run_ref is None:
                return (), False
            missing: set[str] | None = None
            allowed_kinds: frozenset[str] | None = None
            if not expand:
                present = _present_locators(conn, stream_id, run_ref, locators)
                missing = set(locators) - present
                if missing:
                    allowed_kinds = _locator_event_kinds(missing)
            if expand or missing:
                pending_iter: Iterable[sqlite3.Row] = (
                    _iter_pending_rows_by_kinds(
                        conn,
                        stream_id,
                        run_ref,
                        head=head,
                        event_kinds=allowed_kinds,
                        chunk_size=1 if first_match else 8,
                        retry=retry,
                    )
                    if allowed_kinds is not None
                    else _pending_rows(conn, stream_id, run_id, head=None if retry else head)
                )
                for row in pending_iter:
                    try:
                        stored = self.read_row(row)
                        payload = read_payload(bodies, stored.record.payload_digest, access=access)
                        if isinstance(payload, UnavailablePayload):
                            raise LookupError("proof payload unavailable")
                        found = proof_locators(row["event_kind"], payload)
                    except (LookupError, OSError, TypeError, CruxibleError, ValueError):
                        conn.execute(
                            "UPDATE proof_pending SET deferred_at=? WHERE record_id=?",
                            (head or "", row["id"]),
                        )
                        continue
                    self._locate(conn, row, found)
                    if missing is not None:
                        missing.difference_update(found)
                        if first_match and not missing:
                            break
            held = (
                conn.execute(
                    "SELECT 1 FROM proof_pending INDEXED BY proof_pending_run "
                    "WHERE stream_id=? AND run_ref=? LIMIT 1",
                    (stream_id, run_ref),
                ).fetchone()
                is not None
            )
            rows = (
                _cited_rows(conn, stream_id, run_id, locators)
                if expand
                else _direct_located_rows(conn, stream_id, run_id, locators)
            )
            return tuple(self.read_row(row) for row in rows), held

    def invocation_runs(
        self,
        stream: JournalStreamIdentityV1,
        *,
        bodies: Any,
        invocation_ids: tuple[str, ...],
    ) -> dict[str, tuple[str, str]]:
        """invocation id -> (run id, partition) of the run that started it, for the named ids.

        Writers note each start as they append it, so a lookup is one index
        range per id. Only starts indexed without a note (an index rebuilt from
        the journal, or a crash between an append and its note) are projected
        here, once each, from their payloads. An id no retained start names is
        absent from the answer.
        """
        from cruxible_core.storage.cas import BodyAccessContext

        access = BodyAccessContext(principal_id="provider-recovery", can_read_body=True)
        with self.connection() as conn:
            stream_id = _lookup_stream(conn, _key(stream))
            if stream_id is None:
                return {}
            while True:
                pending = conn.execute(
                    # Driven by the pending rows of this stream: when none are
                    # pending, nothing else is visited.
                    "SELECT r.*, s.stream AS stream, pn.partition_id AS partition_id "
                    "FROM invocation_pending p INDEXED BY invocation_pending_stream "
                    "JOIN records r ON r.id=p.record_id "
                    "JOIN streams s ON s.id=r.stream_id "
                    "JOIN partition_names pn ON pn.id=r.part_id "
                    "WHERE p.stream_id=? ORDER BY p.record_id LIMIT 1024",
                    (stream_id,),
                ).fetchall()
                if not pending:
                    break
                for row in pending:
                    stored = self.read_row(row)
                    payload = read_payload(bodies, stored.record.payload_digest, access=access)
                    if isinstance(payload, UnavailablePayload):
                        conn.execute(
                            "DELETE FROM invocation_pending WHERE record_id=?", (row["id"],)
                        )
                        continue
                    if not isinstance(payload, dict) or not isinstance(
                        payload.get("invocation_id"), str
                    ):
                        raise JournalIntegrityError(
                            "Provider invocation start payload names no invocation"
                        )
                    conn.execute(
                        "INSERT OR REPLACE INTO invocation_locators VALUES (?,?)",
                        (row["id"], payload["invocation_id"]),
                    )
                    conn.execute("DELETE FROM invocation_pending WHERE record_id=?", (row["id"],))
            found: dict[str, tuple[str, str]] = {}
            for invocation_id in invocation_ids:
                row = conn.execute(
                    "SELECT rn.run_id, pn.partition_id FROM invocation_locators l "
                    "JOIN records r ON r.id=l.record_id "
                    "JOIN partition_names pn ON pn.id=r.part_id "
                    "LEFT JOIN run_names rn ON rn.id=r.run_ref "
                    "WHERE l.invocation_id=? AND r.stream_id=? ORDER BY l.record_id LIMIT 1",
                    (invocation_id, stream_id),
                ).fetchone()
                if row is not None and row[0] is not None:
                    found[invocation_id] = (str(row[0]), str(row[1]))
            return found

    @unpositioned_operation
    def _project_landings(
        self, conn: sqlite3.Connection, stream: JournalStreamIdentityV1, bodies: Any
    ) -> bool:
        """Project up to one chunk of new landings; whether the projection is caught up."""

        from cruxible_core.storage.cas import BodyAccessContext

        access = BodyAccessContext(principal_id="trigger-discovery", can_read_body=True)
        stream_id = _lookup_stream(conn, _key(stream))
        if stream_id is None:
            return True
        progress = conn.execute(
            "SELECT record_id FROM capture_progress WHERE stream_id=?", (stream_id,)
        ).fetchone()
        fresh = conn.execute(
            "SELECT r.*, s.stream AS stream, pn.partition_id AS partition_id "
            "FROM records r "
            "JOIN streams s ON s.id=r.stream_id "
            "JOIN partition_names pn ON pn.id=r.part_id "
            "WHERE r.stream_id=? AND r.event_kind='produced_capture' "
            "AND r.id>? ORDER BY r.id LIMIT ?",
            (stream_id, progress[0] if progress else 0, _LANDING_CHUNK + 1),
        ).fetchall()
        for row in fresh[:_LANDING_CHUNK]:
            stored = self.read_row(row)
            payload = read_payload(bodies, stored.record.payload_digest, access=access)
            if isinstance(payload, UnavailablePayload):
                conn.execute(
                    "INSERT INTO capture_unattributed SELECT ?,? WHERE NOT EXISTS("
                    "SELECT 1 FROM capture_unattributed WHERE record_id=?)",
                    (row["id"], stream_id, row["id"]),
                )
                continue
            if (
                not isinstance(payload, dict)
                or payload.get("tag") != "playbill-procedure-produced-capture-v1"
                or not isinstance(payload.get("capture_contract_digest"), str)
            ):
                raise JournalIntegrityError("produced Capture payload lacks its typed contract")
            source = landing_logical_source(bodies, payload, access=access)
            lost = isinstance(source, UnavailablePayload)
            if lost:
                # Preserve unrestricted event discovery when its envelope
                # is lost; a sourced selector cannot establish a match.
                source = None
            conn.execute(
                "INSERT INTO capture_selectors(record_id,contract_digest,logical_source,"
                "stream_id,landed_at,source_lost) VALUES (?,?,?,?,?,?)",
                (
                    row["id"],
                    payload["capture_contract_digest"],
                    source,
                    stream_id,
                    row["recorded_at"],
                    int(lost),
                ),
            )
            src_id = payload.get("source_id")
            cap_dig = payload.get("capture_digest")
            log_src = payload.get("logical_source")
            if (
                isinstance(src_id, str)
                and src_id
                and row["partition_id"] == f"source:{src_id}"
                and isinstance(cap_dig, str)
                and cap_dig
                and isinstance(log_src, str)
                and log_src
            ):
                conn.execute(
                    "INSERT OR IGNORE INTO source_capture_landings("
                    "record_id,stream_id,source_id,logical_source,contract_digest,"
                    "capture_digest,recorded_at) VALUES (?,?,?,?,?,?,?)",
                    (
                        row["id"],
                        stream_id,
                        src_id,
                        log_src,
                        payload["capture_contract_digest"],
                        cap_dig,
                        row["recorded_at"],
                    ),
                )
        if fresh:
            conn.execute(
                "INSERT OR REPLACE INTO capture_progress VALUES(?,?)",
                (stream_id, fresh[min(len(fresh), _LANDING_CHUNK) - 1]["id"]),
            )
        return len(fresh) <= _LANDING_CHUNK

    def source_landings(
        self,
        stream: JournalStreamIdentityV1,
        *,
        bodies: Any,
        limit: int,
        after: str | None,
    ) -> SourceLandingPage:
        """One page of logical sources by name, each with its landings: tallies and one seek."""

        while True:
            with self.connection() as conn:
                if self._project_landings(conn, stream, bodies):
                    return source_landing_page(conn, _key(stream), limit=limit, after=after)

    def source_capture_landings(
        self,
        stream: JournalStreamIdentityV1,
        *,
        source_id: str,
        bodies: Any,
        limit: int,
        before: tuple[str, int] | None = None,
    ) -> tuple[str, tuple[SourceCaptureLanding, ...]]:
        """Seek one source across all contracts. The index identity binds record IDs."""
        while True:
            with self.connection() as conn:
                if not self._project_landings(conn, stream, bodies):
                    continue
                identity = str(
                    conn.execute(
                        "SELECT identity FROM index_identity WHERE singleton=1"
                    ).fetchone()[0]
                )
                stream_id = _lookup_stream(conn, _key(stream))
                query = (
                    "SELECT s.record_id,s.recorded_at,rn.run_id,s.logical_source,"
                    "s.contract_digest,s.capture_digest "
                    "FROM source_capture_landings s INDEXED BY source_capture_history "
                    "JOIN records r ON r.id=s.record_id "
                    "LEFT JOIN run_names rn ON rn.id=r.run_ref "
                    "WHERE s.stream_id=? AND s.source_id=? "
                )
                order = " ORDER BY s.recorded_at DESC,s.record_id DESC LIMIT ?"
                rows: list[SourceCaptureLanding] = []
                # SQLite seeks only to the timestamp for a row-value comparison
                # with an INTEGER PRIMARY KEY. Seek the rest of a tie separately
                # so the last page of a large batch costs no more than the first.
                if before is not None:
                    rows.extend(
                        SourceCaptureLanding(*row)
                        for row in conn.execute(
                            query + "AND s.recorded_at=? AND s.record_id<?" + order,
                            (stream_id, source_id, *before, limit),
                        )
                    )
                if len(rows) < limit:
                    rows.extend(
                        SourceCaptureLanding(*row)
                        for row in conn.execute(
                            query + ("AND s.recorded_at<?" if before else "") + order,
                            (
                                stream_id,
                                source_id,
                                *(before[:1] if before else ()),
                                limit - len(rows),
                            ),
                        )
                    )
                return identity, tuple(rows)

    def _project_capture_contract_names(
        self,
        conn: sqlite3.Connection,
        stream: JournalStreamIdentityV1,
        resolve_contract: Callable[[str], str | None],
    ) -> bool:
        """Resolve contract_identity once per projected produced_capture record."""

        stream_id = _lookup_stream(conn, _key(stream))
        if stream_id is None:
            return True
        progress = conn.execute(
            "SELECT record_id FROM capture_name_progress WHERE stream_id=?", (stream_id,)
        ).fetchone()
        pending = conn.execute(
            "SELECT record_id, contract_digest FROM capture_selectors "
            "INDEXED BY capture_selectors_stream_record "
            "WHERE stream_id=? AND record_id>? ORDER BY record_id LIMIT 1025",
            (stream_id, 0 if progress is None else progress[0]),
        ).fetchall()
        for record_id, digest in pending[:1024]:
            known = conn.execute(
                "SELECT identity FROM capture_contract_names WHERE digest=?", (digest,)
            ).fetchone()
            if known is None:
                identity = resolve_contract(digest)
                conn.execute("INSERT INTO capture_contract_names VALUES(?,?)", (digest, identity))
            else:
                identity = known[0]
            conn.execute(
                "UPDATE capture_selectors SET contract_identity=? WHERE record_id=?",
                (identity, record_id),
            )
            conn.execute(
                "UPDATE source_capture_landings SET contract_identity=? WHERE record_id=?",
                (identity, record_id),
            )
        if pending:
            conn.execute(
                "INSERT OR REPLACE INTO capture_name_progress VALUES(?,?)",
                (stream_id, pending[min(len(pending), 1024) - 1][0]),
            )
        return len(pending) <= 1024

    def has_source_capture(
        self,
        stream: JournalStreamIdentityV1,
        *,
        bodies: Any,
        source_id: str,
        capture_digest: str,
    ) -> bool:
        """O(1) indexed check whether ``capture_digest`` was admitted under ``source_id``."""

        while True:
            with self.connection() as conn:
                if self._project_landings(conn, stream, bodies):
                    stream_id = _lookup_stream(conn, _key(stream))
                    if stream_id is None:
                        return False
                    row = conn.execute(
                        "SELECT 1 FROM source_capture_landings "
                        "INDEXED BY source_capture_by_digest "
                        "WHERE stream_id=? AND source_id=? AND capture_digest=? LIMIT 1",
                        (stream_id, source_id, capture_digest),
                    ).fetchone()
                    return row is not None

    def latest_source_capture(
        self,
        stream: JournalStreamIdentityV1,
        *,
        bodies: Any,
        source_id: str,
        logical_source: str,
        contract_digest: str,
        contract_identity: str,
        resolve_contract: Callable[[str], str | None],
        until: datetime,
    ) -> tuple[StoredProcedureJournalRecordV1, str] | None:
        """O(1) indexed lookup of the newest admitted observation for one governed Source."""

        until_iso = format_datetime(until)
        while True:
            with self.connection() as conn:
                if not self._project_landings(conn, stream, bodies):
                    continue
                if not self._project_capture_contract_names(conn, stream, resolve_contract):
                    continue
                stream_id = _lookup_stream(conn, _key(stream))
                if stream_id is None:
                    return None
                by_digest = conn.execute(
                    "SELECT r.*, st.stream AS stream, pn.partition_id AS partition_id, "
                    "s.capture_digest "
                    "FROM source_capture_landings s INDEXED BY source_capture_latest_digest "
                    "JOIN records r ON r.id=s.record_id "
                    "JOIN streams st ON st.id=r.stream_id "
                    "JOIN partition_names pn ON pn.id=r.part_id "
                    "WHERE s.stream_id=? AND s.source_id=? AND s.logical_source=? "
                    "AND s.contract_digest=? AND s.recorded_at<=? "
                    "ORDER BY s.recorded_at DESC, s.record_id DESC LIMIT 1",
                    (stream_id, source_id, logical_source, contract_digest, until_iso),
                ).fetchone()
                by_identity = conn.execute(
                    "SELECT r.*, st.stream AS stream, pn.partition_id AS partition_id, "
                    "s.capture_digest "
                    "FROM source_capture_landings s INDEXED BY source_capture_latest_identity "
                    "JOIN records r ON r.id=s.record_id "
                    "JOIN streams st ON st.id=r.stream_id "
                    "JOIN partition_names pn ON pn.id=r.part_id "
                    "WHERE s.stream_id=? AND s.source_id=? AND s.logical_source=? "
                    "AND s.contract_identity=? AND s.recorded_at<=? "
                    "ORDER BY s.recorded_at DESC, s.record_id DESC LIMIT 1",
                    (stream_id, source_id, logical_source, contract_identity, until_iso),
                ).fetchone()
                candidates = [row for row in (by_digest, by_identity) if row is not None]
                if not candidates:
                    return None
                best = max(candidates, key=lambda row: (str(row["recorded_at"]), int(row["id"])))
                return self.read_row(best), str(best["capture_digest"])

    def captures(
        self,
        stream: JournalStreamIdentityV1,
        *,
        bodies: Any,
        contract_digest: str | None = None,
        contract_identity: str | None = None,
        resolve_contract: Callable[[str], str | None] | None = None,
        logical_sources: tuple[str, ...] = (),
        since: datetime | None,
        until: datetime,
        limit: int,
        cursor: tuple[str, str, int] | None = None,
        after: dict[str, Any] | None = None,
        through: dict[str, Any] | None = None,
    ) -> tuple[tuple[StoredProcedureJournalRecordV1, ...], tuple[str, str, int] | None, bool]:
        """Project new capture selectors once, then verify only selected bodies.

        Metadata catch-up is bounded independently of the result page. A caller
        must not report absence while selector coverage is incomplete.
        """
        with self.connection() as conn:
            if not self._project_landings(conn, stream, bodies):
                return (), None, False
            if contract_identity is not None:
                if resolve_contract is None:
                    raise ValueError(
                        "named Capture discovery requires an accepted-history resolver"
                    )
                if not self._project_capture_contract_names(conn, stream, resolve_contract):
                    return (), None, False
            stream_id = _lookup_stream(conn, _key(stream))
            if stream_id is None:
                return (), None, True
            args: list[Any]
            where, args = (
                [
                    "r.stream_id=?",
                    "c.contract_identity=?"
                    if contract_identity is not None
                    else "c.contract_digest=?",
                ],
                [
                    stream_id,
                    contract_identity if contract_identity is not None else contract_digest,
                ],
            )
            if logical_sources:
                where.append("c.logical_source IN (" + ",".join("?" for _ in logical_sources) + ")")
                args.extend(logical_sources)
            if through is not None:
                generation = conn.execute(
                    "SELECT identity FROM index_identity WHERE singleton=1"
                ).fetchone()[0]
                if (
                    through["generation"] != generation
                    or after is None
                    or after["generation"] != generation
                ):
                    raise JournalIntegrityError(
                        "live event reader position was invalidated by an index rebuild"
                    )
                where.extend(("r.id>?", "r.id<=?"))
                args.extend((after["ordinal"], through["ordinal"]))
            if through is None:
                where.append("r.recorded_at<?")
                args.append(format_datetime(until))
            if since is not None and through is None:
                where.append("r.recorded_at>=?")
                args.append(format_datetime(since))
            if cursor is not None:
                where.append("(r.recorded_at,pn.partition_id,r.sequence)<(?,?,?)")
                args.extend(cursor)
            rows = conn.execute(
                "SELECT r.*, s.stream AS stream, pn.partition_id AS partition_id "
                "FROM capture_selectors c "
                "JOIN records r ON r.id=c.record_id "
                "JOIN streams s ON s.id=r.stream_id "
                "JOIN partition_names pn ON pn.id=r.part_id "
                "WHERE "
                + " AND ".join(where)
                + " ORDER BY r.recorded_at DESC,pn.partition_id DESC,r.sequence DESC LIMIT ?",
                (*args, limit + 1),
            ).fetchall()
            selected = tuple(self.read_row(row) for row in rows[:limit])
            next_cursor = None
            if len(rows) > limit:
                row = rows[limit - 1]
                next_cursor = (row["recorded_at"], row["partition_id"], row["sequence"])
            return selected, next_cursor, True

    def landed_captures(
        self,
        stream: JournalStreamIdentityV1,
        *,
        bodies: Any,
        resolve_contract: Callable[[str], str | None],
        after: dict[str, Any],
        through: dict[str, Any],
        limit: int,
    ) -> tuple[tuple[tuple[int, str | None, str, StoredProcedureJournalRecordV1], ...], int, bool]:
        """Projected ``produced_capture`` records in ``(after, through]`` in append order.

        Reads the landing index once over the delta range via
        ``capture_selectors_stream_record`` so callers can dispatch newly landed
        Captures by ``contract_identity`` in O(new landings) instead of scanning
        every watching contract.
        """
        with self.connection() as conn:
            if not self._project_landings(conn, stream, bodies):
                return (), int(after["ordinal"]), False
            if not self._project_capture_contract_names(conn, stream, resolve_contract):
                return (), int(after["ordinal"]), False
            generation = conn.execute(
                "SELECT identity FROM index_identity WHERE singleton=1"
            ).fetchone()[0]
            if after["generation"] != generation or through["generation"] != generation:
                raise JournalIntegrityError(
                    "live event reader position was invalidated by an index rebuild"
                )
            stream_id = _lookup_stream(conn, _key(stream))
            if stream_id is None:
                return (), int(through["ordinal"]), True
            rows = conn.execute(
                "SELECT c.record_id, c.contract_identity, c.contract_digest, "
                "r.*, s.stream AS stream, pn.partition_id AS partition_id "
                "FROM capture_selectors c INDEXED BY capture_selectors_stream_record "
                "JOIN records r ON r.id=c.record_id "
                "JOIN streams s ON s.id=r.stream_id "
                "JOIN partition_names pn ON pn.id=r.part_id "
                "WHERE c.stream_id=? AND c.record_id>? AND c.record_id<=? "
                "ORDER BY c.record_id ASC LIMIT ?",
                (stream_id, after["ordinal"], through["ordinal"], limit + 1),
            ).fetchall()
            selected = tuple(
                (
                    int(row["record_id"]),
                    None if row["contract_identity"] is None else str(row["contract_identity"]),
                    str(row["contract_digest"]),
                    self.read_row(row),
                )
                for row in rows[:limit]
            )
            reached = (
                int(rows[limit - 1]["record_id"]) if len(rows) > limit else int(through["ordinal"])
            )
            return selected, reached, True
