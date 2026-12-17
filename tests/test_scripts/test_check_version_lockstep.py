"""Tests for scripts/check_version_lockstep.py, including the live repo tree."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest
import yaml

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_script() -> ModuleType:
    path = _REPO_ROOT / "scripts" / "check_version_lockstep.py"
    spec = importlib.util.spec_from_file_location("check_version_lockstep", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _write_tree(
    tmp_path: Path,
    *,
    core_version: str = "1.2.3",
    client_version: str = "1.2.3",
    pin: str | None = None,
    listing_version: str | None = None,
    listing_identifier: str = "cruxible",
    core_module_version: str | None = None,
    client_module_version: str | None = None,
    console_core_minor: str | None = None,
) -> dict[str, Path]:
    pin = f"cruxible-client=={client_version}" if pin is None else pin
    if console_core_minor is None:
        major, minor, *_ = core_version.split(".")
        console_core_minor = f"{major}.{minor}"

    core = tmp_path / "pyproject.toml"
    core.write_text(
        "[project]\n"
        'name = "cruxible"\n'
        f'version = "{core_version}"\n'
        f'dependencies = ["{pin}", "pydantic>=2.12"]\n',
        encoding="utf-8",
    )
    client = tmp_path / "client-pyproject.toml"
    client.write_text(
        f'[project]\nname = "cruxible-client"\nversion = "{client_version}"\n',
        encoding="utf-8",
    )
    listing_version = core_version if listing_version is None else listing_version
    server = tmp_path / "server.json"
    server.write_text(
        json.dumps(
            {
                "description": "Governed state engine for AI agents.",
                "version": listing_version,
                "packages": [
                    {
                        "registryType": "pypi",
                        "identifier": listing_identifier,
                        "version": listing_version,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    core_init = tmp_path / "core__init__.py"
    core_init.write_text(
        f'"""Core."""\n\n__version__ = "{core_module_version or core_version}"\n',
        encoding="utf-8",
    )
    client_init = tmp_path / "client__init__.py"
    client_init.write_text(
        f'__version__ = "{client_module_version or client_version}"\n', encoding="utf-8"
    )
    console_release = tmp_path / "console_release.json"
    console_release.write_text(
        json.dumps(
            {
                "repository": "cruxible-ai/cruxible-app",
                "commit": "a" * 40,
                "core_minor": console_core_minor,
            }
        ),
        encoding="utf-8",
    )
    return {
        "core": core,
        "client": client,
        "server": server,
        "console_release": console_release,
        "core_init": core_init,
        "client_init": client_init,
    }


def _argv(paths: dict[str, Path], *extra: str) -> list[str]:
    return [
        "--core-pyproject",
        str(paths["core"]),
        "--client-pyproject",
        str(paths["client"]),
        "--server-json",
        str(paths["server"]),
        "--console-release-json",
        str(paths["console_release"]),
        "--core-init",
        str(paths["core_init"]),
        "--client-init",
        str(paths["client_init"]),
        *extra,
    ]


def test_repo_tree_is_in_lockstep() -> None:
    """The committed tree must always be releasable; this is the pre-push gate."""
    script = _load_script()
    assert script.check_version_lockstep() == []


def test_aligned_tree_passes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    script = _load_script()
    paths = _write_tree(tmp_path)

    assert script.main(_argv(paths, "--tag", "v1.2.3")) == 0
    assert "version lockstep ok" in capsys.readouterr().out


def test_client_version_behind_core_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The exact v0.3.1 break: core bumped, cruxible-client left at 0.3.0."""
    script = _load_script()
    paths = _write_tree(
        tmp_path,
        core_version="0.3.1",
        client_version="0.3.0",
        pin="cruxible-client==0.3.1",
    )

    assert script.main(_argv(paths, "--tag", "v0.3.1")) == 1
    err = capsys.readouterr().err
    assert "Version mismatch: cruxible=0.3.1 cruxible-client=0.3.0" in err
    # The pin disagreeing with the built client is reported in the same run,
    # not left for the next attempt.
    assert "Missing exact dependency pin: cruxible-client==0.3.0" in err
    assert "found: cruxible-client==0.3.1" in err


