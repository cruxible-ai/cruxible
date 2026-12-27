"""Service render/install contract for unattended daemon startup."""

from __future__ import annotations

import plistlib
from pathlib import Path

import pytest
from click.testing import CliRunner
from pydantic import ValidationError

from cruxible_core.cli.main import cli
from cruxible_core.errors import ConfigError
from cruxible_core.runtime.permissions import PermissionMode
from cruxible_core.server.credentials import RuntimeCredentialStore
from cruxible_core.server.registry import get_registry, reset_registry
from cruxible_core.server.service_install import (
    SERVICE_CONFIG_NAME,
    ServiceInstallConfigV1,
    install_service,
    load_service_config,
    render_launchd_service,
    render_systemd_service,
    service_destination,
)


def _config(tmp_path: Path, platform: str) -> ServiceInstallConfigV1:
    executable = tmp_path / "bin" / "cruxible"
    executable.parent.mkdir()
    executable.write_text("executable", encoding="utf-8")
    executable.chmod(0o700)
    return ServiceInstallConfigV1(
        platform=platform,
        executable=str(executable),
        state_root=str(tmp_path / "state"),
        socket_path=str(tmp_path / "daemon.sock"),
        capability_ceiling="governed_write",
        auth_enabled=False,
    )


def test_launchd_and_systemd_render_exact_start_flags_without_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An installer experiment must not pin the daemon allocator. See the
    # repeated-read measurements in benchmarks/daemon_memory.md.
    monkeypatch.setenv("PYTHONMALLOC", "malloc")
    darwin = _config(tmp_path, "darwin")
    plist = plistlib.loads(render_launchd_service(darwin))
    arguments = plist["ProgramArguments"]
    assert arguments[:3] == [darwin.executable, "server", "start"]
    assert arguments[arguments.index("--state-root") + 1] == darwin.state_root
    assert arguments[arguments.index("--socket") + 1] == darwin.socket_path
    assert plist["RunAtLoad"] is True
    assert plist["KeepAlive"] == {"SuccessfulExit": False}
    assert "PYTHONMALLOC" not in plist["EnvironmentVariables"]
    # Normal priority on both platforms, never launchd's default throttling.
    assert plist["ProcessType"] == "Interactive"

    linux = darwin.model_copy(update={"platform": "linux"})
    unit = render_systemd_service(linux).decode("utf-8")
    assert f'ExecStart="{linux.executable}" "server" "start"' in unit
    assert '"--capability-ceiling" "governed_write"' in unit
    assert "Restart=on-failure" in unit
    assert all(
        "PYTHONMALLOC" not in line for line in unit.splitlines() if line.startswith("Environment=")
    )
    assert "Nice=0" in unit.splitlines()
    for forbidden in ("bearer", "bootstrap", "password", "secret", "token"):
        assert forbidden.encode() not in (render_launchd_service(darwin) + unit.encode()).lower()


def test_service_destinations_are_canonical_user_paths(tmp_path: Path) -> None:
    assert service_destination("darwin", home=tmp_path) == (
        tmp_path / "Library" / "LaunchAgents" / "ai.cruxible.daemon.plist"
    )
    assert service_destination("linux", home=tmp_path) == (
        tmp_path / ".config" / "systemd" / "user" / "cruxible.service"
    )


def test_print_is_pure_and_an_auth_flag_against_an_auth_off_latch_refuses(
    tmp_path: Path,
    monkeypatch,
) -> None:  # type: ignore[no-untyped-def]
    config = _config(tmp_path, "linux")
    monkeypatch.setattr(
        "cruxible_core.cli.commands.server.current_service_platform", lambda: "linux"
    )
    monkeypatch.setattr(
        "cruxible_core.cli.commands.server.resolved_cruxible_executable",
        lambda: Path(config.executable),
    )
    monkeypatch.setattr(
        "cruxible_core.cli.commands.server.install_service",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("install called")),
    )

    printed = CliRunner().invoke(
        cli,
        [
            "server",
            "install-service",
            "--state-root",
            config.state_root,
            "--socket",
            config.socket_path,
            "--print",
        ],
    )
    assert printed.exit_code == 0, printed.output
    assert "ExecStart=" in printed.output
    assert not (Path(config.state_root) / "daemon" / "service-install-v1.json").exists()

    refused = CliRunner().invoke(
        cli,
        [
            "server",
            "install-service",
            "--state-root",
            config.state_root,
            "--socket",
            config.socket_path,
            "--auth",
            "--print",
        ],
    )
    assert refused.exit_code == 1
    assert "service_install.auth_posture_mismatch" in refused.output
    assert "cruxible server start --auth --bootstrap-secret-file PATH" in refused.output


