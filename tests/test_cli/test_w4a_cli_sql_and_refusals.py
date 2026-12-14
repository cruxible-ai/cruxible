"""Core 0.8 W4A-3 tests for exploratory `cruxible sql` and CLI refusal exit parity."""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar, Literal

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from cruxible_client import Cruxible, Subject, cite
from cruxible_client.transport.http import CruxibleClient
from cruxible_core.cli.main import cli
from cruxible_core.governance.keys import generate_client_principal_key
from cruxible_core.runtime.permissions import reset_permissions
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from cruxible_core.server.app import create_app
from cruxible_core.server.credentials import reset_runtime_credential_store
from cruxible_core.server.registry import get_registry, reset_registry


class Waiver(Subject):
    kind: ClassVar[str] = "waiver"
    status: Literal["active", "revoked"]
    priority: int


class Advisory(Subject):
    kind: ClassVar[str] = "advisory"
    severity: Literal["high", "medium", "low"]


def _transport(http: TestClient, *, principal_id: str | None = "operator") -> CruxibleClient:
    client = CruxibleClient(base_url="http://testserver", principal_id=principal_id)
    client._client._client = http  # type: ignore[attr-defined]  # noqa: SLF001
    return client


def _sdk(http: TestClient, instance_id: str, workspace: Path) -> Cruxible:
    workspace.mkdir(parents=True, exist_ok=True)
    return Cruxible._from_client(  # noqa: SLF001
        _transport(http),
        instance_id=instance_id,
        workspace=workspace,
        clock=lambda: datetime(2026, 12, 13, 12, tzinfo=UTC),
    )


@pytest.fixture
def live_world(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[TestClient, str, Path, Cruxible]]:
    """Fresh live FastAPI daemon + initialized solo-auto-accept instance + workspace."""
    state_root = tmp_path / "server-state"
    monkeypatch.setenv("CRUXIBLE_STATE_ROOT", str(state_root))
    monkeypatch.setenv("CRUXIBLE_CLI_CONTEXT_PATH", str(tmp_path / "cli-context.json"))
    monkeypatch.setenv("CRUXIBLE_NO_AUTOSTART", "1")
    monkeypatch.delenv("CRUXIBLE_SERVER_AUTH", raising=False)
    monkeypatch.delenv("CRUXIBLE_SERVER_TOKEN", raising=False)
    reset_permissions()
    reset_registry()
    reset_runtime_credential_store()
    get_playbill_manager().clear()

    registered = get_registry().create_governed_instance_with_id("inst_w4a_cli")
    instance_id = registered.record.instance_id
    managed = Path(registered.record.location)
    keys = tmp_path / "keys"
    owner = generate_client_principal_key(
        keys / "operator",
        principal_id="operator",
        kind="ordinary",
        forbidden_roots=(managed,),
    )

    with TestClient(create_app()) as http:
        inited = http.post(
            f"/api/v1/{instance_id}/init",
            json={
                "require_independent_approval": False,
                "principals": [owner.principal.model_dump(mode="json")],
            },
        )
        assert inited.status_code == 200, inited.text
        workspace = tmp_path / "ws"
        workspace.mkdir(parents=True, exist_ok=True)
        (workspace / "notes.md").write_text(
            "# Release Policy\n\nAll production releases require active review.\n",
            encoding="utf-8",
        )
        cx = _sdk(http, instance_id, workspace)
        yield http, instance_id, workspace, cx

    get_playbill_manager().clear()
    reset_runtime_credential_store()
    reset_registry()
    reset_permissions()


def _invoke_cli(
    http: TestClient,
    instance_id: str,
    monkeypatch: pytest.MonkeyPatch,
    *args: str,
    input_text: str | None = None,
) -> Any:
    transport = _transport(http)
    monkeypatch.setattr("cruxible_core.cli.commands._common._get_client", lambda: transport)
    return CliRunner().invoke(
        cli,
        [
            "--server-url",
            "http://testserver",
            "--instance-id",
            instance_id,
            "--principal-id",
            "operator",
            *args,
        ],
        input=input_text,
    )


