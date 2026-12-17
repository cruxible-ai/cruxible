"""Bounded, shared, observable ephemeral historical projection coordinator.

Reconstructs evicted historical coordinates on demand without mutating the
retained MVCC database (``projection.sqlite3``) or retained manifests. All
ephemeral assembly and binding lives behind this module's coordinator boundary
so 0.8 MVCC/W1B piece-stack retirement and direct ledger reads can replace the
backend in one place without touching retained MVCC serving or retention.

Design guarantees (``dev.law/bounded-historical-projection-builds``):
- Build only for a previously verified accepted coordinate when retained state
  cannot serve the read; healthy head and retained reads never enter here.
- By default (``direct_ledger_exact_lookups=True``), eligible cold/evicted exact
  historical lookups route directly to the bounded direct-ledger path with zero
  full projection builds, while wide/general historical queries use bounded
  ephemeral reconstruction with single-flight sharing and automatic bounded
  direct-ledger fallback on memory or temporary byte budget refusal.
- Concurrent readers of the same compatible snapshot share one in-flight build
  and one materialized read-only ephemeral snapshot while preserving instance,
  compiler, trust and per-caller access boundaries.
- Active distinct builds, waiter counts, wait duration, atomically reserved
  temporary bytes (including staging, publication overhead, and in-flight
  deletion), conservative working-set estimates (base + amplified tree +
  history + CAS promotion outputs + retained citation envelopes + SQLite
  in-memory journal/temp/cache) with explicit per-input bounds, and optional
  short-lived idle cache bytes are bounded and accounted separately. The
  working-set estimate is a conservative admission and mid-build bound, not a
  hard ceiling on process RSS; measured process RSS is reported separately.
- A single oversized build is refused pre-read or mid-build and cannot bypass
  limits.
- Temporary directories, OS descriptors, piece holds and associated in-process
  metadata (trusted stamps and verified piece memos) are cleaned up on success,
  cancellation, timeout, failure, abandonment, eviction and shutdown.
"""

from __future__ import annotations

import errno
import fcntl
import os
import secrets
import shutil
import sqlite3
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import structlog

from cruxible_client.contracts.errors import (
    ProjectionFormatError,
    ReadRefusalError,
)
from cruxible_core.compiler.assembler import ProjectionAssembler
from cruxible_core.compiler.projection_tree import TreeReadLimits
from cruxible_core.indexes.projection import (
    AcceptedCoordinate,
    AcceptedProjectionCoordinate,
)
from cruxible_core.indexes.sqlite import (
    ProjectionEvicted,
    ProjectionHandle,
    bind_projection,
    forget_ephemeral_directory_metadata,
)

logger = structlog.get_logger(__name__)

#: Filename for the per-ephemeral-directory shared flock held while owned live.
EPHEMERAL_LOCK_FILE = ".ephemeral.lock"

#: Prefix of ephemeral historical projection directories under ``projections/``.
EPHEMERAL_DIR_PREFIX = ".stage-ephemeral-"

#: Private pre-rename creation prefix so ``.stage-ephemeral-*`` never exists unlocked.
_INIT_DIR_PREFIX = ".init-ephemeral-"

#: Grace period in seconds before an unlocked ``.init-ephemeral-*`` dir is treated as crashed.
_INIT_ORPHAN_GRACE_SECONDS = 60.0

#: Minimum SQLite page size assumed when validating sub-page budgets before opening SQLite.
_MIN_SQLITE_PAGE_BYTES = 4096

#: Reserved headroom per build for manifest JSON, source-authenticated.json, and lock metadata.
_PUBLICATION_OVERHEAD_BYTES = 32 * 1024

#: Minimum feasible temporary budget required to stage and publish any SQLite projection.
_MIN_FEASIBLE_BUILD_BYTES = _PUBLICATION_OVERHEAD_BYTES + _MIN_SQLITE_PAGE_BYTES

#: Empirically calibrated working-set memory multiplier over raw registered tree bytes.
#: Two-size tracemalloc probes measured ~8.5-9x peak Python allocation relative to raw
#: tree bytes during parse_normalize + sqlite_load; 10x provides a conservative upper bound.
_TREE_MEMORY_AMPLIFICATION = 10

#: Conservative JSON parse + canonical normalization multiplier for CAS-backed payloads
#: (promotion outputs and transient Capture envelope parsing).
_CAS_JSON_MEMORY_AMPLIFICATION = 10

#: Estimated working-set memory per generation for accepted-coordinate maps and history index.
_PER_GENERATION_MEMORY_BYTES = 1024

#: Base working-set overhead per build for SQLite schema compilation and Python runtime structures.
_BASE_BUILD_MEMORY_BYTES = 2 * 1024 * 1024

#: Fixed per-envelope retained metadata overhead (summary tuple, conflict groups, SQLite index
#: entries, and optional section/timestamp backlink cache) across distinct Capture envelopes.
_PER_CITATION_ENVELOPE_OVERHEAD_BYTES = 2048

#: Per-connection SQLite page cache ceiling enforced via ``PRAGMA cache_size = -2048`` (2 MiB).
_SQLITE_PAGE_CACHE_BYTES = 2 * 1024 * 1024

#: Minimum baseline SQLite database footprint for the compiled schema tables and indexes.
_MIN_SQLITE_DB_BASE_BYTES = 512 * 1024

#: Conservative SQLite database expansion ratios relative to raw tree and retained citation bytes.
_SQLITE_DB_TREE_MULTIPLIER = 2
_SQLITE_DB_CITATION_MULTIPLIER = 2

#: Conservative multiplier over SQLite database bytes for ``PRAGMA journal_mode = MEMORY``
#: (rollback journal, ~1x) plus ``PRAGMA temp_store = MEMORY`` (temp B-trees/sorts, ~1x).
_SQLITE_TEMP_AND_JOURNAL_MULTIPLIER = 2

#: Maximum recent observability events retained in memory per coordinator.
_MAX_RECENT_EVENTS = 64

_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_CLOEXEC = getattr(os, "O_CLOEXEC", 0)


@dataclass(frozen=True)
class HistoricalProjectionBudget:
    """Resource bounds for ephemeral historical projection reconstruction."""

    #: Maximum distinct evicted coordinates building concurrently.
    max_active_builds: int = 2
    #: Maximum readers allowed to wait for in-flight builds or build slots.
    max_waiters: int = 16
    #: Maximum wall-clock seconds one reader may wait before typed refusal.
    wait_timeout_seconds: float = 30.0
    #: Maximum total temporary bytes across reserved/active staging, active snapshots,
    #: in-flight deletions, and short-lived idle cache.
    max_temp_bytes: int = 128 * 1024 * 1024
    #: Hard single-build ceiling (SQLite piece + staging + publication overhead).
    max_single_build_bytes: int = 64 * 1024 * 1024
    #: Conservative single-build working-set memory estimate ceiling (base + amplified tree +
    #: history + CAS promotion outputs + retained citation data + SQLite memory journal/temp/cache).
    #: This is a conservative admission/mid-build estimate, not a hard process RSS ceiling.
    max_build_memory_bytes: int = 512 * 1024 * 1024
    #: Explicit per-input byte limit for a single CAS-backed ExhaustPromotion output checked
    #: before reading or parsing the body.
    max_promotion_output_bytes: int = 16 * 1024 * 1024
    #: Explicit per-input byte limit for a single CAS Capture envelope checked before reading
    #: or parsing the envelope.
    max_citation_envelope_bytes: int = 4 * 1024 * 1024
    #: Explicit ceiling on cumulative retained citation data accumulated across distinct
    #: Capture envelopes within one build.
    max_retained_citation_bytes: int = 32 * 1024 * 1024
    #: Short-lived idle cache byte cap across sequential pages/lookups (0 disables caching).
    cache_max_bytes: int = 64 * 1024 * 1024
    #: Short-lived idle cache entry cap (0 disables caching).
    cache_max_entries: int = 4
    #: Idle time-to-live in seconds before a cached ephemeral snapshot is reaped.
    cache_ttl_seconds: float = 15.0
    #: When True (production default), eligible cold/evicted exact historical
    #: lookups route directly to the bounded direct-ledger path without building
    #: a full ephemeral projection piece, while wide/general historical queries
    #: still use bounded ephemeral reconstruction with single-flight sharing and
    #: automatic bounded direct-ledger fallback on memory/temp budget refusal.
    direct_ledger_exact_lookups: bool = True
    #: When True, ALL evicted historical reads (including wide/general queries
    #: and SQL) skip ephemeral projection builds and use the bounded
    #: direct-ledger path directly (zero temp piece files).
    prefer_direct_ledger: bool = False

    def __post_init__(self) -> None:
        if self.max_active_builds < 1:
            raise ValueError("max_active_builds must be >= 1")
        if self.max_waiters < 0:
            raise ValueError("max_waiters must be >= 0")
        if self.wait_timeout_seconds <= 0:
            raise ValueError("wait_timeout_seconds must be > 0")
        if self.max_temp_bytes < 1:
            raise ValueError("max_temp_bytes must be >= 1")
        if self.max_single_build_bytes < 1:
            raise ValueError("max_single_build_bytes must be >= 1")
        if self.max_build_memory_bytes < 1:
            raise ValueError("max_build_memory_bytes must be >= 1")
        if self.max_promotion_output_bytes < 1:
            raise ValueError("max_promotion_output_bytes must be >= 1")
        if self.max_citation_envelope_bytes < 1:
            raise ValueError("max_citation_envelope_bytes must be >= 1")
        if self.max_retained_citation_bytes < 1:
            raise ValueError("max_retained_citation_bytes must be >= 1")
        if self.cache_max_bytes < 0:
            raise ValueError("cache_max_bytes must be >= 0")
        if self.cache_max_entries < 0:
            raise ValueError("cache_max_entries must be >= 0")
        if self.cache_ttl_seconds < 0:
            raise ValueError("cache_ttl_seconds must be >= 0")

    @property
    def effective_single_build_bytes(self) -> int:
        return min(self.max_single_build_bytes, self.max_temp_bytes)

    @property
    def effective_cache_bytes(self) -> int:
        if self.cache_max_bytes <= 0 or self.cache_max_entries <= 0 or self.cache_ttl_seconds <= 0:
            return 0
        return min(self.cache_max_bytes, self.max_temp_bytes)


def estimate_sqlite_memory_bytes(
    *,
    tree_bytes: int,
    promotion_output_bytes: int = 0,
    retained_citation_bytes: int = 0,
    sqlite_db_bytes: int = 0,
    extra_sqlite_memory_bytes: int = 0,
) -> int:
    """Conservative estimate of SQLite page cache, memory journal, temp B-tree, and staging."""

    estimated_db_bytes = max(
        _MIN_SQLITE_DB_BASE_BYTES,
        max(0, tree_bytes) * _SQLITE_DB_TREE_MULTIPLIER
        + max(0, retained_citation_bytes) * _SQLITE_DB_CITATION_MULTIPLIER
        + max(0, promotion_output_bytes),
        max(0, sqlite_db_bytes),
    )
    return (
        _SQLITE_PAGE_CACHE_BYTES
        + estimated_db_bytes * _SQLITE_TEMP_AND_JOURNAL_MULTIPLIER
        + max(0, extra_sqlite_memory_bytes)
    )


def estimate_build_memory_bytes(
    *,
    tree_bytes: int,
    history_generations: int,
    promotion_output_bytes: int = 0,
    retained_citation_bytes: int = 0,
    sqlite_db_bytes: int = 0,
    extra_sqlite_memory_bytes: int = 0,
) -> int:
    """Conservative working-set memory estimate for admission and mid-build gating.

    Accounts for base runtime overhead, amplified Git tree parsing, history
    coordinate maps, CAS-backed promotion outputs, retained citation data across
    distinct Capture envelopes, SQLite's in-memory rollback journal, temp store,
    page cache, and any concurrently resident in-memory logical staging database
    and row copies. This is a conservative estimate, not a hard RSS limit.
    """

    sqlite_mem = estimate_sqlite_memory_bytes(
        tree_bytes=tree_bytes,
        promotion_output_bytes=promotion_output_bytes,
        retained_citation_bytes=retained_citation_bytes,
        sqlite_db_bytes=sqlite_db_bytes,
        extra_sqlite_memory_bytes=extra_sqlite_memory_bytes,
    )
    return (
        _BASE_BUILD_MEMORY_BYTES
        + max(0, tree_bytes) * _TREE_MEMORY_AMPLIFICATION
        + max(0, history_generations) * _PER_GENERATION_MEMORY_BYTES
        + max(0, promotion_output_bytes) * _CAS_JSON_MEMORY_AMPLIFICATION
        + max(0, retained_citation_bytes)
        + sqlite_mem
    )


