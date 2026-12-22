"""Private, atomic cursor files shared by hook check and watch."""

import errno
import json
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile


def _refuse_symlinks(path: Path) -> None:
    if path.parent.is_symlink() or path.is_symlink():
        raise PermissionError(f"Refusing symlink cursor path {path}")


def _cursor_directory(path: Path) -> os.stat_result:
    _refuse_symlinks(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    parent = path.parent.lstat()
    if not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.geteuid() or parent.st_mode & 0o022:
        raise PermissionError(
            f"Cursor directory {path.parent} must be owned by you and writable only by you"
        )
    return parent


@contextmanager
def cursor_lock(path: Path) -> Iterator[None]:
    """Lock the directory inode, which survives atomic replacement of the cursor."""
    import fcntl

    _cursor_directory(path)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        if not os.path.samestat(os.fstat(fd), _cursor_directory(path)):
            raise PermissionError(f"Cursor directory changed while locking {path.parent}")
        yield
    finally:
        os.close(fd)


def load_cursor(path: Path | None) -> str | None:
    if path is None:
        return None
    _refuse_symlinks(path)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EMLINK):
            raise PermissionError(f"Refusing symlink cursor path {path}") from exc
        raise
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise PermissionError(f"Cursor path is not a regular file: {path}")
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            fd = -1
            value = json.load(handle)
    finally:
        if fd != -1:
            os.close(fd)
    if not isinstance(value, dict) or not isinstance(value.get("cursor"), str):
        raise ValueError(f"Invalid cursor file {path}")
    return str(value["cursor"])


def save_cursor(path: Path, cursor: str) -> None:
    _cursor_directory(path)
    staged: Path | None = None
    try:
        with NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as tmp:
            staged = Path(tmp.name)
            os.fchmod(tmp.fileno(), 0o600)
            json.dump({"cursor": cursor}, tmp)
            tmp.flush()
            os.fsync(tmp.fileno())
        staged.replace(path)
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)
