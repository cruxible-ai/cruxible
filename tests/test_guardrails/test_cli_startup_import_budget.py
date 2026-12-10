"""Fresh-subprocess import-boundary and startup budget guardrails (client-package-boundaries)."""

from __future__ import annotations

import json
import os
import shutil
import socketserver
import subprocess
import sys
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest
from tests.support.short_temporary_root import short_temporary_directory

from cruxible_client import __version__
from cruxible_client.contracts.authoring.snapshot_digest import (
    AUTHORING_SDK_CONTRACT_SNAPSHOT_DIGEST,
)

FORBIDDEN_DAEMON_PREFIXES = (
    "cruxible_core.runtime",
    "cruxible_core.service",
    "cruxible_core.procedures",
    "cruxible_core.exhaust",
    "cruxible_core.ledger",
    "cruxible_core.mcp",
)
FORBIDDEN_SERVER_FRAMEWORKS = frozenset({"fastapi", "starlette", "uvicorn", "fastmcp"})
CLI_JSON_CRUXIBLE_MODULE_CAP = 60
CLIENT_CRUXIBLE_MODULE_CAP = 35

_COORD = {
    "tag": "playbill-accepted-coordinate-v1",
    "git_oid": "a" * 40,
    "semantic_root": "sha256:" + "1" * 64,
    "generation_root": "sha256:" + "2" * 64,
    "compiler_digest": "sha256:" + "3" * 64,
}
_HEALTH = {"tag": "playbill-next-health-v1", "state": "healthy", "detail": {}}
_LIVE_RESPONSES: dict[str, dict[str, object]] = {
    "/version": {
        "version": __version__,
        "sdk_contract_snapshot_digest": AUTHORING_SDK_CONTRACT_SNAPSHOT_DIGEST,
        "protocol_version": 1,
    },
    "/api/v1/inst_budget/head": {
        "tag": "playbill-head-v1",
        "instance": "inst_budget",
        "coordinate": _COORD,
        "generation": 1,
    },
    "/api/v1/inst_budget/sources": {
        "tag": "playbill-source-list-v1",
        "git_oid": "a" * 40,
        "items": [],
        "truncated": False,
        "unregistered_cited_source_ids": [],
    },
    "/api/v1/inst_budget/get": {
        "tag": "playbill-get-result-v1",
        "ref": "CLM-1",
        "kind": "claim",
        "detail": "summary",
        "coordinate": {"git_oid": "a" * 12, "generation": 1},
        "evaluation_time": "2026-01-01T00:00:00Z",
    },
    "/api/v1/inst_budget/orient": {
        "tag": "playbill-orient-v1",
        "instance": "inst_budget",
        "coordinate": _COORD,
        "generation": 1,
        "kinds": [],
        "counts": {},
        "queries": [],
        "you": {"actor": "a", "can_author": True},
        "attention": [],
        "next": [],
    },
    "/api/v1/inst_budget/next": {
        "tag": "playbill-next-result-v2",
        "coordinate": _COORD,
        "evaluation_time": "2026-01-01T00:00:00Z",
        "observed_domains": ["accepted_state"],
        "unobserved_domains": [],
        "status": {
            "tag": "playbill-next-status-v1",
            "blocking": False,
            "instance": _HEALTH,
            "floor": _HEALTH,
            "ledger_mirror": _HEALTH,
            "provider_lane": _HEALTH,
            "procedure_catalog": _HEALTH,
            "compiler": _HEALTH,
            "line_dispatch": _HEALTH,
            "consumers": _HEALTH,
            "triggers": _HEALTH,
        },
        "items": [],
        "total_items": 0,
        "result_digest": "sha256:" + "4" * 64,
        "attestation_head_digest": "sha256:" + "5" * 64,
    },
    "/api/v1/inst_budget/proposals": {
        "tag": "playbill-proposal-list-v1",
        "coordinate": _COORD,
        "entries": [],
        "truncated": False,
    },
    "/api/v1/inst_budget/lines/my-line/runs": {
        "tag": "playbill-procedure-run-state-v2",
        "run_id": "run-1",
        "procedure_identity": {"kind": "Procedure", "name": "demo"},
        "procedure_artifact_digest": "sha256:" + "6" * 64,
        "bound_coordinate": _COORD,
        "head_at_admission": _COORD,
        "lane": "current",
        "evaluation_time": "2026-01-01T00:00:00Z",
        "status": "succeeded",
        "pending_inputs": [],
        "outcomes": [],
        "next_operation": {},
    },
}