@dataclass(frozen=True)
class HistoricalSnapshotKey:
    """Exact compatibility key preserving instance, repository, coordinate and compiler."""

    instance_id: str
    publication_directory: str
    repository_path: str
    git_object_format: str
    git_oid: str
    semantic_root: str
    generation_root: str
    compiler_digest: str
    schema_version: int

    @classmethod
    def for_coordinate(
        cls,
        directory: Path,
        coordinate: AcceptedProjectionCoordinate,
    ) -> HistoricalSnapshotKey:
        try:
            pub = str(directory.resolve(strict=True))
        except OSError:
            pub = str(directory)
        try:
            repo = str(Path(coordinate.repository_path).resolve(strict=True))
        except OSError:
            repo = coordinate.repository_path
        return cls(
            instance_id=coordinate.instance_id,
            publication_directory=pub,
            repository_path=repo,
            git_object_format=coordinate.git_object_format,
            git_oid=coordinate.git_oid,
            semantic_root=coordinate.semantic_root,
            generation_root=coordinate.generation_root,
            compiler_digest=coordinate.compiler.rule_digest,
            schema_version=coordinate.compiler.schema_version,
        )


@dataclass(frozen=True)
class HistoricalBuildEvent:
    """One observable historical projection build or reuse record.

    ``estimated_memory_bytes`` and ``estimated_sqlite_memory_bytes`` report the
    conservative admission/mid-build estimate, strictly distinct from
    ``measured_process_rss_bytes`` (an OS process high-water mark observation).
    """

    reason: str
    instance_id: str
    git_oid: str
    outcome: str
    wall_ms: float
    tree_bytes: int
    estimated_memory_bytes: int
    staging_peak_bytes: int
    piece_bytes: int
    active_builds: int
    cached_bytes: int
    detail: str | None = None
    promotion_output_bytes: int = 0
    retained_citation_bytes: int = 0
    estimated_sqlite_memory_bytes: int = 0
    measured_process_rss_bytes: int | None = None


@dataclass(frozen=True)
class HistoricalBuildStats:
    """Point-in-time observability counters for historical projection builds."""

    active_builds: int
    peak_active_builds: int
    active_waiters: int
    peak_waiters: int
    active_snapshots: int
    cached_snapshots: int
    active_staging_bytes: int
    reserved_staging_bytes: int
    deleting_temp_bytes: int
    active_snapshot_bytes: int
    cached_bytes: int
    total_temp_bytes: int
    peak_temp_bytes: int
    peak_staging_bytes: int
    peak_cache_bytes: int
    peak_build_tree_bytes: int
    peak_estimated_memory_bytes: int
    builds_started: int
    builds_completed: int
    builds_failed: int
    builds_refused_busy: int
    builds_refused_timeout: int
    builds_refused_temp_budget: int
    builds_refused_memory_budget: int
    inflight_shares: int
    active_reuses: int
    cache_hits: int
    cache_evictions_ttl: int
    cache_evictions_lru: int
    cache_evictions_explicit: int
    recent_events: tuple[HistoricalBuildEvent, ...]
    peak_promotion_output_bytes: int = 0
    peak_retained_citation_bytes: int = 0
    peak_estimated_sqlite_memory_bytes: int = 0
    last_measured_process_rss_bytes: int | None = None
    direct_ledger_reads: int = 0
    direct_ledger_fallbacks: int = 0
    direct_ledger_refusals: int = 0


@dataclass
class _SnapshotEntry:
    """One materialized read-only ephemeral snapshot on disk."""

    key: HistoricalSnapshotKey
    ephemeral_dir: Path
    manifest_path: Path
    lock_fd: int | None
    byte_size: int
    tree_bytes: int
    estimated_memory_bytes: int
    created_monotonic: float
    last_used_monotonic: float
    promotion_output_bytes: int = 0
    retained_citation_bytes: int = 0
    estimated_sqlite_memory_bytes: int = 0
    refcount: int = 0
    pending_waiters: int = 0
    invalidated: bool = False
    removed: bool = False


@dataclass
class _InFlightBuild:
    """Coordination state for one active distinct-coordinate build."""

    key: HistoricalSnapshotKey
    ephemeral_dir: Path
    lock_fd: int | None
    started_monotonic: float
    reason: str
    condition: threading.Condition
    waiters: int = 0
    reserved_bytes: int = 0
    staging_bytes: int = 0
    peak_staging_bytes: int = 0
    tree_bytes: int = 0
    promotion_output_bytes: int = 0
    retained_citation_bytes: int = 0
    estimated_sqlite_memory_bytes: int = 0
    estimated_memory_bytes: int = 0
    done: bool = False
    entry: _SnapshotEntry | None = None
    error: BaseException | None = None
    invalidate_on_complete: bool = False


def _directory_size(path: Path) -> int:
    """Return total file bytes under ``path``; ignore only vanished staging entries."""

    def onerror(error: OSError) -> None:
        if not isinstance(error, FileNotFoundError):
            raise error

    total = 0
    for root, _dirs, files in os.walk(path, onerror=onerror):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except FileNotFoundError:
                continue
    return total


def _create_locked_ephemeral_dir(directory: Path, ephemeral_dir: Path) -> int:
    """Atomically publish ``ephemeral_dir`` already holding ``LOCK_SH`` on ``.ephemeral.lock``.

    Creates a private ``.init-ephemeral-*`` directory first, acquires ``LOCK_SH`` on
    its lock file using ``O_NOFOLLOW``, and renames it into ``ephemeral_dir``. No
    ``.stage-ephemeral-*`` directory ever exists without an active liveness lock.
    """

    init_dir = directory / f"{_INIT_DIR_PREFIX}{secrets.token_hex(12)}"
    init_dir.mkdir(mode=0o700)
    fd: int | None = None
    try:
        lock_path = init_dir / EPHEMERAL_LOCK_FILE
        fd = os.open(
            lock_path,
            os.O_RDWR | os.O_CREAT | os.O_EXCL | _NOFOLLOW | _CLOEXEC,
            0o600,
        )
        fcntl.flock(fd, fcntl.LOCK_SH)
        os.rename(init_dir, ephemeral_dir)
        return fd
    except BaseException:
        _close_fd(fd)
        shutil.rmtree(init_dir, ignore_errors=True)
        raise


def _close_fd(fd: int | None) -> None:
    if fd is not None:
        try:
            os.close(fd)
        except OSError:
            pass


def _cleanup_ephemeral_directory(ephemeral_dir: Path, lock_fd: int | None = None) -> bool:
    """Close the descriptor once and confirm removal before releasing any byte charge."""

    try:
        forget_ephemeral_directory_metadata(ephemeral_dir)
    finally:
        _close_fd(lock_fd)
        try:
            shutil.rmtree(ephemeral_dir, ignore_errors=True)
        finally:
            forget_ephemeral_directory_metadata(ephemeral_dir)
    try:
        ephemeral_dir.lstat()
    except FileNotFoundError:
        return True
    return False


def _is_sqlite_full(exc: BaseException) -> bool:
    # A failed savepoint rollback can mask SQLITE_FULL in __context__.
    pending = [exc]
    seen: set[int] = set()
    while pending:
        error = pending.pop()
        if id(error) in seen:
            continue
        seen.add(id(error))
        if isinstance(error, sqlite3.Error) and (
            getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL
            or getattr(error, "sqlite_errorname", None) == "SQLITE_FULL"
            or "database or disk is full" in str(error).lower()
        ):
            return True
        if error.__cause__ is not None:
            pending.append(error.__cause__)
        if error.__context__ is not None:
            pending.append(error.__context__)
    return False


def _refusal_busy(*, active_builds: int, waiters: int, max_waiters: int) -> ReadRefusalError:
    return ReadRefusalError(
        "cruxible.read.historical_build_busy",
        f"historical projection build queue is saturated ({active_builds} active builds, "
        f"{waiters}/{max_waiters} waiters)",
        http_status=503,
        repair_line=(
            "Retry after in-flight historical reads complete, or omit at to read a "
            "retained or current head coordinate"
        ),
        context={
            "retryable": True,
            "limit_kind": "max_waiters",
            "active_builds": active_builds,
            "waiters": waiters,
            "max_waiters": max_waiters,
        },
    )


def _refusal_wait_timeout(
    *, timeout_seconds: float, active_builds: int, stage: str
) -> ReadRefusalError:
    return ReadRefusalError(
        "cruxible.read.historical_build_wait_timeout",
        f"timed out after {timeout_seconds:.3g}s waiting for {stage} "
        f"({active_builds} active historical builds)",
        http_status=503,
        repair_line=(
            "Retry the historical read once current builds finish, or omit at to read "
            "a retained or current head coordinate"
        ),
        context={
            "retryable": True,
            "limit_kind": "wait_timeout_seconds",
            "timeout_seconds": timeout_seconds,
            "active_builds": active_builds,
            "stage": stage,
        },
    )


def _refusal_temp_budget(
    *,
    observed_bytes: int,
    limit_bytes: int,
    single_build: bool,
    detail: str | None = None,
) -> ReadRefusalError:
    scope = "single historical projection build" if single_build else "temporary historical builds"
    suffix = f" ({detail})" if detail else ""
    repair = (
        "Use a retained or current head coordinate, or raise the historical temporary "
        "build byte budget for this coordinate"
        if single_build
        else "Retry after active historical reads finish and release temporary space, or "
        "omit at to read a retained or current head coordinate"
    )
    return ReadRefusalError(
        "cruxible.read.historical_build_temp_budget_exceeded",
        f"{scope} exceeded the temporary byte budget "
        f"({observed_bytes} bytes > {limit_bytes} bytes){suffix}",
        http_status=503,
        repair_line=repair,
        context={
            "retryable": not single_build,
            "limit_kind": "max_single_build_bytes" if single_build else "max_temp_bytes",
            "observed_bytes": observed_bytes,
            "limit_bytes": limit_bytes,
            "single_build": single_build,
        },
    )


def _refusal_memory_budget(
    *,
    observed_bytes: int,
    limit_bytes: int,
    limit_kind: str = "max_build_memory_bytes",
    detail: str | None = None,
) -> ReadRefusalError:
    suffix = f" ({detail})" if detail else ""
    return ReadRefusalError(
        "cruxible.read.historical_build_memory_budget_exceeded",
        f"historical projection build exceeded the estimated memory or input budget "
        f"({observed_bytes} bytes > {limit_bytes} bytes){suffix}",
        http_status=503,
        repair_line=(
            "Use a retained or current head coordinate, or raise the historical build "
            "memory or input budget for this instance"
        ),
        context={
            "retryable": False,
            "limit_kind": limit_kind,
            "observed_bytes": observed_bytes,
            "estimated_bytes": observed_bytes,
            "limit_bytes": limit_bytes,
        },
    )


def _stat_cas_size(digest: str, bodies: Any) -> int | None:
    """Return on-disk CAS byte length via stat without reading or hashing bytes, if supported."""

    file_identity_fn = getattr(bodies, "file_identity", None)
    if not callable(file_identity_fn):
        return None
    ident = file_identity_fn(digest)
    if ident is None:
        return None
    return max(0, int(ident[2]))


