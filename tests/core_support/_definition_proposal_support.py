"""Test-only direct ClaimType / CaptureContract proposal helpers.

The pre-0.8 direct proposal service helpers were retired in Item 17 (S5-01);
live callers author definitions through ``POST /write`` / ``AuthoringIntent``.
These small test-only adapters keep focused law/lowering/lint tests concise
without re-exposing dead production entrypoints.
"""

from __future__ import annotations

from collections.abc import Mapping

from cruxible_client.contracts.capture_contract_inputs import (
    CaptureContractInputRecord,
    lower_capture_contract_input,
)
from cruxible_client.contracts.captures import (
    capture_contract_path,
    parse_capture_contract,
    render_capture_contract,
)
from cruxible_client.contracts.claim_types import (
    ClaimType,
    claim_type_path,
    render_claim_type,
)
from cruxible_core.claims.claim_type_inputs import (
    ClaimTypeInputProposalResultV1,
    ClaimTypeInputRecord,
    install_builtin_capture_dependencies,
    lint_claim_type_input,
    lower_claim_type_input,
)
from cruxible_core.claims.claim_type_migrations import (
    ClaimTypeDependentDisposition,
    build_claim_type_migration_candidate,
    claim_type_migration_inventory,
)
from cruxible_core.derived.derived_state import fork_tree
from cruxible_core.proposals.proposals import ProposalAdmissionRequest
from cruxible_core.runtime.instance import PlaybillInstance, accepted_coordinate_at
from cruxible_core.service.authoring.documents import (
    AcceptedCoordinate,
    ProposalInspection,
    admit_proposal,
)
from cruxible_core.service.proposals.proposal_names import canonical_playbill_proposal_name


def propose_claim_type_fixture(
    instance: PlaybillInstance,
    *,
    claim_type: ClaimType,
    actor_id: str,
    proposal_name: str,
    timestamp: str,
    base: AcceptedCoordinate | None = None,
) -> ProposalInspection:
    proposed_base = accepted_coordinate_at(instance, base)
    candidate_tree = instance.immutable_tree_at(proposed_base.git_oid).fork()
    candidate_tree[claim_type_path(claim_type.predicate)] = render_claim_type(claim_type)
    install_builtin_capture_dependencies(claim_type, candidate_tree)
    ref_name = canonical_playbill_proposal_name(proposal_name, family="claim type")
    return admit_proposal(
        instance,
        dry_run=None,
        at=None,
        operation="cruxible.write",
        describe=f"proposing ClaimType {claim_type.predicate}",
        actor_id=actor_id,
        proposed_base=proposed_base,
        request=ProposalAdmissionRequest(
            target_ref=f"refs/proposals/{actor_id}/{ref_name}",
            proposed_base_oid=proposed_base.git_oid,
        ),
        candidate_tree=candidate_tree,
        timestamp=timestamp,
        capabilities=("propose",),
    )


def propose_claim_type_input_fixture(
    instance: PlaybillInstance,
    *,
    input: ClaimTypeInputRecord,
    actor_id: str,
    proposal_name: str,
    timestamp: str,
    base: AcceptedCoordinate | None = None,
) -> ClaimTypeInputProposalResultV1:
    coordinate = accepted_coordinate_at(instance, base)
    tree = instance.immutable_tree_at(coordinate.git_oid)
    claim_type = lower_claim_type_input(input, tree=tree)
    path = claim_type_path(claim_type.predicate)
    inventory = (
        claim_type_migration_inventory(tree, root=claim_type.identity, by_name=True)
        if path in tree
        else ()
    )
    candidate_tree: Mapping[str, bytes]
    if inventory:
        candidate_tree, _dispositions, _warnings = build_claim_type_migration_candidate(
            tree=tree,
            type_path=path,
            successor=claim_type,
            inventory=inventory,
            dispositions=tuple(
                ClaimTypeDependentDisposition(identity=item.identity, disposition="successor")
                for item in inventory
            ),
            historical_procedure_provider=lambda digest: instance.accepted_artifact_version(
                AcceptedCoordinate.from_internal(coordinate), digest, family="procedures/"
            ),
        )
    else:
        forked = tree.fork()
        forked[path] = render_claim_type(claim_type)
        candidate_tree = forked
    with_dependencies = fork_tree(candidate_tree)
    install_builtin_capture_dependencies(claim_type, with_dependencies)
    ref_name = canonical_playbill_proposal_name(proposal_name, family="claim type input")
    inspection = admit_proposal(
        instance,
        dry_run=None,
        at=None,
        operation="cruxible.write",
        describe=f"proposing ClaimType {claim_type.predicate}",
        actor_id=actor_id,
        proposed_base=coordinate,
        request=ProposalAdmissionRequest(
            target_ref=f"refs/proposals/{actor_id}/{ref_name}",
            proposed_base_oid=coordinate.git_oid,
        ),
        candidate_tree=with_dependencies,
        timestamp=timestamp,
        capabilities=("propose",),
    )
    return ClaimTypeInputProposalResultV1(
        proposal=inspection,
        lint=lint_claim_type_input(instance, input, coordinate=coordinate),
    )


def propose_capture_contract_fixture(
    instance: PlaybillInstance,
    *,
    input: CaptureContractInputRecord,
    actor_id: str,
    proposal_name: str,
    timestamp: str,
    base: AcceptedCoordinate | None = None,
) -> ProposalInspection:
    coordinate = accepted_coordinate_at(instance, base)
    tree = instance.immutable_tree_at(coordinate.git_oid)
    path = capture_contract_path(input.name)
    previous_bytes = tree.get(path)
    previous = None if previous_bytes is None else parse_capture_contract(previous_bytes, path=path)
    contract = lower_capture_contract_input(input, predecessor=previous, named=True)
    candidate = tree.fork()
    candidate[path] = render_capture_contract(contract)
    name = canonical_playbill_proposal_name(proposal_name, family="capture contract")
    return admit_proposal(
        instance,
        dry_run=None,
        at=None,
        operation="cruxible.write",
        describe=f"proposing CaptureContract {input.name}",
        actor_id=actor_id,
        proposed_base=coordinate,
        request=ProposalAdmissionRequest(
            target_ref=f"refs/proposals/{actor_id}/{name}",
            proposed_base_oid=coordinate.git_oid,
        ),
        candidate_tree=candidate,
        timestamp=timestamp,
        capabilities=("propose",),
    )
