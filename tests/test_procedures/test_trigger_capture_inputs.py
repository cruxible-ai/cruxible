"""Real retained Source Capture -> pending Line -> exact admitted Source input."""

from datetime import timedelta

import pytest

from cruxible_client.contracts.captures import capture_contract_digest
from cruxible_client.contracts.errors import ExecutionError
from cruxible_client.contracts.line_dispatch import (
    LineDispatchRequest,
    LineEnablementPrincipal,
)
from cruxible_client.contracts.procedures.line_specs import (
    LineSpec,
    line_spec_path,
    render_line_spec,
)
from cruxible_client.contracts.procedures.windows import CaptureEventNameSelector
from cruxible_client.contracts.triggers import CaptureLandingSchedule, WindowCloseSchedule
from cruxible_core.exhaust.records import parse_journal_payload
from cruxible_core.procedures.execution import parse_admission_payload
from cruxible_core.service.procedures.line_dispatch import (
    service_dispatch_line,
    service_enable_line,
    service_match_listening_lines,
)
from cruxible_core.service.procedures.procedure_runs import (
    LineRunRequest,
    TriggerFire,
    _journal,
    _stream,
    service_run_playbill_line,
)
from cruxible_core.storage.cas import BodyAccessContext
from tests.support.lines import line_spec, line_trigger, trigger_members
from tests.test_procedures.test_procedure_source_runs import (
    NOW,
    RELATIVE_PATH,
    SOURCE_ALIAS,
    SOURCE_CAPTURE,
    _accept_more,
    _actor,
    _line_mandate,
    _run,
    _served_line,
    _TestClock,
    _world,
    world_layout,
)
from tests.test_procedures.test_procedure_source_runs import (
    capture_contract as _bare_contract,
)


def capture_contract():  # type: ignore[no-untyped-def]
    """The world's kind as accepted: with the record sets its extracts read."""

    return world_layout(_bare_contract())


LOCAL_OPERATOR = LineEnablementPrincipal(kind="local_operator", label="local-operator")
TRIGGER = "trigger-source-trigger"


def world(  # noqa: PLR0913
    tmp_path,
    *,
    window=False,
    line_budget=None,
    with_owner=False,
    sources=(),
    trigger_input=SOURCE_CAPTURE,
    **kwargs,
):
    # A trigger binds only the Capture; the Procedure reads it through an extract.
    kwargs.setdefault("document", True)
    instance, owner, procedure, root, policy = _world(tmp_path, **kwargs)
    if kwargs.get("historical"):
        from tests.core_support._pc_c_support import capture_contract as frozen_contract

        contract = kwargs.get("contract", frozen_contract())
    else:
        contract = kwargs.get("contract", capture_contract())
    selector = CaptureEventNameSelector(
        capture_contract_identity=contract.identity,
        logical_sources=sources,
    )
    original = _served_line(instance, procedure, policy)
    schedule = CaptureLandingSchedule(event=selector)
    if window:
        from cruxible_client.contracts.procedures.windows import CaptureEventNameWindow

        schedule = WindowCloseSchedule(
            window=CaptureEventNameWindow(event=selector, duration_seconds=60)
        )
    line = line_spec(
        **{
            **original.model_dump(mode="python"),
            "trigger_input": trigger_input,
            "trigger_event": CaptureEventNameSelector(
                capture_contract_identity=contract.identity, logical_sources=sources
            ),
        }
    )
    if line_budget is not None:
        line = line.model_copy(
            update={"budgets": line.budgets.model_copy(update={"max_capture_bytes": line_budget})}
        )

    from cruxible_client.contracts.procedure_mandates import (
        procedure_mandate_path,
        render_procedure_mandate,
    )

    mandate = _line_mandate(line, procedure)
    _accept_more(
        instance,
        owner,
        {
            line_spec_path(line.identity.name): render_line_spec(line),
            procedure_mandate_path(mandate.identity.name): render_procedure_mandate(mandate),
            **trigger_members(
                line_trigger(
                    TRIGGER,
                    line=line.identity.name,
                    schedule=schedule,
                )
            ),
        },
        name="trigger-source-line",
    )
    return (instance, root, line, owner) if with_owner else (instance, root, line)


def event_from(state):
    assert state.status == "succeeded", state
    return next(o.capture_event for o in state.outcomes if o.event_kind == "produced_capture")


