"""Minimal frozen verifier for retired seed-plan and seed-group operation identities."""

from __future__ import annotations

from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from cruxible_client.contracts.canonical import Sha256Value, typed_digest
from cruxible_client.contracts.query.grammar import byte_sorted

SEED_BUNDLE_DIGEST_DOMAIN: Final = "playbill-seed-plan-v1"
SEED_GROUP_OPERATION_DIGEST_DOMAIN: Final = "playbill-seed-group-operation-v1"

SeedEntryKind = Literal[
    "claim_type",
    "subject",
    "document",
    "claim",
    "query_definition",
    "procedure",
]


class _StrictSeedModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class SeedProposalGroup(_StrictSeedModel):
    """Frozen v1 seed proposal group model."""

    tag: Literal["playbill-seed-proposal-group-v1"] = "playbill-seed-proposal-group-v1"
    group_id: str
    proposal_slug: str
    kind: SeedEntryKind
    operation: str
    entry_paths: tuple[str, ...] = Field(min_length=1)
    rationale: str

    @field_validator("entry_paths")
    @classmethod
    def _entry_paths(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if value != byte_sorted(value):
            raise ValueError("a seed group's entry paths must be sorted and unique")
        return value


class SeedCarriedEntry(_StrictSeedModel):
    """Frozen v1 seed carried-entry model."""

    tag: Literal["playbill-seed-carried-entry-v1"] = "playbill-seed-carried-entry-v1"
    path: str
    kind: SeedEntryKind
    identity: str
    carried_by: str


class SeedPlan(_StrictSeedModel):
    """Frozen v1 seed plan model whose digest ignores invocation-only proposal_name."""

    tag: Literal["playbill-seed-plan-v1"] = "playbill-seed-plan-v1"
    proposal_name: str
    body_paths: tuple[str, ...] = ()
    groups: tuple[SeedProposalGroup, ...] = ()
    carried: tuple[SeedCarriedEntry, ...] = ()

    @field_validator("body_paths")
    @classmethod
    def _body_paths(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if value != byte_sorted(value):
            raise ValueError("seed body paths must be sorted and unique")
        return value

    def group(self, group_id: str) -> SeedProposalGroup:
        for item in self.groups:
            if item.group_id == group_id:
                return item
        raise KeyError(group_id)


_UNDIGESTED_PLAN_FIELDS: Final = frozenset({"tag", "proposal_name"})


def seed_plan_digest(plan: SeedPlan) -> Sha256Value:
    """Frozen v1 seed-plan digest, excluding tag and proposal_name."""

    return typed_digest(
        Sha256Value,
        SEED_BUNDLE_DIGEST_DOMAIN,
        {
            key: value
            for key, value in plan.model_dump(mode="json").items()
            if key not in _UNDIGESTED_PLAN_FIELDS
        },
    )


def seed_group_operation_digest(plan: SeedPlan, group: SeedProposalGroup) -> Sha256Value:
    """Frozen v1 seed-group operation identity digest."""

    return typed_digest(
        Sha256Value,
        SEED_GROUP_OPERATION_DIGEST_DOMAIN,
        {
            "plan_digest": seed_plan_digest(plan).tagged,
            "group_id": group.group_id,
        },
    )


def seed_group_proposal_name(plan: SeedPlan, group: SeedProposalGroup) -> str:
    """Frozen machine-owned proposal-ref leaf for one seed group operation."""

    return f"seed-{seed_group_operation_digest(plan, group).value}"


__all__ = [
    "SEED_BUNDLE_DIGEST_DOMAIN",
    "SEED_GROUP_OPERATION_DIGEST_DOMAIN",
    "SeedCarriedEntry",
    "SeedEntryKind",
    "SeedPlan",
    "SeedProposalGroup",
    "seed_group_operation_digest",
    "seed_group_proposal_name",
    "seed_plan_digest",
]
