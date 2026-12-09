"""Copy-on-write clones of an open regular file, where the filesystem supports them."""

import os
import sys
from pathlib import Path


def clone_file(source: int, destination: Path, *, mode: int) -> bool:
    """Create a private inode at a new path. Leave an existing path untouched."""
    created = False
    try:
        if sys.platform == "darwin":
            import ctypes

            libc = ctypes.CDLL(None, use_errno=True)
            if libc.fclonefileat(source, -2, os.fsencode(destination), 0) != 0:
                return False
            created = True
        elif sys.platform.startswith("linux"):
            import fcntl

            fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            created = True
            try:
                fcntl.ioctl(fd, 0x40049409, source)  # FICLONE
            finally:
                os.close(fd)
        else:
            return False
        os.chmod(destination, mode)
    except (AttributeError, OSError):
        if created:
            destination.unlink(missing_ok=True)
        return False
    return True
