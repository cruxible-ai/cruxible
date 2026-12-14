"""End-to-end checks that the built+installed wheel exposes its console scripts.

The work item this test backs (``wi-verify-installed-wheel-aliases``) exists to
catch packaging regressions that the in-repo ``uv run`` developer flow hides:

* a wheel that cannot be built at all (e.g. a redundant ``force-include`` that
  double-adds files into the archive), and
* a wheel that omits the governed Procedure runtime-policy seed, and
* declared ``[project.scripts]`` aliases that are missing or broken once the
  package is actually installed into a fresh interpreter.

The test is hermetic: it builds the wheels into ``tmp_path``, installs them into
a throwaway venv with ``--find-links`` (so the workspace-local ``cruxible-client``
dependency resolves without touching PyPI), and asserts every declared console
script exists, resolves its entry-point target, and -- for the user-facing
``cruxible`` CLI -- actually runs. It is marked ``wheel`` so it stays out of the
default suite, and it ``pytest.skip``s cleanly when the build/install tooling is
unavailable in the sandbox rather than failing spuriously.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import tomllib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

pytestmark = pytest.mark.wheel

# Aliases that are runnable with only the base install. The ``cruxible-mcp``
# script starts a long-lived stdio server, so it is exercised at the
# import-resolution level rather than invoked; ``mcp`` is a base dependency, so
# that import must resolve on the base install. The Cruxible daemon launches via
# ``cruxible server start`` (a subcommand of the runnable ``cruxible`` CLI), not a
# console-script of its own.
_BASE_RUNNABLE_ALIASES = ("cruxible",)


def _declared_scripts() -> dict[str, str]:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())
    scripts = pyproject["project"]["scripts"]
    assert isinstance(scripts, dict)
    return {str(name): str(target) for name, target in scripts.items()}


def _require_uv() -> str:
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is not available; cannot build/install the wheel")
    return uv


def _run(
    args: list[str],
    *,
    cwd: Path | None = None,
    skip_on_failure: bool = False,
    skip_reason: str = "",
) -> subprocess.CompletedProcess[str]:
    completed = subprocess.run(
        args,
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        detail = (
            f"command: {' '.join(args)}\nstdout:\n{completed.stdout}\nstderr:\n{completed.stderr}"
        )
        if skip_on_failure:
            pytest.skip(f"{skip_reason}\n{detail}")
        raise AssertionError(f"command failed\n{detail}")
    return completed


def _build_wheels(uv: str, out_dir: Path) -> None:
    """Build the core and workspace-client wheels into ``out_dir``.

    Build failures here are the *point* of the test (a broken wheel is a real
    finding), so they assert rather than skip. Environmental inability to build
    -- no network for build isolation, etc. -- surfaces as a build error too, so
    the message is kept verbose to make the cause obvious in CI logs.
    """
    _run([uv, "build", "--wheel", "--out-dir", str(out_dir)], cwd=REPO_ROOT)
    _run(
        [uv, "build", "--wheel", "--package", "cruxible-client", "--out-dir", str(out_dir)],
        cwd=REPO_ROOT,
    )


def _venv_bin(venv: Path) -> Path:
    return venv / ("Scripts" if sys.platform == "win32" else "bin")


def _script_path(venv: Path, name: str) -> Path:
    bin_dir = _venv_bin(venv)
    candidate = bin_dir / name
    if sys.platform == "win32" and not candidate.exists():
        candidate = bin_dir / f"{name}.exe"
    return candidate


@pytest.fixture(scope="module")
def installed_venv(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Build the wheels and install the base ``cruxible`` (no extras) into a fresh venv."""
    uv = _require_uv()
    work = tmp_path_factory.mktemp("wheel-install")
    wheel_dir = work / "wheels"
    wheel_dir.mkdir()

    _build_wheels(uv, wheel_dir)

    core_wheels = sorted(wheel_dir.glob("cruxible-*.whl"))
    assert core_wheels, f"no cruxible wheel was produced in {wheel_dir}"
    core_wheel = core_wheels[-1]

    venv = work / "venv"
    _run([uv, "venv", str(venv)], skip_on_failure=True, skip_reason="could not create venv")

    # The base install only: every entry point, including the MCP server, must
    # import without an extra. --find-links lets the workspace-local
    # cruxible-client resolve offline from the wheel we just built.
    install = subprocess.run(
        [
            uv,
            "pip",
            "install",
            "--python",
            str(_venv_bin(venv) / "python"),
            "--find-links",
            str(wheel_dir),
            f"cruxible @ {core_wheel}",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if install.returncode != 0:
        pytest.skip(
            "could not install the built wheel into the throwaway venv "
            "(likely no network for dependency resolution)\n"
            f"stdout:\n{install.stdout}\nstderr:\n{install.stderr}"
        )
    return venv


def test_pyproject_declares_expected_aliases() -> None:
    """Guard against silent removal/rename of the public console scripts.

    There is deliberately no ``cruxible-server`` script: the daemon launches only
    via ``cruxible server start`` (wi-server-cli-verb-consistency). This assertion
    pins that — a re-added ``cruxible-server`` entry point would fail here.
    """
    scripts = _declared_scripts()
    assert scripts == {
        "cruxible": "cruxible_core.entrypoints:cli",
        "cruxible-mcp": "cruxible_core.entrypoints:mcp",
    }


def test_installed_wheel_exposes_all_declared_scripts(installed_venv: Path) -> None:
    """Every ``[project.scripts]`` alias is installed as an executable script."""
    for name in _declared_scripts():
        script = _script_path(installed_venv, name)
        assert script.exists(), f"console script {name!r} was not installed at {script}"


def test_installed_entry_point_targets_resolve(installed_venv: Path) -> None:
    """Each declared ``module:attr`` entry-point target imports and is callable.

    This covers ``cruxible-mcp`` without launching its daemon (it starts a
    long-lived server rather than honoring ``--help``). The Cruxible daemon has
    no console-script of its own — it launches via ``cruxible server start``.
    """
    python = _venv_bin(installed_venv) / "python"
    checker = (
        "import importlib, importlib.metadata as md\n"
        "declared = {e.name: e.value for e in "
        "md.entry_points(group='console_scripts') if e.name.startswith('cruxible')}\n"
        "for name, value in declared.items():\n"
        "    mod, _, attr = value.partition(':')\n"
        "    obj = getattr(importlib.import_module(mod), attr)\n"
        "    assert callable(obj), f'{name} target {value} is not callable'\n"
        "print('\\n'.join(f'{n}={v}' for n, v in sorted(declared.items())))\n"
    )
    completed = _run([str(python), "-c", checker])
    resolved = dict(
        line.split("=", 1) for line in completed.stdout.strip().splitlines() if "=" in line
    )
    assert resolved == _declared_scripts()


def test_installed_wheel_carries_the_procedure_runtime_policy_seed(
    installed_venv: Path,
) -> None:
    """Genesis policy authority must survive source-tree to wheel packaging."""

    python = _venv_bin(installed_venv) / "python"
    completed = _run(
        [
            str(python),
            "-c",
            (
                "from cruxible_core.ledger.bootstrap import "
                "seeded_procedure_runtime_policy; "
                "print(seeded_procedure_runtime_policy().provider_output_bytes_cap)"
            ),
        ]
    )
    assert completed.stdout.strip() == "67108864"


@pytest.mark.parametrize("alias", _BASE_RUNNABLE_ALIASES)
def test_base_runnable_alias_responds(installed_venv: Path, alias: str) -> None:
    """The user-facing ``cruxible`` CLI actually runs from the installed wheel."""
    script = _script_path(installed_venv, alias)
    completed = _run([str(script), "--version"])
    assert "cruxible" in completed.stdout.lower()


def test_installed_wheel_ships_the_uv_provider_installs_need(installed_venv: Path) -> None:
    """C1: a plain pip install carries uv; Provider preparation finds it there."""

    python = _venv_bin(installed_venv) / "python"
    completed = _run(
        [
            str(python),
            "-c",
            (
                "from pathlib import Path; "
                "from cruxible_core.providers.package_materialization import uv_executable; "
                "uv = Path(uv_executable()); "
                "print(uv.is_file(), uv.is_relative_to(Path(__import__('sys').prefix)))"
            ),
        ]
    )
    assert completed.stdout.split() == ["True", "True"]


def test_installed_wheel_server_recovers_obsolete_derived_cache(
    installed_venv: Path, tmp_path: Path
) -> None:
    """Installed daemon heals obsolete derived projections/serving.json without manual cleanup."""
    if sys.platform == "win32":
        pytest.skip("Unix-socket daemon lifecycle test requires POSIX")

    cruxible = _script_path(installed_venv, "cruxible")
    python = _venv_bin(installed_venv) / "python"
    current_schema = int(
        _run(
            [
                str(python),
                "-c",
                "from cruxible_core.indexes.projection import PROJECTION_STORAGE_SCHEMA_VERSION; "
                "print(PROJECTION_STORAGE_SCHEMA_VERSION)",
            ]
        ).stdout.strip()
    )
    # Exercise the actual shipped 0.7.3/0.7.4 schema (49) -> current (50) upgrade.
    prior_schema = 49 if current_schema > 49 else current_schema - 1

    state_root = tmp_path / "state"
    workspace = tmp_path / "workspace"
    custody = tmp_path / "custody"
    xdg_config = tmp_path / "xdg-config"
    workspace.mkdir()
    xdg_config.mkdir()

    # Keep the Unix socket path under macOS's 104-byte sun_path limit regardless of TMPDIR.
    short_root = "/tmp" if Path("/tmp").is_dir() else None
    sock_dir = Path(tempfile.mkdtemp(prefix="cx-whl-", dir=short_root))
    sock_path = sock_dir / "d.sock"
    env = {
        **os.environ,
        "CRUXIBLE_STATE_ROOT": str(state_root),
        "CRUXIBLE_SERVER_SOCKET": str(sock_path),
        "CRUXIBLE_NO_AUTOSTART": "1",
        "XDG_CONFIG_HOME": str(xdg_config),
    }

    def _terminate_and_reap(proc: subprocess.Popen[bytes]) -> None:
        if proc.poll() is not None:
            return
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)

    def _start_daemon(log_path: Path) -> subprocess.Popen[bytes]:
        with log_path.open("wb") as log_file:
            proc = subprocess.Popen(
                [
                    str(cruxible),
                    "server",
                    "start",
                    "--state-root",
                    str(state_root),
                    "--socket",
                    str(sock_path),
                ],
                env=env,
                stdout=log_file,
                stderr=subprocess.STDOUT,
            )
        try:
            deadline = time.monotonic() + 30.0
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    out = log_path.read_text(encoding="utf-8", errors="replace")
                    raise AssertionError(f"daemon exited early ({proc.returncode}):\n{out}")
                remaining = max(1.0, deadline - time.monotonic())
                try:
                    probe = subprocess.run(
                        [
                            str(cruxible),
                            "--server-socket",
                            str(sock_path),
                            "server",
                            "status",
                            "--json",
                        ],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=min(5.0, remaining),
                        check=False,
                    )
                except subprocess.TimeoutExpired:
                    probe = None
                if probe is not None and probe.returncode == 0:
                    return proc
                time.sleep(0.15)
            _terminate_and_reap(proc)
            out = log_path.read_text(encoding="utf-8", errors="replace")
            raise AssertionError(f"daemon did not become ready within 30s:\n{out}")
        except BaseException:
            _terminate_and_reap(proc)
            raise

    def _stop_daemon(proc: subprocess.Popen[bytes]) -> None:
        if proc.poll() is not None:
            return
        try:
            stop = subprocess.run(
                [
                    str(cruxible),
                    "--server-socket",
                    str(sock_path),
                    "server",
                    "stop",
                    "--state-root",
                    str(state_root),
                    "--timeout",
                    "30",
                ],
                env=env,
                capture_output=True,
                text=True,
                timeout=35,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            _terminate_and_reap(proc)
            raise AssertionError("server stop timed out") from exc
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            _terminate_and_reap(proc)
        assert stop.returncode == 0, f"server stop failed:\n{stop.stdout}\n{stop.stderr}"

    proc1: subprocess.Popen[bytes] | None = None
    proc2: subprocess.Popen[bytes] | None = None
    try:
        proc1 = _start_daemon(tmp_path / "daemon-1.log")
        init_res = subprocess.run(
            [
                str(cruxible),
                "--server-socket",
                str(sock_path),
                "init",
                "--workspace",
                str(workspace),
                "--key-dir",
                str(custody),
                "--principal-id",
                "operator",
                "--json",
            ],
            cwd=workspace,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert init_res.returncode == 0, f"init failed:\n{init_res.stdout}\n{init_res.stderr}"
        instance_id = json.loads(init_res.stdout)["instance_id"]
        _stop_daemon(proc1)
        proc1 = None

        projections = state_root / "instances" / instance_id / "projections"
        serving_path = projections / "serving.json"
        serving_raw = json.loads(serving_path.read_bytes())
        head_manifest_name = serving_raw["projection_manifest_name"]
        new_head_name: str | None = None
        head_digest: str | None = None
        for manifest_path in sorted(projections.glob("projection-*.json")):
            raw = json.loads(manifest_path.read_bytes())
            raw["storage_schema_version"] = prior_schema
            rendered = (
                json.dumps(raw, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
                    "utf-8"
                )
                + b"\n"
            )
            historical_name = f"projection-{hashlib.sha256(rendered).hexdigest()}.json"
            manifest_path.chmod(0o600)
            manifest_path.unlink()
            (projections / historical_name).write_bytes(rendered)
            if manifest_path.name == head_manifest_name:
                new_head_name = historical_name
                head_digest = "sha256:" + hashlib.sha256(rendered).hexdigest()
        assert new_head_name is not None and head_digest is not None
        assert new_head_name != head_manifest_name

        db_path = projections / "projection.sqlite3"
        db_path.chmod(0o600)
        conn = sqlite3.connect(db_path)
        try:
            conn.execute(f"PRAGMA user_version = {prior_schema}")
            conn.execute(
                "UPDATE mvcc_state SET storage_schema_version = ? WHERE singleton = 1",
                (prior_schema,),
            )
            conn.execute(
                "UPDATE generations SET storage_schema_version = ?",
                (prior_schema,),
            )
            conn.commit()
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            conn.close()

        stamps_path = projections / "source-authenticated.json"
        if stamps_path.exists():
            stamps_path.chmod(0o600)
        stamps_path.write_bytes(
            json.dumps([{"storage_schema_version": float(prior_schema), "bad": 1.5}]).encode(
                "utf-8"
            )
            + b"\n"
        )

        serving_raw["storage_schema_version"] = prior_schema
        serving_raw["projection_manifest_name"] = new_head_name
        serving_raw["projection_manifest_digest"] = head_digest
        serving_path.unlink()
        serving_path.write_bytes(
            json.dumps(
                serving_raw, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ).encode("utf-8")
            + b"\n"
        )
        serving_path.chmod(0o400)

        # Restart the installed daemon directly over the downgraded derived caches.
        proc2 = _start_daemon(tmp_path / "daemon-2.log")
        orient = subprocess.run(
            [
                str(cruxible),
                "--server-socket",
                str(sock_path),
                "--instance-id",
                instance_id,
                "orient",
                "--json",
            ],
            cwd=workspace,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert orient.returncode == 0, f"orient failed:\n{orient.stdout}\n{orient.stderr}"
        nxt = subprocess.run(
            [
                str(cruxible),
                "--server-socket",
                str(sock_path),
                "--instance-id",
                instance_id,
                "next",
                "--json",
            ],
            cwd=workspace,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert nxt.returncode == 0, f"next failed:\n{nxt.stdout}\n{nxt.stderr}"
        healed_serving = json.loads(serving_path.read_bytes())
        assert healed_serving["storage_schema_version"] == current_schema
        assert healed_serving["projection_manifest_name"] != new_head_name
    finally:
        if proc2 is not None:
            _stop_daemon(proc2)
        if proc1 is not None:
            _stop_daemon(proc1)
        shutil.rmtree(sock_dir, ignore_errors=True)
