"""Wave 3 F6.2: Declared domain refusals & structured Line / Runbook GateOutcome contract."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal

import pytest

from cruxible_client import Cruxible, Field, Subject
from cruxible_client.contracts.authoring.inputs import (
    CaptureContractInput,
    LineInput,
    ProcedureMandateInput,
    RunbookInput,
)
from cruxible_client.contracts.capture_contract_inputs import CaptureContractInputRecord
from cruxible_client.contracts.gate_outcome import GateOutcome
from cruxible_client.contracts.procedures.line_specs import LineFindings
from cruxible_client.contracts.text_display import runbook_run_lines
from cruxible_client.transport.http import CruxibleClient
from cruxible_core.runtime import host_api
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from tests.test_server.test_playbill_sdk_demo_world import _approve_and_activate
from tests.test_server.test_provider_installation import (  # noqa: F401 (fixture)
    installer_http,
)
from tests.test_server.test_provider_publish import publisher  # noqa: F401 (fixture)

pytestmark = pytest.mark.executor_only


class GateAdvisory(Subject):
    """Advisory subject for F6.2 gate tests."""

    kind = "sec.advisory"
    slug: Annotated[str, Field(key=True, max_len=64)]
    status: Annotated[Literal["affected", "not_affected"], Field(role="normative")]


def _setup_world(
    publisher_tuple: tuple[Any, CruxibleClient, str, Any, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Any, CruxibleClient, str, Any, Path, Path, Cruxible]:
    http, client, instance_id, reviewer, runtime = publisher_tuple
    workspace = tmp_path / "gate_workspace"
    (workspace / "feeds").mkdir(parents=True)
    host_api.attach_workspace(instance_id, str(workspace))
    manager = get_playbill_manager()
    operator = manager.provider_runtime_operator()
    monkeypatch.setattr(
        operator,
        "config",
        operator.config.model_copy(update={"workspace_allowed_roots": (str(workspace.resolve()),)}),
    )
    cx = Cruxible._from_client(  # noqa: SLF001
        client,
        instance_id=instance_id,
        workspace=workspace,
        clock=lambda: datetime.now(UTC),
    )
    for entry in client.list_proposals(instance_id, status="open").entries:
        if entry.accepted_generation is None:
            _approve_and_activate(http, instance_id, reviewer, entry.proposal_id)

    with cx.tx(because="Seed gate outcome vocabulary.", accept="never") as tx:
        tx.schema(GateAdvisory)
        tx.add_definitions(
            CaptureContractInput(
                kind="capture_contract",
                capture_contract=CaptureContractInputRecord(
                    name="sec.gate_feed",
                    shape="http_response",
                    grade="observed",
                ),
            )
        )
    assert tx.receipt is not None and tx.receipt.proposal_id is not None, tx.receipt
    _approve_and_activate(http, instance_id, reviewer, tx.receipt.proposal_id)
    cx.refresh()
    return http, client, instance_id, reviewer, runtime, workspace, cx


@pytest.mark.parametrize("installer_http", [True], indirect=True)
def test_pipeline_declared_domain_refusal_vs_settled_no_changes_and_operational_failure(
    publisher: tuple[Any, CruxibleClient, str, Any, Path],  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F6.2: plain reducer on runtime 0.6.0 exercises all 4 GateOutcome statuses
    (settled, no_changes, review_required via declared domain refusal & pending proposal,
    and operational_failure via unknown exception) while preserving code, affected_identities,
    repair, written_coordinate, proposal_id, and retryable."""

    http, client, instance_id, reviewer, runtime, workspace, cx = _setup_world(
        publisher, tmp_path, monkeypatch
    )
    feed_path = workspace / "feeds" / "input.json"
    feed_path.write_text(
        json.dumps({"mode": "ok", "items": [{"id": "ADV-1", "status": "affected"}]}),
        encoding="utf-8",
    )

    def _build_pipe() -> Any:
        return cx.pipeline(
            "sec.gate_triage",
            inputs=cx.file_input(
                "feed",
                capture_contract="sec.gate_feed",
                logical_source="sec.gate_feed",
                path="feeds/input.json",
            ),
            outputs=cx.target(
                "sec.advisory", fields=("status",), create="if_absent", role="normative"
            ),
            refusals={
                "ambiguous_waiver": "Multiple active waivers conflict for one or more advisories.",
                "unsupported_format": "Feed document cannot be interpreted.",
            },
            description="Triage advisories with declared domain refusals.",
            rationale="Author sec.gate_triage pipeline with declared refusals.",
        )

    pipe = _build_pipe()
    plan = pipe.plan()
    assert plan.refusal_contract == "sec.gate_triage.refusal@1"
    assert plan.refusal_codes == ("ambiguous_waiver", "unsupported_format")
    with cx.tx(because="Preview sec.gate_triage pipeline.", dry_run=True) as preview_tx:
        preview_tx.stage(pipe)
    assert preview_tx.receipt is not None and preview_tx.receipt.status in (
        "would_accept",
        "would_await_approval",
    ), preview_tx.receipt

    with cx.tx(because="Author sec.gate_triage pipeline.", accept="never") as pipe_tx:
        pipe_tx.stage(pipe)
    assert pipe_tx.receipt is not None and pipe_tx.receipt.proposal_id is not None, pipe_tx.receipt
    _approve_and_activate(http, instance_id, reviewer, pipe_tx.receipt.proposal_id)
    cx.refresh()

    reducer = tmp_path / "gate_triage.py"
    reducer.write_text(
        "from cruxible_provider_runtime import decline\n\n"
        "def reduce(feed):\n"
        "    doc = feed.json()\n"
        "    mode = doc.get('mode', 'ok')\n"
        "    if mode == 'decline':\n"
        "        raise decline(\n"
        "            'ambiguous_waiver',\n"
        "            'Two active waivers conflict on ADV-1 and ADV-2.',\n"
        "            affected_identities=['sec.advisory/ADV-1', 'sec.advisory/ADV-2'],\n"
        "            repair='Supersede the older waiver before re-running.',\n"
        "        )\n"
        "    if mode == 'crash':\n"
        "        raise RuntimeError('unexpected arithmetic fault inside reducer')\n"
        "    return [{'slug': r['id'], 'status': r['status']} for r in doc['items']]\n",
        encoding="utf-8",
    )
    pub = _build_pipe().publish_provider(reducer, runtime_wheel=runtime)
    assert pub.install.status == "awaiting_approval", pub.install
    _approve_and_activate(http, instance_id, reviewer, pub.install.proposal_id)
    cx.refresh()

    # Bind two Lines: one settle-mandated (via tx.stage), one propose-only.
    with cx.tx(because="Bind settle Line for sec.gate_triage.", accept="never") as settle_tx:
        settle_tx.stage(
            _build_pipe(),
            line_name="sec.gate_triage.settle",
            provider=pub,
            mandate="settle",
            allow_create=True,
            expires="P30D",
        )
    assert settle_tx.receipt is not None and settle_tx.receipt.proposal_id is not None, (
        settle_tx.receipt
    )
    _approve_and_activate(http, instance_id, reviewer, settle_tx.receipt.proposal_id)
    cx.refresh()

    with cx.tx(because="Bind propose Line for sec.gate_triage.", accept="never") as propose_tx:
        propose_tx.add_definitions(
            LineInput(
                kind="line",
                name="sec.gate_triage.propose",
                procedure_name="sec.gate_triage",
                bindings={"reduce": pub.install.build},
                findings=LineFindings(inbox=("item_held",)),
                max_authority="propose",
            ),
            ProcedureMandateInput(
                kind="procedure_mandate",
                name="sec.gate_triage.propose.mandate",
                line_name="sec.gate_triage.propose",
                grants="propose",
                namespace=("claims", "subjects/sec.advisory"),
                expires="P30D",
            ),
        )
    assert propose_tx.receipt is not None and propose_tx.receipt.proposal_id is not None, (
        propose_tx.receipt
    )
    _approve_and_activate(http, instance_id, reviewer, propose_tx.receipt.proposal_id)
    cx.refresh()

    # 1. SETTLED
    run_settled = cx.line("sec.gate_triage.settle").run()
    assert run_settled.succeeded, (run_settled.status, run_settled.outcome.terminal)
    gate_settled = run_settled.gate_outcome
    assert isinstance(gate_settled, GateOutcome)
    assert gate_settled.status == "settled"
    assert gate_settled.cause == "settled"
    assert gate_settled.written_coordinate is not None
    assert gate_settled.retryable is False
    assert run_settled.outcome.gate_outcome == gate_settled

    # 2. NO_CHANGES (re-run unchanged input)
    run_noop = cx.line("sec.gate_triage.settle").run()
    assert run_noop.succeeded
    gate_noop = run_noop.gate_outcome
    assert gate_noop is not None
    assert gate_noop.status == "no_changes"
    assert gate_noop.cause == "no_changes"
    assert gate_noop.written_coordinate is None
    assert gate_noop.proposal_id is None
    assert gate_noop.retryable is False

    # 3. REVIEW_REQUIRED via DECLARED DOMAIN REFUSAL (retryable=False, preserves code/repair)
    feed_path.write_text(json.dumps({"mode": "decline", "items": []}), encoding="utf-8")
    run_declined = cx.line("sec.gate_triage.settle").run()
    assert run_declined.status == "node_refused"
    gate_declined = run_declined.gate_outcome
    assert gate_declined is not None
    assert gate_declined.status == "review_required"
    assert gate_declined.cause == "declared_domain_refusal"
    assert gate_declined.code == "ambiguous_waiver"
    assert gate_declined.affected_identities == ("sec.advisory/ADV-1", "sec.advisory/ADV-2")
    assert gate_declined.repair == "Supersede the older waiver before re-running."
    assert gate_declined.retryable is False

    # Verify CLI display surfaces structured gate outcome, domain code, identities & repair.
    from io import StringIO

    from cruxible_core.cli.commands.playbill import _echo_run_outcome

    buf = StringIO()
    with monkeypatch.context() as patch:
        patch.setattr("click.echo", lambda msg="", **_kw: buf.write(str(msg) + "\n"))
        _echo_run_outcome(run_declined.outcome, "Line sec.gate_triage.settle")
    cli_out = buf.getvalue()
    assert "Gate: review_required (declared_domain_refusal)" in cli_out
    assert "code=ambiguous_waiver" in cli_out
    assert "sec.advisory/ADV-1" in cli_out
    assert "Supersede the older waiver before re-running." in cli_out
    assert "retryable=false" in cli_out

    # 4. OPERATIONAL_FAILURE via UNKNOWN EXCEPTION (retryable=True)
    feed_path.write_text(json.dumps({"mode": "crash", "items": []}), encoding="utf-8")
    run_crashed = cx.line("sec.gate_triage.settle").run()
    assert run_crashed.status == "operational_failed"
    gate_crashed = run_crashed.gate_outcome
    assert gate_crashed is not None
    assert gate_crashed.status == "operational_failure"
    assert gate_crashed.cause == "operational_failure"
    assert gate_crashed.retryable is True
    assert "unexpected arithmetic fault" in (gate_crashed.message or "")

    # 5. REVIEW_REQUIRED via PENDING PROPOSAL (retryable=False, proposal_id populated)
    feed_path.write_text(
        json.dumps({"mode": "ok", "items": [{"id": "ADV-99", "status": "not_affected"}]}),
        encoding="utf-8",
    )
    run_proposed = cx.line("sec.gate_triage.propose").run()
    assert run_proposed.succeeded
    gate_proposed = run_proposed.gate_outcome
    assert gate_proposed is not None
    assert gate_proposed.status == "review_required"
    assert gate_proposed.cause == "proposal_pending"
    assert gate_proposed.proposal_id is not None
    assert gate_proposed.proposal_ids == (gate_proposed.proposal_id,)
    assert gate_proposed.retryable is False


