"""Bounded operational exhaust store for provider settlement GC.

Persists two small, strictly bounded maps under ``exhaust/provider-settlement-gc.json``:

1. ``transitions``: per-settled-OID ``(prev_heads, prev_last_retired, new_heads)``
   snapshots recorded at acceptance time before MVCC eviction, so delayed
   settlement GC never triggers historical projection rebuilds after eviction.
2. ``pending_gc``: settled OIDs whose automatic post-acceptance custody GC
   failed (e.g. unreadable custody directory) or was skipped under lock
   contention, so acceptance receipts are never masked and cleanup retries on
   the next settlement or sweep.

All read-modify-write operations hold a dedicated leaf lock (thread lock +
per-call POSIX ``flock`` on a sibling lockfile, never caching open descriptors
across ``fork``) and replace the JSON file atomically.
"""

from __future__ import annotations

import json
import os
import secrets
import threading
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX
    fcntl = None  # type: ignore[assignment]

STORE_FILENAME = "provider-settlement-gc.json"
LOCK_FILENAME = "provider-settlement-gc.lock"
STORE_VERSION = 1
MAX_RETAINED_TRANSITIONS = 256
MAX_PENDING_GC_ENTRIES = 1024

_STORE_THREAD_LOCK = threading.Lock()


def _reset_thread_lock_after_fork() -> None:
    global _STORE_THREAD_LOCK
    _STORE_THREAD_LOCK = threading.Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_thread_lock_after_fork)


@dataclass(frozen=True, slots=True)
class ProviderHeadTransition:
    """Head paths before and after one accepted provider-touching generation."""

    prev_heads: Mapping[str, tuple[str, ...]]
    prev_last_retired: Mapping[str, tuple[str, ...]]
    new_heads: Mapping[str, tuple[str, ...]]


@dataclass(frozen=True, slots=True)
class PendingSettlementGcEntry:
    """Queued candidate GC keys for one settled generation awaiting retry."""

    settled_git_oid: str
    locks: tuple[str, ...]
    builds: tuple[str, ...]


def settlement_gc_store_path(instance_root: Path) -> Path:
    return instance_root / "exhaust" / STORE_FILENAME


def _settlement_gc_lock_path(instance_root: Path) -> Path:
    return instance_root / "exhaust" / LOCK_FILENAME


@contextmanager
def _store_lock(instance_root: Path) -> Iterator[None]:
    """Leaf lock (thread + process) around ``provider-settlement-gc.json``.

    Acquires no other locks and closes the lockfile descriptor before exit so
    no descriptor is ever shared across ``fork``.
    """

    exhaust_dir = instance_root / "exhaust"
    exhaust_dir.mkdir(parents=True, exist_ok=True)
    lock_path = _settlement_gc_lock_path(instance_root)
    with _STORE_THREAD_LOCK:
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_CLOEXEC", 0)
        fd = os.open(lock_path, flags, 0o600)
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                if fcntl is not None:
                    with suppress(OSError):
                        fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _empty_state() -> dict[str, Any]:
    return {"version": STORE_VERSION, "transitions": {}, "pending_gc": {}}


def _read_state_unlocked(instance_root: Path) -> dict[str, Any]:
    path = settlement_gc_store_path(instance_root)
    try:
        raw = path.read_bytes()
    except OSError:
        return _empty_state()
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return _empty_state()
    if not isinstance(parsed, dict) or parsed.get("version") != STORE_VERSION:
        return _empty_state()
    transitions = parsed.get("transitions")
    pending = parsed.get("pending_gc")
    return {
        "version": STORE_VERSION,
        "transitions": dict(transitions) if isinstance(transitions, dict) else {},
        "pending_gc": dict(pending) if isinstance(pending, dict) else {},
    }


