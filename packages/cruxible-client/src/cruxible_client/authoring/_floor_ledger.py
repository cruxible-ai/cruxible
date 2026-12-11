"""Pure-stdlib reader for ``.cruxible/floor/sources/LEDGER`` workspace entries.

Shared by ``workspace.py`` (floor-only ``orient --json`` within the CLI startup
module budget) and ``source_file.py`` (``load_local_workspace_sources``) so
ledger parsing and path validation live in one leaf module.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Mapping
from pathlib import Path, PurePosixPath

from cruxible_client._safe_files import read_regular_file
from cruxible_client.contracts.errors import CruxibleError
from cruxible_client.contracts.workspace_layout import workspace_path

_FORBIDDEN_COMPONENTS = frozenset({".git", ".cruxible"})


def read_floor_ledger_workspace_sources(
    resolved_root: Path,
    aliases: Mapping[str, Path],
) -> dict[str, tuple[str, Path]]:
    """Map ``source_id -> (display_path, local_path)`` from ``.cruxible/floor/sources/LEDGER``."""

    try:
        ledger_path = workspace_path(resolved_root, "floor/sources/LEDGER")
    except (OSError, ValueError, CruxibleError):
        return {}
    if not ledger_path.is_file():
        return {}
    try:
        text = read_regular_file(ledger_path).decode("utf-8", errors="replace")
    except OSError:
        return {}
    resolved: dict[str, tuple[str, Path]] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith("source_id"):
            continue
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        sid = parts[0].strip()
        locator = parts[2].strip()
        if not locator.startswith("workspace:"):
            continue
        ws_root, sep, rel = locator.removeprefix("workspace:").partition(":")
        if (
            not sep
            or not ws_root
            or not rel
            or len(rel) > 4096
            or rel.startswith("/")
            or rel.endswith("/")
            or "\\" in rel
            or (len(rel) >= 2 and rel[1] == ":" and rel[0].isascii() and rel[0].isalpha())
            or unicodedata.normalize("NFC", rel) != rel
            or any(ord(ch) < 32 or ord(ch) == 127 or ch == "\ufeff" for ch in rel)
        ):
            continue
        rel_parts = rel.split("/")
        if any(
            part in ("", ".", "..")
            or part != part.strip()
            or part.casefold() in _FORBIDDEN_COMPONENTS
            for part in rel_parts
        ):
            continue
        base = aliases.get(ws_root)
        if base is None:
            continue
        base_resolved = base.expanduser().resolve()
        candidate = (base_resolved / PurePosixPath(rel)).resolve()
        if not candidate.is_relative_to(base_resolved):
            continue
        rel_resolved = candidate.relative_to(base_resolved)
        if any(part.casefold() in _FORBIDDEN_COMPONENTS for part in rel_resolved.parts):
            continue
        display = (
            candidate.relative_to(resolved_root).as_posix()
            if candidate.is_relative_to(resolved_root)
            else str(candidate)
        )
        resolved[sid] = (display, candidate)
    return resolved
