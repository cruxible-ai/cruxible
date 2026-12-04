"""Typed wire contracts for governed ``repin`` (safe classified batch-repin)."""

from __future__ import annotations

import re
from typing import Annotated, Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from cruxible_client.contracts.get_reads import GetCoordinate, ReadSurface
from cruxible_client.contracts.placeholders import NotPlaceholder
from cruxible_client.contracts.projection import AcceptedCoordinate
from cruxible_client.contracts.write import (
    ApprovalNeeded,
    WriteAccept,
    WriteProposalRef,
    WriteRefusal,
    WriteStatus,
    claim_because,
)

#: Maximum atomic Claim revisions allowed in one repin batch (matches WriteRequest.changes).
MAX_REPIN_CHANGES: Final = 500

_GIT_OID = re.compile(r"^[0-9a-f]{12,64}$")

RepinEdgeClassification = Literal[
    "value_unchanged",
    "value_changed",
    "retired_or_unverified",
]

RepinBlockedReason = Literal[
    "value_changed",
    "retired_or_unverified",
    "upstream_blocked",
    "claim_retired",
    "derivation_unsupported",
    "claim_contested",
    "claim_evidence_stale",
    "claim_not_supported",
    "claim_referent_drifted",
    "citation_drifted",
    "evidence_unavailable",
    "contradicting_evidence",
    "successor_loses_support",
]


def _omit_none(value: object) -> bool:
    return value is None


def _omit_empty(value: tuple[object, ...]) -> bool:
    return not value