def run_line(instance, line, event, at=NOW + timedelta(seconds=2)):
    return service_run_playbill_line(
        instance,
        path_identity_digest=line.identity.name,
        request=LineRunRequest(line=line.identity.name),
        actor_context=_actor(instance),
        caller_rung=2,
        daemon_clock=_TestClock(at),
        # The Trigger's occurrence on this event, as dispatch admits it.
        trigger_fire=TriggerFire(trigger=TRIGGER, event=event),
        # Deliberately no Provider runtime or workspace reader: this input is retained.
    )


def admission(instance, run_id):
    journal, _ = _journal(instance)
    records = journal.select_records(_stream(instance), run_id=run_id, event_kind="admission_bound")
    assert len(records) == 1
    bodies = instance.body_store()
    access = BodyAccessContext(principal_id="test", can_read_body=True)
    raw = bodies.read(
        records[0].record.payload_digest,
        access=access,
    )
    return parse_admission_payload(parse_journal_payload(raw), bodies=bodies, access=access)


@pytest.mark.parametrize("privacy", ["direct_allowed", "pseudonymous_required"])
def test_trigger_capture_is_consumed_without_provider_or_workspace_read(
    tmp_path, monkeypatch, privacy
):
    from cruxible_core.procedures.execution import ProcedureExecutor
    from cruxible_core.procedures.terminal_dependencies import (
        admitted_capture_token,
        produced_capture_token,
    )

    seeded = {}
    original_seed = ProcedureExecutor._seed_state

    def observe_seed(self, prepared):
        state = original_seed(self, prepared)
        if prepared.admission.landed_capture_inputs:
            seeded[prepared.admission.run_id] = state
        return state

    monkeypatch.setattr(ProcedureExecutor, "_seed_state", observe_seed)
    contract = capture_contract()
    contract = contract.model_copy(
        update={
            "retention_erasure_policy": contract.retention_erasure_policy.model_copy(
                update={"selector_privacy": privacy}
            )
        }
    )
    instance, root, line = world(tmp_path, contract=contract)
    produced, _ = _run(instance, root)
    event = event_from(produced)
    (root / RELATIVE_PATH).write_text('{"severity":"low"}')
    later, _ = _run(instance, root, evaluation_time=NOW + timedelta(seconds=1))
    event_from(later)
    consumed = run_line(instance, line, event)
    assert consumed.status == "succeeded", consumed.model_dump(mode="json")
    assert consumed.result == {"severity": "high"}
    bound = admission(instance, consumed.run_id)
    assert (
        bound.admission.landed_capture_inputs[0].capture_digest
        == produced.source_observations[0].capture_digest
    )
    assert bound.admission.trigger_binding.event == event
    assert bound.acquisition_plan.external_occurrences == ()
    assert len(bound.admission_material_manifest.members) == 1
    assert bound.admission.selection_decision.decisions[0].disposition == "selected"
    capture_digest = produced.source_observations[0].capture_digest
    state = seeded[consumed.run_id]
    assert admitted_capture_token(capture_digest) in state.provenance["result"].whole
    assert produced_capture_token(capture_digest) not in state.provenance["result"].whole
    assert state.facts[capture_digest].acquisition_input_name == SOURCE_CAPTURE
    from cruxible_core.procedures.terminal_dependencies import (
        build_terminal_item_manifest,
        derive_terminal_item_facts,
    )

    tokens = state.provenance["result"].whole
    manifest = build_terminal_item_manifest(
        tokens, run_id=consumed.run_id, terminal_node_id="return", item_key="result"
    )
    facts = derive_terminal_item_facts(
        tokens,
        manifest=manifest,
        child_index=0,
        facts=state.facts,
        outcomes=tuple(state.outcomes.values()),
    )
    assert facts.selector_privacy == privacy
    assert facts.source_coverage[0].input_name == SOURCE_CAPTURE
    assert facts.source_coverage[0].disposition == "consumed"
    assert facts.source_coverage[0].capture_digests == (capture_digest,)


def test_a_trigger_substitutes_its_one_capture_output_by_name(tmp_path):
    """The call does not run: its one capture field binds the triggering Capture."""

    instance, root, line = world(tmp_path, trigger_input=SOURCE_CAPTURE)
    produced, _ = _run(instance, root)
    event = event_from(produced)

    consumed = run_line(instance, line, event)

    assert consumed.status == "succeeded", consumed.model_dump(mode="json")
    assert consumed.result == {"severity": "high"}
    bound = admission(instance, consumed.run_id)
    assert bound.acquisition_plan.external_occurrences == ()
    (landed,) = bound.admission.landed_capture_inputs
    assert landed.input_name == SOURCE_CAPTURE
    assert landed.capture_digest == produced.source_observations[0].capture_digest


