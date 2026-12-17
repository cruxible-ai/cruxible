"""Historical InvokeNode Procedures refuse at admission; shared spec helpers stay available."""

from datetime import datetime, timezone

import pytest

from cruxible_client.contracts.authoring.inputs import lower_authoring_input
from cruxible_client.contracts.procedures.authored import (
    GuardStep,
    InvokeStep,
    ProjectStep,
)
from cruxible_core.authoring.coordinator import AuthoringIntentCoordinator
from cruxible_core.authoring.preflight import compute_preflight
from cruxible_core.exhaust.records import parse_journal_payload
from cruxible_core.governance.actor_context import GovernedActorContext
from cruxible_core.proposals.proposals import AuthenticatedActor
from cruxible_core.service.procedures.procedure_runs import (
    ProcedureRunRequest,
    _records_for_run,
    service_run_playbill_procedure,
)
from cruxible_core.storage.cas import BodyAccessContext
from tests.core_support._support import initialize_local
from tests.support.procedures import procedure_limits, procedure_spec_data, ref, spec_input
from tests.test_indexes.test_resolution_contracts import _accept_tree

pytestmark = pytest.mark.executor_only

#: The run limits every spec below declares (120 s, no provider calls).
LIMITS = procedure_limits(
    wall_clock="PT120S", provider_calls=0, capture_bytes=0, items=100, repeat_attempts=3
)


def _succeeded(step: str) -> dict[str, object]:
    return {"op": "eq", "left": ref(f"$steps.{step}.succeeded"), "right": {"literal": True}}


def blueprints():
    """Historical child/parent Procedure specs exercising Guard/Halt/Invoke authoring shapes."""

    child = procedure_spec_data(
        procedure="child",
        input={"positive": "bool"},
        output={"label": "string"},
        hard_caps=LIMITS,
        steps=[
            GuardStep(
                guard={"op": "eq", "left": ref("$input.positive"), "right": {"literal": True}},
                else_={"halt": "No work"},
            ),
            ProjectStep(project="label", fields={"label": "ready"}, leaf=True),
        ],
    )
    parent = procedure_spec_data(
        procedure="parent",
        params={"positive": "bool"},
        output={"label": "string"},
        hard_caps=LIMITS,
        steps=[
            InvokeStep(invoke="child", as_="first", input={"positive": ref("$params.positive")}),
            GuardStep(guard=_succeeded("first"), else_={"goto": "halted"}),
            InvokeStep(invoke="child", as_="second", input={"positive": True}),
            GuardStep(guard=_succeeded("second"), else_={"halt": "Second child failed"}),
            ProjectStep(
                project="relabelled",
                fields={"label": ref("$steps.second.value.label")},
                output={"label": "string"},
                leaf=True,
            ),
            ProjectStep(project="halted", fields={"label": "child halted"}, leaf=True),
        ],
    )
    return child, parent


def accept_blueprint(instance, owner, blueprint):
    """Author one spec through the coordinator and accept the tree it proposes."""

    coordinator = AuthoringIntentCoordinator.for_instance(instance)
    actor = AuthenticatedActor(actor_id="owner")
    authored = spec_input(blueprint)
    assert "sha256:" not in authored.model_dump_json()
    assert "artifact_digest" not in authored.model_dump_json()
    compiled = coordinator.compile(
        actor=actor,
        payload=lower_authoring_input(authored),
        canonical_timestamp="2026-08-21T12:02:00.000000Z",
    )
    assert compiled.verdict == "passed", compiled.frontier.model_dump_json()
    pending = next(
        intent
        for intent in coordinator.list_pending(actor=actor).intents
        if intent.semantic_identity == "Procedure:" + blueprint["procedure"]
    )
    lowered = compute_preflight(instance, intent=pending, actor=actor).lowered
    assert lowered is not None
    from cruxible_client.contracts.procedures.artifacts import parse_procedure, procedure_path

    authored_path = procedure_path(blueprint["procedure"])
    assert (
        parse_procedure(
            lowered.proposed_tree[authored_path], path=authored_path
        ).definition.graph_format
        == 8
    )
    _accept_tree(
        instance,
        owner,
        lowered.proposed_tree,
        timestamp="2026-08-21T12:02:00.000000Z",
        proposal_name=blueprint["procedure"],
    )


def payloads(instance, run_id):
    from cruxible_core.procedures.terminal_payloads import join_admission_bound_read

    access = BodyAccessContext(principal_id="test", can_read_body=True)
    bodies = instance.body_store()
    results = []
    for row in _records_for_run(instance, run_id):
        kind = row.record.event_kind
        value = parse_journal_payload(bodies.read(row.record.payload_digest, access=access))
        if kind == "admission_bound":
            value = join_admission_bound_read(value, bodies, access=access)
        results.append((kind, value))
    return results


def test_historical_nested_procedure_refuses_at_admission(tmp_path) -> None:
    instance, owner = initialize_local(tmp_path)
    child, parent = blueprints()
    accept_blueprint(instance, owner, child)
    accept_blueprint(instance, owner, parent)

    state = service_run_playbill_procedure(
        instance,
        name="parent",
        request=ProcedureRunRequest(input={}, parameters={"positive": True}),
        actor_context=GovernedActorContext(
            actor_id="owner",
            actor_type="human_user",
            org_id=instance.descriptor.instance_id,
            operation_id="nested-retired",
            timestamp=datetime(2026, 8, 21, 12, 3, tzinfo=timezone.utc),
        ),
    )
    assert state.status == "admission_refused"
    assert state.terminal is not None and state.terminal.code == "unsupported_node"
