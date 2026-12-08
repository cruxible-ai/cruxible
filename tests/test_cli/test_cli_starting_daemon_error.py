"""Tests for reporting active daemon startup progress on local Unix-socket connect errors."""

from __future__ import annotations

import json
import os
import shutil
import socket
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from click.testing import CliRunner

from cruxible_client.errors import ServerUnreachableError
from cruxible_core import startup_progress
from cruxible_core.cli.main import cli
from cruxible_core.server.config import get_server_log_path
from cruxible_core.server.state_lock import StateRootLock


@contextmanager
def _short_state_root() -> Iterator[tuple[Path, Path]]:
    """Create a short temp directory so AF_UNIX socket paths stay under platform limits."""

    root = Path(tempfile.mkdtemp(prefix="cxs"))
    try:
        sock = root / "run" / "daemon.sock"
        yield root, sock
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _write_starting_log(state_root: Path, *, boot_id: str, instance_id: str = "inst_demo") -> None:
    log_path = get_server_log_path({"CRUXIBLE_STATE_ROOT": str(state_root)})
    log_path.parent.mkdir(parents=True, exist_ok=True)
    records = [
        {
            "event": startup_progress.STARTED,
            "step": "daemon_start",
            "boot_id": boot_id,
            "timestamp": "2026-12-07T12:00:00Z",
        },
        {
            "event": startup_progress.STARTED,
            "step": "projection_rebuild",
            "instance_id": instance_id,
            "boot_id": boot_id,
            "timestamp": "2026-12-07T12:00:01Z",
        },
    ]
    log_path.write_text(
        "".join(json.dumps(row) + "\n" for row in records),
        encoding="utf-8",
    )


@pytest.mark.parametrize(
    "command_args",
    [["orient"], ["next"], ["get", "item/one"]],
    ids=["orient", "next", "get"],
)
@pytest.mark.parametrize(
    "mode",
    ["missing_socket", "refused_socket"],
    ids=["enoent", "econnrefused"],
)
def test_unix_socket_connect_failure_reports_starting_daemon(
    monkeypatch: pytest.MonkeyPatch,
    command_args: list[str],
    mode: str,
) -> None:
    """Real ENOENT / ECONNREFUSED on a Unix socket reports active daemon startup progress."""

    with _short_state_root() as (state_root, sock):
        if mode == "refused_socket":
            sock.parent.mkdir(parents=True, exist_ok=True)
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                srv.bind(str(sock))
            finally:
                srv.close()

        boot_id = "boot-test-starting-1"
        monkeypatch.setenv("CRUXIBLE_STATE_ROOT", str(state_root))
        monkeypatch.setenv("CRUXIBLE_NO_AUTOSTART", "1")
        monkeypatch.delenv("CRUXIBLE_SERVER_LOG_PATH", raising=False)
        monkeypatch.delenv("CRUXIBLE_SERVER_URL", raising=False)
        monkeypatch.delenv("CRUXIBLE_SERVER_SOCKET", raising=False)
        _write_starting_log(state_root, boot_id=boot_id)

        runner = CliRunner()
        with StateRootLock(state_root, transport=f"unix socket {sock}", boot_id=boot_id):
            result = runner.invoke(
                cli,
                [
                    "--no-autostart",
                    "--server-socket",
                    str(sock),
                    "--instance-id",
                    "inst_demo",
                    *command_args,
                ],
            )

    assert result.exit_code == 1, result.output
    assert f"Daemon is starting (pid {os.getpid()}), not hung:" in result.output
    assert "rebuilding the head projection for inst_demo" in result.output
    assert "Repair: run `cruxible server start`" not in result.output