def test_a_bare_alias_trigger_is_refused_naming_its_capture_output(tmp_path):
    """One spelling per role: a trigger names the capture output, <alias>.<field>."""

    from cruxible_client.contracts.procedures.trigger_rules import validate_trigger_input
    from cruxible_core.service.procedures.procedure_runs import _accepted_procedure

    instance, _root, line = world(tmp_path)
    accepted = _accepted_procedure(
        instance,
        coordinate=instance.accepted_coordinate(),
        name=line.procedure.target.name,
        bind_references=True,
    )
    bare = line.model_copy(update={"trigger_input": SOURCE_ALIAS})
    problem = validate_trigger_input(bare, accepted)
    assert problem is not None and "trigger_target_unknown" in problem
    assert repr(SOURCE_CAPTURE) in problem


def test_pending_dispatch_and_restart_keep_the_same_capture_binding(tmp_path):
    from cruxible_core.runtime.instance import PlaybillInstance
    from cruxible_core.service.procedures.procedure_runs import service_get_playbill_procedure_run
    from cruxible_core.storage.material_reservations import ProcedureMaterialReservationStore

    instance, root, line = world(tmp_path)
    actor = _actor(instance)
    service_enable_line(
        instance,
        line.identity.name,
        principal=LOCAL_OPERATOR,
        actor=actor,
        now=NOW - timedelta(seconds=1),
        daemon_id="test",
    )
    producer, _ = _run(instance, root)
    event = event_from(producer)
    now = NOW + timedelta(seconds=2)
    service_match_listening_lines(instance, actor=actor, now=now, daemon_id="test")
    (root / RELATIVE_PATH).unlink()
    dispatched = service_dispatch_line(
        instance, line.identity.name, LineDispatchRequest(), actor=actor, now=now, caller_rung=2
    )
    assert len(dispatched.items) == 1 and dispatched.items[0].status == "admitted", dispatched
    run_id = dispatched.items[0].run_id
    result = service_get_playbill_procedure_run(instance, run_id=run_id)
    assert result.status == "succeeded" and result.result == {"severity": "high"}
    original = admission(instance, run_id)
    assert not ProcedureMaterialReservationStore(instance.body_store().reservation_root).active()
    reopened = PlaybillInstance.open(instance.root, trust_root=instance.trust_root)
    # Even loss of the original Capture after completion cannot cause a retry to acquire a new one.
    reopened.body_store().erase(original.admission.landed_capture_inputs[0].capture_digest)
    replay = run_line(reopened, line, event, at=now + timedelta(days=1))
    assert replay.run_id == run_id and replay.result == result.result
    assert admission(reopened, run_id) == original