def _write_state_unlocked(instance_root: Path, state: dict[str, Any]) -> None:
    exhaust_dir = instance_root / "exhaust"
    exhaust_dir.mkdir(parents=True, exist_ok=True)
    transitions: dict[str, Any] = state["transitions"]
    pending: dict[str, Any] = state["pending_gc"]
    if len(pending) > MAX_PENDING_GC_ENTRIES:
        excess = len(pending) - MAX_PENDING_GC_ENTRIES
        for stale_oid in list(pending)[:excess]:
            pending.pop(stale_oid, None)
    if len(transitions) > MAX_RETAINED_TRANSITIONS:
        # Evict oldest non-pending transitions first so pending retries keep their metadata.
        for oid in list(transitions):
            if len(transitions) <= MAX_RETAINED_TRANSITIONS:
                break
            if oid not in pending:
                transitions.pop(oid, None)
        while len(transitions) > MAX_RETAINED_TRANSITIONS:
            transitions.pop(next(iter(transitions)), None)
    encoded = json.dumps(state, separators=(",", ":")).encode("utf-8")
    tmp_path = exhaust_dir / f".{STORE_FILENAME}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
    target = settlement_gc_store_path(instance_root)
    try:
        with open(tmp_path, "wb") as handle:
            handle.write(encoded)
            handle.flush()
        os.replace(tmp_path, target)
    except BaseException:
        with suppress(OSError):
            tmp_path.unlink()
        raise


def _normalize_path_map(raw: Any) -> dict[str, tuple[str, ...]]:
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, tuple[str, ...]] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not isinstance(value, Sequence) or isinstance(value, str):
            continue
        out[key] = tuple(str(item) for item in value if isinstance(item, str))
    return out


def read_live_provider_heads_and_retired(
    connection: Any,
    provider_names: Sequence[str],
) -> dict[str, tuple[tuple[str, ...], tuple[str, ...]]]:
    """Read ``(head_paths, last_retired_paths)`` from live ``provider_heads``."""

    ordered = tuple(dict.fromkeys(provider_names))
    if not ordered:
        return {}
    marks = ",".join("?" for _ in ordered)
    out: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {name: ((), ()) for name in ordered}
    for pname, head_json, retired_json in connection.execute(
        "SELECT provider_name, head_paths_json, last_retired_paths_json "
        f"FROM main.provider_heads WHERE provider_name IN ({marks})",
        ordered,
    ):
        head_paths = tuple(str(p) for p in json.loads(str(head_json)))
        retired_paths = tuple(str(p) for p in json.loads(str(retired_json)))
        out[str(pname)] = (head_paths, retired_paths)
    return out


def read_live_provider_head_paths(
    connection: Any,
    provider_names: Sequence[str],
) -> dict[str, tuple[str, ...]]:
    """Read ``head_paths`` for ``provider_names`` from live ``provider_heads``."""

    ordered = tuple(dict.fromkeys(provider_names))
    if not ordered:
        return {}
    marks = ",".join("?" for _ in ordered)
    out: dict[str, tuple[str, ...]] = {name: () for name in ordered}
    for pname, head_json in connection.execute(
        f"SELECT provider_name, head_paths_json FROM main.provider_heads "
        f"WHERE provider_name IN ({marks})",
        ordered,
    ):
        out[str(pname)] = tuple(str(p) for p in json.loads(str(head_json)))
    return out


def record_provider_head_transition(
    instance_root: Path,
    *,
    settled_git_oid: str,
    prev_heads: Mapping[str, Sequence[str]],
    prev_last_retired: Mapping[str, Sequence[str]],
    new_heads: Mapping[str, Sequence[str]],
) -> None:
    """Persist one settled generation's provider head transition atomically."""

    entry = {
        "prev_heads": {str(k): [str(p) for p in v] for k, v in prev_heads.items()},
        "prev_last_retired": {str(k): [str(p) for p in v] for k, v in prev_last_retired.items()},
        "new_heads": {str(k): [str(p) for p in v] for k, v in new_heads.items()},
    }
    with _store_lock(instance_root):
        state = _read_state_unlocked(instance_root)
        transitions: dict[str, Any] = state["transitions"]
        transitions.pop(settled_git_oid, None)
        transitions[settled_git_oid] = entry
        _write_state_unlocked(instance_root, state)