@pytest.mark.parametrize(
    ("platform", "expected_calls"),
    (
        (
            "darwin",
            lambda destination: [["launchctl", "load", "-w", str(destination)]],
        ),
        (
            "linux",
            lambda destination: [
                ["systemctl", "--user", "daemon-reload"],
                ["systemctl", "--user", "enable", "--now", destination.name],
            ],
        ),
    ),
)
def test_install_records_then_enables_and_starts(
    tmp_path: Path,
    monkeypatch,
    platform: str,
    expected_calls,
) -> None:  # type: ignore[no-untyped-def]
    config = _config(tmp_path, platform)
    monkeypatch.setenv("HOME", str(tmp_path))
    destination = service_destination(platform)
    calls: list[list[str]] = []
    monkeypatch.setattr(
        "cruxible_core.server.service_install.subprocess.run",
        lambda command, **_kwargs: calls.append(command),
    )

    assert install_service(config) == destination
    assert load_service_config(Path(config.state_root)) == config
    assert calls == expected_calls(destination)
    if platform == "darwin":
        plist = plistlib.loads(destination.read_bytes())
        assert plist["RunAtLoad"] is True
        assert plist["KeepAlive"] == {"SuccessfulExit": False}
    record = Path(config.state_root) / "daemon" / SERVICE_CONFIG_NAME
    for forbidden in ("bearer", "bootstrap", "password", "secret", "token"):
        assert forbidden.encode() not in record.read_bytes().lower()