def test_cli_sql_help_is_thin_and_does_not_load_playbill_or_heavy_contracts() -> None:
    snippet = """
import io, json, sys
from contextlib import redirect_stdout
from cruxible_core.cli.main import cli
with redirect_stdout(io.StringIO()):
    cli(["sql", "--help"], standalone_mode=False)
print(json.dumps({
    "read_commands": "cruxible_core.cli.commands.read_commands" in sys.modules,
    "playbill": "cruxible_core.cli.commands.playbill" in sys.modules,
    "block_detach": "cruxible_core.adapters.block_detach" in sys.modules,
    "contracts_root": "cruxible_client.contracts._root" in sys.modules,
    "authoring_models": "cruxible_client.contracts.authoring.models" in sys.modules,
    "transport_http": "cruxible_client.transport.http" in sys.modules,
}))
"""
    completed = subprocess.run(
        [sys.executable, "-c", snippet],
        check=True,
        capture_output=True,
        text=True,
    )
    state = json.loads(completed.stdout)
    assert state == {
        "read_commands": True,
        "playbill": False,
        "block_detach": False,
        "contracts_root": False,
        "authoring_models": False,
        "transport_http": False,
    }


def test_cli_sql_matches_sdk_parity_with_params_limit_at_file_stdin_and_text_output(
    live_world: tuple[TestClient, str, Path, Cruxible],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    http, instance_id, _ws, cx = live_world

    with cx.tx(because="Seed waiver schema and first waiver") as tx1:
        tx1.schema(Waiver, Advisory)
        tx1.put(Waiver(id="w-01", status="active", priority=1), cite=cite("notes.md:3"))
        tx1.put(Advisory(id="adv-01", severity="high"), cite=cite("notes.md:3"))
    assert tx1.receipt is not None and tx1.receipt.coordinate is not None
    coord_v1 = tx1.receipt.coordinate.git_oid

    with cx.tx(because="Add second waiver and revoke first") as tx2:
        tx2.update(Waiver, "w-01", status="revoked", cite=cite("notes.md:3"))
        tx2.put(Waiver(id="w-02", status="active", priority=2), cite=cite("notes.md:3"))
        tx2.put(Waiver(id="w-03", status="active", priority=3), cite=cite("notes.md:3"))

    # 1. Exact JSON parity with cx.sql(...) using repeatable --param
    query = (
        "SELECT subject_id, value FROM v_waiver "
        "WHERE predicate = ? AND value = ? ORDER BY subject_id"
    )
    sdk_res = cx.sql(query, params=["waiver.status", "active"]).model_dump(mode="json")
    cli_res = _invoke_cli(
        http,
        instance_id,
        monkeypatch,
        "sql",
        query,
        "--param",
        "waiver.status",
        "--param",
        "active",
        "--json",
    )
    assert cli_res.exit_code == 0, cli_res.output
    assert json.loads(cli_res.stdout) == sdk_res
    assert [row["subject_id"] for row in sdk_res["rows"]] == ["w-02", "w-03"]

    # 2. Typed scalar --param bindings (int, float, bool, null, quoted string, NaN stays string)
    typed_query = (
        "SELECT ? AS i, ? AS f, ? AS b, ? AS n, ? AS quoted_num, ? AS nan_text, "
        "typeof(? ) AS t_int, typeof(? ) AS t_str"
    )
    typed_res = _invoke_cli(
        http,
        instance_id,
        monkeypatch,
        "sql",
        typed_query,
        "--param",
        "42",
        "--param",
        "3.5",
        "--param",
        "true",
        "--param",
        "null",
        "--param",
        '"42"',
        "--param",
        "NaN",
        "--param",
        "42",
        "--param",
        '"42"',
        "--json",
    )
    assert typed_res.exit_code == 0, typed_res.output
    typed_payload = json.loads(typed_res.stdout)
    assert typed_payload["rows"] == [
        {
            "i": 42,
            "f": 3.5,
            "b": 1,
            "n": None,
            "quoted_num": "42",
            "nan_text": "NaN",
            "t_int": "integer",
            "t_str": "text",
        }
    ]

    # 3. --limit truncation matches SDK and renders human summary
    limit_query = "SELECT subject_id FROM subjects WHERE subject_kind = ? ORDER BY subject_id"
    sdk_limited = cx.sql(limit_query, params=["waiver"], limit=2).model_dump(mode="json")
    cli_limited = _invoke_cli(
        http,
        instance_id,
        monkeypatch,
        "sql",
        limit_query,
        "--param",
        "waiver",
        "--limit",
        "2",
        "--json",
    )
    assert cli_limited.exit_code == 0, cli_limited.output
    assert json.loads(cli_limited.stdout) == sdk_limited
    assert sdk_limited["truncated"] is True
    assert sdk_limited["row_count"] == 2

    cli_text = _invoke_cli(
        http,
        instance_id,
        monkeypatch,
        "sql",
        limit_query,
        "--param",
        "waiver",
        "--limit",
        "2",
    )
    assert cli_text.exit_code == 0, cli_text.output
    assert "subject_id" in cli_text.stdout
    assert "w-01" in cli_text.stdout and "w-02" in cli_text.stdout
    assert "2 rows at " in cli_text.stdout
    assert "(truncated; pass --limit N or narrow with WHERE)" in cli_text.stdout

    # 4. Historical --at read matches cx.sql(..., at=coord_v1)
    hist_query = "SELECT subject_id, value FROM v_waiver WHERE predicate = ? ORDER BY subject_id"
    sdk_hist = cx.sql(hist_query, params=["waiver.status"], at=coord_v1).model_dump(mode="json")
    cli_hist = _invoke_cli(
        http,
        instance_id,
        monkeypatch,
        "sql",
        hist_query,
        "--param",
        "waiver.status",
        "--at",
        coord_v1,
        "--timeout-ms",
        "1500",
        "--json",
    )
    assert cli_hist.exit_code == 0, cli_hist.output
    assert json.loads(cli_hist.stdout) == sdk_hist
    assert sdk_hist["coordinate"]["git_oid"] == coord_v1
    assert sdk_hist["rows"] == [{"subject_id": "w-01", "value": "active"}]

    # 5. --file and stdin (-) inputs both work cleanly
    sql_file = tmp_path / "inspect.sql"
    sql_file.write_text(
        "SELECT subject_id, value FROM v_waiver WHERE predicate = ? ORDER BY subject_id\n",
        encoding="utf-8",
    )
    from_file = _invoke_cli(
        http,
        instance_id,
        monkeypatch,
        "sql",
        "--file",
        str(sql_file),
        "--param",
        "waiver.status",
        "--json",
    )
    assert from_file.exit_code == 0, from_file.output
    assert len(json.loads(from_file.stdout)["rows"]) == 3

    from_stdin = _invoke_cli(
        http,
        instance_id,
        monkeypatch,
        "sql",
        "-",
        "--param",
        "advisory",
        "--json",
        input_text="SELECT subject_id FROM subjects WHERE subject_kind = ?",
    )
    assert from_stdin.exit_code == 0, from_stdin.output
    assert json.loads(from_stdin.stdout)["rows"] == [{"subject_id": "adv-01"}]

    # 6. Empty result set renders "(no rows)" cleanly in text mode
    empty_text = _invoke_cli(
        http,
        instance_id,
        monkeypatch,
        "sql",
        "SELECT subject_id FROM subjects WHERE subject_id = ?",
        "--param",
        "does-not-exist",
    )
    assert empty_text.exit_code == 0, empty_text.output
    assert "(no rows)" in empty_text.stdout
    assert "0 rows at " in empty_text.stdout


@pytest.fixture(scope="module")
def readonly_sql_world(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[TestClient, str]]:
    """Shared initialized instance for read-only SQL refusal checks."""
    tmp_path = tmp_path_factory.mktemp("w4a_sql_ro")
    state_root = tmp_path / "server-state"
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("CRUXIBLE_STATE_ROOT", str(state_root))
        mp.setenv("CRUXIBLE_CLI_CONTEXT_PATH", str(tmp_path / "cli-context.json"))
        mp.setenv("CRUXIBLE_NO_AUTOSTART", "1")
        mp.delenv("CRUXIBLE_SERVER_AUTH", raising=False)
        mp.delenv("CRUXIBLE_SERVER_TOKEN", raising=False)
        reset_permissions()
        reset_registry()
        reset_runtime_credential_store()
        get_playbill_manager().clear()

        registered = get_registry().create_governed_instance_with_id("inst_w4a_sql_ro")
        instance_id = registered.record.instance_id
        managed = Path(registered.record.location)
        owner = generate_client_principal_key(
            tmp_path / "keys" / "operator",
            principal_id="operator",
            kind="ordinary",
            forbidden_roots=(managed,),
        )
        with TestClient(create_app()) as http:
            inited = http.post(
                f"/api/v1/{instance_id}/init",
                json={
                    "require_independent_approval": False,
                    "principals": [owner.principal.model_dump(mode="json")],
                },
            )
            assert inited.status_code == 200, inited.text
            yield http, instance_id

        get_playbill_manager().clear()
        reset_runtime_credential_store()
        reset_registry()
        reset_permissions()


@pytest.mark.parametrize(
    ("args", "expected_code"),
    [
        # Syntax error
        (["SELECT FROM WHERE"], "cruxible.sql.invalid"),
        # Blocked write / DDL / PRAGMA statements
        (["DROP TABLE claims"], "cruxible.sql.disallowed"),
        (["CREATE TABLE evil(x INT)"], "cruxible.sql.disallowed"),
        (["DELETE FROM claims"], "cruxible.sql."),
        (["PRAGMA table_info(claims)"], "cruxible.sql.disallowed"),
        # Disallowed system / internal table & CTE spoofing
        (["SELECT * FROM sqlite_master"], "cruxible.sql.disallowed"),
        (
            ["WITH claims AS (SELECT * FROM _mvcc_captures) SELECT * FROM claims"],
            "cruxible.sql.disallowed",
        ),
        # Unknown historical coordinate
        (["SELECT 1", "--at", "0" * 40], "cruxible.read."),
        # Timeout refusal via bounded recursive CTE
        (
            [
                "WITH RECURSIVE spin(n) AS ("
                "SELECT 1 UNION ALL SELECT n + 1 FROM spin WHERE n < 50000000"
                ") SELECT COUNT(*) FROM spin",
                "--timeout-ms",
                "50",
            ],
            "cruxible.sql.timeout",
        ),
        # Oversized response refusal (pure allowlisted replace())
        (
            ["SELECT replace(?, 'a', ?) AS huge", "--param", "a" * 3000, "--param", "b" * 1000],
            "cruxible.sql.response_too_large",
        ),
        # Local validation refusals
        ([], "cruxible.sql.invalid"),
        (["   "], "cruxible.sql.invalid"),
        (["SELECT 1", "--limit", "0"], "cruxible.sql.invalid"),
        (["SELECT 1", "--limit", "99999"], "cruxible.sql.invalid"),
        (["SELECT 1", "--timeout-ms", "10"], "cruxible.sql.invalid"),
    ],
)
def test_cli_sql_refusals_exit_nonzero_with_actionable_text_and_json_diagnostics(
    readonly_sql_world: tuple[TestClient, str],
    monkeypatch: pytest.MonkeyPatch,
    args: list[str],
    expected_code: str,
) -> None:
    http, instance_id = readonly_sql_world

    # --json mode: nonzero exit, pure valid JSON on stdout, code + message + repair
    as_json = _invoke_cli(http, instance_id, monkeypatch, "sql", *args, "--json")
    assert as_json.exit_code != 0, as_json.output
    assert as_json.stderr == "", f"unexpected stderr under --json: {as_json.stderr!r}"
    payload = json.loads(as_json.stdout)
    assert payload["status"] == "refused"
    assert payload["refused"] is True
    assert payload["error_code"].startswith(expected_code), payload
    assert payload["message"]
    assert payload.get("repair"), payload
    assert payload["repair"] != "read_the_refusal_details_and_revise_the_named_artifact", payload

    # Plain text mode: nonzero exit and actionable diagnostics
    as_text = _invoke_cli(http, instance_id, monkeypatch, "sql", *args)
    assert as_text.exit_code != 0, as_text.output
    assert as_text.output.strip()
    if expected_code != "cruxible.sql.invalid" or args == ["SELECT FROM WHERE"]:
        assert expected_code in as_text.output, as_text.output
