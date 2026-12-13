"""Frozen verifier tests for retired seed-plan and seed-group operation identities.

The offline bundle planner (`cruxible_client.authoring.seed`) was retired after
seed application was removed, while the frozen content-addressed identity rules
(`playbill-seed-plan-v1` and `playbill-seed-group-operation-v1`) stay verifiable
in `cruxible_client.contracts._legacy.seed_identity`.
"""

from __future__ import annotations

from cruxible_client.contracts._legacy.seed_identity import (
    SEED_GROUP_OPERATION_DIGEST_DOMAIN,
    SeedPlan,
    SeedProposalGroup,
    seed_group_operation_digest,
    seed_group_proposal_name,
    seed_plan_digest,
)
from cruxible_client.contracts.canonical import Sha256Value, typed_digest


def _frozen_example_plan(*, proposal_name: str) -> SeedPlan:
    """Exact frozen SeedPlan for benchmarks/playbill_taubench/seed-example."""

    return SeedPlan(
        proposal_name=proposal_name,
        body_paths=(
            "bodies/corpus/handbook.md",
            "bodies/corpus/runbook.md",
            "bodies/notes/scratch.md",
        ),
        groups=(
            SeedProposalGroup(
                group_id="claim_type:project.work_item.status",
                proposal_slug="claim_type-project.work_item.status",
                kind="claim_type",
                operation="playbill_propose_claim_type_input",
                entry_paths=("claim-types/project.work_item.status.json",),
                rationale=(
                    "one claim_type per proposal: the served surface has a singular "
                    "propose operation for it and no plural one"
                ),
            ),
            SeedProposalGroup(
                group_id="subject:project.work_item/wi-101",
                proposal_slug="subject-project.work_item-wi-101",
                kind="subject",
                operation="playbill_authoring_submit",
                entry_paths=("subjects/wi-101.json",),
                rationale=(
                    "one subject per proposal: the served surface has a singular "
                    "propose operation for it and no plural one"
                ),
            ),
            SeedProposalGroup(
                group_id="subject:project.work_item/wi-102",
                proposal_slug="subject-project.work_item-wi-102",
                kind="subject",
                operation="playbill_authoring_submit",
                entry_paths=("subjects/wi-102.json",),
                rationale=(
                    "one subject per proposal: the served surface has a singular "
                    "propose operation for it and no plural one"
                ),
            ),
            SeedProposalGroup(
                group_id="subject:project.work_item/wi-103",
                proposal_slug="subject-project.work_item-wi-103",
                kind="subject",
                operation="playbill_authoring_submit",
                entry_paths=("subjects/wi-103.json",),
                rationale=(
                    "one subject per proposal: the served surface has a singular "
                    "propose operation for it and no plural one"
                ),
            ),
            SeedProposalGroup(
                group_id="claim_input:project.work_item/wi-101#project.work_item.status",
                proposal_slug="claim_input-project.work_item-wi-101-project.work_item.status",
                kind="claim",
                operation="playbill_authoring_submit",
                entry_paths=("claims/wi-101-status.json",),
                rationale=(
                    "one ergonomic Claim input per coordinator intent; its accepted "
                    "artifact remains an ordinary Claim"
                ),
            ),
            SeedProposalGroup(
                group_id="claim_input:project.work_item/wi-102#project.work_item.status",
                proposal_slug="claim_input-project.work_item-wi-102-project.work_item.status",
                kind="claim",
                operation="playbill_authoring_submit",
                entry_paths=("claims/wi-102-status.json",),
                rationale=(
                    "one ergonomic Claim input per coordinator intent; its accepted "
                    "artifact remains an ordinary Claim"
                ),
            ),
            SeedProposalGroup(
                group_id="claim_input:project.work_item/wi-103#project.work_item.status",
                proposal_slug="claim_input-project.work_item-wi-103-project.work_item.status",
                kind="claim",
                operation="playbill_authoring_submit",
                entry_paths=("claims/wi-103-status.json",),
                rationale=(
                    "one ergonomic Claim input per coordinator intent; its accepted "
                    "artifact remains an ordinary Claim"
                ),
            ),
            SeedProposalGroup(
                group_id="query_definition:project.work_items",
                proposal_slug="query_definition-project.work_items",
                kind="query_definition",
                operation="playbill_authoring_submit",
                entry_paths=("query-definitions/project.work_items.json",),
                rationale=(
                    "one query_definition per proposal: the served surface has a singular "
                    "propose operation for it and no plural one"
                ),
            ),
            SeedProposalGroup(
                group_id="procedure:project.work_item.digest",
                proposal_slug="procedure-project.work_item.digest",
                kind="procedure",
                operation="playbill_authoring_submit",
                entry_paths=("procedures/project.work_item.digest.json",),
                rationale=(
                    "one Procedure input per existing coordinator intent; no plural "
                    "Procedure authoring operation exists"
                ),
            ),
        ),
        carried=(),
    )


def test_a_seed_group_operation_has_the_frozen_content_addressed_identity() -> None:
    first = _frozen_example_plan(proposal_name="human-run-a")
    relabeled = _frozen_example_plan(proposal_name="human-run-b")
    group_id = "claim_input:project.work_item/wi-101#project.work_item.status"
    group = first.group(group_id)

    assert seed_plan_digest(first).tagged == (
        "sha256:70eb27370ef7eda95f30b6ce7a2a64e0203ae9e8834ebbe4b04c98295157076b"
    )
    expected = typed_digest(
        Sha256Value,
        SEED_GROUP_OPERATION_DIGEST_DOMAIN,
        {
            "plan_digest": seed_plan_digest(first).tagged,
            "group_id": group.group_id,
        },
    )
    assert expected.tagged == (
        "sha256:99f2caf2a44e81cb104774f08fde8d60e5c7d2721257e6a60bb418040f5186d6"
    )

    assert seed_group_operation_digest(first, group) == expected
    assert seed_group_operation_digest(relabeled, relabeled.group(group_id)) == expected
    assert seed_group_proposal_name(first, group) == f"seed-{expected.value}"
    assert (
        seed_group_operation_digest(
            first,
            first.group("query_definition:project.work_items"),
        )
        != expected
    )
