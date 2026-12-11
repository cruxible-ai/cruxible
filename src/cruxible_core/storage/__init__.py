"""Storage package root.

PC-F deleted the SQLite graph repository and the storage protocols it
implemented, so the lazy compatibility export map they backed is gone with
them. :mod:`cruxible_core.indexes.sqlite` is the only backend
left and is imported directly by its callers.
"""

from __future__ import annotations

import fcntl
import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

_MEMBERSHIP_LOCKS_GUARD = threading.Lock()
_MEMBERSHIP_LOCKS: dict[Path, threading.RLock] = {}
_HELD_MEMBERSHIP_FDS = threading.local()


def _state_root_rlock(root: Path) -> threading.RLock:
    with _MEMBERSHIP_LOCKS_GUARD:
        lock = _MEMBERSHIP_LOCKS.get(root)
        if lock is None:
            lock = threading.RLock()
            _MEMBERSHIP_LOCKS[root] = lock
        return lock


@contextmanager
def instance_membership_lock(state_root: Path) -> Iterator[None]:
    """Serialize sibling-instance registration/initialization against shared-env GC.

    Thread-reentrant and cross-process via per-root ``RLock`` plus exclusive
    ``flock`` on ``<state_root>/daemon/.instance-membership.lock``.
    Canonical lock order: provider env ``use_lock``/``builder_lock`` ->
    ``instance_membership_lock`` -> ``PlaybillInstanceManager._lock`` ->
    sorted instance ``holding_accepted_head()`` (``_state_lock`` -> ``activation_lock``).
    """

    resolved = state_root.resolve()
    rlock = _state_root_rlock(resolved)
    with rlock:
        held: dict[Path, int] | None = getattr(_HELD_MEMBERSHIP_FDS, "counts", None)
        if held is None:
            held = {}
            _HELD_MEMBERSHIP_FDS.counts = held
        depth = held.get(resolved, 0)
        if depth > 0:
            held[resolved] = depth + 1
            try:
                yield
            finally:
                held[resolved] -= 1
                if held[resolved] == 0:
                    del held[resolved]
            return
        lock_dir = resolved / "daemon"
        lock_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock_path = lock_dir / ".instance-membership.lock"
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            held[resolved] = 1
            try:
                yield
            finally:
                held.pop(resolved, None)
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def fsync_directory(path: Path) -> None:
    """Flush ``path``'s directory entries, so a rename or create inside it is durable."""

    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


__all__ = ["fsync_directory", "instance_membership_lock"]
