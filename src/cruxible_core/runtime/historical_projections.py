"""Bounded, shared, observable ephemeral historical projection coordinator.

Reconstructs evicted historical coordinates on demand without mutating the
retained MVCC database (``projection.sqlite3``) or retained manifests, and
without coupling to the legacy retained piece stack scheduled for removal in
0.8 (W1B).

Design guarantees (``dev.law/bounded-historical-projection-builds``):
- Build only for a previously verified accepted coordinate when retained state
  cannot serve the read; healthy head and retained reads never enter here.
- Concurrent readers of the same compatible snapshot share one in-flight build
  and one materialized read-only ephemeral snapshot while preserving instance,
  compiler, trust and per-caller access boundaries.
- Active distinct builds, waiter counts, wait duration, temporary bytes
  (including staging), per-build memory/tree bytes and optional short-lived
  idle cache bytes are bounded and accounted separately.
- A single oversized build is refused mid-build and cannot bypass limits.
- Temporary directories and associated in-process metadata (trusted stamps and
  verified piece memos) are cleaned up on success, cancellation, timeout,
  failure, eviction and shutdown.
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
import weakref
from collections import OrderedDict, deque
from collections.abc import Callable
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

#: Conservative default ceiling on raw tree bytes relative to ``max_build_memory_bytes``.
#: Measured small/large worlds allocate roughly ~8-16x raw registered tree bytes at
#: peak during parse + SQLite load, while direct tree-byte checks stay deterministic
#: across platforms and allocators.
_DEFAULT_MEMORY_TO_TREE_DIVISOR = 1

#: Maximum recent observability events retained in memory per coordinator.
_MAX_RECENT_EVENTS = 64


@dataclass(frozen=True)
class HistoricalProjectionBudget:
    """Resource bounds for ephemeral historical projection reconstruction."""

    #: Maximum distinct evicted coordinates building concurrently.
    max_active_builds: int = 2
    #: Maximum readers allowed to wait for in-flight builds or build slots.
    max_waiters: int = 16
    #: Maximum wall-clock seconds one reader may wait before typed refusal.
    wait_timeout_seconds: float = 30.0
    #: Maximum total temporary bytes across active staging, active snapshots and idle cache.
    max_temp_bytes: int = 128 * 1024 * 1024
    #: Hard single-build ceiling (staging + output SQLite + manifest).
    max_single_build_bytes: int = 64 * 1024 * 1024
    #: Hard single-build in-memory tree/working-set byte limit checked before parsing.
    max_build_memory_bytes: int = 128 * 1024 * 1024
    #: Short-lived idle cache byte cap across sequential pages/lookups (0 disables caching).
    cache_max_bytes: int = 64 * 1024 * 1024
    #: Short-lived idle cache entry cap (0 disables caching).
    cache_max_entries: int = 4
    #: Idle time-to-live in seconds before a cached ephemeral snapshot is removed.
    cache_ttl_seconds: float = 15.0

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
    """One observable historical projection build or reuse record."""

    reason: str
    instance_id: str
    git_oid: str
    outcome: str
    wall_ms: float
    tree_bytes: int
    staging_peak_bytes: int
    piece_bytes: int
    active_builds: int
    cached_bytes: int
    detail: str | None = None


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
    active_snapshot_bytes: int
    cached_bytes: int
    total_temp_bytes: int
    peak_temp_bytes: int
    peak_staging_bytes: int
    peak_cache_bytes: int
    peak_build_tree_bytes: int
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


@dataclass
class _SnapshotEntry:
    """One materialized read-only ephemeral snapshot on disk."""

    key: HistoricalSnapshotKey
    ephemeral_dir: Path
    manifest_path: Path
    lock_fd: int | None
    byte_size: int
    tree_bytes: int
    created_monotonic: float
    last_used_monotonic: float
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
    staging_bytes: int = 0
    peak_staging_bytes: int = 0
    tree_bytes: int = 0
    done: bool = False
    entry: _SnapshotEntry | None = None
    error: BaseException | None = None
    cancelled: bool = False


def _directory_size(path: Path) -> int:
    total = 0
    try:
        for root, _dirs, files in os.walk(path):
            for name in files:
                try:
                    total += os.path.getsize(os.path.join(root, name))
                except OSError:
                    pass
    except OSError:
        return 0
    return total


def _acquire_ephemeral_dir_lock(ephemeral_dir: Path) -> int:
    """Take a shared flock on ``ephemeral_dir/.ephemeral.lock`` for liveness detection."""

    lock_path = ephemeral_dir / EPHEMERAL_LOCK_FILE
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | getattr(os, "O_CLOEXEC", 0), 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _close_fd(fd: int | None) -> None:
    if fd is not None:
        try:
            os.close(fd)
        except OSError:
            pass


def _cleanup_ephemeral_directory(ephemeral_dir: Path, lock_fd: int | None = None) -> None:
    """Remove an ephemeral directory and scrub all associated in-process metadata."""

    try:
        forget_ephemeral_directory_metadata(ephemeral_dir)
    finally:
        _close_fd(lock_fd)
        shutil.rmtree(ephemeral_dir, ignore_errors=True)
        forget_ephemeral_directory_metadata(ephemeral_dir)


def _is_sqlite_full(exc: BaseException) -> bool:
    if isinstance(exc, sqlite3.Error):
        code = getattr(exc, "sqlite_errorcode", None)
        if code == 13:  # SQLITE_FULL
            return True
        name = getattr(exc, "sqlite_errorname", None)
        if name == "SQLITE_FULL":
            return True
        text = str(exc).lower()
        if "database or disk is full" in text:
            return True
    cause = exc.__cause__
    if cause is not None and cause is not exc:
        return _is_sqlite_full(cause)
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
    detail: str | None = None,
) -> ReadRefusalError:
    suffix = f" ({detail})" if detail else ""
    return ReadRefusalError(
        "cruxible.read.historical_build_memory_budget_exceeded",
        f"historical projection build exceeded the memory budget "
        f"({observed_bytes} bytes > {limit_bytes} bytes){suffix}",
        http_status=503,
        repair_line=(
            "Use a retained or current head coordinate, or raise the historical build "
            "memory budget for this instance"
        ),
        context={
            "retryable": False,
            "limit_kind": "max_build_memory_bytes",
            "observed_bytes": observed_bytes,
            "limit_bytes": limit_bytes,
        },
    )


class HistoricalProjectionCoordinator:
    """Process-scoped coordinator for bounded ephemeral historical projections."""

    def __init__(
        self,
        *,
        budget: HistoricalProjectionBudget | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._budget = budget or HistoricalProjectionBudget()
        self._clock = clock
        self._lock = threading.Lock()
        self._slot_cond = threading.Condition(self._lock)
        self._inflight: dict[HistoricalSnapshotKey, _InFlightBuild] = {}
        # OrderedDict preserves LRU order for idle cached entries (oldest at front).
        self._ready: OrderedDict[HistoricalSnapshotKey, _SnapshotEntry] = OrderedDict()
        # Every live unremoved entry (including invalidated ones still held by older
        # readers after a replacement build took their key in _ready).
        self._entries: dict[int, _SnapshotEntry] = {}
        self._live_dirs: set[Path] = set()

        # Observability counters (mutated under self._lock).
        self._active_waiters = 0
        self._peak_active_builds = 0
        self._peak_waiters = 0
        self._peak_temp_bytes = 0
        self._peak_staging_bytes = 0
        self._peak_cache_bytes = 0
        self._peak_build_tree_bytes = 0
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
        self._recent_events: deque[HistoricalBuildEvent] = deque(maxlen=_MAX_RECENT_EVENTS)

    @property
    def budget(self) -> HistoricalProjectionBudget:
        return self._budget

    def stats(self) -> HistoricalBuildStats:
        """Return a consistent snapshot of active/peak counters and recent events."""

        to_clean: list[tuple[Path, int | None]] = []
        with self._lock:
            to_clean.extend(self._sweep_expired_locked(self._clock()))
            staging, active_snap, cached = self._byte_breakdown_locked()
            active_snaps = sum(
                1 for e in self._entries.values() if e.refcount > 0 or e.pending_waiters > 0
            )
            cached_snaps = sum(
                1 for e in self._entries.values() if e.refcount == 0 and e.pending_waiters == 0
            )
            result = HistoricalBuildStats(
                active_builds=len(self._inflight),
                peak_active_builds=self._peak_active_builds,
                active_waiters=self._active_waiters,
                peak_waiters=self._peak_waiters,
                active_snapshots=active_snaps,
                cached_snapshots=cached_snaps,
                active_staging_bytes=staging,
                active_snapshot_bytes=active_snap,
                cached_bytes=cached,
                total_temp_bytes=staging + active_snap + cached,
                peak_temp_bytes=self._peak_temp_bytes,
                peak_staging_bytes=self._peak_staging_bytes,
                peak_cache_bytes=self._peak_cache_bytes,
                peak_build_tree_bytes=self._peak_build_tree_bytes,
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
                recent_events=tuple(self._recent_events),
            )
        for path, fd in to_clean:
            _cleanup_ephemeral_directory(path, fd)
        return result

    def is_live_directory(self, path: Path) -> bool:
        """Whether ``path`` is currently owned by this coordinator in this process."""

        with self._lock:
            return path in self._live_dirs

    def sweep_expired(self) -> int:
        """Evict any idle cached ephemeral snapshots whose TTL has elapsed."""

        with self._lock:
            to_clean = self._sweep_expired_locked(self._clock())
        for path, fd in to_clean:
            _cleanup_ephemeral_directory(path, fd)
        return len(to_clean)

    def clear(self, *, publication_directory: Path | None = None) -> int:
        """Evict all idle cached ephemeral snapshots (optionally scoped to one directory).

        Snapshots with active readers are marked invalidated so they are deleted
        immediately once their last reader releases them rather than returning to
        the idle cache.
        """

        pub_filter: str | None = None
        if publication_directory is not None:
            try:
                pub_filter = str(publication_directory.resolve(strict=True))
            except OSError:
                pub_filter = str(publication_directory)
        to_clean: list[tuple[Path, int | None]] = []
        with self._lock:
            for key, entry in list(self._ready.items()):
                if pub_filter is not None and key.publication_directory != pub_filter:
                    continue
                if entry.refcount == 0 and entry.pending_waiters == 0:
                    self._remove_ready_entry_locked(key, entry, to_clean)
                    self._cache_evictions_explicit += 1
                else:
                    entry.invalidated = True
        for path, fd in to_clean:
            _cleanup_ephemeral_directory(path, fd)
        return len(to_clean)

    def close(self) -> None:
        """Clean up all idle cached ephemeral snapshots on shutdown."""

        self.clear()

    def sweep_orphaned_ephemeral_dirs(self, directory: Path) -> int:
        """Remove unowned, unlocked ``.stage-ephemeral-*`` directories left by crashed runs."""

        if not directory.is_dir():
            return 0
        removed = 0
        for entry in list(directory.iterdir()):
            if not entry.name.startswith(EPHEMERAL_DIR_PREFIX) or entry.is_symlink():
                continue
            if not entry.is_dir():
                continue
            if self.is_live_directory(entry):
                continue
            lock_path = entry / EPHEMERAL_LOCK_FILE
            if lock_path.exists():
                try:
                    fd = os.open(lock_path, os.O_RDWR | getattr(os, "O_CLOEXEC", 0))
                except OSError:
                    continue
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError as exc:
                    os.close(fd)
                    if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                        continue
                    continue
                try:
                    _cleanup_ephemeral_directory(entry, fd)
                    removed += 1
                except OSError:
                    _close_fd(fd)
            else:
                # Crashed before acquiring lock file (or legacy ephemeral dir): check if
                # any piece inside is flock-held before cleaning up.
                held = False
                for child in entry.glob("piece-*.sqlite"):
                    try:
                        pfd = os.open(child, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0))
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
                if not held:
                    _cleanup_ephemeral_directory(entry)
                    removed += 1
        return removed

    def bind_historical_projection(
        self,
        *,
        directory: Path,
        coordinate: AcceptedProjectionCoordinate,
        ledger: Any,
        bodies: Any,
        accepted_coordinates_by_sequence: Callable[[], dict[int, AcceptedCoordinate]],
        history_reader_factory: Callable[[AcceptedCoordinate], Any] | None = None,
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
                directory=directory,
                coordinate=coordinate,
                ledger=ledger,
                bodies=bodies,
                accepted_coordinates_by_sequence=accepted_coordinates_by_sequence,
                history_reader_factory=history_reader_factory,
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

            # Attach an idempotent once-release hook invoked when the handle really
            # closes (or is garbage-collected if abandoned by a caller).
            released = False
            release_lock = threading.Lock()

            def _release_once() -> None:
                nonlocal released
                with release_lock:
                    if released:
                        return
                    released = True
                self._release_entry(entry, invalidate=False)

            handle._ephemeral_release = _release_once
            weakref.finalize(handle, _release_once)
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
        history_reader_factory: Callable[[AcceptedCoordinate], Any] | None,
        reason: str,
        deadline: float,
        cancel_event: threading.Event | None,
    ) -> tuple[_SnapshotEntry, str]:
        while True:
            to_clean: list[tuple[Path, int | None]] = []
            inflight_to_join: _InFlightBuild | None = None
            build_to_run: _InFlightBuild | None = None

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
                        staging_peak_bytes=0,
                        piece_bytes=existing.byte_size,
                    )
                    chosen_entry = existing
                    chosen_via = outcome
                    break_now = True
                else:
                    break_now = False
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
                                staging_peak_bytes=0,
                                piece_bytes=0,
                                detail="waiter queue saturated joining in-flight build",
                            )
                            raise_exc: BaseException | None = _refusal_busy(
                                active_builds=len(self._inflight),
                                waiters=self._active_waiters,
                                max_waiters=self._budget.max_waiters,
                            )
                        else:
                            inflight.waiters += 1
                            self._active_waiters += 1
                            self._peak_waiters = max(self._peak_waiters, self._active_waiters)
                            inflight_to_join = inflight
                            raise_exc = None
                    # 3. Active distinct builds cap: wait for a build slot (bounded).
                    elif len(self._inflight) >= self._budget.max_active_builds:
                        remaining = deadline - now
                        if remaining <= 0:
                            self._builds_refused_timeout += 1
                            self._record_event_locked(
                                reason=reason,
                                key=key,
                                outcome="refused_timeout",
                                wall_ms=0.0,
                                tree_bytes=0,
                                staging_peak_bytes=0,
                                piece_bytes=0,
                                detail="timed out waiting for distinct build slot",
                            )
                            raise_exc = _refusal_wait_timeout(
                                timeout_seconds=self._budget.wait_timeout_seconds,
                                active_builds=len(self._inflight),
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
                                staging_peak_bytes=0,
                                piece_bytes=0,
                                detail="waiter queue saturated waiting for build slot",
                            )
                            raise_exc = _refusal_busy(
                                active_builds=len(self._inflight),
                                waiters=self._active_waiters,
                                max_waiters=self._budget.max_waiters,
                            )
                        else:
                            self._active_waiters += 1
                            self._peak_waiters = max(self._peak_waiters, self._active_waiters)
                            try:
                                wait_slice = remaining
                                if cancel_event is not None:
                                    wait_slice = min(remaining, 0.05)
                                self._slot_cond.wait(timeout=wait_slice)
                            finally:
                                self._active_waiters -= 1
                            if cancel_event is not None and cancel_event.is_set():
                                raise_exc = _refusal_wait_timeout(
                                    timeout_seconds=self._budget.wait_timeout_seconds,
                                    active_builds=len(self._inflight),
                                    stage="a historical build slot (cancelled)",
                                )
                            else:
                                raise_exc = None
                    else:
                        # 4. Pre-build temporary budget check (evict idle cache if needed).
                        staging, active_snap, _cached = self._byte_breakdown_locked()
                        non_evictable = staging + active_snap
                        if non_evictable >= self._budget.max_temp_bytes:
                            self._builds_refused_temp_budget += 1
                            self._record_event_locked(
                                reason=reason,
                                key=key,
                                outcome="refused_temp_budget",
                                wall_ms=0.0,
                                tree_bytes=0,
                                staging_peak_bytes=0,
                                piece_bytes=0,
                                detail="active temporary bytes already at ceiling",
                            )
                            raise_exc = _refusal_temp_budget(
                                observed_bytes=non_evictable,
                                limit_bytes=self._budget.max_temp_bytes,
                                single_build=False,
                                detail="active historical builds occupy the temporary byte budget",
                            )
                        else:
                            # Reserve build slot.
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
                            )
                            self._inflight[key] = build_to_run
                            self._live_dirs.add(ephemeral_dir)
                            self._builds_started += 1
                            self._peak_active_builds = max(
                                self._peak_active_builds, len(self._inflight)
                            )
                            raise_exc = None

            for path, fd in to_clean:
                _cleanup_ephemeral_directory(path, fd)

            if break_now:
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
                    coordinate=coordinate,
                    ledger=ledger,
                    bodies=bodies,
                    accepted_coordinates_by_sequence=accepted_coordinates_by_sequence,
                    history_reader_factory=history_reader_factory,
                    cancel_event=cancel_event,
                )
                return entry, "built"

            # Woke from slot wait; loop and re-check ready/inflight/slots.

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
        to_clean: list[tuple[Path, int | None]] = []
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
                finally:
                    inflight.waiters -= 1
                    self._active_waiters -= 1

                entry = inflight.entry
                if entry is not None:
                    # Convert our pending_waiters reservation atomically.
                    entry.pending_waiters = max(0, entry.pending_waiters - 1)
                    if not timed_out and not cancelled and not entry.removed:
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
                            staging_peak_bytes=0,
                            piece_bytes=entry.byte_size,
                        )
                        return entry, "inflight_shared"
                    # Waiter timed out or cancelled after builder already finished:
                    # make sure entry is retired/cleaned if no other holder remains.
                    if entry.refcount == 0 and entry.pending_waiters == 0:
                        self._maybe_retire_idle_entry_locked(entry, to_clean)

                if timed_out or cancelled:
                    self._builds_refused_timeout += 1
                    self._record_event_locked(
                        reason=reason,
                        key=inflight.key,
                        outcome="refused_timeout",
                        wall_ms=(self._clock() - started_wait) * 1000.0,
                        tree_bytes=0,
                        staging_peak_bytes=0,
                        piece_bytes=0,
                        detail="cancelled waiting for in-flight build"
                        if cancelled
                        else "timed out waiting for in-flight build",
                    )
                    raise _refusal_wait_timeout(
                        timeout_seconds=self._budget.wait_timeout_seconds,
                        active_builds=len(self._inflight),
                        stage="an in-flight historical projection build",
                    )

                assert inflight.error is not None
                raise inflight.error
        finally:
            for path, fd in to_clean:
                _cleanup_ephemeral_directory(path, fd)

    def _execute_build(
        self,
        *,
        build: _InFlightBuild,
        coordinate: AcceptedProjectionCoordinate,
        ledger: Any,
        bodies: Any,
        accepted_coordinates_by_sequence: Callable[[], dict[int, AcceptedCoordinate]],
        history_reader_factory: Callable[[AcceptedCoordinate], Any] | None,
        cancel_event: threading.Event | None,
    ) -> _SnapshotEntry:
        ephemeral_dir = build.ephemeral_dir
        lock_fd: int | None = None
        history_reader: Any = None
        to_clean: list[tuple[Path, int | None]] = []

        try:
            # 1. Pre-check declared Git tree bytes BEFORE creating temp dirs or reading blobs.
            entries = ledger.list_tree_with_sizes(coordinate.git_oid)
            declared_tree_bytes = sum(max(0, int(e.size or 0)) for e in entries)
            memory_limit = self._budget.max_build_memory_bytes
            with self._lock:
                build.tree_bytes = declared_tree_bytes
                self._peak_build_tree_bytes = max(self._peak_build_tree_bytes, declared_tree_bytes)
            if declared_tree_bytes > memory_limit:
                with self._lock:
                    self._builds_refused_memory_budget += 1
                raise _refusal_memory_budget(
                    observed_bytes=declared_tree_bytes,
                    limit_bytes=memory_limit,
                    detail="registered historical tree bytes exceed build memory cap",
                )
            if cancel_event is not None and cancel_event.is_set():
                raise _refusal_wait_timeout(
                    timeout_seconds=self._budget.wait_timeout_seconds,
                    active_builds=1,
                    stage="historical build start (cancelled)",
                )

            # 2. Compute hard SQLite max_database_bytes from remaining budget & single-build cap.
            single_limit = self._budget.effective_single_build_bytes
            with self._lock:
                self._evict_cache_for_bytes_locked(single_limit, to_clean)
                staging, active_snap, _cached = self._byte_breakdown_locked()
                remaining_temp = self._budget.max_temp_bytes - (staging + active_snap)
            for path, fd in to_clean:
                _cleanup_ephemeral_directory(path, fd)
            to_clean.clear()
            if remaining_temp <= 0:
                with self._lock:
                    self._builds_refused_temp_budget += 1
                raise _refusal_temp_budget(
                    observed_bytes=self._budget.max_temp_bytes,
                    limit_bytes=self._budget.max_temp_bytes,
                    single_build=False,
                    detail="no remaining temporary byte budget before build start",
                )
            max_db_bytes = min(single_limit, remaining_temp)

            # 3. Create ephemeral dir and acquire liveness lock.
            ephemeral_dir.mkdir(mode=0o700)
            lock_fd = _acquire_ephemeral_dir_lock(ephemeral_dir)
            with self._lock:
                build.lock_fd = lock_fd

            # 4. Cutoff-bound history digest resolver (avoids O(changesets) Git scans for
            #    Line-derived / based_on Claims while strictly bounded to coordinate's sequence).
            resolve_digest: Callable[[str], tuple[str, ...]] | None = None
            if history_reader_factory is not None:
                at_coord = AcceptedCoordinate.from_internal(coordinate)
                history_reader = history_reader_factory(at_coord)
                digest_memo: dict[str, tuple[str, ...]] = {}

                def _resolve_digest(digest: str) -> tuple[str, ...]:
                    found = digest_memo.get(digest)
                    if found is None:
                        found = history_reader.identities_for_digest(digest)
                        digest_memo[digest] = found
                    return found

                resolve_digest = _resolve_digest

            def _check_progress(stage: str, observed_bytes: int) -> None:
                if cancel_event is not None and cancel_event.is_set():
                    raise _refusal_wait_timeout(
                        timeout_seconds=self._budget.wait_timeout_seconds,
                        active_builds=1,
                        stage=f"historical build {stage} (cancelled)",
                    )
                if stage == "tree_loaded":
                    with self._lock:
                        build.tree_bytes = max(build.tree_bytes, observed_bytes)
                        self._peak_build_tree_bytes = max(
                            self._peak_build_tree_bytes, build.tree_bytes
                        )
                    if observed_bytes > memory_limit:
                        with self._lock:
                            self._builds_refused_memory_budget += 1
                        raise _refusal_memory_budget(
                            observed_bytes=observed_bytes,
                            limit_bytes=memory_limit,
                            detail="loaded historical tree bytes exceed build memory cap",
                        )
                    return

                # Staging / SQLite disk size check.
                current_dir_bytes = max(observed_bytes, _directory_size(ephemeral_dir))
                evict_now: list[tuple[Path, int | None]] = []
                refusal: ReadRefusalError | None = None
                with self._lock:
                    build.staging_bytes = current_dir_bytes
                    build.peak_staging_bytes = max(build.peak_staging_bytes, current_dir_bytes)
                    self._update_peaks_locked()
                    if current_dir_bytes > single_limit:
                        self._builds_refused_temp_budget += 1
                        refusal = _refusal_temp_budget(
                            observed_bytes=current_dir_bytes,
                            limit_bytes=single_limit,
                            single_build=True,
                            detail=f"exceeded during {stage}",
                        )
                    else:
                        # Evict idle cache if needed to make room for live staging.
                        self._evict_cache_to_fit_total_locked(evict_now)
                        staging_all, active_snap_all, cached_all = self._byte_breakdown_locked()
                        total_all = staging_all + active_snap_all + cached_all
                        if total_all > self._budget.max_temp_bytes:
                            self._builds_refused_temp_budget += 1
                            refusal = _refusal_temp_budget(
                                observed_bytes=total_all,
                                limit_bytes=self._budget.max_temp_bytes,
                                single_build=False,
                                detail=f"aggregate temporary bytes exceeded during {stage}",
                            )
                for path, fd in evict_now:
                    _cleanup_ephemeral_directory(path, fd)
                if refusal is not None:
                    raise refusal

            tree_limits = TreeReadLimits(
                max_total_bytes=min(TreeReadLimits().max_total_bytes, memory_limit)
            )
            assembler = ProjectionAssembler(
                ledger,
                accepted=coordinate,
                publication_directory=ephemeral_dir,
                bodies=bodies,
                accepted_coordinates_by_sequence=accepted_coordinates_by_sequence(),
                resolve_claim_digest=resolve_digest,
                max_database_bytes=max_db_bytes,
                on_stage_progress=_check_progress,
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
                        limit_bytes=max_db_bytes,
                        single_build=(max_db_bytes == single_limit),
                        detail="SQLite max_page_count ceiling hit during assembly",
                    ) from exc
                if isinstance(exc, ProjectionFormatError) and "byte limit" in str(exc).lower():
                    with self._lock:
                        self._builds_refused_memory_budget += 1
                    raise _refusal_memory_budget(
                        observed_bytes=max(build.tree_bytes, memory_limit + 1),
                        limit_bytes=memory_limit,
                        detail=str(exc),
                    ) from exc
                raise

            final_bytes = _directory_size(ephemeral_dir)
            if final_bytes > single_limit:
                with self._lock:
                    self._builds_refused_temp_budget += 1
                raise _refusal_temp_budget(
                    observed_bytes=final_bytes,
                    limit_bytes=single_limit,
                    single_build=True,
                    detail="completed build exceeded single-build temporary byte cap",
                )

            now = self._clock()
            wall_ms = (now - build.started_monotonic) * 1000.0
            entry = _SnapshotEntry(
                key=build.key,
                ephemeral_dir=ephemeral_dir,
                manifest_path=Path(result.manifest_path),
                lock_fd=lock_fd,
                byte_size=final_bytes,
                tree_bytes=build.tree_bytes,
                created_monotonic=now,
                last_used_monotonic=now,
                refcount=1,
            )

            with self._lock:
                # Re-check aggregate temp budget (evicting idle cache if needed).
                self._inflight.pop(build.key, None)
                self._evict_cache_for_bytes_locked(final_bytes, to_clean)
                staging_all, active_snap_all, cached_all = self._byte_breakdown_locked()
                total_after = staging_all + active_snap_all + cached_all + final_bytes
                if total_after > self._budget.max_temp_bytes:
                    # Put back into inflight temporarily so finally block cleans up properly.
                    self._inflight[build.key] = build
                    self._builds_refused_temp_budget += 1
                    raise _refusal_temp_budget(
                        observed_bytes=total_after,
                        limit_bytes=self._budget.max_temp_bytes,
                        single_build=False,
                        detail="completed build exceeded aggregate temporary byte budget",
                    )

                # Transfer ownership of lock_fd to entry (prevent double close in except).
                lock_fd = None
                entry.pending_waiters = build.waiters
                self._ready[build.key] = entry
                self._ready.move_to_end(build.key)
                self._entries[id(entry)] = entry
                self._builds_completed += 1
                self._update_peaks_locked()
                self._record_event_locked(
                    reason=build.reason,
                    key=build.key,
                    outcome="built",
                    wall_ms=wall_ms,
                    tree_bytes=build.tree_bytes,
                    staging_peak_bytes=max(build.peak_staging_bytes, final_bytes),
                    piece_bytes=final_bytes,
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
                piece_bytes=final_bytes,
                staging_peak_bytes=max(build.peak_staging_bytes, final_bytes),
            )
            for path, fd in to_clean:
                _cleanup_ephemeral_directory(path, fd)
            return entry

        except BaseException as exc:
            now = self._clock()
            wall_ms = (now - build.started_monotonic) * 1000.0
            with self._lock:
                self._inflight.pop(build.key, None)
                self._live_dirs.discard(ephemeral_dir)
                self._builds_failed += 1
                self._record_event_locked(
                    reason=build.reason,
                    key=build.key,
                    outcome="failed",
                    wall_ms=wall_ms,
                    tree_bytes=build.tree_bytes,
                    staging_peak_bytes=build.peak_staging_bytes,
                    piece_bytes=0,
                    detail=getattr(exc, "error_code", exc.__class__.__name__),
                )
                build.error = exc
                build.done = True
                build.condition.notify_all()
                self._slot_cond.notify_all()
            _cleanup_ephemeral_directory(ephemeral_dir, lock_fd)
            for path, fd in to_clean:
                _cleanup_ephemeral_directory(path, fd)
            logger.warning(
                "historical_projection_build_failed",
                reason=build.reason,
                instance_id=build.key.instance_id,
                git_oid=build.key.git_oid[:12],
                wall_ms=round(wall_ms, 1),
                error=getattr(exc, "error_code", exc.__class__.__name__),
            )
            raise
        finally:
            if history_reader is not None:
                try:
                    history_reader.close()
                except Exception:
                    pass

    def _release_entry(self, entry: _SnapshotEntry, *, invalidate: bool) -> None:
        to_clean: list[tuple[Path, int | None]] = []
        with self._lock:
            entry.refcount = max(0, entry.refcount - 1)
            if invalidate:
                entry.invalidated = True
            entry.last_used_monotonic = self._clock()
            if entry.refcount == 0 and entry.pending_waiters == 0:
                self._maybe_retire_idle_entry_locked(entry, to_clean)
            to_clean.extend(self._sweep_expired_locked(self._clock()))
            self._update_peaks_locked()
            self._slot_cond.notify_all()
        for path, fd in to_clean:
            _cleanup_ephemeral_directory(path, fd)

    def _maybe_retire_idle_entry_locked(
        self,
        entry: _SnapshotEntry,
        to_clean: list[tuple[Path, int | None]],
    ) -> None:
        """Decide whether an idle entry stays in the short-lived cache or is deleted now."""

        if entry.removed:
            return
        cache_cap = self._budget.effective_cache_bytes
        if entry.invalidated or cache_cap <= 0 or entry.byte_size > cache_cap:
            self._remove_ready_entry_locked(entry.key, entry, to_clean)
            return

        # Keep in LRU short-lived cache, enforcing cache_max_entries & cache_max_bytes.
        self._ready.move_to_end(entry.key)
        self._enforce_cache_bounds_locked(to_clean, keep=entry.key)

    def _enforce_cache_bounds_locked(
        self,
        to_clean: list[tuple[Path, int | None]],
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
            staging, active_snap, _ = self._byte_breakdown_locked()
            over_cache_bytes = cached_bytes > cache_cap
            over_cache_count = len(idle_entries) > max_entries
            over_total = (staging + active_snap + cached_bytes) > self._budget.max_temp_bytes
            if not (over_cache_bytes or over_cache_count or over_total):
                break
            # Evict oldest idle entry (avoiding `keep` if another idle entry exists).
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
        to_clean: list[tuple[Path, int | None]],
    ) -> None:
        """Evict LRU idle cached entries until ``needed_bytes`` fits within ``max_temp_bytes``."""

        while True:
            staging, active_snap, cached = self._byte_breakdown_locked()
            if staging + active_snap + cached + needed_bytes <= self._budget.max_temp_bytes:
                return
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
            self._cache_evictions_lru += 1

    def _evict_cache_to_fit_total_locked(
        self,
        to_clean: list[tuple[Path, int | None]],
    ) -> None:
        self._evict_cache_for_bytes_locked(0, to_clean)

    def _sweep_expired_locked(self, now: float) -> list[tuple[Path, int | None]]:
        to_clean: list[tuple[Path, int | None]] = []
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
        to_clean: list[tuple[Path, int | None]],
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
        to_clean.append((entry.ephemeral_dir, fd))

    def _byte_breakdown_locked(self) -> tuple[int, int, int]:
        staging = sum(b.staging_bytes for b in self._inflight.values())
        active_snap = sum(
            e.byte_size for e in self._entries.values() if e.refcount > 0 or e.pending_waiters > 0
        )
        cached = sum(
            e.byte_size
            for e in self._entries.values()
            if e.refcount == 0 and e.pending_waiters == 0
        )
        return staging, active_snap, cached

    def _update_peaks_locked(self) -> None:
        staging, active_snap, cached = self._byte_breakdown_locked()
        self._peak_staging_bytes = max(self._peak_staging_bytes, staging)
        self._peak_cache_bytes = max(self._peak_cache_bytes, cached)
        self._peak_temp_bytes = max(self._peak_temp_bytes, staging + active_snap + cached)

    def _record_event_locked(
        self,
        *,
        reason: str,
        key: HistoricalSnapshotKey,
        outcome: str,
        wall_ms: float,
        tree_bytes: int,
        staging_peak_bytes: int,
        piece_bytes: int,
        detail: str | None = None,
    ) -> None:
        _staging, _active_snap, cached = self._byte_breakdown_locked()
        self._recent_events.append(
            HistoricalBuildEvent(
                reason=reason,
                instance_id=key.instance_id,
                git_oid=key.git_oid,
                outcome=outcome,
                wall_ms=round(wall_ms, 2),
                tree_bytes=tree_bytes,
                staging_peak_bytes=staging_peak_bytes,
                piece_bytes=piece_bytes,
                active_builds=len(self._inflight),
                cached_bytes=cached,
                detail=detail,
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


def close_default_historical_projections() -> None:
    """Clean up all idle cached ephemeral projections on shutdown."""

    get_default_historical_projection_coordinator().close()


__all__ = [
    "EPHEMERAL_DIR_PREFIX",
    "EPHEMERAL_LOCK_FILE",
    "HistoricalBuildEvent",
    "HistoricalBuildStats",
    "HistoricalProjectionBudget",
    "HistoricalProjectionCoordinator",
    "HistoricalSnapshotKey",
    "close_default_historical_projections",
    "get_default_historical_projection_coordinator",
    "set_default_historical_projection_coordinator",
]
