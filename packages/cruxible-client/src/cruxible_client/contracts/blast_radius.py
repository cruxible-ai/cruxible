"""Bounded transitive ``based_on`` blast-radius models shared by reads, writes and reviews."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

BLAST_RADIUS_DEFAULT_MAX_NODES = 50
BLAST_RADIUS_DEFAULT_MAX_DEPTH = 10
BLAST_RADIUS_DEFAULT_MAX_ROOTS = 50
BLAST_RADIUS_DEFAULT_MAX_INSPECTED = 256

BlastRadiusEdgeKind = Literal["based_on", "backing_input"]
BlastRadiusTrigger = Literal["revised", "retired", "contended", "inspected"]


class _StrictBlastRadiusModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def _omit_none(value: object) -> bool:
    return value is None


def _omit_false(value: bool) -> bool:
    return value is False


class BlastRadiusRoot(_StrictBlastRadiusModel):
    """One premise Claim whose revision, retirement, contention, or inspection starts the walk."""

    claim: str
    subject: str
    field: str
    predicate: str
    qualifier: str | None = Field(default=None, exclude_if=_omit_none)
    trigger: BlastRadiusTrigger
    revision: int | None = Field(default=None, exclude_if=_omit_none)


class BlastRadiusDependent(_StrictBlastRadiusModel):
    """One live downstream Claim pinned directly or transitively to a premise Claim."""

    claim: str
    subject: str
    field: str
    predicate: str
    qualifier: str | None = Field(default=None, exclude_if=_omit_none)
    role: str
    depth: int = Field(ge=1)
    via: str = Field(description="Immediate upstream Claim ID in the BFS dependency path.")
    root: str = Field(description="Root premise Claim ID that reaches this dependent.")
    edge_kind: BlastRadiusEdgeKind
    pinned_digest: str | None = Field(default=None, exclude_if=_omit_none)
    already_stale: bool = Field(
        default=False,
        exclude_if=_omit_false,
        description=(
            "True when this dependent's pinned digest already lags its upstream Claim's "
            "accepted digest."
        ),
    )


class BlastRadius(_StrictBlastRadiusModel):
    """Bounded transitive downstream impact of changing or inspecting one or more premise Claims."""

    roots: tuple[BlastRadiusRoot, ...] = ()
    dependents: tuple[BlastRadiusDependent, ...] = ()
    direct_count: int = Field(default=0, ge=0)
    transitive_count: int = Field(default=0, ge=0)
    affected_subjects: tuple[str, ...] = ()
    affected_subject_count: int = Field(default=0, ge=0)
    max_depth_reached: int = Field(default=0, ge=0)
    truncated: bool = False
    truncated_reason: Literal["node_limit", "depth_limit", "root_limit", "scan_limit"] | None = (
        Field(default=None, exclude_if=_omit_none)
    )


__all__ = [
    "BLAST_RADIUS_DEFAULT_MAX_DEPTH",
    "BLAST_RADIUS_DEFAULT_MAX_INSPECTED",
    "BLAST_RADIUS_DEFAULT_MAX_NODES",
    "BLAST_RADIUS_DEFAULT_MAX_ROOTS",
    "BlastRadius",
    "BlastRadiusDependent",
    "BlastRadiusEdgeKind",
    "BlastRadiusRoot",
    "BlastRadiusTrigger",
]
