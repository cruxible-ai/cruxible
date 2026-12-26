"""Proposal locators in the instance's shared, mutable working database.

Evidence remains authoritative. A durable dirty marker precedes source writes;
record fsyncs precede the transaction publishing rows and source progress. A lost
marker, interruption, changed directory membership or unexpected database change
requires explicit reconstruction. Metadata establishes inventory continuity only:
every selected record is freshly read and checked against its exact byte digest.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from cruxible_client.contracts.content_memo import suspend_artifact_request
from cruxible_client.contracts.errors import ProposalIntegrityError
from cruxible_client.contracts.primitives import canonical_json, new_id
from cruxible_client.contracts.proposal_models import (
    ProposalAdmissionRecord,
    ProposalEvaluationRecord,
    ProposalWithdrawalRecord,
)
from cruxible_core.indexes.acquisition import (
    SnapshotLease,
    SnapshotPool,
    WorkingDatabaseChangedError,
    open_working_snapshot,
)
from cruxible_core.indexes.history.history_index import (
    commit_working_write,
    configure_working_wal,
    history_reads_detached,
)
from cruxible_core.proposals.proposal_notes import admission_bytes

if TYPE_CHECKING:
    from cruxible_core.proposals.proposal_evidence import ProposalEvidenceStore

_PROGRESS_SCHEMA = """
CREATE TABLE IF NOT EXISTS proposal_progress (
 singleton INTEGER PRIMARY KEY CHECK(singleton=1),
 source_epoch TEXT NOT NULL, verified_sequence INTEGER NOT NULL CHECK(verified_sequence>=0),
 source_root TEXT NOT NULL
) STRICT;
"""
_PROPOSALS_COLUMNS = """
 proposal_id TEXT PRIMARY KEY, actor_id TEXT, target_ref TEXT,
 admission_path TEXT, admission_digest TEXT,
 evaluation_path TEXT, evaluation_digest TEXT, withdrawal_path TEXT, withdrawal_digest TEXT,
 evaluation_status TEXT NOT NULL CHECK(evaluation_status IN ('missing','refused','candidate')),
 proposed_base_oid TEXT, candidate_commit_oid TEXT,
 review_commit_oid TEXT, review_context_digest TEXT,
 candidate_tree_oid TEXT, evaluated_base_oid TEXT, evaluated_tree_oid TEXT,
 candidate_digest TEXT, candidate_parent_semantic_root TEXT,
 rebased INTEGER CHECK(rebased IN (0,1)), admitted_at_us INTEGER, evaluated_at_us INTEGER,
 source_epoch TEXT NOT NULL, verified_sequence INTEGER NOT NULL CHECK(verified_sequence>=0),"""
_PROPOSALS_CHECKS = """
 CHECK(admission_path IS NOT NULL OR evaluation_path IS NOT NULL OR withdrawal_path IS NOT NULL),
 CHECK((admission_path IS NULL)=(admission_digest IS NULL)),
 CHECK(admission_path IS NULL OR (actor_id IS NOT NULL AND target_ref IS NOT NULL
       AND proposed_base_oid IS NOT NULL AND candidate_commit_oid IS NOT NULL
       AND candidate_tree_oid IS NOT NULL AND admitted_at_us IS NOT NULL)),
 CHECK((evaluation_path IS NULL)=(evaluation_digest IS NULL)),
 CHECK((withdrawal_path IS NULL)=(withdrawal_digest IS NULL)),
 CHECK((review_commit_oid IS NULL)=(review_context_digest IS NULL)),
 CHECK((evaluation_status='missing')=(evaluation_path IS NULL)),
 CHECK((evaluation_status='candidate')=(candidate_digest IS NOT NULL)),
 CHECK(evaluation_status='missing' OR (evaluated_base_oid IS NOT NULL AND rebased IS NOT NULL
       AND evaluated_at_us IS NOT NULL)),
 CHECK(evaluation_status!='candidate' OR evaluated_tree_oid IS NOT NULL)"""
_PROPOSALS_LOCATORS = """
CREATE INDEX IF NOT EXISTS proposals_by_target ON proposals(target_ref,proposal_id);
CREATE INDEX IF NOT EXISTS proposals_by_candidate ON proposals(candidate_digest,proposal_id)
 WHERE candidate_digest IS NOT NULL;
CREATE INDEX IF NOT EXISTS proposals_by_submitted_commit
 ON proposals(candidate_commit_oid,proposal_id);
CREATE INDEX IF NOT EXISTS proposals_by_review_commit ON proposals(review_commit_oid,proposal_id)
 WHERE review_commit_oid IS NOT NULL;
"""
# `accepted_sequence` is the first accepted generation whose change set settled
# the row's candidate, NULL while none has. It is a function of the shared
# file's `accepted_generations`, kept current by both writers: a proposal row
# computes it when written, and a history sync recomputes every row whose
# acceptance it changed. The open locator then excludes settled candidates
# before enumeration instead of probing history once per accepted proposal.
_SCHEMA = (
    _PROGRESS_SCHEMA
    + "CREATE TABLE IF NOT EXISTS proposals ("
    + _PROPOSALS_COLUMNS
    + """
 accepted_sequence INTEGER CHECK(accepted_sequence IS NULL OR accepted_sequence>0),"""
    + _PROPOSALS_CHECKS
    + """,
 CHECK(accepted_sequence IS NULL OR candidate_digest IS NOT NULL)
) STRICT;
CREATE INDEX IF NOT EXISTS proposals_by_open_parent
 ON proposals(candidate_parent_semantic_root,proposal_id)
 WHERE evaluation_status='candidate' AND withdrawal_path IS NULL AND accepted_sequence IS NULL;
CREATE INDEX IF NOT EXISTS proposals_by_acceptance ON proposals(accepted_sequence,proposal_id)
 WHERE accepted_sequence IS NOT NULL;"""
    + _PROPOSALS_LOCATORS
)
# The Subjects each OPEN proposal's Claim members are about, and the fields they
# write: a Subject card's pending proposals are one range of this table, never a
# walk of the open proposals. A row exists only while its proposal is open -- a
# candidate, unwithdrawn, unsettled and not superseded by a readmission -- so
# `_put` adds a proposal's rows when it opens and drops them when it closes, and
# `refresh_acceptance` drops them when history settles it. `proposal_readmissions`
# records each readmission's source, which a readmission supersedes whatever the
# order its rows are put in. Both rebuild with the rest of the index.
_SUBJECTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS proposal_subjects (
 subject_path TEXT NOT NULL, proposal_id TEXT NOT NULL, predicate TEXT NOT NULL,
 PRIMARY KEY(subject_path,proposal_id,predicate)
) STRICT, WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS proposal_subjects_by_proposal ON proposal_subjects(proposal_id);
CREATE TABLE IF NOT EXISTS proposal_readmissions (
 source_proposal_id TEXT NOT NULL, proposal_id TEXT NOT NULL,
 PRIMARY KEY(source_proposal_id,proposal_id)
) STRICT, WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS proposal_readmissions_by_proposal
 ON proposal_readmissions(proposal_id);"""