class _UnixHTTPServer(socketserver.UnixStreamServer):
    allow_reuse_address = True


class _StubHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def _reply(self) -> None:
        path = self.path.split("?", 1)[0]
        length = int(self.headers.get("Content-Length", "0"))
        if length:
            self.rfile.read(length)
        payload = _LIVE_RESPONSES.get(path)
        if payload is None:
            self.send_response(404)
            self.end_headers()
            return
        body = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = _reply
    do_POST = _reply


@pytest.fixture(scope="module")
def stub_unix_socket() -> Iterator[tuple[str, Path]]:
    workdir = short_temporary_directory("cximp")
    sock_path = str(workdir / "d.sock")
    server = _UnixHTTPServer(sock_path, _StubHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield sock_path, workdir
    finally:
        server.shutdown()
        server.server_close()
        shutil.rmtree(workdir, ignore_errors=True)


def _assert_clean_modules(modules: list[str], *, cap: int, label: str) -> None:
    crux = sorted(m for m in modules if m.startswith("cruxible_"))
    bad_daemon = sorted(
        m
        for m in crux
        if any(m == prefix or m.startswith(prefix + ".") for prefix in FORBIDDEN_DAEMON_PREFIXES)
    )
    bad_frameworks = sorted(m for m in modules if m.split(".", 1)[0] in FORBIDDEN_SERVER_FRAMEWORKS)
    assert bad_daemon == [], f"{label} imported forbidden daemon modules: {bad_daemon}"
    assert bad_frameworks == [], f"{label} imported forbidden server frameworks: {bad_frameworks}"
    assert len(crux) <= cap, f"{label} loaded {len(crux)} cruxible_* modules (cap {cap}): {crux}"


def test_cruxible_client_import_stays_within_module_budget() -> None:
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            "import json, sys; from cruxible_client import CruxibleClient; "
            "print(json.dumps(list(sys.modules)))",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    _assert_clean_modules(
        json.loads(completed.stdout),
        cap=CLIENT_CRUXIBLE_MODULE_CAP,
        label="from cruxible_client import CruxibleClient",
    )


@pytest.mark.parametrize(
    "subcommand_args",
    [
        ["get", "CLM-1", "--json"],
        ["next", "--json"],
        ["line", "run", "my-line", "--json"],
        ["proposal", "list", "--json"],
        ["orient", "--json"],
    ],
    ids=["get-json", "next-json", "line-run-json", "proposal-list-json", "orient-json"],
)
def test_cli_json_commands_explicit_socket_import_boundary_and_budget(
    stub_unix_socket: tuple[str, Path],
    subcommand_args: list[str],
) -> None:
    sock_path, workdir = stub_unix_socket
    argv = [
        "--server-socket",
        sock_path,
        "--instance-id",
        "inst_budget",
        *subcommand_args,
    ]
    snippet = f"""
import io, json, sys
from contextlib import redirect_stdout
from cruxible_core.cli.main import cli
buf = io.StringIO()
with redirect_stdout(buf):
    cli.main({argv!r}, standalone_mode=False)
parsed = json.loads(buf.getvalue())
assert isinstance(parsed, dict)
print(json.dumps(list(sys.modules)))
"""
    env = {k: v for k, v in os.environ.items() if k != "CRUXIBLE_NO_AUTOSTART"}
    completed = subprocess.run(
        [sys.executable, "-c", snippet],
        check=False,
        capture_output=True,
        text=True,
        cwd=workdir,
        env=env,
    )
    assert completed.returncode == 0, completed.stderr
    _assert_clean_modules(
        json.loads(completed.stdout),
        cap=CLI_JSON_CRUXIBLE_MODULE_CAP,
        label=" ".join(subcommand_args),
    )
