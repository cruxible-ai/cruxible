"""Hatch build hook validating bundled user documentation inputs.

Before Hatch builds an sdist or wheel, confirm that ``docs/`` is a real
directory (not a symlink) and that every allowlisted ``docs/*.md`` input is a
regular non-symlink file so symlinked files or directories at allowlisted names
can never leak into a release archive.
"""

from __future__ import annotations

import os
import stat
import tomllib
from pathlib import Path
from typing import Any

try:
    from hatchling.builders.hooks.plugin.interface import BuildHookInterface
except ModuleNotFoundError:  # pragma: no cover - direct unit-test import outside build venv

    class BuildHookInterface:  # type: ignore[no-redef]
        root: str


def _allowlisted_doc_paths(root: Path) -> tuple[str, ...]:
    pyproject = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    hatch = pyproject.get("tool", {}).get("hatch", {}).get("build", {}).get("targets", {})
    wheel_fi = hatch.get("wheel", {}).get("force-include", {})
    sdist_fi = hatch.get("sdist", {}).get("force-include", {})
    paths = sorted(
        {
            key
            for mapping in (wheel_fi, sdist_fi)
            if isinstance(mapping, dict)
            for key, dest in mapping.items()
            if isinstance(key, str)
            and isinstance(dest, str)
            and (
                key.startswith("docs/")
                or dest.startswith("cruxible_core/bundled_docs/")
                or key == "packages/cruxible-client/README.md"
            )
        }
    )
    if not paths:
        raise RuntimeError("pyproject.toml defines no allowlisted docs/ force-include entries")
    return tuple(paths)


def validate_bundled_doc_inputs(root: Path) -> None:
    """Fail closed unless ``docs/`` and every allowlisted doc input are real regular files."""

    docs_dir = root / "docs"
    try:
        dir_stat = os.lstat(docs_dir)
    except OSError as exc:
        raise RuntimeError(f"bundled docs directory {docs_dir} is unavailable: {exc}") from exc
    if stat.S_ISLNK(dir_stat.st_mode) or not stat.S_ISDIR(dir_stat.st_mode):
        raise RuntimeError(f"bundled docs directory {docs_dir} must be a real directory")

    for rel in _allowlisted_doc_paths(root):
        path = root / rel
        try:
            entry_stat = os.lstat(path)
        except OSError as exc:
            raise RuntimeError(f"bundled doc input {rel!r} is missing: {exc}") from exc
        if stat.S_ISLNK(entry_stat.st_mode):
            raise RuntimeError(f"bundled doc input {rel!r} must not be a symbolic link")
        if not stat.S_ISREG(entry_stat.st_mode):
            raise RuntimeError(f"bundled doc input {rel!r} must be a regular file")


class CustomBuildHook(BuildHookInterface):
    """Validate bundled docs inputs before both sdist and wheel builds."""

    def initialize(self, version: str, build_data: dict[str, Any]) -> None:
        del version, build_data
        validate_bundled_doc_inputs(Path(self.root))