@pytest.mark.parametrize(
    "failure", ["missing_envelope", "missing_body", "stale", "wrong_event", "budget"]
)
def test_trigger_input_refuses_before_admission_without_refetch(tmp_path, failure):
    from cruxible_client.contracts.captures import parse_capture_envelope
    from cruxible_core.service.procedures.procedure_runs import procedure_line_partition

    instance, root, line = world(tmp_path)
    produced, _ = _run(instance, root)
    event = event_from(produced)
    digest = produced.source_observations[0].capture_digest
    bodies = instance.body_store()
    now = NOW + timedelta(seconds=2)
    if failure == "missing_envelope":
        bodies.erase(digest)
    elif failure == "missing_body":
        envelope = parse_capture_envelope(
            bodies.read(digest, access=BodyAccessContext(principal_id="test", can_read_body=True))
        )
        bodies.erase(envelope.commitment.digest)
    elif failure == "stale":
        now += timedelta(hours=2)
    elif failure == "wrong_event":
        # A forged event coordinate cannot redirect a valid Capture binding.
        from cruxible_client.contracts.procedures.windows import TriggerEventReference

        event = TriggerEventReference(
            **{**event.model_dump(), "record_digest": "sha256:" + "a" * 64}
        )
        refused = run_line(instance, line, event, at=now)
        assert refused.status == "admission_refused"
        assert refused.terminal.code == "trigger_capture_invalid"
        assert not refused.terminal.retryable
        return
    else:
        # Exercise the admission budget independently of acquisition-time provider caps.
        from cruxible_client.contracts.procedures.acquisition_rules import (
            resolve_acquisition_rules,
        )
        from cruxible_core.service.procedures.procedure_runs import (
            _accepted_procedure,
        )
        from cruxible_core.service.procedures.trigger_inputs import bind_trigger_capture
        from tests.test_procedures.test_procedure_source_runs import _policy

        accepted = _accepted_procedure(
            instance,
            coordinate=instance.accepted_coordinate(),
            name=line.procedure.target.name,
            bind_references=True,
        )
        contract = capture_contract()
        rules = resolve_acquisition_rules((SOURCE_CAPTURE,), line_rules={SOURCE_CAPTURE: _policy()})
        with pytest.raises(ExecutionError, match="bound read budget") as error:
            bind_trigger_capture(
                instance,
                line=line,
                procedure=accepted,
                event=event,
                contracts={capture_contract_digest(contract).tagged: contract},
                rules=rules,
                evaluation_time=now,
                max_bytes=1,
            )
        assert error.value.refusal_code == "trigger_capture_over_budget"
        assert not error.value.retryable
        assert error.value.details["limiting_budget"] == "line"
        return
    refused = run_line(instance, line, event, at=now)
    assert refused.run_id is None and refused.status == "admission_refused", refused
    assert refused.terminal.code == (
        "trigger_capture_stale" if failure == "stale" else "trigger_capture_unavailable"
    )
    journal, _ = _journal(instance)
    assert not journal.select_records(
        _stream(instance),
        partition_id=procedure_line_partition(line.identity),
        event_kind="admission_bound",
    )


def test_late_event_window_consumes_its_anchor_capture(tmp_path):
    instance, root, line = world(tmp_path, window=True)
    producer, _ = _run(instance, root)
    event = event_from(producer)
    result = run_line(instance, line, event, at=NOW + timedelta(minutes=5))
    assert result.status == "succeeded", result
    bound = admission(instance, result.run_id).admission
    assert bound.trigger_binding.window.starts_at == NOW
    assert bound.trigger_binding.window.ends_at == NOW + timedelta(seconds=60)
    assert (
        bound.landed_capture_inputs[0].capture_digest
        == producer.source_observations[0].capture_digest
    )


def test_line_input_authoring_law_and_frozen_compiler_boundary(tmp_path):
    from pydantic import ValidationError

    from cruxible_client.contracts.artifacts import ArtifactIdentity
    from cruxible_client.contracts.authoring.models import LineAuthoringPayload
    from cruxible_client.contracts.procedures.line_specs import (
        evaluate_line_spec_law,
        parse_line_spec,
    )
    from cruxible_core.authoring.lowering import _render_line_member
    from cruxible_core.service.procedures.procedure_runs import _accepted_procedure

    instance, _, line = world(tmp_path)
    tree = instance.tree_at(instance.accepted_coordinate().git_oid)
    # Authoring declares the event the trigger input accepts, read from its Source.
    payload = LineAuthoringPayload(
        name="second-consumer",
        procedure_name=line.procedure.target.name,
        max_authority="observe",
        trigger_input=SOURCE_CAPTURE,
    )
    from cruxible_core.authoring.lowering import _line_provider_resolver

    path, raw, _ = _render_line_member(
        payload,
        tree=tree,
        resolve_provider=_line_provider_resolver(instance, instance.accepted_coordinate(), tree),
    )
    authored = parse_line_spec(raw, path=path)
    assert isinstance(authored, LineSpec) and authored.trigger_input == SOURCE_CAPTURE
    assert authored.trigger_event == line.trigger_event
    with pytest.raises(ValidationError, match="accepted trigger_event come together"):
        type(line).model_validate({**line.model_dump(mode="python"), "trigger_event": None})
    accepted = _accepted_procedure(
        instance,
        coordinate=instance.accepted_coordinate(),
        name=line.procedure.target.name,
        bind_references=True,
    )
    wrong = line.trigger_event.model_copy(
        update={
            "capture_contract_identity": ArtifactIdentity(
                kind="CaptureContract", name="wrong-contract"
            )
        }
    )
    bad_event = line.model_copy(update={"trigger_event": wrong})
    for bad in (line.model_copy(update={"trigger_input": "result"}), bad_event):
        verdict = evaluate_line_spec_law(
            bad,
            path=line_spec_path(bad.identity.name),
            procedure=accepted,
            predecessor=None,
        )
        assert verdict.verdict == "refused"
        assert verdict.diagnostics[0].code == "cruxible.line.trigger_input_mismatch"


