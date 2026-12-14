"""W3C-2 Deliverable A: Composable Python reducers (Derive/steps=) and explicit Emit.

Covers:
1. ``Derive(fn, inputs=[...])`` sequence matching, ``Derive(fn, inputs={param: upstream})``
   remapping, and omitted ``inputs=`` signature wiring on ``Pipeline(..., steps={...})``.
2. Mutually exclusive ``fn=`` vs ``steps=`` and ``output=Emit(...)`` vs ``outputs={...}``.
3. Removal of ``outputs=None`` return-annotation inference: recognizable typed ``*Row``
   return annotations NEVER silently create a target when ``Emit`` is omitted.
4. Sole-leaf default ``from_step=`` on linear and diamond DAGs vs ambiguous multi-leaf
   refusal when ``from_step=`` is omitted, plus cycle/self/unknown-step/collision refusals.
5. Safe default ``code=`` inference for multi-step ``steps=`` in one clean ``.py`` file,
   refusal for lambdas/closures/multi-file/post-test un-reloaded edits, and explicit
   ``code=Path(...)`` override.
6. End-to-end parity across ``pipe.plan(...)``, ``pipe.test(...)``, ``tx.stage(...)``,
   and live ``line.run()`` (linear + branching multi-leaf DAG + holds + revision):
   - intermediate step outputs flow between ``Derive`` steps and appear in run receipts
     without minting business SubjectKinds or ClaimTypes;
   - zero new graph primitives (standard Read/Fetch/Derive/Claims graph).
"""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal, TypedDict

import pytest
from fastapi.testclient import TestClient

from cruxible_client import Cruxible, Derive, Emit, Field, Pipeline, Read, Subject
from cruxible_client.advanced import PipelineError
from cruxible_client.contracts.errors import ReadRefusalError
from cruxible_client.transport.http import CruxibleClient
from cruxible_core.runtime import host_api
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from tests.test_server.conftest import playbill_http  # noqa: F401


def _make_sdk(client: TestClient, instance_id: str, workspace: Path) -> Cruxible:
    transport = CruxibleClient(base_url="http://testserver")
    transport._client._client = client  # noqa: SLF001
    workspace.mkdir(parents=True, exist_ok=True)
    return Cruxible._from_client(  # noqa: SLF001
        transport,
        instance_id=instance_id,
        workspace=workspace,
        clock=lambda: datetime.now(UTC),
    )


