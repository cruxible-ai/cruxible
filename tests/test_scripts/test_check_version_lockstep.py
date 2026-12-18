"""Tests for scripts/check_version_lockstep.py, including the live repo tree."""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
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
    kits_release = tmp_path / "kits_release.json"
    kits_release.write_text(
        json.dumps(
            {
                "repository": "cruxible-ai/cruxible-kits",
                "commit": "b" * 40,
                "core_minor": ".".join(core_version.split(".")[:2]),
            }
        )
    )
    return {
        "kits_release": kits_release,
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
        "--kits-release-json",
        str(paths["kits_release"]),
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
    for build_job in ("build-client", "build-cruxible", "kits-compat"):
        assert "verify-versions" in _needs(build_job)
        assert not jobs[build_job].get("continue-on-error")
        perms = jobs[build_job].get("permissions") or {}
        assert isinstance(perms, dict)
        assert perms.get("id-token") is None
        assert not any("gh-action-pypi-publish" in u for u in _step_uses(build_job))

    assert "./.github/actions/console-bundle" in _step_uses("build-cruxible")
    assert any("scripts/console_release.py check" in cmd for cmd in _step_runs("build-cruxible"))

    # Every PyPI upload job waits on both build-client and build-cruxible,
    # publishes client before core, and enables attestations + skip-existing.
    for publish_job in ("publish-client", "publish-cruxible"):
        assert "if" not in jobs[publish_job]
        ancestors = _ancestors(publish_job)
        assert {"verify-versions", "build-client", "build-cruxible", "kits-compat"} <= ancestors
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

    assert "kits-compat" in _needs("publish-client")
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


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ({"core_minor": "1.1"}, "core_minor 1.1 != cruxible minor 1.2"),
        ({"core_minor": "1.2.3"}, "core_minor must be major.minor"),
        ({"repository": "other/repo"}, "repository must be cruxible-ai/cruxible-kits"),
        ({"commit": "abc1234"}, "40-character"),
        ({"commit": "g" * 40}, "40-character"),
        ({"commit": "a" * 40 + "\n"}, "40-character"),
        ({"extra": "main"}, "must hold exactly"),
    ],
)
def test_kits_pin_must_target_the_candidate(
    tmp_path: Path, change: dict[str, str], error: str
) -> None:
    script = _load_script()
    paths = _write_tree(tmp_path)
    pin = paths["kits_release"]
    pin.write_text(json.dumps({**json.loads(pin.read_text()), **change}))
    with pytest.raises(ValueError, match=error):
        script.kits_release_pin(pin, paths["core"])
    assert script.main(_argv(paths)) == 1


def test_kits_pin_outputs_are_the_validated_checkout() -> None:
    scripts = _REPO_ROOT / "scripts"
    pin = json.loads((scripts / "kits_release.json").read_text())
    assert pin["repository"] == "cruxible-ai/cruxible-kits"
    assert re.fullmatch("[0-9a-f]{40}", pin["commit"])
    output = subprocess.check_output(
        [sys.executable, scripts / "kits_release.py", "pin"], text=True
    )
    assert output.splitlines() == [f"repository={pin['repository']}", f"commit={pin['commit']}"]


def _workflow(name: str) -> dict:
    return yaml.safe_load((_REPO_ROOT / f".github/workflows/{name}.yml").read_text())


def _action_steps(name: str) -> list[dict]:
    action = yaml.safe_load((_REPO_ROOT / f".github/actions/{name}/action.yml").read_text())
    return action["runs"]["steps"]


def _check_actions(steps: list[dict]) -> None:
    for step in steps:
        uses = step.get("uses", "")
        if uses and not uses.startswith("./"):
            assert re.fullmatch(r"[^@]+@[0-9a-f]{40}", uses)
        if uses.startswith("actions/checkout@"):
            assert step["with"]["persist-credentials"] is False