@pytest.mark.parametrize("failure", ["boundary", "head_moved", "unexpected"])
def test_trigger_input_reservations_release_on_failed_admission(tmp_path, monkeypatch, failure):
    import cruxible_core.service.procedures.procedure_runs as runs
    from cruxible_core.procedures.execution import ProcedureBoundaryRefused
    from cruxible_core.storage.material_reservations import ProcedureMaterialReservationStore

    instance, root, line = world(tmp_path)
    produced, _ = _run(instance, root)
    event = event_from(produced)
    store = ProcedureMaterialReservationStore(instance.body_store().reservation_root)
    original_activate = runs._activate_writer

    def fail(*args, **kwargs):
        assert store.active(), "failure must happen after material is reserved"
        if failure == "boundary":
            raise ProcedureBoundaryRefused("test", "boundary refused")
        if failure == "head_moved":
            raise runs.ProcedureRunNotCurrent("accepted coordinate advanced")
        raise RuntimeError("unexpected failure")

    if failure == "head_moved":

        def activate(*args, **kwargs):
            original_activate(*args, **kwargs)
            fail()

        monkeypatch.setattr(runs, "_activate_writer", activate)
    else:
        monkeypatch.setattr(runs, "service_execute_direct_procedure", fail)
    if failure == "boundary":
        assert run_line(instance, line, event).status == "admission_refused"
    else:
        with pytest.raises((RuntimeError, runs.ProcedureRunNotCurrent)):
            run_line(instance, line, event)
    assert not store.active()
    journal, _ = _journal(instance)
    assert len(journal.select_records(_stream(instance), event_kind="admission_bound")) == 1


@pytest.mark.parametrize("failure", ["stale", "missing_envelope", "missing_body"])
def test_unusable_occurrence_closes_without_starving_later_capture(tmp_path, failure):
    from cruxible_client.contracts.captures import parse_capture_envelope
    from cruxible_client.contracts.line_dispatch import LineEvaluateRequest
    from cruxible_core.exhaust.line_dispatch import LineDispatchStore
    from cruxible_core.service.procedures.line_dispatch import service_evaluate_line

    instance, root, line = world(tmp_path)
    actor = _actor(instance)
    first, _ = _run(instance, root)
    digest = first.source_observations[0].capture_digest
    bodies = instance.body_store()
    if failure == "missing_body":
        envelope = parse_capture_envelope(
            bodies.read(digest, access=BodyAccessContext(principal_id="test", can_read_body=True))
        )
        digest = envelope.commitment.digest
    original_bytes = bodies.read(
        digest, access=BodyAccessContext(principal_id="test", can_read_body=True)
    )
    if failure != "stale":
        bodies.erase(digest)
    later = NOW + (timedelta(hours=2) if failure == "stale" else timedelta(seconds=10))
    (root / RELATIVE_PATH).write_text('{"severity":"low"}')
    _run(instance, root, evaluation_time=later)
    now = later + timedelta(seconds=2)
    evaluated = service_evaluate_line(
        instance,
        line.identity.name,
        LineEvaluateRequest(since=NOW, until=now),
        actor=actor,
        now=now,
    )
    assert len(evaluated.occurrences) == 2
    first_id = next(
        o.occurrence_id for o in evaluated.occurrences if o.binding.event == event_from(first)
    )
    # One at a time (dispatch drains every pending occurrence by default), so the
    # later Capture's admission below is proven separately from the closed one.
    rejected = service_dispatch_line(
        instance,
        line.identity.name,
        LineDispatchRequest(limit=1),
        actor=actor,
        now=now,
        caller_rung=2,
    ).items[0]
    assert rejected.occurrence_id == first_id
    assert rejected.status == "rejected"
    assert rejected.refusal.code == (
        "trigger_capture_stale" if failure == "stale" else "trigger_capture_unavailable"
    )
    assert not rejected.refusal.retryable
    assert rejected.detail == rejected.refusal.message
    assert rejected.refusal.repair.hand_edit.required_change
    LineDispatchStore(instance).path.unlink()
    # Re-evaluation cannot silently revive closed work, even after rebuilding SQLite.
    repeated = service_evaluate_line(
        instance,
        line.identity.name,
        LineEvaluateRequest(since=NOW, until=now),
        actor=actor,
        now=now,
    )
    closed = next(o for o in repeated.occurrences if o.occurrence_id == first_id)
    assert closed.dispatch_status == "rejected"
    assert not closed.pending
    admitted = service_dispatch_line(
        instance, line.identity.name, LineDispatchRequest(), actor=actor, now=now, caller_rung=2
    ).items[0]
    assert admitted.status == "admitted" and admitted.occurrence_id != first_id
    check = service_evaluate_line(
        instance, line.identity.name, LineEvaluateRequest(dry_run=True), actor=None, now=now
    )
    assert (
        next(o for o in check.occurrences if o.occurrence_id == first_id).dispatch_status
        == "rejected"
    )
    if failure != "stale":
        bodies.store(original_bytes)
        retry = service_dispatch_line(
            instance,
            line.identity.name,
            LineDispatchRequest(occurrence_id=first_id, retry=True),
            actor=actor,
            now=now,
            caller_rung=2,
        )
        assert retry.items[0].status == "admitted"


