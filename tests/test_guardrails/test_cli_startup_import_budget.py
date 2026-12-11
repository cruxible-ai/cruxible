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
        "tag": "cruxible-source-list-v1",
        "git_oid": "a" * 40,
        "items": [],
        "unregistered_cited_ids": [],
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


def test_unscoped_next_workspace_observation_fetches_first_source_page_once(
    tmp_path: Path,
) -> None:
    """Astra R1 P2 #11: unscoped ``observe_next_workspace_with_coverage`` reuses the already
    fetched first source page instead of issuing a duplicate initial ``list_sources`` call."""

    from cruxible_client.authoring.workspace import observe_next_workspace_with_coverage
    from cruxible_client.contracts.artifacts import ArtifactIdentity
    from cruxible_client.contracts.sources import (
        SourceListItem,
        SourceListResponse,
        SourceRegistration,
        WorkspaceSourceSpec,
        source_digest,
    )

    (tmp_path / "a.md").write_text("alpha\n", encoding="utf-8")
    (tmp_path / "b.md").write_text("beta\n", encoding="utf-8")
    oid = "a" * 40

    def _item(src_id: str, rel: str) -> SourceListItem:
        reg = SourceRegistration(
            identity=ArtifactIdentity(kind="Source", name=src_id),
            observation="live",
            spec=WorkspaceSourceSpec(root="workspace", path=rel),
            media_type="text/markdown",
        )
        return SourceListItem(source=reg, artifact_digest=source_digest(reg).tagged)

    class _CountingClient:
        def __init__(self, *, two_pages: bool) -> None:
            self.two_pages = two_pages
            self.raw_calls = 0
            self.typed_calls: list[str | None] = []

        def head(self, instance_id: str, at: str | None = None) -> object:
            class _H:
                coordinate = _COORD

            return _H()

        def _list_sources_raw_json(self, instance_id: str, **kwargs: object) -> dict[str, object]:
            self.raw_calls += 1
            page = SourceListResponse(
                git_oid=oid,
                items=(_item("src-a", "a.md"),),
                next_cursor="src-a" if self.two_pages else None,
                unregistered_cited_ids=(),
            )
            return page.model_dump(mode="json")

        def list_sources(
            self,
            instance_id: str,
            *,
            after: str | None = None,
            **kwargs: object,
        ) -> SourceListResponse:
            self.typed_calls.append(after)
            assert after == "src-a", f"Expected continuation page only, got after={after!r}"
            return SourceListResponse(
                git_oid=oid,
                items=(_item("src-b", "b.md"),),
                next_cursor=None,
                unregistered_cited_ids=(),
            )

        def resolve_coverage(self, instance_id: str, request: object) -> object:
            return {"tag": "playbill-coverage-resolve-v1", "items": []}

    single = _CountingClient(two_pages=False)
    obs1, _coord1 = observe_next_workspace_with_coverage(single, "inst_budget", tmp_path)
    assert single.raw_calls == 1
    assert single.typed_calls == []
    assert obs1 is not None

    multi = _CountingClient(two_pages=True)
    obs2, _coord2 = observe_next_workspace_with_coverage(multi, "inst_budget", tmp_path)
    assert multi.raw_calls == 1
    assert multi.typed_calls == ["src-a"]
    assert obs2 is not None


def test_enrich_orient_json_includes_floor_only_workspace_catalog(tmp_path: Path) -> None:
    """Astra R8 P2 #8: orient --json enrichment includes workspace_files from a floor-only
    .cruxible/floor/sources/LEDGER even when files.yaml is absent."""

    from cruxible_client.authoring.workspace import enrich_orient_payload_dict

    ledger = tmp_path / ".cruxible" / "floor" / "sources" / "LEDGER"
    ledger.parent.mkdir(parents=True)
    (tmp_path / "policy.md").write_text("# Policy\n", encoding="utf-8")
    ledger.write_text(
        "source_id\tclass\tlocator\ndoc.policy\tworkspace\tworkspace:default:policy.md\n",
        encoding="utf-8",
    )
    enriched = enrich_orient_payload_dict(tmp_path, {"kinds": [], "section": None})
    assert enriched.get("workspace_files") == {"total": 1, "paths": ["policy.md"]}


def test_cli_orient_json_populated_floor_stays_within_module_budget(
    stub_unix_socket: tuple[str, Path],
    tmp_path: Path,
) -> None:
    """Astra R9 P2 #3: orient --json in a workspace with a populated floor-only LEDGER
    stays within the 60-module startup budget and still emits workspace_files."""

    sock_path, _workdir = stub_unix_socket
    ledger = tmp_path / ".cruxible" / "floor" / "sources" / "LEDGER"
    ledger.parent.mkdir(parents=True)
    (tmp_path / "policy.md").write_text("# Policy\n", encoding="utf-8")
    ledger.write_text(
        "source_id\tclass\tlocator\ndoc.policy\tworkspace\tworkspace:default:policy.md\n",
        encoding="utf-8",
    )
    argv = [
        "--server-socket",
        sock_path,
        "--instance-id",
        "inst_budget",
        "orient",
        "--json",
    ]
    snippet = f"""
import io, json, sys
from contextlib import redirect_stdout
from cruxible_core.cli.main import cli
buf = io.StringIO()
with redirect_stdout(buf):
    cli.main({argv!r}, standalone_mode=False)
parsed = json.loads(buf.getvalue())
assert parsed.get("workspace_files") == {{"total": 1, "paths": ["policy.md"]}}, parsed
print(json.dumps(list(sys.modules)))
"""
    env = {k: v for k, v in os.environ.items() if k != "CRUXIBLE_NO_AUTOSTART"}
    completed = subprocess.run(
        [sys.executable, "-c", snippet],
        check=False,
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env=env,
    )
    assert completed.returncode == 0, completed.stderr
    _assert_clean_modules(
        json.loads(completed.stdout),
        cap=CLI_JSON_CRUXIBLE_MODULE_CAP,
        label="orient --json (populated floor)",
    )


def test_enrich_orient_json_legacy_floor_manifest_validates_against_orient_floor(
    tmp_path: Path,
) -> None:
    """Astra R9 P2 #4: legacy floor manifests without a generation stamp must still emit
    generations_behind=None so OrientFloor.model_validate succeeds."""

    from cruxible_client.authoring.workspace import enrich_orient_payload_dict
    from cruxible_client.contracts.orient import OrientFloor

    floor_dir = tmp_path / ".cruxible" / "floor"
    floor_dir.mkdir(parents=True)
    # Valid legacy manifest with a non-head coordinate.git_oid and no generation field.
    (floor_dir / "manifest.json").write_text(
        json.dumps({"coordinate": {"git_oid": "b" * 40}}),
        encoding="utf-8",
    )
    enriched = enrich_orient_payload_dict(
        tmp_path,
        {
            "instance": "inst_budget",
            "coordinate": {"git_oid": "a" * 40},
            "generation": 5,
            "kinds": [],
            "section": None,
        },
    )
    assert enriched.get("floor") == {"at": "b" * 40, "generations_behind": None}
    validated = OrientFloor.model_validate(enriched["floor"])
    assert validated.at == "b" * 40
    assert validated.generations_behind is None