class _HistoricalBuildInputGuard:
    """Enforces per-input and cumulative CAS/citation working-set limits for one build."""

    def __init__(
        self,
        coordinator: HistoricalProjectionCoordinator,
        build: _InFlightBuild,
        *,
        history_generations: int,
    ) -> None:
        self._coordinator = coordinator
        self._build = build
        self._budget = coordinator.budget
        self._history_generations = history_generations
        self._promotion_output_bytes = 0
        self._retained_citation_bytes = 0
        self._extra_sqlite_memory_bytes = 0
        self._seen_citation_digests: set[str] = set()

    @property
    def promotion_output_bytes(self) -> int:
        return self._promotion_output_bytes

    @property
    def retained_citation_bytes(self) -> int:
        return self._retained_citation_bytes

    @property
    def extra_sqlite_memory_bytes(self) -> int:
        return self._extra_sqlite_memory_bytes

    def record_extra_sqlite_memory(self, observed_bytes: int) -> int:
        self._extra_sqlite_memory_bytes = max(
            self._extra_sqlite_memory_bytes, max(0, int(observed_bytes))
        )
        return self._extra_sqlite_memory_bytes

    def _record_estimates(
        self,
        *,
        promotion_output_bytes: int,
        retained_citation_bytes: int,
        sqlite_est: int,
        mem_est: int,
    ) -> None:
        with self._coordinator._lock:
            self._build.promotion_output_bytes = max(
                self._build.promotion_output_bytes, promotion_output_bytes
            )
            self._build.retained_citation_bytes = max(
                self._build.retained_citation_bytes, retained_citation_bytes
            )
            self._build.estimated_sqlite_memory_bytes = max(
                self._build.estimated_sqlite_memory_bytes, sqlite_est
            )
            self._build.estimated_memory_bytes = max(self._build.estimated_memory_bytes, mem_est)
            self._coordinator._peak_promotion_output_bytes = max(
                self._coordinator._peak_promotion_output_bytes,
                self._build.promotion_output_bytes,
            )
            self._coordinator._peak_retained_citation_bytes = max(
                self._coordinator._peak_retained_citation_bytes,
                self._build.retained_citation_bytes,
            )
            self._coordinator._peak_estimated_sqlite_memory_bytes = max(
                self._coordinator._peak_estimated_sqlite_memory_bytes,
                self._build.estimated_sqlite_memory_bytes,
            )
            self._coordinator._peak_estimated_memory_bytes = max(
                self._coordinator._peak_estimated_memory_bytes,
                self._build.estimated_memory_bytes,
            )

    def _refuse(
        self,
        *,
        observed_bytes: int,
        limit_bytes: int,
        limit_kind: str,
        detail: str,
    ) -> None:
        with self._coordinator._lock:
            self._coordinator._builds_refused_memory_budget += 1
        raise _refusal_memory_budget(
            observed_bytes=observed_bytes,
            limit_bytes=limit_bytes,
            limit_kind=limit_kind,
            detail=detail,
        )

    def before_document_metadata(self, digest: str, bodies: Any) -> None:
        file_identity_fn = getattr(bodies, "file_identity", None)
        if not callable(file_identity_fn):
            return
        ident = file_identity_fn(digest)
        if ident is None:
            return
        verified_identity_fn = getattr(bodies, "verified_identity", None)
        if callable(verified_identity_fn) and verified_identity_fn(digest) == ident:
            return
        byte_length = max(0, int(ident[2]))
        base_est = estimate_build_memory_bytes(
            tree_bytes=self._build.tree_bytes,
            history_generations=self._history_generations,
            promotion_output_bytes=self._promotion_output_bytes,
            retained_citation_bytes=self._retained_citation_bytes,
            extra_sqlite_memory_bytes=self._extra_sqlite_memory_bytes,
        )
        projected_mem = base_est + byte_length
        sqlite_est = estimate_sqlite_memory_bytes(
            tree_bytes=self._build.tree_bytes,
            promotion_output_bytes=self._promotion_output_bytes,
            retained_citation_bytes=self._retained_citation_bytes,
            extra_sqlite_memory_bytes=self._extra_sqlite_memory_bytes,
        )
        self._record_estimates(
            promotion_output_bytes=self._promotion_output_bytes,
            retained_citation_bytes=self._retained_citation_bytes,
            sqlite_est=sqlite_est,
            mem_est=projected_mem,
        )
        if projected_mem > self._budget.max_build_memory_bytes:
            self._refuse(
                observed_bytes=projected_mem,
                limit_bytes=self._budget.max_build_memory_bytes,
                limit_kind="max_build_memory_bytes",
                detail=(
                    f"unverified Document body ({byte_length} bytes) would push estimated "
                    "working memory over cap during metadata verification"
                ),
            )

    def before_promotion_output(self, digest: str, bodies: Any) -> None:
        byte_length = _stat_cas_size(digest, bodies)
        if byte_length is None:
            return
        if byte_length > self._budget.max_promotion_output_bytes:
            self._refuse(
                observed_bytes=byte_length,
                limit_bytes=self._budget.max_promotion_output_bytes,
                limit_kind="max_promotion_output_bytes",
                detail=(
                    f"CAS promotion output {digest[:19]} ({byte_length} bytes) exceeds "
                    "per-input limit before read/parse"
                ),
            )
        projected_promo = self._promotion_output_bytes + byte_length
        sqlite_est = estimate_sqlite_memory_bytes(
            tree_bytes=self._build.tree_bytes,
            promotion_output_bytes=projected_promo,
            retained_citation_bytes=self._retained_citation_bytes,
            extra_sqlite_memory_bytes=self._extra_sqlite_memory_bytes,
        )
        projected_mem = estimate_build_memory_bytes(
            tree_bytes=self._build.tree_bytes,
            history_generations=self._history_generations,
            promotion_output_bytes=projected_promo,
            retained_citation_bytes=self._retained_citation_bytes,
            extra_sqlite_memory_bytes=self._extra_sqlite_memory_bytes,
        )
        self._record_estimates(
            promotion_output_bytes=projected_promo,
            retained_citation_bytes=self._retained_citation_bytes,
            sqlite_est=sqlite_est,
            mem_est=projected_mem,
        )
        if projected_mem > self._budget.max_build_memory_bytes:
            self._refuse(
                observed_bytes=projected_mem,
                limit_bytes=self._budget.max_build_memory_bytes,
                limit_kind="max_build_memory_bytes",
                detail=(
                    f"CAS promotion output {digest[:19]} ({byte_length} bytes) pushes "
                    "estimated working memory over cap before read/parse"
                ),
            )

    def after_promotion_output_read(self, digest: str, byte_length: int) -> None:
        size = max(0, int(byte_length))
        if size > self._budget.max_promotion_output_bytes:
            self._refuse(
                observed_bytes=size,
                limit_bytes=self._budget.max_promotion_output_bytes,
                limit_kind="max_promotion_output_bytes",
                detail=(
                    f"CAS promotion output {digest[:19]} ({size} bytes) exceeds "
                    "per-input limit before parse"
                ),
            )
        self._promotion_output_bytes += size
        sqlite_est = estimate_sqlite_memory_bytes(
            tree_bytes=self._build.tree_bytes,
            promotion_output_bytes=self._promotion_output_bytes,
            retained_citation_bytes=self._retained_citation_bytes,
            extra_sqlite_memory_bytes=self._extra_sqlite_memory_bytes,
        )
        mem_est = estimate_build_memory_bytes(
            tree_bytes=self._build.tree_bytes,
            history_generations=self._history_generations,
            promotion_output_bytes=self._promotion_output_bytes,
            retained_citation_bytes=self._retained_citation_bytes,
            extra_sqlite_memory_bytes=self._extra_sqlite_memory_bytes,
        )
        self._record_estimates(
            promotion_output_bytes=self._promotion_output_bytes,
            retained_citation_bytes=self._retained_citation_bytes,
            sqlite_est=sqlite_est,
            mem_est=mem_est,
        )
        if mem_est > self._budget.max_build_memory_bytes:
            self._refuse(
                observed_bytes=mem_est,
                limit_bytes=self._budget.max_build_memory_bytes,
                limit_kind="max_build_memory_bytes",
                detail=(
                    f"CAS promotion output {digest[:19]} ({size} bytes) pushes "
                    "estimated working memory over cap before parse"
                ),
            )

    def before_citation_envelope(self, digest: str, bodies: Any) -> None:
        byte_length = _stat_cas_size(digest, bodies)
        if byte_length is None:
            return
        if byte_length > self._budget.max_citation_envelope_bytes:
            self._refuse(
                observed_bytes=byte_length,
                limit_bytes=self._budget.max_citation_envelope_bytes,
                limit_kind="max_citation_envelope_bytes",
                detail=(
                    f"CAS capture envelope {digest[:19]} ({byte_length} bytes) exceeds "
                    "per-input limit before read/parse"
                ),
            )
        added = (
            0
            if digest in self._seen_citation_digests
            else byte_length + _PER_CITATION_ENVELOPE_OVERHEAD_BYTES
        )
        projected_retained = self._retained_citation_bytes + added
        sqlite_est = estimate_sqlite_memory_bytes(
            tree_bytes=self._build.tree_bytes,
            promotion_output_bytes=self._promotion_output_bytes,
            retained_citation_bytes=projected_retained,
            extra_sqlite_memory_bytes=self._extra_sqlite_memory_bytes,
        )
        projected_mem = (
            estimate_build_memory_bytes(
                tree_bytes=self._build.tree_bytes,
                history_generations=self._history_generations,
                promotion_output_bytes=self._promotion_output_bytes,
                retained_citation_bytes=projected_retained,
                extra_sqlite_memory_bytes=self._extra_sqlite_memory_bytes,
            )
            + byte_length * _CAS_JSON_MEMORY_AMPLIFICATION
        )
        self._record_estimates(
            promotion_output_bytes=self._promotion_output_bytes,
            retained_citation_bytes=projected_retained,
            sqlite_est=sqlite_est,
            mem_est=projected_mem,
        )
        if projected_retained > self._budget.max_retained_citation_bytes:
            self._refuse(
                observed_bytes=projected_retained,
                limit_bytes=self._budget.max_retained_citation_bytes,
                limit_kind="max_retained_citation_bytes",
                detail=(
                    f"retained citation data across {len(self._seen_citation_digests) + 1} "
                    "distinct Capture envelopes exceeds retained citation limit before read/parse"
                ),
            )
        if projected_mem > self._budget.max_build_memory_bytes:
            sqlite_note = (
                f" with {self._extra_sqlite_memory_bytes} bytes in-memory SQLite staging"
                if self._extra_sqlite_memory_bytes > 0
                else ""
            )
            self._refuse(
                observed_bytes=projected_mem,
                limit_bytes=self._budget.max_build_memory_bytes,
                limit_kind="max_build_memory_bytes",
                detail=(
                    f"CAS capture envelope {digest[:19]} ({byte_length} bytes){sqlite_note} "
                    "pushes estimated working memory over cap before read/parse"
                ),
            )

    def record_retained_citation_envelope(self, digest: str, byte_length: int) -> None:
        size = max(0, int(byte_length))
        if size > self._budget.max_citation_envelope_bytes:
            self._refuse(
                observed_bytes=size,
                limit_bytes=self._budget.max_citation_envelope_bytes,
                limit_kind="max_citation_envelope_bytes",
                detail=(
                    f"CAS capture envelope {digest[:19]} ({size} bytes) exceeds "
                    "per-input limit before parse"
                ),
            )
        if digest not in self._seen_citation_digests:
            self._seen_citation_digests.add(digest)
            self._retained_citation_bytes += size + _PER_CITATION_ENVELOPE_OVERHEAD_BYTES
        sqlite_est = estimate_sqlite_memory_bytes(
            tree_bytes=self._build.tree_bytes,
            promotion_output_bytes=self._promotion_output_bytes,
            retained_citation_bytes=self._retained_citation_bytes,
            extra_sqlite_memory_bytes=self._extra_sqlite_memory_bytes,
        )
        mem_est = (
            estimate_build_memory_bytes(
                tree_bytes=self._build.tree_bytes,
                history_generations=self._history_generations,
                promotion_output_bytes=self._promotion_output_bytes,
                retained_citation_bytes=self._retained_citation_bytes,
                extra_sqlite_memory_bytes=self._extra_sqlite_memory_bytes,
            )
            + size * _CAS_JSON_MEMORY_AMPLIFICATION
        )
        self._record_estimates(
            promotion_output_bytes=self._promotion_output_bytes,
            retained_citation_bytes=self._retained_citation_bytes,
            sqlite_est=sqlite_est,
            mem_est=mem_est,
        )
        if self._retained_citation_bytes > self._budget.max_retained_citation_bytes:
            self._refuse(
                observed_bytes=self._retained_citation_bytes,
                limit_bytes=self._budget.max_retained_citation_bytes,
                limit_kind="max_retained_citation_bytes",
                detail=(
                    f"retained citation data across {len(self._seen_citation_digests)} "
                    "distinct Capture envelopes exceeds retained citation limit"
                ),
            )
        if mem_est > self._budget.max_build_memory_bytes:
            sqlite_note = (
                f" with {self._extra_sqlite_memory_bytes} bytes in-memory SQLite staging"
                if self._extra_sqlite_memory_bytes > 0
                else ""
            )
            self._refuse(
                observed_bytes=mem_est,
                limit_bytes=self._budget.max_build_memory_bytes,
                limit_kind="max_build_memory_bytes",
                detail=(
                    f"retained citation data ({self._retained_citation_bytes} bytes){sqlite_note} "
                    "pushes estimated working memory over cap"
                ),
            )