@pytest.mark.skip(
    reason=(
        "needs a maintainer decision on F10's closed refusal vocabulary: the "
        "oversized read that this test expects to land as evidence (then "
        "refuse later, at dispatch) now hits workspace.file's zero-declared- "
        "refusals gap (see test_procedure_source_runs.py's "
        "test_a_required_rule_refuses_the_same_declined_read_at_the_source_node "
        "finding) and fails as an internal_failed provider_protocol_violation "
        "during the read itself, not at the later successor/retry stage this "
        "test is actually about."
    )
)
def test_over_budget_occurrence_closes_then_requires_successor_for_retry(tmp_path):
    from cruxible_client.contracts.artifacts import ArtifactLifecycle
    from cruxible_client.contracts.line_dispatch import LineEvaluateRequest
    from cruxible_client.contracts.procedures.line_specs import line_spec_digest
    from cruxible_core.exhaust.line_dispatch import LineDispatchStore
    from cruxible_core.service.procedures.line_dispatch import service_evaluate_line

    instance, root, line, owner = world(
        tmp_path,
        contents=b'{"severity":"' + b"h" * 3000 + b'"}',
        line_budget=1024,
        with_owner=True,
    )
    actor = _actor(instance)
    first, _ = _run(instance, root)
    first_event = event_from(first)
    (root / RELATIVE_PATH).write_text('{"severity":"low"}')
    _run(instance, root, evaluation_time=NOW + timedelta(seconds=10))
    now = NOW + timedelta(seconds=12)
    evaluated = service_evaluate_line(
        instance,
        line.identity.name,
        LineEvaluateRequest(since=NOW, until=now),
        actor=actor,
        now=now,
    )
    first_id = next(
        o.occurrence_id for o in evaluated.occurrences if o.binding.event == first_event
    )
    rejected = service_dispatch_line(
        instance,
        line.identity.name,
        LineDispatchRequest(limit=1),
        actor=actor,
        now=now,
        caller_rung=2,
    ).items[0]
    assert rejected.occurrence_id == first_id and rejected.status == "rejected"
    assert rejected.refusal.code == "trigger_capture_over_budget"
    assert not rejected.refusal.retryable
    assert rejected.refusal.details["effective_max_bytes"] == 1024
    assert rejected.refusal.details["limiting_budget"] == "line"
    LineDispatchStore(instance).path.unlink()
    small = service_dispatch_line(
        instance,
        line.identity.name,
        LineDispatchRequest(),
        actor=actor,
        now=now,
        caller_rung=2,
    ).items[0]
    assert small.status == "admitted" and small.occurrence_id != first_id
    retry_request = LineDispatchRequest(occurrence_id=first_id, retry=True)
    assert (
        service_dispatch_line(
            instance,
            line.identity.name,
            retry_request,
            actor=actor,
            now=now,
            caller_rung=2,
        )
        .items[0]
        .status
        == "rejected"
    )
    successor = line.model_copy(
        update={
            "budgets": line.budgets.model_copy(update={"max_capture_bytes": 4096}),
            "lifecycle": ArtifactLifecycle(predecessor_digest=line_spec_digest(line).tagged),
        }
    )
    _accept_more(
        instance,
        owner,
        {line_spec_path(line.identity.name): render_line_spec(successor)},
        name="larger-line-budget",
    )
    retried = service_dispatch_line(
        instance,
        line.identity.name,
        retry_request,
        actor=actor,
        now=now,
        caller_rung=2,
    ).items[0]
    assert retried.status == "admitted", retried
    assert admission(instance, retried.run_id).admission.trigger_binding.event == first_event