def test_compatibility_gates_use_the_same_pinned_providers_checkout() -> None:
    ci = _workflow("ci")
    publish = _workflow("publish")
    pin = ci["env"]["CRUXIBLE_PROVIDERS_COMMIT"]
    assert re.fullmatch("[a-f0-9]{40}", pin)
    assert pin == publish["env"]["CRUXIBLE_PROVIDERS_COMMIT"]
    ref = "${{ env.CRUXIBLE_PROVIDERS_COMMIT }}"
    for matrix in ("test", "wheel-install-test"):
        checkouts = [
            step["with"]
            for step in ci["jobs"][matrix]["steps"]
            if step.get("with", {}).get("repository") == "cruxible-ai/cruxible-providers"
        ]
        assert len(checkouts) == 1
        assert checkouts[0]["ref"] == ref and checkouts[0]["persist-credentials"] is False

    for workflow, name in (
        (ci, "kits-compat"),
        (publish, "kits-compat"),
        (ci, "providers-core-parity"),
    ):
        job = workflow["jobs"][name]
        assert job["permissions"] == {"contents": "read"}
        assert "if" not in job and not job.get("continue-on-error")
        _check_actions(job["steps"])
        actions = [s for s in job["steps"] if s.get("uses") == f"./.github/actions/{name}"]
        assert len(actions) == 1 and actions[0]["with"] == {"providers-ref": ref}
        assert "if" not in actions[0] and not actions[0].get("continue-on-error")
        steps = _action_steps(name)
        _check_actions(steps)
        assert any(
            step.get("with", {}).get("repository") == "cruxible-ai/cruxible-providers"
            and step["with"]["ref"] == "${{ inputs.providers-ref }}"
            for step in steps
        )
        commands = "\n".join(step.get("run", "") for step in steps)
        assert "uv sync --locked --all-packages --all-extras --python 3.12" in commands
        if name == "kits-compat":
            assert "scripts/kits_release.py pin" in commands
            assert any(
                step.get("with", {}).get("repository") == "${{ steps.pin.outputs.repository }}"
                and "steps.pin.outputs.commit" in step["with"]["ref"]
                for step in steps
            )
            assert "python scripts/kits.py check" in commands
            assert 'CRUXIBLE_BIN="$GITHUB_WORKSPACE/.venv/bin/cruxible"' in commands
        else:
            assert "CRUXIBLE_CORE_PYTHON=" in commands and "-m core_parity" in commands
            assert "tests/test_package_registration.py" in commands
            assert "packages/cruxible-provider-runtime/tests/test_single_file.py" in commands

    for job in (ci["jobs"]["console-wheel"], publish["jobs"]["build-cruxible"]):
        assert any(
            step.get("uses") == "./.github/actions/console-bundle" and not step.get("with")
            for step in job["steps"]
        )


def test_ecosystem_sweep_floats_only_in_read_only_scheduled_or_manual_jobs() -> None:
    workflow = _workflow("ecosystem-compat")
    # YAML 1.1 decodes the unquoted key "on" as True.
    triggers = workflow[True]
    assert set(triggers) == {"schedule", "workflow_dispatch"}
    assert triggers["schedule"][0]["cron"].split()[2:] == ["*", "*", "*"]
    assert workflow["permissions"] == {"contents": "read"}
    assert "secrets." not in str(workflow)
    jobs = workflow["jobs"]
    for job in jobs.values():
        assert job.get("permissions", workflow["permissions"]) == {"contents": "read"}
        _check_actions(job["steps"])
        assert job["steps"][0]["with"]["ref"] == "main"
    for name, action in (
        ("providers", "providers-core-parity"),
        ("app", "console-bundle"),
        ("kits", "kits-compat"),
    ):
        _check_actions(_action_steps(action))
        inputs = next(
            s["with"] for s in jobs[name]["steps"] if s.get("uses") == f"./.github/actions/{action}"
        )
        if name != "app":
            assert inputs["providers-ref"] == "main"
        if name != "providers":
            assert inputs["floating-main"] == "true"
    assert "test_provider_runtime_real_child.py" in str(jobs["providers"]["steps"])
    assert set(jobs["published-kits"]["strategy"]["matrix"]["kit"]) == {
        "security",
        "iot-fleet",
        "project-state",
        "legal-research",
        "supply-chain",
        "car-parts",
    }
    assert "scripts/check_kit_install.py" in str(jobs["published-kits"]["steps"])


@pytest.mark.parametrize("outcome", ["accepted", "proposed", "drifted"])
def test_live_check_commits_the_pull_and_requires_an_offline_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    from scripts.check_kit_install import check_install

    commands = []

    def fake_cli(command, *, cwd, env, **kwargs):
        assert cwd == tmp_path / "workspace"
        assert env["HOME"] == str(tmp_path)
        assert env["CRUXIBLE_STATE_ROOT"] == str(tmp_path / "state")
        assert "CRUXIBLE_SERVER_SOCKET" not in env
        args = command[1:]
        commands.append(args)
        receipt = {
            "kit_id": "security",
            "version": "1.5.0",
            "content_digest": "digest",
            "drifted": ["edit"] if outcome == "drifted" else [],
            "kept": [],
            "requires": [],
            "providers": [],
        }
        responses = {
            "pull": {"source": "ghcr", "content_digest": "digest"},
            "add": {**receipt, "status": "proposed" if outcome == "proposed" else "accepted"},
            "status": {"kits": [receipt]},
        }
        return subprocess.CompletedProcess(command, 0, json.dumps(responses.get(args[1], {})))

    monkeypatch.setattr(subprocess, "run", fake_cli)
    if outcome == "accepted":
        check_install("security", tmp_path)
    else:
        with pytest.raises(SystemExit, match="did not land|offline status"):
            check_install("security", tmp_path)
    assert commands[0] == ["kit", "pull", "security", "--out", "release", "--json"]
    assert ["kit", "add", "./release", "--commit", "--json"] in commands
    if outcome != "proposed":
        assert ["kit", "status", "--offline", "--json"] in commands
    assert commands[-1] == ["server", "stop"]
