"""Dependency laws for the daemon/SDK package split."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CLIENT_ROOT = ROOT / "packages" / "cruxible-client" / "src" / "cruxible_client"
CORE_ROOT = ROOT / "src" / "cruxible_core"

# These modules run on the caller side despite sharing the daemon distribution.
# G7 may rebuild them over the public SDK. They are deliberately excluded from
# the daemon half of D2; the closed list prevents that exception from spreading.
# `adapters/` holds caller-side code the CLI and MCP surfaces share (it
# belongs to neither surface alone).
CLIENT_ADAPTER_PREFIXES = ("adapters/", "cli/", "client/", "mcp/")
LEGACY_CLIENT_SIGNING_BRIDGES = {"ledger/signing.py"}
# This workspace-output consumer reuses the floor writer, and the world-stub
# renderer and writer it delivers beside the floor; it imports neither transport
# nor signing. Keep the exception to this one module and these imports.
WORKSPACE_OUTPUT_ADAPTER_IMPORTS = {
    ("consumers/floor.py", "cruxible_client.authoring.workspace"),
    ("consumers/floor.py", "cruxible_client.authoring.world_stub"),
}
LEGACY_ERROR_BRIDGES = {"errors.py", "server/errors.py"}


def _absolute_imports(path: Path) -> tuple[str, ...]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    result: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            result.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            result.append(node.module)
    return tuple(result)


def _python_sources(root: Path) -> tuple[Path, ...]:
    return tuple(sorted(path for path in root.rglob("*.py") if path.is_file()))


def _is_contract_import(module: str) -> bool:
    return module == "cruxible_client.contracts" or module.startswith("cruxible_client.contracts.")


def test_d1_client_package_never_imports_daemon_package() -> None:
    violations = [
        f"{path.relative_to(ROOT)} -> {module}"
        for path in _python_sources(CLIENT_ROOT)
        for module in _absolute_imports(path)
        if module == "cruxible_core" or module.startswith("cruxible_core.")
    ]
    assert violations == []


def test_d2_daemon_domain_imports_only_client_contracts() -> None:
    violations: list[str] = []
    for path in _python_sources(CORE_ROOT):
        relative = path.relative_to(CORE_ROOT).as_posix()
        if relative.startswith(CLIENT_ADAPTER_PREFIXES) or relative in (
            LEGACY_ERROR_BRIDGES | LEGACY_CLIENT_SIGNING_BRIDGES
        ):
            continue
        for module in _absolute_imports(path):
            if (relative, module) in WORKSPACE_OUTPUT_ADAPTER_IMPORTS:
                continue
            if module == "cruxible_client":
                # ``from cruxible_client import contracts`` is the package form
                # used by generated HTTP request/response models.
                tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
                root_import_is_contracts_only = all(
                    not isinstance(node, ast.ImportFrom)
                    or node.module != "cruxible_client"
                    or {alias.name for alias in node.names} <= {"contracts"}
                    for node in ast.walk(tree)
                )
                if root_import_is_contracts_only:
                    continue
            if module.startswith("cruxible_client") and not _is_contract_import(module):
                violations.append(f"{path.relative_to(ROOT)} -> {module}")
    assert violations == []


def test_d2_authoring_and_transport_exceptions_are_client_adapters_only() -> None:
    violations = [
        f"{path.relative_to(ROOT)} -> {module}"
        for path in _python_sources(CORE_ROOT)
        for module in _absolute_imports(path)
        if module.startswith(("cruxible_client.authoring", "cruxible_client.transport"))
        and not path.relative_to(CORE_ROOT).as_posix().startswith(CLIENT_ADAPTER_PREFIXES)
        and path.relative_to(CORE_ROOT).as_posix() not in LEGACY_CLIENT_SIGNING_BRIDGES
        and (path.relative_to(CORE_ROOT).as_posix(), module) not in WORKSPACE_OUTPUT_ADAPTER_IMPORTS
    ]
    assert violations == []


def _import_targets(tree: ast.AST, relative: Path) -> tuple[str, ...]:
    targets = []
    package = ["cruxible_core", *relative.parts[:-1]]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            targets.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                prefix = package[: len(package) - node.level + 1]
                module = ".".join(
                    [*prefix, *([] if node.module is None else node.module.split("."))]
                )
            else:
                module = node.module or ""
            targets.append(module)
            targets.extend(f"{module}.{alias.name}" for alias in node.names)
    return tuple(targets)


def test_daemon_domain_never_imports_client_signing_custody() -> None:
    # One legacy caller-side bridge preserves old imports. Neither the bridge
    # nor the client implementation may enter the daemon's dependency graph.
    forbidden = {"cruxible_core.ledger.signing", "cruxible_client.authoring.signing"}
    violations = []
    for path in _python_sources(CORE_ROOT):
        relative = path.relative_to(CORE_ROOT)
        if (
            relative.as_posix().startswith(CLIENT_ADAPTER_PREFIXES)
            or relative.as_posix() in LEGACY_CLIENT_SIGNING_BRIDGES
        ):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for module in _import_targets(tree, relative):
            if module in forbidden:
                violations.append(f"{relative} -> {module}")
    assert violations == []


@pytest.mark.parametrize(
    "statement,relative,target",
    [
        (
            "import cruxible_core.ledger.signing",
            "ledger/domain.py",
            "cruxible_core.ledger.signing",
        ),
        (
            "from cruxible_core.ledger import signing",
            "ledger/domain.py",
            "cruxible_core.ledger.signing",
        ),
        (
            "from .signing import LocalEd25519ApprovalSigner",
            "ledger/domain.py",
            "cruxible_core.ledger.signing",
        ),
        ("from . import signing", "ledger/__init__.py", "cruxible_core.ledger.signing"),
        ("from .. import signing", "ledger/service/domain.py", "cruxible_core.ledger.signing"),
        (
            "from cruxible_client.authoring import signing",
            "ledger/domain.py",
            "cruxible_client.authoring.signing",
        ),
    ],
)
def test_signing_guard_sees_absolute_package_and_relative_imports(statement, relative, target):
    assert target in _import_targets(ast.parse(statement), Path(relative))


# `credential recover-admin` runs offline directly against local
# `<state-root>/daemon/runtime_credentials.db` and is a local daemon-admin command.
CLI_DAEMON_ADMIN_SERVICE_ALLOWLIST = {
    ("cli/commands/credentials.py", "cruxible_core.service.change_preview"),
}


def _lazy_import_table_modules(tree: ast.AST) -> tuple[str, ...]:
    """Collect module targets declared inside ``_LAZY_IMPORTS`` dict literals."""

    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            targets = [t.id for t in node.targets if isinstance(t, ast.Name)]
            value = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            targets = [node.target.id]
            value = node.value
        else:
            continue
        if "_LAZY_IMPORTS" not in targets or not isinstance(value, ast.Dict):
            continue
        for entry in value.values:
            if (
                isinstance(entry, ast.Tuple)
                and entry.elts
                and isinstance(entry.elts[0], ast.Constant)
                and isinstance(entry.elts[0].value, str)
            ):
                found.append(entry.elts[0].value)
    return tuple(found)


def test_cli_commands_never_import_daemon_service_layer() -> None:
    """Enforce dev.law/client-package-boundaries: CLI commands use cruxible_client.contracts."""

    cli_commands_root = CORE_ROOT / "cli" / "commands"
    violations: list[str] = []
    for path in _python_sources(cli_commands_root):
        relative = path.relative_to(CORE_ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        targets = (
            *_import_targets(tree, path.relative_to(CORE_ROOT)),
            *_lazy_import_table_modules(tree),
        )
        for module in targets:
            if module == "cruxible_core.service" or module.startswith("cruxible_core.service."):
                if any(
                    rel == relative and (module == allowed or module.startswith(allowed + "."))
                    for rel, allowed in CLI_DAEMON_ADMIN_SERVICE_ALLOWLIST
                ):
                    continue
                violations.append(f"{relative} -> {module}")
    assert violations == []