def test_replace_on_darwin_boots_out_existing_job_before_reloading(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _config(tmp_path, "darwin")
    monkeypatch.setenv("HOME", str(tmp_path))
    destination = service_destination("darwin")
    destination.parent.mkdir(parents=True)
    destination.write_bytes(b"existing-plist")
    calls: list[list[str]] = []
    monkeypatch.setattr(
        "cruxible_core.server.service_install.subprocess.run",
        lambda command, **_kwargs: calls.append(command),
    )

    install_service(config, replace=True)

    assert len(calls) == 2
    assert calls[0][:2] == ["launchctl", "bootout"]
    assert calls[0][2].endswith("/ai.cruxible.daemon")
    assert calls[1] == ["launchctl", "load", "-w", str(destination)]


def test_print_reuses_and_revalidates_recorded_settings(
    tmp_path: Path,
    monkeypatch,
) -> None:  # type: ignore[no-untyped-def]
    config = _config(tmp_path, "linux")
    record = Path(config.state_root) / "daemon" / SERVICE_CONFIG_NAME
    record.parent.mkdir(parents=True)
    record.write_text(config.model_dump_json(indent=2) + "\n", encoding="utf-8")
    monkeypatch.setattr(
        "cruxible_core.cli.commands.server.current_service_platform", lambda: "linux"
    )
    monkeypatch.setattr(
        "cruxible_core.cli.commands.server.resolved_cruxible_executable",
        lambda: (_ for _ in ()).throw(AssertionError("recorded executable was replaced")),
    )

    result = CliRunner().invoke(
        cli,
        ["server", "install-service", "--state-root", config.state_root, "--print"],
    )

    assert result.exit_code == 0, result.output
    assert f'ExecStart="{config.executable}" "server" "start"' in result.output


@pytest.mark.parametrize(
    "hostile",
    (
        "socket\nExecStartPre=/bin/echo pwned",
        "socket\rEnvironment=INJECTED=true",
        "=unit-directive",
    ),
)
def test_service_config_refuses_unit_control_injection(
    tmp_path: Path,
    hostile: str,
) -> None:
    values = _config(tmp_path, "linux").model_dump()
    values["socket_path"] = hostile

    with pytest.raises(ValidationError, match="control characters|must not start"):
        ServiceInstallConfigV1.model_validate(values)


def test_systemd_escapes_percent_specifiers_in_argv(tmp_path: Path) -> None:
    config = _config(tmp_path, "linux").model_copy(
        update={"socket_path": str(tmp_path / "%h.sock")}
    )

    unit = render_systemd_service(config).decode("utf-8")

    assert "%%h.sock" in unit


def _latch_auth_required(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CRUXIBLE_STATE_ROOT", str(root))
    reset_registry()
    get_registry().create_governed_instance_with_id("inst_auth")
    RuntimeCredentialStore(root / "daemon" / "runtime_credentials.db").create_credential(
        instance_id="inst_auth",
        label="service",
        permission_mode=PermissionMode.ADMIN,
    )


def test_existing_or_dangling_link_unit_requires_replace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _config(tmp_path, "linux")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(
        "cruxible_core.server.service_install.subprocess.run",
        lambda *_args, **_kwargs: None,
    )
    destination = service_destination("linux")
    destination.parent.mkdir(parents=True)
    destination.write_bytes(b"existing-unit")

    with pytest.raises(ConfigError, match="--replace"):
        install_service(config)
    assert destination.read_bytes() == b"existing-unit"
    assert not (Path(config.state_root) / "daemon" / SERVICE_CONFIG_NAME).exists()

    install_service(config, replace=True)
    assert destination.read_bytes() != b"existing-unit"
    destination.unlink()
    destination.symlink_to(tmp_path / "missing-unit")
    with pytest.raises(ConfigError, match="--replace"):
        install_service(config)
    assert destination.is_symlink()


@pytest.mark.parametrize("auth_required", (False, True))
def test_install_service_defaults_to_the_state_root_auth_latch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    auth_required: bool,
) -> None:
    config = _config(tmp_path, "linux")
    root = Path(config.state_root)
    if auth_required:
        _latch_auth_required(root, monkeypatch)
    monkeypatch.setattr(
        "cruxible_core.cli.commands.server.current_service_platform", lambda: "linux"
    )
    monkeypatch.setattr(
        "cruxible_core.cli.commands.server.resolved_cruxible_executable",
        lambda: Path(config.executable),
    )

    result = CliRunner().invoke(
        cli,
        [
            "server",
            "install-service",
            "--state-root",
            str(root),
            "--socket",
            str(config.socket_path),
            "--print",
        ],
    )

    assert result.exit_code == 0, result.output
    expected = "true" if auth_required else "false"
    assert f"CRUXIBLE_SERVER_AUTH={expected}" in result.output
    reset_registry()


@pytest.mark.parametrize("auth_required", (False, True))
def test_install_service_refuses_an_explicit_auth_latch_disagreement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    auth_required: bool,
) -> None:
    config = _config(tmp_path, "linux")
    root = Path(config.state_root)
    if auth_required:
        _latch_auth_required(root, monkeypatch)
    monkeypatch.setattr(
        "cruxible_core.cli.commands.server.current_service_platform", lambda: "linux"
    )
    monkeypatch.setattr(
        "cruxible_core.cli.commands.server.resolved_cruxible_executable",
        lambda: Path(config.executable),
    )
    flag = "--no-auth" if auth_required else "--auth"

    result = CliRunner().invoke(
        cli,
        [
            "server",
            "install-service",
            "--state-root",
            str(root),
            "--socket",
            str(config.socket_path),
            flag,
            "--print",
        ],
    )

    assert result.exit_code != 0
    assert "service_install.auth_posture_mismatch" in result.output
    assert "repair:" in result.output
    reset_registry()


@pytest.mark.parametrize(
    ("option", "hostile"),
    (
        ("--socket", "{root}/a\nExecStartPre=/bin/echo pwned/daemon.sock"),
        ("--host", "=unit-directive"),
    ),
)
def test_install_service_renders_a_hostile_value_refusal_the_operator_can_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    option: str,
    hostile: str,
) -> None:
    """The hostile-value refusal must not reach the operator as empty output.

    The validators raise `pydantic.ValidationError`, which is not a `CoreError`;
    raised bare it escapes `handle_errors` and the operator sees exit 1 with an
    empty stdout and stderr.
    """

    config = _config(tmp_path, "linux")
    hostile = hostile.format(root=tmp_path)
    monkeypatch.setattr(
        "cruxible_core.cli.commands.server.current_service_platform", lambda: "linux"
    )
    monkeypatch.setattr(
        "cruxible_core.cli.commands.server.resolved_cruxible_executable",
        lambda: Path(config.executable),
    )
    monkeypatch.setattr(
        "cruxible_core.cli.commands.server.install_service",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("install called")),
    )

    result = CliRunner().invoke(
        cli,
        [
            "server",
            "install-service",
            "--state-root",
            config.state_root,
            option,
            hostile,
            "--print",
        ],
    )

    assert result.exit_code != 0
    assert result.output.strip() != ""
    assert "service_install.settings_invalid" in result.output
    assert "repair:" in result.output
    assert not isinstance(result.exception, ValidationError)
    assert "ExecStartPre" not in result.output.replace(hostile, "")