_PRE_SUBJECTS_SCHEMA_SQL = _SCHEMA
_PRE_PROVIDER_REFS_SCHEMA_SQL = _PRE_SUBJECTS_SCHEMA_SQL + ";" + _SUBJECTS_SCHEMA
# Candidate-keyed open-proposal provider references and an index over incomplete
# evaluations so bounded provider custody GC and under-lock rechecks seek only
# matching candidate builds/locks in O(1) without enumerating unrelated open
# proposals. A row exists only while its proposal is open (just like
# `proposal_subjects`); `ref_kind='incomplete'` signals fail-closed inspection.
_PRE_CAS_PROVIDER_REFS_SCHEMA = """
CREATE INDEX IF NOT EXISTS proposals_by_incomplete_evaluation
 ON proposals(proposal_id)
 WHERE (evaluation_status='missing'
        OR (evaluation_status='candidate' AND admission_path IS NULL))
 AND withdrawal_path IS NULL;
CREATE TABLE IF NOT EXISTS proposal_provider_refs (
 proposal_id TEXT NOT NULL,
 ref_kind TEXT NOT NULL CHECK(ref_kind IN ('build','lock','incomplete')),
 ref_key TEXT NOT NULL,
 provider_path TEXT NOT NULL,
 PRIMARY KEY(ref_kind,ref_key,proposal_id,provider_path)
) STRICT, WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS proposal_provider_refs_by_proposal
 ON proposal_provider_refs(proposal_id);"""
_PROVIDER_REFS_SCHEMA = """
CREATE INDEX IF NOT EXISTS proposals_by_incomplete_evaluation
 ON proposals(proposal_id)
 WHERE (evaluation_status='missing'
        OR (evaluation_status='candidate' AND admission_path IS NULL))
 AND withdrawal_path IS NULL;
CREATE TABLE IF NOT EXISTS proposal_provider_refs (
 proposal_id TEXT NOT NULL,
 ref_kind TEXT NOT NULL CHECK(ref_kind IN ('build','lock','cas','incomplete')),
 ref_key TEXT NOT NULL,
 provider_path TEXT NOT NULL,
 PRIMARY KEY(ref_kind,ref_key,proposal_id,provider_path)
) STRICT, WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS proposal_provider_refs_by_proposal
 ON proposal_provider_refs(proposal_id);"""
_PRE_CAS_PROVIDER_REFS_SCHEMA_SQL = (
    _PRE_PROVIDER_REFS_SCHEMA_SQL + ";" + _PRE_CAS_PROVIDER_REFS_SCHEMA
)
_SCHEMA = _PRE_PROVIDER_REFS_SCHEMA_SQL + ";" + _PROVIDER_REFS_SCHEMA
# The schema before acceptance was carried. Its rows are derived, so a working
# file still holding it drops the table and reconstructs from evidence.
_PRE_ACCEPTANCE_SCHEMA_SQL = (
    _PROGRESS_SCHEMA
    + "CREATE TABLE IF NOT EXISTS proposals ("
    + _PROPOSALS_COLUMNS
    + _PROPOSALS_CHECKS
    + """
) STRICT;
CREATE INDEX IF NOT EXISTS proposals_by_open_parent
 ON proposals(candidate_parent_semantic_root,proposal_id)
 WHERE evaluation_status='candidate' AND withdrawal_path IS NULL;"""
    + _PROPOSALS_LOCATORS
)


#: Every table this component owns in the shared working database.
PROPOSAL_TABLES = (
    "proposals",
    "proposal_progress",
    "proposal_subjects",
    "proposal_provider_refs",
    "proposal_readmissions",
)
_TABLES_SQL = ",".join(f"'{name}'" for name in PROPOSAL_TABLES)


def _schema_rows(connection: sqlite3.Connection) -> list[tuple[Any, ...]]:
    return connection.execute(
        "SELECT type,name,tbl_name,sql FROM sqlite_master "
        f"WHERE tbl_name IN ({_TABLES_SQL}) ORDER BY type,name"
    ).fetchall()


def _expected_schema(schema: str) -> list[tuple[Any, ...]]:
    with sqlite3.connect(":memory:") as reference:
        reference.executescript(schema)
        return _schema_rows(reference)


_EXPECTED_SCHEMA = _expected_schema(_SCHEMA)
_PRE_ACCEPTANCE_SCHEMA = _expected_schema(_PRE_ACCEPTANCE_SCHEMA_SQL)
_PRE_SUBJECTS_SCHEMA = _expected_schema(_PRE_SUBJECTS_SCHEMA_SQL)
_PRE_PROVIDER_REFS_SCHEMA = _expected_schema(_PRE_PROVIDER_REFS_SCHEMA_SQL)
_PRE_CAS_PROVIDER_REFS_SCHEMA_ROWS = _expected_schema(_PRE_CAS_PROVIDER_REFS_SCHEMA_SQL)
#: Earlier schemas of these derived rows: the writer drops and reconstructs them.
_OLDER_SCHEMAS = (
    _PRE_ACCEPTANCE_SCHEMA,
    _PRE_SUBJECTS_SCHEMA,
    _PRE_PROVIDER_REFS_SCHEMA,
    _PRE_CAS_PROVIDER_REFS_SCHEMA_ROWS,
)


def _needs_recreate(schema: list[tuple[Any, ...]]) -> bool:
    """No tables yet, an earlier schema, or tables left without their proposal rows."""

    return (
        not schema
        or schema in _OLDER_SCHEMAS
        or not any(row[0] == "table" and row[1] == "proposals" for row in schema)
    )


def _recreate(connection: sqlite3.Connection) -> None:
    """Replace an earlier schema's derived tables with the current, empty ones.

    Progress goes too, so no checkpoint certifies the emptied tables: the next
    read rebuilds them from evidence.
    """

    for name in PROPOSAL_TABLES:
        connection.execute(f"DROP TABLE IF EXISTS {name}")
    for statement in _SCHEMA.split(";"):
        if statement.strip():
            connection.execute(statement)


