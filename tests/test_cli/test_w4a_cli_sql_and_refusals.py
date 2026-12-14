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


# ---------------------------------------------------------------------------
# Part B: CLI nonzero exit & actionable refusal diagnostics + migrate --dry-run
# ---------------------------------------------------------------------------


def _edit_yaml(path: Path, mutate: Any) -> None:
    import yaml

    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    mutate(data)
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


def test_vocabulary_apply_and_plan_exit_nonzero_with_diagnostics_on_refusal(
    live_world: tuple[TestClient, str, Path, Cruxible],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    http, instance_id, workspace, cx = live_world
    monkeypatch.chdir(workspace)

    with cx.tx(because="Seed waiver schema and live waiver") as tx:
        tx.schema(Waiver)
        tx.put(Waiver(id="w-1", status="active", priority=1), cite=cite("notes.md:3"))

    cx.vocabulary.export()
    vocab_file = workspace / ".cruxible" / "vocabulary.yaml"

    # 1. Clean plan and apply succeed with exit 0
    _edit_yaml(
        vocab_file,
        lambda data: data["kinds"]["waiver"]["fields"]["priority"].update(
            description="Priority rank for waiver triage."
        ),
    )
    ok_plan = _invoke_cli(http, instance_id, monkeypatch, "vocabulary", "plan", "--json")
    assert ok_plan.exit_code == 0, ok_plan.output
    assert json.loads(ok_plan.stdout)["preflight"]["verdict"] == "passed"

    ok_apply = _invoke_cli(http, instance_id, monkeypatch, "vocabulary", "apply", "--json")
    assert ok_apply.exit_code == 0, ok_apply.output
    assert json.loads(ok_apply.stdout)["status"] == "landed"

    # 2. Moved definition since export -> VocabularyApplyResult(status="refused") exits 1
    cx.refresh()
    cx.vocabulary.export(force=True)
    # Advance waiver.status on the server so the exported baseline for waiver.status is stale
    from cruxible_client.contracts.authoring.inputs import ClaimTypeSuccessionInput
    from cruxible_client.contracts.claim_types import ClaimType, claim_type_digest

    current_ct = ClaimType.model_validate(
        cx.get("ClaimType:waiver.status", detail="proof").value["envelope"]
    )
    updated_ct = current_ct.model_copy(
        update={
            "description": "Updated directly on the server.",
            "lifecycle": current_ct.lifecycle.model_copy(
                update={"predecessor_digest": claim_type_digest(current_ct).tagged}
            ),
        }
    )
    with cx.tx(because="Advance waiver.status concurrently") as concurrent_tx:
        concurrent_tx.add_definitions(
            ClaimTypeSuccessionInput(
                kind="claim_type_succession",
                successor=updated_ct,
                carry_all=True,
            )
        )

    _edit_yaml(
        vocab_file,
        lambda data: data["kinds"]["waiver"]["fields"]["status"].update(
            description="Conflicting local edit on stale export."
        ),
    )

    refused_apply_text = _invoke_cli(http, instance_id, monkeypatch, "vocabulary", "apply")
    assert refused_apply_text.exit_code == 1, refused_apply_text.output
    assert "Refused: nothing was submitted." in refused_apply_text.output
    assert "ClaimType:waiver.status" in refused_apply_text.output
    assert "Next:" in refused_apply_text.output

    refused_apply_json = _invoke_cli(
        http, instance_id, monkeypatch, "vocabulary", "apply", "--json"
    )
    assert refused_apply_json.exit_code == 1, refused_apply_json.output
    apply_payload = json.loads(refused_apply_json.stdout)
    assert apply_payload["status"] == "refused"
    assert "ClaimType:waiver.status" in apply_payload["moved"]
    assert apply_payload["frontier"]["diagnostics"]
    assert apply_payload["next"]

    refused_plan_json = _invoke_cli(http, instance_id, monkeypatch, "vocabulary", "plan", "--json")
    assert refused_plan_json.exit_code == 1, refused_plan_json.output
    plan_payload = json.loads(refused_plan_json.stdout)
    assert plan_payload["preflight"]["verdict"] == "refused"
    assert plan_payload["preflight"]["frontier"]["diagnostics"]

    refused_plan_text = _invoke_cli(http, instance_id, monkeypatch, "vocabulary", "plan")
    assert refused_plan_text.exit_code == 1, refused_plan_text.output
    assert "Preflight: refused" in refused_plan_text.output

    # 3a. Narrowing enum in vocabulary.yaml without disposing live Claims refuses nonzero
    cx.refresh()
    cx.vocabulary.export(force=True)
    _edit_yaml(
        vocab_file,
        lambda data: data["kinds"]["waiver"]["fields"]["status"].update(enum=["revoked"]),
    )
    narrow_apply_json = _invoke_cli(http, instance_id, monkeypatch, "vocabulary", "apply", "--json")
    assert narrow_apply_json.exit_code == 1, narrow_apply_json.output
    narrow_payload = json.loads(narrow_apply_json.stdout)
    assert narrow_payload["status"] == "refused"
    assert narrow_payload.get("frontier", {}).get("diagnostics") or narrow_payload.get("error_code")

    narrow_apply_text = _invoke_cli(http, instance_id, monkeypatch, "vocabulary", "apply")
    assert narrow_apply_text.exit_code == 1, narrow_apply_text.output
    assert "cruxible.vocabulary.mapping_required" in narrow_apply_text.output
    assert "active" in narrow_apply_text.output

    # 3b. Malformed vocabulary file (VocabularyFileError) returns clean JSON refusal + exit 1
    _edit_yaml(
        vocab_file,
        lambda data: data["kinds"]["waiver"]["fields"]["status"].update(value="enum[revoked]"),
    )
    bad_apply_json = _invoke_cli(http, instance_id, monkeypatch, "vocabulary", "apply", "--json")
    assert bad_apply_json.exit_code == 1, bad_apply_json.output
    bad_payload = json.loads(bad_apply_json.stdout)
    assert bad_payload["status"] == "refused"
    assert bad_payload["refused"] is True
    assert bad_payload["error_code"]
    assert "enum" in bad_payload["message"]
    assert bad_payload.get("repair")

    bad_apply_text = _invoke_cli(http, instance_id, monkeypatch, "vocabulary", "apply")
    assert bad_apply_text.exit_code == 1, bad_apply_text.output
    assert "enum" in bad_apply_text.output


def test_claim_type_retire_exits_nonzero_on_refusal_and_succeeds_when_valid(
    live_world: tuple[TestClient, str, Path, Cruxible],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    http, instance_id, _ws, cx = live_world

    with cx.tx(because="Seed waiver schema and live waiver") as tx:
        tx.schema(Waiver)
        tx.put(Waiver(id="w-1", status="active", priority=1), cite=cite("notes.md:3"))

    # 1. Nonexistent ClaimType refuses nonzero in both text and --json
    missing_text = _invoke_cli(
        http,
        instance_id,
        monkeypatch,
        "claim-type",
        "retire",
        "waiver.nonexistent",
        "--because",
        "Remove typo field.",
    )
    assert missing_text.exit_code == 1, missing_text.output
    assert "cruxible.get.ref_not_found" in missing_text.output

    missing_json = _invoke_cli(
        http,
        instance_id,
        monkeypatch,
        "claim-type",
        "retire",
        "waiver.nonexistent",
        "--because",
        "Remove typo field.",
        "--json",
    )
    assert missing_json.exit_code == 1, missing_json.output
    missing_payload = json.loads(missing_json.stdout)
    assert missing_payload["status"] == "refused"
    assert missing_payload["refused"] is True
    assert missing_payload["error_code"] == "cruxible.get.ref_not_found"
    assert missing_payload.get("repair")

    # 2. Valid dry-run exits 0 and writes nothing
    transport = _transport(http)
    before_head = transport.head(instance_id).coordinate.git_oid
    dry_ok_text = _invoke_cli(
        http,
        instance_id,
        monkeypatch,
        "claim-type",
        "retire",
        "waiver.priority",
        "--because",
        "Preview retiring priority.",
        "--dry-run",
    )
    assert dry_ok_text.exit_code == 0, dry_ok_text.output
    assert "would pass" in dry_ok_text.stdout
    assert transport.head(instance_id).coordinate.git_oid == before_head

    dry_ok_json = _invoke_cli(
        http,
        instance_id,
        monkeypatch,
        "claim-type",
        "retire",
        "waiver.priority",
        "--because",
        "Preview retiring priority.",
        "--dry-run",
        "--json",
    )
    assert dry_ok_json.exit_code == 0, dry_ok_json.output
    assert json.loads(dry_ok_json.stdout)["status"] == "would_accept"
    assert transport.head(instance_id).coordinate.git_oid == before_head

    # 3. Live retire succeeds (exit 0)
    live_ok = _invoke_cli(
        http,
        instance_id,
        monkeypatch,
        "claim-type",
        "retire",
        "waiver.priority",
        "--because",
        "Priority is no longer tracked.",
        "--json",
    )
    assert live_ok.exit_code == 0, live_ok.output
    assert json.loads(live_ok.stdout)["status"] == "accepted"
    assert transport.head(instance_id).coordinate.git_oid != before_head

    # 4. Retiring an already-retired ClaimType refuses nonzero across --dry-run, live, text, --json
    for extra_flags in ([], ["--json"], ["--dry-run"], ["--dry-run", "--json"]):
        again = _invoke_cli(
            http,
            instance_id,
            monkeypatch,
            "claim-type",
            "retire",
            "waiver.priority",
            "--because",
            "Retire again.",
            *extra_flags,
        )
        assert again.exit_code == 1, (extra_flags, again.output)
        if "--json" in extra_flags:
            payload = json.loads(again.stdout)
            assert payload["status"] in ("refused", "would_refuse")
            assert payload.get("frontier") or payload.get("refusal") or payload.get("error_code")
        else:
            assert "refuse" in again.output.lower()
            assert "cruxible." in again.output


def test_claim_type_migrate_dry_run_writes_nothing_and_refusals_exit_nonzero(
    live_world: tuple[TestClient, str, Path, Cruxible],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from cruxible_client.contracts.claim_types import ClaimType, claim_type_digest
    from cruxible_client.contracts.shapes import EnumType

    http, instance_id, _ws, cx = live_world

    with cx.tx(because="Seed waiver schema and active waiver") as tx:
        tx.schema(Waiver)
        tx.put(Waiver(id="w-1", status="active", priority=1), cite=cite("notes.md:3"))

    status_ct = ClaimType.model_validate(
        cx.get("ClaimType:waiver.status", detail="proof").value["envelope"]
    )
    pred_digest = claim_type_digest(status_ct).tagged

    # Widening enum successor: valid preflight (0 writes, 0 proposals)
    widened = status_ct.model_copy(
        update={
            "description": "Waiver lifecycle state (widened).",
            "value": EnumType(members=("active", "expired", "revoked")),
            "lifecycle": status_ct.lifecycle.model_copy(update={"predecessor_digest": pred_digest}),
        }
    )
    valid_req_path = tmp_path / "migrate_valid.json"
    valid_req_path.write_text(
        json.dumps(
            {
                "tag": "playbill-claim-type-migration-request-v3",
                "mode": "submit",
                "successor": widened.model_dump(mode="json"),
            }
        ),
        encoding="utf-8",
    )

    transport = _transport(http)
    before_head = transport.head(instance_id).coordinate.git_oid
    before_proposals = len(transport.list_proposals(instance_id).entries)

    # 1. --dry-run overrides mode="submit" to preflight with ZERO writes and ZERO proposals
    dry_text = _invoke_cli(
        http, instance_id, monkeypatch, "claim-type", "migrate", str(valid_req_path), "--dry-run"
    )
    assert dry_text.exit_code == 0, dry_text.output
    assert "ClaimType migration preflight" in dry_text.stdout
    assert "Blast radius: 1 dependent(s)" in dry_text.stdout
    assert transport.head(instance_id).coordinate.git_oid == before_head
    assert len(transport.list_proposals(instance_id).entries) == before_proposals

    dry_json = _invoke_cli(
        http,
        instance_id,
        monkeypatch,
        "claim-type",
        "migrate",
        str(valid_req_path),
        "--dry-run",
        "--json",
    )
    assert dry_json.exit_code == 0, dry_json.output
    dry_payload = json.loads(dry_json.stdout)
    assert dry_payload["tag"] == "playbill-claim-type-migration-preflight-v1"
    assert len(dry_payload["dependents"]) == 1
    assert transport.head(instance_id).coordinate.git_oid == before_head
    assert len(transport.list_proposals(instance_id).entries) == before_proposals

    # Also works when request file omits "mode" under --dry-run
    no_mode_path = tmp_path / "migrate_no_mode.json"
    no_mode_path.write_text(
        json.dumps(
            {
                "tag": "playbill-claim-type-migration-request-v3",
                "successor": widened.model_dump(mode="json"),
            }
        ),
        encoding="utf-8",
    )
    dry_no_mode = _invoke_cli(
        http,
        instance_id,
        monkeypatch,
        "claim-type",
        "migrate",
        str(no_mode_path),
        "--dry-run",
        "--json",
    )
    assert dry_no_mode.exit_code == 0, dry_no_mode.output
    assert json.loads(dry_no_mode.stdout)["tag"] == "playbill-claim-type-migration-preflight-v1"
    assert len(transport.list_proposals(instance_id).entries) == before_proposals

    # 2. Live submit without required dependent disposition refuses nonzero in text and --json
    refused_live_text = _invoke_cli(
        http, instance_id, monkeypatch, "claim-type", "migrate", str(valid_req_path)
    )
    assert refused_live_text.exit_code == 1, refused_live_text.output
    assert "cruxible.claim_type.migration_dependent_set_mismatch" in refused_live_text.output

    refused_live_json = _invoke_cli(
        http, instance_id, monkeypatch, "claim-type", "migrate", str(valid_req_path), "--json"
    )
    assert refused_live_json.exit_code == 1, refused_live_json.output
    live_err = json.loads(refused_live_json.stdout)
    assert live_err["status"] == "refused"
    assert live_err["refused"] is True
    assert live_err["error_code"] == "cruxible.claim_type.migration_dependent_set_mismatch"
    assert live_err.get("repair")

    # 3. Narrowing enum that drops live value 'active' refuses in BOTH --dry-run and live
    narrowed = status_ct.model_copy(
        update={
            "value": EnumType(members=("revoked",)),
            "lifecycle": status_ct.lifecycle.model_copy(update={"predecessor_digest": pred_digest}),
        }
    )
    narrow_path = tmp_path / "migrate_narrow.json"
    narrow_path.write_text(
        json.dumps(
            {
                "tag": "playbill-claim-type-migration-request-v3",
                "mode": "submit",
                "successor": narrowed.model_dump(mode="json"),
            }
        ),
        encoding="utf-8",
    )
    for extra in (["--dry-run"], ["--dry-run", "--json"], [], ["--json"]):
        bad = _invoke_cli(
            http, instance_id, monkeypatch, "claim-type", "migrate", str(narrow_path), *extra
        )
        assert bad.exit_code == 1, (extra, bad.output)
        if "--json" in extra:
            err_payload = json.loads(bad.stdout)
            assert err_payload["status"] == "refused"
            assert err_payload["refused"] is True
            assert err_payload["error_code"].startswith("cruxible.claim_type.migration_")
            assert err_payload.get("repair")
        else:
            assert "cruxible.claim_type.migration_" in bad.output
    assert transport.head(instance_id).coordinate.git_oid == before_head
    assert len(transport.list_proposals(instance_id).entries) == before_proposals

    # 4. Invalid migration request payload returns clean JSON refusal under --json
    invalid_path = tmp_path / "bad_migrate.json"
    invalid_path.write_text(json.dumps({"not": "a migration"}), encoding="utf-8")
    bad_req_json = _invoke_cli(
        http, instance_id, monkeypatch, "claim-type", "migrate", str(invalid_path), "--json"
    )
    assert bad_req_json.exit_code == 1, bad_req_json.output
    bad_req_payload = json.loads(bad_req_json.stdout)
    assert bad_req_payload["status"] == "refused"
    assert bad_req_payload["refused"] is True
    assert bad_req_payload["error_code"] == "cruxible.claim_type.migration_invalid"
    assert bad_req_payload.get("errors")
    assert bad_req_payload.get("repair")

    # 5. Live submit WITH explicit dependent disposition succeeds (exit 0)
    dep_identity = dry_payload["dependents"][0]["identity"]
    complete_path = tmp_path / "migrate_complete.json"
    complete_path.write_text(
        json.dumps(
            {
                "tag": "playbill-claim-type-migration-request-v3",
                "mode": "submit",
                "successor": widened.model_dump(mode="json"),
                "dependents": [
                    {
                        "identity": dep_identity,
                        "disposition": "successor",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    applied = _invoke_cli(
        http, instance_id, monkeypatch, "claim-type", "migrate", str(complete_path), "--json"
    )
    assert applied.exit_code == 0, applied.output
    applied_payload = json.loads(applied.stdout)
    assert applied_payload["tag"] == "playbill-claim-type-migration-result-v3"
    assert applied_payload["proposal"]["outcome"]["status"] == "landed"
    assert transport.head(instance_id).coordinate.git_oid != before_head


def test_audited_cli_handlers_exit_nonzero_on_refused_and_blocked_outcomes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Broad CLI refusal audit: every audited handler exits 1 on refusal/blocked, 0 on previews."""
    from cruxible_client import contracts
    from cruxible_client.contracts.provider_installation import (
        ProviderBuildResolutionV1,
        ProviderInstallResult,
        ProviderMoveResult,
        ProviderRetireResult,
    )
    from cruxible_client.contracts.types import PrincipalRecord
    from cruxible_core.cli.commands import playbill as playbill_cmd

    coord = contracts.AcceptedCoordinate(
        git_oid="a" * 40,
        semantic_root="sha256:" + "1" * 64,
        generation_root="sha256:" + "2" * 64,
        compiler_digest="sha256:" + "3" * 64,
    )
    prop_id = "sha256:" + "9" * 64
    build_ref = "demo/" + "a" * 64
    refused_inspection = contracts.ProposalInspection(
        status="admitted",
        proposal={
            "admission": {"proposal_id": prop_id, "actor_id": "operator"},
            "evaluation": {
                "verdict": "refused",
                "diagnostics": [
                    {
                        "code": "cruxible.law.test_refused",
                        "message": "violated governance rule",
                    }
                ],
            },
        },
        accepted_coordinate=coord,
    )
    preview_blocked_inspection = contracts.ProposalInspection(
        status="would_block",
        proposal={
            "admission": {},
            "evaluation": {
                "verdict": "refused",
                "diagnostics": [
                    {
                        "code": "cruxible.law.test_refused",
                        "message": "would refuse on commit",
                    }
                ],
            },
        },
        accepted_coordinate=coord,
    )

    class _StubClient:
        def propose_document(self, *_a: Any, dry_run: bool | None = None, **_kw: Any) -> Any:
            return preview_blocked_inspection if dry_run else refused_inspection

        def resolve_proposal_selector(self, _inst: str, selector: str) -> Any:
            return contracts.ProposalSelectorResult(selector=selector, proposal_id=prop_id)

        def readmit_proposal(self, *_a: Any, dry_run: bool | None = None, **_kw: Any) -> Any:
            return contracts.ProposalReadmitResult(
                tag="playbill-proposal-readmit-result-v1",
                status="readmitted",
                source_proposal_id=prop_id,
                operation_digest="sha256:" + "4" * 64,
                proposal=preview_blocked_inspection if dry_run else refused_inspection,
            )

        def propose_file_bundle(self, *_a: Any, **_kw: Any) -> Any:
            return refused_inspection

        def propose_principal_change(self, *_a: Any, **_kw: Any) -> Any:
            return refused_inspection

        def propose_daemon_key_rotation(self, *_a: Any, **_kw: Any) -> Any:
            return refused_inspection

        def list_principals(self, *_a: Any, **_kw: Any) -> list[PrincipalRecord]:
            return [
                PrincipalRecord(
                    principal_id="alice",
                    algorithm="ed25519-v1",
                    public_key="0" * 64,
                    kind="ordinary",
                    status="active",
                )
            ]

        def head(self, *_a: Any, **_kw: Any) -> Any:
            return contracts.Head(instance="inst_test", coordinate=coord, generation=1)

        def whoami(self, *_a: Any, **_kw: Any) -> Any:
            return contracts.WhoAmI(
                actor_id="operator",
                authenticated=False,
                permission_mode="admin",
                principal_status="active",
            )

        def propose_compiler_upgrade(self, *_a: Any, **_kw: Any) -> Any:
            return refused_inspection

        def install_provider(self, *_a: Any, **_kw: Any) -> Any:
            return ProviderInstallResult(
                installation_id="inst-1",
                provider_id="demo",
                status="blocked",
                installed=False,
                registered=False,
                detail="install blocked by policy",
            )

        def retire_provider(self, *_a: Any, **_kw: Any) -> Any:
            req = _a[1]
            return ProviderRetireResult(
                build=build_ref,
                status="would_block" if req.dry_run else "blocked",
                pinned_by=("Line:demo",),
                detail="build is pinned",
                coordinate=coord,
            )

        def move_provider(self, *_a: Any, **_kw: Any) -> Any:
            req = _a[1]
            return ProviderMoveResult(
                provider="demo",
                to=ProviderBuildResolutionV1(
                    requested="newest",
                    rule="most_recently_registered",
                    resolved=build_ref,
                    artifact_digest="sha256:" + "6" * 64,
                    coordinate=coord,
                ),
                status="would_block" if req.dry_run else "blocked",
                detail="move blocked by capability mismatch",
                coordinate=coord,
            )

        def migrate_claim_type(self, *_a: Any, **_kw: Any) -> Any:
            return contracts.ClaimTypeMigrationResult(
                operation_digest="sha256:" + "5" * 64,
                dependents=[],
                proposal=refused_inspection,
                semantic_delta=[],
            )

    stub = _StubClient()
    monkeypatch.setattr("cruxible_core.cli.commands._common._get_client", lambda: stub)
    monkeypatch.setattr(playbill_cmd, "require_authoring_compatibility", lambda _c: None)
    monkeypatch.setattr(playbill_cmd, "principal_records", lambda _c, _i: stub.list_principals())

    base = ["--server-url", "http://testserver", "--instance-id", "inst_test"]
    runner = CliRunner()

    # 1. document propose: refused commit exits 1 (text & json); would_block preview exits 0
    tmpl = runner.invoke(cli, ["document", "propose", "--template"])
    assert tmpl.exit_code == 0, tmpl.output
    doc_env = tmp_path / "doc.json"
    doc_env.write_text(tmpl.stdout, encoding="utf-8")
    for flag in ([], ["--json"]):
        res = runner.invoke(
            cli,
            [
                *base,
                "document",
                "propose",
                "--envelope",
                str(doc_env),
                "--name",
                "d1",
                "--commit",
                *flag,
            ],
        )
        assert res.exit_code == 1, (flag, res.output)
        if flag:
            assert json.loads(res.stdout)["proposal"]["evaluation"]["verdict"] == "refused"
    doc_preview = runner.invoke(
        cli,
        [
            *base,
            "document",
            "propose",
            "--envelope",
            str(doc_env),
            "--name",
            "d1",
            "--dry-run",
            "--json",
        ],
    )
    assert doc_preview.exit_code == 0, doc_preview.output

    # 2. proposal readmit: refused commit exits 1 (text & json); would_block preview exits 0
    for flag in ([], ["--json"]):
        res = runner.invoke(cli, [*base, "proposal", "readmit", prop_id, "--commit", *flag])
        assert res.exit_code == 1, (flag, res.output)
        if flag:
            assert json.loads(res.stdout)["verdict"] == "refused"
        else:
            assert "cruxible.law.test_refused" in res.output
    readmit_preview = runner.invoke(
        cli, [*base, "proposal", "readmit", prop_id, "--dry-run", "--json"]
    )
    assert readmit_preview.exit_code == 0, readmit_preview.output

    # 3. principal revoke & daemon rotate: refused commit exits 1 (text & json)
    for cmd_args in (
        ["principal", "revoke", "alice", "--name", "rev-alice", "--commit"],
        ["principal", "rotate", "daemon", "--name", "rot-daemon", "--commit"],
    ):
        for flag in ([], ["--json"]):
            res = runner.invoke(cli, [*base, *cmd_args, *flag])
            assert res.exit_code == 1, (cmd_args, flag, res.output)
            if flag:
                assert json.loads(res.stdout)["proposal"]["evaluation"]["verdict"] == "refused"

    # 4. compiler upgrade: refused upgrade exits 1 (text & json)
    for flag in ([], ["--json"]):
        res = runner.invoke(
            cli, [*base, "compiler", "upgrade", "--name", "upg", "--no-accept", "--commit", *flag]
        )
        assert res.exit_code == 1, (flag, res.output)
        if flag:
            assert json.loads(res.stdout)["outcome"]["reason"] == "refused"

    # 5. provider install, retire, move: blocked commit exits 1; would_block preview exits 0
    for flag in ([], ["--json"]):
        inst_res = runner.invoke(
            cli, [*base, "provider", "install", "demo==1.0", "--commit", *flag]
        )
        assert inst_res.exit_code == 1, (flag, inst_res.output)
        if flag:
            assert json.loads(inst_res.stdout)["status"] == "blocked"

        ret_res = runner.invoke(cli, [*base, "provider", "retire", build_ref, "--commit", *flag])
        assert ret_res.exit_code == 1, (flag, ret_res.output)
        if flag:
            assert json.loads(ret_res.stdout)["status"] == "blocked"

        mov_res = runner.invoke(
            cli, [*base, "provider", "move", "demo", "--to", "newest", "--commit", *flag]
        )
        assert mov_res.exit_code == 1, (flag, mov_res.output)
        if flag:
            assert json.loads(mov_res.stdout)["status"] == "blocked"

    assert (
        runner.invoke(
            cli, [*base, "provider", "retire", build_ref, "--dry-run", "--json"]
        ).exit_code
        == 0
    )
    assert (
        runner.invoke(
            cli, [*base, "provider", "move", "demo", "--to", "newest", "--dry-run", "--json"]
        ).exit_code
        == 0
    )

    # 6. files propose: refused commit exits 1 (text & json); would_block preview exits 0
    from cruxible_client.contracts.file_catalog import (
        FileCatalog,
        FileCatalogEntry,
        compile_file_catalog,
    )

    files_ws = tmp_path / "files_ws"
    files_ws.mkdir()
    (files_ws / "readme.md").write_text("# Readme\n", encoding="utf-8")
    bundle = compile_file_catalog(
        FileCatalog(
            catalog_kind="portable",
            entries=(
                FileCatalogEntry(
                    name="readme",
                    locator="readme.md",
                    document_id="readme",
                    document_kind="guide",
                    title="Readme",
                    media_type="text/markdown",
                    governance_scope=("project:test",),
                ),
            ),
        ),
        repository_root=files_ws,
        root_aliases={},
        accepted_base=coord,
        accepted_documents={},
    )
    bundle_path = tmp_path / "bundle.json"
    bundle_path.write_text(bundle.model_dump_json(), encoding="utf-8")
    for flag in ([], ["--json"]):
        fp_res = runner.invoke(
            cli,
            [
                *base,
                "files",
                "propose",
                "--bundle",
                str(bundle_path),
                "--file",
                "readme",
                "--name",
                "prop-readme",
                "--commit",
                *flag,
            ],
        )
        assert fp_res.exit_code == 1, (flag, fp_res.output)
        if flag:
            assert json.loads(fp_res.stdout)["proposal"]["evaluation"]["verdict"] == "refused"
        else:
            assert "cruxible.law.test_refused" in fp_res.output

    # 7. principal add (Ed25519) & principal recover: refused commit exits 1 (text & json)
    for flag in ([], ["--json"]):
        add_dir = tmp_path / f"bob-key-{len(flag)}"
        add_res = runner.invoke(
            cli,
            [
                *base,
                "principal",
                "add",
                "bob",
                "--key-dir",
                str(add_dir),
                "--name",
                "add-bob",
                "--commit",
                *flag,
            ],
        )
        assert add_res.exit_code == 1, (flag, add_res.output)
        if flag:
            assert json.loads(add_res.stdout)["status"] == "refused"

        rec_dir = tmp_path / f"alice-rec-{len(flag)}"
        rec_res = runner.invoke(
            cli,
            [
                *base,
                "principal",
                "recover",
                "alice",
                "--key-dir",
                str(rec_dir),
                "--name",
                "rec-alice",
                "--commit",
                *flag,
            ],
        )
        assert rec_res.exit_code == 1, (flag, rec_res.output)
        if flag:
            assert json.loads(rec_res.stdout)["proposal"]["evaluation"]["verdict"] == "refused"

    # 8. provider publish: blocked commit exits 1 (text & json); would_block preview exits 0
    from types import SimpleNamespace

    pub_file = tmp_path / "prov.py"
    pub_file.write_text("# provider\n", encoding="utf-8")

    def _stub_publish(*_a: Any, dry_run: bool | None = None, **_kw: Any) -> Any:
        install = ProviderInstallResult(
            installation_id="inst-pub",
            provider_id="demo",
            status="would_install" if dry_run else "blocked",
            installed=False,
            registered=False,
            preview_scope="validation_only" if dry_run else None,
            not_run=("registration",) if dry_run else (),
            coordinate=coord if dry_run else None,
            detail="publish blocked by policy",
        )
        return SimpleNamespace(
            install=install,
            as_json=lambda: {"install": install.model_dump(mode="json")},
            lines=lambda: [f"provider: {install.status}", f"detail: {install.detail}"],
        )

    monkeypatch.setattr("cruxible_core.cli.provider_publish.publish_provider_file", _stub_publish)
    for flag in ([], ["--json"]):
        pub_res = runner.invoke(
            cli, [*base, "provider", "publish", str(pub_file), "--commit", *flag]
        )
        assert pub_res.exit_code == 1, (flag, pub_res.output)
        if flag:
            assert json.loads(pub_res.stdout)["install"]["status"] == "blocked"
    pub_preview = runner.invoke(
        cli, [*base, "provider", "publish", str(pub_file), "--dry-run", "--json"]
    )
    assert pub_preview.exit_code == 0, pub_preview.output

    # 9. claim-type migrate returning a refused ProposalInspection exits 1 (text & json)
    mig_file = tmp_path / "refused_mig.json"
    mig_file.write_text(
        json.dumps(
            {
                "tag": "playbill-claim-type-migration-request-v3",
                "mode": "submit",
                "successor": {
                    "predicate": "waiver.status",
                    "description": "Status",
                    "allowed_subject_kinds": ["waiver"],
                    "cardinality": "one",
                    "value": {"kind": "string"},
                },
            }
        ),
        encoding="utf-8",
    )
    for flag in ([], ["--json"]):
        mig_res = runner.invoke(cli, [*base, "claim-type", "migrate", str(mig_file), *flag])
        assert mig_res.exit_code == 1, (flag, mig_res.output)
        if flag:
            assert (
                json.loads(mig_res.stdout)["proposal"]["proposal"]["evaluation"]["verdict"]
                == "refused"
            )
        else:
            assert "cruxible.law.test_refused" in mig_res.output
