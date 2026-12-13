"""Decoupled active terminal egress receipt contracts.

Each receipt and child receipt version declares its own wire fields directly
without inheriting across format versions (breaking the legacy
``TerminalEgressReceiptV1 -> V2 -> V3 -> V4`` and
``TerminalEgressChildReceiptV1 -> V2 -> V3/V4`` inheritance chains). Frozen
legacy ``TerminalEgressReceiptV3`` and the multi-version historical parser live
in ``cruxible_client.contracts._legacy.receipts``.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from cruxible_client.contracts.canonical import CandidateDigest, ProposalDigest, Sha256Value
from cruxible_client.contracts.mandate_scope import SettleScopeGap
from cruxible_client.contracts.procedures.node_summary import ReobservationRefusalReason
from cruxible_client.contracts.procedures.results import ServedAuthorityTerm
from cruxible_client.contracts.proposal_models import SETTLE_OUTSIDE_MANDATE_SCOPE
from cruxible_client.contracts.temporal import ensure_utc

TerminalEgressKindV1 = Literal[
    "emit_capture",
    "post_inbox",
    "claims",
]
#: Terminals that change accepted state under an exact Procedure mandate.
EFFECTFUL_TERMINAL_KINDS: frozenset[str] = frozenset({"claims"})

TerminalEgressDispositionV1 = Literal["emitted", "posted", "received", "settled"]

#: Kind-keyed dispositions.  A sink reports the one its kind allows or none.
TERMINAL_EGRESS_DISPOSITIONS: dict[TerminalEgressKindV1, TerminalEgressDispositionV1] = {
    "emit_capture": "emitted",
    "post_inbox": "posted",
    "claims": "settled",
}
#: A settle terminal whose condition does not hold may fall back to an ordinary
#: proposal; its receipt then reports the proposal's disposition, never settled.
TERMINAL_EGRESS_FALLBACK_DISPOSITIONS: dict[str, TerminalEgressDispositionV1] = {
    "claims": "received",
}

#: Terminal kinds whose egress traverses one exact pinned artifact: the
#: CaptureContract an emission is written under.  The other kinds pin nothing
#: of their own.
TERMINAL_EGRESS_BOUND_KINDS: frozenset[TerminalEgressKindV1] = frozenset({"emit_capture"})


def _disposition_allowed(kind: str, disposition: str) -> bool:
    return disposition in {
        TERMINAL_EGRESS_DISPOSITIONS[kind],  # type: ignore[index]
        TERMINAL_EGRESS_FALLBACK_DISPOSITIONS.get(kind),
    }


class _StrictEgressReceiptModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def _tagged(value: str) -> str:
    Sha256Value.from_tagged(value)
    return value


def _optional_tagged(value: str | None) -> str | None:
    return None if value is None else _tagged(value)


def _validate_proposal_target_paths(value: tuple[str, ...]) -> tuple[str, ...]:
    if not value or value != tuple(sorted(set(value), key=lambda item: item.encode("utf-8"))):
        raise ValueError("proposal receipt target paths must be nonempty, sorted, and unique")
    return value


def _validate_v2_receipt_shape(
    *,
    kind: TerminalEgressKindV1,
    disposition: TerminalEgressDispositionV1,
    bound_artifact_digest: str | None,
    producer_receipt_digest: str | None,
    operation_key: str | None,
    children: Sequence[TerminalEgressChildReceiptAny],
) -> None:
    expected = TERMINAL_EGRESS_DISPOSITIONS[kind]
    if not _disposition_allowed(kind, disposition):
        raise ValueError(f"a {kind} egress reports {expected!r}, nothing else")
    if (bound_artifact_digest is not None) != (kind in TERMINAL_EGRESS_BOUND_KINDS):
        raise ValueError(f"{kind} egress reports exactly the artifact it traversed")
    if (producer_receipt_digest is not None) != (kind == "emit_capture"):
        raise ValueError("only Capture egress reports a producer receipt")
    if (operation_key is not None) != (kind in EFFECTFUL_TERMINAL_KINDS):
        raise ValueError("only effectful egress reports an operation key")
    if not children:
        raise ValueError("terminal egress reports at least one delivered child")
    if tuple(item.child_index for item in children) != tuple(range(len(children))):
        raise ValueError("terminal egress children must be reported in fanout order")


def _validate_proposal_receipt_shape(
    *,
    kind: TerminalEgressKindV1,
    proposal_id: str,
    superseded_proposal_id: str | None,
    target_paths: tuple[str, ...],
    children: Sequence[ProposalChildReceiptAny],
) -> None:
    if kind not in {"claims"}:
        raise ValueError("only proposal and settle egress report a proposal receipt")
    if superseded_proposal_id is not None and (
        kind != "claims" or superseded_proposal_id == proposal_id
    ):
        raise ValueError("only a Line's proposal supersedes another proposal")
    if any(
        (child.path in target_paths) == isinstance(child, UNCHANGED_CHILD_RECEIPTS)
        for child in children
    ):
        raise ValueError(
            "every changed proposal child settles into one of the receipt's targets, "
            "and no unchanged child does"
        )


class TerminalEgressChildReceiptV1(_StrictEgressReceiptModel):
    """One delivered child and the exact handle its sink produced for it."""

    tag: Literal["playbill-terminal-egress-child-receipt-v1"] = (
        "playbill-terminal-egress-child-receipt-v1"
    )
    child_index: int = Field(ge=0)
    item_key: str
    egress_digest: str

    _egress = field_validator("egress_digest")(_tagged)


class TerminalEgressChildReceiptV2(_StrictEgressReceiptModel):
    """A child receipt that also names the lowered artifact path it settled into."""

    tag: Literal["playbill-terminal-egress-child-receipt-v2"] = (
        "playbill-terminal-egress-child-receipt-v2"
    )
    child_index: int = Field(ge=0)
    item_key: str
    egress_digest: str
    path: str

    _egress = field_validator("egress_digest")(_tagged)


class TerminalEgressChildReceiptV3(_StrictEgressReceiptModel):
    """A terminal item that changed nothing (identity-design-1009).

    It restated a live Claim on content that Claim already cites, so it lowered
    into no changed member: ``path`` is the existing Claim's path and
    ``egress_digest`` its current artifact digest at the admitted base. The
    re-observing Capture and when it observed the content ride along; the
    re-observation is recorded on the evidence plane, never as a revision.
    ``reobservation_refused`` names why delivery could not record it (omitted
    when it was recorded): the item is still unchanged, but its Claim's
    content was not observed again.
    """

    tag: Literal["playbill-terminal-egress-child-receipt-v3"] = (
        "playbill-terminal-egress-child-receipt-v3"
    )
    child_index: int = Field(ge=0)
    item_key: str
    egress_digest: str
    path: str
    disposition: Literal["unchanged"] = "unchanged"
    reobserving_capture_digest: str
    reobserved_at: datetime = Field(description="Reads ASSERTION TIME.")
    reobservation_refused: ReobservationRefusalReason | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    _egress = field_validator("egress_digest")(_tagged)
    _reobserving = field_validator("reobserving_capture_digest")(_tagged)

    @field_validator("reobserved_at")
    @classmethod
    def _reobserved_at(cls, value: datetime) -> datetime:
        return ensure_utc(value)


class TerminalEgressChildReceiptV4(_StrictEgressReceiptModel):
    """A Subject item whose key a live Subject already holds (identity D1).

    Creation by key resolves to that Subject, so the item lowered into no
    changed member: ``path`` is the existing Subject's path and
    ``egress_digest`` its artifact digest at the admitted base.
    """

    tag: Literal["playbill-terminal-egress-child-receipt-v4"] = (
        "playbill-terminal-egress-child-receipt-v4"
    )
    child_index: int = Field(ge=0)
    item_key: str
    egress_digest: str
    path: str
    disposition: Literal["reused"] = "reused"

    _egress = field_validator("egress_digest")(_tagged)


#: An item that lowered into no changed member: a restated Claim or a reused Subject.
UnchangedChildReceiptAny = Annotated[
    TerminalEgressChildReceiptV3 | TerminalEgressChildReceiptV4, Field(discriminator="tag")
]
UNCHANGED_CHILD_RECEIPTS = (TerminalEgressChildReceiptV3, TerminalEgressChildReceiptV4)

#: A proposal child: the candidate member it lowered into, or an unchanged item.
ProposalChildReceiptAny = Annotated[
    TerminalEgressChildReceiptV2 | TerminalEgressChildReceiptV3 | TerminalEgressChildReceiptV4,
    Field(discriminator="tag"),
]

#: A child of a terminal whose change is its Line's open proposal: an item that
#: would have changed a member (``TerminalEgressChildReceiptV1``, its handle
#: the item's own manifest digest, since nothing new was produced) or an
#: unchanged one.
StillCurrentChildReceiptAny = Annotated[
    TerminalEgressChildReceiptV1 | TerminalEgressChildReceiptV3 | TerminalEgressChildReceiptV4,
    Field(discriminator="tag"),
]

TerminalEgressChildReceiptAny = Annotated[
    TerminalEgressChildReceiptV1
    | TerminalEgressChildReceiptV2
    | TerminalEgressChildReceiptV3
    | TerminalEgressChildReceiptV4,
    Field(discriminator="tag"),
]


class TerminalEgressReceiptV1(_StrictEgressReceiptModel):
    """What a sink may report.  Its disposition is keyed to its kind, so a
    proposal can never report itself activated or settled."""

    tag: Literal["playbill-terminal-egress-receipt-v1"] = "playbill-terminal-egress-receipt-v1"
    kind: TerminalEgressKindV1
    run_id: str
    node_id: str
    disposition: TerminalEgressDispositionV1
    bound_artifact_digest: str | None = None
    children: tuple[TerminalEgressChildReceiptV1, ...]

    _bound = field_validator("bound_artifact_digest")(_optional_tagged)

    @model_validator(mode="after")
    def _shape(self) -> TerminalEgressReceiptV1:
        expected = TERMINAL_EGRESS_DISPOSITIONS[self.kind]
        if not _disposition_allowed(self.kind, self.disposition):
            raise ValueError(f"a {self.kind} egress reports {expected!r}, nothing else")
        if (self.bound_artifact_digest is not None) != (self.kind in TERMINAL_EGRESS_BOUND_KINDS):
            raise ValueError(f"{self.kind} egress reports exactly the artifact it traversed")
        if not self.children:
            raise ValueError("terminal egress reports at least one delivered child")
        if tuple(item.child_index for item in self.children) != tuple(range(len(self.children))):
            raise ValueError("terminal egress children must be reported in fanout order")
        return self


class TerminalEgressReceiptV2(_StrictEgressReceiptModel):
    """A v2 egress receipt carrying Capture producer commitment or operation key."""

    tag: Literal["playbill-terminal-egress-receipt-v2"] = "playbill-terminal-egress-receipt-v2"
    kind: TerminalEgressKindV1
    run_id: str
    node_id: str
    disposition: TerminalEgressDispositionV1
    bound_artifact_digest: str | None = None
    children: tuple[TerminalEgressChildReceiptV1, ...]
    producer_receipt_digest: str | None = None
    operation_key: str | None = None

    _v2_digests = field_validator(
        "bound_artifact_digest",
        "producer_receipt_digest",
        "operation_key",
    )(_optional_tagged)

    @model_validator(mode="after")
    def _shape(self) -> TerminalEgressReceiptV2:
        _validate_v2_receipt_shape(
            kind=self.kind,
            disposition=self.disposition,
            bound_artifact_digest=self.bound_artifact_digest,
            producer_receipt_digest=self.producer_receipt_digest,
            operation_key=self.operation_key,
            children=self.children,
        )
        return self


class TerminalEgressUnchangedReceiptV1(_StrictEgressReceiptModel):
    """A proposal or settle terminal whose every item changed nothing.

    Every child restated a live Claim on content it already cites: there is
    nothing to propose, so no proposal is made and no authority is exercised.
    The terminal completes with every child reported unchanged.
    """

    tag: Literal["playbill-terminal-egress-unchanged-receipt-v1"] = (
        "playbill-terminal-egress-unchanged-receipt-v1"
    )
    kind: TerminalEgressKindV1
    run_id: str
    node_id: str
    disposition: Literal["unchanged"] = "unchanged"
    bound_artifact_digest: str | None = None
    children: tuple[UnchangedChildReceiptAny, ...]

    _bound = field_validator("bound_artifact_digest")(_optional_tagged)

    @model_validator(mode="after")
    def _shape(self) -> TerminalEgressUnchangedReceiptV1:
        if self.kind not in {"claims"}:
            raise ValueError("only proposal and settle egress report an unchanged terminal")
        if self.bound_artifact_digest is not None:
            raise ValueError("an unchanged terminal traversed no artifact")
        if not self.children:
            raise ValueError("terminal egress reports at least one delivered child")
        if tuple(item.child_index for item in self.children) != tuple(range(len(self.children))):
            raise ValueError("terminal egress children must be reported in fanout order")
        return self


class TerminalEgressStillCurrentReceiptV1(_StrictEgressReceiptModel):
    """A Line's proposal terminal whose change equals its Line's open proposal.

    No change: the open proposal ``open_proposal_id`` is still current, so it
    is kept untouched and nothing new is proposed or authorized. An unchanged
    child still records its re-observation.
    """

    tag: Literal["playbill-terminal-egress-still-current-receipt-v1"] = (
        "playbill-terminal-egress-still-current-receipt-v1"
    )
    kind: TerminalEgressKindV1
    run_id: str
    node_id: str
    disposition: Literal["still_current"] = "still_current"
    bound_artifact_digest: str | None = None
    children: tuple[StillCurrentChildReceiptAny, ...]
    open_proposal_id: str

    _bound = field_validator("bound_artifact_digest")(_optional_tagged)

    @field_validator("open_proposal_id")
    @classmethod
    def _open_proposal(cls, value: str) -> str:
        ProposalDigest.from_tagged(value)
        return value

    @model_validator(mode="after")
    def _shape(self) -> TerminalEgressStillCurrentReceiptV1:
        if self.kind != "claims":
            raise ValueError("only a Line's proposal terminal keeps its open proposal")
        if self.bound_artifact_digest is not None:
            raise ValueError("a still-current terminal traversed no artifact")
        if not self.children:
            raise ValueError("terminal egress reports at least one delivered child")
        if tuple(item.child_index for item in self.children) != tuple(range(len(self.children))):
            raise ValueError("terminal egress children must be reported in fanout order")
        return self


class TerminalEgressReceiptV4(_StrictEgressReceiptModel):
    """What a settle terminal did: settled under its mandate, or fell back to a proposal.

    ``settled`` names the accepted generation the change landed in; ``proposed``
    names only the ordinary proposal left open for review, so a fallback can
    never read as a settlement.
    """

    tag: Literal["playbill-terminal-egress-receipt-v4"] = "playbill-terminal-egress-receipt-v4"
    kind: TerminalEgressKindV1
    run_id: str
    node_id: str
    disposition: TerminalEgressDispositionV1
    bound_artifact_digest: str | None = None
    children: tuple[ProposalChildReceiptAny, ...]
    producer_receipt_digest: str | None = None
    operation_key: str | None = None
    proposal_id: str
    candidate_digest: str
    target_paths: tuple[str, ...]
    #: Recovery delivered to an admission under the operation's ref that this
    #: operation's terminal did not submit (it names no such binding): the
    #: items' reasons stay with the operation and are attached to no proposal.
    item_reasons_unattributed: bool = Field(default=False, exclude_if=lambda value: value is False)
    #: A Line run's proposal that withdrew its Line's earlier open proposal,
    #: whose change differed, as superseded by this one. Omitted otherwise.
    superseded_proposal_id: str | None = Field(default=None, exclude_if=lambda value: value is None)
    outcome: Literal["settled", "proposed"]
    procedure_mandate_digest: str
    accepted_git_oid: str | None = None
    fallback_reason: str | None = None
    #: The term that capped a settle at propose, from its request.
    capped_by: ServedAuthorityTerm | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    #: Why the settle grant's scope left the change out, for an
    #: outside-mandate-scope fallback (its proposal's settle submission).
    outside_scope: tuple[SettleScopeGap, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )

    _optional_digests = field_validator(
        "bound_artifact_digest",
        "producer_receipt_digest",
        "operation_key",
    )(_optional_tagged)
    _mandate = field_validator("procedure_mandate_digest")(_tagged)
    _targets = field_validator("target_paths")(_validate_proposal_target_paths)

    @field_validator("proposal_id")
    @classmethod
    def _proposal(cls, value: str) -> str:
        ProposalDigest.from_tagged(value)
        return value

    @field_validator("superseded_proposal_id")
    @classmethod
    def _superseded(cls, value: str | None) -> str | None:
        if value is not None:
            ProposalDigest.from_tagged(value)
        return value

    @field_validator("candidate_digest")
    @classmethod
    def _candidate(cls, value: str) -> str:
        CandidateDigest.from_tagged(value)
        return value

    @model_validator(mode="after")
    def _settle_shape(self) -> TerminalEgressReceiptV4:
        _validate_v2_receipt_shape(
            kind=self.kind,
            disposition=self.disposition,
            bound_artifact_digest=self.bound_artifact_digest,
            producer_receipt_digest=self.producer_receipt_digest,
            operation_key=self.operation_key,
            children=self.children,
        )
        _validate_proposal_receipt_shape(
            kind=self.kind,
            proposal_id=self.proposal_id,
            superseded_proposal_id=self.superseded_proposal_id,
            target_paths=self.target_paths,
            children=self.children,
        )
        settled = self.outcome == "settled"
        if settled != (self.disposition == "settled"):
            raise ValueError("a settle receipt's disposition follows its outcome")
        if settled != (self.accepted_git_oid is not None):
            raise ValueError("only a settled outcome names its accepted generation")
        if settled == (self.fallback_reason is not None):
            raise ValueError("only a fallback proposal carries the reason it did not settle")
        if settled and self.capped_by is not None:
            raise ValueError("a capped settle never settles")
        if (self.fallback_reason == SETTLE_OUTSIDE_MANDATE_SCOPE) != bool(self.outside_scope):
            raise ValueError("exactly an outside-scope fallback names why it fell outside")
        return self


ActiveTerminalEgressReceipt = Annotated[
    TerminalEgressReceiptV1
    | TerminalEgressReceiptV2
    | TerminalEgressReceiptV4
    | TerminalEgressUnchangedReceiptV1
    | TerminalEgressStillCurrentReceiptV1,
    Field(discriminator="tag"),
]

__all__ = [
    "ActiveTerminalEgressReceipt",
    "EFFECTFUL_TERMINAL_KINDS",
    "ProposalChildReceiptAny",
    "StillCurrentChildReceiptAny",
    "TERMINAL_EGRESS_BOUND_KINDS",
    "TERMINAL_EGRESS_DISPOSITIONS",
    "TERMINAL_EGRESS_FALLBACK_DISPOSITIONS",
    "TerminalEgressChildReceiptAny",
    "TerminalEgressChildReceiptV1",
    "TerminalEgressChildReceiptV2",
    "TerminalEgressChildReceiptV3",
    "TerminalEgressChildReceiptV4",
    "TerminalEgressDispositionV1",
    "TerminalEgressKindV1",
    "TerminalEgressReceiptV1",
    "TerminalEgressReceiptV2",
    "TerminalEgressReceiptV4",
    "TerminalEgressStillCurrentReceiptV1",
    "TerminalEgressUnchangedReceiptV1",
    "UNCHANGED_CHILD_RECEIPTS",
    "UnchangedChildReceiptAny",
]
