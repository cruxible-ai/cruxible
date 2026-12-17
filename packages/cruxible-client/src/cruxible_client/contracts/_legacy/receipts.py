"""Frozen legacy terminal egress receipt verifiers (V1–V4 historical parsing).

``TerminalEgressReceiptV3`` (``playbill-terminal-egress-receipt-v3``) is a
frozen retired receipt format kept solely to parse and verify historical
journal records and receipts after ``propose`` and ``settle`` unified onto
``TerminalEgressReceiptV4``. Active runtime code must not construct
``TerminalEgressReceiptV3``; it depends only on the decoupled active models in
``cruxible_client.contracts.procedures.egress_receipts``.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field, TypeAdapter, field_validator, model_validator

from cruxible_client.contracts.canonical import CandidateDigest, ProposalDigest
from cruxible_client.contracts.procedures.egress_receipts import (
    ProposalChildReceiptAny,
    TerminalEgressDispositionV1,
    TerminalEgressKindV1,
    TerminalEgressReceiptV1,
    TerminalEgressReceiptV2,
    TerminalEgressReceiptV4,
    TerminalEgressStillCurrentReceiptV1,
    TerminalEgressUnchangedReceiptV1,
    _optional_tagged,
    _StrictEgressReceiptModel,
    _validate_proposal_receipt_shape,
    _validate_proposal_target_paths,
    _validate_v2_receipt_shape,
)


class TerminalEgressReceiptV3(_StrictEgressReceiptModel):
    """Frozen legacy proposal receipt (``playbill-terminal-egress-receipt-v3``).

    Retained strictly for historical replay and verification. Active ``claims``
    terminals emit ``TerminalEgressReceiptV4`` (or unchanged / still-current
    receipts) without inheriting from this class.
    """

    tag: Literal["playbill-terminal-egress-receipt-v3"] = "playbill-terminal-egress-receipt-v3"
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

    _optional_digests = field_validator(
        "bound_artifact_digest",
        "producer_receipt_digest",
        "operation_key",
    )(_optional_tagged)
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
    def _proposal_shape(self) -> TerminalEgressReceiptV3:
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
        return self


TerminalEgressReceiptAny = Annotated[
    TerminalEgressReceiptV1
    | TerminalEgressReceiptV2
    | TerminalEgressReceiptV3
    | TerminalEgressReceiptV4
    | TerminalEgressUnchangedReceiptV1
    | TerminalEgressStillCurrentReceiptV1,
    Field(discriminator="tag"),
]

LEGACY_TERMINAL_EGRESS_RECEIPT_TAGS: frozenset[str] = frozenset(
    {
        "playbill-terminal-egress-receipt-v1",
        "playbill-terminal-egress-receipt-v2",
        "playbill-terminal-egress-receipt-v3",
        "playbill-terminal-egress-receipt-v4",
        "playbill-terminal-egress-unchanged-receipt-v1",
        "playbill-terminal-egress-still-current-receipt-v1",
    }
)

_TERMINAL_EGRESS_RECEIPT_ADAPTER: TypeAdapter[TerminalEgressReceiptAny] = TypeAdapter(
    TerminalEgressReceiptAny
)


def parse_terminal_egress_receipt(raw: object) -> TerminalEgressReceiptAny:
    """Parse any historical or active terminal egress receipt (V1–V4, unchanged, still-current)."""

    if isinstance(raw, (bytes, bytearray, str)):
        return _TERMINAL_EGRESS_RECEIPT_ADAPTER.validate_json(raw)
    return _TERMINAL_EGRESS_RECEIPT_ADAPTER.validate_python(raw)


__all__ = [
    "LEGACY_TERMINAL_EGRESS_RECEIPT_TAGS",
    "TerminalEgressReceiptAny",
    "TerminalEgressReceiptV1",
    "TerminalEgressReceiptV2",
    "TerminalEgressReceiptV3",
    "TerminalEgressReceiptV4",
    "TerminalEgressStillCurrentReceiptV1",
    "TerminalEgressUnchangedReceiptV1",
    "parse_terminal_egress_receipt",
]
