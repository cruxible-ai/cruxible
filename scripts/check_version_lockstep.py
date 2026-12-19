"""Verify that every version a release stamps agrees before anything publishes.

Usage:
    uv run python scripts/check_version_lockstep.py          # local / pre-push
    python scripts/check_version_lockstep.py --tag v0.3.1    # release workflow

The publish workflow refuses to build unless the core package version, the
``cruxible-client`` package version, the core dependency pin on that client,
both packages' ``__version__`` and the MCP registry listing (``server.json``)
all name the same version. The console and kits pins must target that minor line. Those
checks used to live only in the workflow, so the first thing that could see a
mismatch was a pushed tag: 0.3.1 tagged with the client still at 0.3.0 and the
publish failed at the gate. This script is the single implementation, invoked by
both the workflow (with ``--tag``) and ``scripts/ci_parity.sh`` (without one,
since a local tree has no release tag), so a lockstep break fails on the
workstation instead of at the tag.

Stdlib only on purpose: the release workflow's verify-versions job runs it on a
bare checkout with no dependency install.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import sys
import tomllib
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
_CORE_PYPROJECT = _REPO_ROOT / "pyproject.toml"
_CLIENT_PYPROJECT = _REPO_ROOT / "packages" / "cruxible-client" / "pyproject.toml"
_SERVER_JSON = _REPO_ROOT / "server.json"
_CONSOLE_RELEASE_JSON = _REPO_ROOT / "scripts" / "console_release.json"
_KITS_RELEASE_JSON = _REPO_ROOT / "scripts" / "kits_release.json"
_CORE_INIT = _REPO_ROOT / "src" / "cruxible_core" / "__init__.py"
_CLIENT_INIT = (
    _REPO_ROOT / "packages" / "cruxible-client" / "src" / "cruxible_client" / "__init__.py"
)
_MINOR_RE = re.compile(r"^\d+\.\d+$")
_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
_REPOSITORY_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def _project_table(path: Path) -> dict[str, Any]:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ValueError(f"could not read {path}: {exc}") from exc
    project = data.get("project")
    if not isinstance(project, dict):
        raise ValueError(f"{path} has no [project] table")
    return project


def _version(project: dict[str, Any], path: Path) -> str:
    version = project.get("version")
    if not isinstance(version, str) or not version:
        raise ValueError(f"{path} has no non-empty project.version")
    return version


def _module_version(path: Path) -> str | None:
    """The literal ``__version__`` a package's ``__init__`` assigns, read without importing it."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (OSError, SyntaxError) as exc:
        raise ValueError(f"could not read {path}: {exc}") from exc
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "__version__" for t in node.targets)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            return node.value.value
    return None


def _server_listing_failures(path: Path, core_version: str) -> list[str]:
    """The registry listing must launch the ``cruxible`` release being published."""
    try:
        listing = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"could not read {path}: {exc}") from exc
    failures: list[str] = []
    if listing.get("version") != core_version:
        failures.append(f"{path.name} version {listing.get('version')} != cruxible {core_version}")
    description = listing.get("description")
    if not isinstance(description, str) or not description or len(description) > 100:
        actual = len(description) if isinstance(description, str) else type(description).__name__
        failures.append(
            f"{path.name} description must be a non-empty string of at most 100 characters "
            f"(got {actual})"
        )
    packages = [
        package
        for package in listing.get("packages") or ()
        if isinstance(package, dict) and package.get("registryType") == "pypi"
    ]
    if [package.get("identifier") for package in packages] != ["cruxible"]:
        failures.append(f"{path.name} must list exactly one PyPI package, cruxible")
    for package in packages:
        if package.get("version") != core_version:
            failures.append(
                f"{path.name} package {package.get('identifier')} version "
                f"{package.get('version')} != cruxible {core_version}"
            )
    return failures


def _minor_line(version: str) -> str | None:
    parts = version.split(".")
    if len(parts) < 2 or not (parts[0].isdigit() and parts[1].isdigit()):
        return None
    return f"{parts[0]}.{parts[1]}"


def read_release_pin(path: Path, core_version: str, *, kits: bool = False) -> dict[str, str]:
    """Validate before using repository or commit as a GitHub Actions output."""
    try:
        pin = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"could not read {path}: {exc}") from exc
    if not isinstance(pin, dict):
        raise ValueError(f"{path} must hold a JSON object")

    failures: list[str] = []
    if set(pin) != {"repository", "commit", "core_minor"}:
        failures.append(f"{path.name} must hold exactly repository, commit and core_minor")
    repository = pin.get("repository")
    if not isinstance(repository, str) or not _REPOSITORY_RE.fullmatch(repository):
        failures.append(f"{path.name} repository must be owner/name (got {repository!r})")
    commit = pin.get("commit")
    if not isinstance(commit, str) or not _COMMIT_RE.fullmatch(commit):
        failures.append(f"{path.name} commit must be a 40-character lowercase SHA")
    if kits and repository != "cruxible-ai/cruxible-kits":
        failures.append(f"{path.name} repository must be cruxible-ai/cruxible-kits")
    expected_minor = _minor_line(core_version)
    pin_minor = pin.get("core_minor")
    if not isinstance(pin_minor, str) or not _MINOR_RE.fullmatch(pin_minor):
        failures.append(f"{path.name} core_minor must be major.minor (got {pin_minor!r})")
    elif expected_minor is not None and pin_minor != expected_minor:
        repair = "re-pin cruxible-kits" if kits else f"re-pin {repository} (scripts/pin-openapi.sh)"
        failures.append(
            f"{path.name} core_minor {pin_minor} != cruxible minor {expected_minor}; "
            f"{repair} against {core_version} and update {path.name}"
        )
    if failures:
        raise ValueError("\n".join(failures))
    return pin