def test_a_line_states_its_authority_as_a_verb_and_defaults_to_the_procedure(tmp_path):
    import json

    from cruxible_client.contracts.authoring.models import LineAuthoringPayload
    from cruxible_client.contracts.procedures.line_specs import (
        AUTHORITY_RUNG,
        line_requested_rung,
        parse_line_spec,
    )
    from cruxible_core.authoring.lowering import _render_line_member
    from cruxible_core.service.procedures.procedure_runs import _accepted_procedure

    instance, _, line = world(tmp_path)
    tree = instance.tree_at(instance.accepted_coordinate().git_oid)
    accepted = _accepted_procedure(
        instance,
        coordinate=instance.accepted_coordinate(),
        name=line.procedure.target.name,
        bind_references=True,
    )
    capability = accepted.procedure.definition.terminal_capability
    from cruxible_core.authoring.lowering import _line_provider_resolver

    path, raw, _ = _render_line_member(
        LineAuthoringPayload(
            name="manual-consumer",
            procedure_name=line.procedure.target.name,
        ),
        tree=tree,
        resolve_provider=_line_provider_resolver(instance, instance.accepted_coordinate(), tree),
    )
    manual = parse_line_spec(raw, path=path)
    assert isinstance(manual, LineSpec) and manual.trigger_input is None
    wire = json.loads(raw)
    assert "requested_terminal_rung" not in wire and "trigger_policy" not in wire
    assert wire["max_authority"] == manual.max_authority
    assert AUTHORITY_RUNG[manual.max_authority] == capability == line_requested_rung(manual)

    # The law's capability check reads the same internal value the verb maps to.
    above = next(verb for verb, rung in AUTHORITY_RUNG.items() if rung > capability)
    assert line_requested_rung(manual.model_copy(update={"max_authority": above})) > capability


def test_a_line_that_binds_its_trigger_capture_accepts_only_triggers_on_that_event(tmp_path):
    from cruxible_client.contracts.triggers import CadenceSchedule
    from cruxible_core.proposals.proposals import AuthenticatedActor, ProposalAdmissionRequest

    instance, _root, line = world(tmp_path)

    def submit(trigger, name):  # type: ignore[no-untyped-def]
        base = instance.accepted_coordinate()
        tree = instance.tree_at(base.git_oid)
        tree.update(trigger_members(trigger))
        return instance.proposal_service().submit(
            actor=AuthenticatedActor(actor_id="owner"),
            request=ProposalAdmissionRequest(
                target_ref=f"refs/proposals/owner/{name}", proposed_base_oid=base.git_oid
            ),
            candidate_tree=tree,
            timestamp="2026-08-21T12:30:00.000000Z",
        )

    ticking = submit(
        line_trigger(
            "consume-hourly",
            line=line.identity.name,
            schedule=CadenceSchedule(interval_seconds=3600),
        ),
        "tick",
    )
    assert ticking.candidate is None
    assert [item.code for item in ticking.evaluation.diagnostics] == [
        "cruxible.trigger.event_not_accepted"
    ]
    second = submit(
        line_trigger(
            "consume-again",
            line=line.identity.name,
            schedule=CaptureLandingSchedule(event=line.trigger_event),
        ),
        "again",
    )
    assert second.candidate is not None, second.evaluation.diagnostics


@pytest.mark.parametrize(
    "source, allowed", [("commerce.production.orders", True), ("other.source", False)]
)
def test_trigger_capture_input_enforces_the_recorded_source(tmp_path, source, allowed):
    instance, root, line = world(tmp_path, sources=(source,))
    produced, _ = _run(instance, root)
    consumed = run_line(instance, line, event_from(produced))
    if allowed:
        assert consumed.status == "succeeded", consumed
        assert consumed.result == {"severity": "high"}
    else:
        assert consumed.status == "admission_refused", consumed
        assert consumed.terminal.code == "trigger_capture_invalid"
