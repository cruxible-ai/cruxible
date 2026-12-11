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
_OPEN_MEMBERSHIP_FDS: set[int] = set()


def _before_fork_membership_locks() -> None:
    _MEMBERSHIP_LOCKS_GUARD.acquire()


def _after_fork_in_parent_membership_locks() -> None:
    _MEMBERSHIP_LOCKS_GUARD.release()


def _reset_membership_locks_after_fork() -> None:
    """Clear inherited lock ownership and open flock descriptors in a forked child."""

    global _MEMBERSHIP_LOCKS_GUARD, _MEMBERSHIP_LOCKS, _HELD_MEMBERSHIP_FDS, _OPEN_MEMBERSHIP_FDS
    fds = tuple(_OPEN_MEMBERSHIP_FDS)
    _MEMBERSHIP_LOCKS_GUARD = threading.Lock()
    _MEMBERSHIP_LOCKS = {}
    _HELD_MEMBERSHIP_FDS = threading.local()
    _OPEN_MEMBERSHIP_FDS = set()
    for fd in fds:
        try:
            os.close(fd)
        except OSError:
            pass


if hasattr(os, "register_at_fork"):
    os.register_at_fork(
        before=_before_fork_membership_locks,
        after_in_parent=_after_fork_in_parent_membership_locks,
        after_in_child=_reset_membership_locks_after_fork,
    )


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
    ``flock`` on ``<state_root>/daemon/.instance-membership.lock``. Fork-safe
    via ``os.register_at_fork(...)``.
    Canonical lock order: provider env ``use_lock``/``builder_lock`` ->
    ``instance_membership_lock`` -> ``PlaybillInstanceManager._lock`` ->
    sorted instance ``holding_accepted_head()`` (``_state_lock`` -> ``activation_lock``).
    """

    resolved = state_root.resolve()
    owner_pid = os.getpid()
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
                if os.getpid() == owner_pid:
                    held[resolved] -= 1
                    if held[resolved] == 0:
                        del held[resolved]
            return
        lock_dir = resolved / "daemon"
        lock_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock_path = lock_dir / ".instance-membership.lock"
        flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
        # Keep open+register and unregister+close each atomic under
        # _MEMBERSHIP_LOCKS_GUARD (which before-fork acquires) so os.fork()
        # can never inherit an unregistered lock descriptor.
        with _MEMBERSHIP_LOCKS_GUARD:
            fd = os.open(lock_path, flags, 0o600)
            _OPEN_MEMBERSHIP_FDS.add(fd)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            held[resolved] = 1
            try:
                yield
            finally:
                if os.getpid() == owner_pid:
                    held.pop(resolved, None)
                    fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            if os.getpid() == owner_pid:
                with _MEMBERSHIP_LOCKS_GUARD:
                    _OPEN_MEMBERSHIP_FDS.discard(fd)
                    os.close(fd)


def fsync_directory(path: Path) -> None:
    """Flush ``path``'s directory entries, so a rename or create inside it is durable."""

    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


__all__ = ["fsync_directory", "instance_membership_lock"]