def test_dependency_pin_not_exact_fails(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    script = _load_script()
    paths = _write_tree(tmp_path, pin="cruxible-client>=1.2.3")

    assert script.main(_argv(paths)) == 1
    err = capsys.readouterr().err
    assert "Missing exact dependency pin: cruxible-client==1.2.3" in err
    assert "found: cruxible-client>=1.2.3" in err


def test_tag_mismatch_fails_only_when_a_tag_is_given(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    script = _load_script()
    paths = _write_tree(tmp_path)

    # No tag locally: an otherwise-aligned tree passes.
    assert script.main(_argv(paths)) == 0
    capsys.readouterr()

    assert script.main(_argv(paths, "--tag", "v1.2.4")) == 1
    assert "Tag v1.2.4 does not match package version 1.2.3" in capsys.readouterr().err


def test_ci_parity_runs_the_lockstep_check() -> None:
    """Item 2's whole point: the gate script must actually invoke it."""
    parity = (_REPO_ROOT / "scripts" / "ci_parity.sh").read_text(encoding="utf-8")
    assert "scripts/check_version_lockstep.py" in parity


def test_publish_workflow_runs_the_same_script_with_the_tag() -> None:
    workflow = (_REPO_ROOT / ".github" / "workflows" / "publish.yml").read_text(encoding="utf-8")
    assert 'python scripts/check_version_lockstep.py --tag "$GITHUB_REF_NAME"' in workflow


def test_console_release_minor_behind_core_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The exact v0.8.0 break: core bumped 0.7 -> 0.8 while console_release.json stayed on 0.7."""
    script = _load_script()
    paths = _write_tree(
        tmp_path,
        core_version="0.8.0",
        client_version="0.8.0",
        console_core_minor="0.7",
    )

    assert script.main(_argv(paths, "--tag", "v0.8.0")) == 1
    err = capsys.readouterr().err
    assert "console_release.json core_minor 0.7 != cruxible minor 0.8" in err
    assert "scripts/pin-openapi.sh" in err


def test_publish_workflow_builds_and_verifies_console_before_any_pypi_upload() -> None:
    """Neither package may upload to PyPI until both wheels and the console check pass."""
    workflow = yaml.safe_load(
        (_REPO_ROOT / ".github" / "workflows" / "publish.yml").read_text(encoding="utf-8")
    )
    jobs: dict[str, dict[str, object]] = workflow["jobs"]

    def _needs(job_name: str) -> set[str]:
        raw = jobs[job_name].get("needs", [])
        return {raw} if isinstance(raw, str) else set(raw)

    def _ancestors(job_name: str) -> set[str]:
        seen: set[str] = set()
        stack = list(_needs(job_name))
        while stack:
            current = stack.pop()
            if current not in seen:
                seen.add(current)
                stack.extend(_needs(current))
        return seen

    def _step_uses(job_name: str) -> list[str]:
        steps = jobs[job_name].get("steps", [])
        return [str(step.get("uses", "")) for step in steps if isinstance(step, dict)]

    def _step_runs(job_name: str) -> list[str]:
        steps = jobs[job_name].get("steps", [])
        return [str(step.get("run", "")) for step in steps if isinstance(step, dict)]

    # Build jobs carry zero PyPI publishing credentials or actions.
    for build_job in ("build-client", "build-cruxible"):
        assert "verify-versions" in _needs(build_job)
        perms = jobs[build_job].get("permissions") or {}
        assert isinstance(perms, dict)
        assert perms.get("id-token") is None
        assert not any("gh-action-pypi-publish" in u for u in _step_uses(build_job))

    assert "./.github/actions/console-bundle" in _step_uses("build-cruxible")
    assert any("scripts/console_release.py check" in cmd for cmd in _step_runs("build-cruxible"))

    # Every PyPI upload job waits on both build-client and build-cruxible,
    # publishes client before core, and enables attestations + skip-existing.
    for publish_job in ("publish-client", "publish-cruxible"):
        ancestors = _ancestors(publish_job)
        assert {"verify-versions", "build-client", "build-cruxible"} <= ancestors
        steps = jobs[publish_job].get("steps", [])
        pypi_steps = [
            step
            for step in steps
            if isinstance(step, dict) and "pypa/gh-action-pypi-publish" in str(step.get("uses", ""))
        ]
        assert len(pypi_steps) == 1
        step_with = pypi_steps[0].get("with") or {}
        assert step_with.get("attestations") is True
        assert step_with.get("skip-existing") is True

    assert "publish-client" in _needs("publish-cruxible")


def test_registry_listing_behind_core_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    script = _load_script()
    paths = _write_tree(tmp_path, listing_version="1.2.2")

    assert script.main(_argv(paths)) == 1
    err = capsys.readouterr().err
    assert "server.json version 1.2.2 != cruxible 1.2.3" in err
    assert "server.json package cruxible version 1.2.2 != cruxible 1.2.3" in err


def test_registry_listing_must_launch_cruxible(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The stale listing named the compatibility stub, which was never published."""
    script = _load_script()
    paths = _write_tree(tmp_path, listing_identifier="cruxible-core")

    assert script.main(_argv(paths)) == 1
    assert "must list exactly one PyPI package, cruxible" in capsys.readouterr().err


@pytest.mark.parametrize("package", ["core", "client"])
def test_a_module_version_behind_its_package_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], package: str
) -> None:
    """Both ``__version__`` strings are release stamps too (the MCP server name shows core's)."""
    script = _load_script()
    paths = _write_tree(tmp_path, **{f"{package}_module_version": "1.2.2"})

    assert script.main(_argv(paths)) == 1
    module = "cruxible_core" if package == "core" else "cruxible_client"
    assert f"{module}.__version__ 1.2.2 != package version 1.2.3" in capsys.readouterr().err