class HistoricalProjectionCoordinator:
    """Process-scoped coordinator for bounded ephemeral historical projections."""

    def __init__(
        self,
        *,
        budget: HistoricalProjectionBudget | None = None,
        clock: Callable[[], float] = time.monotonic,
        on_fallback_notice: Callable[[str], None] | None = None,
    ) -> None:
        self._budget = budget or HistoricalProjectionBudget()
        self._clock = clock
        self._on_fallback_notice = on_fallback_notice
        self._use_real_timer = clock is time.monotonic
        self._lock = threading.Lock()
        self._slot_cond = threading.Condition(self._lock)
        self._inflight: dict[HistoricalSnapshotKey, _InFlightBuild] = {}
        self._active_direct_builds = 0
        # OrderedDict preserves LRU order for idle cached entries (oldest at front).
        self._ready: OrderedDict[HistoricalSnapshotKey, _SnapshotEntry] = OrderedDict()
        # Every live unremoved entry (including invalidated ones still held by active
        # readers after a replacement build took their key in _ready).
        self._entries: dict[int, _SnapshotEntry] = {}
        self._live_dirs: set[Path] = set()
        # Bytes belonging to directories currently undergoing physical deletion outside lock.
        self._deleting_bytes = 0
        self._failed_cleanups: dict[Path, int] = {}
        self._closed = False
        self._expiry_timer: threading.Timer | None = None

        # Observability counters (mutated under self._lock).
        self._active_waiters = 0
        self._peak_active_builds = 0
        self._peak_waiters = 0
        self._peak_temp_bytes = 0
        self._peak_staging_bytes = 0
        self._peak_cache_bytes = 0
        self._peak_build_tree_bytes = 0
        self._peak_promotion_output_bytes = 0
        self._peak_retained_citation_bytes = 0
        self._peak_estimated_sqlite_memory_bytes = 0
        self._peak_estimated_memory_bytes = 0
        self._last_measured_process_rss_bytes: int | None = None
        self._builds_started = 0
        self._builds_completed = 0
        self._builds_failed = 0
        self._builds_refused_busy = 0
        self._builds_refused_timeout = 0
        self._builds_refused_temp_budget = 0
        self._builds_refused_memory_budget = 0
        self._inflight_shares = 0
        self._active_reuses = 0
        self._cache_hits = 0
        self._cache_evictions_ttl = 0
        self._cache_evictions_lru = 0
        self._cache_evictions_explicit = 0
        self._direct_ledger_reads = 0
        self._direct_ledger_fallbacks = 0
        self._direct_ledger_refusals = 0
        self._recent_events: deque[HistoricalBuildEvent] = deque(maxlen=_MAX_RECENT_EVENTS)

    @property
    def budget(self) -> HistoricalProjectionBudget:
        return self._budget

    def stats(self) -> HistoricalBuildStats:
        """Return a consistent snapshot of active/peak counters and recent events."""

        to_clean: list[tuple[Path, int | None, int]] = []
        with self._lock:
            now = self._clock()
            to_clean.extend(self._sweep_expired_locked(now))
            staging, reserved, deleting, active_snap, cached = self._byte_breakdown_locked()
            active_snaps = sum(
                1 for e in self._entries.values() if e.refcount > 0 or e.pending_waiters > 0
            )
            cached_snaps = sum(
                1 for e in self._entries.values() if e.refcount == 0 and e.pending_waiters == 0
            )
            result = HistoricalBuildStats(
                active_builds=self._active_build_count_locked(),
                peak_active_builds=self._peak_active_builds,
                active_waiters=self._active_waiters,
                peak_waiters=self._peak_waiters,
                active_snapshots=active_snaps,
                cached_snapshots=cached_snaps,
                active_staging_bytes=staging,
                reserved_staging_bytes=reserved,
                deleting_temp_bytes=deleting,
                active_snapshot_bytes=active_snap,
                cached_bytes=cached,
                total_temp_bytes=reserved + deleting + active_snap + cached,
                peak_temp_bytes=self._peak_temp_bytes,
                peak_staging_bytes=self._peak_staging_bytes,
                peak_cache_bytes=self._peak_cache_bytes,
                peak_build_tree_bytes=self._peak_build_tree_bytes,
                peak_estimated_memory_bytes=self._peak_estimated_memory_bytes,
                peak_promotion_output_bytes=self._peak_promotion_output_bytes,
                peak_retained_citation_bytes=self._peak_retained_citation_bytes,
                peak_estimated_sqlite_memory_bytes=self._peak_estimated_sqlite_memory_bytes,
                last_measured_process_rss_bytes=self._last_measured_process_rss_bytes,
                builds_started=self._builds_started,
                builds_completed=self._builds_completed,
                builds_failed=self._builds_failed,
                builds_refused_busy=self._builds_refused_busy,
                builds_refused_timeout=self._builds_refused_timeout,
                builds_refused_temp_budget=self._builds_refused_temp_budget,
                builds_refused_memory_budget=self._builds_refused_memory_budget,
                inflight_shares=self._inflight_shares,
                active_reuses=self._active_reuses,
                cache_hits=self._cache_hits,
                cache_evictions_ttl=self._cache_evictions_ttl,
                cache_evictions_lru=self._cache_evictions_lru,
                cache_evictions_explicit=self._cache_evictions_explicit,
                direct_ledger_reads=self._direct_ledger_reads,
                direct_ledger_fallbacks=self._direct_ledger_fallbacks,
                direct_ledger_refusals=self._direct_ledger_refusals,
                recent_events=tuple(self._recent_events),
            )
        self._perform_cleanups(to_clean)
        return result

    def is_live_directory(self, path: Path) -> bool:
        """Whether ``path`` is currently owned by this coordinator in this process."""

        with self._lock:
            return path in self._live_dirs

    def has_cached_snapshot(
        self, directory: Path, coordinate: AcceptedProjectionCoordinate
    ) -> bool:
        """Whether a live or idle-cached ephemeral snapshot already exists for ``coordinate``."""

        key = HistoricalSnapshotKey.for_coordinate(directory, coordinate)
        with self._lock:
            now = self._clock()
            existing = self._ready.get(key)
            if existing is None or existing.invalidated or existing.removed:
                return False
            if existing.refcount > 0 or existing.pending_waiters > 0:
                return True
            ttl = self._budget.cache_ttl_seconds
            return ttl > 0 and (now - existing.last_used_monotonic) < ttl

    def notify_direct_ledger_fallback(self, notice: str) -> None:
        """Invoke the optional notice hook before starting slow direct-ledger work."""

        callback = self._on_fallback_notice
        if callback is not None:
            callback(notice)

    def _active_build_count_locked(self) -> int:
        return len(self._inflight) + self._active_direct_builds

    @contextmanager
    def acquire_direct_ledger_slot(
        self,
        *,
        directory: Path,
        coordinate: AcceptedProjectionCoordinate,
        reason: str,
        cancel_event: threading.Event | None = None,
    ) -> Iterator[None]:
        """Acquire one shared concurrent-build admission slot for a direct-ledger read.

        Direct-ledger in-memory indexes share ``max_active_builds``, ``max_waiters``,
        and ``wait_timeout_seconds`` with ephemeral projection builds so concurrent
        reads cannot multiply resident in-memory SQLite working sets past the cap.
        """
        key = HistoricalSnapshotKey.for_coordinate(directory, coordinate)
        deadline = self._clock() + self._budget.wait_timeout_seconds
        acquired = False
        try:
            with self._lock:
                while self._active_build_count_locked() >= self._budget.max_active_builds:
                    now = self._clock()
                    remaining = deadline - now
                    if remaining <= 0:
                        self._builds_refused_timeout += 1
                        self._record_event_locked(
                            reason=reason,
                            key=key,
                            outcome="refused_timeout",
                            wall_ms=0.0,
                            tree_bytes=0,
                            estimated_memory_bytes=0,
                            staging_peak_bytes=0,
                            piece_bytes=0,
                            detail="timed out waiting for direct-ledger build slot",
                        )
                        raise _refusal_wait_timeout(
                            timeout_seconds=self._budget.wait_timeout_seconds,
                            active_builds=self._active_build_count_locked(),
                            stage="a historical build slot",
                        )
                    if self._active_waiters >= self._budget.max_waiters:
                        self._builds_refused_busy += 1
                        self._record_event_locked(
                            reason=reason,
                            key=key,
                            outcome="refused_busy",
                            wall_ms=0.0,
                            tree_bytes=0,
                            estimated_memory_bytes=0,
                            staging_peak_bytes=0,
                            piece_bytes=0,
                            detail="waiter queue saturated waiting for direct-ledger build slot",
                        )
                        raise _refusal_busy(
                            active_builds=self._active_build_count_locked(),
                            waiters=self._active_waiters,
                            max_waiters=self._budget.max_waiters,
                        )
                    self._active_waiters += 1
                    self._peak_waiters = max(self._peak_waiters, self._active_waiters)
                    try:
                        wait_slice = min(remaining, 0.05) if cancel_event is not None else remaining
                        self._slot_cond.wait(timeout=wait_slice)
                    finally:
                        self._active_waiters -= 1
                    if cancel_event is not None and cancel_event.is_set():
                        self._builds_refused_timeout += 1
                        raise _refusal_wait_timeout(
                            timeout_seconds=self._budget.wait_timeout_seconds,
                            active_builds=self._active_build_count_locked(),
                            stage="a historical build slot (cancelled)",
                        )
                self._active_direct_builds += 1
                self._peak_active_builds = max(
                    self._peak_active_builds, self._active_build_count_locked()
                )
                acquired = True
            yield
        finally:
            if acquired:
                with self._lock:
                    self._active_direct_builds -= 1
                    self._slot_cond.notify_all()

    def record_direct_ledger_event(
        self,
        *,
        directory: Path,
        coordinate: AcceptedProjectionCoordinate,
        reason: str,
        outcome: str,
        wall_ms: float = 0.0,
        scanned_bytes: int = 0,
        estimated_memory_bytes: int = 0,
        retained_citation_bytes: int = 0,
        estimated_sqlite_memory_bytes: int = 0,
        detail: str | None = None,
    ) -> None:
        """Record observability counters and event for one direct-ledger historical read."""

        key = HistoricalSnapshotKey.for_coordinate(directory, coordinate)
        with self._lock:
            if outcome == "direct_ledger":
                self._direct_ledger_reads += 1
            elif outcome == "direct_ledger_fallback":
                self._direct_ledger_reads += 1
                self._direct_ledger_fallbacks += 1
            elif outcome == "direct_ledger_refused":
                self._direct_ledger_refusals += 1
            self._peak_estimated_memory_bytes = max(
                self._peak_estimated_memory_bytes, estimated_memory_bytes
            )
            self._peak_retained_citation_bytes = max(
                self._peak_retained_citation_bytes, retained_citation_bytes
            )
            self._peak_estimated_sqlite_memory_bytes = max(
                self._peak_estimated_sqlite_memory_bytes, estimated_sqlite_memory_bytes
            )
            self._record_event_locked(
                reason=reason,
                key=key,
                outcome=outcome,
                wall_ms=wall_ms,
                tree_bytes=scanned_bytes,
                estimated_memory_bytes=estimated_memory_bytes,
                staging_peak_bytes=0,
                piece_bytes=0,
                detail=detail,
                retained_citation_bytes=retained_citation_bytes,
                estimated_sqlite_memory_bytes=estimated_sqlite_memory_bytes,
            )

    def sweep_expired(self) -> int:
        """Evict any idle cached ephemeral snapshots whose TTL has elapsed."""

        to_clean: list[tuple[Path, int | None, int]] = []
        with self._lock:
            self._retry_cleanups_locked(to_clean)
            now = self._clock()
            to_clean.extend(self._sweep_expired_locked(now))
            self._reschedule_expiry_timer_locked(now)
        self._perform_cleanups(to_clean)
        return len(to_clean)

    def clear(self, *, publication_directory: Path | None = None) -> int:
        """Evict all idle cached ephemeral snapshots (optionally scoped to one directory).

        Active snapshots and in-flight builds matching the scope are marked so
        they delete immediately once their last active reader closes rather than
        repopulating the idle cache.
        """

        pub_filter: str | None = None
        if publication_directory is not None:
            try:
                pub_filter = str(publication_directory.resolve(strict=True))
            except OSError:
                pub_filter = str(publication_directory)
        to_clean: list[tuple[Path, int | None, int]] = []
        with self._lock:
            self._retry_cleanups_locked(to_clean, pub_filter)
            for key, entry in list(self._ready.items()):
                if pub_filter is not None and key.publication_directory != pub_filter:
                    continue
                if entry.refcount == 0 and entry.pending_waiters == 0:
                    self._remove_ready_entry_locked(key, entry, to_clean)
                    self._cache_evictions_explicit += 1
                else:
                    entry.invalidated = True
            for key, build in self._inflight.items():
                if pub_filter is None or key.publication_directory == pub_filter:
                    build.invalidate_on_complete = True
            self._reschedule_expiry_timer_locked(self._clock())
        self._perform_cleanups(to_clean)
        return len(to_clean)

    def close(self) -> None:
        """Shut down the coordinator: evict idle cache and forbid future cache population."""

        to_clean: list[tuple[Path, int | None, int]] = []
        with self._lock:
            self._closed = True
            self._cancel_expiry_timer_locked()
            self._retry_cleanups_locked(to_clean)
            for key, entry in list(self._ready.items()):
                if entry.refcount == 0 and entry.pending_waiters == 0:
                    self._remove_ready_entry_locked(key, entry, to_clean)
                    self._cache_evictions_explicit += 1
                else:
                    entry.invalidated = True
            for build in self._inflight.values():
                build.invalidate_on_complete = True
            self._slot_cond.notify_all()
        self._perform_cleanups(to_clean)

    def sweep_orphaned_ephemeral_dirs(self, directory: Path) -> int:
        """Remove unowned, unlocked ``.stage-ephemeral-*`` and stale ``.init-ephemeral-*`` dirs."""

        if not directory.is_dir():
            return 0
        removed = 0
        wall_now = time.time()
        for entry in list(directory.iterdir()):
            if entry.is_symlink() or not entry.is_dir():
                continue
            name = entry.name
            if name.startswith(_INIT_DIR_PREFIX):
                try:
                    age = wall_now - entry.stat().st_mtime
                except OSError:
                    continue
                if age < _INIT_ORPHAN_GRACE_SECONDS:
                    continue
                lock_path = entry / EPHEMERAL_LOCK_FILE
                if self._try_lock_exclusive_and_remove(entry, lock_path):
                    removed += 1
                continue
            if not name.startswith(EPHEMERAL_DIR_PREFIX):
                continue
            if self.is_live_directory(entry):
                continue
            lock_path = entry / EPHEMERAL_LOCK_FILE
            if lock_path.exists():
                if self._try_lock_exclusive_and_remove(entry, lock_path):
                    removed += 1
            else:
                # Pre-patch legacy ephemeral dir without a lock file: verify no pin/piece is held.
                held = False
                for pattern in (".mvcc-pin-*.lock", "piece-*.sqlite"):
                    for child in entry.glob(pattern):
                        try:
                            pfd = os.open(child, os.O_RDONLY | _NOFOLLOW | _CLOEXEC)
                        except OSError:
                            continue
                        try:
                            fcntl.flock(pfd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        except OSError:
                            held = True
                        finally:
                            os.close(pfd)
                        if held:
                            break
                    if held:
                        break
                if not held and _cleanup_ephemeral_directory(entry):
                    removed += 1
        return removed

    @staticmethod
    def _try_lock_exclusive_and_remove(entry: Path, lock_path: Path) -> bool:
        try:
            fd = os.open(lock_path, os.O_RDWR | _NOFOLLOW | _CLOEXEC)
        except OSError:
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                return False
            return False
        try:
            return _cleanup_ephemeral_directory(entry, fd)
        except OSError:
            return False

    def bind_historical_projection(
        self,
        *,
        directory: Path,
        coordinate: AcceptedProjectionCoordinate,
        ledger: Any,
        bodies: Any,
        accepted_coordinates_by_sequence: Callable[[], dict[int, AcceptedCoordinate]],
        history_reader_factory: Callable[[AcceptedCoordinate], AbstractContextManager[Any]]
        | None = None,
        history_generations: int | None = None,
        reason: str = "evicted_historical_read",
        cancel_event: threading.Event | None = None,
    ) -> ProjectionHandle:
        """Return a verified, read-only ``ProjectionHandle`` for an evicted coordinate.

        Reuses an active or short-lived cached snapshot when compatible, joins an
        in-flight build for the same coordinate, or runs one bounded build.
        """

        key = HistoricalSnapshotKey.for_coordinate(directory, coordinate)
        deadline = self._clock() + self._budget.wait_timeout_seconds

        # Allow at most one retry if an externally vanished cached file forced
        # invalidation before bind completed (never unbounded retries).
        for _bind_attempt in range(2):
            entry, acquired_via = self._acquire_snapshot(
                key=key,
                # Cleanup retries and scoped clear must use the same physical path.
                directory=Path(key.publication_directory),
                coordinate=coordinate,
                ledger=ledger,
                bodies=bodies,
                accepted_coordinates_by_sequence=accepted_coordinates_by_sequence,
                history_reader_factory=history_reader_factory,
                history_generations=history_generations,
                reason=reason,
                deadline=deadline,
                cancel_event=cancel_event,
            )
            try:
                handle = bind_projection(entry.manifest_path, expected=coordinate)
            except ProjectionEvicted:
                self._release_entry(entry, invalidate=True)
                if acquired_via == "built" or _bind_attempt == 1:
                    raise
                continue
            except BaseException:
                self._release_entry(entry, invalidate=True)
                raise

            # Attach idempotent release hook onto the handle's shared _HandleResources
            # owner. Explicit close() runs it deterministically on the caller's thread;
            # abandonment enqueues _HandleResources onto the lock-free reaper queue so
            # GC finalizers never take any lock.
            released = False
            release_lock = threading.Lock()

            def _release_entry_once() -> None:
                nonlocal released
                with release_lock:
                    if released:
                        return
                    released = True
                self._release_entry(entry, invalidate=False)

            handle._ephemeral_release = _release_entry_once
            return handle

        raise ProjectionEvicted("ephemeral historical projection vanished before binding")

    def _acquire_snapshot(
        self,
        *,
        key: HistoricalSnapshotKey,
        directory: Path,
        coordinate: AcceptedProjectionCoordinate,
        ledger: Any,
        bodies: Any,
        accepted_coordinates_by_sequence: Callable[[], dict[int, AcceptedCoordinate]],
        history_reader_factory: Callable[[AcceptedCoordinate], AbstractContextManager[Any]] | None,
        history_generations: int | None,
        reason: str,
        deadline: float,
        cancel_event: threading.Event | None,
    ) -> tuple[_SnapshotEntry, str]:
        while True:
            to_clean: list[tuple[Path, int | None, int]] = []
            inflight_to_join: _InFlightBuild | None = None
            build_to_run: _InFlightBuild | None = None
            raise_exc: BaseException | None = None
            break_now = False
            chosen_entry: _SnapshotEntry | None = None
            chosen_via = ""

            with self._lock:
                now = self._clock()
                to_clean.extend(self._sweep_expired_locked(now))

                # 1. Fast path: already materialized (active or short-lived cache hit).
                existing = self._ready.get(key)
                if existing is not None and not existing.invalidated and not existing.removed:
                    was_idle = existing.refcount == 0 and existing.pending_waiters == 0
                    existing.refcount += 1
                    existing.last_used_monotonic = now
                    self._ready.move_to_end(key)
                    if was_idle:
                        self._cache_hits += 1
                        outcome = "cache_hit"
                    else:
                        self._active_reuses += 1
                        outcome = "active_reuse"
                    self._update_peaks_locked()
                    self._record_event_locked(
                        reason=reason,
                        key=key,
                        outcome=outcome,
                        wall_ms=0.0,
                        tree_bytes=existing.tree_bytes,
                        estimated_memory_bytes=existing.estimated_memory_bytes,
                        staging_peak_bytes=0,
                        piece_bytes=existing.byte_size,
                        promotion_output_bytes=existing.promotion_output_bytes,
                        retained_citation_bytes=existing.retained_citation_bytes,
                        estimated_sqlite_memory_bytes=existing.estimated_sqlite_memory_bytes,
                    )
                    chosen_entry = existing
                    chosen_via = outcome
                    break_now = True
                else:
                    # 2. In-flight single-flight join for the exact same snapshot key.
                    inflight = self._inflight.get(key)
                    if inflight is not None:
                        if self._active_waiters >= self._budget.max_waiters:
                            self._builds_refused_busy += 1
                            self._record_event_locked(
                                reason=reason,
                                key=key,
                                outcome="refused_busy",
                                wall_ms=0.0,
                                tree_bytes=0,
                                estimated_memory_bytes=0,
                                staging_peak_bytes=0,
                                piece_bytes=0,
                                detail="waiter queue saturated joining in-flight build",
                            )
                            raise_exc = _refusal_busy(
                                active_builds=self._active_build_count_locked(),
                                waiters=self._active_waiters,
                                max_waiters=self._budget.max_waiters,
                            )
                        else:
                            inflight.waiters += 1
                            self._active_waiters += 1
                            self._peak_waiters = max(self._peak_waiters, self._active_waiters)
                            inflight_to_join = inflight
                    # 3. Active distinct builds cap: wait for a build slot (bounded).
                    elif self._active_build_count_locked() >= self._budget.max_active_builds:
                        remaining = deadline - now
                        if remaining <= 0:
                            self._builds_refused_timeout += 1
                            self._record_event_locked(
                                reason=reason,
                                key=key,
                                outcome="refused_timeout",
                                wall_ms=0.0,
                                tree_bytes=0,
                                estimated_memory_bytes=0,
                                staging_peak_bytes=0,
                                piece_bytes=0,
                                detail="timed out waiting for distinct build slot",
                            )
                            raise_exc = _refusal_wait_timeout(
                                timeout_seconds=self._budget.wait_timeout_seconds,
                                active_builds=self._active_build_count_locked(),
                                stage="a historical build slot",
                            )
                        elif self._active_waiters >= self._budget.max_waiters:
                            self._builds_refused_busy += 1
                            self._record_event_locked(
                                reason=reason,
                                key=key,
                                outcome="refused_busy",
                                wall_ms=0.0,
                                tree_bytes=0,
                                estimated_memory_bytes=0,
                                staging_peak_bytes=0,
                                piece_bytes=0,
                                detail="waiter queue saturated waiting for build slot",
                            )
                            raise_exc = _refusal_busy(
                                active_builds=self._active_build_count_locked(),
                                waiters=self._active_waiters,
                                max_waiters=self._budget.max_waiters,
                            )
                        elif not to_clean:
                            # Pending deletions run outside the lock below. Drain them
                            # and retry admission before sleeping on a busy slot.
                            self._active_waiters += 1
                            self._peak_waiters = max(self._peak_waiters, self._active_waiters)
                            try:
                                wait_slice = (
                                    min(remaining, 0.05) if cancel_event is not None else remaining
                                )
                                self._slot_cond.wait(timeout=wait_slice)
                            finally:
                                self._active_waiters -= 1
                            if cancel_event is not None and cancel_event.is_set():
                                self._builds_refused_timeout += 1
                                raise_exc = _refusal_wait_timeout(
                                    timeout_seconds=self._budget.wait_timeout_seconds,
                                    active_builds=self._active_build_count_locked(),
                                    stage="a historical build slot (cancelled)",
                                )
                    else:
                        # 4. Atomic temporary-byte reservation:
                        #    First evict idle cache entries if needed so their physical
                        #    deletion completes before reserving space.
                        single_limit = self._budget.effective_single_build_bytes
                        if single_limit < _MIN_FEASIBLE_BUILD_BYTES:
                            self._builds_refused_temp_budget += 1
                            self._record_event_locked(
                                reason=reason,
                                key=key,
                                outcome="refused_temp_budget",
                                wall_ms=0.0,
                                tree_bytes=0,
                                estimated_memory_bytes=0,
                                staging_peak_bytes=0,
                                piece_bytes=0,
                                detail=(
                                    "single-build budget smaller than minimum SQLite page "
                                    "and publication overhead"
                                ),
                            )
                            raise_exc = _refusal_temp_budget(
                                observed_bytes=_MIN_FEASIBLE_BUILD_BYTES,
                                limit_bytes=single_limit,
                                single_build=True,
                                detail=(
                                    "budget smaller than minimum SQLite page "
                                    "and publication overhead"
                                ),
                            )
                        else:
                            _st, reserved, deleting, active_snap, cached = (
                                self._byte_breakdown_locked()
                            )
                            available_now = (
                                self._budget.max_temp_bytes
                                - reserved
                                - deleting
                                - active_snap
                                - cached
                            )
                            if available_now < single_limit and cached > 0:
                                # Evict idle cache entries and physically delete outside lock
                                # before re-entering the loop to claim the freed capacity.
                                self._evict_cache_for_bytes_locked(single_limit, to_clean)
                            if not to_clean:
                                available = (
                                    self._budget.max_temp_bytes
                                    - reserved
                                    - deleting
                                    - active_snap
                                    - cached
                                )
                                reserve = min(single_limit, available)
                                if reserve < _MIN_FEASIBLE_BUILD_BYTES:
                                    self._builds_refused_temp_budget += 1
                                    self._record_event_locked(
                                        reason=reason,
                                        key=key,
                                        outcome="refused_temp_budget",
                                        wall_ms=0.0,
                                        tree_bytes=0,
                                        estimated_memory_bytes=0,
                                        staging_peak_bytes=0,
                                        piece_bytes=0,
                                        detail="insufficient unreserved temporary bytes",
                                    )
                                    raise_exc = _refusal_temp_budget(
                                        observed_bytes=(
                                            reserved
                                            + deleting
                                            + active_snap
                                            + cached
                                            + _MIN_FEASIBLE_BUILD_BYTES
                                        ),
                                        limit_bytes=self._budget.max_temp_bytes,
                                        single_build=False,
                                        detail=(
                                            "active historical builds occupy the temporary "
                                            "byte budget"
                                        ),
                                    )
                                else:
                                    ephemeral_dir = (
                                        directory / f"{EPHEMERAL_DIR_PREFIX}{secrets.token_hex(12)}"
                                    )
                                    build_to_run = _InFlightBuild(
                                        key=key,
                                        ephemeral_dir=ephemeral_dir,
                                        lock_fd=None,
                                        started_monotonic=now,
                                        reason=reason,
                                        condition=threading.Condition(self._lock),
                                        reserved_bytes=reserve,
                                        invalidate_on_complete=self._closed,
                                    )
                                    self._inflight[key] = build_to_run
                                    self._live_dirs.add(ephemeral_dir)
                                    self._builds_started += 1
                                    self._peak_active_builds = max(
                                        self._peak_active_builds,
                                        self._active_build_count_locked(),
                                    )
                                    self._update_peaks_locked()

            self._perform_cleanups(to_clean)

            if break_now:
                assert chosen_entry is not None
                return chosen_entry, chosen_via

            if raise_exc is not None:
                raise raise_exc

            if inflight_to_join is not None:
                return self._wait_for_inflight(
                    inflight_to_join,
                    reason=reason,
                    deadline=deadline,
                    cancel_event=cancel_event,
                )

            if build_to_run is not None:
                entry = self._execute_build(
                    build=build_to_run,
                    directory=directory,
                    coordinate=coordinate,
                    ledger=ledger,
                    bodies=bodies,
                    accepted_coordinates_by_sequence=accepted_coordinates_by_sequence,
                    history_reader_factory=history_reader_factory,
                    history_generations=history_generations,
                    cancel_event=cancel_event,
                )
                return entry, "built"

            # Woke from slot wait or completed physical cache eviction; re-check state.

    def _wait_for_inflight(
        self,
        inflight: _InFlightBuild,
        *,
        reason: str,
        deadline: float,
        cancel_event: threading.Event | None,
    ) -> tuple[_SnapshotEntry, str]:
        timed_out = False
        cancelled = False
        handed_off = False
        wait_succeeded = False
        to_clean: list[tuple[Path, int | None, int]] = []
        started_wait = self._clock()
        try:
            with self._lock:
                try:
                    while not inflight.done:
                        if cancel_event is not None and cancel_event.is_set():
                            cancelled = True
                            break
                        remaining = deadline - self._clock()
                        if remaining <= 0:
                            timed_out = True
                            break
                        wait_slice = min(remaining, 0.05) if cancel_event is not None else remaining
                        inflight.condition.wait(timeout=wait_slice)
                    wait_succeeded = True
                finally:
                    inflight.waiters -= 1
                    self._active_waiters -= 1
                    entry = inflight.entry
                    if entry is not None:
                        # Always convert our pending_waiters slot even on BaseException
                        # from Condition.wait() so no interrupted waiter can strand an entry.
                        entry.pending_waiters = max(0, entry.pending_waiters - 1)
                        if wait_succeeded and not timed_out and not cancelled and not entry.removed:
                            entry.refcount += 1
                            entry.last_used_monotonic = self._clock()
                            if self._ready.get(entry.key) is entry:
                                self._ready.move_to_end(entry.key)
                            self._inflight_shares += 1
                            self._record_event_locked(
                                reason=reason,
                                key=entry.key,
                                outcome="inflight_shared",
                                wall_ms=(self._clock() - started_wait) * 1000.0,
                                tree_bytes=entry.tree_bytes,
                                estimated_memory_bytes=entry.estimated_memory_bytes,
                                staging_peak_bytes=0,
                                piece_bytes=entry.byte_size,
                                promotion_output_bytes=entry.promotion_output_bytes,
                                retained_citation_bytes=entry.retained_citation_bytes,
                                estimated_sqlite_memory_bytes=entry.estimated_sqlite_memory_bytes,
                            )
                            handed_off = True
                        elif entry.refcount == 0 and entry.pending_waiters == 0:
                            self._maybe_retire_idle_entry_locked(entry, to_clean)

                if handed_off:
                    assert inflight.entry is not None
                    return inflight.entry, "inflight_shared"

                if timed_out or cancelled:
                    self._builds_refused_timeout += 1
                    self._record_event_locked(
                        reason=reason,
                        key=inflight.key,
                        outcome="refused_timeout",
                        wall_ms=(self._clock() - started_wait) * 1000.0,
                        tree_bytes=0,
                        estimated_memory_bytes=0,
                        staging_peak_bytes=0,
                        piece_bytes=0,
                        detail="cancelled waiting for in-flight build"
                        if cancelled
                        else "timed out waiting for in-flight build",
                    )
                    raise _refusal_wait_timeout(
                        timeout_seconds=self._budget.wait_timeout_seconds,
                        active_builds=self._active_build_count_locked(),
                        stage="an in-flight historical projection build",
                    )

                assert inflight.error is not None
                raise inflight.error
        finally:
            self._perform_cleanups(to_clean)

    def _execute_build(
        self,
        *,
        build: _InFlightBuild,
        directory: Path,
        coordinate: AcceptedProjectionCoordinate,
        ledger: Any,
        bodies: Any,
        accepted_coordinates_by_sequence: Callable[[], dict[int, AcceptedCoordinate]],
        history_reader_factory: Callable[[AcceptedCoordinate], AbstractContextManager[Any]] | None,
        history_generations: int | None,
        cancel_event: threading.Event | None,
    ) -> _SnapshotEntry:
        ephemeral_dir = build.ephemeral_dir
        lock_fd: int | None = None
        dir_created = False
        reserved_budget = build.reserved_bytes
        single_limit = self._budget.effective_single_build_bytes
        max_db_bytes = reserved_budget - _PUBLICATION_OVERHEAD_BYTES

        try:
            # 1. Pre-check declared Git tree + history-dependent working-set memory
            #    BEFORE creating temp dirs, reading blobs, or copying coordinate maps.
            if cancel_event is not None and cancel_event.is_set():
                raise _refusal_wait_timeout(
                    timeout_seconds=self._budget.wait_timeout_seconds,
                    active_builds=1,
                    stage="historical build start (cancelled)",
                )
            entries = ledger.list_tree_with_sizes(coordinate.git_oid)
            declared_tree_bytes = sum(max(0, int(e.size or 0)) for e in entries)
            gen_count = max(0, int(history_generations or 0))
            estimated_sqlite = estimate_sqlite_memory_bytes(tree_bytes=declared_tree_bytes)
            estimated_mem = estimate_build_memory_bytes(
                tree_bytes=declared_tree_bytes, history_generations=gen_count
            )
            memory_limit = self._budget.max_build_memory_bytes
            with self._lock:
                build.tree_bytes = declared_tree_bytes
                build.estimated_sqlite_memory_bytes = estimated_sqlite
                build.estimated_memory_bytes = estimated_mem
                self._peak_build_tree_bytes = max(self._peak_build_tree_bytes, declared_tree_bytes)
                self._peak_estimated_sqlite_memory_bytes = max(
                    self._peak_estimated_sqlite_memory_bytes, estimated_sqlite
                )
                self._peak_estimated_memory_bytes = max(
                    self._peak_estimated_memory_bytes, estimated_mem
                )
            if estimated_mem > memory_limit:
                with self._lock:
                    self._builds_refused_memory_budget += 1
                raise _refusal_memory_budget(
                    observed_bytes=estimated_mem,
                    limit_bytes=memory_limit,
                    detail=(
                        f"estimated working set ({declared_tree_bytes} tree bytes * "
                        f"{_TREE_MEMORY_AMPLIFICATION} + {gen_count} generations + "
                        f"{estimated_sqlite} SQLite journal/temp/cache + base) "
                        f"exceeds memory cap"
                    ),
                )

            if max_db_bytes < _MIN_SQLITE_PAGE_BYTES:
                with self._lock:
                    self._builds_refused_temp_budget += 1
                raise _refusal_temp_budget(
                    observed_bytes=_MIN_FEASIBLE_BUILD_BYTES,
                    limit_bytes=reserved_budget,
                    single_build=(reserved_budget == single_limit),
                    detail="reserved budget smaller than SQLite page and publication overhead",
                )

            # 2. Materialize accepted coordinate map and check its length against memory cap.
            coords_by_seq = accepted_coordinates_by_sequence()
            actual_gen_count = max(gen_count, len(coords_by_seq))
            if actual_gen_count != gen_count:
                estimated_mem = estimate_build_memory_bytes(
                    tree_bytes=declared_tree_bytes, history_generations=actual_gen_count
                )
                with self._lock:
                    build.estimated_memory_bytes = estimated_mem
                    self._peak_estimated_memory_bytes = max(
                        self._peak_estimated_memory_bytes, estimated_mem
                    )
                if estimated_mem > memory_limit:
                    with self._lock:
                        self._builds_refused_memory_budget += 1
                    raise _refusal_memory_budget(
                        observed_bytes=estimated_mem,
                        limit_bytes=memory_limit,
                        detail=(
                            f"history-dependent coordinate map ({actual_gen_count} "
                            "generations) exceeds memory cap"
                        ),
                    )

            # 3. Atomically create & lock ephemeral dir (never visible unlocked to orphan sweep).
            lock_fd = _create_locked_ephemeral_dir(directory, ephemeral_dir)
            dir_created = True
            with self._lock:
                build.lock_fd = lock_fd

            input_guard = _HistoricalBuildInputGuard(
                self, build, history_generations=actual_gen_count
            )

            def _check_progress(stage: str, observed_bytes: int) -> None:
                if cancel_event is not None and cancel_event.is_set():
                    raise _refusal_wait_timeout(
                        timeout_seconds=self._budget.wait_timeout_seconds,
                        active_builds=1,
                        stage=f"historical build {stage} (cancelled)",
                    )
                if stage == "tree_loaded":
                    loaded_sqlite = estimate_sqlite_memory_bytes(tree_bytes=observed_bytes)
                    loaded_est = estimate_build_memory_bytes(
                        tree_bytes=observed_bytes, history_generations=actual_gen_count
                    )
                    with self._lock:
                        build.tree_bytes = max(build.tree_bytes, observed_bytes)
                        build.estimated_sqlite_memory_bytes = max(
                            build.estimated_sqlite_memory_bytes, loaded_sqlite
                        )
                        build.estimated_memory_bytes = max(build.estimated_memory_bytes, loaded_est)
                        self._peak_build_tree_bytes = max(
                            self._peak_build_tree_bytes, build.tree_bytes
                        )
                        self._peak_estimated_sqlite_memory_bytes = max(
                            self._peak_estimated_sqlite_memory_bytes,
                            build.estimated_sqlite_memory_bytes,
                        )
                        self._peak_estimated_memory_bytes = max(
                            self._peak_estimated_memory_bytes, build.estimated_memory_bytes
                        )
                    if loaded_est > memory_limit:
                        with self._lock:
                            self._builds_refused_memory_budget += 1
                        raise _refusal_memory_budget(
                            observed_bytes=loaded_est,
                            limit_bytes=memory_limit,
                            detail="loaded historical tree working set exceeds memory cap",
                        )
                    return

                if stage == "sqlite_memory":
                    peak_extra = input_guard.record_extra_sqlite_memory(observed_bytes)
                    sqlite_est = estimate_sqlite_memory_bytes(
                        tree_bytes=build.tree_bytes,
                        promotion_output_bytes=input_guard.promotion_output_bytes,
                        retained_citation_bytes=input_guard.retained_citation_bytes,
                        extra_sqlite_memory_bytes=peak_extra,
                    )
                    mem_est = estimate_build_memory_bytes(
                        tree_bytes=build.tree_bytes,
                        history_generations=actual_gen_count,
                        promotion_output_bytes=input_guard.promotion_output_bytes,
                        retained_citation_bytes=input_guard.retained_citation_bytes,
                        extra_sqlite_memory_bytes=peak_extra,
                    )
                    with self._lock:
                        build.estimated_sqlite_memory_bytes = max(
                            build.estimated_sqlite_memory_bytes, sqlite_est
                        )
                        build.estimated_memory_bytes = max(build.estimated_memory_bytes, mem_est)
                        self._peak_estimated_sqlite_memory_bytes = max(
                            self._peak_estimated_sqlite_memory_bytes,
                            build.estimated_sqlite_memory_bytes,
                        )
                        self._peak_estimated_memory_bytes = max(
                            self._peak_estimated_memory_bytes, build.estimated_memory_bytes
                        )
                    if mem_est > memory_limit:
                        with self._lock:
                            self._builds_refused_memory_budget += 1
                        raise _refusal_memory_budget(
                            observed_bytes=mem_est,
                            limit_bytes=memory_limit,
                            detail=(
                                f"in-memory SQLite logical staging database and row copies "
                                f"({peak_extra} bytes) pushed estimated working "
                                f"memory over cap during {stage}"
                            ),
                        )
                    return

                # Staging / SQLite disk size check against this build's atomic reservation.
                current_dir_bytes = max(observed_bytes, _directory_size(ephemeral_dir))
                needed_for_stage = (
                    current_dir_bytes + _PUBLICATION_OVERHEAD_BYTES
                    if stage == "sqlite_loaded"
                    else current_dir_bytes
                )
                with self._lock:
                    build.staging_bytes = current_dir_bytes
                    build.peak_staging_bytes = max(build.peak_staging_bytes, current_dir_bytes)
                    self._update_peaks_locked()
                if needed_for_stage > reserved_budget:
                    with self._lock:
                        self._builds_refused_temp_budget += 1
                    raise _refusal_temp_budget(
                        observed_bytes=needed_for_stage,
                        limit_bytes=reserved_budget,
                        single_build=(reserved_budget == single_limit),
                        detail=f"exceeded reserved temporary budget during {stage}",
                    )

                # SQLite memory journal + temp B-tree + page cache + resident logical DB check.
                sqlite_est = estimate_sqlite_memory_bytes(
                    tree_bytes=build.tree_bytes,
                    promotion_output_bytes=input_guard.promotion_output_bytes,
                    retained_citation_bytes=input_guard.retained_citation_bytes,
                    sqlite_db_bytes=observed_bytes,
                    extra_sqlite_memory_bytes=input_guard.extra_sqlite_memory_bytes,
                )
                mem_est = estimate_build_memory_bytes(
                    tree_bytes=build.tree_bytes,
                    history_generations=actual_gen_count,
                    promotion_output_bytes=input_guard.promotion_output_bytes,
                    retained_citation_bytes=input_guard.retained_citation_bytes,
                    sqlite_db_bytes=observed_bytes,
                    extra_sqlite_memory_bytes=input_guard.extra_sqlite_memory_bytes,
                )
                with self._lock:
                    build.estimated_sqlite_memory_bytes = max(
                        build.estimated_sqlite_memory_bytes, sqlite_est
                    )
                    build.estimated_memory_bytes = max(build.estimated_memory_bytes, mem_est)
                    self._peak_estimated_sqlite_memory_bytes = max(
                        self._peak_estimated_sqlite_memory_bytes,
                        build.estimated_sqlite_memory_bytes,
                    )
                    self._peak_estimated_memory_bytes = max(
                        self._peak_estimated_memory_bytes, build.estimated_memory_bytes
                    )
                if mem_est > memory_limit:
                    with self._lock:
                        self._builds_refused_memory_budget += 1
                    raise _refusal_memory_budget(
                        observed_bytes=mem_est,
                        limit_bytes=memory_limit,
                        detail=(
                            f"SQLite memory journal and temp working set ({sqlite_est} bytes "
                            f"for {observed_bytes}-byte DB) pushed estimated working memory "
                            f"over cap during {stage}"
                        ),
                    )

            fixed_overhead = (
                _BASE_BUILD_MEMORY_BYTES
                + actual_gen_count * _PER_GENERATION_MEMORY_BYTES
                + _SQLITE_PAGE_CACHE_BYTES
            )
            tree_cap_small = (
                memory_limit
                - fixed_overhead
                - _MIN_SQLITE_DB_BASE_BYTES * _SQLITE_TEMP_AND_JOURNAL_MULTIPLIER
            ) // _TREE_MEMORY_AMPLIFICATION
            tree_cap_large = (memory_limit - fixed_overhead) // (
                _TREE_MEMORY_AMPLIFICATION
                + _SQLITE_DB_TREE_MULTIPLIER * _SQLITE_TEMP_AND_JOURNAL_MULTIPLIER
            )
            max_tree_allowed = max(1, min(tree_cap_small, tree_cap_large))
            tree_limits = TreeReadLimits(
                max_total_bytes=min(TreeReadLimits().max_total_bytes, max_tree_allowed)
            )

            # 4. Enter cutoff-bounded history reader as a context manager AND exit it
            #    (running its exit-time integrity checks) BEFORE publishing to waiters.
            with ExitStack() as stack:
                resolve_digest: Callable[[str], tuple[str, ...]] | None = None
                if history_reader_factory is not None:
                    at_coord = AcceptedCoordinate.from_internal(coordinate)
                    history_reader = stack.enter_context(history_reader_factory(at_coord))
                    digest_memo: dict[str, tuple[str, ...]] = {}

                    def _resolve_digest(digest: str) -> tuple[str, ...]:
                        found = digest_memo.get(digest)
                        if found is None:
                            found = history_reader.identities_for_digest(digest)
                            digest_memo[digest] = found
                        return found

                    resolve_digest = _resolve_digest

                assembler = ProjectionAssembler(
                    ledger,
                    accepted=coordinate,
                    publication_directory=ephemeral_dir,
                    bodies=bodies,
                    accepted_coordinates_by_sequence=coords_by_seq,
                    resolve_claim_digest=resolve_digest,
                    max_database_bytes=max_db_bytes,
                    on_stage_progress=_check_progress,
                    input_guard=input_guard,
                )
                request = assembler.request(
                    output_staging_directory=ephemeral_dir / ".stage-build"
                ).model_copy(update={"limits": tree_limits})
                try:
                    result = assembler.assemble(request)
                except BaseException as exc:
                    if _is_sqlite_full(exc):
                        observed = max(_directory_size(ephemeral_dir), max_db_bytes + 1)
                        with self._lock:
                            self._builds_refused_temp_budget += 1
                        raise _refusal_temp_budget(
                            observed_bytes=observed,
                            limit_bytes=reserved_budget,
                            single_build=(reserved_budget == single_limit),
                            detail="SQLite max_page_count ceiling hit during assembly",
                        ) from exc
                    if isinstance(exc, ProjectionFormatError) and "byte limit" in str(exc).lower():
                        with self._lock:
                            self._builds_refused_memory_budget += 1
                        raise _refusal_memory_budget(
                            observed_bytes=max(build.estimated_memory_bytes, memory_limit + 1),
                            limit_bytes=memory_limit,
                            detail=str(exc),
                        ) from exc
                    raise

            # History reader context has exited cleanly (integrity verified).
            final_bytes = _directory_size(ephemeral_dir)
            if final_bytes > reserved_budget:
                with self._lock:
                    self._builds_refused_temp_budget += 1
                raise _refusal_temp_budget(
                    observed_bytes=final_bytes,
                    limit_bytes=reserved_budget,
                    single_build=(reserved_budget == single_limit),
                    detail="completed build exceeded reserved temporary byte budget",
                )

            now = self._clock()
            wall_ms = (now - build.started_monotonic) * 1000.0
            measured_rss = result.instrumentation.high_water_memory_bytes
            entry = _SnapshotEntry(
                key=build.key,
                ephemeral_dir=ephemeral_dir,
                manifest_path=Path(result.manifest_path),
                lock_fd=lock_fd,
                byte_size=final_bytes,
                tree_bytes=build.tree_bytes,
                estimated_memory_bytes=build.estimated_memory_bytes,
                promotion_output_bytes=build.promotion_output_bytes,
                retained_citation_bytes=build.retained_citation_bytes,
                estimated_sqlite_memory_bytes=build.estimated_sqlite_memory_bytes,
                created_monotonic=now,
                last_used_monotonic=now,
                refcount=1,
            )

            with self._lock:
                self._inflight.pop(build.key, None)
                # Transfer ownership of lock_fd to entry (prevent double close in except).
                lock_fd = None
                entry.pending_waiters = build.waiters
                if self._closed or build.invalidate_on_complete:
                    # Shutdown or explicit clear occurred while building: serve active
                    # holders cleanly without publishing into the reusable/idle cache.
                    entry.invalidated = True
                else:
                    self._ready[build.key] = entry
                    self._ready.move_to_end(build.key)
                self._entries[id(entry)] = entry
                self._builds_completed += 1
                if measured_rss is not None:
                    self._last_measured_process_rss_bytes = measured_rss
                self._update_peaks_locked()
                self._record_event_locked(
                    reason=build.reason,
                    key=build.key,
                    outcome="built",
                    wall_ms=wall_ms,
                    tree_bytes=build.tree_bytes,
                    estimated_memory_bytes=build.estimated_memory_bytes,
                    staging_peak_bytes=max(build.peak_staging_bytes, final_bytes),
                    piece_bytes=final_bytes,
                    promotion_output_bytes=build.promotion_output_bytes,
                    retained_citation_bytes=build.retained_citation_bytes,
                    estimated_sqlite_memory_bytes=build.estimated_sqlite_memory_bytes,
                    measured_process_rss_bytes=measured_rss,
                )
                build.entry = entry
                build.done = True
                build.condition.notify_all()
                self._slot_cond.notify_all()

            logger.info(
                "historical_projection_built",
                reason=build.reason,
                instance_id=build.key.instance_id,
                git_oid=build.key.git_oid[:12],
                wall_ms=round(wall_ms, 1),
                tree_bytes=build.tree_bytes,
                promotion_output_bytes=build.promotion_output_bytes,
                retained_citation_bytes=build.retained_citation_bytes,
                estimated_sqlite_memory_bytes=build.estimated_sqlite_memory_bytes,
                estimated_memory_bytes=build.estimated_memory_bytes,
                measured_process_rss_bytes=measured_rss,
                piece_bytes=final_bytes,
                staging_peak_bytes=max(build.peak_staging_bytes, final_bytes),
            )
            return entry

        except BaseException as exc:
            now = self._clock()
            wall_ms = (now - build.started_monotonic) * 1000.0
            deleting_charge = 0
            with self._lock:
                self._inflight.pop(build.key, None)
                self._live_dirs.discard(ephemeral_dir)
                if dir_created:
                    deleting_charge = max(build.staging_bytes, build.reserved_bytes)
                    self._deleting_bytes += deleting_charge
                self._builds_failed += 1
                self._record_event_locked(
                    reason=build.reason,
                    key=build.key,
                    outcome="failed",
                    wall_ms=wall_ms,
                    tree_bytes=build.tree_bytes,
                    estimated_memory_bytes=build.estimated_memory_bytes,
                    staging_peak_bytes=build.peak_staging_bytes,
                    piece_bytes=0,
                    detail=getattr(exc, "error_code", exc.__class__.__name__),
                    promotion_output_bytes=build.promotion_output_bytes,
                    retained_citation_bytes=build.retained_citation_bytes,
                    estimated_sqlite_memory_bytes=build.estimated_sqlite_memory_bytes,
                )
                build.error = exc
                build.done = True
                build.condition.notify_all()
                if not dir_created:
                    self._slot_cond.notify_all()
            if dir_created:
                self._perform_cleanups([(ephemeral_dir, lock_fd, deleting_charge)])
            else:
                _close_fd(lock_fd)
            logger.warning(
                "historical_projection_build_failed",
                reason=build.reason,
                instance_id=build.key.instance_id,
                git_oid=build.key.git_oid[:12],
                wall_ms=round(wall_ms, 1),
                error=getattr(exc, "error_code", exc.__class__.__name__),
            )
            raise

    def _release_entry(self, entry: _SnapshotEntry, *, invalidate: bool) -> None:
        to_clean: list[tuple[Path, int | None, int]] = []
        with self._lock:
            now = self._clock()
            self._apply_release_locked(entry, invalidate=invalidate, now=now, to_clean=to_clean)
            to_clean.extend(self._sweep_expired_locked(now))
            self._reschedule_expiry_timer_locked(now)
            self._update_peaks_locked()
            self._slot_cond.notify_all()
        self._perform_cleanups(to_clean)

    def _apply_release_locked(
        self,
        entry: _SnapshotEntry,
        *,
        invalidate: bool,
        now: float,
        to_clean: list[tuple[Path, int | None, int]],
    ) -> None:
        entry.refcount = max(0, entry.refcount - 1)
        if invalidate or self._closed:
            entry.invalidated = True
        entry.last_used_monotonic = now
        if entry.refcount == 0 and entry.pending_waiters == 0:
            self._maybe_retire_idle_entry_locked(entry, to_clean)

    def _maybe_retire_idle_entry_locked(
        self,
        entry: _SnapshotEntry,
        to_clean: list[tuple[Path, int | None, int]],
    ) -> None:
        """Decide whether an idle entry stays in the short-lived cache or is deleted now."""

        if entry.removed:
            return
        cache_cap = self._budget.effective_cache_bytes
        if (
            self._closed
            or entry.invalidated
            or cache_cap <= 0
            or entry.byte_size > cache_cap
            or self._ready.get(entry.key) is not entry
        ):
            self._remove_ready_entry_locked(entry.key, entry, to_clean)
            return

        # Keep in LRU short-lived cache, enforcing cache_max_entries & cache_max_bytes.
        self._ready.move_to_end(entry.key)
        self._enforce_cache_bounds_locked(to_clean, keep=entry.key)

    def _enforce_cache_bounds_locked(
        self,
        to_clean: list[tuple[Path, int | None, int]],
        *,
        keep: HistoricalSnapshotKey | None = None,
    ) -> None:
        cache_cap = self._budget.effective_cache_bytes
        max_entries = self._budget.cache_max_entries
        while True:
            idle_entries = [
                (k, e) for k, e in self._ready.items() if e.refcount == 0 and e.pending_waiters == 0
            ]
            cached_bytes = sum(e.byte_size for _k, e in idle_entries)
            _st, reserved, deleting, active_snap, _ = self._byte_breakdown_locked()
            over_cache_bytes = cached_bytes > cache_cap
            over_cache_count = len(idle_entries) > max_entries
            over_total = (
                reserved + deleting + active_snap + cached_bytes
            ) > self._budget.max_temp_bytes
            if not (over_cache_bytes or over_cache_count or over_total):
                break
            victim = next(((k, e) for k, e in idle_entries if k != keep), None)
            if victim is None:
                victim = idle_entries[0] if idle_entries else None
            if victim is None:
                break
            v_key, v_entry = victim
            self._remove_ready_entry_locked(v_key, v_entry, to_clean)
            self._cache_evictions_lru += 1

    def _evict_cache_for_bytes_locked(
        self,
        needed_bytes: int,
        to_clean: list[tuple[Path, int | None, int]],
    ) -> None:
        """Evict LRU idle cached entries until ``needed_bytes`` fits within ``max_temp_bytes``."""

        _st, reserved, deleting, active_snap, cached = self._byte_breakdown_locked()
        # Count planned removals only for selecting victims. Admission still
        # charges all bytes until the directories have actually disappeared.
        planned = sum(charge for _, _, charge in to_clean)
        shortfall = (
            reserved
            + deleting
            + active_snap
            + cached
            + needed_bytes
            - self._budget.max_temp_bytes
            - planned
        )
        while shortfall > 0:
            victim = next(
                (
                    (k, e)
                    for k, e in self._ready.items()
                    if e.refcount == 0 and e.pending_waiters == 0
                ),
                None,
            )
            if victim is None:
                return
            v_key, v_entry = victim
            self._remove_ready_entry_locked(v_key, v_entry, to_clean)
            shortfall -= v_entry.byte_size
            self._cache_evictions_lru += 1

    def _sweep_expired_locked(self, now: float) -> list[tuple[Path, int | None, int]]:
        to_clean: list[tuple[Path, int | None, int]] = []
        ttl = self._budget.cache_ttl_seconds
        for key, entry in list(self._ready.items()):
            if entry.refcount > 0 or entry.pending_waiters > 0:
                continue
            if entry.invalidated or ttl <= 0 or (now - entry.last_used_monotonic) >= ttl:
                self._remove_ready_entry_locked(key, entry, to_clean)
                self._cache_evictions_ttl += 1
        return to_clean

    def _remove_ready_entry_locked(
        self,
        key: HistoricalSnapshotKey,
        entry: _SnapshotEntry,
        to_clean: list[tuple[Path, int | None, int]],
    ) -> None:
        if entry.removed:
            return
        entry.removed = True
        if self._ready.get(key) is entry:
            del self._ready[key]
        self._entries.pop(id(entry), None)
        self._live_dirs.discard(entry.ephemeral_dir)
        fd = entry.lock_fd
        entry.lock_fd = None
        # Retain byte charge in _deleting_bytes until physical rmtree completes!
        self._deleting_bytes += entry.byte_size
        to_clean.append((entry.ephemeral_dir, fd, entry.byte_size))

    def _retry_cleanups_locked(
        self, to_clean: list[tuple[Path, int | None, int]], pub_filter: str | None = None
    ) -> None:
        # Retry once per sweep, never spin in the admission loop. The first
        # attempt already closed the lock descriptor.
        for path in list(self._failed_cleanups):
            if pub_filter is None or str(path.parent) == pub_filter:
                to_clean.append((path, None, self._failed_cleanups.pop(path)))

    def _perform_cleanups(self, to_clean: list[tuple[Path, int | None, int]]) -> None:
        for path, fd, byte_charge in to_clean:
            try:
                deleted = _cleanup_ephemeral_directory(path, fd)
            except OSError:
                deleted = False
            with self._lock:
                # A failed build has freed its slot even when the directory
                # remains charged and needs a later deletion attempt.
                self._slot_cond.notify_all()
                if deleted:
                    self._deleting_bytes -= byte_charge
                    continue
                self._failed_cleanups[path] = byte_charge
            logger.warning("historical_projection_cleanup_pending", directory=str(path))

    def _cancel_expiry_timer_locked(self) -> None:
        if self._expiry_timer is not None:
            self._expiry_timer.cancel()
            self._expiry_timer = None

    def _reschedule_expiry_timer_locked(self, now: float) -> None:
        if not self._use_real_timer or self._closed or self._budget.cache_ttl_seconds <= 0:
            self._cancel_expiry_timer_locked()
            return
        earliest: float | None = None
        ttl = self._budget.cache_ttl_seconds
        for entry in self._ready.values():
            if entry.refcount == 0 and entry.pending_waiters == 0:
                expiry = entry.last_used_monotonic + ttl
                if earliest is None or expiry < earliest:
                    earliest = expiry
        if earliest is None:
            self._cancel_expiry_timer_locked()
            return
        self._cancel_expiry_timer_locked()
        delay = max(0.01, earliest - now + 0.01)
        timer = threading.Timer(delay, self._on_expiry_timer)
        timer.daemon = True
        timer.start()
        self._expiry_timer = timer

    def _on_expiry_timer(self) -> None:
        try:
            self.sweep_expired()
        except Exception:
            logger.exception("historical_projection_expiry_sweep_failed")

    def _byte_breakdown_locked(self) -> tuple[int, int, int, int, int]:
        staging = sum(b.staging_bytes for b in self._inflight.values())
        reserved = sum(max(b.reserved_bytes, b.staging_bytes) for b in self._inflight.values())
        deleting = self._deleting_bytes
        active_snap = sum(
            e.byte_size for e in self._entries.values() if e.refcount > 0 or e.pending_waiters > 0
        )
        cached = sum(
            e.byte_size
            for e in self._entries.values()
            if e.refcount == 0 and e.pending_waiters == 0
        )
        return staging, reserved, deleting, active_snap, cached

    def _update_peaks_locked(self) -> None:
        staging, reserved, deleting, active_snap, cached = self._byte_breakdown_locked()
        self._peak_staging_bytes = max(self._peak_staging_bytes, staging)
        self._peak_cache_bytes = max(self._peak_cache_bytes, cached)
        self._peak_temp_bytes = max(
            self._peak_temp_bytes, reserved + deleting + active_snap + cached
        )

    def _record_event_locked(
        self,
        *,
        reason: str,
        key: HistoricalSnapshotKey,
        outcome: str,
        wall_ms: float,
        tree_bytes: int,
        estimated_memory_bytes: int,
        staging_peak_bytes: int,
        piece_bytes: int,
        detail: str | None = None,
        promotion_output_bytes: int = 0,
        retained_citation_bytes: int = 0,
        estimated_sqlite_memory_bytes: int = 0,
        measured_process_rss_bytes: int | None = None,
    ) -> None:
        _st, _res, _del, _act, cached = self._byte_breakdown_locked()
        self._recent_events.append(
            HistoricalBuildEvent(
                reason=reason,
                instance_id=key.instance_id,
                git_oid=key.git_oid,
                outcome=outcome,
                wall_ms=round(wall_ms, 2),
                tree_bytes=tree_bytes,
                estimated_memory_bytes=estimated_memory_bytes,
                staging_peak_bytes=staging_peak_bytes,
                piece_bytes=piece_bytes,
                active_builds=self._active_build_count_locked(),
                cached_bytes=cached,
                detail=detail,
                promotion_output_bytes=promotion_output_bytes,
                retained_citation_bytes=retained_citation_bytes,
                estimated_sqlite_memory_bytes=estimated_sqlite_memory_bytes,
                measured_process_rss_bytes=measured_process_rss_bytes,
            )
        )


