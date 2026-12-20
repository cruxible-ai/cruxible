"""Round-3 probe support: short state roots (AF_UNIX 103-byte ceiling)."""

from __future__ import annotations

import os
import shutil
import tempfile
import time
from pathlib import Path

import pytest

from cruxible_core.server.registry import reset_registry

REPOSITORY_ROOT = Path(__file__).resolve().parents[3]


def _remove_root(root: Path) -> None:
    shutil.rmtree(root, ignore_errors=True)
    if os.path.lexists(root):
        time.sleep(0.05)
        shutil.rmtree(root, ignore_errors=True)


def _short_parent(prefix: str) -> Path | None:
    sample = REPOSITORY_ROOT / f"{prefix}{'0' * 8}" / "c" / ("0" * 16 + ".sock")
    if len(os.fsencode(sample)) <= 103:
        return REPOSITORY_ROOT
    tmp = Path("/tmp")
    return tmp if tmp.is_dir() else None


@pytest.fixture()
def short_root(request: pytest.FixtureRequest) -> Path:
    prefix = ".b2-r3-"
    root = Path(tempfile.mkdtemp(prefix=prefix, dir=_short_parent(prefix)))
    request.addfinalizer(lambda: _remove_root(root))
    request.addfinalizer(reset_registry)
    return root