@pytest.mark.parametrize("installer_http", [True], indirect=True)
def test_runbook_gate_outcome_preserves_partial_progress_domain_refusal_and_pending_proposal(
    publisher: tuple[Any, CruxibleClient, str, Any, Path],  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F6.2: RunbookRunResult exposes a single top-level GateOutcome preserving partial
    Runbook progress (Step 1 settled -> Step 2 domain refusal / pending proposal / crash
    -> Step 3 not_run), affected identities, repair, and retryable."""

    http, client, instance_id, reviewer, runtime, workspace, cx = _setup_world(
        publisher, tmp_path, monkeypatch
    )
    step1_feed = workspace / "feeds" / "step1.json"
    step2_feed = workspace / "feeds" / "step2.json"
    step3_feed = workspace / "feeds" / "step3.json"
    step1_feed.write_text(
        json.dumps({"mode": "ok", "items": [{"id": "ADV-S1", "status": "affected"}]}),
        encoding="utf-8",
    )
    step2_feed.write_text(
        json.dumps({"mode": "decline", "items": []}),
        encoding="utf-8",
    )
    step3_feed.write_text(
        json.dumps({"mode": "ok", "items": [{"id": "ADV-S3", "status": "not_affected"}]}),
        encoding="utf-8",
    )

    def _build_rb_pipe() -> Any:
        return cx.pipeline(
            "sec.rb_step",
            inputs=cx.file_input(
                "feed",
                capture_contract="sec.gate_feed",
                logical_source="sec.rb_feed",
                path_param="feed_path",
            ),
            outputs=cx.target(
                "sec.advisory", fields=("status",), create="if_absent", role="normative"
            ),
            refusals={"ambiguous_waiver": "Conflicting waivers require human adjudication."},
            description="Parameterized step pipeline for Runbook gate tests.",
            rationale="Author sec.rb_step pipeline.",
        )

    with cx.tx(because="Author sec.rb_step pipeline.", accept="never") as pipe_tx:
        pipe_tx.stage(_build_rb_pipe())
    assert pipe_tx.receipt is not None and pipe_tx.receipt.proposal_id is not None, pipe_tx.receipt
    _approve_and_activate(http, instance_id, reviewer, pipe_tx.receipt.proposal_id)
    cx.refresh()

    reducer = tmp_path / "rb_step.py"
    reducer.write_text(
        "from cruxible_provider_runtime import decline\n\n"
        "def reduce(feed):\n"
        "    doc = feed.json()\n"
        "    mode = doc.get('mode', 'ok')\n"
        "    if mode == 'decline':\n"
        "        raise decline(\n"
        "            'ambiguous_waiver',\n"
        "            'Waiver conflict on ADV-S2.',\n"
        "            affected_identities=['sec.advisory/ADV-S2'],\n"
        "            repair='Resolve waiver conflict for ADV-S2.',\n"
        "        )\n"
        "    if mode == 'crash':\n"
        "        raise ZeroDivisionError('boom')\n"
        "    return [{'slug': r['id'], 'status': r['status']} for r in doc['items']]\n",
        encoding="utf-8",
    )
    pub = _build_rb_pipe().publish_provider(reducer, runtime_wheel=runtime)
    assert pub.install.status == "awaiting_approval", pub.install
    _approve_and_activate(http, instance_id, reviewer, pub.install.proposal_id)
    cx.refresh()

    # Bind Step 1 (settle), Step 2 (settle), Step 2b (propose-only), Step 3 (settle).
    line_defs: list[Any] = []
    for line_name, feed_rel, auth in (
        ("sec.rb.step1", "feeds/step1.json", "settle"),
        ("sec.rb.step2", "feeds/step2.json", "settle"),
        ("sec.rb.step2_propose", "feeds/step2.json", "propose"),
        ("sec.rb.step3", "feeds/step3.json", "settle"),
    ):
        line_defs.append(
            LineInput(
                kind="line",
                name=line_name,
                procedure_name="sec.rb_step",
                bindings={"reduce": pub.install.build},
                parameters={"feed_path": feed_rel},
                findings=LineFindings(inbox=("item_held",)),
                max_authority=auth,
            )
        )
        if auth == "propose":
            line_defs.append(
                ProcedureMandateInput(
                    kind="procedure_mandate",
                    name=f"{line_name}.mandate",
                    line_name=line_name,
                    grants="propose",
                    namespace=("claims", "subjects/sec.advisory"),
                    expires="P30D",
                )
            )
        else:
            from cruxible_client.contracts.authoring.models import MandateScopeAuthoring

            line_defs.append(
                ProcedureMandateInput(
                    kind="procedure_mandate",
                    name=f"{line_name}.mandate",
                    line_name=line_name,
                    grants="settle",
                    namespace=("claims",),
                    scope=(
                        MandateScopeAuthoring.model_validate(
                            {
                                "claim_type": "sec.advisory.status",
                                "changes": {
                                    "create": {"basis": ["extracted", "derived"]},
                                    "revise": {"basis": ["extracted", "derived"]},
                                },
                            }
                        ),
                    ),
                    subject_creation=("sec.advisory",),
                    expires="P30D",
                )
            )
    with cx.tx(because="Bind F6.2 Runbook step Lines and Mandates.", accept="never") as lines_tx:
        lines_tx.add_definitions(*line_defs)
    assert lines_tx.receipt is not None and lines_tx.receipt.proposal_id is not None, (
        lines_tx.receipt
    )
    _approve_and_activate(http, instance_id, reviewer, lines_tx.receipt.proposal_id)
    cx.refresh()

    # Author two Runbooks: one ending in settle steps, one with step2 propose-only.
    with cx.tx(because="Author F6.2 test Runbooks.", accept="never") as rb_tx:
        rb_tx.add_definitions(
            RunbookInput.model_validate(
                {
                    "kind": "runbook",
                    "name": "sec.rb.gate",
                    "steps": [
                        {"line": "sec.rb.step1"},
                        {"line": "sec.rb.step2"},
                        {"line": "sec.rb.step3"},
                    ],
                }
            ),
            RunbookInput.model_validate(
                {
                    "kind": "runbook",
                    "name": "sec.rb.propose_gate",
                    "steps": [
                        {"line": "sec.rb.step1"},
                        {"line": "sec.rb.step2_propose"},
                        {"line": "sec.rb.step3"},
                    ],
                }
            ),
        )
    assert rb_tx.receipt is not None and rb_tx.receipt.proposal_id is not None, rb_tx.receipt
    _approve_and_activate(http, instance_id, reviewer, rb_tx.receipt.proposal_id)
    cx.refresh()

    # Case A: Step 1 SETTLES -> Step 2 DECLARED DOMAIN REFUSAL -> Step 3 NOT_RUN!
    res_decline = cx.runbook("sec.rb.gate").run()
    assert res_decline.status == "stopped"
    assert res_decline.stopped_at_step == 2
    assert res_decline.steps[0].status == "succeeded"
    oid_step1 = res_decline.steps[0].accepted_git_oid
    assert oid_step1 is not None
    assert res_decline.steps[1].status == "failed"
    assert res_decline.steps[1].code == "ambiguous_waiver"
    assert res_decline.steps[1].affected_identities == ("sec.advisory/ADV-S2",)
    assert res_decline.steps[1].repair == "Resolve waiver conflict for ADV-S2."
    assert res_decline.steps[2].status == "not_run"

    gate_a = res_decline.gate_outcome
    assert gate_a is not None
    assert gate_a.status == "review_required"
    assert gate_a.cause == "declared_domain_refusal"
    assert gate_a.code == "ambiguous_waiver"
    assert gate_a.written_coordinate == oid_step1
    assert gate_a.affected_identities == ("sec.advisory/ADV-S2",)
    assert gate_a.repair == "Resolve waiver conflict for ADV-S2."
    assert gate_a.retryable is False
    assert gate_a.completed_steps == 1
    assert gate_a.stopped_at_step == 2

    rendered = "\n".join(runbook_run_lines(res_decline))
    assert "Gate: review_required (declared_domain_refusal)" in rendered
    assert "code=ambiguous_waiver" in rendered
    assert f"written={oid_step1[:12]}" in rendered
    assert "sec.advisory/ADV-S2" in rendered
    assert "Resolve waiver conflict for ADV-S2." in rendered
    assert "retryable=false" in rendered

    # Case B: Step 1 now no-op -> Step 2 UNKNOWN CRASH -> operational_failure (retryable=True)!
    step2_feed.write_text(json.dumps({"mode": "crash", "items": []}), encoding="utf-8")
    res_crash = cx.runbook("sec.rb.gate").run()
    assert res_crash.status == "stopped"
    assert res_crash.stopped_at_step == 2
    gate_b = res_crash.gate_outcome
    assert gate_b is not None
    assert gate_b.status == "operational_failure"
    assert gate_b.cause == "operational_failure"
    assert gate_b.retryable is True
    assert gate_b.completed_steps == 1
    assert gate_b.stopped_at_step == 2

    # Case C: Step 1 writes new advisory -> Step 2 OPENS PENDING PROPOSAL -> Step 3 NOT_RUN!
    step1_feed.write_text(
        json.dumps(
            {
                "mode": "ok",
                "items": [
                    {"id": "ADV-S1", "status": "affected"},
                    {"id": "ADV-S1B", "status": "not_affected"},
                ],
            }
        ),
        encoding="utf-8",
    )
    step2_feed.write_text(
        json.dumps({"mode": "ok", "items": [{"id": "ADV-S2", "status": "affected"}]}),
        encoding="utf-8",
    )
    res_prop = cx.runbook("sec.rb.propose_gate").run()
    assert res_prop.status == "stopped"
    assert res_prop.stopped_at_step == 2
    oid_step1b = res_prop.steps[0].accepted_git_oid
    assert oid_step1b is not None
    assert res_prop.steps[1].status == "proposed"
    assert len(res_prop.steps[1].proposal_ids) == 1
    prop_id = res_prop.steps[1].proposal_ids[0]
    assert res_prop.steps[2].status == "not_run"

    gate_c = res_prop.gate_outcome
    assert gate_c is not None
    assert gate_c.status == "review_required"
    assert gate_c.cause == "proposal_pending"
    assert gate_c.written_coordinate == oid_step1b
    assert gate_c.proposal_id == prop_id
    assert gate_c.proposal_ids == (prop_id,)
    assert gate_c.retryable is False
    assert gate_c.completed_steps == 1
    assert gate_c.stopped_at_step == 2

    # Case D: All 3 steps settle -> status="settled"; rerun unchanged -> status="no_changes"!
    res_all = cx.runbook("sec.rb.gate").run()
    assert res_all.status == "completed"
    assert res_all.gate_outcome is not None
    assert res_all.gate_outcome.status == "settled"
    assert res_all.gate_outcome.written_coordinate is not None
    assert res_all.gate_outcome.completed_steps == 3
    assert res_all.gate_outcome.retryable is False

    res_noop = cx.runbook("sec.rb.gate").run()
    assert res_noop.status == "completed"
    assert res_noop.gate_outcome is not None
    assert res_noop.gate_outcome.status == "no_changes"
    assert res_noop.gate_outcome.written_coordinate is None
    assert res_noop.gate_outcome.completed_steps == 3
    assert res_noop.gate_outcome.retryable is False
