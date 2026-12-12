"""Accepted MVCC projection generations past retention are evicted; evicted reads rebuild.

Generations are kept in ``projection.sqlite3`` for the coordinates reads keep
asking for: the serving head, the last ``RetentionSettings.generations``
accepted generations (never fewer than the head and its parent, which a read
binds while the next serving pointer is being published), and any generation a
reader pins. Every other accepted coordinate is rebuilt ephemerally from the
ledger tree and the body store the next time it is bound.

A reader pins a generation via a shared ``flock`` on ``.mvcc-pin-<gen>.lock``
for the life of its handle, in any process. Eviction takes the exclusive lock
without waiting, so a pinned generation is skipped; while eviction holds it, a
reader that opens the pin waits, then finds the generation gone and binds again
(``ProjectionEvicted``). A generation skipped because a handle in this process
pins it is tried again once that pin is released (``evict_or_wait``,
``released_mvcc_manifests``), never on a schedule.
"""

from __future__ import annotations

import fcntl
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Literal

from cruxible_client.contracts.errors import ProjectionIntegrityError
from cruxible_core.indexes.mvcc import (
    compact_mvcc_retired_rows,
    evict_mvcc_generation,
    has_mvcc_database,
    mvcc_generation_for_manifest_name,
    released_mvcc_manifests,
)
from cruxible_core.indexes.sqlite import ProjectionEvicted, load_projection_manifest

RETENTION_LOCK = ".projection-retention.lock"


@contextmanager
def retention_lock(directory: Path) -> Iterator[None]:
    """Exclude eviction and rebuild-on-miss in one publication directory, across processes."""

    descriptor = os.open(
        directory / RETENTION_LOCK,
        os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


def evict_projection(
    directory: Path,
    manifest_name: str,
    *,
    freed: list[int] | None = None,
    mvcc_gen: int | None = None,
) -> bool | None:
    """Delete one MVCC generation and its manifest unless a reader pins it.

    True: deleted. False: pinned by a reader (try again later). None: there is
    no valid manifest or orphaned MVCC generation of that name (absent, or
    recovery's to sweep). The caller holds ``retention_lock``.
    """

    manifest_path = directory / manifest_name
    if not manifest_path.exists():
        if has_mvcc_database(directory):
            orphaned_gen = (
                mvcc_gen
                if mvcc_gen is not None
                else mvcc_generation_for_manifest_name(directory, manifest_name)
            )
            if orphaned_gen is not None:
                outcome = evict_mvcc_generation(directory, manifest_name, 0, mvcc_gen=orphaned_gen)
                if outcome == "evicted":
                    return True
                if outcome in ("waiting", "held_elsewhere"):
                    return False
        return None
    try:
        manifest = load_projection_manifest(manifest_path)
    except ProjectionIntegrityError:
        return None
    try:
        manifest_size = manifest_path.stat().st_size
    except OSError:
        manifest_size = 0
    outcome = evict_mvcc_generation(
        directory, manifest_name, 0, mvcc_gen=manifest.pieces[0].mvcc_gen
    )
    if outcome == "evicted":
        if freed is not None and manifest_size > 0:
            freed.append(manifest_size)
        return True
    if outcome in ("waiting", "held_elsewhere"):
        return False
    return None


EvictionOutcome = Literal["evicted", "absent", "waiting", "held_elsewhere"]


def evict_or_wait(
    directory: Path,
    manifest_name: str,
    sequence: int,
    *,
    freed: list[int] | None = None,
    mvcc_gen: int | None = None,
) -> EvictionOutcome:
    """Evict one MVCC generation and its manifest, or say what it waits for.

    ``waiting``: a handle in this process pins it; its release puts it in
    ``released_mvcc_manifests``. ``held_elsewhere``: another process pins it.
    ``absent``: no valid manifest or orphaned MVCC row of that name. The caller
    holds ``retention_lock``.
    """

    manifest_path = directory / manifest_name
    if manifest_path.exists():
        try:
            manifest = load_projection_manifest(manifest_path)
        except ProjectionIntegrityError:
            return "absent"
        try:
            manifest_size = manifest_path.stat().st_size
        except OSError:
            manifest_size = 0
        mvcc_outcome = evict_mvcc_generation(
            directory, manifest_name, sequence, mvcc_gen=manifest.pieces[0].mvcc_gen
        )
        if mvcc_outcome == "evicted" and freed is not None and manifest_size > 0:
            freed.append(manifest_size)
        return mvcc_outcome
    if has_mvcc_database(directory):
        orphaned_gen = (
            mvcc_gen
            if mvcc_gen is not None
            else mvcc_generation_for_manifest_name(directory, manifest_name)
        )
        if orphaned_gen is not None:
            return evict_mvcc_generation(directory, manifest_name, sequence, mvcc_gen=orphaned_gen)
    return "absent"


__all__ = [
    "RETENTION_LOCK",
    "EvictionOutcome",
    "ProjectionEvicted",
    "compact_mvcc_retired_rows",
    "evict_or_wait",
    "evict_projection",
    "released_mvcc_manifests",
    "retention_lock",
]
