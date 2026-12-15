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


def _snapshot_tree(root: Path) -> dict[str, tuple[int, str]]:
    """Return ``{relpath: (size, sha256)}`` for every regular file under ``root``."""
    import hashlib

    snap: dict[str, tuple[int, str]] = {}
    if not root.exists():
        return snap
    for p in sorted(root.rglob("*")):
        if p.is_file():
            data = p.read_bytes()
            snap[str(p.relative_to(root))] = (len(data), hashlib.sha256(data).hexdigest())
    return snap


def test_replay_glob_inputs_non_empty_empty_and_missing_manifest_or_member(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding #1: ``captures/<index>`` glob replay, explicit empty glob, and 409 on gaps."""
    instance_id, workspace, owner = _setup_world(
        tmp_path, monkeypatch, instance_name="inst_w3c2d_glob"
    )
    mod_name = "w3c2d_glob_reducer_mod"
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
            with cx.tx(because="Seed ScoreReport for glob replay test") as tx:
                tx.schema(ScoreReport)
            assert tx.receipt is not None and tx.receipt.status == "accepted"
            cx.refresh()

            shards_dir = workspace / "shards"
            shards_dir.mkdir(parents=True, exist_ok=True)
            (shards_dir / "a.json").write_text(json.dumps({"v": 10}), encoding="utf-8")
            (shards_dir / "b.json").write_text(json.dumps({"v": 25}), encoding="utf-8")

            reducer_file = tmp_path / "glob_reducer.py"
            reducer_file.write_text(
                "def reduce_shards(shards):\n"
                "    vals = [int(f.json()['v']) for f in shards]\n"
                "    return [{\n"
                "        'slug': 'total',\n"
                "        'status': 'pass' if vals else 'warn',\n"
                "        'note': f'count={len(vals)}:sum={sum(vals)}',\n"
                "    }]\n",
                encoding="utf-8",
            )
            mod = _load_module(reducer_file, mod_name)
            pipe = Pipeline(
                "w3c2d.glob_gate",
                inputs={"shards": Read.file(glob="shards/*.json")},
                output=Emit(ScoreReport),
                fn=mod.reduce_shards,
            )

            with cx.tx(because="Stage glob pipeline") as tx_g:
                tx_g.stage(
                    pipe,
                    line_name="w3c2d.glob_gate",
                    mandate="settle",
                    valid_from=datetime.now(UTC) - timedelta(minutes=1),
                    expires="P30D",
                )
            assert tx_g.receipt is not None and tx_g.receipt.status == "accepted"
            cx.refresh()
            cx.line("w3c2d.glob_gate").enable()

            # (a) Non-empty glob (2 files -> captures/0, captures/1)
            run_two = cx.line("w3c2d.glob_gate").run()
            assert run_two.status == "succeeded", (run_two.status, run_two.outcome.terminal)
            cx.refresh()
            assert cx.get(ScoreReport, "total").note == "count=2:sum=35"

            # (b) Explicitly recorded empty glob (0 matching files)
            (shards_dir / "a.json").unlink()
            (shards_dir / "b.json").unlink()
            run_empty = cx.line("w3c2d.glob_gate").run()
            assert run_empty.status == "succeeded", (run_empty.status, run_empty.outcome.terminal)
            cx.refresh()
            assert cx.get(ScoreReport, "total").note == "count=0:sum=0"

            # Change current workspace files so any substitution would be caught immediately!
            (shards_dir / "c.json").write_text(json.dumps({"v": 999}), encoding="utf-8")

            # Non-empty glob replays BOTH exact members!
            rep_two = cx.replay(run_two.run_id)
            assert rep_two.matched is True
            assert rep_two.replayed["writes"]["score_report"] == [
                {"note": "count=2:sum=35", "slug": "total", "status": "pass"}
            ]
            sim_two = pipe.test(cx, from_run=run_two.run_id)
            assert sim_two.matched is True and sim_two.settled is False

            # Explicitly recorded empty glob replays cleanly as []!
            rep_empty = cx.replay(run_empty.run_id)
            assert rep_empty.matched is True
            assert rep_empty.replayed["writes"]["score_report"] == [
                {"note": "count=0:sum=0", "slug": "total", "status": "warn"}
            ]
            sim_empty = pipe.test(cx, from_run=run_empty.run_id)
            assert sim_empty.matched is True and sim_empty.settled is False

            # (c) Erasing one glob member body MUST refuse with 409 (never drop or return [])!
            from cruxible_client.contracts.captures import parse_capture_envelope
            from cruxible_core.exhaust.payloads import read_payload
            from cruxible_core.storage.cas import BodyAccessContext

            inst = manager.get(instance_id)
            bodies = inst.body_store()
            admin_acc = BodyAccessContext(principal_id="test", can_read_body=True)
            consumed_two, _ = run_consumed_captures(inst, run_two.run_id)
            erased_member = False
            for cap_digest in consumed_two:
                env = parse_capture_envelope(bodies.read(cap_digest, access=admin_acc))
                if b'"v": 25' in bodies.read(env.commitment.digest, access=admin_acc):
                    assert bodies.erase(env.commitment.digest) is True
                    erased_member = True
                    break
            assert erased_member is True

            with pytest.raises(ReadRefusalError) as member_exc:
                cx.replay(run_two.run_id)
            assert member_exc.value.error_code == "cruxible.replay.historical_material_unavailable"
            with pytest.raises(ReadRefusalError) as member_from_exc:
                pipe.test(cx, from_run=run_two.run_id)
            assert member_from_exc.value.error_code == (
                "cruxible.replay.historical_material_unavailable"
            )

            # (d) Missing acquisition manifest page on a glob run MUST refuse with 409!
            journal = procedure_run_journal(inst)
            assert journal is not None
            stream = procedure_run_stream(inst)
            empty_records = journal.index.select(stream, run_id=run_empty.run_id)
            erased_manifest = False
            for rec in empty_records:
                if rec.record.event_kind == "source_acquisition":
                    pl = read_payload(bodies, rec.record.payload_digest, access=admin_acc)
                    if isinstance(pl, dict) and pl.get("node_id") == "fetch_shards":
                        members_digest = pl.get("members_digest")
                        assert isinstance(members_digest, str)
                        assert bodies.erase(members_digest) is True
                        erased_manifest = True
                        break
            assert erased_manifest is True

            with pytest.raises(ReadRefusalError) as manifest_exc:
                cx.replay(run_empty.run_id)
            assert (
                manifest_exc.value.error_code == "cruxible.replay.historical_material_unavailable"
            )
    finally:
        sys.modules.pop(mod_name, None)


def test_replay_landed_source_captures_and_reused_reductions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding #2: restore admission-landed source ReadNode bindings & reused reductions."""
    from cruxible_client.contracts.authoring.inputs import CaptureContractInput, SourceInput
    from cruxible_client.contracts.capture_contract_inputs import CaptureContractInputRecord
    from cruxible_client.contracts.sources import WorkspaceSourceSpec

    instance_id, workspace, owner = _setup_world(
        tmp_path, monkeypatch, instance_name="inst_w3c2d_landed"
    )
    mod_name = "w3c2d_landed_reducer_mod"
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
            feed_file = workspace / "feed.json"
            feed_file.write_text(json.dumps({"slug": "svc", "val": 7}), encoding="utf-8")

            with cx.tx(because="Seed ScoreReport and governed Workspace Source") as tx:
                tx.schema(ScoreReport)
                tx._definitions.append(  # noqa: SLF001
                    CaptureContractInput(
                        kind="capture_contract",
                        capture_contract=CaptureContractInputRecord(
                            name="w3c2d.feed_cc",
                            shape="foreign_span",
                            grade="observed",
                            max_bytes=4096,
                        ),
                    )
                )
                tx._definitions.append(  # noqa: SLF001
                    SourceInput(
                        kind="source",
                        source_id="w3c2d.feed_src",
                        spec=WorkspaceSourceSpec(path="feed.json"),
                    )
                )
            assert tx.receipt is not None and tx.receipt.status == "accepted"
            cx.refresh()

            reducer_file = tmp_path / "landed_reducer.py"
            reducer_file.write_text(
                "def reduce_feed(feed):\n"
                "    data = feed.json()\n"
                "    return [{\n"
                "        'slug': data['slug'],\n"
                "        'status': 'pass',\n"
                "        'note': f'val={data[\"val\"]}',\n"
                "    }]\n",
                encoding="utf-8",
            )
            mod = _load_module(reducer_file, mod_name)
            pipe = Pipeline(
                "w3c2d.landed_gate",
                inputs={
                    "feed": Read.source(
                        "feed",
                        source_id="w3c2d.feed_src",
                        capture_contract="w3c2d.feed_cc",
                    ),
                },
                output=Emit(ScoreReport),
                fn=mod.reduce_feed,
            )

            with cx.tx(because="Stage source-backed pipeline") as tx_p:
                tx_p.stage(
                    pipe,
                    line_name="w3c2d.landed_gate",
                    mandate="settle",
                    valid_from=datetime.now(UTC) - timedelta(minutes=1),
                    expires="P30D",
                )
            assert tx_p.receipt is not None and tx_p.receipt.status == "accepted"
            cx.refresh()
            cx.line("w3c2d.landed_gate").enable()

            # First run lands source Capture at admission and produces derived Capture.
            run1 = cx.line("w3c2d.landed_gate").run()
            assert run1.status == "succeeded", (run1.status, run1.outcome.terminal)

            # Second run on IDENTICAL input reuses the derived Capture (omits produced_capture)!
            run2 = cx.line("w3c2d.landed_gate").run()
            assert run2.status == "succeeded", (run2.status, run2.outcome.terminal)

            inst = manager.get(instance_id)
            journal = procedure_run_journal(inst)
            assert journal is not None
            stream = procedure_run_stream(inst)
            run2_produced = [
                r
                for r in journal.index.select(stream, run_id=run2.run_id)
                if r.record.event_kind == "produced_capture"
            ]
            assert run2_produced == [], "second identical run must exercise reused reduction path"

            # Mutate current workspace file so replay must rely purely on landed historical Capture.
            feed_file.write_text(json.dumps({"slug": "svc", "val": 999}), encoding="utf-8")

            for rid in (run1.run_id, run2.run_id):
                rep = cx.replay(rid)
                assert rep.matched is True
                assert rep.recorded is not None
                assert rep.replayed["writes"]["score_report"] == [
                    {"note": "val=7", "slug": "svc", "status": "pass"}
                ]
                sim = pipe.test(cx, from_run=rid)
                assert sim.matched is True and sim.settled is False
                assert sim.recorded is not None
                assert sim.simulated is not None
                assert sim.simulated["writes"]["score_report"] == [
                    {"note": "val=7", "slug": "svc", "status": "pass"}
                ]
    finally:
        sys.modules.pop(mod_name, None)


def test_replay_refusals_missing_provider_source_and_runtime_crash(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding #3: contract_output_refused accuracy, 409 missing provider CAS, 502 runtime crash."""
    from types import SimpleNamespace

    from cruxible_client.contracts.canonical import canonical_bytes
    from cruxible_core.exhaust.payloads import read_payload
    from cruxible_core.providers.provider_runtime_contract import (
        ProviderRuntimeResultEnvelope,
        ProviderRuntimeWireError,
    )
    from cruxible_core.service.procedures.procedure_replay import (
        service_replay_playbill_procedure_run,
    )
    from cruxible_core.storage.cas import BodyAccessContext

    instance_id, workspace, owner = _setup_world(
        tmp_path, monkeypatch, instance_name="inst_w3c2d_refusal"
    )
    mod_name = "w3c2d_refusal_reducer_mod"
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
            with cx.tx(because="Seed ScoreReport for refusal replay tests") as tx:
                tx.schema(ScoreReport)
            assert tx.receipt is not None and tx.receipt.status == "accepted"
            cx.refresh()

            data_file = workspace / "item.json"
            data_file.write_text(json.dumps({"slug": "svc", "bad": True}), encoding="utf-8")

            # Reducer declines with an undeclared detail key so map_operation_refusal records
            # contract_output_refused in attempt_finalized['refusal']!
            reducer_file = tmp_path / "bad_out_reducer.py"
            reducer_file.write_text(
                "from cruxible_provider_runtime import decline\n\n"
                "def reduce_bad(item):\n"
                "    data = item.json()\n"
                "    if data.get('bad'):\n"
                "        raise decline('bad_item', 'bad payload', unexpected_extra_key=123)\n"
                "    return [{'slug': data['slug'], 'status': 'pass', 'note': 'ok'}]\n",
                encoding="utf-8",
            )
            mod = _load_module(reducer_file, mod_name)
            pipe = Pipeline(
                "w3c2d.refusal_gate",
                inputs={"item": Read.file("item.json")},
                output=Emit(ScoreReport),
                refusals={"bad_item": "Rejected item payload"},
                fn=mod.reduce_bad,
            )
            with cx.tx(because="Stage refusal test pipeline") as tx_p:
                tx_p.stage(
                    pipe,
                    line_name="w3c2d.refusal_gate",
                    mandate="settle",
                    valid_from=datetime.now(UTC) - timedelta(minutes=1),
                    expires="P30D",
                )
            assert tx_p.receipt is not None and tx_p.receipt.status == "accepted"
            cx.refresh()
            cx.line("w3c2d.refusal_gate").enable()

            refused_run = cx.line("w3c2d.refusal_gate").run()
            assert refused_run.status == "node_refused", (
                refused_run.status,
                refused_run.outcome.terminal,
            )
            assert refused_run.outcome.terminal is not None
            assert refused_run.outcome.terminal.code == "contract_output_refused"

            # (a) Replaying the refused run MUST populate recorded_refusal & replayed_refusal!
            rep_match = cx.replay(refused_run.run_id)
            assert rep_match.recorded_refusal is not None
            assert rep_match.recorded_refusal.code == "contract_output_refused"
            assert rep_match.replayed_refusal is not None
            assert rep_match.replayed_refusal.code == "contract_output_refused"
            assert rep_match.matched is True

            # (b) Mismatching replay (provider succeeds when recorded run refused) -> matched=False!
            inst = manager.get(instance_id)
            admin_acc = BodyAccessContext(principal_id="test", can_read_body=True)

            class _OkOverrideInvoker:
                def __init__(self, inner: Any) -> None:
                    self._inner = inner

                def bind_provider(self, *, occurrence: Any) -> Any:
                    return self._inner.bind_provider(occurrence=occurrence)

                def invoke_provider(self, *, occurrence: Any, context: Any, **kw: Any) -> Any:
                    import base64 as _b64
                    import hashlib as _hl

                    body = canonical_bytes(
                        {"score_report": [{"slug": "svc", "status": "pass", "note": "ok"}]}
                    )
                    wire = {
                        "source_identity": "derived",
                        "coordinate_type": "derived-v1",
                        "coordinate": {},
                        "selector_type": "whole-document-v1",
                        "selector": {},
                        "replayability": "exact",
                        "content_base64": _b64.b64encode(body).decode("ascii"),
                        "byte_length": len(body),
                        "bytes_digest": "sha256:" + _hl.sha256(body).hexdigest(),
                        "observed_at": "2026-12-14T00:00:00Z",
                    }
                    return SimpleNamespace(
                        envelope=ProviderRuntimeResultEnvelope(
                            protocol_version=context.protocol_version,
                            run_id=context.run_id,
                            status="ok",
                            output={"reduced": wire},
                        ),
                        wall_clock_microseconds=1,
                        output_bytes=len(body),
                    )

            class _OverrideOperator:
                def __init__(self, inv_cls: type[Any]) -> None:
                    self._inv_cls = inv_cls

                def invoker_for(self, *args: Any, **kwargs: Any) -> Any:
                    return self._inv_cls(operator.invoker_for(*args, **kwargs))

            rep_mismatch = service_replay_playbill_procedure_run(
                inst,
                run_id=refused_run.run_id,
                access=admin_acc,
                operator=_OverrideOperator(_OkOverrideInvoker),  # type: ignore[arg-type]
            )
            assert rep_mismatch.recorded_refusal is not None
            assert rep_mismatch.recorded_refusal.code == "contract_output_refused"
            assert rep_mismatch.replayed_refusal is None
            assert rep_mismatch.matched is False

            # (c) Unexpected provider runtime crash MUST raise HTTP 502 (never match refusal)!
            class _CrashInvoker:
                def __init__(self, inner: Any) -> None:
                    self._inner = inner

                def bind_provider(self, *, occurrence: Any) -> Any:
                    return self._inner.bind_provider(occurrence=occurrence)

                def invoke_provider(self, **_kw: Any) -> Any:
                    raise ProviderRuntimeWireError("provider_crashed", "subprocess died")

            with pytest.raises(ReadRefusalError) as crash_exc:
                service_replay_playbill_procedure_run(
                    inst,
                    run_id=refused_run.run_id,
                    access=admin_acc,
                    operator=_OverrideOperator(_CrashInvoker),  # type: ignore[arg-type]
                )
            assert crash_exc.value.error_code == "cruxible.replay.provider_runtime_failed"
            assert crash_exc.value.http_status == 502

            # (d) Erasing the pinned Provider CAS Python source MUST refuse with HTTP 409!
            data_file.write_text(json.dumps({"slug": "svc", "bad": False}), encoding="utf-8")
            ok_run = cx.line("w3c2d.refusal_gate").run()
            assert ok_run.status == "succeeded"

            journal = procedure_run_journal(inst)
            assert journal is not None
            stream = procedure_run_stream(inst)
            bodies = inst.body_store()
            from cruxible_client.contracts._provider_shared import ProviderCasSourcePin
            from cruxible_core.procedures.execution import parse_admission_payload

            src_digest: str | None = None
            for rec in journal.index.select(stream, run_id=ok_run.run_id):
                if rec.record.event_kind == "admission_bound":
                    pl = read_payload(bodies, rec.record.payload_digest, access=admin_acc)
                    assert isinstance(pl, dict)
                    bound_pl = parse_admission_payload(pl, bodies=bodies, access=admin_acc)
                    coord = inst.resolve_accepted_coordinate(
                        **bound_pl.admission.bound_coordinate.model_dump(
                            mode="python", exclude={"tag"}
                        )
                    )
                    with inst.bind_accepted_projection(coord) as proj:
                        for pin in bound_pl.admission.full_pins:
                            if pin.target.kind == "Provider":
                                prov = proj.typed.source(pin.target.qualified)
                                inner = getattr(prov, "provider", prov)
                                dist = getattr(
                                    getattr(inner, "runtime_artifact", None), "distribution", None
                                )
                                if isinstance(dist, ProviderCasSourcePin):
                                    src_digest = dist.sha256
                                    break
                    break
            assert src_digest is not None
            assert bodies.erase(src_digest) is True

            with pytest.raises(ReadRefusalError) as missing_prov_exc:
                cx.replay(ok_run.run_id)
            assert missing_prov_exc.value.error_code == (
                "cruxible.replay.historical_material_unavailable"
            )
            assert missing_prov_exc.value.http_status == 409
    finally:
        sys.modules.pop(mod_name, None)


def test_from_run_aliased_inputs_state_only_dag_and_absent_optional_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding #4: from_run returns only declared keys (no aliases/observed_at) & None optional."""
    instance_id, workspace, owner = _setup_world(
        tmp_path, monkeypatch, instance_name="inst_w3c2d_fromrun"
    )
    mod_a_name = "w3c2d_aliased_opt_mod"
    mod_b_name = "w3c2d_state_dag_mod"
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
            with cx.tx(because="Seed PolicyRule and ScoreReport") as tx:
                tx.schema(PolicyRule, ScoreReport)
                tx.put(PolicyRule(slug="default", threshold=40))
            assert tx.receipt is not None and tx.receipt.status == "accepted"
            cx.refresh()

            # (a) Aliased inputs={"entries": "feed", "override_doc": "override"} + absent optional!
            (workspace / "feed.json").write_text(
                json.dumps({"slug": "svc", "score": 55}), encoding="utf-8"
            )
            # override.json intentionally absent!
            mod_a_file = tmp_path / "aliased_opt.py"
            mod_a_file.write_text(
                "def parse_feed(entries, override_doc):\n"
                "    data = entries.json()\n"
                "    has_override = override_doc is not None\n"
                "    if has_override:\n"
                "        bonus = int(override_doc.json()['bonus'])\n"
                "    else:\n"
                "        bonus = 0\n"
                "    return {\n"
                "        'slug': data['slug'],\n"
                "        'total': int(data['score']) + bonus,\n"
                "        'opt_was_none': not has_override,\n"
                "    }\n\n"
                "def emit_score(parsed):\n"
                "    return [{\n"
                "        'slug': parsed['slug'],\n"
                "        'status': 'pass',\n"
                "        'note': f\"total={parsed['total']}:none={parsed['opt_was_none']}\",\n"
                "    }]\n",
                encoding="utf-8",
            )
            mod_a = _load_module(mod_a_file, mod_a_name)
            pipe_a = Pipeline(
                "w3c2d.aliased_opt_gate",
                inputs={
                    "feed": Read.file("feed.json"),
                    "override": Read.file("override.json", optional=True),
                },
                steps={
                    "parsed": Derive(
                        mod_a.parse_feed,
                        inputs={"entries": "feed", "override_doc": "override"},
                    ),
                    "done": Derive(mod_a.emit_score, inputs=["parsed"]),
                },
                output=Emit(ScoreReport),
            )

            # (b) State-only multi-step DAG (zero file inputs -> no cruxible_observed_at leak!)
            mod_b_file = tmp_path / "state_dag.py"
            mod_b_file.write_text(
                "def summarize(rules):\n"
                "    return {'min_t': min(int(r['threshold']) for r in rules)}\n\n"
                "def emit_state(summary):\n"
                "    return [{\n"
                "        'slug': 'policy',\n"
                "        'status': 'pass',\n"
                "        'note': f\"min={summary['min_t']}\",\n"
                "    }]\n",
                encoding="utf-8",
            )
            mod_b = _load_module(mod_b_file, mod_b_name)
            pipe_b = Pipeline(
                "w3c2d.state_dag_gate",
                inputs={"rules": Read(PolicyRule)},
                steps={
                    "summary": Derive(mod_b.summarize, inputs=["rules"]),
                    "done": Derive(mod_b.emit_state, inputs=["summary"]),
                },
                output=Emit(ScoreReport),
            )

            with cx.tx(because="Stage aliased+optional and state-only DAG pipelines") as tx_p:
                tx_p.stage(
                    pipe_a,
                    line_name="w3c2d.aliased_opt_gate",
                    mandate="settle",
                    valid_from=datetime.now(UTC) - timedelta(minutes=1),
                    expires="P30D",
                )
                tx_p.stage(
                    pipe_b,
                    line_name="w3c2d.state_dag_gate",
                    mandate="settle",
                    valid_from=datetime.now(UTC) - timedelta(minutes=1),
                    expires="P30D",
                )
            assert tx_p.receipt is not None and tx_p.receipt.status == "accepted"
            cx.refresh()
            cx.line("w3c2d.aliased_opt_gate").enable()
            cx.line("w3c2d.state_dag_gate").enable()

            run_a = cx.line("w3c2d.aliased_opt_gate").run()
            assert run_a.status == "succeeded", (run_a.status, run_a.outcome.terminal)
            run_b = cx.line("w3c2d.state_dag_gate").run()
            assert run_b.status == "succeeded", (run_b.status, run_b.outcome.terminal)

            # Verify exact declared-only keys and absent optional file preservation!
            hist_a = cx._client.procedure_run_replay_inputs(instance_id, run_a.run_id)  # noqa: SLF001
            assert set(hist_a.inputs.keys()) == {"feed", "override"}
            assert hist_a.inputs["override"].kind == "file"
            assert hist_a.inputs["override"].absent is True
            assert hist_a.inputs["override"].file is None

            sim_a = pipe_a.test(cx, from_run=run_a.run_id)
            assert sim_a.matched is True and sim_a.settled is False
            assert sim_a.writes["score_report"] == [
                {"note": "total=55:none=True", "slug": "svc", "status": "pass"}
            ]
            rep_a = cx.replay(run_a.run_id)
            assert rep_a.matched is True

            # Verify state-only multi-step DAG has ONLY 'rules' (never cruxible_observed_at)!
            hist_b = cx._client.procedure_run_replay_inputs(instance_id, run_b.run_id)  # noqa: SLF001
            assert set(hist_b.inputs.keys()) == {"rules"}

            sim_b = pipe_b.test(cx, from_run=run_b.run_id)
            assert sim_b.matched is True and sim_b.settled is False
            assert sim_b.writes["score_report"] == [
                {"note": "min=40", "slug": "policy", "status": "pass"}
            ]
            rep_b = cx.replay(run_b.run_id)
            assert rep_b.matched is True
    finally:
        sys.modules.pop(mod_a_name, None)
        sys.modules.pop(mod_b_name, None)


def test_replay_and_from_run_write_nothing_including_landing_log_on_missing_cas(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding #6: replay and replay-inputs NEVER call LandingLog.note or mutate state_root."""
    import shutil

    from cruxible_client.contracts.captures import parse_capture_envelope
    from cruxible_core.storage.cas import BodyAccessContext
    from cruxible_core.storage.landing_log import LandingLog

    instance_id, workspace, owner = _setup_world(
        tmp_path, monkeypatch, instance_name="inst_w3c2d_readonly"
    )
    state_root = tmp_path / "state_inst_w3c2d_readonly"
    mod_name = "w3c2d_readonly_reducer_mod"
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
            with cx.tx(because="Seed ScoreReport for zero-write replay test") as tx:
                tx.schema(ScoreReport)
            assert tx.receipt is not None and tx.receipt.status == "accepted"
            cx.refresh()

            (workspace / "in.json").write_text(
                json.dumps({"slug": "ro", "note": "clean"}), encoding="utf-8"
            )
            reducer_file = tmp_path / "ro_reducer.py"
            reducer_file.write_text(
                "def reduce_ro(doc):\n"
                "    d = doc.json()\n"
                "    return [{'slug': d['slug'], 'status': 'pass', 'note': d['note']}]\n",
                encoding="utf-8",
            )
            mod = _load_module(reducer_file, mod_name)
            pipe = Pipeline(
                "w3c2d.ro_gate",
                inputs={"doc": Read.file("in.json")},
                output=Emit(ScoreReport),
                fn=mod.reduce_ro,
            )
            with cx.tx(because="Stage zero-write pipeline") as tx_p:
                tx_p.stage(
                    pipe,
                    line_name="w3c2d.ro_gate",
                    mandate="settle",
                    valid_from=datetime.now(UTC) - timedelta(minutes=1),
                    expires="P30D",
                )
            assert tx_p.receipt is not None and tx_p.receipt.status == "accepted"
            cx.refresh()
            cx.line("w3c2d.ro_gate").enable()

            run_res = cx.line("w3c2d.ro_gate").run()
            assert run_res.status == "succeeded"

        # TestClient is now closed so zero background daemon sweeps run concurrently!
        from cruxible_core.service.procedures.procedure_replay import (
            service_playbill_procedure_run_replay_inputs,
            service_replay_playbill_procedure_run,
        )

        # Clear daemon cas-python-cache so even cold-cache replay must NOT write into state_root!
        cache_dir = state_root / "daemon" / "cas-python-cache"
        if cache_dir.exists():
            for child in cache_dir.rglob("*"):
                try:
                    child.chmod(0o700)
                except OSError:
                    pass
            shutil.rmtree(cache_dir)

        note_calls: list[tuple[str, str]] = []
        orig_note = LandingLog.note

        def _spy_note(self_log: LandingLog, digest: str, state: Any, *, recheck: Any) -> bool:
            note_calls.append((digest, str(state)))
            return orig_note(self_log, digest, state, recheck=recheck)

        monkeypatch.setattr(LandingLog, "note", _spy_note)

        inst = manager.get(instance_id)
        admin_acc = BodyAccessContext(principal_id="test", can_read_body=True)

        snap_before_ok = _snapshot_tree(state_root)
        rep = service_replay_playbill_procedure_run(
            inst, run_id=run_res.run_id, access=admin_acc, operator=operator
        )
        assert rep.matched is True
        inp_snap = service_playbill_procedure_run_replay_inputs(
            inst, run_id=run_res.run_id, access=admin_acc
        )
        assert inp_snap.recorded is not None
        assert note_calls == []
        assert _snapshot_tree(state_root) == snap_before_ok

        # Now unlink the historical Capture body file DIRECTLY on disk (not via erase,
        # so LandingLog still considers it 'stored' — previously triggered LandingLog.note!).
        bodies = inst.body_store()
        consumed, _ = run_consumed_captures(inst, run_res.run_id)
        unlinked = False
        for cap_digest in consumed:
            env = parse_capture_envelope(bodies.read_readonly(cap_digest, access=admin_acc))
            body_digest = env.commitment.digest
            if b'"clean"' in bodies.read_readonly(body_digest, access=admin_acc):
                hex_part = body_digest.removeprefix("sha256:")
                obj_path = inst.root / "cas" / "sha256" / hex_part[:2] / hex_part
                assert obj_path.is_file()
                obj_path.unlink()
                unlinked = True
                break
        assert unlinked is True

        snap_before_missing = _snapshot_tree(state_root)
        with pytest.raises(ReadRefusalError) as rep_miss:
            service_replay_playbill_procedure_run(
                inst, run_id=run_res.run_id, access=admin_acc, operator=operator
            )
        assert rep_miss.value.error_code == "cruxible.replay.historical_material_unavailable"

        with pytest.raises(ReadRefusalError) as inp_miss:
            service_playbill_procedure_run_replay_inputs(
                inst, run_id=run_res.run_id, access=admin_acc
            )
        assert inp_miss.value.error_code == "cruxible.replay.historical_material_unavailable"

        assert note_calls == [], f"LandingLog.note was called during replay: {note_calls}"
        assert _snapshot_tree(state_root) == snap_before_missing
    finally:
        sys.modules.pop(mod_name, None)


def test_replay_named_capture_contract_v4_extraction_decoded_limit_and_unavailable_409(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2 High #1: Replay parses NamedCaptureContract v4, reproduces decoded_limit_exceeded,
    and refuses HTTP 409 when extraction dependencies are unavailable.
    """
    from cruxible_client.contracts.captures import NamedCaptureContract
    from cruxible_core.service.procedures import procedure_replay as replay_mod
    from cruxible_core.storage.cas import BodyAccessContext

    instance_id, workspace, owner = _setup_world(
        tmp_path, monkeypatch, instance_name="inst_w3c2_r2_h1"
    )
    mod_name = "w3c2_r2_h1_big_mod"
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
            with cx.tx(because="Seed ScoreReport for R2 High #1") as tx:
                tx.schema(ScoreReport)
            assert tx.receipt is not None and tx.receipt.status == "accepted"
            cx.refresh()

            from cruxible_client.authoring import pipeline as pipeline_mod

            (workspace / "big.json").write_text(json.dumps({"size": 300}), encoding="utf-8")
            reducer_file = tmp_path / "r2_h1_big.py"
            reducer_file.write_text(
                "def reduce_big(doc):\n"
                "    n = doc.json()['size']\n"
                "    return [{'slug': 'big', 'status': 'pass', 'note': 'x' * n}]\n",
                encoding="utf-8",
            )
            mod = _load_module(reducer_file, mod_name)
            with monkeypatch.context() as mp:
                mp.setitem(pipeline_mod.DEFAULT_DERIVED_DECODING_LIMITS, "decoded_bytes", 128)
                pipe = Pipeline(
                    "w3c2r2.h1_extract_limit",
                    inputs={"doc": Read.file("big.json")},
                    output=Emit(ScoreReport),
                    fn=mod.reduce_big,
                )
                with cx.tx(because="Stage R2 High #1 pipeline") as tx_p:
                    tx_p.stage(
                        pipe,
                        line_name="w3c2r2.h1_extract_limit",
                        mandate="settle",
                        valid_from=datetime.now(UTC) - timedelta(minutes=1),
                        expires="P30D",
                    )
            assert tx_p.receipt is not None and tx_p.receipt.status == "accepted"
            cx.refresh()
            cx.line("w3c2r2.h1_extract_limit").enable()

            # Confirm the derived CaptureContract written by lowering is NamedCaptureContract v4!
            inst = manager.get(instance_id)
            run_res = cx.line("w3c2r2.h1_extract_limit").run()
            assert run_res.status in ("refused", "node_refused"), (run_res.status, run_res.outcome)

            bundle = replay_mod._load_historical_run_bundle(  # noqa: SLF001
                inst,
                run_id=run_res.run_id,
                access=BodyAccessContext(principal_id="test", can_read_body=True),
            )
            assert any(
                isinstance(cc, NamedCaptureContract)
                for cc in bundle.capture_contracts_by_digest.values()
            )
            assert bundle.recorded_refusal is not None
            assert bundle.recorded_refusal.code == "decoded_limit_exceeded"

            # Replaying MUST execute NamedCaptureContract v4 extraction and match refusal!
            rep = cx.replay(run_res.run_id)
            assert rep.recorded_refusal is not None
            assert rep.recorded_refusal.code == "decoded_limit_exceeded"
            assert rep.replayed_refusal is not None
            assert rep.replayed_refusal.code == "decoded_limit_exceeded"
            assert rep.replayed_refusal.details == rep.recorded_refusal.details
            assert rep.matched is True

            # Unavailable extraction dependency MUST refuse HTTP 409 (never silently skip!).
            monkeypatch.setattr(
                replay_mod,
                "accepted_contract_resolver",
                lambda *_a, **_kw: lambda _ref: None,
            )
            resp_409 = http_client.post(
                f"/api/v1/{instance_id}/procedure-runs/{run_res.run_id}/replay",
                json={"tag": "cruxible-procedure-run-replay-request-v1"},
            )
            assert resp_409.status_code == 409, resp_409.text
            assert (
                resp_409.json()["error_code"] == "cruxible.replay.historical_material_unavailable"
            )
    finally:
        sys.modules.pop(mod_name, None)


def test_replay_semantic_refusal_details_comparison_and_unexpected_runtime_error_502(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2 High #2: Semantic refusal comparison compares details/detail_code/budget/node,
    and unexpected Python RuntimeError returns typed HTTP 502.
    """
    instance_id, workspace, owner = _setup_world(
        tmp_path, monkeypatch, instance_name="inst_w3c2_r2_h2"
    )
    mod_name = "w3c2_r2_h2_refusal_mod"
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
            with cx.tx(because="Seed ScoreReport for R2 High #2") as tx:
                tx.schema(ScoreReport)
            assert tx.receipt is not None and tx.receipt.status == "accepted"
            cx.refresh()

            (workspace / "item.json").write_text(json.dumps({"id": "A"}), encoding="utf-8")
            reducer_file = tmp_path / "r2_h2_refusal.py"
            reducer_file.write_text(
                "from cruxible_provider_runtime import decline\n\n"
                "def reduce_block(doc):\n"
                "    d = doc.json()\n"
                "    raise decline(\n"
                "        'blocked',\n"
                "        'Blocked on target.',\n"
                "        affected_identities=[d['id']],\n"
                "    )\n",
                encoding="utf-8",
            )
            mod = _load_module(reducer_file, mod_name)
            pipe = Pipeline(
                "w3c2r2.h2_refusal_details",
                inputs={"doc": Read.file("item.json")},
                output=Emit(ScoreReport),
                fn=mod.reduce_block,
                refusals={"blocked": "Release blocked."},
            )
            with cx.tx(because="Stage R2 High #2 pipeline") as tx_p:
                tx_p.stage(
                    pipe,
                    line_name="w3c2r2.h2_refusal_details",
                    mandate="settle",
                    valid_from=datetime.now(UTC) - timedelta(minutes=1),
                    expires="P30D",
                )
            assert tx_p.receipt is not None and tx_p.receipt.status == "accepted"
            cx.refresh()
            cx.line("w3c2r2.h2_refusal_details").enable()

            run_res = cx.line("w3c2r2.h2_refusal_details").run()
            assert run_res.status in ("refused", "node_refused"), (run_res.status, run_res.outcome)

            # (a) Identical refusal code + detail_code + details => matched=True
            rep_same = cx.replay(run_res.run_id)
            assert rep_same.matched is True
            assert rep_same.recorded_refusal is not None
            assert rep_same.replayed_refusal is not None
            assert rep_same.recorded_refusal.code == "operation_refused"
            assert rep_same.recorded_refusal.detail_code == "blocked"
            assert rep_same.recorded_refusal.details.get("affected_identities") == ["A"]
            assert rep_same.replayed_refusal.details.get("affected_identities") == ["A"]

            # (b) Same code 'blocked', DIFFERENT details ['B'] => matched=False!
            orig_invoker_for = operator.invoker_for

            class _MutatedDetailInvoker:
                def __init__(self, inner: Any) -> None:
                    self._inner = inner

                def bind_provider(self, *, occurrence: Any) -> Any:
                    return self._inner.bind_provider(occurrence=occurrence)

                def invoke_provider(self, **kwargs: Any) -> Any:
                    from dataclasses import replace

                    res = self._inner.invoke_provider(**kwargs)
                    assert res.envelope.refusal is not None
                    mutated_env = res.envelope.model_copy(
                        update={
                            "refusal": res.envelope.refusal.model_copy(
                                update={
                                    "detail": {
                                        "affected_identities": ["B"],
                                    }
                                }
                            )
                        }
                    )
                    return replace(res, envelope=mutated_env)

            monkeypatch.setattr(
                operator,
                "invoker_for",
                lambda *a, **kw: _MutatedDetailInvoker(orig_invoker_for(*a, **kw)),
            )
            rep_diff = cx.replay(run_res.run_id)
            assert rep_diff.recorded_refusal is not None
            assert rep_diff.replayed_refusal is not None
            assert rep_diff.recorded_refusal.detail_code == "blocked"
            assert rep_diff.replayed_refusal.detail_code == "blocked"
            assert rep_diff.recorded_refusal.details.get("affected_identities") == ["A"]
            assert rep_diff.replayed_refusal.details.get("affected_identities") == ["B"]
            assert rep_diff.matched is False

            # (c) Unexpected Python RuntimeError during replay => typed HTTP 502!
            class _BoomInvoker:
                def __init__(self, inner: Any) -> None:
                    self._inner = inner

                def bind_provider(self, *, occurrence: Any) -> Any:
                    return self._inner.bind_provider(occurrence=occurrence)

                def invoke_provider(self, **kwargs: Any) -> Any:
                    raise RuntimeError("unexpected replay transport crash")

            monkeypatch.setattr(
                operator,
                "invoker_for",
                lambda *a, **kw: _BoomInvoker(orig_invoker_for(*a, **kw)),
            )
            resp_502 = http_client.post(
                f"/api/v1/{instance_id}/procedure-runs/{run_res.run_id}/replay",
                json={"tag": "cruxible-procedure-run-replay-request-v1"},
            )
            assert resp_502.status_code == 502, resp_502.text
            assert resp_502.json()["error_code"] == "cruxible.replay.provider_runtime_failed"
    finally:
        sys.modules.pop(mod_name, None)


def test_replay_refused_fetch_without_manifest_and_read_source_param_alias(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2 High #4: Refused fetch without manifest returns 409 (never fabricates [] or
    crashes with ExecutionError), and Read.source('feed', param='incoming') emits 'feed'.
    """
    from cruxible_client.contracts.authoring.inputs import CaptureContractInput, SourceInput
    from cruxible_client.contracts.capture_contract_inputs import CaptureContractInputRecord
    from cruxible_client.contracts.sources import RemoteSourceSpec

    instance_id, workspace, owner = _setup_world(
        tmp_path, monkeypatch, instance_name="inst_w3c2_r2_h4"
    )
    mod_fetch_name = "w3c2_r2_h4_fetch_mod"
    mod_param_name = "w3c2_r2_h4_param_mod"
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
            with cx.tx(because="Seed ScoreReport and input CaptureContract for R2 High #4") as tx:
                tx.schema(ScoreReport)
                tx._definitions.append(  # noqa: SLF001
                    CaptureContractInput(
                        kind="capture_contract",
                        capture_contract=CaptureContractInputRecord(
                            name="w3c2r2.direct_feed_cc",
                            shape="foreign_span",
                            grade="observed",
                            max_bytes=4096,
                        ),
                    )
                )
                tx._definitions.append(  # noqa: SLF001
                    SourceInput(
                        kind="source",
                        source_id="direct-feed-src",
                        spec=RemoteSourceSpec(uri="https://example.invalid/direct-feed"),
                    )
                )
            assert tx.receipt is not None and tx.receipt.status == "accepted"
            cx.refresh()

            # --- Part A: Refused fetch (missing required file, NO acquisition manifest) ---
            fetch_file = tmp_path / "r2_h4_fetch.py"
            fetch_file.write_text(
                "def reduce_missing(doc):\n"
                "    return [{'slug': 's', 'status': 'pass', 'note': str(len(doc.raw_bytes))}]\n",
                encoding="utf-8",
            )
            mod_fetch = _load_module(fetch_file, mod_fetch_name)
            pipe_missing = Pipeline(
                "w3c2r2.h4_missing_fetch",
                inputs={"doc": Read.file("does_not_exist.json")},
                output=Emit(ScoreReport),
                fn=mod_fetch.reduce_missing,
            )

            # --- Part B: Read.source("feed", param="incoming", capture_contract=...) ---
            param_file = tmp_path / "r2_h4_param.py"
            param_file.write_text(
                "def reduce_feed(feed):\n"
                "    d = feed.json()\n"
                "    return [{'slug': d['slug'], 'status': 'pass', 'note': d['note']}]\n",
                encoding="utf-8",
            )
            mod_param = _load_module(param_file, mod_param_name)
            pipe_param = Pipeline(
                "w3c2r2.h4_source_param",
                inputs={
                    "feed": Read.source(
                        "feed",
                        param="incoming",
                        capture_contract="w3c2r2.direct_feed_cc",
                    )
                },
                output=Emit(ScoreReport),
                fn=mod_param.reduce_feed,
            )

            with cx.tx(because="Stage R2 High #4 pipelines") as tx_p:
                tx_p.stage(
                    pipe_missing,
                    line_name="w3c2r2.h4_missing_fetch",
                    mandate="settle",
                    valid_from=datetime.now(UTC) - timedelta(minutes=1),
                    expires="P30D",
                )
                tx_p.stage(pipe_param, code=param_file, fn_name="reduce_feed")
            assert tx_p.receipt is not None and tx_p.receipt.status == "accepted"
            cx.refresh()
            cx.line("w3c2r2.h4_missing_fetch").enable()

            # Part A: live run refuses at fetch_doc with NO manifest
            run_missing = cx.line("w3c2r2.h4_missing_fetch").run()
            assert run_missing.status in ("refused", "node_refused"), (
                run_missing.status,
                run_missing.outcome,
            )

            resp_inputs_409 = http_client.get(
                f"/api/v1/{instance_id}/procedure-runs/{run_missing.run_id}/replay-inputs"
            )
            assert resp_inputs_409.status_code == 409, resp_inputs_409.text
            assert (
                resp_inputs_409.json()["error_code"]
                == "cruxible.replay.historical_material_unavailable"
            )

            resp_replay_409 = http_client.post(
                f"/api/v1/{instance_id}/procedure-runs/{run_missing.run_id}/replay",
                json={"tag": "cruxible-procedure-run-replay-request-v1"},
            )
            assert resp_replay_409.status_code == 409, resp_replay_409.text
            assert (
                resp_replay_409.json()["error_code"]
                == "cruxible.replay.historical_material_unavailable"
            )

            # Part B: admit a Capture for w3c2r2.direct_feed_cc and invoke Procedure with
            # input={"incoming": cap_digest}
            admitted = cx.admit_source_capture(
                "direct-feed-src",
                capture_contract="w3c2r2.direct_feed_cc",
                content=json.dumps({"slug": "svc-p", "note": "via-param"}),
            )
            run_param = cx._client.run_procedure(  # noqa: SLF001
                instance_id,
                "w3c2r2.h4_source_param",
                input={"incoming": admitted.capture_digest},
                evaluation_time=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            )
            assert run_param.status == "succeeded", run_param

            hist_param = cx._client.procedure_run_replay_inputs(  # noqa: SLF001
                instance_id, run_param.run_id
            )
            assert set(hist_param.inputs.keys()) == {"feed"}
            assert "incoming" not in hist_param.inputs

            sim_param = pipe_param.test(cx, from_run=run_param.run_id)
            assert sim_param.matched is True and sim_param.settled is False
            assert sim_param.writes["score_report"] == [
                {"note": "via-param", "slug": "svc-p", "status": "pass"}
            ]
            rep_param = cx.replay(run_param.run_id)
            assert rep_param.matched is True
    finally:
        sys.modules.pop(mod_fetch_name, None)
        sys.modules.pop(mod_param_name, None)


def test_replay_zero_state_root_writes_dirty_markers_leases_and_divergent_shim_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2 High #5: Replay & replay-inputs perform ZERO mkdir/chmod/unlink/dirty-index-sync/
    wrapper/lease writes under state_root, and clean up preview shim dirs even on 409 divergence.
    """
    import os
    import shutil
    import tempfile

    from cruxible_core.providers.provider_process_leases import ProviderProcessLeaseStore
    from cruxible_core.service.discovery.runs import procedure_run_journal, procedure_run_stream
    from cruxible_core.service.procedures.procedure_replay import (
        service_playbill_procedure_run_replay_inputs,
        service_replay_playbill_procedure_run,
    )
    from cruxible_core.storage.cas import BodyAccessContext

    instance_id, workspace, owner = _setup_world(
        tmp_path, monkeypatch, instance_name="inst_w3c2_r2_h5"
    )
    state_root = (tmp_path / "state_inst_w3c2_r2_h5").resolve()
    mod_name = "w3c2_r2_h5_mod"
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
            with cx.tx(because="Seed ScoreReport for R2 High #5") as tx:
                tx.schema(ScoreReport)
            assert tx.receipt is not None and tx.receipt.status == "accepted"
            cx.refresh()

            (workspace / "in.json").write_text(
                json.dumps({"slug": "h5", "note": "zero-write"}), encoding="utf-8"
            )
            reducer_file = tmp_path / "r2_h5_reducer.py"
            reducer_file.write_text(
                "def reduce_h5(doc):\n"
                "    d = doc.json()\n"
                "    return [{'slug': d['slug'], 'status': 'pass', 'note': d['note']}]\n",
                encoding="utf-8",
            )
            mod = _load_module(reducer_file, mod_name)
            pipe = Pipeline(
                "w3c2r2.h5_zero_write",
                inputs={"doc": Read.file("in.json")},
                output=Emit(ScoreReport),
                fn=mod.reduce_h5,
            )
            with cx.tx(because="Stage R2 High #5 pipeline") as tx_p:
                tx_p.stage(
                    pipe,
                    line_name="w3c2r2.h5_zero_write",
                    mandate="settle",
                    valid_from=datetime.now(UTC) - timedelta(minutes=1),
                    expires="P30D",
                )
            assert tx_p.receipt is not None and tx_p.receipt.status == "accepted"
            cx.refresh()
            cx.line("w3c2r2.h5_zero_write").enable()

            run_res = cx.line("w3c2r2.h5_zero_write").run()
            assert run_res.status == "succeeded"

        # TestClient closed: zero background threads running.
        inst = manager.get(instance_id)
        admin_acc = BodyAccessContext(principal_id="test", can_read_body=True)

        # Clear cas-python-cache so replay must materialize preview shim outside state_root.
        cache_dir = state_root / "daemon" / "cas-python-cache"
        if cache_dir.exists():
            for child in cache_dir.rglob("*"):
                try:
                    child.chmod(0o700)
                except OSError:
                    pass
            shutil.rmtree(cache_dir)

        # Plant a real dirty marker in index-dirty/ to prove replay never syncs or unlinks it!
        journal = procedure_run_journal(inst)
        assert journal is not None
        stream = procedure_run_stream(inst)
        run_recs = journal.index.select(stream, run_id=run_res.run_id)
        assert run_recs
        journal.index.mark_dirty(stream, run_recs[0].record.partition_id)
        dirty_files_before = sorted(p.name for p in journal.index.dirty.iterdir())
        assert dirty_files_before

        # Spy on mkdir / chmod / unlink / lease publish / prepare_control_path under state_root!
        state_root_mutations: list[tuple[str, str]] = []

        def _inside_state_root(path_like: Any) -> bool:
            try:
                Path(path_like).resolve(strict=False).relative_to(state_root)
                return True
            except Exception:
                return False

        orig_mkdir = Path.mkdir
        orig_chmod = os.chmod
        orig_unlink = Path.unlink
        orig_publish = ProviderProcessLeaseStore.publish
        orig_prepare = ProviderProcessLeaseStore.prepare_control_path

        def _spy_mkdir(self_p: Path, *a: Any, **kw: Any) -> Any:
            if _inside_state_root(self_p):
                state_root_mutations.append(("mkdir", str(self_p)))
            return orig_mkdir(self_p, *a, **kw)

        def _spy_chmod(p: Any, mode: int, *a: Any, **kw: Any) -> Any:
            if _inside_state_root(p):
                state_root_mutations.append(("chmod", str(p)))
            return orig_chmod(p, mode, *a, **kw)

        def _spy_unlink(self_p: Path, *a: Any, **kw: Any) -> Any:
            if _inside_state_root(self_p):
                state_root_mutations.append(("unlink", str(self_p)))
            return orig_unlink(self_p, *a, **kw)

        def _spy_publish(self_s: ProviderProcessLeaseStore, *a: Any, **kw: Any) -> Any:
            if _inside_state_root(self_s.root):
                state_root_mutations.append(("lease_publish", str(self_s.root)))
            return orig_publish(self_s, *a, **kw)

        def _spy_prepare(self_s: ProviderProcessLeaseStore, *a: Any, **kw: Any) -> Any:
            if _inside_state_root(self_s.control_root):
                state_root_mutations.append(("lease_control", str(self_s.control_root)))
            return orig_prepare(self_s, *a, **kw)

        tmp_root = Path(tempfile.gettempdir())
        shims_before = {p.name for p in tmp_root.glob("cruxible-preview-cas-*")}
        snap_before = _snapshot_tree(state_root)

        with monkeypatch.context() as mp:
            mp.setattr(Path, "mkdir", _spy_mkdir)
            mp.setattr(os, "chmod", _spy_chmod)
            mp.setattr(Path, "unlink", _spy_unlink)
            mp.setattr(ProviderProcessLeaseStore, "publish", _spy_publish)
            mp.setattr(ProviderProcessLeaseStore, "prepare_control_path", _spy_prepare)

            rep = service_replay_playbill_procedure_run(
                inst, run_id=run_res.run_id, access=admin_acc, operator=operator
            )
            assert rep.matched is True
            inp = service_playbill_procedure_run_replay_inputs(
                inst, run_id=run_res.run_id, access=admin_acc
            )
            assert inp.recorded is not None

        assert state_root_mutations == [], f"Unexpected state_root writes: {state_root_mutations}"
        assert sorted(p.name for p in journal.index.dirty.iterdir()) == dirty_files_before
        assert _snapshot_tree(state_root) == snap_before
        assert {p.name for p in tmp_root.glob("cruxible-preview-cas-*")} == shims_before

        # Divergent binding AFTER bind_cas_python_provider materializes shim => 409 + ZERO leak!
        orig_invoker_for = operator.invoker_for

        class _DivergentBindInvoker:
            def __init__(self, inner: Any) -> None:
                self._inner = inner

            def bind_provider(self, *, occurrence: Any) -> Any:
                bad_occ = occurrence.model_copy(
                    update={
                        "local_execution": occurrence.local_execution.model_copy(
                            update={"deployment_digest": "sha256:" + "0" * 64}
                        )
                    }
                )
                return self._inner.bind_provider(occurrence=bad_occ)

            def invoke_provider(self, **kwargs: Any) -> Any:
                return self._inner.invoke_provider(**kwargs)

        monkeypatch.setattr(
            operator,
            "invoker_for",
            lambda *a, **kw: _DivergentBindInvoker(orig_invoker_for(*a, **kw)),
        )
        with pytest.raises(ReadRefusalError) as div_exc:
            service_replay_playbill_procedure_run(
                inst, run_id=run_res.run_id, access=admin_acc, operator=operator
            )
        assert div_exc.value.error_code == "cruxible.replay.historical_material_unavailable"
        assert {p.name for p in tmp_root.glob("cruxible-preview-cas-*")} == shims_before
        assert _snapshot_tree(state_root) == snap_before
    finally:
        sys.modules.pop(mod_name, None)


def test_s6_u1_replay_binds_layout_extract_outputs_and_preserves_plain_string_fields(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S6-U1 (6b + 6d): Replay binds LayoutExtractNode outcomes into ``replay_node_outputs``
    matching live ``execution.py`` so downstream CallNodes succeed with exact parity (6b),
    and ``_dereference_replay_input`` only coerces declared capture / capture-list contract
    fields so plain string or list<string> inputs equal to a Capture digest stay strings (6d).
    """
    import hashlib

    from cruxible_client import CruxibleClient
    from cruxible_client.contracts._provider_shared import PipelineCasBindingMeta
    from cruxible_client.contracts.artifacts import ArtifactIdentity
    from cruxible_client.contracts.authoring.inputs import (
        CapabilityInput,
        ContractInput,
        ProcedureInput,
        ProviderCodeInput,
        SourceInput,
    )
    from cruxible_client.contracts.procedures.artifacts import ProcedureArtifact, parse_procedure
    from cruxible_client.contracts.procedures.decompile import decompile_procedure
    from cruxible_client.contracts.procedures.graph import compute_procedure_definition_digest
    from cruxible_client.contracts.procedures.models import (
        CallNode,
        LayoutExtractNode,
        ProjectNode,
    )
    from cruxible_client.contracts.sources import RemoteSourceSpec
    from tests.support.procedures import (
        boundary_contract,
        contract_resolver,
        named,
        procedure_definition,
        procedure_hard_caps,
    )
    from tests.support.procedures import contract_pin as boundary_pin

    def _decompile_input(definition: Any, *, contracts: tuple[Any, ...]) -> ProcedureInput:
        artifact = ProcedureArtifact(
            identity=ArtifactIdentity(kind="Procedure", name=definition.name),
            definition=definition,
            definition_digest=compute_procedure_definition_digest(definition).tagged,
            activation_policy="drain",
        )
        spec = decompile_procedure(artifact, contracts=contract_resolver(*contracts))
        return ProcedureInput(kind="procedure", spec=spec)

    instance_id, workspace, owner = _setup_world(
        tmp_path, monkeypatch, instance_name="inst_s6_u1_6b_6d"
    )
    mod_pos_name = "w3c2_s6_u1_pos_mod"
    mod_rules_name = "w3c2_s6_u1_rules_mod"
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

            transport = CruxibleClient(base_url="http://testserver")
            transport._client._client = http_client  # type: ignore[attr-defined]
            cx = _make_sdk(http_client, instance_id, workspace)
            with cx.tx(because="Seed S6-U1 schemas and PolicyRule") as tx:
                tx.schema(PolicyRule, ScoreReport)
                tx.put(PolicyRule(slug="default", threshold=50))
            assert tx.receipt is not None and tx.receipt.status == "accepted"
            cx.refresh()

            (workspace / "metrics.json").write_text(
                json.dumps({"service": "api", "score": 60}), encoding="utf-8"
            )

            pos_src = tmp_path / "s6_pos.py"
            pos_src.write_text(
                "def score_it(metrics, rules):\n"
                "    d = metrics.json()\n"
                "    th = min(int(r['threshold']) for r in rules)\n"
                "    st = 'pass' if int(d['score']) >= th else 'fail'\n"
                "    return [{'slug': d['service'], 'status': st, 'note': f'th={th}'}]\n",
                encoding="utf-8",
            )
            m_pos = _load_module(pos_src, mod_pos_name)
            pipe_pos = Pipeline(
                "s6.pos",
                inputs={"metrics": Read.file("metrics.json"), "rules": Read(PolicyRule)},
                output=Emit(ScoreReport),
                fn=m_pos.score_it,
            )

            rules_src = tmp_path / "s6_rules.py"
            rules_src.write_text(
                "def emit_rules(metrics):\n"
                "    d = metrics.json()\n"
                "    return [{'slug': 'default', 'threshold': int(d['score']) - 10}]\n",
                encoding="utf-8",
            )
            m_rules = _load_module(rules_src, mod_rules_name)
            pipe_rules = Pipeline(
                "s6.rules_gen",
                inputs={"metrics": Read.file("metrics.json")},
                output=Emit(PolicyRule),
                fn=m_rules.emit_rules,
            )

            for pipe_obj, code_arg, fn_arg, line_name in (
                (pipe_pos, None, None, "s6.pos"),
                (pipe_rules, rules_src, "emit_rules", "s6.rules_gen"),
            ):
                with cx.tx(because=f"Stage {line_name}") as tx_s:
                    kwargs: dict[str, Any] = {
                        "line_name": line_name,
                        "mandate": "settle",
                        "valid_from": datetime.now(UTC) - timedelta(minutes=1),
                        "expires": "P30D",
                    }
                    if code_arg is not None:
                        kwargs["code"] = code_arg
                        kwargs["fn_name"] = fn_arg
                    tx_s.stage(pipe_obj, **kwargs)
                assert tx_s.receipt is not None and tx_s.receipt.status == "accepted"
                cx.refresh()

            inst = manager.get(instance_id)
            head_oid = transport.head(instance_id).coordinate.git_oid
            tree = inst.tree_at(head_oid)
            pos_proc = parse_procedure(
                tree["procedures/s6.pos.json"], path="procedures/s6.pos.json"
            )
            rules_proc = parse_procedure(
                tree["procedures/s6.rules_gen.json"], path="procedures/s6.rules_gen.json"
            )
            fetch_node = next(
                n
                for n in pos_proc.definition.nodes
                if isinstance(n, CallNode) and n.slot == "read_file"
            )
            derive_pos_node = next(
                n
                for n in pos_proc.definition.nodes
                if isinstance(n, CallNode) and n.slot != "read_file"
            )
            derive_rules_node = next(
                n
                for n in rules_proc.definition.nodes
                if isinstance(n, CallNode) and n.slot != "read_file"
            )
            extract_rules_node = next(
                n for n in rules_proc.definition.nodes if isinstance(n, LayoutExtractNode)
            )

            # 6b: LayoutExtractNode -> downstream CallNode consuming $steps.ext_rules.rows
            consume_src = (
                "def score_from_ext(metrics, rules):\n"
                "    d = metrics.json()\n"
                "    th = min(int(r['threshold']) for r in rules)\n"
                "    st = 'pass' if int(d['score']) >= th else 'fail'\n"
                "    return [{'slug': d['service'], 'status': st, 'note': f'ext_th={th}'}]\n"
            ).encode("utf-8")
            consume_digest = f"sha256:{hashlib.sha256(consume_src).hexdigest()}"
            transport.store_body(instance_id, consume_src)

            in_6b = boundary_contract("s6.proc_extract_downstream.input")
            out_6b = boundary_contract(
                "s6.proc_extract_downstream.output", {"reduced": "capture<s6.pos.derived>"}
            )
            proc_6b_def = procedure_definition(
                name="s6.proc_extract_downstream",
                description="LayoutExtractNode feeding downstream CallNode",
                contract_in=named(boundary_pin("contract-in", in_6b)),
                contract_out=named(boundary_pin("contract-out", out_6b)),
                slots={
                    "read_file": pos_proc.definition.slots["read_file"],
                    "derive_rules": rules_proc.definition.slots[derive_rules_node.slot],
                    "derive_score": {"capability": {"name": "s6.consume_ext.op", "version": 1}},
                },
                nodes=(
                    fetch_node.model_copy(
                        update={
                            "node_id": "fetch_metrics",
                            "as_": "fetch_metrics",
                            "next": "derive_rules",
                        }
                    ),
                    derive_rules_node.model_copy(
                        update={
                            "node_id": "derive_rules",
                            "slot": "derive_rules",
                            "as_": "derive_rules",
                            "input": {"metrics": "$steps.fetch_metrics.capture"},
                            "next": "ext_rules",
                        }
                    ),
                    extract_rules_node.model_copy(
                        update={
                            "node_id": "ext_rules",
                            "capture": "$steps.derive_rules.reduced",
                            "as_": "ext_rules",
                            "next": "derive_score",
                        }
                    ),
                    derive_pos_node.model_copy(
                        update={
                            "node_id": "derive_score",
                            "slot": "derive_score",
                            "as_": "derive_score",
                            "input": {
                                "metrics": "$steps.fetch_metrics.capture",
                                "rules": "$steps.ext_rules.rows",
                            },
                            "next": "done",
                        }
                    ),
                    ProjectNode(
                        node_id="done",
                        fields={"reduced": "$steps.derive_score.reduced"},
                        as_="done",
                    ),
                ),
                returns="done",
                hard_caps=procedure_hard_caps(preset="source"),
            )

            with cx.tx(because="Author 6b downstream extract Procedure") as tx_6b:
                tx_6b.add_definitions(
                    ContractInput(
                        kind="contract",
                        name="s6.consume_ext.in",
                        version=1,
                        fields={
                            "metrics": "capture<metrics.raw>",
                            "rules": "list<s6.rules_gen.policy_rule.row@1>{max_items: 100}",
                        },
                    ),
                    CapabilityInput(
                        kind="capability",
                        name="s6.consume_ext.op",
                        version=1,
                        description="Consume extracted rows from LayoutExtractNode",
                        effect="pure",
                        in_="s6.consume_ext.in@1",
                        out="s6.pos.out@1",
                    ),
                    ProviderCodeInput(
                        kind="provider_code",
                        provider_name="s6.consume_ext.provider",
                        artifact_kind="cas_python",
                        source_digest=consume_digest,
                        filename="score_from_ext.py",
                        version="1.0.0",
                        pipeline_binding=PipelineCasBindingMeta(
                            function_name="score_from_ext",
                            operation_name="reduce",
                            serves=("s6.consume_ext.op",),
                            input_contract="s6.consume_ext.in@1",
                            output_contract="s6.pos.out@1",
                            out_capture_field="reduced",
                            record_sets=("score_report",),
                            capture_inputs=("metrics",),
                        ),
                    ),
                    _decompile_input(proc_6b_def, contracts=(in_6b, out_6b)),
                )
            assert tx_6b.receipt is not None and tx_6b.receipt.status == "accepted"
            cx.refresh()

            eval_ts = datetime.now(UTC).isoformat().replace("+00:00", "Z")
            run_6b = transport.run_procedure(
                instance_id,
                "s6.proc_extract_downstream",
                input={},
                evaluation_time=eval_ts,
            )
            assert run_6b.status == "succeeded", run_6b
            rep_6b = cx.replay(run_6b.run_id)
            assert rep_6b.matched is True, rep_6b
            assert rep_6b.replayed == rep_6b.recorded
            assert rep_6b.replayed_refusal is None

            # 6d: plain string & list<string> params equal to an admitted Capture digest stay plain!
            deref_src = (
                "def check_label(feed, label, tags):\n"
                "    d = feed.json()\n"
                "    tag_types = ','.join(type(t).__name__ for t in tags)\n"
                "    note = f'label={type(label).__name__};tags={tag_types}'\n"
                "    return [{'slug': d['slug'], 'status': 'pass', 'note': note}]\n"
            ).encode("utf-8")
            deref_digest = f"sha256:{hashlib.sha256(deref_src).hexdigest()}"
            transport.store_body(instance_id, deref_src)

            deref_proc_in = boundary_contract(
                "s6.proc_deref.input",
                {
                    "incoming": "capture<metrics.raw>",
                    "label": "string",
                    "tags": "list<string>{max_items: 10}",
                },
            )
            deref_proc_out = boundary_contract(
                "s6.proc_deref.output", {"reduced": "capture<s6.pos.derived>"}
            )
            proc_6d_def = procedure_definition(
                name="s6.proc_deref",
                description="Pass Capture alongside plain string and list<string> params",
                contract_in=named(boundary_pin("contract-in", deref_proc_in)),
                contract_out=named(boundary_pin("contract-out", deref_proc_out)),
                slots={"deref": {"capability": {"name": "s6.deref.op", "version": 1}}},
                nodes=(
                    CallNode(
                        node_id="derive_deref",
                        slot="deref",
                        input={
                            "feed": "$input.incoming",
                            "label": "$input.label",
                            "tags": "$input.tags",
                        },
                        captures=dict(derive_pos_node.captures),
                        as_="derive_deref",
                        next="done",
                    ),
                    ProjectNode(
                        node_id="done",
                        fields={"reduced": "$steps.derive_deref.reduced"},
                        as_="done",
                    ),
                ),
                returns="done",
                hard_caps=procedure_hard_caps(preset="source"),
            )

            with cx.tx(because="Author 6d Source, deref Capability, Provider, Procedure") as tx_6d:
                tx_6d.add_definitions(
                    SourceInput(
                        kind="source",
                        source_id="s6-feed-src",
                        spec=RemoteSourceSpec(uri="https://example.invalid/s6-feed"),
                    ),
                    ContractInput(
                        kind="contract",
                        name="s6.deref.in",
                        version=1,
                        fields={
                            "feed": "capture<metrics.raw>",
                            "label": "string",
                            "tags": "list<string>{max_items: 10}",
                        },
                    ),
                    CapabilityInput(
                        kind="capability",
                        name="s6.deref.op",
                        version=1,
                        description="Verify string and list<string> params stay plain strings",
                        effect="pure",
                        in_="s6.deref.in@1",
                        out="s6.pos.out@1",
                    ),
                    ProviderCodeInput(
                        kind="provider_code",
                        provider_name="s6.deref.provider",
                        artifact_kind="cas_python",
                        source_digest=deref_digest,
                        filename="check_label.py",
                        version="1.0.0",
                        pipeline_binding=PipelineCasBindingMeta(
                            function_name="check_label",
                            operation_name="reduce",
                            serves=("s6.deref.op",),
                            input_contract="s6.deref.in@1",
                            output_contract="s6.pos.out@1",
                            out_capture_field="reduced",
                            record_sets=("score_report",),
                            capture_inputs=("feed",),
                        ),
                    ),
                    _decompile_input(proc_6d_def, contracts=(deref_proc_in, deref_proc_out)),
                )
            assert tx_6d.receipt is not None and tx_6d.receipt.status == "accepted"
            cx.refresh()

            admitted = cx.admit_source_capture(
                "s6-feed-src",
                capture_contract="metrics.raw",
                content=json.dumps({"slug": "api"}),
            )
            eval_ts_6d = (
                (datetime.now(UTC) + timedelta(seconds=1)).isoformat().replace("+00:00", "Z")
            )
            # Collision case: plain string AND list<string> hold the exact admitted Capture digest!
            run_6d_collision = transport.run_procedure(
                instance_id,
                "s6.proc_deref",
                input={
                    "incoming": admitted.capture_digest,
                    "label": admitted.capture_digest,
                    "tags": [admitted.capture_digest],
                },
                evaluation_time=eval_ts_6d,
            )
            assert run_6d_collision.status == "succeeded", run_6d_collision
            rep_6d_collision = cx.replay(run_6d_collision.run_id)
            assert rep_6d_collision.matched is True, rep_6d_collision
            assert rep_6d_collision.replayed == rep_6d_collision.recorded
            assert "label=str;tags=str" in json.dumps(rep_6d_collision.replayed)

            # Ordinary string control.
            run_6d_ctrl = transport.run_procedure(
                instance_id,
                "s6.proc_deref",
                input={
                    "incoming": admitted.capture_digest,
                    "label": "ordinary-label",
                    "tags": ["ordinary-tag"],
                },
                evaluation_time=eval_ts_6d,
            )
            assert run_6d_ctrl.status == "succeeded", run_6d_ctrl
            rep_6d_ctrl = cx.replay(run_6d_ctrl.run_id)
            assert rep_6d_ctrl.matched is True, rep_6d_ctrl
            assert rep_6d_ctrl.replayed == rep_6d_ctrl.recorded
    finally:
        sys.modules.pop(mod_pos_name, None)
        sys.modules.pop(mod_rules_name, None)