def file_digest(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _micros(value: str) -> int:
    delta = datetime.fromisoformat(value.replace("Z", "+00:00")) - datetime(1970, 1, 1, tzinfo=UTC)
    return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds


def timestamp(value: int) -> str:
    return (
        (datetime(1970, 1, 1, tzinfo=UTC) + timedelta(microseconds=value))
        .isoformat(timespec="microseconds")
        .replace("+00:00", "Z")
    )


# The proposal source lock is an flock, which conflicts across descriptors even
# within one process. An unreachable index's finalizer runs on whichever thread
# triggers garbage collection, including one inside this lock's critical section;
# taking the same lock file there would wait on itself forever. Each thread
# records the lock files it holds or is acquiring, by the lock file's own
# identity, from before flock until after its descriptor closes, so no instant
# of holding the lock is unrecorded.
_HELD_SOURCE_LOCKS = threading.local()


def _held_source_locks() -> dict[tuple[int, int], int]:
    held: dict[tuple[int, int], int] | None = getattr(_HELD_SOURCE_LOCKS, "locks", None)
    if held is None:
        held = {}
        _HELD_SOURCE_LOCKS.locks = held
    return held


class ProposalIndex:
    """Component of AcceptedHistoryIndex, sharing its file and acquisition lock."""

    def __init__(
        self,
        *,
        path: Path,
        lock: threading.RLock,
        file_stamp: Callable[[], tuple[int, ...] | None],
        on_commit: Callable[[tuple[int, ...] | None, tuple[int, ...]], None],
        connections: list[sqlite3.Connection],
        shutdown_proof: dict[str, Any],
        history_commits: list[tuple[tuple[int, ...] | None, tuple[int, ...]]] | None = None,
        snapshots: SnapshotPool | None = None,
    ) -> None:
        self.path, self._lock = path, lock
        self._snapshots = snapshots if snapshots is not None else SnapshotPool()
        self._history_commits = history_commits if history_commits is not None else []
        self._file_stamp, self._on_commit = file_stamp, on_commit
        self._connections, self._shutdown_proof = connections, shutdown_proof
        self._connection: sqlite3.Connection | None = None
        self._identity: tuple[int, ...] | None = None
        self._close: Callable[[], None] | None = None
        self._stamp: tuple[int, ...] | None = None
        self._root: Path | None = None
        self.reconstructions = 0
        self.records_verified = 0
        self.rows_written = 0
        self.source_checks = 0

    def clear(self) -> None:
        self._stamp = None

    def _writer(self) -> sqlite3.Connection:
        stamp = self._file_stamp()
        identity = None if stamp is None else stamp[:2]
        if self._connection is not None and identity != self._identity:
            assert self._close is not None
            self._close()
            self._connection = None
            self._stamp = None
        if self._connection is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._connection = sqlite3.connect(self.path, check_same_thread=False)
            self._close = self._connection.close
            self._connections.append(self._connection)
            self._connection.execute("PRAGMA foreign_keys=ON")
            self._connection.execute("PRAGMA journal_mode=WAL")
            configure_working_wal(self._connection)
            schema = _schema_rows(self._connection)
            if _needs_recreate(schema):
                self._connection.execute("BEGIN IMMEDIATE")
                before = self._file_stamp()
                try:
                    _recreate(self._connection)
                    after = commit_working_write(
                        self._connection, self._file_stamp, before, snapshots=self._snapshots
                    )
                    self._on_commit(before, after)
                    self._connection.rollback()
                except BaseException:
                    self._connection.rollback()
                    raise
            self._identity = self._file_stamp()[:2]  # type: ignore[index]
        return self._connection

    @contextmanager
    def _source_lock(self, evidence: ProposalEvidenceStore) -> Iterator[None]:
        with self._lock:
            if evidence.root.is_symlink() or not evidence.root.is_dir():
                raise ProposalIntegrityError("proposal source root is not trustworthy")
            self._root = evidence.root
            descriptor = os.open(
                evidence.root / ".proposal-source.lock",
                os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
                0o600,
            )
            held = _held_source_locks()
            key: tuple[int, int] | None = None
            try:
                stat = os.fstat(descriptor)
                key = (stat.st_dev, stat.st_ino)
                held[key] = held.get(key, 0) + 1
                fcntl.flock(descriptor, fcntl.LOCK_EX)
                yield
            finally:
                os.close(descriptor)
                if key is not None:
                    held[key] -= 1
                    if not held[key]:
                        del held[key]

    @staticmethod
    def _inventory(evidence: ProposalEvidenceStore) -> list[list[int]]:
        result = []
        for path in (
            evidence.proposals,
            evidence.evaluations,
            evidence.candidates,
            evidence.withdrawals,
        ):
            if history_reads_detached() and not os.path.lexists(path):
                # A preview never makes an evidence directory; one never
                # written holds nothing.
                result.append([0, 0, 0, 0])
                continue
            if path.is_symlink() or not path.is_dir():
                raise ProposalIntegrityError("proposal source directory is not trustworthy")
            stat = path.stat()
            result.append([stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns])
        return result

    @staticmethod
    def _marker(root: Path) -> dict[str, Any] | None:
        path = root / ".proposal-source.json"
        if path.is_symlink():
            raise ProposalIntegrityError("proposal source checkpoint is not trustworthy")
        try:
            value = json.loads(path.read_bytes())
            return value if isinstance(value, dict) else None
        except (OSError, ValueError):
            return None

    @staticmethod
    def _write_marker(root: Path, value: dict[str, Any]) -> None:
        from cruxible_core.storage import fsync_directory as _fsync_directory

        target = root / ".proposal-source.json"
        temporary = root / new_id(".proposal-source", length=32)
        try:
            with temporary.open("xb") as stream:
                os.chmod(temporary, 0o600)
                stream.write(canonical_json(value).encode())
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, target)
            _fsync_directory(root)
        finally:
            temporary.unlink(missing_ok=True)

    def bind_source_root(self, root: Path) -> None:
        """Name the evidence root this index serves before its first read.

        A history-only commit can then carry the source checkpoint forward even
        when it precedes every proposal read of this process (see
        ``database_committed``). Never waits: a read must not block on the
        shared lock (a writer may hold it), so a busy lock leaves the replay to
        the next store this index serves.
        """
        if self._root is not None and not self._history_commits:
            return
        if not self._lock.acquire(blocking=False):
            return
        try:
            if self._root is None:
                # Naming the root writes nothing, so a preview may do it too.
                self._root = root
            if history_reads_detached():
                # A preview writes no source checkpoint: the replay waits for a writer.
                return
            # Replay, in order, the history-only commits made before the root
            # was known; a gap (another writer) stops the carry.
            commits = tuple(self._history_commits)
            self._history_commits.clear()
            for before, after in commits:
                self.database_committed(before, after)
        finally:
            self._lock.release()

    def database_committed(self, before: tuple[int, ...] | None, after: tuple[int, ...]) -> None:
        """Publish C's captured stamp while it retains reacquired SQLite ownership.

        Before this process has synchronized the proposal rows (``_stamp`` is
        unknown) the checkpoint's own recorded database stamp stands in for it:
        the file it describes is exactly the file this history-only transaction
        started from, so the checkpoint still describes it afterwards.
        """
        if self._root is None and self._stamp is None:
            # Not yet told its evidence root: keep the commit for bind_source_root.
            if len(self._history_commits) < 256:
                self._history_commits.append((before, after))
            return
        if (
            self._root is not None
            and before is not None
            and self._stamp in (before, None)
            and after[:2] == before[:2]
        ):
            marker = self._marker(self._root)
            if marker is not None and marker.get("database_stamp") == list(before):
                self._stamp = after
                marker["database_stamp"] = after
                self._write_marker(self._root, marker)
                self._remember(self._root, marker)

    def _sync(
        self,
        evidence: ProposalEvidenceStore,
        connection: sqlite3.Connection,
        *,
        check_review_context: bool = False,
    ) -> dict[str, Any]:
        self.source_checks += 1
        if _schema_rows(connection) != _EXPECTED_SCHEMA:
            raise ProposalIntegrityError("proposal index schema differs; rebuild required")
        marker = self._marker(evidence.root)
        progress = connection.execute(
            "SELECT source_epoch,verified_sequence,source_root FROM proposal_progress"
        ).fetchall()
        context = marker.get("review_context") if marker is not None else None
        if evidence.transport is not None and (check_review_context or marker is None):
            context = file_digest(evidence.transport.review_commit_context())
        stamp = self._file_stamp()
        if (
            marker is not None
            and marker.get("clean") is True
            and marker.get("inventory") == self._inventory(evidence)
            and marker.get("database_stamp") == (list(stamp) if stamp else None)
            and marker.get("review_context") == context
            and progress == [(marker.get("epoch"), marker.get("sequence"), str(evidence.root))]
        ):
            self._stamp = stamp
            self._remember(evidence.root, marker)
            return marker
        return self._rebuild(
            evidence, connection, context if evidence.transport is not None else None
        )

    def _record(
        self,
        evidence: ProposalEvidenceStore,
        path: Path,
        model: type[Any],
        render: Callable[..., bytes] | None = None,
    ) -> tuple[Any, str]:
        raw = evidence.read_record_bytes(path)
        self.records_verified += 1
        return evidence.parse_model_bytes(
            raw, model, label="proposal index", render=render
        ), file_digest(raw)

    def _row(
        self,
        evidence: ProposalEvidenceStore,
        admission_path: Path | None,
        evaluation_path: Path | None,
        withdrawal_path: Path | None,
        epoch: str,
        sequence: int,
    ) -> dict[str, Any]:
        admission, admission_digest = (
            (None, None)
            if admission_path is None
            else self._record(evidence, admission_path, ProposalAdmissionRecord, admission_bytes)
        )
        evaluation, evaluation_digest = (
            (None, None)
            if evaluation_path is None
            else self._record(evidence, evaluation_path, ProposalEvaluationRecord)
        )
        withdrawal, withdrawal_digest = (
            (None, None)
            if withdrawal_path is None
            else self._record(evidence, withdrawal_path, ProposalWithdrawalRecord)
        )
        ids = {record.proposal_id for record in (admission, evaluation, withdrawal) if record}
        if len(ids) != 1:
            raise ProposalIntegrityError("proposal located evidence names another admission")
        proposal_id = ids.pop()
        candidate_digest = evaluation.candidate_digest if evaluation else None
        candidate_is_closed = bool(
            candidate_digest is not None
            and not (
                evidence.candidates / f"{candidate_digest.removeprefix('sha256:')}.json"
            ).exists()
            and evidence.read_closed_locator(candidate_digest) is not None
        )
        summary = (
            evidence.read_candidate_review_summary_if_present(candidate_digest)
            if candidate_digest
            else None
        )
        review_oid = None
        review_context = None
        if admission is not None and summary is not None and evidence.transport is not None:
            assert evaluation is not None
            review_context = file_digest(evidence.transport.review_commit_context())
            review_oid = evidence.transport.proposal_review_commit_oid(
                tree_oid=evaluation.evaluated_tree_oid,
                base_oid=evaluation.evaluated_base_oid,
                actor_id=admission.actor_id,
                timestamp=admission.admitted_at,
                message=summary.message(rationale=admission.rationale),
            )
        return dict(
            proposal_id=proposal_id,
            actor_id=admission.actor_id if admission else None,
            target_ref=admission.target_ref if admission else None,
            admission_path=str(admission_path.relative_to(evidence.root))
            if admission_path
            else None,
            admission_digest=admission_digest,
            evaluation_path=str(evaluation_path.relative_to(evidence.root))
            if evaluation_path
            else None,
            evaluation_digest=evaluation_digest,
            withdrawal_path=str(withdrawal_path.relative_to(evidence.root))
            if withdrawal_path
            else None,
            withdrawal_digest=withdrawal_digest,
            evaluation_status=evaluation.verdict if evaluation else "missing",
            proposed_base_oid=admission.proposed_base_oid if admission else None,
            candidate_commit_oid=admission.candidate_commit_oid if admission else None,
            review_commit_oid=review_oid,
            review_context_digest=review_context,
            candidate_tree_oid=admission.candidate_tree_oid if admission else None,
            evaluated_base_oid=evaluation.evaluated_base_oid if evaluation else None,
            evaluated_tree_oid=evaluation.evaluated_tree_oid if evaluation else None,
            candidate_digest=candidate_digest,
            candidate_parent_semantic_root=summary.parent_semantic_root if summary else None,
            rebased=int(evaluation.rebased) if evaluation else None,
            admitted_at_us=_micros(admission.admitted_at) if admission else None,
            evaluated_at_us=_micros(evaluation.evaluated_at) if evaluation else None,
            source_epoch=epoch,
            verified_sequence=sequence,
            # Not a column: the proposal a readmission supersedes, for `_put`.
            _readmits=admission.readmits.source_proposal_id
            if admission is not None and admission.readmits is not None
            else None,
            _candidate_is_closed=candidate_is_closed,
        )

    def _put(
        self, connection: sqlite3.Connection, row: dict[str, Any], evidence: ProposalEvidenceStore
    ) -> None:
        row = dict(row, accepted_sequence=_accepted_sequence(connection, row["candidate_digest"]))
        readmits = row.pop("_readmits", None)
        candidate_is_closed = row.pop("_candidate_is_closed", False)
        if candidate_is_closed:
            prior = connection.execute(
                "SELECT review_commit_oid, review_context_digest "
                "FROM proposals WHERE proposal_id=?",
                (row["proposal_id"],),
            ).fetchone()
            if prior is not None and prior[0] is not None:
                row["review_commit_oid"] = prior[0]
                row["review_context_digest"] = prior[1]
        names = ",".join(row)
        connection.execute(
            f"INSERT OR REPLACE INTO proposals ({names}) VALUES ({','.join('?' for _ in row)})",
            tuple(row.values()),
        )
        self.rows_written += 1
        proposal_id = row["proposal_id"]
        if readmits is not None:
            # A readmission supersedes its source: the source is no longer pending.
            connection.execute(
                "INSERT OR IGNORE INTO proposal_readmissions VALUES (?,?)", (readmits, proposal_id)
            )
            connection.execute("DELETE FROM proposal_subjects WHERE proposal_id=?", (readmits,))
            connection.execute(
                "DELETE FROM proposal_provider_refs WHERE proposal_id=?", (readmits,)
            )
        is_open = (
            row["evaluation_status"] == "candidate"
            and row["admission_path"] is not None
            and row["withdrawal_path"] is None
            and row["accepted_sequence"] is None
            and connection.execute(
                "SELECT 1 FROM proposal_readmissions WHERE source_proposal_id=? LIMIT 1",
                (proposal_id,),
            ).fetchone()
            is None
        )
        if not is_open:
            connection.execute("DELETE FROM proposal_subjects WHERE proposal_id=?", (proposal_id,))
            connection.execute(
                "DELETE FROM proposal_provider_refs WHERE proposal_id=?", (proposal_id,)
            )
            return
        has_subjects = (
            connection.execute(
                "SELECT 1 FROM proposal_subjects WHERE proposal_id=? LIMIT 1", (proposal_id,)
            ).fetchone()
            is not None
        )
        has_provider_refs = (
            connection.execute(
                "SELECT 1 FROM proposal_provider_refs WHERE proposal_id=? LIMIT 1", (proposal_id,)
            ).fetchone()
            is not None
        )
        has_incomplete_provider_refs = (
            has_provider_refs
            and connection.execute(
                "SELECT 1 FROM proposal_provider_refs "
                "WHERE proposal_id=? AND ref_kind='incomplete' LIMIT 1",
                (proposal_id,),
            ).fetchone()
            is not None
        )
        if has_subjects and has_provider_refs and not has_incomplete_provider_refs:
            return  # Its candidate is immutable: rows already derived stay right.
        candidate_digest = row["candidate_digest"]
        tree_oid = row["evaluated_tree_oid"]
        if not has_subjects:
            _insert_subject_rows(
                connection,
                [
                    (subject, proposal_id, predicate)
                    for subject, predicate in sorted(
                        _claim_slots(evidence, candidate_digest, tree_oid)
                    )
                ],
            )
        if not has_provider_refs or has_incomplete_provider_refs:
            if has_incomplete_provider_refs:
                connection.execute(
                    "DELETE FROM proposal_provider_refs "
                    "WHERE proposal_id=? AND ref_kind='incomplete'",
                    (proposal_id,),
                )
            _insert_provider_ref_rows(
                connection,
                [
                    (proposal_id, ref_kind, ref_key, provider_path)
                    for ref_kind, ref_key, provider_path in sorted(
                        _provider_ref_rows(evidence, proposal_id, candidate_digest, tree_oid)
                    )
                ],
            )

    def _rebuild(
        self, evidence: ProposalEvidenceStore, connection: sqlite3.Connection, context: str | None
    ) -> dict[str, Any]:
        self.reconstructions += 1
        inventory = self._inventory(evidence)
        records: list[dict[str, Path]] = []
        for directory, model, render in (
            (evidence.proposals, ProposalAdmissionRecord, admission_bytes),
            (evidence.evaluations, ProposalEvaluationRecord, None),
            (evidence.withdrawals, ProposalWithdrawalRecord, None),
        ):
            by_id: dict[str, Path] = {}
            digests: dict[str, str] = {}
            for path in sorted(directory.glob("*.json")):
                record, digest = self._record(evidence, path, model, render)
                if record.proposal_id in by_id:
                    if model is ProposalEvaluationRecord:
                        raise ProposalIntegrityError(
                            "proposal evidence contains multiple evaluations"
                        )
                    if digests[record.proposal_id] != digest or evidence.read_record_bytes(
                        by_id[record.proposal_id]
                    ) != evidence.read_record_bytes(path):
                        raise ProposalIntegrityError(
                            "proposal evidence contains conflicting admissions or withdrawals"
                        )
                    continue
                by_id[record.proposal_id], digests[record.proposal_id] = path, digest
            records.append(by_id)
        admissions, evaluations, withdrawals = records
        marker: dict[str, Any] = dict(
            epoch=new_id("", length=32, separator=""),
            sequence=0,
            clean=False,
            review_context=context,
        )
        connection.execute("DELETE FROM proposals")
        connection.execute("DELETE FROM proposal_subjects")
        connection.execute("DELETE FROM proposal_provider_refs")
        connection.execute("DELETE FROM proposal_readmissions")
        with suspend_artifact_request():
            for pid in sorted(set(admissions) | set(evaluations) | set(withdrawals)):
                self._put(
                    connection,
                    self._row(
                        evidence,
                        admissions.get(pid),
                        evaluations.get(pid),
                        withdrawals.get(pid),
                        marker["epoch"],
                        0,
                    ),
                    evidence,
                )
        if self._inventory(evidence) != inventory:
            raise ProposalIntegrityError("proposal source changed during reconstruction")
        self._progress(connection, evidence, marker)
        return marker

    @staticmethod
    def _progress(
        connection: sqlite3.Connection, evidence: ProposalEvidenceStore, marker: dict[str, Any]
    ) -> None:
        connection.execute(
            "INSERT OR REPLACE INTO proposal_progress VALUES (1,?,?,?)",
            (marker["epoch"], marker["sequence"], str(evidence.root)),
        )

    def _finish(
        self,
        evidence: ProposalEvidenceStore,
        connection: sqlite3.Connection,
        marker: dict[str, Any],
        before: tuple[int, ...] | None,
    ) -> None:
        after = commit_working_write(
            connection, self._file_stamp, before, snapshots=self._snapshots
        )
        self._on_commit(before, after)
        marker.update(clean=True, inventory=self._inventory(evidence), database_stamp=after)
        self._write_marker(evidence.root, marker)
        self._stamp = after
        self._remember(evidence.root, marker)

    def _seed_clean_stamp(self, root: Path, marker: dict[str, Any], stamp: tuple[int, ...]) -> None:
        """Adopt a clean checkpoint a snapshot just proved, as a locked sync would.

        Until this process has synchronized once, ``_stamp`` is unknown, so a
        history-only commit to the shared file (``database_committed``) cannot
        carry the checkpoint forward and the next proposal read rebuilds every
        record. A clean snapshot proves the same facts the clean branch of
        ``_sync`` does; under the shared lock, and only while the file is still
        at that stamp, it seeds them. A clean read never waits for that lock: if
        a writer holds it, nothing is seeded.
        """
        if self._stamp is not None or not self._lock.acquire(blocking=False):
            return
        try:
            if (
                self._stamp is not None
                or self._file_stamp() != stamp
                or self._marker(root) != marker
            ):
                return
            self._root = root
            self._stamp = stamp
            self._remember(root, marker)
        finally:
            self._lock.release()

    def _remember(self, root: Path, marker: dict[str, Any]) -> None:
        self._shutdown_proof.clear()
        self._shutdown_proof.update(root=str(root), marker=json.loads(canonical_json(marker)))

    def _clean_snapshot(
        self, evidence: ProposalEvidenceStore, *, review_context: bool
    ) -> sqlite3.Connection | None:
        """Validate a clean proof in an independent snapshot without writer ownership."""
        self.source_checks += 1
        marker = self._marker(evidence.root)
        stamp = self._file_stamp()
        if (
            marker is None
            or marker.get("clean") is not True
            or stamp is None
            or marker.get("database_stamp") != list(stamp)
            or marker.get("inventory") != self._inventory(evidence)
        ):
            return None
        if (
            review_context
            and evidence.transport is not None
            and marker.get("review_context")
            != file_digest(evidence.transport.review_commit_context())
        ):
            return None
        try:
            connection = open_working_snapshot(
                self.path, expected_stamp=stamp, file_stamp=self._file_stamp, pool=self._snapshots
            )
        except WorkingDatabaseChangedError:
            # A writer moved the file since the checks above; take the locked path.
            return None
        try:
            schema = _schema_rows(connection)
            if _needs_recreate(schema):
                # The writer migrates it; a snapshot cannot.
                self._snapshots.release(connection)
                return None
            if schema != _EXPECTED_SCHEMA:
                raise ProposalIntegrityError("proposal index schema differs; rebuild required")
            progress = connection.execute(
                "SELECT source_epoch,verified_sequence,source_root FROM proposal_progress"
            ).fetchall()
            if (
                progress != [(marker.get("epoch"), marker.get("sequence"), str(evidence.root))]
                or self._marker(evidence.root) != marker
                or self._inventory(evidence) != marker["inventory"]
                or self._file_stamp() != stamp
            ):
                self._snapshots.release(connection)
                return None
            self._seed_clean_stamp(evidence.root, marker, stamp)
            connection.row_factory = sqlite3.Row
            return connection
        except BaseException:
            self._snapshots.discard(connection)
            raise

    @contextmanager
    def read(
        self, evidence: ProposalEvidenceStore, *, review_context: bool = False
    ) -> Iterator[sqlite3.Connection]:
        try:
            reader = self._clean_snapshot(evidence, review_context=review_context)
        except sqlite3.DatabaseError as exc:
            raise ProposalIntegrityError("proposal index requires reconstruction") from exc
        if reader is not None:
            lease = SnapshotLease(reader)
            try:
                yield cast(sqlite3.Connection, lease)
            finally:
                self._snapshots.release(lease.revoke())
            return
        if history_reads_detached():
            with self._detached_snapshot(evidence) as detached:
                yield detached
            return
        reader = None
        try:
            with self._source_lock(evidence):
                writer = self._writer()
                writer.execute("BEGIN IMMEDIATE")
                before = self._file_stamp()
                try:
                    marker = self._sync(evidence, writer, check_review_context=review_context)
                    # A clean checkpoint needs no durable marker rewrite on a read.
                    if marker.get("clean") is True:
                        after = commit_working_write(
                            writer, self._file_stamp, before, snapshots=self._snapshots
                        )
                        if after != before:
                            self._on_commit(before, after)
                        if after != before or self._stamp != after:
                            marker.update(database_stamp=after)
                            self._write_marker(evidence.root, marker)
                            self._stamp = after
                            self._remember(evidence.root, marker)
                    else:
                        self._finish(evidence, writer, marker, before)
                except BaseException:
                    writer.rollback()
                    raise
                assert self._stamp is not None
                reader = open_working_snapshot(
                    self.path,
                    expected_stamp=self._stamp,
                    file_stamp=self._file_stamp,
                    pool=self._snapshots,
                )
                reader.row_factory = sqlite3.Row
                reader.execute("PRAGMA foreign_keys=ON")
                progress = reader.execute(
                    "SELECT source_epoch,verified_sequence FROM proposal_progress"
                ).fetchone()
                if (
                    tuple(progress or ()) != (marker["epoch"], marker["sequence"])
                    or self._file_stamp() != self._stamp
                ):
                    raise ProposalIntegrityError(
                        "proposal index changed during snapshot acquisition"
                    )
                writer.rollback()
            lease = SnapshotLease(reader)
            try:
                yield cast(sqlite3.Connection, lease)
            finally:
                lease.revoke()
        except sqlite3.DatabaseError as exc:
            raise ProposalIntegrityError("proposal index requires reconstruction") from exc
        finally:
            with self._lock:
                if self._connection is not None and self._connection.in_transaction:
                    self._connection.rollback()
            if reader is not None:
                self._snapshots.release(reader)

    @contextmanager
    def _detached_snapshot(self, evidence: ProposalEvidenceStore) -> Iterator[sqlite3.Connection]:
        """Catch a private in-memory copy up from the evidence, writing nothing (R12).

        A preview may not write the index or its source checkpoint, so a read
        the clean snapshot cannot serve rebuilds the proposal rows in a copy of
        the working database (its accepted-history rows come with it) and
        discards it afterwards.
        """

        memory = sqlite3.connect(":memory:", check_same_thread=False)
        try:
            stamp = self._file_stamp()
            if stamp is not None:
                with tempfile.TemporaryDirectory(prefix="cruxible-proposals-") as scratch:
                    copy = Path(scratch) / self.path.name
                    shutil.copyfile(self.path, copy)
                    wal = self.path.with_name(self.path.name + "-wal")
                    if wal.is_file():
                        shutil.copyfile(wal, copy.with_name(copy.name + "-wal"))
                    source = sqlite3.connect(copy)
                    try:
                        source.backup(memory)
                    finally:
                        source.close()
            # History may have initialized the shared file before its first
            # proposal read, or there may be no working file yet. Prepare only
            # this private copy; never open the durable writer from a preview.
            if _needs_recreate(_schema_rows(memory)):
                _recreate(memory)
            if _schema_rows(memory) != _EXPECTED_SCHEMA:
                raise ProposalIntegrityError("proposal index schema differs; rebuild required")
            marker = self._marker(evidence.root)
            context = marker.get("review_context") if marker is not None else None
            if evidence.transport is not None:
                context = file_digest(evidence.transport.review_commit_context())
            self._rebuild(evidence, memory, context)
            memory.row_factory = sqlite3.Row
            memory.execute("PRAGMA foreign_keys=ON")
            yield memory
        except sqlite3.DatabaseError as exc:
            raise ProposalIntegrityError("proposal index requires reconstruction") from exc
        finally:
            memory.close()

    @contextmanager
    def publication(self, evidence: ProposalEvidenceStore) -> Iterator[None]:
        """One source-owner batch; existing candidate/evaluation/admission writes remain ordered."""
        with self._source_lock(evidence):
            writer = self._writer()
            writer.execute("BEGIN IMMEDIATE")
            before = self._file_stamp()
            try:
                marker = self._sync(evidence, writer)
                marker = dict(marker, clean=False, sequence=marker["sequence"] + 1)
                self._write_marker(evidence.root, marker)
                evidence._pending_records = {}
                yield
                pending = evidence._pending_records
                admissions = pending.get("admission", {})
                evaluations = pending.get("evaluation", {})
                withdrawals = pending.get("withdrawal", {})
                affected = set(admissions) | set(evaluations) | set(withdrawals)
                for digest in pending.get("candidate", {}):
                    affected.update(
                        row[0]
                        for row in writer.execute(
                            "SELECT proposal_id FROM proposals WHERE candidate_digest=?", (digest,)
                        )
                    )
                for pid in affected:
                    old = writer.execute(
                        "SELECT admission_path,evaluation_path,withdrawal_path FROM proposals "
                        "WHERE proposal_id=?",
                        (pid,),
                    ).fetchone()
                    admission_path = admissions.get(pid) or (
                        evidence.root / old[0] if old and old[0] else None
                    )
                    evaluation_path = evaluations.get(pid) or (
                        evidence.root / old[1] if old and old[1] else None
                    )
                    withdrawal_path = withdrawals.get(pid) or (
                        evidence.root / old[2] if old and old[2] else None
                    )
                    row = self._row(
                        evidence,
                        admission_path,
                        evaluation_path,
                        withdrawal_path,
                        marker["epoch"],
                        marker["sequence"],
                    )
                    if (
                        old
                        and old[0]
                        and admissions.get(pid)
                        and evidence.read_record_bytes(evidence.root / old[0])
                        != evidence.read_record_bytes(admissions[pid])
                    ):
                        raise ProposalIntegrityError(
                            "proposal evidence contains conflicting admissions"
                        )
                    self._put(writer, row, evidence)
                self._progress(writer, evidence, marker)
                self._finish(evidence, writer, marker, before)
                writer.rollback()
            except BaseException:
                writer.rollback()
                self._stamp = None
                raise
            finally:
                evidence._pending_records = None

    def rows(
        self, evidence: ProposalEvidenceStore, where: str = "1", parameters: tuple[Any, ...] = ()
    ) -> tuple[dict[str, Any], ...]:
        with self.read(evidence) as connection:
            return tuple(
                dict(row)
                for row in connection.execute(
                    "SELECT * FROM proposals WHERE " + where + " ORDER BY proposal_id", parameters
                )
            )

    def locate(self, evidence: ProposalEvidenceStore, proposal_id: str) -> dict[str, Any]:
        rows = self.rows(evidence, "proposal_id=?", (proposal_id,))
        if not rows:
            raise ProposalIntegrityError("proposal admission evidence is missing")
        return rows[0]


