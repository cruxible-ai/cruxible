"""A refused intent whose only fault is a stale base advances on preflight."""

from __future__ import annotations

from pathlib import Path

from cruxible_client.contracts.claim_types import claim_type_path, parse_claim_type
from cruxible_client.contracts.projection import AcceptedCoordinate
from cruxible_client.contracts.query.definitions import (
    query_definition_path,
    render_query_definition,
)
from cruxible_core.proposals.proposals import AuthenticatedActor
from tests.core_support._adoption_fixture import _query_definition
from tests.core_support._support import initialize_local
from tests.test_authoring.test_authoring_change_set_intents import (
    _accept,
    _change_set,
    _claim,
    _coordinator,
    _create,
    _seed,
)
from tests.test_authoring.test_authoring_preflight import (
    TIMESTAMP,
    _seed_claim_surface,
    _working_payload,
)
from tests.test_claims.test_claims import _claim_type
from tests.test_indexes.test_resolution_contracts import _accept_tree


def _advance_accepted_head(instance, owner) -> None:  # type: ignore[no-untyped-def]
    tree = instance.tree_at(instance.accepted_coordinate().git_oid)
    path = claim_type_path(_claim_type().predicate)
    claim_type = parse_claim_type(tree[path], path=path)
    query = _query_definition(91, claim_type)
    tree[query_definition_path(query.identity.name)] = render_query_definition(query)
    _accept_tree(
        instance,
        owner,
        tree,
        timestamp="2026-08-21T12:01:00.000000Z",
        proposal_name="advance-for-rebase",
    )


def test_stale_base_refusal_advances_the_intent_when_it_passes_at_head(tmp_path: Path) -> None:
    instance, owner = initialize_local(tmp_path)
    _seed(instance, owner)
    coordinator = _coordinator(instance)
    actor = AuthenticatedActor(actor_id="owner")
    intent = coordinator.create(
        actor=actor,
        payload=_change_set(
            _claim(subject_id="wi-late", qualifier="late"),
            _claim(qualifier="here"),
        ),
        canonical_timestamp=TIMESTAMP,
    ).intent
    assert coordinator.preflight(intent.intent_id, actor=actor).verdict == "refused"
    # The missing Subject is accepted underneath the intent's base.
    advance = coordinator.create(
        actor=actor, payload=_change_set(_create("wi-late")), canonical_timestamp=TIMESTAMP
    ).intent
    _accept(instance, owner, coordinator, advance.intent_id, actor)
    head = AcceptedCoordinate.from_internal(instance.accepted_coordinate())

    first = coordinator.preflight(intent.intent_id, actor=actor)
    advanced = coordinator.get(intent.intent_id, actor=actor).intent
    again = coordinator.preflight(intent.intent_id, actor=actor)

    assert first.verdict == again.verdict == "passed"
    assert first.certificate.accepted_coordinate == head
    assert advanced.base_coordinate == head
    assert advanced.intent_id == intent.intent_id
    assert advanced.semantic_identity == intent.semantic_identity
    assert advanced.payload_digest == intent.payload_digest
    assert advanced.canonical_timestamp == intent.canonical_timestamp
    assert advanced.intent_revision == intent.intent_revision + 1
    # A second preflight at the same head is not a second advance.
    assert coordinator.get(intent.intent_id, actor=actor).intent.intent_revision == (
        advanced.intent_revision
    )


def test_payload_fault_keeps_the_intent_on_its_base(tmp_path: Path) -> None:
    instance, owner = initialize_local(tmp_path)
    _seed_claim_surface(instance, owner)
    coordinator = _coordinator(instance)
    actor = AuthenticatedActor(actor_id="owner")
    created = coordinator.create(
        actor=actor,
        payload=_working_payload(occurrence_count=2),
        canonical_timestamp=TIMESTAMP,
    ).intent
    assert coordinator.preflight(created.intent_id, actor=actor).verdict == "refused"
    _advance_accepted_head(instance, owner)

    refused = coordinator.preflight(created.intent_id, actor=actor)

    assert refused.verdict == "refused"
    assert "cruxible.authoring.working_selection_ambiguous" in {
        diagnostic.code for diagnostic in refused.frontier.diagnostics
    }
    after = coordinator.get(created.intent_id, actor=actor).intent
    assert after.base_coordinate == created.base_coordinate
    assert after.intent_revision == created.intent_revision


