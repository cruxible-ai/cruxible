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


def _make_short_root(prefix: str) -> Path:
    sample = REPOSITORY_ROOT / f"{prefix}{'0' * 8}" / "c" / ("0" * 16 + ".sock")
    if len(os.fsencode(sample)) <= 103:
        return Path(tempfile.mkdtemp(prefix=prefix, dir=REPOSITORY_ROOT))
    return Path(tempfile.mkdtemp(prefix=prefix))


@pytest.fixture()
def short_root(request: pytest.FixtureRequest) -> Path:
    root = _make_short_root(".b2-r3-")
    request.addfinalizer(lambda: _remove_root(root))
    request.addfinalizer(reset_registry)
    return root