def test_install_service_refuses_an_out_of_range_port_with_the_same_typed_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _config(tmp_path, "linux")
    monkeypatch.setattr(
        "cruxible_core.cli.commands.server.current_service_platform", lambda: "linux"
    )
    monkeypatch.setattr(
        "cruxible_core.cli.commands.server.resolved_cruxible_executable",
        lambda: Path(config.executable),
    )

    result = CliRunner().invoke(
        cli,
        [
            "server",
            "install-service",
            "--state-root",
            config.state_root,
            "--port",
            "99999",
            "--print",
        ],
    )

    assert result.exit_code != 0
    assert "service_install.settings_invalid" in result.output
    assert "port must be between 1 and 65535" in result.output


def _latch_auth_required_without_credentials(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Latch the state root auth-on while leaving it with no active credential."""

    monkeypatch.setenv("CRUXIBLE_STATE_ROOT", str(root))
    reset_registry()
    store = RuntimeCredentialStore(root / "daemon" / "runtime_credentials.db")
    store.mark_auth_required("test_durable_credential_gate")


def test_install_service_refuses_an_auth_required_root_with_no_durable_credential(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The durable-credential gate is the refusal, not the auth-latch disagreement.

    An auth-required root with no active credential would otherwise install a
    service unit that can never authenticate on boot.
    """

    config = _config(tmp_path, "linux")
    root = Path(config.state_root)
    _latch_auth_required_without_credentials(root, monkeypatch)
    monkeypatch.setattr(
        "cruxible_core.cli.commands.server.current_service_platform", lambda: "linux"
    )
    monkeypatch.setattr(
        "cruxible_core.cli.commands.server.resolved_cruxible_executable",
        lambda: Path(config.executable),
    )
    monkeypatch.setattr(
        "cruxible_core.cli.commands.server.install_service",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("install called")),
    )

    result = CliRunner().invoke(
        cli,
        [
            "server",
            "install-service",
            "--state-root",
            str(root),
            "--socket",
            str(config.socket_path),
            "--print",
        ],
    )

    assert result.exit_code != 0
    assert "auth-on unattended startup requires an active durable runtime credential" in (
        result.output
    )
    assert "cruxible server start --auth --bootstrap-secret-file PATH" in result.output
    assert not (root / "daemon" / SERVICE_CONFIG_NAME).exists()
    reset_registry()


def test_install_service_refuses_a_tcp_service_without_auth(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _config(tmp_path, "linux")
    monkeypatch.setattr(
        "cruxible_core.cli.commands.server.current_service_platform", lambda: "linux"
    )
    monkeypatch.setattr(
        "cruxible_core.cli.commands.server.resolved_cruxible_executable",
        lambda: Path(config.executable),
    )

    result = CliRunner().invoke(
        cli,
        ["server", "install-service", "--state-root", config.state_root, "--print"],
    )

    assert result.exit_code == 2
    assert "service_install.tcp_requires_auth" in result.output
    assert "--socket PATH" in result.output


def test_an_installed_service_is_found_only_with_its_unit_and_started_on_demand(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The MCP adapter's auto-start prefers this service (`cruxible_core.mcp.daemon`)."""

    from cruxible_core.server import service_install

    platform = service_install.current_service_platform()
    config = _config(tmp_path, platform)
    state_root = Path(config.state_root)
    monkeypatch.setenv("HOME", str(tmp_path))
    calls: list[list[str]] = []
    monkeypatch.setattr(
        "cruxible_core.server.service_install.subprocess.run",
        lambda command, **_kwargs: calls.append(command),
    )
    assert service_install.installed_service_config(state_root) is None

    install_service(config)
    assert service_install.installed_service_config(state_root) == config
    service_destination(platform).unlink()
    assert service_install.installed_service_config(state_root) is None
    install_service(config)

    calls.clear()
    service_install.start_installed_service(config)
    (command,) = calls
    assert "start" in command or "kickstart" in command