def read_provider_head_transition(
    instance_root: Path,
    settled_git_oid: str,
) -> ProviderHeadTransition | None:
    """Read one persisted provider head transition without binding any projection."""

    state = _read_state_unlocked(instance_root)
    raw = state["transitions"].get(settled_git_oid)
    if not isinstance(raw, Mapping):
        return None
    return ProviderHeadTransition(
        prev_heads=_normalize_path_map(raw.get("prev_heads")),
        prev_last_retired=_normalize_path_map(raw.get("prev_last_retired")),
        new_heads=_normalize_path_map(raw.get("new_heads")),
    )


def enqueue_pending_settlement_gc(
    instance_root: Path,
    *,
    settled_git_oid: str,
    locks: Sequence[str],
    builds: Sequence[str],
) -> None:
    """Record pending GC candidate keys for ``settled_git_oid`` so failures retry."""

    norm_locks = list(dict.fromkeys(str(item) for item in locks if item))
    norm_builds = list(dict.fromkeys(str(item) for item in builds if item))
    if not norm_locks and not norm_builds:
        return
    with _store_lock(instance_root):
        state = _read_state_unlocked(instance_root)
        pending: dict[str, Any] = state["pending_gc"]
        existing = pending.get(settled_git_oid)
        if isinstance(existing, Mapping):
            prev_locks = existing.get("locks")
            prev_builds = existing.get("builds")
            if isinstance(prev_locks, list):
                norm_locks = list(dict.fromkeys([*(str(x) for x in prev_locks), *norm_locks]))
            if isinstance(prev_builds, list):
                norm_builds = list(dict.fromkeys([*(str(x) for x in prev_builds), *norm_builds]))
        pending.pop(settled_git_oid, None)
        pending[settled_git_oid] = {"locks": norm_locks, "builds": norm_builds}
        _write_state_unlocked(instance_root, state)


def read_pending_settlement_gc(instance_root: Path) -> tuple[PendingSettlementGcEntry, ...]:
    """Return all currently queued pending settlement GC entries."""

    state = _read_state_unlocked(instance_root)
    pending = state["pending_gc"]
    entries: list[PendingSettlementGcEntry] = []
    for oid, raw in pending.items():
        if not isinstance(oid, str) or not isinstance(raw, Mapping):
            continue
        raw_locks = raw.get("locks")
        raw_builds = raw.get("builds")
        locks = (
            tuple(str(x) for x in raw_locks if isinstance(x, str) and x)
            if isinstance(raw_locks, list)
            else ()
        )
        builds = (
            tuple(str(x) for x in raw_builds if isinstance(x, str) and x)
            if isinstance(raw_builds, list)
            else ()
        )
        if locks or builds:
            entries.append(
                PendingSettlementGcEntry(settled_git_oid=oid, locks=locks, builds=builds)
            )
    return tuple(entries)


def clear_pending_settlement_gc(
    instance_root: Path,
    settled_git_oids: Iterable[str] | None = None,
) -> None:
    """Remove completed settlement OIDs (or all pending entries when ``None``)."""

    if not settlement_gc_store_path(instance_root).exists():
        return
    to_remove = None if settled_git_oids is None else {str(oid) for oid in settled_git_oids if oid}
    if to_remove is not None and not to_remove:
        return
    with _store_lock(instance_root):
        state = _read_state_unlocked(instance_root)
        pending: dict[str, Any] = state["pending_gc"]
        if not pending:
            return
        changed = False
        if to_remove is None:
            pending.clear()
            changed = True
        else:
            for oid in to_remove:
                if oid in pending:
                    pending.pop(oid, None)
                    changed = True
        if changed:
            _write_state_unlocked(instance_root, state)
