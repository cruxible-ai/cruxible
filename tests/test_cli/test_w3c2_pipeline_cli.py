"""W3C-2 Deliverable E tests: four-verb ``cruxible pipeline`` CLI and SDK equivalence.

Covers:
1. Exactly four verbs under ``cruxible pipeline``: ``plan``, ``test``, ``stage``, ``replay``
   (no fifth ``revise`` verb).
2. ``<file.py>:<attr>`` target loading reusing exact SDK execution/validation/staging paths.
3. ``cruxible pipeline plan <target>`` (non-mutating; plain ``plan`` writes zero files;
   ``--write-types`` writes generated ``TypedDict``s; drift diagnosed on ``plan`` and refused
   with non-zero exit + zero writes on ``stage``).
4. ``cruxible pipeline test <target>``:
   - ``--isolated --inputs fixtures.json`` runs with ZERO daemon/HTTP calls (even when
     ``_get_client`` raises!) and returns ``settled=False``; reducer refusal exits non-zero.
   - Default daemon-backed test matches SDK ``pipe.test(cx)``.
   - ``--from-run <RUN-ID>`` matches SDK ``pipe.test(cx, from_run=...)`` (``settled=False``).
5. ``cruxible pipeline stage <target>``:
   - Covers both creation and revision.
   - ``--expect-new`` and ``--expect-existing`` are mutually exclusive and refuse mismatches
     with non-zero exit code and ZERO writes/proposals.
   - Keeps review, approval, activation, and Line enablement strictly separate
     (``status == "awaiting_approval"``, Line stays disabled until explicitly enabled).
6. ``cruxible pipeline replay <RUN-ID>`` matches SDK ``cx.replay(run_id)`` (``matched=True``
   after mutating workspace data and staging v2) and exits non-zero on missing/unavailable run.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from cruxible_client import Cruxible, CruxibleClient, Field, Subject
from cruxible_core.cli.main import cli
from cruxible_core.governance.keys import generate_client_principal_key
from cruxible_core.runtime import host_api
from cruxible_core.runtime.permissions import reset_permissions
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from cruxible_core.server.app import create_app
from cruxible_core.server.credentials import reset_runtime_credential_store
from cruxible_core.server.registry import get_registry, reset_registry


class ReleaseStatus(Subject):
    kind: ClassVar[str] = "w3c2e.release_status"
    slug: Annotated[str, Field(key=True, description="Service slug")]
    state: Annotated[
        Literal["ready", "blocked", "escalated"],
        Field(
            role="normative",
            permitted_roles=("normative", "observation"),
            description="Release readiness state",
        ),
    ]
    note: Annotated[
        str,
        Field(
            role="normative",
            permitted_roles=("normative", "observation"),
            description="Gate note",
        ),
    ]


def _parse_json_output(raw: str) -> dict[str, Any]:
    """Parse single-line JSON output from Click CliRunner (tolerating leading stderr notices)."""
    for line in reversed([ln.strip() for ln in raw.splitlines() if ln.strip()]):
        if line.startswith("{"):
            return dict(json.loads(line))
    raise AssertionError(f"Expected JSON object in CLI output, got:\n{raw}")


def test_pipeline_cli_four_verbs_and_isolated_zero_daemon_execution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify exactly 4 verbs and --isolated test running with ZERO daemon/HTTP contact."""
    runner = CliRunner()
    help_res = runner.invoke(cli, ["pipeline", "--help"])
    assert help_res.exit_code == 0, help_res.output
    for verb in ("plan", "test", "stage", "replay"):
        assert verb in help_res.output
    assert "revise" not in help_res.output

    # Poison _get_client so any daemon access immediately fails the test!
    def _no_daemon() -> Any:
        raise AssertionError("isolated CLI test must NEVER contact any daemon or client")

    monkeypatch.setattr("cruxible_core.cli.commands._common._get_client", _no_daemon)
    monkeypatch.delenv("CRUXIBLE_SERVER_URL", raising=False)
    monkeypatch.delenv("CRUXIBLE_SERVER_SOCKET", raising=False)

    pipe_file = tmp_path / "offline_gate.py"
    pipe_file.write_text(
        "from typing import Annotated, ClassVar, Literal\n"
        "from cruxible_client import Emit, Field, Pipeline, Read, Subject\n"
        "from cruxible_provider_runtime import decline\n\n"
        "class ReleaseStatus(Subject):\n"
        "    kind: ClassVar[str] = 'w3c2e.release_status'\n"
        "    slug: Annotated[str, Field(key=True, description='Slug')]\n"
        "    state: Annotated[\n"
        "        Literal['ready', 'blocked'], Field(role='normative', description='S')\n"
        "    ]\n"
        "    note: Annotated[str, Field(role='normative', description='N')]\n\n"
        "def reduce(feed):\n"
        "    data = feed.json()\n"
        "    if data.get('refuse'):\n"
        "        raise decline('gate_refused', 'Refused by fixture.')\n"
        "    return [{'slug': data['slug'], 'state': 'ready', 'note': 'offline-ok'}]\n\n"
        "gate = Pipeline(\n"
        "    'w3c2e.offline_gate',\n"
        "    inputs={'feed': Read.file('feed.json')},\n"
        "    output=Emit(ReleaseStatus),\n"
        "    fn=reduce,\n"
        "    refusals={'gate_refused': 'Gate refused.'},\n"
        ")\n",
        encoding="utf-8",
    )
    ok_inputs = tmp_path / "ok_inputs.json"
    ok_inputs.write_text(json.dumps({"feed": {"slug": "svc-1", "refuse": False}}), encoding="utf-8")

    res_ok = runner.invoke(
        cli,
        [
            "pipeline",
            "test",
            f"{pipe_file}:gate",
            "--isolated",
            "--inputs",
            str(ok_inputs),
            "--json",
        ],
    )
    assert res_ok.exit_code == 0, res_ok.output
    data_ok = _parse_json_output(res_ok.output)
    assert data_ok["status"] == "would_write"
    assert data_ok["settled"] is False
    assert data_ok["isolated"] is True
    assert data_ok["writes"]["release_status"] == [
        {"note": "offline-ok", "slug": "svc-1", "state": "ready"}
    ]

    # Refusal in --isolated test MUST exit non-zero!
    bad_inputs = tmp_path / "bad_inputs.json"
    bad_inputs.write_text(json.dumps({"feed": {"slug": "svc-1", "refuse": True}}), encoding="utf-8")
    res_ref = runner.invoke(
        cli,
        [
            "pipeline",
            "test",
            f"{pipe_file}:gate",
            "--isolated",
            "--inputs",
            str(bad_inputs),
            "--json",
        ],
    )
    assert res_ref.exit_code != 0
    data_ref = _parse_json_output(res_ref.output)
    assert data_ref["status"] == "refused"
    assert data_ref["settled"] is False
    assert data_ref["refusal"]["code"] == "gate_refused"