#: Rows per multi-row insert: three variables each, under SQLite's oldest 999 limit.
_SUBJECT_ROWS_PER_INSERT = 333


def _insert_subject_rows(connection: sqlite3.Connection, rows: list[tuple[str, str, str]]) -> None:
    """Put one proposal's Subject rows a statement per chunk, not one per row.

    A proposal opening with N Claim members (a settle's change set) would run N
    statements through ``executemany``; a multi-row ``VALUES`` runs one per 333.
    """

    for start in range(0, len(rows), _SUBJECT_ROWS_PER_INSERT):
        chunk = rows[start : start + _SUBJECT_ROWS_PER_INSERT]
        connection.execute(
            "INSERT OR IGNORE INTO proposal_subjects VALUES " + ",".join("(?,?,?)" for _ in chunk),
            tuple(value for item in chunk for value in item),
        )


#: Rows per multi-row insert: four variables each, under SQLite's oldest 999 limit.
_PROVIDER_REF_ROWS_PER_INSERT = 249


def _insert_provider_ref_rows(
    connection: sqlite3.Connection, rows: list[tuple[str, str, str, str]]
) -> None:
    """Put one proposal's provider-reference rows in multi-row ``VALUES`` chunks."""

    for start in range(0, len(rows), _PROVIDER_REF_ROWS_PER_INSERT):
        chunk = rows[start : start + _PROVIDER_REF_ROWS_PER_INSERT]
        connection.execute(
            "INSERT OR IGNORE INTO proposal_provider_refs VALUES "
            + ",".join("(?,?,?,?)" for _ in chunk),
            tuple(value for item in chunk for value in item),
        )


