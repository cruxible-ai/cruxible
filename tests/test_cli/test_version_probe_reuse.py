"""Regression tests for L1: eliminate duplicate GET /version probes."""

from __future__ import annotations

import http.server
import json
import os
import socket
import socketserver
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import click
import pytest

from cruxible_client import __version__
from cruxible_client.authoring.sdk_types import IncompatibleDaemonVersion
from cruxible_client.compatibility import (
    PROBED_VERSION_ENV,
    check_daemon_compatibility,
    encode_probed_version_env,
)
from cruxible_client.contracts.authoring.snapshot_digest import (
    AUTHORING_SDK_CONTRACT_SNAPSHOT_DIGEST,
)
from cruxible_core.cli.commands import _common
from cruxible_core.cli.commands.python_runner import child_environment
from cruxible_core.mcp import daemon


class _UnixHTTPServer(socketserver.UnixStreamServer):
    allow_reuse_address = True


def _start_counting_unix_server(
    socket_path: Path, payload: dict[str, Any]
) -> tuple[_UnixHTTPServer, list[str], threading.Thread]:
    paths: list[str] = []
    body = json.dumps(payload).encode("utf-8")

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            paths.append(self.path)
            if self.path == "/version":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            return

        def address_string(self) -> str:
            return "unix"

    socket_path.parent.mkdir(parents=True, exist_ok=True)
    server = _UnixHTTPServer(str(socket_path), Handler)
    server.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, paths, thread


def test_cli_get_client_reuses_ensure_cli_daemon_version_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with tempfile.TemporaryDirectory(prefix="cx-l1-", dir="/tmp") as raw_dir:
        state_root = Path(raw_dir) / "sr"
        socket_path = state_root / "run" / "daemon.sock"
        payload = {
            "version": __version__,
            "sdk_contract_snapshot_digest": AUTHORING_SDK_CONTRACT_SNAPSHOT_DIGEST,
        }
        server, seen, thread = _start_counting_unix_server(socket_path, payload)
        monkeypatch.setenv("CRUXIBLE_STATE_ROOT", str(state_root))
        monkeypatch.delenv("CRUXIBLE_SKIP_VERSION_CHECK", raising=False)
        monkeypatch.delenv("CRUXIBLE_NO_AUTOSTART", raising=False)
        monkeypatch.delenv(PROBED_VERSION_ENV, raising=False)
        try:
            cmd = click.Command("probe")
            with click.Context(cmd, obj={"server_socket": str(socket_path)}):
                client = _common._get_client()
                assert client is not None
                client.close()
            assert seen == ["/version"], f"expected single /version probe, saw {seen}"
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


def test_cli_reuses_answering_default_socket_version_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with tempfile.TemporaryDirectory(prefix="cx-l1-", dir="/tmp") as raw_dir:
        state_root = Path(raw_dir) / "sr"
        socket_path = state_root / "run" / "daemon.sock"
        payload = {
            "version": __version__,
            "sdk_contract_snapshot_digest": AUTHORING_SDK_CONTRACT_SNAPSHOT_DIGEST,
        }
        server, seen, thread = _start_counting_unix_server(socket_path, payload)
        monkeypatch.setenv("CRUXIBLE_STATE_ROOT", str(state_root))
        monkeypatch.delenv("CRUXIBLE_SKIP_VERSION_CHECK", raising=False)
        monkeypatch.delenv(PROBED_VERSION_ENV, raising=False)
        try:
            found = daemon.answering_default_socket()
            assert found == str(socket_path.resolve())
            cmd = click.Command("probe")
            with click.Context(
                cmd,
                obj={"server_socket": found, "target_transport_source": "state_root"},
            ):
                client = _common._get_client()
                assert client is not None
                client.close()
            assert seen == ["/version"], f"expected single /version probe, saw {seen}"
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


def test_python_runner_forwards_probed_version_once_for_matching_transport(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    socket_path = tmp_path / "run" / "daemon.sock"
    payload = {
        "version": __version__,
        "sdk_contract_snapshot_digest": AUTHORING_SDK_CONTRACT_SNAPSHOT_DIGEST,
    }
    obj = {
        "server_socket": str(socket_path),
        "_probed_version": payload,
        "_probed_version_transport": (None, str(socket_path)),
    }
    env = child_environment(obj, environ={})
    assert PROBED_VERSION_ENV in env

    calls = 0

    class _FakeClient:
        def __init__(self, target: str) -> None:
            self._client = SimpleNamespace(_target=target, write_refusal=None)

        def _version_info(self) -> tuple[str, str | None]:
            nonlocal calls
            calls += 1
            return (__version__, AUTHORING_SDK_CONTRACT_SNAPSHOT_DIGEST)

    monkeypatch.setenv(PROBED_VERSION_ENV, env[PROBED_VERSION_ENV])
    monkeypatch.delenv("CRUXIBLE_SKIP_VERSION_CHECK", raising=False)

    # A different transport never consumes the cached probe.
    other = _FakeClient(f"unix:{tmp_path / 'other.sock'}")
    check_daemon_compatibility(other)
    assert calls == 1
    assert PROBED_VERSION_ENV in os.environ

    # Matching transport consumes the forwarded probe with zero HTTP calls.
    matching = _FakeClient(f"unix:{socket_path}")
    check_daemon_compatibility(matching)
    assert calls == 1
    assert PROBED_VERSION_ENV not in os.environ

    # A second check in the same process probes fresh.
    check_daemon_compatibility(matching)
    assert calls == 2


def test_check_daemon_compatibility_enforces_skew_on_preprobed_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CRUXIBLE_SKIP_VERSION_CHECK", raising=False)
    client = SimpleNamespace(
        _client=SimpleNamespace(_target="http://127.0.0.1:8100", write_refusal=None),
        _version_info=lambda: pytest.fail("should not probe when version_payload is supplied"),
    )
    with pytest.raises(IncompatibleDaemonVersion):
        check_daemon_compatibility(
            client,
            version_payload={"version": "99.0.0", "sdk_contract_snapshot_digest": "sha256:bad"},
        )
    assert (
        encode_probed_version_env(
            {"version": __version__, "sdk_contract_snapshot_digest": "sha256:abc"},
            server_url="http://127.0.0.1:8100",
        )
        is not None
    )