class _StrictRepinModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class RepinRequest(_StrictRepinModel):
    """Request to repin stale based-on Claim pins onto current upstream versions."""

    tag: Literal["cruxible-repin-request-v1"] = "cruxible-repin-request-v1"
    targets: tuple[str, ...] = Field(
        default=(),
        max_length=MAX_REPIN_CHANGES,
        exclude_if=_omit_empty,
        description=(
            "Claim IDs (CLM-...), kind/id#field slots, or whole Subject refs (kind/id) to "
            "repin. With allow_value_changed=True, every target must name one unambiguous Claim."
        ),
    )
    all_stale: bool = Field(
        default=False,
        description=(
            "Select all stale based-on Claims whose upstream changes are proven meaning-preserving."
        ),
    )
    from_upstream: str | None = Field(
        default=None,
        exclude_if=_omit_none,
        description="Select stale based-on dependents of this upstream Claim ID or slot.",
    )
    allow_value_changed: bool = Field(
        default=False,
        description=(
            "Allow repinning value_changed edges on explicitly named unambiguous Claim targets "
            "(never whole-Subject expansion, all_stale, or from_upstream)."
        ),
    )
    because: Annotated[str, NotPlaceholder] = Field(
        min_length=1,
        description="Why: the change set and Claim revision rationale.",
    )
    dry_run: bool = Field(
        default=False,
        description="Run every check up to the commit and write nothing.",
    )
    accept: WriteAccept = Field(
        default="if_allowed",
        description="if_allowed: accept in this call when policy lets you; never: only propose.",
    )
    at: AcceptedCoordinate | str | None = Field(
        default=None,
        exclude_if=_omit_none,
        description=(
            "The coordinate you read at (a git oid or a unique 12+ hex prefix). Refuses if any "
            "repin input moved since; default: the current head."
        ),
    )
    surface: ReadSurface = "sdk"
    full_coordinate: bool = False
    full_ids: bool = Field(default=False, exclude_if=lambda value: not value)
    workspace_observation: dict[str, Any] | None = Field(
        default=None,
        exclude_if=_omit_none,
        description=(
            "Client-side workspace citation observation (playbill-next-workspace-observation-v1) "
            "used to verify affected workspace file citations and detect anchor drift."
        ),
    )

    @field_validator("targets")
    @classmethod
    def _targets(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        cleaned: list[str] = []
        for item in value:
            stripped = item.strip()
            if not stripped:
                raise ValueError("repin targets must be non-empty references")
            cleaned.append(stripped)
        return tuple(cleaned)

    @field_validator("from_upstream")
    @classmethod
    def _from_upstream(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            raise ValueError("from_upstream must be a non-empty Claim ID or slot reference")
        return stripped

    @field_validator("at")
    @classmethod
    def _at(cls, value: AcceptedCoordinate | str | None) -> AcceptedCoordinate | str | None:
        if isinstance(value, str) and not _GIT_OID.fullmatch(value):
            raise ValueError("at must be an accepted coordinate or a lowercase hex git oid")
        return value

    @model_validator(mode="after")
    def _validate_rationale(self) -> RepinRequest:
        claim_because(self.because)
        return self


class RepinEdgeReport(_StrictRepinModel):
    """Classification of one based-on edge examined during repin planning."""

    upstream_claim: str
    used_artifact_digest: str
    current_artifact_digest: str | None = Field(default=None, exclude_if=_omit_none)
    classification: RepinEdgeClassification
    reason: str | None = Field(default=None, exclude_if=_omit_none)
    stale: bool = True
    propagated: bool = Field(default=False, exclude_if=lambda value: not value)


class RepinClaimOutcome(_StrictRepinModel):
    """One Claim repinned (or planned for repin) in topological closure order."""

    claim: str
    subject: str
    field: str
    predicate: str
    before_digest: str
    after_digest: str | None = Field(default=None, exclude_if=_omit_none)
    verdict: str | None = Field(default=None, exclude_if=_omit_none)
    based_on: tuple[str, ...] = ()
    repinned_edges: tuple[RepinEdgeReport, ...] = ()
    propagated: bool = Field(
        default=False,
        exclude_if=lambda value: not value,
        description="True when pulled in via reverse based-on closure from a repinned parent.",
    )


class RepinBlockedClaim(_StrictRepinModel):
    """One Claim left untouched because at least one required edge or evidence check blocked."""

    claim: str
    subject: str | None = Field(default=None, exclude_if=_omit_none)
    field: str | None = Field(default=None, exclude_if=_omit_none)
    predicate: str | None = Field(default=None, exclude_if=_omit_none)
    reason: RepinBlockedReason
    classification: RepinEdgeClassification | None = Field(default=None, exclude_if=_omit_none)
    message: str
    edges: tuple[RepinEdgeReport, ...] = Field(default=(), exclude_if=_omit_empty)
    blocked_by_claims: tuple[str, ...] = Field(default=(), exclude_if=_omit_empty)
    repair: str | None = Field(default=None, exclude_if=_omit_none)


class RepinSummary(_StrictRepinModel):
    """Counts of repinned Claims, blocked Claims, and edge classifications."""

    repinned: int = 0
    blocked: int = 0
    value_unchanged: int = 0
    value_changed: int = 0
    retired_or_unverified: int = 0


class RepinOutcome(_StrictRepinModel):
    """The governed result of a repin operation (or dry-run preview)."""

    tag: Literal["cruxible-repin-outcome-v1"] = "cruxible-repin-outcome-v1"
    status: WriteStatus
    coordinate: GetCoordinate
    base: GetCoordinate | None = Field(default=None, exclude_if=_omit_none)
    accepted_coordinate: AcceptedCoordinate | None = Field(default=None, exclude_if=_omit_none)
    repinned: tuple[RepinClaimOutcome, ...] = Field(default=(), exclude_if=_omit_empty)
    blocked: tuple[RepinBlockedClaim, ...] = Field(default=(), exclude_if=_omit_empty)
    closure: tuple[str, ...] = Field(
        default=(),
        exclude_if=_omit_empty,
        description="Exact deduplicated topological order of Claims repinned in this closure.",
    )
    summary: RepinSummary = Field(default_factory=RepinSummary)
    proposal: WriteProposalRef | None = Field(default=None, exclude_if=_omit_none)
    approval: ApprovalNeeded | None = Field(default=None, exclude_if=_omit_none)
    refusal: WriteRefusal | None = Field(default=None, exclude_if=_omit_none)
    required_workspace_sources: tuple[str, ...] = Field(
        default=(),
        exclude_if=_omit_empty,
        description=(
            "Affected workspace source IDs requiring a client workspace_observation before "
            "this repin can be evaluated and committed."
        ),
    )
    hint: str | None = Field(default=None, exclude_if=_omit_none)
    next: str | None = Field(default=None, exclude_if=_omit_none)

    @property
    def refused(self) -> bool:
        return self.status in ("refused", "would_refuse")

    def __str__(self) -> str:
        return "\n".join(line for line, _err in repin_outcome_lines(self))


def repin_outcome_lines(outcome: RepinOutcome) -> tuple[tuple[str, bool], ...]:
    """Render a RepinOutcome as concise (line, is_stderr) pairs for CLI and REPL output."""

    lines: list[tuple[str, bool]] = []
    if outcome.refused and outcome.refusal is not None:
        lines.append((f"{outcome.status}: {outcome.refusal.code}: {outcome.refusal.message}", True))
        if outcome.refusal.candidates:
            lines.append((f"  candidates: {', '.join(outcome.refusal.candidates)}", True))
        if outcome.refusal.repair:
            lines.append((f"  repair: {outcome.refusal.repair}", True))
    else:
        header = (
            f"{outcome.status} at {outcome.coordinate.git_oid[:12]} "
            f"(repinned: {outcome.summary.repinned}, blocked: {outcome.summary.blocked})"
        )
        if outcome.proposal is not None:
            header += f" [proposal {outcome.proposal.proposal_id}]"
        lines.append((header, False))
    for item in outcome.repinned:
        edge_summary = ", ".join(
            f"{edge.upstream_claim} ({edge.classification})" for edge in item.repinned_edges
        )
        suffix = " [propagated]" if item.propagated else ""
        verdict = f" [{item.verdict}]" if item.verdict else ""
        lines.append(
            (
                f"  repin {item.subject}#{item.field} ({item.claim}){verdict}{suffix}: "
                f"{edge_summary}",
                False,
            )
        )
    for blocked in outcome.blocked:
        label = (
            f"{blocked.subject}#{blocked.field} ({blocked.claim})"
            if blocked.subject and blocked.field
            else blocked.claim
        )
        lines.append((f"  blocked {label} [{blocked.reason}]: {blocked.message}", outcome.refused))
        if blocked.repair:
            lines.append((f"    repair: {blocked.repair}", outcome.refused))
    if outcome.approval is not None:
        if outcome.approval.eligible_approvers:
            lines.append((f"  approvers: {', '.join(outcome.approval.eligible_approvers)}", False))
        if outcome.approval.approve:
            lines.append((f"  approve: {outcome.approval.approve}", False))
        if outcome.approval.activate:
            lines.append((f"  activate: {outcome.approval.activate}", False))
    if outcome.hint:
        lines.append((f"hint: {outcome.hint}", False))
    if outcome.next and not outcome.refused:
        lines.append((f"next: {outcome.next}", False))
    return tuple(lines)


__all__ = [
    "MAX_REPIN_CHANGES",
    "RepinBlockedClaim",
    "RepinBlockedReason",
    "RepinClaimOutcome",
    "RepinEdgeClassification",
    "RepinEdgeReport",
    "RepinOutcome",
    "RepinRequest",
    "RepinSummary",
    "repin_outcome_lines",
]