def _provider_ref_rows(
    evidence: ProposalEvidenceStore,
    proposal_id: str,
    candidate_digest: str | None,
    tree_oid: str | None,
) -> set[tuple[str, str, str]]:
    """Return ``(ref_kind, ref_key, provider_path)`` rows for one open proposal.

    Derived once when a proposal opens (or on index rebuild) so bounded provider
    custody GC and under-lock rechecks seek candidate builds and locks in O(1)
    without enumerating unrelated open proposals. Emits ``('incomplete', ...)``
    if a provider/line/procedure-bearing candidate cannot be inspected so GC
    fails closed.
    """

    from cruxible_client.contracts.dependencies import dependency_pins
    from cruxible_client.contracts.documents import parse_document
    from cruxible_client.contracts.errors import CruxibleError
    from cruxible_client.contracts.procedures.artifacts import parse_procedure
    from cruxible_client.contracts.procedures.line_specs import parse_line_spec
    from cruxible_client.contracts.providers import parse_provider, provider_path
    from cruxible_client.contracts.sources import SnapshotSourceSpec, parse_source
    from cruxible_core.proposals.candidate_review_summary import read_candidate_review_summary

    if candidate_digest is None or tree_oid is None:
        return {("incomplete", proposal_id, "")}
    summary = read_candidate_review_summary(evidence.candidates, candidate_digest)
    if (
        summary is not None
        and summary.member_roll
        and not any(
            prefix in summary.member_roll
            for prefix in ("providers/", "lines/", "procedures/", "documents/", "sources/")
        )
    ):
        return set()
    try:
        candidate = evidence.read_candidate(candidate_digest)
    except (ProposalIntegrityError, CruxibleError, ValueError, OSError):
        return {("incomplete", proposal_id, "")}
    provider_paths = tuple(
        member.path
        for member in candidate.members
        if member.path.startswith("providers/") and member.disposition != "delete"
    )
    pinner_paths = tuple(
        member.path
        for member in candidate.members
        if member.path.startswith(("lines/", "procedures/")) and member.disposition != "delete"
    )
    document_paths = tuple(
        member.path
        for member in candidate.members
        if member.path.startswith("documents/") and member.disposition != "delete"
    )
    source_paths = tuple(
        member.path
        for member in candidate.members
        if member.path.startswith("sources/") and member.disposition != "delete"
    )
    if not provider_paths and not pinner_paths and not document_paths and not source_paths:
        return set()
    if evidence.transport is None:
        return {("incomplete", proposal_id, "")}
    needed_paths = tuple(
        dict.fromkeys((*provider_paths, *pinner_paths, *document_paths, *source_paths))
    )
    try:
        blobs = evidence.transport.blobs_at(tree_oid, needed_paths)
        provider_blobs: dict[str, bytes] = {}
        for path in provider_paths:
            raw = blobs.get(path)
            if raw is None:
                return {("incomplete", proposal_id, "")}
            provider_blobs[path] = raw
        pinned_paths: set[str] = set()
        for path in pinner_paths:
            raw = blobs.get(path)
            if raw is None:
                return {("incomplete", proposal_id, "")}
            artifact: Any = (
                parse_line_spec(raw, path=path)
                if path.startswith("lines/")
                else parse_procedure(raw, path=path)
            )
            if artifact.lifecycle.state != "live":
                continue
            for pin in dependency_pins(artifact):
                target = pin.target.qualified
                if target.startswith("Provider:"):
                    pinned_paths.add(provider_path(target.removeprefix("Provider:")))
        extra_paths = tuple(sorted(pinned_paths - set(provider_blobs)))
        if extra_paths:
            extra_blobs = evidence.transport.blobs_at(tree_oid, extra_paths)
            for path in extra_paths:
                raw = extra_blobs.get(path)
                if raw is None:
                    return {("incomplete", proposal_id, "")}
                provider_blobs[path] = raw
        from cruxible_core.providers.cas_code import provider_cas_digests

        refs: set[tuple[str, str, str]] = set()
        for path in document_paths:
            raw = blobs.get(path)
            if raw is None:
                return {("incomplete", proposal_id, "")}
            doc = parse_document(raw, path=path)
            refs.add(("cas", doc.body_digest, path))
        for path in source_paths:
            raw = blobs.get(path)
            if raw is None:
                return {("incomplete", proposal_id, "")}
            src = parse_source(raw, path=path)
            if isinstance(src.spec, SnapshotSourceSpec):
                refs.add(("cas", src.spec.body_digest, path))
        for path, raw in provider_blobs.items():
            provider = parse_provider(raw, path=path)
            refs.add(("build", provider.identity.name, path))
            runtime = getattr(provider, "runtime_artifact", None)
            local_env = getattr(runtime, "local_env", None)
            if local_env is not None:
                lock_sha = str(local_env.lock_sha256)
                if lock_sha:
                    normalized = f"sha256:{lock_sha.removeprefix('sha256:')}"
                    refs.add(("lock", normalized, path))
            else:
                dist = getattr(runtime, "distribution", None)
                dist_lock = getattr(dist, "lock_sha256", None)
                if isinstance(dist_lock, str) and dist_lock:
                    normalized = f"sha256:{dist_lock.removeprefix('sha256:')}"
                    refs.add(("lock", normalized, path))
            for cas_digest in provider_cas_digests(provider):
                refs.add(("cas", cas_digest, path))
        return refs
    except (ProposalIntegrityError, CruxibleError, ValueError, KeyError, OSError):
        return {("incomplete", proposal_id, "")}