def _slotted_line_world(tmp_path: Path, *builds: object) -> tuple[object, object]:
    """An initialized instance with the slotted compute capability and Procedure, and ``builds``."""

    from tests.core_support._identity_support import accept_tree
    from tests.support.capabilities import ensure_workspace_file_capability
    from tests.support.operation_world import (
        author_procedure,
        build_files,
        contract_files,
        slotted_spec,
    )

    instance, owner = initialize_local(tmp_path)
    files = dict(contract_files())
    for build in builds:
        files.update(build_files(build))  # type: ignore[arg-type]
    accept_tree(instance, files, name="slot-contracts")
    ensure_workspace_file_capability(instance)
    author_procedure(instance, slotted_spec())
    return instance, owner


def _line_input(
    *, name: str = "test.slotted-line", bindings: dict[str, str] | None = None
) -> object:
    from cruxible_client.contracts.authoring.inputs import LineInput
    from tests.support.operation_world import PROCEDURE

    return LineInput.model_validate(
        {
            "kind": "line",
            "name": name,
            "procedure_name": PROCEDURE,
            "bindings": dict(bindings or {}),
            "acquisition": {},
            "findings": {},
            "parameters": {"value": 1},
            "max_authority": "observe",
            "occurrence_epoch": 1,
        }
    )


def _automation_change_set(line_name: str = "test.slotted-line") -> object:
    """A ChangeSet whose canonical member order places a Contract at 0 and a Line at 1."""

    from cruxible_client.contracts.authoring.inputs import ChangeSetInput
    from tests.support.operation_world import PROCEDURE

    return ChangeSetInput.model_validate(
        {
            "kind": "change_set",
            "members": [
                {
                    "kind": "contract",
                    "name": "test.automation-note",
                    "version": 1,
                    "fields": {"note": "string"},
                },
                {
                    "kind": "line",
                    "name": line_name,
                    "procedure_name": PROCEDURE,
                    "bindings": {},
                    "acquisition": {},
                    "findings": {},
                    "parameters": {"value": 1},
                    "max_authority": "observe",
                    "occurrence_epoch": 1,
                },
            ],
        }
    )


def test_stale_intent_slot_unfilled_rebases_after_provider_install_and_dry_run(
    tmp_path: Path,
) -> None:
    """B5: submit before install (refused) -> install provider -> dry-run -> resubmit succeeds."""

    from cruxible_client.contracts.authoring_landing import AuthoringLanded, AuthoringRefused
    from cruxible_client.contracts.procedures.line_specs import line_spec_path, parse_line_spec
    from cruxible_core.service.authoring.landing import service_land_authoring_submit
    from tests.core_support._identity_support import accept_tree
    from tests.support.operation_world import build_files, operation_build

    instance, _owner = _slotted_line_world(tmp_path)
    coordinator = _coordinator(instance)
    actor = AuthenticatedActor(actor_id="owner")
    payload = _automation_change_set()
    pre_install_head = AcceptedCoordinate.from_internal(instance.accepted_coordinate())

    # 1. Submit before provider install: refused cleanly in preflight (no HTTP 400 escape),
    # preserving code, ChangeSet member path, and HandEdit repair.
    first = coordinator.submit_input(
        actor=actor,
        input=payload,  # type: ignore[arg-type]
        canonical_timestamp=TIMESTAMP,
    )
    first_landed = service_land_authoring_submit(
        coordinator,
        actor=actor,
        submitted=first,
        accept="if_allowed",
        may_activate=True,
    )
    assert isinstance(first_landed.outcome, AuthoringRefused)
    assert first.status.state == "preflight_refused"
    assert first.status.proposal_id is None
    assert first.intent.base_coordinate == pre_install_head
    assert first.intent.last_preflight is not None
    assert first.intent.last_preflight.verdict == "refused"
    (diagnostic,) = first.intent.last_preflight.frontier.diagnostics
    assert diagnostic.code == "cruxible.line.slot_unfilled"
    assert diagnostic.stage == "lowering"
    assert diagnostic.offending_element == "members[1].bindings"
    assert "No live operation serves slot `compute` (test.compute@1, pure)." in diagnostic.message
    assert diagnostic.repairs
    assert "cruxible provider install" in diagnostic.repairs[0].description

    # 2. Install the provider (accepted head moves forward).
    build = operation_build()
    accept_tree(instance, build_files(build), name="install-triage")
    post_install_head = AcceptedCoordinate.from_internal(instance.accepted_coordinate())
    assert post_install_head != pre_install_head

    # 3. Dry-run previews cleanly at the new head without touching the stored intent.
    _preview_intent, preview = coordinator.preview_input(
        actor=actor,
        input=payload,  # type: ignore[arg-type]
        canonical_timestamp=TIMESTAMP,
    )
    assert preview.result.verdict == "passed"
    still_pre_install = coordinator.get(first.intent.intent_id, actor=actor).intent
    assert still_pre_install.base_coordinate == pre_install_head

    # 4. Resubmit byte-identical input: deduplicates to the same intent, rebases to head,
    # binds the newly installed build, and activates cleanly.
    resubmitted = coordinator.submit_input(
        actor=actor,
        input=payload,  # type: ignore[arg-type]
        canonical_timestamp=TIMESTAMP,
    )
    assert resubmitted.intent.intent_id == first.intent.intent_id
    assert resubmitted.intent.base_coordinate == post_install_head
    assert resubmitted.intent.intent_revision == first.intent.intent_revision + 1
    assert resubmitted.status.proposal_id is not None
    assert resubmitted.status.state == "ready_to_activate"

    landed = service_land_authoring_submit(
        coordinator,
        actor=actor,
        submitted=resubmitted,
        accept="if_allowed",
        may_activate=True,
    )
    assert isinstance(landed.outcome, AuthoringLanded)
    tree = instance.tree_at(instance.accepted_coordinate().git_oid)
    line = parse_line_spec(
        tree[line_spec_path("test.slotted-line")],
        path=line_spec_path("test.slotted-line"),
    )
    assert line.bindings["compute"].build.target == build.identity
    assert line.bindings["compute"].operation == "compute"