def test_raw_httpx_transport_error_also_reports_starting_daemon(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Direct httpx.ConnectError wrapping FileNotFoundError also reports startup progress."""

    with _short_state_root() as (state_root, sock):
        boot_id = "boot-test-httpx-1"
        monkeypatch.setenv("CRUXIBLE_STATE_ROOT", str(state_root))
        monkeypatch.setenv("CRUXIBLE_NO_AUTOSTART", "1")
        monkeypatch.delenv("CRUXIBLE_SERVER_LOG_PATH", raising=False)
        monkeypatch.delenv("CRUXIBLE_SERVER_URL", raising=False)
        monkeypatch.delenv("CRUXIBLE_SERVER_SOCKET", raising=False)
        _write_starting_log(state_root, boot_id=boot_id)

        def _raise_connect(*_args: Any, **_kwargs: Any) -> Any:
            try:
                raise FileNotFoundError(2, "No such file or directory")
            except FileNotFoundError as inner:
                raise httpx.ConnectError("No such file or directory") from inner

        monkeypatch.setattr(
            "cruxible_core.cli.commands.read_commands._dispatch_server_call",
            _raise_connect,
        )
        runner = CliRunner()
        with StateRootLock(state_root, transport=f"unix socket {sock}", boot_id=boot_id):
            result = runner.invoke(
                cli,
                [
                    "--no-autostart",
                    "--server-socket",
                    str(sock),
                    "--instance-id",
                    "inst_demo",
                    "orient",
                ],
            )

    assert result.exit_code == 1, result.output
    assert f"Daemon is starting (pid {os.getpid()}), not hung:" in result.output
    assert "Repair: run `cruxible server start`" not in result.output


def test_unix_socket_connect_failure_keeps_start_repair_when_no_daemon_starting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without an active starting daemon, connect failures keep the start repair line."""

    with _short_state_root() as (state_root, sock):
        monkeypatch.setenv("CRUXIBLE_STATE_ROOT", str(state_root))
        monkeypatch.setenv("CRUXIBLE_NO_AUTOSTART", "1")
        monkeypatch.delenv("CRUXIBLE_SERVER_LOG_PATH", raising=False)
        monkeypatch.delenv("CRUXIBLE_SERVER_URL", raising=False)
        monkeypatch.delenv("CRUXIBLE_SERVER_SOCKET", raising=False)

        runner = CliRunner()
        result = runner.invoke(
            cli,
            [
                "--no-autostart",
                "--server-socket",
                str(sock),
                "--instance-id",
                "inst_demo",
                "orient",
            ],
        )
    assert result.exit_code == 1, result.output
    assert "Daemon is starting" not in result.output
    assert "Repair: run `cruxible server start`" in result.output


def test_tcp_connect_failure_does_not_attribute_local_starting_daemon(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TCP `--server-url` failures do not masquerade as the local default daemon starting."""

    with _short_state_root() as (state_root, sock):
        boot_id = "boot-test-tcp-1"
        monkeypatch.setenv("CRUXIBLE_STATE_ROOT", str(state_root))
        monkeypatch.setenv("CRUXIBLE_NO_AUTOSTART", "1")
        monkeypatch.delenv("CRUXIBLE_SERVER_LOG_PATH", raising=False)
        _write_starting_log(state_root, boot_id=boot_id)

        def _fail_dispatch(*_args: Any, **_kwargs: Any) -> Any:
            cause = ConnectionRefusedError(61, "Connection refused")
            err = ServerUnreachableError("http://127.0.0.1:9999", str(cause))
            err.__cause__ = cause
            raise err

        monkeypatch.setattr(
            "cruxible_core.cli.commands.read_commands._dispatch_server_call",
            _fail_dispatch,
        )

        runner = CliRunner()
        with StateRootLock(state_root, transport=f"unix socket {sock}", boot_id=boot_id):
            result = runner.invoke(
                cli,
                [
                    "--no-autostart",
                    "--server-url",
                    "http://127.0.0.1:9999",
                    "--instance-id",
                    "inst_demo",
                    "orient",
                ],
            )
    assert result.exit_code == 1, result.output
    assert "Daemon is starting" not in result.output
    assert "Repair: run `cruxible server start`" in result.output


def test_no_daemon_message_reports_starting_daemon_on_default_socket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When no socket flag is given and autostart is off, report active startup on default root."""

    with _short_state_root() as (state_root, sock):
        boot_id = "boot-test-default-1"
        monkeypatch.setenv("CRUXIBLE_STATE_ROOT", str(state_root))
        monkeypatch.setenv("CRUXIBLE_NO_AUTOSTART", "1")
        monkeypatch.delenv("CRUXIBLE_SERVER_LOG_PATH", raising=False)
        monkeypatch.delenv("CRUXIBLE_SERVER_URL", raising=False)
        monkeypatch.delenv("CRUXIBLE_SERVER_SOCKET", raising=False)
        _write_starting_log(state_root, boot_id=boot_id)

        runner = CliRunner()
        with StateRootLock(state_root, transport=f"unix socket {sock}", boot_id=boot_id):
            result = runner.invoke(
                cli,
                ["--no-autostart", "--instance-id", "inst_demo", "orient"],
            )
    assert result.exit_code == 2, result.output
    assert f"Daemon is starting (pid {os.getpid()}), not hung:" in result.output
    assert "Start one with `cruxible server start" not in result.output