def _claim_slots(
    evidence: ProposalEvidenceStore, candidate_digest: str | None, tree_oid: str | None
) -> set[tuple[str, str]]:
    """(Subject path, predicate) for each Claim member of one candidate: O(its members).

    Read once, when its proposal opens (or the index rebuilds), from the candidate
    record and the Claim blobs of the tree it was evaluated into.
    """

    from cruxible_client.contracts.claims import parse_claim

    if candidate_digest is None or tree_oid is None or evidence.transport is None:
        return set()
    try:
        candidate = evidence.read_candidate(candidate_digest)
    except ProposalIntegrityError:
        # Partial evidence (its candidate not written yet, or unreadable): no rows
        # now; the publication that writes the candidate puts this proposal again.
        return set()
    paths = [member.path for member in candidate.members if member.path.startswith("claims/")]
    if not paths:
        return set()
    slots = set()
    for path, content in evidence.transport.blobs_at(tree_oid, paths).items():
        statement = parse_claim(content, path=path).statement
        slots.add((statement.subject.artifact_path, statement.predicate))
    return slots


def _accepted_sequence(connection: sqlite3.Connection, candidate_digest: str | None) -> int | None:
    if candidate_digest is None or not _has_history(connection):
        return None
    row = connection.execute(
        "SELECT min(sequence) FROM accepted_generations WHERE candidate_digest=?",
        (candidate_digest,),
    ).fetchone()
    return None if row is None else row[0]


