"""Share identical data blocks while keeping every provider file singly linked."""

import os
import secrets
import sqlite3
import stat
from collections.abc import Iterable
from contextlib import closing, suppress
from pathlib import Path

from cruxible_core.storage.file_clone import clone_file


def _clone_if_equal(donor: Path, target: Path) -> bool:
    """The catalog is a hint. Verify the clone's bytes before replacing the private target."""
    scratch = target.with_name(f".clone-{secrets.token_hex(12)}")
    try:
        source = os.open(donor, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            if not stat.S_ISREG(os.fstat(source).st_mode):
                return False
            if not clone_file(source, scratch, mode=stat.S_IMODE(target.stat().st_mode)):
                return False
        finally:
            os.close(source)
        with target.open("rb") as original, scratch.open("rb") as cloned:
            # Even an incorrect seal entry or a stale donor hint cannot change
            # the bytes that the independent installation verifier will see.
            while True:
                chunk = original.read(1024 * 1024)
                if cloned.read(1024 * 1024) != chunk:
                    return False
                if not chunk:
                    break
            os.fsync(cloned.fileno())
        os.replace(scratch, target)
        return True
    except OSError:
        # A collected donor or unsupported filesystem leaves the original copy in place.
        return False
    finally:
        scratch.unlink(missing_ok=True)


def share_provider_files(
    cache_root: Path, *, staging: Path, published: Path, files: Iterable[tuple[Path, str]]
) -> None:
    """Only a new installation or materialization visits its own input/seal inventory.

    Index weak donor locations by digest. The installation lock or private staging
    directory protects the destination. A concurrent GC/rebuild of a donor is harmless.
    """
    staging, published = staging.resolve(), published.resolve()
    cache_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    index = cache_root / "file-reuse.sqlite3"
    if index.is_symlink():
        return
    with suppress(sqlite3.Error), closing(sqlite3.connect(index, timeout=30)) as db, db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS donors (owner TEXT NOT NULL, relative TEXT NOT NULL,"
            " digest TEXT NOT NULL, PRIMARY KEY(owner,relative))"
        )
        db.execute("CREATE INDEX IF NOT EXISTS donors_by_digest ON donors(digest)")
        staged: dict[str, Path] = {}
        for relative, digest in files:
            if relative.is_absolute() or ".." in relative.parts:
                continue
            target = staging / relative
            if target.resolve() != target or not target.is_file():
                continue
            donor = staged.get(digest)
            if donor is None:
                row = db.execute(
                    "SELECT owner,relative FROM donors WHERE digest=? ORDER BY rowid DESC LIMIT 1",
                    (digest,),
                ).fetchone()
                if row is not None:
                    donor = Path(row[0]) / row[1]
            if donor is not None and donor != target:
                _clone_if_equal(donor, target)
            staged[digest] = target
            db.execute(
                "INSERT OR REPLACE INTO donors VALUES (?,?,?)",
                (str(published), str(relative), digest),
            )


def forget_provider_files(cache_root: Path, owner: Path) -> None:
    """Forget hints with this removed directory as donor, in one indexed delete."""
    index = cache_root / "file-reuse.sqlite3"
    if index.is_file() and not index.is_symlink():
        with suppress(sqlite3.Error), closing(sqlite3.connect(index)) as db, db:
            db.execute("DELETE FROM donors WHERE owner=?", (str(owner.resolve()),))
