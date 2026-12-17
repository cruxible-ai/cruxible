"""Procedure authoring must work beyond constructing an SDK draft."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from cruxible_client import Cruxible
from cruxible_client.authoring.tx import TxRefusalError
from cruxible_client.contracts.artifacts import ArtifactIdentity
from cruxible_client.contracts.authoring.inputs import (
    CaptureContractInput,
    ProcedureInput,
    QueryDefinitionInput,
)
from cruxible_client.contracts.get_reads import GetProcedureCard
from cruxible_client.contracts.procedures.authored import ProjectStep, ReadStep
from cruxible_client.contracts.query.definitions import QueryDefinition, QueryEvaluationPolicy
from cruxible_client.contracts.query.grammar import QueryBudgets, QueryEntry
from cruxible_client.contracts.write import WriteRequest
from cruxible_client.transport.http import CruxibleClient
from tests.core_support._light_capture_support import file_contract as capture_contract
from tests.support.procedures import procedure_limits, procedure_spec_data
from tests.test_server.test_playbill_sdk_demo_world import _approve_and_activate

# Executor-only fixtures: these tests author Procedure step kinds the template
# closes at authoring (D-R37 h1) to cover their executor handlers (h3).
pytestmark = pytest.mark.executor_only


@pytest.mark.parametrize("state_tap", [False, True])
def test_sdk_concrete_procedure_prepares_submits_and_runs(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path, state_tap: bool
) -> None:
    http, instance_id, reviewer_key = playbill_http
    transport = CruxibleClient(base_url="http://cruxible")
    transport._client = http  # type: ignore[assignment]
    pb = Cruxible._from_client(transport, instance_id=instance_id, workspace=tmp_path)

    definition = ProcedureInput.model_validate(
        procedure_spec_data(
            procedure="replace-me",
            description="Minimal observe-only Procedure.",
            input={},
            output={"count": "int"},
            steps=[ProjectStep(project="result", fields={"count": 1})],
            returns="result",
            hard_caps=procedure_limits(wall_clock="PT30S", items=200, provider_calls=0),
        )
    )
    if state_tap:
        steps = list(definition.spec.steps)
        steps.insert(0, ReadStep(read="inventory", query="inventory"))
        definition = definition.model_copy(
            update={"spec": definition.spec.model_copy(update={"steps": tuple(steps)})}
        )
        # Dry-run refuses unresolved QueryDefinition reference without fabricating pins.
        with pytest.raises(TxRefusalError) as missing_exc:
            with pb.tx(because="Preview procedure with missing query.", dry_run=True) as bad_tx:
                bad_tx.add_definitions(definition)
        assert missing_exc.value.outcome is not None
        assert "cruxible.authoring.artifact_reference_unresolved" in str(
            missing_exc.value.outcome.frontier
        )
        query = QueryDefinition(
            identity=ArtifactIdentity(kind="QueryDefinition", name="inventory"),
            entry=QueryEntry(binding="asset", subject_kinds=("asset",)),
            result_binding="asset",
            result_shape="subject",
            result_cardinality="many",
            dedupe="subject",
            evaluation_policy=QueryEvaluationPolicy(
                visible_verdicts=("supported",),
                visible_currency=("current",),
                conflict_behavior="surface_conflicts",
            ),
            default_budgets=QueryBudgets(max_results=10, max_traversal_depth=0),
            maximum_budgets=QueryBudgets(max_results=10, max_traversal_depth=0),
        )
        submitted = transport.write(
            instance_id,
            request=WriteRequest(
                because="Accept inventory query definition.",
                definitions=(
                    QueryDefinitionInput(kind="query_definition", query_definition=query),
                ),
                accept="never",
            ),
        )
        assert submitted.proposal is not None
        _approve_and_activate(http, instance_id, reviewer_key, submitted.proposal.proposal_id)
        pb.refresh()

    with pb.tx(because="Propose concrete procedure.", accept="never") as proc_tx:
        proc_tx.add_definitions(definition)
    assert proc_tx.receipt is not None and proc_tx.receipt.proposal_id is not None
    proposal = pb.proposal(proc_tx.receipt.proposal_id)
    proposal.review()
    _approve_and_activate(http, instance_id, reviewer_key, proposal.proposal_id)

    procedure = pb.accepted_procedure("replace-me")
    card = pb.get(procedure.ref).value
    assert isinstance(card, GetProcedureCard)
    assert card.runnable == "direct"
    run = procedure.run()
    assert run.status == "succeeded"
    assert run.succeeded
    assert run.result.count == 1
    assert run.receipt is not None


@pytest.mark.parametrize("successor", [None, "explicit", "fallthrough"])
def test_sdk_capture_terminal_prepares_but_cannot_continue(
    playbill_http: tuple[TestClient, str, Path],
    tmp_path: Path,
    successor: str | None,
) -> None:
    http, instance_id, reviewer_key = playbill_http
    transport = CruxibleClient(base_url="http://cruxible")
    transport._client = http  # type: ignore[assignment]
    pb = Cruxible._from_client(transport, instance_id=instance_id, workspace=tmp_path)
    contract = capture_contract()
    with pb.tx(because="Accept capture contract.", accept="never") as cc_tx:
        cc_tx.add_definitions(
            CaptureContractInput(kind="capture_contract", capture_contract=contract)
        )
    assert cc_tx.receipt is not None and cc_tx.receipt.proposal_id is not None
    _approve_and_activate(http, instance_id, reviewer_key, cc_tx.receipt.proposal_id)
    pb.refresh()

    definition = ProcedureInput.model_validate(
        procedure_spec_data(
            procedure="replace-me",
            description="Minimal observe-only Procedure.",
            input={},
            output={"count": "int"},
            steps=[ProjectStep(project="result", fields={"count": 1})],
            returns="result",
            hard_caps=procedure_limits(wall_clock="PT30S", items=200, provider_calls=0),
        )
    )
    result = {"$ref": "step", "step": str(definition.spec.returns)}
    steps: list[dict[str, object]] = [
        step.model_dump(mode="json", by_alias=True) for step in definition.spec.steps
    ]
    terminal: dict[str, object] = {
        "emit": contract.identity.name,
        "id": "emit",
        "input": result,
        "result": result,
    }
    steps.append(terminal)
    if successor is not None:
        steps.append({"halt": None, "id": "after"})
        if successor == "explicit":
            terminal["next"] = "after"
    definition = ProcedureInput.model_validate(
        {**definition.spec.model_dump(mode="json", by_alias=True), "steps": steps}
    )
    if successor is None:
        with pb.tx(because="Preview capture terminal.", dry_run=True) as ok_tx:
            ok_tx.add_definitions(definition)
        assert ok_tx.receipt is not None and ok_tx.receipt.status == "would_accept"
    else:
        with pytest.raises(TxRefusalError) as refused:
            with pb.tx(because="Preview invalid capture terminal.", dry_run=True) as bad_tx:
                bad_tx.add_definitions(definition)
        assert refused.value.outcome is not None
        assert "cruxible.authoring.procedure_definition_invalid" in str(
            refused.value.outcome.frontier
        )