def _has_history(connection: sqlite3.Connection) -> bool:
    return (
        connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='accepted_generations'"
        ).fetchone()
        is not None
    )


def refresh_acceptance(connection: sqlite3.Connection, *, from_sequence: int) -> None:
    """Recompute acceptance for rows a history sync from `from_sequence` changed.

    Runs inside the history writer's transaction, after it has rewritten every
    generation at or past `from_sequence` and dropped any past its head: rows
    whose candidate one of those generations settled, and rows that named one of
    them, are the only ones whose acceptance can differ. Only a changed value
    is written, so a sync that settled nothing leaves the file untouched. A
    table not yet on the current schema is skipped; it rebuilds before any use.
    """

    if _schema_rows(connection) != _EXPECTED_SCHEMA:
        return
    # Rows history had settled at or past `from_sequence`: a rewind may reopen them.
    settled_before = {
        row[0]
        for row in connection.execute(
            "SELECT proposal_id FROM proposals WHERE accepted_sequence>=?", (from_sequence,)
        )
    }
    acceptance = (
        "(SELECT min(g.sequence) FROM accepted_generations g "
        "WHERE g.candidate_digest=proposals.candidate_digest)"
    )
    connection.execute(
        f"UPDATE proposals SET accepted_sequence={acceptance} "
        "WHERE (candidate_digest IN (SELECT candidate_digest FROM accepted_generations "
        "WHERE sequence>=? AND candidate_digest IS NOT NULL) OR accepted_sequence>=?) "
        f"AND accepted_sequence IS NOT {acceptance}",
        (from_sequence, from_sequence),
    )
    # A settled proposal is no longer pending: drop its Subject and provider-ref rows.
    connection.execute(
        "DELETE FROM proposal_subjects WHERE proposal_id IN "
        "(SELECT proposal_id FROM proposals WHERE accepted_sequence>=?)",
        (from_sequence,),
    )
    connection.execute(
        "DELETE FROM proposal_provider_refs WHERE proposal_id IN "
        "(SELECT proposal_id FROM proposals WHERE accepted_sequence>=?)",
        (from_sequence,),
    )
    if (
        settled_before
        and connection.execute(
            f"SELECT 1 FROM proposals WHERE accepted_sequence IS NULL AND proposal_id IN "
            f"({','.join('?' for _ in settled_before)}) LIMIT 1",
            tuple(settled_before),
        ).fetchone()
    ):
        # History rewound past a settlement: the reopened proposal's Subject rows
        # come from its candidate, which only the proposal writer reads. Clearing
        # progress makes the next proposal read reconstruct the index once.
        connection.execute("DELETE FROM proposal_progress")


