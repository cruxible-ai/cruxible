"""Internal authoring landing respects policy, caller tier, and head races."""

from pathlib import Path

import pytest

from cruxible_client import contracts
from cruxible_client.contracts.authoring.inputs import ClaimInput, lower_authoring_input
from cruxible_client.contracts.authoring_landing import landing_for_surface
from cruxible_core.authoring.coordinator import AuthoringIntentCoordinator
from cruxible_core.proposals.proposals import AuthenticatedActor
from cruxible_core.service.authoring import landing
from cruxible_core.service.authoring.landing import service_land_authoring_submit
from tests.core_support._write_support import KIND, seed_write_surface
from tests.test_authoring.test_authoring_program_stamp import _stamp


@pytest.mark.parametrize("entrypoint", ["input", "compiled", "staged"])
@pytest.mark.parametrize(
    ("self_approval", "may_activate", "accept", "expected"),
    [
        (True, True, "if_allowed", "landed"),
        (False, True, "if_allowed", "independent_approval_required"),
        (True, False, "if_allowed", "activation_not_permitted"),
        (True, True, "never", "accept_never"),
    ],
)
def test_authoring_submit_lands_when_allowed(
    tmp_path: Path, entrypoint, self_approval, may_activate, accept, expected
) -> None:
    instance, _ = seed_write_surface(tmp_path, self_approval=self_approval)
    actor = AuthenticatedActor(actor_id="owner")
    coordinator = AuthoringIntentCoordinator.for_instance(instance)
    value = ClaimInput.model_validate(
        {
            "kind": "claim",
            "subject": f"{KIND}/wi-1",
            "predicate": f"{KIND}.title",
            "object": {"kind": "literal", "value": "land this"},
            "role": "observation",
            "rationale": "Record the observed title.",
            "source": {"kind": "self_source", "body": "land this"},
        }
    )
    before = instance.accepted_coordinate()
    ts = "2026-10-18T12:00:00.000000Z"
    if entrypoint == "input":
        raw = coordinator.submit_input(actor=actor, input=value, canonical_timestamp=ts)
    elif entrypoint == "compiled":
        raw = coordinator.compile_and_submit(
            actor=actor,
            payload=lower_authoring_input(value),
            reference_expectations=(),
            program_stamp=_stamp(),
            canonical_timestamp=ts,
        )
    else:
        intent = coordinator.create_input(actor=actor, input=value, canonical_timestamp=ts).intent
        raw = coordinator.submit(intent.intent_id, actor=actor)
    submitted = service_land_authoring_submit(
        coordinator, actor=actor, submitted=raw, accept=accept, may_activate=may_activate
    )
    if expected == "landed":
        assert isinstance(submitted.outcome, contracts.AuthoringLanded), submitted
        assert submitted.status.state == "accepted"
        assert submitted.outcome.accepted_coordinate == contracts.AcceptedCoordinate.from_internal(
            instance.accepted_coordinate()
        )
        assert instance.accepted_coordinate() != before
        retry_raw = coordinator.submit(submitted.intent["intent_id"], actor=actor)
        retry = service_land_authoring_submit(
            coordinator,
            actor=actor,
            submitted=retry_raw,
            accept="if_allowed",
            may_activate=may_activate,
        )
        assert retry.outcome == submitted.outcome
    else:
        assert isinstance(submitted.outcome, contracts.AuthoringProposed), submitted
        assert submitted.outcome.reason == expected
        assert submitted.outcome.proposal_id == submitted.status.proposal_id
        assert submitted.outcome.proposal_id is not None
        assert submitted.outcome.next is not None
        verb = (
            "approve"
            if expected in {"independent_approval_required", "accept_never"}
            else "activate"
        )
        assert verb in submitted.outcome.next
        repair = submitted.outcome.next_repair
        assert repair is not None and repair.operation == f"cruxible.proposal.{verb}"
        assert repair.arguments["proposal_id"] == submitted.outcome.proposal_id
        mcp = landing_for_surface(submitted.outcome, "mcp")
        sdk = landing_for_surface(submitted.outcome, "sdk")
        assert mcp is not None and sdk is not None
        assert f"cruxible_proposal_{verb}(" in str(mcp.next)
        assert "cx." in str(sdk.next) and "cruxible " not in str(sdk.next)
        if expected == "independent_approval_required":
            assert submitted.outcome.next.endswith("--signer-id reviewer")
            assert "one of: reviewer" in submitted.outcome.message
        assert instance.accepted_coordinate() == before


def test_submit_reports_the_recompiled_candidate_after_a_head_race(tmp_path, monkeypatch):
    from cruxible_client.contracts.claims import claim_path
    from cruxible_core.service.proposals.proposals import _proposal_result
    from tests.test_service.test_write_verbs import _set, _write

    instance, _ = seed_write_surface(tmp_path)
    actor = AuthenticatedActor(actor_id="owner")
    coordinator = AuthoringIntentCoordinator.for_instance(instance)
    activate = landing.service_activate_playbill_proposal
    moved = []

    def racing(target, **kwargs):
        if not moved:
            moved.append(True)
            assert _write(target, _set(f"{KIND}/wi-2", "title", "contender")).status == "accepted"
        return activate(target, **kwargs)

    monkeypatch.setattr(landing, "service_activate_playbill_proposal", racing)
    value = ClaimInput.model_validate(
        {
            "kind": "claim",
            "subject": f"{KIND}/wi-1",
            "predicate": f"{KIND}.title",
            "object": {"kind": "literal", "value": "survives"},
            "role": "observation",
            "rationale": "Record the title",
            "source": {"kind": "self_source", "body": "survives"},
        }
    )
    raw = coordinator.submit_input(
        actor=actor, input=value, canonical_timestamp="2026-10-18T12:00:00.000000Z"
    )
    result = service_land_authoring_submit(
        coordinator, actor=actor, submitted=raw, accept="if_allowed", may_activate=True
    )
    assert isinstance(result.outcome, contracts.AuthoringLanded)
    proposal = _proposal_result(instance, result.outcome.proposal_id)
    assert proposal.admission.readmits is not None and proposal.candidate is not None
    assert result.status.candidate_digest == proposal.candidate.candidate_digest
    assert result.status.proposal_id == result.outcome.proposal_id
    assert result.status == contracts.CandidateStatusRecord.model_validate(
        coordinator.status(result.intent["intent_id"], actor=actor).model_dump(mode="json")
    )
    assert result.intent["candidate_status"] == result.status.model_dump(mode="json")
    member = result.members[0]
    path = claim_path(member["identity"].removeprefix("Claim:"))
    actual = next(item for item in proposal.candidate.members if item.path == path)
    assert member["artifact_digest"] == actual.candidate_artifact_digest