def test_genuinely_unfilled_and_ambiguous_slots_refuse_with_code_member_path_and_repair(
    tmp_path: Path,
) -> None:
    """B5: genuinely unfilled / ambiguous slots refuse with exact code, member path, and repair."""

    from tests.core_support._identity_support import accept_tree
    from tests.support.operation_world import build_files, operation_build

    # Standalone Line with zero fitting providers.
    instance, _owner = _slotted_line_world(tmp_path)
    coordinator = _coordinator(instance)
    actor = AuthenticatedActor(actor_id="owner")

    unfilled = coordinator.submit_input(
        actor=actor,
        input=_line_input(),  # type: ignore[arg-type]
        canonical_timestamp=TIMESTAMP,
    )
    assert unfilled.status.state == "preflight_refused"
    assert unfilled.intent.last_preflight is not None
    (unfilled_diag,) = unfilled.intent.last_preflight.frontier.diagnostics
    assert unfilled_diag.code == "cruxible.line.slot_unfilled"
    assert unfilled_diag.offending_element == "bindings"
    assert unfilled_diag.repairs
    assert "Install a provider that serves test.compute" in unfilled_diag.repairs[0].description

    # ChangeSet Line at members[1]: unfilled at head_0, then two fitting providers installed
    # -> resubmitting transitions truthfully to slot_ambiguous at members[1].bindings.
    cs_payload = _automation_change_set()
    cs_unfilled = coordinator.submit_input(
        actor=actor,
        input=cs_payload,  # type: ignore[arg-type]
        canonical_timestamp=TIMESTAMP,
    )
    assert cs_unfilled.status.state == "preflight_refused"
    assert cs_unfilled.intent.last_preflight is not None
    (cs_unfilled_diag,) = cs_unfilled.intent.last_preflight.frontier.diagnostics
    assert cs_unfilled_diag.code == "cruxible.line.slot_unfilled"
    assert cs_unfilled_diag.offending_element == "members[1].bindings"

    first_build = operation_build(build="a")
    second_build = operation_build(build="d")
    accept_tree(
        instance,
        {**build_files(first_build), **build_files(second_build)},
        name="install-two-providers",
    )
    ambiguous_head = AcceptedCoordinate.from_internal(instance.accepted_coordinate())

    cs_ambiguous = coordinator.submit_input(
        actor=actor,
        input=cs_payload,  # type: ignore[arg-type]
        canonical_timestamp=TIMESTAMP,
    )
    assert cs_ambiguous.intent.intent_id == cs_unfilled.intent.intent_id
    assert cs_ambiguous.intent.base_coordinate == ambiguous_head
    assert cs_ambiguous.status.state == "preflight_refused"
    assert cs_ambiguous.intent.last_preflight is not None
    (cs_ambig_diag,) = cs_ambiguous.intent.last_preflight.frontier.diagnostics
    assert cs_ambig_diag.code == "cruxible.line.slot_ambiguous"
    assert cs_ambig_diag.offending_element == "members[1].bindings"
    assert first_build.identity.name in cs_ambig_diag.message
    assert second_build.identity.name in cs_ambig_diag.message
    assert cs_ambig_diag.repairs
    assert "bind `compute` to PROVIDER" in cs_ambig_diag.repairs[0].description

    # Unrelated head advance while still ambiguous keeps the intent on ambiguous_head.
    from tests.support.operation_world import operation

    third_unrelated = operation_build(
        provider_id="unrelated-provider",
        build="b",
        operations=(operation(serves=("test.other",)),),
    )
    accept_tree(instance, build_files(third_unrelated), name="install-unrelated")
    still_ambiguous = coordinator.submit_input(
        actor=actor,
        input=cs_payload,  # type: ignore[arg-type]
        canonical_timestamp=TIMESTAMP,
    )
    assert still_ambiguous.status.state == "preflight_refused"
    after = coordinator.get(cs_ambiguous.intent.intent_id, actor=actor).intent
    assert after.base_coordinate == ambiguous_head
    assert after.intent_revision == cs_ambiguous.intent.intent_revision


