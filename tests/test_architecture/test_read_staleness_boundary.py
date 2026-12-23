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
SRC_ROOT = REPO_ROOT / "src"

#: Read packages dynamically walked so any new helper module is guarded automatically.
READ_PACKAGES: tuple[Path, ...] = (
    SRC_ROOT / "cruxible_core/query",
    SRC_ROOT / "cruxible_core/service/discovery",
)

#: Non-get/query modules within those packages that legitimately own or read ``next`` / impact.
EXEMPT_MODULES: frozenset[Path] = frozenset(
    {
        SRC_ROOT / "cruxible_core/query/impact.py",
        SRC_ROOT / "cruxible_core/service/discovery/next.py",
        SRC_ROOT / "cruxible_core/service/discovery/work_leases.py",
        SRC_ROOT / "cruxible_core/service/discovery/orient.py",
        SRC_ROOT / "cruxible_core/service/discovery/operational.py",
        SRC_ROOT / "cruxible_core/service/discovery/sources.py",
    }
)

# Only next's unsure-hold lookup is permitted from next/staleness modules in read paths.
ALLOWED_NEXT_IMPORTS: dict[Path, frozenset[tuple[str, str]]] = {
    SRC_ROOT / "cruxible_core/service/discovery/read_flags.py": frozenset(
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
        "stale_input_entries",
    }
)


def _is_forbidden_module(module_name: str) -> bool:
    return any(
        module_name == prefix or module_name.startswith(prefix + ".")
        for prefix in FORBIDDEN_MODULE_PREFIXES
    )


def _module_name_for_path(path: Path) -> str:
    rel = path.relative_to(SRC_ROOT).with_suffix("")
    parts = list(rel.parts)
    if parts and parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _resolve_import_from_base(module_name: str, *, is_package: bool, node: ast.ImportFrom) -> str:
    if node.level == 0:
        return node.module or ""
    parts = module_name.split(".")
    pkg_parts = parts if is_package else parts[:-1]
    ascend = node.level - 1
    if ascend > len(pkg_parts):
        return node.module or ""
    base_parts = pkg_parts[: len(pkg_parts) - ascend]
    if node.module:
        base_parts.extend(node.module.split("."))
    return ".".join(base_parts)


def _scan_module_source(
    source: str,
    *,
    module_name: str,
    rel_path: str,
    is_package: bool = False,
    allowed: frozenset[tuple[str, str]] = frozenset(),
) -> list[str]:
    violations: list[str] = []
    tree = ast.parse(source, filename=rel_path)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            base = _resolve_import_from_base(module_name, is_package=is_package, node=node)
            base_forbidden = bool(base) and _is_forbidden_module(base)
            for alias in node.names:
                target = f"{base}.{alias.name}" if base else alias.name
                if base_forbidden:
                    if alias.name == "*" or (base, alias.name) not in allowed:
                        violations.append(
                            f"{rel_path}:{node.lineno}: forbidden import "
                            f"`from {base} import {alias.name}`"
                        )
                elif alias.name != "*" and _is_forbidden_module(target):
                    violations.append(
                        f"{rel_path}:{node.lineno}: forbidden module import "
                        f"`from {base or '.'} import {alias.name}` -> `{target}`"
                    )
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if _is_forbidden_module(alias.name):
                    violations.append(f"{rel_path}:{node.lineno}: forbidden import `{alias.name}`")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if node.value in FORBIDDEN_IDENTIFIERS:
                violations.append(f"{rel_path}:{node.lineno}: forbidden literal {node.value!r}")
        elif isinstance(node, ast.Name) and node.id in FORBIDDEN_IDENTIFIERS:
            violations.append(f"{rel_path}:{node.lineno}: forbidden name `{node.id}`")
        elif isinstance(node, ast.Attribute) and node.attr in FORBIDDEN_IDENTIFIERS:
            violations.append(f"{rel_path}:{node.lineno}: forbidden attribute `.{node.attr}`")
    return violations


def _read_path_modules() -> tuple[Path, ...]:
    found: list[Path] = []
    for pkg in READ_PACKAGES:
        for path in sorted(pkg.rglob("*.py")):
            if path not in EXEMPT_MODULES:
                found.append(path)
    return tuple(found)


def test_read_flags_exclude_dependency_stale() -> None:
    expected = ("stale", "contested", "contradicted", "uncovered", "unsure_hold")
    assert get_args(ReadFlag) == expected
    assert FLAG_ORDER == expected
    assert "dependency_stale" not in get_args(ReadFlag)
    assert "dependency_stale" not in FLAG_ORDER


def test_read_paths_do_not_derive_staleness_or_import_next_internals() -> None:
    modules = _read_path_modules()
    assert SRC_ROOT / "cruxible_core/service/discovery/get.py" in modules
    assert SRC_ROOT / "cruxible_core/query/engine.py" in modules
    violations: list[str] = []
    for path in modules:
        violations.extend(
            _scan_module_source(
                path.read_text(encoding="utf-8"),
                module_name=_module_name_for_path(path),
                rel_path=str(path.relative_to(REPO_ROOT)),
                is_package=path.name == "__init__.py",
                allowed=ALLOWED_NEXT_IMPORTS.get(path, frozenset()),
            )
        )
    assert not violations, (
        "get/query/saved-query read paths must not derive staleness themselves:\n"
        + "\n".join(violations)
    )


def test_staleness_boundary_detector_catches_aliased_and_relative_imports() -> None:
    aliased = (
        "from cruxible_core.service.discovery import next as attention\n"
        "def f():\n"
        "    return attention.stale_input_entries()\n"
    )
    aliased_violations = _scan_module_source(
        aliased,
        module_name="cruxible_core.service.discovery.helper_sneaky",
        rel_path="src/cruxible_core/service/discovery/helper_sneaky.py",
    )
    assert any("cruxible_core.service.discovery.next" in v for v in aliased_violations)
    assert any("stale_input_entries" in v for v in aliased_violations)

    relative = "from . import next as attention\n"
    relative_violations = _scan_module_source(
        relative,
        module_name="cruxible_core.service.discovery.helper_rel",
        rel_path="src/cruxible_core/service/discovery/helper_rel.py",
    )
    assert any("cruxible_core.service.discovery.next" in v for v in relative_violations)

    relative_parent = "from ..consumers import next as next_pkg\n"
    parent_violations = _scan_module_source(
        relative_parent,
        module_name="cruxible_core.query.helper_parent",
        rel_path="src/cruxible_core/query/helper_parent.py",
    )
    assert any("cruxible_core.consumers.next" in v for v in parent_violations)

    dotted = "import cruxible_core.service.discovery.next as attention\n"
    dotted_violations = _scan_module_source(
        dotted,
        module_name="cruxible_core.query.helper_dotted",
        rel_path="src/cruxible_core/query/helper_dotted.py",
    )
    assert any("cruxible_core.service.discovery.next" in v for v in dotted_violations)

    allowed_holds = "from cruxible_core.service.discovery.next import claim_unsure_holds\n"
    assert (
        _scan_module_source(
            allowed_holds,
            module_name="cruxible_core.service.discovery.read_flags",
            rel_path="src/cruxible_core/service/discovery/read_flags.py",
            allowed=frozenset({("cruxible_core.service.discovery.next", "claim_unsure_holds")}),
        )
        == []
    )