def _load_module(path: Path, module_name: str) -> Any:
    spec = importlib.util.spec_from_file_location(module_name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    spec.loader.exec_module(mod)
    return mod


class Ticket(Subject):
    kind: ClassVar[str] = "w3c2a.ticket"
    severity: Annotated[
        Literal["low", "high"],
        Field(role="observation", permitted_roles=("observation",), evidence="self"),
    ] = "low"
    score: Annotated[
        int,
        Field(role="observation", permitted_roles=("observation",), evidence="self"),
    ] = 0


class Alert(Subject):
    kind: ClassVar[str] = "w3c2a.alert"
    level: Annotated[
        Literal["warn", "page"],
        Field(role="observation", permitted_roles=("observation",), evidence="self"),
    ] = "warn"


class Summary(Subject):
    kind: ClassVar[str] = "w3c2a.summary"
    verdict: Annotated[
        Literal["ok", "escalate"],
        Field(role="observation", permitted_roles=("observation",), evidence="self"),
    ] = "ok"


def test_explicit_emit_required_and_return_annotation_never_infers_target(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
) -> None:
    """Omitting output=/outputs= is always refused even with recognizable *Row annotations."""
    client, instance_id, _key = playbill_http
    cx = _make_sdk(client, instance_id, tmp_path / "ws")

    with cx.tx(because="Register Ticket schema") as tx:
        tx.schema(Ticket)
    cx.refresh()

    class TicketRow(TypedDict):
        id: str
        severity: Literal["low", "high"]
        score: int

    def reduce_tickets(feed: Any) -> list[TicketRow]:
        return [{"id": x["id"], "severity": "high", "score": 9} for x in feed]

    # Bound cx.pipeline(...) refuses omitted Emit even with list[TicketRow] annotation.
    with pytest.raises(PipelineError, match=r"explicit output=Emit"):
        cx.pipeline(
            "w3c2a.no_emit_bound",
            inputs={"feed": Read.file("feed.json")},
            fn=reduce_tickets,
        )

    # Client-free Pipeline(...) also refuses omitted Emit.
    with pytest.raises(PipelineError, match=r"explicit output=Emit"):
        Pipeline(
            "w3c2a.no_emit_free",
            inputs={"feed": Read.file("feed.json")},
            fn=reduce_tickets,
        )

    # output= and outputs= are mutually exclusive; fn= and steps= are mutually exclusive.
    with pytest.raises(PipelineError, match=r"Pass either output= or outputs="):
        Pipeline(
            "w3c2a.both_outputs",
            inputs={"feed": Read.file("feed.json")},
            output=Emit(Ticket),
            outputs={"tickets": Emit(Ticket)},
            fn=reduce_tickets,
        )

    with pytest.raises(PipelineError, match=r"Pass either fn= or steps="):
        Pipeline(
            "w3c2a.both_fn_steps",
            inputs={"feed": Read.file("feed.json")},
            output=Emit(Ticket),
            fn=reduce_tickets,
            steps={"only": Derive(reduce_tickets, inputs=["feed"])},
        )

    # from_step= on a single-function pipeline is refused.
    with pytest.raises(PipelineError, match=r"only valid with steps="):
        Pipeline(
            "w3c2a.from_step_with_fn",
            inputs={"feed": Read.file("feed.json")},
            output=Emit(Ticket, from_step="score"),
            fn=reduce_tickets,
        )


def test_steps_dag_validation_from_step_defaults_and_ambiguous_multi_leaf_refusal() -> None:
    """Validate DAG acyclicity, wiring, sole-leaf default, and multi-leaf from_step refusal."""

    def step_a(feed: Any) -> list[dict[str, Any]]:
        return list(feed)

    def step_b(items: Any) -> list[dict[str, Any]]:
        return [{"id": x["id"], "severity": "high", "score": 10} for x in items]

    def step_c(items: Any) -> list[dict[str, Any]]:
        return [{"id": x["id"], "level": "page"} for x in items]

    def step_join(left: Any, right: Any) -> list[dict[str, Any]]:
        return [{"id": "sum-1", "verdict": "escalate" if (left or right) else "ok"}]

    # Sole leaf in a diamond DAG defaults from_step automatically.
    diamond = Pipeline(
        "w3c2a.diamond",
        inputs={"feed": Read.file("feed.json")},
        steps={
            "parse": Derive(step_a, inputs=["feed"]),
            "left": Derive(step_b, inputs={"items": "parse"}),
            "right": Derive(step_c, inputs={"items": "parse"}),
            "join": Derive(step_join, inputs={"left": "left", "right": "right"}),
        },
        output=Emit(Summary),
    )
    assert diamond.outputs[0][1].from_step == "join"
    rows, outcome = diamond.test(feed=[{"id": "t1"}])
    assert rows == {"summary": [{"id": "sum-1", "verdict": "escalate"}]}
    assert outcome.status == "would_write"
    assert outcome.settled is False

    # Multiple terminal steps without explicit from_step= are refused loudly.
    with pytest.raises(PipelineError, match=r"multiple terminal steps.*explicit from_step="):
        Pipeline(
            "w3c2a.ambiguous_leaves",
            inputs={"feed": Read.file("feed.json")},
            steps={
                "parse": Derive(step_a, inputs=["feed"]),
                "tickets": Derive(step_b, inputs={"items": "parse"}),
                "alerts": Derive(step_c, inputs={"items": "parse"}),
            },
            outputs={
                "tickets": Emit(Ticket),
                "alerts": Emit(Alert),
            },
        )

    # Unknown from_step is refused.
    with pytest.raises(PipelineError, match=r"unknown from_step='ghost'"):
        Pipeline(
            "w3c2a.unknown_from_step",
            inputs={"feed": Read.file("feed.json")},
            steps={"parse": Derive(step_a, inputs=["feed"])},
            output=Emit(Ticket, from_step="ghost"),
        )

    # Cycle is refused.
    with pytest.raises(PipelineError, match=r"cycle"):
        Pipeline(
            "w3c2a.cycle",
            inputs={"feed": Read.file("feed.json")},
            steps={
                "a": Derive(lambda b: b, inputs=["b"]),
                "b": Derive(lambda a: a, inputs=["a"]),
            },
            output=Emit(Ticket, from_step="b"),
        )

    # Step colliding with input name is refused.
    with pytest.raises(PipelineError, match=r"collides with declared input"):
        Pipeline(
            "w3c2a.collide",
            inputs={"feed": Read.file("feed.json")},
            steps={"feed": Derive(step_a, inputs=["feed"])},
            output=Emit(Ticket, from_step="feed"),
        )


def test_multi_step_linear_and_branching_end_to_end_plan_test_stage_and_live_run(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Multi-step steps= works identically across plan, test, tx.stage, and live line.run()."""
    client, instance_id, _key = playbill_http
    workspace = tmp_path / "ws"
    workspace.mkdir(parents=True)
    host_api.attach_workspace(instance_id, str(workspace))
    manager = get_playbill_manager()
    operator = manager.provider_runtime_operator()
    monkeypatch.setattr(
        operator,
        "config",
        operator.config.model_copy(update={"workspace_allowed_roots": (str(workspace.resolve()),)}),
    )

    cx = _make_sdk(client, instance_id, workspace)
    with cx.tx(because="Register Ticket, Alert, Summary schemas") as tx:
        tx.schema(Ticket, Alert, Summary)
    cx.refresh()

    # Write input file in workspace.
    (workspace / "events.json").write_text(
        json.dumps(
            [
                {"id": "t1", "weight": 8, "needs_review": False},
                {"id": "t2", "weight": 2, "needs_review": False},
                {"id": "t3", "weight": 9, "needs_review": True},
            ]
        ),
        encoding="utf-8",
    )

    # Single clean .py file holding all 3 composable step functions.
    steps_file = tmp_path / "triage_steps.py"
    steps_file.write_text(
        "def normalize_events(events):\n"
        "    raw = events.json() if hasattr(events, 'json') else events\n"
        "    return [\n"
        "        {\n"
        "            'id': item['id'],\n"
        "            'score': int(item['weight']) * 10,\n"
        "            'needs_review': bool(item.get('needs_review', False)),\n"
        "        }\n"
        "        for item in raw\n"
        "    ]\n"
        "\n"
        "def emit_tickets(normalized):\n"
        "    rows = []\n"
        "    holds = []\n"
        "    for item in normalized:\n"
        "        if item['needs_review']:\n"
        "            holds.append({\n"
        "                'target': f'w3c2a.ticket/{item[\"id\"]}',\n"
        "                'reason': 'manual review requested',\n"
        "            })\n"
        "            continue\n"
        "        sev = 'high' if item['score'] >= 50 else 'low'\n"
        "        rows.append({'id': item['id'], 'severity': sev, 'score': item['score']})\n"
        "    return {'tickets': rows, 'holds': holds}\n"
        "\n"
        "def emit_alerts(normalized):\n"
        "    return [\n"
        "        {'id': f'al-{item[\"id\"]}', 'level': 'page'}\n"
        "        for item in normalized\n"
        "        if not item['needs_review'] and item['score'] >= 50\n"
        "    ]\n",
        encoding="utf-8",
    )

    mod_name = "w3c2a_triage_steps_mod"
    mod = _load_module(steps_file, mod_name)
    try:
        pipe = Pipeline(
            "w3c2a.branch_triage",
            inputs={"events": Read.file("events.json")},
            steps={
                "normalize": Derive(mod.normalize_events, inputs=["events"]),
                "tickets": Derive(mod.emit_tickets, inputs={"normalized": "normalize"}),
                "alerts": Derive(mod.emit_alerts, inputs={"normalized": "normalize"}),
            },
            outputs={
                "tickets": Emit(Ticket, from_step="tickets"),
                "alerts": Emit(Alert, from_step="alerts"),
            },
        )

        # 1. Local test matches expected rows and holds.
        sample_payload = json.loads((workspace / "events.json").read_text(encoding="utf-8"))
        local_rows, local_outcome = pipe.test(events=sample_payload)
        assert local_rows is not None
        assert local_rows["tickets"] == [
            {"id": "t1", "severity": "high", "score": 80},
            {"id": "t2", "severity": "low", "score": 20},
        ]
        assert local_rows["alerts"] == [{"id": "al-t1", "level": "page"}]
        assert local_rows["holds"] == [
            {"target": "w3c2a.ticket/t3", "reason": "manual review requested"}
        ]
        assert local_outcome.status == "held"
        assert local_outcome.settled is False

        # 2. Plan inspects all 3 step capabilities & capture contracts without mutating state.
        plan = pipe.plan(cx, mandate="settle", expires="P30D")
        assert len(plan.step_capabilities) == 3
        assert len(plan.step_capture_contracts) == 3
        assert "w3c2a.branch_triage.step.normalize" in plan.step_capture_contracts
        assert plan.grant is not None and plan.grant.mandate == "settle"

        # Snapshot business SubjectKinds & ClaimTypes before staging to prove zero minted kinds.
        sk_before = {sk.kind for sk in (cx.orient(section="subject_kinds").subject_kinds or ())}
        ct_before = {ct.predicate for ct in (cx.orient(section="claim_types").claim_types or ())}

        # 3. Single-proposal atomic staging with safe default code= inference from steps=.
        with cx.tx(because="Stage multi-step branching pipeline") as tx:
            tx.stage(pipe, mandate="settle", expires="P30D")
        assert tx.receipt is not None and tx.receipt.status == "accepted"
        cx.refresh()

        # Verify ZERO business SubjectKinds or ClaimTypes were minted for intermediate step.
        sk_after = {sk.kind for sk in (cx.orient(section="subject_kinds").subject_kinds or ())}
        ct_after = {ct.predicate for ct in (cx.orient(section="claim_types").claim_types or ())}
        assert sk_after == sk_before
        assert ct_after == ct_before

        # 4. Live execution produces identical Claims, surfaces holds, and records intermediate
        #    step capture output in the run journal!
        line = cx.line("w3c2a.branch_triage")
        line.enable()
        run_res = line.run()
        assert run_res.outcome is not None
        assert run_res.status == "succeeded", (
            run_res.outcome.model_dump(mode="json"),
            cx._get(run_res.run_id, "proof", None, None).proof,  # noqa: SLF001
        )

        # Verify live accepted Claims match local pipe.test() rows.
        cx.refresh()
        t1 = cx.get(Ticket, "t1")
        t2 = cx.get(Ticket, "t2")
        al_t1 = cx.get(Alert, "al-t1")
        assert t1 is not None and t1.severity == "high" and t1.score == 80
        assert t2 is not None and t2.severity == "low" and t2.score == 20
        assert al_t1 is not None and al_t1.level == "page"
        with pytest.raises(ReadRefusalError):
            cx.get(Ticket, "t3")  # held!

        # Verify intermediate step output and hold appear in run receipt without minting kinds.
        run_proof = cx._get(run_res.run_id, "proof", None, None)  # noqa: SLF001
        proof_text = json.dumps(run_proof.proof)
        assert "derive_normalize" in proof_text
        assert "derive_tickets" in proof_text
        assert "derive_alerts" in proof_text
        assert "w3c2a.branch_triage.step.normalize" in proof_text
        assert "manual review requested" in proof_text

        # 5. Post-test edit refusal on steps= file, then clean reload + revision!
        steps_file.write_text(
            steps_file.read_text(encoding="utf-8").replace(
                "int(item['weight']) * 10", "int(item['weight']) * 100"
            ),
            encoding="utf-8",
        )
        with pytest.raises(PipelineError, match=r"modified on disk"):
            with cx.tx(because="Should refuse un-reloaded edit", dry_run=True) as bad_tx:
                bad_tx.stage(pipe, renew_mandate=True, expires="P30D")

        # Reload module, rebind steps=, re-test, and stage revision cleanly.
        mod_v2 = _load_module(steps_file, mod_name + "_v2")
        pipe_v2 = Pipeline(
            "w3c2a.branch_triage",
            inputs={"events": Read.file("events.json")},
            steps={
                "normalize": Derive(mod_v2.normalize_events, inputs=["events"]),
                "tickets": Derive(mod_v2.emit_tickets, inputs={"normalized": "normalize"}),
                "alerts": Derive(mod_v2.emit_alerts, inputs={"normalized": "normalize"}),
            },
            outputs={
                "tickets": Emit(Ticket, from_step="tickets"),
                "alerts": Emit(Alert, from_step="alerts"),
            },
        )
        rows_v2, _ = pipe_v2.test(events=sample_payload)
        assert rows_v2 is not None and rows_v2["tickets"][0]["score"] == 800
        # Every step has a named slot, with no slot literally called "reduce".
        coord1 = tx.receipt.accepted_coordinate
        assert coord1 is not None
        from tests.test_client.test_w3c_grant_preview_and_resolved_output import (
            _assert_pipeline_readback_matches,
        )

        _assert_pipeline_readback_matches(cx, coord1, tx.receipt.resolved)

        preview = pipe_v2.plan(cx, renew_mandate=True, expires="P30D")
        assert preview.resolved is not None
        prior = next(iter(tx.receipt.resolved.providers.values()))
        provider = preview.resolved.providers[prior.provider_name]
        assert provider.action == "revised"
        assert provider.predecessor == prior.artifact
        assert {d.field for d in provider.policy_deltas} == {"source_digest"}

        with cx.tx(because="Dry run multi-step revision", dry_run=True) as dry_rev_tx:
            dry_rev_tx.stage(pipe_v2, renew_mandate=True, expires="P30D")
        assert dry_rev_tx.receipt is not None
        assert dry_rev_tx.receipt.resolved.coordinate is None
        assert json.dumps(dry_rev_tx.receipt.resolved.to_dict())

        with cx.tx(because="Propose multi-step revision", accept="never") as prop_rev_tx:
            prop_rev_tx.stage(pipe_v2, renew_mandate=True, expires="P30D")
        assert prop_rev_tx.receipt is not None and prop_rev_tx.receipt.proposal_id is not None
        rev_review = cx.proposal(prop_rev_tx.receipt.proposal_id).review()

        with cx.tx(because="Revise multi-step pipeline with updated multiplier") as rev_tx:
            rev_tx.stage(pipe_v2, renew_mandate=True, expires="P30D")
        assert rev_tx.receipt is not None and rev_tx.receipt.status == "accepted"
        coord2 = rev_tx.receipt.accepted_coordinate
        assert coord2 is not None and coord2.git_oid != coord1.git_oid

        dry_res = dry_rev_tx.receipt.resolved
        acc_res = rev_tx.receipt.resolved
        for compiled in (rev_review.resolved, acc_res):
            assert (
                dry_res.providers[prior.provider_name].build_key
                == compiled.providers[prior.provider_name].build_key
            )
            assert (
                compiled.providers[prior.provider_name].policy_deltas
                == dry_res.providers[prior.provider_name].policy_deltas
                == provider.policy_deltas
            )
            assert (
                dry_res.lines["w3c2a.branch_triage"].bindings
                == compiled.lines["w3c2a.branch_triage"].bindings
            )
            assert (
                dry_res.lines["w3c2a.branch_triage"].policy_deltas
                == compiled.lines["w3c2a.branch_triage"].policy_deltas
            )
        _assert_pipeline_readback_matches(cx, coord2, acc_res)
        # Historical readback pinned to coord1 remains byte-identical after coord2 lands.
        _assert_pipeline_readback_matches(cx, coord1, tx.receipt.resolved)
        cx.refresh()
        run_v2 = cx.line("w3c2a.branch_triage").run()
        assert run_v2.receipt is not None
        cx.refresh()
        t1_v2 = cx.get(Ticket, "t1")
        assert t1_v2 is not None and t1_v2.score == 800
    finally:
        sys.modules.pop(mod_name, None)
        sys.modules.pop(mod_name + "_v2", None)


def test_steps_code_inference_refusals_lambda_closure_multifile_and_explicit_code(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
) -> None:
    """Safe steps= code= inference refuses lambdas, closures, and multi-file step functions."""
    client, instance_id, _key = playbill_http
    cx = _make_sdk(client, instance_id, tmp_path / "ws")

    with cx.tx(because="Register Ticket schema") as tx:
        tx.schema(Ticket)
    cx.refresh()

    # 1. Lambda step refused on code= inference.
    p_lambda = Pipeline(
        "w3c2a.lam",
        inputs={"feed": Read.file("feed.json")},
        steps={"a": Derive(lambda feed: [], inputs=["feed"])},
        output=Emit(Ticket),
    )
    with pytest.raises(PipelineError, match=r"lambda"):
        p_lambda.plan(cx, mandate="propose")

    # 2. Closure step refused on code= inference.
    threshold = 5

    def make_closure():
        def step_closed(feed: Any) -> list[dict[str, Any]]:
            return [{"id": "t1", "severity": "high", "score": threshold}]

        return step_closed

    p_closure = Pipeline(
        "w3c2a.clos",
        inputs={"feed": Read.file("feed.json")},
        steps={"a": Derive(make_closure(), inputs=["feed"])},
        output=Emit(Ticket),
    )
    with pytest.raises(PipelineError, match=r"closure"):
        p_closure.plan(cx, mandate="propose")

    # 3. Multi-file step functions refused on single-file inference.
    file_a = tmp_path / "step_a.py"
    file_b = tmp_path / "step_b.py"
    file_a.write_text("def parse(feed):\n    return list(feed)\n", encoding="utf-8")
    file_b.write_text(
        "def score(parse):\n    return [{'id': 't1', 'severity': 'low', 'score': 1}]\n",
        encoding="utf-8",
    )
    mod_a = _load_module(file_a, "w3c2a_multi_a")
    mod_b = _load_module(file_b, "w3c2a_multi_b")
    try:
        p_multi = Pipeline(
            "w3c2a.multifile",
            inputs={"feed": Read.file("feed.json")},
            steps={
                "parse": Derive(mod_a.parse, inputs=["feed"]),
                "score": Derive(mod_b.score, inputs=["parse"]),
            },
            output=Emit(Ticket),
        )
        with pytest.raises(PipelineError, match=r"span multiple files"):
            p_multi.plan(cx, mandate="propose")
    finally:
        sys.modules.pop("w3c2a_multi_a", None)
        sys.modules.pop("w3c2a_multi_b", None)

    # 4. Explicit code=Path(...) works with a combined single file containing all steps.
    combined = tmp_path / "combined_override.py"
    combined.write_text(
        "def parse(feed):\n"
        "    return list(feed.json() if hasattr(feed, 'json') else feed)\n"
        "\n"
        "def score(parse):\n"
        "    return [{'id': 't1', 'severity': 'high', 'score': 7}]\n",
        encoding="utf-8",
    )
    mod_c = _load_module(combined, "w3c2a_combined_override")
    try:
        p_override = Pipeline(
            "w3c2a.override",
            inputs={"feed": Read.file("feed.json")},
            steps={
                "parse": Derive(mod_c.parse, inputs=["feed"]),
                "score": Derive(mod_c.score, inputs=["parse"]),
            },
            output=Emit(Ticket),
        )
        plan = p_override.plan(cx, code=combined, mandate="propose")
        assert plan.grant is not None and plan.grant.code_source == "combined_override.py"
    finally:
        sys.modules.pop("w3c2a_combined_override", None)


def test_non_leaf_emitting_step_mapping_return_matches_local_and_live(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding #7A: non-leaf emitting step returning {'report': [...]} matches locally and live."""
    client, instance_id, _key = playbill_http
    workspace = tmp_path / "ws_nonleaf_emit"
    workspace.mkdir(parents=True, exist_ok=True)
    host_api.attach_workspace(instance_id, str(workspace))
    manager = get_playbill_manager()
    operator = manager.provider_runtime_operator()
    monkeypatch.setattr(
        operator,
        "config",
        operator.config.model_copy(update={"workspace_allowed_roots": (str(workspace.resolve()),)}),
    )

    cx = _make_sdk(client, instance_id, workspace)
    with cx.tx(because="Register Ticket and Summary schemas") as tx:
        tx.schema(Ticket, Summary)
    assert tx.receipt is not None and tx.receipt.status == "accepted"
    cx.refresh()

    (workspace / "items.json").write_text(
        json.dumps([{"id": "t1", "score": 3}, {"id": "t2", "score": 9}]),
        encoding="utf-8",
    )

    # Step 1 emits single target 'report' by returning a MAPPING `{'report': [...]}`!
    # Step 2 consumes 's1' and inspects `len(s1)` -> MUST be 2 both locally AND live!
    mod_file = tmp_path / "nonleaf_emit_mod.py"
    mod_file.write_text(
        "def emit_tickets(items):\n"
        "    rows = [\n"
        "        {\n"
        "            'id': r['id'],\n"
        "            'severity': 'high' if r['score'] > 5 else 'low',\n"
        "            'score': r['score'],\n"
        "        }\n"
        "        for r in items.json()\n"
        "    ]\n"
        "    return {'report': rows}\n\n"
        "def summarize(s1):\n"
        "    assert isinstance(s1, list), f'expected unwrapped row list, got {type(s1).__name__}'\n"
        "    verdict = 'escalate' if len(s1) == 2 else 'ok'\n"
        "    return [{'id': 'sum-1', 'verdict': verdict}]\n",
        encoding="utf-8",
    )
    mod_name = "w3c2a_nonleaf_emit_mod"
    mod = _load_module(mod_file, mod_name)
    try:
        pipe = Pipeline(
            "w3c2a.nonleaf_emit_parity",
            inputs={"items": Read.file("items.json")},
            steps={
                "s1": Derive(mod.emit_tickets, inputs=["items"]),
                "s2": Derive(mod.summarize, inputs=["s1"]),
            },
            outputs={
                "report": Emit(Ticket, from_step="s1"),
                "summary": Emit(Summary, from_step="s2"),
            },
        )
        local_res = pipe.test(cx)
        assert local_res.status == "would_write" and local_res.settled is False
        assert local_res.writes["summary"] == [{"id": "sum-1", "verdict": "escalate"}]
        assert len(local_res.writes["report"]) == 2

        with cx.tx(because="Stage non-leaf emitting parity pipeline") as tx_p:
            tx_p.stage(
                pipe,
                line_name="w3c2a.nonleaf_emit_parity",
                mandate="settle",
                expires="P7D",
            )
        assert tx_p.receipt is not None and tx_p.receipt.status == "accepted"
        cx.refresh()
        cx.line("w3c2a.nonleaf_emit_parity").enable()

        live_res = cx.line("w3c2a.nonleaf_emit_parity").run()
        assert live_res.status == "succeeded", (live_res.status, live_res.outcome.terminal)
        cx.refresh()
        assert cx.get(Summary, "sum-1").verdict == local_res.writes["summary"][0]["verdict"]
        assert cx.get(Ticket, "t1").score == 3
        assert cx.get(Ticket, "t2").score == 9
    finally:
        sys.modules.pop(mod_name, None)