def test_submitted_line_proposal_retains_original_base_and_coordinate_binding(
    tmp_path: Path,
) -> None:
    """B5: an already-submitted Line proposal keeps its original base and bound coordinate."""

    from cruxible_client.contracts.artifacts import ArtifactLifecycle
    from cruxible_client.contracts.providers import provider_digest, provider_path, render_provider
    from tests.core_support._identity_support import accept_tree
    from tests.support.operation_world import build_files, operation_build

    first_build = operation_build(build="a")
    instance, _owner = _slotted_line_world(tmp_path, first_build)
    coordinator = _coordinator(instance)
    actor = AuthenticatedActor(actor_id="owner")
    base_head = AcceptedCoordinate.from_internal(instance.accepted_coordinate())

    # Submit the Line intent (leaving the proposal unactivated).
    submitted = coordinator.submit_input(
        actor=actor,
        input=_line_input(),  # type: ignore[arg-type]
        canonical_timestamp=TIMESTAMP,
    )
    assert submitted.status.proposal_id is not None
    assert submitted.status.state == "ready_to_activate"
    assert submitted.intent.base_coordinate == base_head
    original_revision = submitted.intent.intent_revision

    # Install a second fitting build at head: at the new head, an unnamed slot would be
    # ambiguous, so only coordinate-bound lookup at base_head still resolves first_build.
    second_build = operation_build(build="d")
    accept_tree(instance, build_files(second_build), name="install-second")
    assert AcceptedCoordinate.from_internal(instance.accepted_coordinate()) != base_head

    # Retrying submit on the already-submitted intent keeps its original base and binding.
    retried = coordinator.submit_input(
        actor=actor,
        input=_line_input(),  # type: ignore[arg-type]
        canonical_timestamp=TIMESTAMP,
    )
    assert retried.intent.intent_id == submitted.intent.intent_id
    assert retried.intent.base_coordinate == base_head
    assert retried.intent.intent_revision == original_revision
    assert retried.status.proposal_id is not None

    # Even if first_build is subsequently retired (causing preflight refusal against the
    # new head), an already-submitted intent must never rebase its original base coordinate.
    retired_first = first_build.model_copy(
        update={
            "lifecycle": ArtifactLifecycle(
                state="retired",
                predecessor_digest=provider_digest(first_build).tagged,
            )
        }
    )
    accept_tree(
        instance,
        {provider_path(retired_first.identity.name): render_provider(retired_first)},
        name="retire-first",
    )
    conflicted = coordinator.submit_input(
        actor=actor,
        input=_line_input(),  # type: ignore[arg-type]
        canonical_timestamp=TIMESTAMP,
    )
    assert conflicted.intent.intent_id == submitted.intent.intent_id
    assert conflicted.status.state == "conflicted_after_rebase"
    stored = coordinator.get(submitted.intent.intent_id, actor=actor).intent
    assert stored.base_coordinate == base_head
    assert stored.intent_revision == original_revision