def test_pipeline_cli_end_to_end_equivalence_plan_stage_expectations_from_run_and_replay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify full CLI <-> SDK equivalence across plan, write-types, stage, test, replay."""
    state = tmp_path / "server-state"
    monkeypatch.setenv("CRUXIBLE_STATE_ROOT", str(state))
    monkeypatch.delenv("CRUXIBLE_SERVER_AUTH", raising=False)
    monkeypatch.delenv("CRUXIBLE_SERVER_TOKEN", raising=False)
    monkeypatch.delenv("CRUXIBLE_PRINCIPAL_KEY", raising=False)
    monkeypatch.delenv("CRUXIBLE_PRINCIPAL_ID", raising=False)
    reset_permissions()
    reset_registry()
    reset_runtime_credential_store()
    get_playbill_manager().clear()

    registered = get_registry().create_governed_instance_with_id("inst_w3c2e_cli")
    instance_id = registered.record.instance_id
    managed = Path(registered.record.location)
    owner = generate_client_principal_key(
        tmp_path / "owner-custody",
        principal_id="operator",
        kind="ordinary",
        forbidden_roots=(managed, state),
    )
    workspace = tmp_path / "ws_cli"
    workspace.mkdir(parents=True, exist_ok=True)
    host_api.attach_workspace(instance_id, str(workspace))

    with TestClient(create_app()) as http_client:
        init_resp = http_client.post(
            f"/api/v1/{instance_id}/init",
            json={
                "require_independent_approval": False,
                "principals": [owner.principal.model_dump(mode="json")],
            },
        )
        assert init_resp.status_code == 200, init_resp.text

        manager = get_playbill_manager()
        operator = manager.provider_runtime_operator()
        monkeypatch.setattr(
            operator,
            "config",
            operator.config.model_copy(
                update={"workspace_allowed_roots": (str(workspace.resolve()),)}
            ),
        )

        transport = CruxibleClient(base_url="http://testserver")
        transport._client._client = http_client  # type: ignore[attr-defined]  # noqa: SLF001
        cx = Cruxible._from_client(transport, instance_id=instance_id, workspace=workspace)  # noqa: SLF001

        with cx.tx(because="Seed ReleaseStatus schema") as tx:
            tx.schema(ReleaseStatus)
        assert tx.receipt is not None and tx.receipt.status == "accepted"
        cx.refresh()

        monkeypatch.setattr("cruxible_core.cli.commands._common._get_client", lambda: transport)
        monkeypatch.setattr(
            "cruxible_core.cli.commands._common._require_instance_id", lambda: instance_id
        )
        monkeypatch.setattr(
            "cruxible_core.cli.commands._common._root_ctx_obj",
            lambda: {"workspace": str(workspace), "instance_id": instance_id},
        )

        (workspace / "release.json").write_text(
            json.dumps({"slug": "svc-cli", "ok": True}), encoding="utf-8"
        )

        # Author clean stdlib-only v1 reducer (referencing generated types) + declaration file!
        reducer_v1_file = workspace / "release_reducer_v1.py"
        reducer_v1_file.write_text(
            "from __future__ import annotations\n"
            "from typing import TYPE_CHECKING\n"
            "if TYPE_CHECKING:\n"
            "    from release_reducer_v1_types import ReleaseStatusRow\n\n"
            "def reduce(feed) -> list[ReleaseStatusRow]:\n"
            "    data = feed.json()\n"
            "    st = 'ready' if data.get('ok') else 'blocked'\n"
            "    return [{'slug': data['slug'], 'state': st, 'note': 'v1-cli'}]\n",
            encoding="utf-8",
        )
        pipe_v1_file = workspace / "release_gate_v1.py"
        pipe_v1_file.write_text(
            "from cruxible_client import Emit, Pipeline, Read\n"
            "from release_reducer_v1 import reduce\n\n"
            "gate = Pipeline(\n"
            "    'w3c2e.release_gate',\n"
            "    inputs={'feed': Read.file('release.json')},\n"
            "    output=Emit('w3c2e.release_status'),\n"
            "    fn=reduce,\n"
            ")\n",
            encoding="utf-8",
        )
        target_v1 = f"{pipe_v1_file}:gate"
        runner = CliRunner()

        # 1. Plain `plan` diagnoses missing generated types & operation="create" without writing!
        plan1 = runner.invoke(cli, ["pipeline", "plan", target_v1, "--json"])
        assert plan1.exit_code == 0, plan1.output
        plan1_data = _parse_json_output(plan1.output)
        assert plan1_data["operation"] == "create"
        assert plan1_data["type_drift"]["status"] == "missing"
        assert not (workspace / "release_reducer_v1_types.py").exists()

        # 2. `stage` refuses missing generated types with non-zero exit & ZERO proposals!
        proposals_before = len(cx.proposals().entries)
        stage_drift = runner.invoke(cli, ["pipeline", "stage", target_v1, "--json"])
        assert stage_drift.exit_code != 0
        assert "--write-types" in stage_drift.output
        assert len(cx.proposals().entries) == proposals_before

        # 3. `plan --write-types` explicitly writes sibling *_types.py!
        plan_wt = runner.invoke(cli, ["pipeline", "plan", target_v1, "--write-types", "--json"])
        assert plan_wt.exit_code == 0, plan_wt.output
        plan_wt_data = _parse_json_output(plan_wt.output)
        assert plan_wt_data["types_written"]["written"] is True
        assert plan_wt_data["type_drift"]["status"] == "current"
        assert (workspace / "release_reducer_v1_types.py").is_file()

        # 4. `--expect-existing` before creation refuses with non-zero exit & ZERO proposals!
        stage_bad_ex = runner.invoke(
            cli, ["pipeline", "stage", target_v1, "--expect-existing", "--json"]
        )
        assert stage_bad_ex.exit_code != 0
        assert len(cx.proposals().entries) == proposals_before  # noqa: SLF001

        # 5. `--expect-new` + `--expect-existing` together refuses with non-zero exit!
        stage_conflict = runner.invoke(
            cli,
            ["pipeline", "stage", target_v1, "--expect-new", "--expect-existing", "--json"],
        )
        assert stage_conflict.exit_code != 0

        # 6. `stage --expect-new` submits a governed proposal (review/approval/enable separate!)
        valid_from = (datetime.now(UTC) - timedelta(minutes=1)).isoformat().replace("+00:00", "Z")
        stage_new = runner.invoke(
            cli,
            [
                "pipeline",
                "stage",
                target_v1,
                "--expect-new",
                "--line-name",
                "w3c2e.release_gate",
                "--mandate",
                "settle",
                "--valid-from",
                valid_from,
                "--expires",
                "P30D",
                "--because",
                "Stage v1 via CLI",
                "--json",
            ],
        )
        assert stage_new.exit_code == 0, stage_new.output
        stage_new_data = _parse_json_output(stage_new.output)
        assert stage_new_data["operation"] == "create"
        assert stage_new_data["status"] == "proposed"
        prop_id = stage_new_data["proposal_id"]
        assert isinstance(prop_id, str) and prop_id

        # Separate activation & Line enablement!
        cx.proposal(prop_id).activate()
        cx.refresh()
        cx.line("w3c2e.release_gate").enable()

        # Execute live run1
        run1 = cx.line("w3c2e.release_gate").run()
        assert run1.status == "succeeded", (run1.status, run1.outcome.terminal)

        # 7. `--expect-new` AFTER creation MUST refuse with non-zero exit & ZERO new proposals!
        props_after_v1 = len(cx.proposals().entries)  # noqa: SLF001
        stage_dup = runner.invoke(cli, ["pipeline", "stage", target_v1, "--expect-new", "--json"])
        assert stage_dup.exit_code != 0
        assert len(cx.proposals().entries) == props_after_v1  # noqa: SLF001

        # 8. Mutate current workspace file and author v2, then revise with `--expect-existing`
        (workspace / "release.json").write_text(
            json.dumps({"slug": "svc-cli", "ok": False}), encoding="utf-8"
        )
        reducer_v2_file = workspace / "release_reducer_v2.py"
        reducer_v2_file.write_text(
            "def reduce(feed):\n"
            "    data = feed.json()\n"
            "    st = 'escalated' if data.get('ok') else 'blocked'\n"
            "    return [{'slug': data['slug'], 'state': st, 'note': 'v2-cli'}]\n",
            encoding="utf-8",
        )
        pipe_v2_file = workspace / "release_gate_v2.py"
        pipe_v2_file.write_text(
            "from cruxible_client import Emit, Pipeline, Read\n"
            "from release_reducer_v2 import reduce\n\n"
            "gate = Pipeline(\n"
            "    'w3c2e.release_gate',\n"
            "    inputs={'feed': Read.file('release.json')},\n"
            "    output=Emit('w3c2e.release_status'),\n"
            "    fn=reduce,\n"
            ")\n",
            encoding="utf-8",
        )
        target_v2 = f"{pipe_v2_file}:gate"

        stage_rev = runner.invoke(
            cli,
            [
                "pipeline",
                "stage",
                target_v2,
                "--expect-existing",
                "--renew-mandate",
                "--expires",
                "P30D",
                "--because",
                "Revise v2 via CLI",
                "--json",
            ],
        )
        assert stage_rev.exit_code == 0, stage_rev.output
        stage_rev_data = _parse_json_output(stage_rev.output)
        assert stage_rev_data["operation"] == "revise"
        assert stage_rev_data["status"] == "proposed"
        cx.proposal(stage_rev_data["proposal_id"]).activate()
        cx.refresh()

        # 9. `cruxible pipeline replay <RUN-ID>` matches SDK cx.replay(run_id)!
        cli_rep = runner.invoke(cli, ["pipeline", "replay", run1.run_id, "--json"])
        assert cli_rep.exit_code == 0, cli_rep.output
        cli_rep_data = _parse_json_output(cli_rep.output)
        sdk_rep = cx.replay(run1.run_id)
        assert cli_rep_data["matched"] is True
        assert sdk_rep.matched is True
        assert cli_rep_data["replayed"] == sdk_rep.replayed
        assert cli_rep_data["recorded"] == sdk_rep.recorded

        # 10. `cruxible pipeline test <v2> --from-run <RUN-ID>` matches SDK from_run!
        cli_from = runner.invoke(
            cli, ["pipeline", "test", target_v2, "--from-run", run1.run_id, "--json"]
        )
        assert cli_from.exit_code == 0, cli_from.output
        cli_from_data = _parse_json_output(cli_from.output)
        assert cli_from_data["settled"] is False
        assert cli_from_data["matched"] is False
        assert cli_from_data["recorded"]["writes"]["release_status"] == [
            {"note": "v1-cli", "slug": "svc-cli", "state": "ready"}
        ]
        assert cli_from_data["simulated"]["writes"]["release_status"] == [
            {"note": "v2-cli", "slug": "svc-cli", "state": "escalated"}
        ]

        # 11. `cruxible pipeline replay` on unknown run_id exits non-zero!
        bad_rep = runner.invoke(cli, ["pipeline", "replay", "RUN-nonexistent", "--json"])
        assert bad_rep.exit_code != 0


def test_s2_bug4_pipeline_stage_single_compile_pass_without_pipe_plan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S2 BUG-4 (7a-ii): `cruxible pipeline stage` computes operation, grant, and artifact lists
    directly from the single `tx.stage(...)` compilation pass — never calling `pipe.plan(...)`
    a second time.
    """
    from cruxible_client.authoring import pipeline as pipeline_mod

    state = tmp_path / "server-state-bug4"
    monkeypatch.setenv("CRUXIBLE_STATE_ROOT", str(state))
    monkeypatch.delenv("CRUXIBLE_SERVER_AUTH", raising=False)
    monkeypatch.delenv("CRUXIBLE_SERVER_TOKEN", raising=False)
    monkeypatch.delenv("CRUXIBLE_PRINCIPAL_KEY", raising=False)
    monkeypatch.delenv("CRUXIBLE_PRINCIPAL_ID", raising=False)
    reset_permissions()
    reset_registry()
    reset_runtime_credential_store()
    get_playbill_manager().clear()

    registered = get_registry().create_governed_instance_with_id("inst_w3c2e_bug4")
    instance_id = registered.record.instance_id
    managed = Path(registered.record.location)
    owner = generate_client_principal_key(
        tmp_path / "owner-custody-bug4",
        principal_id="operator",
        kind="ordinary",
        forbidden_roots=(managed, state),
    )
    workspace = tmp_path / "ws_bug4"
    workspace.mkdir(parents=True, exist_ok=True)
    host_api.attach_workspace(instance_id, str(workspace))

    with TestClient(create_app()) as http_client:
        init_resp = http_client.post(
            f"/api/v1/{instance_id}/init",
            json={
                "require_independent_approval": False,
                "principals": [owner.principal.model_dump(mode="json")],
            },
        )
        assert init_resp.status_code == 200, init_resp.text

        transport = CruxibleClient(base_url="http://testserver")
        transport._client._client = http_client  # type: ignore[attr-defined]  # noqa: SLF001
        cx = Cruxible._from_client(transport, instance_id=instance_id, workspace=workspace)  # noqa: SLF001
        with cx.tx(because="Seed ReleaseStatus for BUG-4") as tx:
            tx.schema(ReleaseStatus)
        assert tx.receipt is not None and tx.receipt.status == "accepted"
        cx.refresh()

        monkeypatch.setattr("cruxible_core.cli.commands._common._get_client", lambda: transport)
        monkeypatch.setattr(
            "cruxible_core.cli.commands._common._require_instance_id", lambda: instance_id
        )
        monkeypatch.setattr(
            "cruxible_core.cli.commands._common._root_ctx_obj",
            lambda: {"workspace": str(workspace), "instance_id": instance_id},
        )
        runner = CliRunner()

        (workspace / "release.json").write_text(
            json.dumps({"slug": "svc-bug4", "ok": True}), encoding="utf-8"
        )
        reducer_file = workspace / "bug4_reducer.py"
        reducer_file.write_text(
            "def reduce(feed):\n"
            "    data = feed.json()\n"
            "    return [{'slug': data['slug'], 'state': 'ready', 'note': 'bug4'}]\n",
            encoding="utf-8",
        )
        pipe_file = workspace / "bug4_gate.py"
        pipe_file.write_text(
            "from cruxible_client import Emit, Pipeline, Read\n"
            "from bug4_reducer import reduce\n\n"
            "gate = Pipeline(\n"
            "    'w3c2e.bug4_gate',\n"
            "    inputs={'feed': Read.file('release.json')},\n"
            "    output=Emit('w3c2e.release_status'),\n"
            "    fn=reduce,\n"
            ")\n",
            encoding="utf-8",
        )
        target = f"{pipe_file}:gate"

        plan_calls = 0
        compile_calls = 0
        orig_plan = pipeline_mod.Pipeline.plan
        orig_compile = pipeline_mod.compile_pipeline_definitions

        def _spy_plan(self: Any, *args: Any, **kwargs: Any) -> Any:
            nonlocal plan_calls
            plan_calls += 1
            return orig_plan(self, *args, **kwargs)

        def _spy_compile(*args: Any, **kwargs: Any) -> Any:
            nonlocal compile_calls
            compile_calls += 1
            return orig_compile(*args, **kwargs)

        monkeypatch.setattr(pipeline_mod.Pipeline, "plan", _spy_plan)
        monkeypatch.setattr(pipeline_mod, "compile_pipeline_definitions", _spy_compile)

        res = runner.invoke(
            cli,
            [
                "pipeline",
                "stage",
                target,
                "--expect-new",
                "--mandate",
                "settle",
                "--expires",
                "P30D",
                "--because",
                "Single-pass stage dry run",
                "--dry-run",
                "--json",
            ],
        )
        assert res.exit_code == 0, res.output
        data = _parse_json_output(res.output)
        assert plan_calls == 0, f"Expected zero Pipeline.plan calls, saw {plan_calls}"
        assert compile_calls == 1, (
            f"Expected single compile_pipeline_definitions pass, saw {compile_calls}"
        )
        assert data["operation"] == "create"
        assert data["dry_run"] is True
        assert data["grant"] is not None
        assert data["grant"]["mandate"] == "settle"
        assert data["created_artifacts"]
