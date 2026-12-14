"""W3C-2 Deliverable D tests: daemon pinned original replay and candidate ``from_run=`` testing.

Covers:
1. Original pinned replay (``cx.replay(run_id)``) and candidate historical testing
   (``pipe.test(cx, from_run=run_id)``) AFTER changing current workspace file data,
   current governed policy state, AND current reducer code:
   - ``cx.replay(run_id)`` re-executes the pinned v1 provider code against historical
     inputs/state/time -> ``matched is True`` and ``recorded == replayed``.
   - ``pipe_v2.test(cx, from_run=run_id)`` runs candidate v2 code locally against
     the same historical inputs/state/time -> ``matched is False`` (intentional diff),
     ``settled is False``, never ``"settled"``.
   - Both work on composable multi-step ``steps=`` pipelines too.
   - Neither proposes, settles, writes journal records, or mutates accepted state.
2. Erased historical evidence refusal: erasing the recorded input Capture body refuses
   BOTH ``cx.replay(run_id)`` and ``pipe.test(cx, from_run=run_id)`` with HTTP 409
   (``cruxible.replay.historical_material_unavailable``) without ever substituting
   current workspace files.
3. C14 restricted evidence enforcement: a ``READ_ONLY`` caller without restricted body
   access is refused with HTTP 403 (``cruxible.replay.evidence_restricted``) on BOTH
   ``cx.replay(run_id)`` and ``pipe.test(cx, from_run=run_id)``, while an authorized
   caller succeeds.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal

import pytest
from fastapi.testclient import TestClient

from cruxible_client import (
    Cruxible,
    CruxibleClient,
    Derive,
    Emit,
    Field,
    Pipeline,
    ProcedureRunReplayResult,
    Read,
    Subject,
)
from cruxible_client.contracts.errors import ReadRefusalError
from cruxible_core.governance.keys import generate_client_principal_key
from cruxible_core.runtime import host_api
from cruxible_core.runtime.permissions import (
    PermissionMode,
    init_permissions,
    reset_permissions,
)
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from cruxible_core.server.app import create_app
from cruxible_core.server.credentials import reset_runtime_credential_store
from cruxible_core.server.registry import get_registry, reset_registry
from cruxible_core.service.discovery.runs import (
    procedure_run_journal,
    procedure_run_stream,
    run_consumed_captures,
)


class PolicyRule(Subject):
    kind: ClassVar[str] = "w3c2d.policy_rule"
    slug: Annotated[str, Field(key=True, description="Policy rule slug")]
    threshold: Annotated[
        int,
        Field(
            role="normative",
            permitted_roles=("normative", "observation"),
            description="Minimum passing score",
        ),
    ]


class ScoreReport(Subject):
    kind: ClassVar[str] = "w3c2d.score_report"
    slug: Annotated[str, Field(key=True, description="Service slug")]
    status: Annotated[
        Literal["pass", "warn", "fail"],
        Field(
            role="normative",
            permitted_roles=("normative", "observation"),
            description="Evaluated service status",
        ),
    ]
    note: Annotated[
        str,
        Field(
            role="normative",
            permitted_roles=("normative", "observation"),
            description="Deterministic audit note",
        ),
    ]


def _load_module(path: Path, mod_name: str) -> Any:
    sys.modules.pop(mod_name, None)
    spec = importlib.util.spec_from_file_location(mod_name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _make_sdk(
    client: TestClient,
    instance_id: str,
    workspace: Path,
    *,
    headers: dict[str, str] | None = None,
) -> Cruxible:
    transport = CruxibleClient(base_url="http://testserver")
    transport._client._client = client  # type: ignore[attr-defined]  # noqa: SLF001
    if headers:
        transport._client._client.headers.update(headers)  # type: ignore[attr-defined]  # noqa: SLF001
    return Cruxible._from_client(  # noqa: SLF001
        transport,
        instance_id=instance_id,
        workspace=workspace,
    )


def _setup_world(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    instance_name: str,
) -> tuple[str, Path, Any]:
    state = tmp_path / f"state_{instance_name}"
    monkeypatch.setenv("CRUXIBLE_STATE_ROOT", str(state))
    monkeypatch.delenv("CRUXIBLE_SERVER_AUTH", raising=False)
    monkeypatch.delenv("CRUXIBLE_SERVER_TOKEN", raising=False)
    monkeypatch.delenv("CRUXIBLE_PRINCIPAL_KEY", raising=False)
    monkeypatch.delenv("CRUXIBLE_PRINCIPAL_ID", raising=False)
    reset_permissions()
    reset_registry()
    reset_runtime_credential_store()
    get_playbill_manager().clear()

    registered = get_registry().create_governed_instance_with_id(instance_name)
    instance_id = registered.record.instance_id
    managed = Path(registered.record.location)
    owner = generate_client_principal_key(
        tmp_path / f"owner_{instance_name}",
        principal_id="operator",
        kind="ordinary",
        forbidden_roots=(managed, state),
    )
    workspace = tmp_path / f"ws_{instance_name}"
    workspace.mkdir(parents=True, exist_ok=True)
    host_api.attach_workspace(instance_id, str(workspace))
    return instance_id, workspace, owner


def test_pinned_replay_and_from_run_across_data_policy_code_changes_and_erasure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    instance_id, workspace, owner = _setup_world(
        tmp_path, monkeypatch, instance_name="inst_w3c2d_replay"
    )
    mod_v1_name = "w3c2d_reducer_v1_mod"
    mod_v2_name = "w3c2d_reducer_v2_mod"
    try:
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

            cx = _make_sdk(http_client, instance_id, workspace)
            with cx.tx(because="Seed policy rule and score report schemas") as tx:
                tx.schema(PolicyRule, ScoreReport)
                tx.put(PolicyRule(slug="default", threshold=50))
            assert tx.receipt is not None and tx.receipt.status == "accepted"
            cx.refresh()

            metrics_file = workspace / "metrics.json"
            metrics_file.write_text(
                json.dumps({"service": "api", "score": 60}),
                encoding="utf-8",
            )

            # Multi-step composable v1 pipeline: parse -> evaluate
            reducer_v1 = tmp_path / "score_v1.py"
            reducer_v1.write_text(
                "def extract_metric(metrics):\n"
                "    data = metrics.json()\n"
                "    return {'service': data['service'], 'score': int(data['score'])}\n\n"
                "def decide_v1(parsed, rules):\n"
                "    threshold = min(int(r['threshold']) for r in rules)\n"
                "    score = int(parsed['score'])\n"
                "    status = 'pass' if score >= threshold else 'fail'\n"
                "    return [{\n"
                "        'slug': parsed['service'],\n"
                "        'status': status,\n"
                "        'note': f'v1:score={score}>={threshold}',\n"
                "    }]\n",
                encoding="utf-8",
            )
            m_v1 = _load_module(reducer_v1, mod_v1_name)
            pipe_v1 = Pipeline(
                "w3c2d.score_gate",
                inputs={
                    "metrics": Read.file("metrics.json"),
                    "rules": Read(PolicyRule),
                },
                steps={
                    "parsed": Derive(m_v1.extract_metric, inputs=["metrics"]),
                    "decision": Derive(m_v1.decide_v1, inputs=["parsed", "rules"]),
                },
                output=Emit(ScoreReport),
            )

            with cx.tx(because="Stage v1 multi-step score gate") as tx_v1:
                tx_v1.stage(
                    pipe_v1,
                    line_name="w3c2d.score_gate",
                    mandate="settle",
                    valid_from=datetime.now(UTC) - timedelta(minutes=1),
                    expires="P30D",
                )
            assert tx_v1.receipt is not None and tx_v1.receipt.status == "accepted"
            cx.refresh()
            cx.line("w3c2d.score_gate").enable()

            run1 = cx.line("w3c2d.score_gate").run()
            assert run1.status == "succeeded", (run1.status, run1.outcome.terminal)
            cx.refresh()
            initial_report = cx.get(ScoreReport, "api")
            assert initial_report.status == "pass"
            assert initial_report.note == "v1:score=60>=50"

            # NOW CHANGE ALL THREE:
            # (1) Current workspace file data (score 60 -> 10)
            metrics_file.write_text(
                json.dumps({"service": "api", "score": 10}),
                encoding="utf-8",
            )
            # (2) Current governed policy state (threshold 50 -> 95)
            with cx.tx(because="Tighten policy threshold to 95") as tx_pol:
                tx_pol.put(PolicyRule(slug="default", threshold=95))
            assert tx_pol.receipt is not None and tx_pol.receipt.status == "accepted"
            cx.refresh()
            # (3) Current reducer code: v2 emits 'warn' with v2-candidate note, AND stage v2!
            reducer_v2 = tmp_path / "score_v2.py"
            reducer_v2.write_text(
                "def extract_metric(metrics):\n"
                "    data = metrics.json()\n"
                "    return {'service': data['service'], 'score': int(data['score'])}\n\n"
                "def decide_v2(parsed, rules):\n"
                "    threshold = min(int(r['threshold']) for r in rules)\n"
                "    score = int(parsed['score'])\n"
                "    status = 'warn' if score < threshold + 20 else 'pass'\n"
                "    return [{\n"
                "        'slug': parsed['service'],\n"
                "        'status': status,\n"
                "        'note': f'v2-candidate:score={score}:threshold={threshold}',\n"
                "    }]\n",
                encoding="utf-8",
            )
            m_v2 = _load_module(reducer_v2, mod_v2_name)
            pipe_v2 = Pipeline(
                "w3c2d.score_gate",
                inputs={
                    "metrics": Read.file("metrics.json"),
                    "rules": Read(PolicyRule),
                },
                steps={
                    "parsed": Derive(m_v2.extract_metric, inputs=["metrics"]),
                    "decision": Derive(m_v2.decide_v2, inputs=["parsed", "rules"]),
                },
                output=Emit(ScoreReport),
            )
            with cx.tx(because="Stage v2 reducer succession") as tx_v2:
                tx_v2.stage(pipe_v2, renew_mandate=True, expires="P30D")
            assert tx_v2.receipt is not None and tx_v2.receipt.status == "accepted"
            cx.refresh()

            # Snapshot head coordinate and journal record count BEFORE historical workflows.
            head_before = cx._client.head(instance_id).coordinate  # noqa: SLF001
            assert head_before is not None
            inst = manager.get(instance_id)
            journal = procedure_run_journal(inst)
            assert journal is not None
            stream = procedure_run_stream(inst)
            journal_count_before = len(journal.index.select(stream, run_id=run1.run_id))

            # A. ORIGINAL PINNED REPLAY: runs pinned v1 code on historical data (60) & policy (50)
            replay_res: ProcedureRunReplayResult = cx.replay(run1.run_id)
            assert replay_res.run_id == run1.run_id
            assert replay_res.procedure_name == "w3c2d.score_gate"
            assert replay_res.matched is True
            assert replay_res.recorded == replay_res.replayed
            assert replay_res.replayed["writes"]["score_report"] == [
                {"note": "v1:score=60>=50", "slug": "api", "status": "pass"}
            ]
            assert "derive_parsed" in replay_res.step_outputs
            assert "derive_decision" in replay_res.step_outputs

            # Verify zero ledger / journal mutation from pinned replay!
            head_after_replay = cx._client.head(instance_id).coordinate  # noqa: SLF001
            assert head_after_replay == head_before
            assert len(journal.index.select(stream, run_id=run1.run_id)) == journal_count_before

            # B. CANDIDATE TESTING FROM RUN:
            #    pipe_v2 runs locally on historical inputs (score=60, threshold=50) -> 'warn'!
            sim_v2 = pipe_v2.test(cx, from_run=run1.run_id)
            assert sim_v2.settled is False
            assert sim_v2.status == "would_write"
            assert sim_v2.from_run == run1.run_id
            assert sim_v2.matched is False
            assert sim_v2.recorded is not None and sim_v2.simulated is not None
            assert sim_v2.recorded["writes"]["score_report"] == [
                {"note": "v1:score=60>=50", "slug": "api", "status": "pass"}
            ]
            assert sim_v2.simulated["writes"]["score_report"] == [
                {"note": "v2-candidate:score=60:threshold=50", "slug": "api", "status": "warn"}
            ]

            # And testing v1 locally against run1 matches 100% (still non-settling)!
            sim_v1 = pipe_v1.test(cx, from_run=run1.run_id)
            assert sim_v1.settled is False
            assert sim_v1.status == "would_write"
            assert sim_v1.matched is True

            # Verify accepted head & ledger STILL untouched!
            assert cx._client.head(instance_id).coordinate == head_before  # noqa: SLF001
            assert cx.get(ScoreReport, "api").note == "v1:score=60>=50"

            # C. ERASED HISTORICAL MATERIAL REFUSAL (ZERO SUBSTITUTION OF CURRENT DATA!):
            #    Erase the input Capture body for metrics.json in CAS while metrics.json
            #    remains on disk in workspace!
            consumed, _known = run_consumed_captures(inst, run1.run_id)
            assert consumed
            from cruxible_client.contracts.captures import parse_capture_envelope
            from cruxible_core.storage.cas import BodyAccessContext

            bodies = inst.body_store()
            admin_acc = BodyAccessContext(principal_id="test", can_read_body=True)
            erased_one = False
            for cap_digest in consumed:
                env = parse_capture_envelope(bodies.read(cap_digest, access=admin_acc))
                if b'"score": 60' in bodies.read(env.commitment.digest, access=admin_acc):
                    assert bodies.erase(env.commitment.digest) is True
                    erased_one = True
                    break
            assert erased_one is True
            assert metrics_file.is_file()  # Current workspace file still present!

            with pytest.raises(ReadRefusalError) as replay_erased_exc:
                cx.replay(run1.run_id)
            assert replay_erased_exc.value.error_code == (
                "cruxible.replay.historical_material_unavailable"
            )

            with pytest.raises(ReadRefusalError) as from_run_erased_exc:
                pipe_v2.test(cx, from_run=run1.run_id)
            assert from_run_erased_exc.value.error_code == (
                "cruxible.replay.historical_material_unavailable"
            )
    finally:
        sys.modules.pop(mod_v1_name, None)
        sys.modules.pop(mod_v2_name, None)


def test_replay_and_from_run_enforce_c14_restricted_evidence_access(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both pinned replay and from_run refuse restricted captures for READ_ONLY callers (C14)."""
    instance_id, workspace, owner = _setup_world(
        tmp_path, monkeypatch, instance_name="inst_w3c2d_c14"
    )
    mod_name = "w3c2d_c14_reducer_mod"
    try:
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

            cx = _make_sdk(http_client, instance_id, workspace)
            with cx.tx(because="Seed ScoreReport and restricted CaptureContract") as tx:
                tx.schema(ScoreReport)
                from cruxible_client.contracts.authoring.inputs import CaptureContractInput
                from cruxible_client.contracts.capture_contract_inputs import (
                    CaptureContractInputRecord,
                )

                tx._definitions.append(  # noqa: SLF001
                    CaptureContractInput(
                        kind="capture_contract",
                        capture_contract=CaptureContractInputRecord(
                            name="w3c2d.secret_feed",
                            shape="foreign_span",
                            grade="observed",
                            max_bytes=4096,
                            body_access="restricted",
                            erasable=True,
                        ),
                    )
                )
            assert tx.receipt is not None and tx.receipt.status == "accepted"
            cx.refresh()

            secret_file = workspace / "secret.json"
            secret_file.write_text(json.dumps({"slug": "vault", "note": "ok"}), encoding="utf-8")

            reducer_file = tmp_path / "c14_reducer.py"
            reducer_file.write_text(
                "def reduce(secret):\n"
                "    data = secret.json()\n"
                "    return [{'slug': data['slug'], 'status': 'pass', 'note': data['note']}]\n",
                encoding="utf-8",
            )
            mod = _load_module(reducer_file, mod_name)
            pipe = Pipeline(
                "w3c2d.c14_gate",
                inputs={
                    "secret": Read.file(
                        "secret.json",
                        capture_contract="w3c2d.secret_feed",
                        logical_source="w3c2d.secret_feed",
                    )
                },
                output=Emit(ScoreReport),
                fn=mod.reduce,
            )

            with cx.tx(because="Stage restricted pipeline") as tx_s:
                tx_s.stage(
                    pipe,
                    line_name="w3c2d.c14_gate",
                    mandate="settle",
                    valid_from=datetime.now(UTC) - timedelta(minutes=1),
                    expires="P30D",
                )
            assert tx_s.receipt is not None and tx_s.receipt.status == "accepted"
            cx.refresh()
            cx.line("w3c2d.c14_gate").enable()

            run_res = cx.line("w3c2d.c14_gate").run()
            assert run_res.status == "succeeded", (run_res.status, run_res.outcome.terminal)

            # ADMIN caller succeeds on both replay and from_run!
            admin_replay = cx.replay(run_res.run_id)
            assert admin_replay.matched is True
            admin_sim = pipe.test(cx, from_run=run_res.run_id)
            assert admin_sim.matched is True and admin_sim.settled is False

            # READ_ONLY caller (no cruxible_body_read_restricted) MUST be refused (HTTP 403)!
            reset_permissions()
            init_permissions(PermissionMode.READ_ONLY)
            try:
                with pytest.raises(ReadRefusalError) as ro_replay_exc:
                    cx.replay(run_res.run_id)
                assert ro_replay_exc.value.error_code == "cruxible.replay.evidence_restricted"

                with pytest.raises(ReadRefusalError) as ro_from_run_exc:
                    pipe.test(cx, from_run=run_res.run_id)
                assert ro_from_run_exc.value.error_code == "cruxible.replay.evidence_restricted"
            finally:
                reset_permissions()
                init_permissions(PermissionMode.ADMIN)
    finally:
        sys.modules.pop(mod_name, None)