def kits_release_pin(
    path: Path = _KITS_RELEASE_JSON, core_pyproject: Path = _CORE_PYPROJECT
) -> dict[str, str]:
    return read_release_pin(
        path, _version(_project_table(core_pyproject), core_pyproject), kits=True
    )


def check_version_lockstep(
    *,
    core_pyproject: Path = _CORE_PYPROJECT,
    client_pyproject: Path = _CLIENT_PYPROJECT,
    server_json: Path = _SERVER_JSON,
    console_release_json: Path = _CONSOLE_RELEASE_JSON,
    kits_release_json: Path = _KITS_RELEASE_JSON,
    core_init: Path = _CORE_INIT,
    client_init: Path = _CLIENT_INIT,
    tag: str | None = None,
) -> list[str]:
    """Return every lockstep violation, empty when the tree is releasable.

    All checks run: a release stamps several files, and reporting only the
    first mismatch would hide the rest until the next attempt.
    """
    failures: list[str] = []

    core = _project_table(core_pyproject)
    client = _project_table(client_pyproject)
    core_version = _version(core, core_pyproject)
    client_version = _version(client, client_pyproject)

    if core_version != client_version:
        failures.append(
            f"Version mismatch: cruxible={core_version} cruxible-client={client_version}"
        )

    dependencies = core.get("dependencies")
    if not isinstance(dependencies, list):
        failures.append(f"{core_pyproject} has no project.dependencies list")
    else:
        expected_pin = f"cruxible-client=={client_version}"
        if expected_pin not in dependencies:
            actual = [
                str(dep)
                for dep in dependencies
                if isinstance(dep, str) and dep.replace("_", "-").startswith("cruxible-client")
            ]
            found = ", ".join(actual) if actual else "no cruxible-client dependency at all"
            failures.append(f"Missing exact dependency pin: {expected_pin} (found: {found})")

    for name, init, version in (
        ("cruxible_core", core_init, core_version),
        ("cruxible_client", client_init, client_version),
    ):
        declared = _module_version(init)
        if declared != version:
            failures.append(f"{name}.__version__ {declared} != package version {version}")

    failures.extend(_server_listing_failures(server_json, core_version))
    for path, kits in ((console_release_json, False), (kits_release_json, True)):
        try:
            read_release_pin(path, core_version, kits=kits)
        except ValueError as exc:
            failures.append(str(exc))

    # Only the release workflow knows the tag; locally there is none to check.
    if tag is not None and tag != f"v{core_version}":
        failures.append(f"Tag {tag} does not match package version {core_version}")

    return failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--core-pyproject", type=Path, default=_CORE_PYPROJECT)
    parser.add_argument("--client-pyproject", type=Path, default=_CLIENT_PYPROJECT)
    parser.add_argument("--server-json", type=Path, default=_SERVER_JSON)
    parser.add_argument("--console-release-json", type=Path, default=_CONSOLE_RELEASE_JSON)
    parser.add_argument("--kits-release-json", type=Path, default=_KITS_RELEASE_JSON)
    parser.add_argument("--core-init", type=Path, default=_CORE_INIT)
    parser.add_argument("--client-init", type=Path, default=_CLIENT_INIT)
    parser.add_argument(
        "--tag",
        default=None,
        help="Release tag to require equal to v<core version>. Omit outside the release workflow.",
    )
    args = parser.parse_args(argv)

    try:
        failures = check_version_lockstep(
            core_pyproject=args.core_pyproject,
            client_pyproject=args.client_pyproject,
            server_json=args.server_json,
            console_release_json=args.console_release_json,
            kits_release_json=args.kits_release_json,
            core_init=args.core_init,
            client_init=args.client_init,
            tag=args.tag,
        )
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    if failures:
        for failure in failures:
            print(f"ERROR: {failure}", file=sys.stderr)
        return 1

    core_version = _version(_project_table(args.core_pyproject), args.core_pyproject)
    print(
        f"version lockstep ok: core, client, dependency pin, __version__ and server.json "
        f"all {core_version}, console_release.json and kits_release.json "
        f"on {_minor_line(core_version)}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
