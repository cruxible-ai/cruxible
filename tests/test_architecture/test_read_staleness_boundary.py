"""Architecture law: only ``next`` derives Claim staleness / attention.

Ruling: ``get``, ``query``, and saved-query read paths never recalculate whether
a Claim needs attention (dependency staleness, snapshot drift, etc.), and there
is no ``dependency_stale`` read flag. Legitimate reads of ``next``'s own answer
(such as ``claim_unsure_holds`` in ``read_flags.py``) remain explicitly allowed.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import get_args

from cruxible_client.contracts.get_reads import ReadFlag
from cruxible_core.service.discovery.read_flags import FLAG_ORDER

REPO_ROOT = Path(__file__).resolve().parents[2]

READ_PATH_MODULES: tuple[Path, ...] = (
    REPO_ROOT / "src/cruxible_core/service/discovery/get.py",
    REPO_ROOT / "src/cruxible_core/service/discovery/compact_query.py",
    REPO_ROOT / "src/cruxible_core/service/discovery/query.py",
    REPO_ROOT / "src/cruxible_core/service/discovery/read_flags.py",
    REPO_ROOT / "src/cruxible_core/service/discovery/pair_reads.py",
    REPO_ROOT / "src/cruxible_core/query/engine.py",
    REPO_ROOT / "src/cruxible_core/query/backends.py",
    REPO_ROOT / "src/cruxible_core/query/cards.py",
)

# Only next's unsure-hold lookup is permitted from next/staleness modules in read paths.
ALLOWED_NEXT_IMPORTS: dict[Path, frozenset[tuple[str, str]]] = {
    REPO_ROOT / "src/cruxible_core/service/discovery/read_flags.py": frozenset(
        {("cruxible_core.service.discovery.next", "claim_unsure_holds")}
    ),
}

FORBIDDEN_MODULE_PREFIXES: tuple[str, ...] = (
    "cruxible_core.service.discovery.next",
    "cruxible_core.consumers.next",
    "cruxible_core.query.impact",
    "cruxible_client.contracts.snapshot_selectors",
)

FORBIDDEN_IDENTIFIERS: frozenset[str] = frozenset(
    {
        "dependency_stale",
        "served_stale_based_on_claims",
        "build_dependency_impact",
        "evaluate_snapshot_selector_drift",
        "_direct_dependency_stale_claims",
    }
)


def test_read_flags_exclude_dependency_stale() -> None:
    expected = ("stale", "contested", "contradicted", "uncovered", "unsure_hold")
    assert get_args(ReadFlag) == expected
    assert FLAG_ORDER == expected
    assert "dependency_stale" not in get_args(ReadFlag)
    assert "dependency_stale" not in FLAG_ORDER


def test_read_paths_do_not_derive_staleness_or_import_next_internals() -> None:
    violations: list[str] = []
    for path in READ_PATH_MODULES:
        rel = path.relative_to(REPO_ROOT)
        allowed = ALLOWED_NEXT_IMPORTS.get(path, frozenset())
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                if any(
                    node.module == prefix or node.module.startswith(prefix + ".")
                    for prefix in FORBIDDEN_MODULE_PREFIXES
                ):
                    for alias in node.names:
                        if (node.module, alias.name) not in allowed:
                            violations.append(
                                f"{rel}:{node.lineno}: forbidden import "
                                f"`from {node.module} import {alias.name}`"
                            )
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if any(
                        alias.name == prefix or alias.name.startswith(prefix + ".")
                        for prefix in FORBIDDEN_MODULE_PREFIXES
                    ):
                        violations.append(f"{rel}:{node.lineno}: forbidden import `{alias.name}`")
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                if node.value in FORBIDDEN_IDENTIFIERS:
                    violations.append(f"{rel}:{node.lineno}: forbidden literal {node.value!r}")
            elif isinstance(node, ast.Name) and node.id in FORBIDDEN_IDENTIFIERS:
                violations.append(f"{rel}:{node.lineno}: forbidden name `{node.id}`")
            elif isinstance(node, ast.Attribute) and node.attr in FORBIDDEN_IDENTIFIERS:
                violations.append(f"{rel}:{node.lineno}: forbidden attribute `.{node.attr}`")
    assert not violations, (
        "get/query/saved-query read paths must not derive staleness themselves:\n"
        + "\n".join(violations)
    )