_DEFAULT_COORDINATOR_LOCK = threading.Lock()
_DEFAULT_COORDINATOR: HistoricalProjectionCoordinator = HistoricalProjectionCoordinator()


def get_default_historical_projection_coordinator() -> HistoricalProjectionCoordinator:
    """Return the process-wide default historical projection coordinator."""

    with _DEFAULT_COORDINATOR_LOCK:
        return _DEFAULT_COORDINATOR


def set_default_historical_projection_coordinator(
    coordinator: HistoricalProjectionCoordinator,
) -> HistoricalProjectionCoordinator:
    """Replace the process-wide default coordinator (primarily for configuration/tests)."""

    global _DEFAULT_COORDINATOR
    with _DEFAULT_COORDINATOR_LOCK:
        previous = _DEFAULT_COORDINATOR
        _DEFAULT_COORDINATOR = coordinator
    return previous


def clear_default_historical_projections() -> int:
    """Clear idle cached ephemeral projections without closing the default coordinator."""

    return get_default_historical_projection_coordinator().clear()


def close_default_historical_projections() -> None:
    """Shut down the current default coordinator and replace it with a clean instance."""

    global _DEFAULT_COORDINATOR
    with _DEFAULT_COORDINATOR_LOCK:
        old = _DEFAULT_COORDINATOR
        _DEFAULT_COORDINATOR = HistoricalProjectionCoordinator(budget=old.budget)
    old.close()


__all__ = [
    "EPHEMERAL_DIR_PREFIX",
    "EPHEMERAL_LOCK_FILE",
    "HistoricalBuildEvent",
    "HistoricalBuildStats",
    "HistoricalProjectionBudget",
    "HistoricalProjectionCoordinator",
    "HistoricalSnapshotKey",
    "clear_default_historical_projections",
    "close_default_historical_projections",
    "estimate_build_memory_bytes",
    "estimate_sqlite_memory_bytes",
    "get_default_historical_projection_coordinator",
    "set_default_historical_projection_coordinator",
]
