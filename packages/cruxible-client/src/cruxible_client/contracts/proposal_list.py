"""Lean proposal-list read contracts."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from cruxible_client.contracts.projection import AcceptedCoordinate


class ProposalListEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-proposal-list-entry-v1"] = "playbill-proposal-list-entry-v1"
    proposal_id: str
    actor_id: str | None
    target_ref: str | None
    admitted_at: str | None
    verdict: Literal["candidate", "refused"] | None
    candidate_digest: str | None = None
    #: ``awaiting_readmit``: the head changed what it touches since its base
    #: (``stale_paths``); it waits for its author's readmit. A proposal whose
    #: base merely moved is ``open``: approval or activation lands it at the head.
    status: Literal["open", "awaiting_readmit", "settled", "incomplete"]
    #: ``superseded``: the same change was proposed again as ``superseded_by``
    #: (at the head, when an approval, activation or readmit met it behind the
    #: head; or by a later run of its Line). Act on that proposal.
    terminal_reason: (
        Literal["accepted", "refused", "withdrawn", "rejected", "superseded"] | None
    ) = None
    incomplete_reasons: tuple[
        Literal["missing_admission", "missing_evaluation", "missing_candidate"], ...
    ] = ()
    withdrawal_present: bool = False
    #: Distinct Subjects of indexed Claim members on open and awaiting-readmit
    #: proposals. Omitted where no active subject index is maintained.
    affected_subject_count: int | None = Field(default=None, ge=0, exclude_if=lambda v: v is None)
    affected_subject_kinds: tuple[str, ...] | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    #: ``awaiting_readmit`` only: the paths changed since its base that it touches
    #: or is judged under, sorted.
    stale_paths: tuple[str, ...] = Field(default=(), exclude_if=lambda value: not value)
    #: An accepted proposal: the accepted generation its change set settled in.
    accepted_generation: int | None = Field(default=None, exclude_if=lambda value: value is None)
    #: A superseded proposal: the proposal that took its place.
    superseded_by: str | None = Field(default=None, exclude_if=lambda value: value is None)
    #: A superseded, rejected or withdrawn proposal: the principal whose act
    #: closed it (absent on a superseded record that predates it).
    closed_by: str | None = Field(default=None, exclude_if=lambda value: value is None)
    #: A rejected or withdrawn proposal: when it closed, and the reason its
    #: closer gave (a reviewer's ``proposal reject --reason``, the author's
    #: ``proposal withdraw --reason``).
    closed_at: str | None = Field(default=None, exclude_if=lambda value: value is None)
    closed_reason: str | None = Field(default=None, exclude_if=lambda value: value is None)


class ProposalList(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-proposal-list-v1"] = "playbill-proposal-list-v1"
    coordinate: AcceptedCoordinate
    status_filter: Literal["open", "awaiting_readmit", "settled", "incomplete"] | None = None
    entries: list[ProposalListEntry]
    truncated: bool = False
    next_cursor: str | None = None

    def __str__(self) -> str:
        """The page as ``cruxible proposal list`` prints it, next page in SDK syntax.

        ``repr()`` counts it.
        """

        from cruxible_client.contracts.text_display import proposal_list_sdk_lines

        return "\n".join(proposal_list_sdk_lines(self))

    def __repr__(self) -> str:
        from cruxible_client.contracts.text_display import proposal_list_summary

        return proposal_list_summary(self)


__all__ = ["ProposalList", "ProposalListEntry"]