def close_working_database(
    path: Path, connections: list[sqlite3.Connection], proof: dict[str, Any]
) -> None:
    """One owner finalizer; no component finalizers race a WAL checkpoint.

    The proof contains values only, never its owner or a bound callback. A
    graceful close may checkpoint SQLite/WAL bytes. Verify the old binding,
    acquire exclusive SQLite ownership, and publish the checkpoint's physical
    identity before releasing that ownership. Unexpected changes stay untrusted.
    """
    from cruxible_core.indexes.history.history_index import working_file_stamp

    descriptor = None
    root = Path(proof["root"]) if proof else None
    valid = False
    marker = None
    try:
        if root is not None and root.is_dir():
            descriptor = os.open(
                root / ".proposal-source.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600
            )
            # Decide on the lock file actually opened, not on its pathname: the
            # name can resolve to another file between a check and the open.
            # Inside this thread's own section for it nothing can be certified;
            # close uncertified and leave the old checkpoint for the next reader.
            opened = os.fstat(descriptor)
            if (opened.st_dev, opened.st_ino) in _held_source_locks():
                return
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            marker = ProposalIndex._marker(root)
            directories = [
                root / name for name in ("proposals", "evaluations", "candidates", "withdrawals")
            ]
            inventory = [
                [st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns]
                for directory in directories
                if not directory.is_symlink()
                for st in (directory.stat(),)
            ]
            stamp = working_file_stamp(path)
            valid = (
                marker is not None
                and marker == proof.get("marker")
                and marker.get("clean") is True
                and marker.get("database_stamp") == (list(stamp) if stamp else None)
                and marker.get("inventory") == inventory
            )
            if valid:
                assert marker is not None
                active = next(
                    (connection for connection in reversed(connections) if _is_open(connection)),
                    None,
                )
                if active is None:
                    valid = False
                else:
                    progress = active.execute(
                        "SELECT source_epoch,verified_sequence,source_root FROM proposal_progress"
                    ).fetchall()
                    valid = progress == [(marker["epoch"], marker["sequence"], str(root))]
        last = next(
            (connection for connection in reversed(connections) if _is_open(connection)), None
        )
        for connection in connections:
            if connection is not last:
                connection.close()
        if valid and last is not None and root is not None and marker is not None:
            # EXCLUSIVE mode retains ownership after COMMIT. No other SQLite
            # writer can change the checked bytes between this lock acquisition,
            # the WAL checkpoint, and publishing its new physical identity.
            last.execute("PRAGMA busy_timeout=0")
            if last.execute("PRAGMA locking_mode=EXCLUSIVE").fetchone() != ("exclusive",):
                return
            last.execute("BEGIN EXCLUSIVE")
            if working_file_stamp(path) != stamp or ProposalIndex._marker(root) != marker:
                return
            last.commit()
            checkpoint = last.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            after = working_file_stamp(path)
            if (
                checkpoint is not None
                and checkpoint[0] == 0
                and after is not None
                and stamp is not None
                and after[:2] == stamp[:2]
            ):
                after_inventory = [
                    [st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns]
                    for directory in directories
                    if not directory.is_symlink()
                    for st in (directory.stat(),)
                ]
                if marker["inventory"] == after_inventory:
                    marker["database_stamp"] = after
                    ProposalIndex._write_marker(root, marker)
            # Never refresh the marker after releasing exclusive ownership.
            # Empty WAL removal carries no bytes; any other close-time or later
            # mutation leaves a different stamp and requires reconstruction.
    except (OSError, sqlite3.DatabaseError, ProposalIntegrityError):
        # Cleanup cannot certify a changed or unavailable source. Retain its
        # old checkpoint so the next reader must reconstruct.
        pass
    finally:
        for connection in connections:
            connection.close()
        connections.clear()
        if descriptor is not None:
            os.close(descriptor)


def _is_open(connection: sqlite3.Connection) -> bool:
    try:
        connection.execute("SELECT 1")
        return True
    except sqlite3.ProgrammingError:
        return False
