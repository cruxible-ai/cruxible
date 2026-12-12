"""Lean request contracts for ``get`` and ``get-batch`` reads."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from cruxible_client.contracts.projection import AcceptedCoordinate

GetDetail = Literal[
    "summary",
    "evidence",
    "why",
    "history",
    "incoming",
    "dependents",
    "pairs",
    "runs",
    "backlinks",
    "notes",
    "proof",
    "body",
]
GetRefKind = Literal[
    "file",
    "claim",
    "subject",
    "claim_type",
    "document",
    "procedure",
    "query",
    "capture_contract",
    "trigger",
    "subject_kind",
    "proposal",
    "line",
    "capture",
    "resolution_contract",
    "mandate",
    "procedure_run",
    "principal",
    "approval_policy",
    "procedure_runtime_policy",
    "provider",
    "contract",
    "capability",
    "runbook",
    "source",
    "note",
]
ReadSurface = Literal["mcp", "cli", "sdk"]

#: A Document body larger than this is never returned whole; pass a byte range.
GET_BODY_DEFAULT_MAX_BYTES = 64 * 1024
#: The widest byte range one ``get(detail="body")`` returns.
GET_BODY_RANGE_MAX_BYTES = 256 * 1024
#: Rows per paged ``get`` detail (history, incoming, pairs, runs, backlinks, notes).
GET_HISTORY_DEFAULT_LIMIT = 20
GET_HISTORY_MAX_LIMIT = 200
#: The ``get`` details that page with ``limit`` and ``cursor``.
GET_PAGED_DETAILS: tuple[str, ...] = (
    "history",
    "incoming",
    "pairs",
    "runs",
    "backlinks",
    "notes",
)
#: The most references one internal batch read resolves.
GET_BATCH_MAX_REFS = 64

# A git oid or a prefix of one; the read resolves it (at least 12 hex, unique).
_GIT_OID = r"^[0-9a-f]{1,64}$"


class _StrictGetRequestModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ByteRange(_StrictGetRequestModel):
    """A half-open byte range ``[start, end)`` of a Document body."""

    start: int = Field(ge=0, description="First byte, zero-based.")
    end: int = Field(gt=0, description="One past the last byte.")

    @model_validator(mode="after")
    def _ordered(self) -> ByteRange:
        if self.end <= self.start:
            raise ValueError("range end must be greater than start (for example 0:4096)")
        if self.end - self.start > GET_BODY_RANGE_MAX_BYTES:
            raise ValueError(
                f"range spans more than {GET_BODY_RANGE_MAX_BYTES} bytes; "
                f"read it in slices (for example 0:{GET_BODY_RANGE_MAX_BYTES})"
            )
        return self

    @classmethod
    def parse(cls, value: str) -> ByteRange:
        """Read the CLI spelling ``start:end``."""

        start, separator, end = value.partition(":")
        if not separator or not start.isdigit() or not end.isdigit():
            raise ValueError("range must be start:end in bytes (for example 0:4096)")
        return cls(start=int(start), end=int(end))


class GetRequest(_StrictGetRequestModel):
    tag: Literal["playbill-get-request-v1"] = "playbill-get-request-v1"
    ref: str = Field(min_length=1, max_length=512)
    detail: GetDetail = "summary"
    range: ByteRange | None = None
    at: AcceptedCoordinate | str | None = None
    evaluation_time: datetime | None = None
    surface: ReadSurface = "mcp"
    limit: int | None = Field(default=None, ge=1, le=GET_HISTORY_MAX_LIMIT)
    cursor: str | None = Field(default=None, min_length=1)
    field: str | None = Field(default=None, min_length=1, max_length=512)
    full_coordinate: bool = False
    full_ids: bool = Field(default=False, exclude_if=lambda value: not value)

    @field_validator("detail", mode="before")
    @classmethod
    def _normalize_detail(cls, value: object) -> object:
        if value in {"proof-full", "proof_full", "full"}:
            return "proof"
        return value

    @field_validator("at")
    @classmethod
    def _at(cls, value: AcceptedCoordinate | str | None) -> AcceptedCoordinate | str | None:
        if isinstance(value, str) and not re.fullmatch(_GIT_OID, value):
            raise ValueError(
                "at must be an accepted coordinate, a lowercase hex git oid (a unique "
                "prefix of at least 12 characters), or a generation number (for example 42; "
                "an all-digit value of 11 or fewer characters is always a generation)"
            )
        return value

    @field_validator("evaluation_time")
    @classmethod
    def _aware(cls, value: datetime | None) -> datetime | None:
        if value is not None and value.utcoffset() is None:
            raise ValueError("evaluation_time must be timezone-aware (for example ...Z)")
        return value

    @model_validator(mode="after")
    def _range_only_for_body(self) -> GetRequest:
        if self.range is not None and self.detail != "body":
            raise ValueError('range applies only to detail="body"')
        if (
            self.limit is not None or self.cursor is not None
        ) and self.detail not in GET_PAGED_DETAILS:
            raise ValueError(
                'limit and cursor page detail="history", "incoming", "pairs", "runs", "notes" or '
                '"backlinks" only'
            )
        if self.field is not None and self.detail != "history":
            raise ValueError('field narrows detail="history" on a Subject only')
        return self


class GetBatchRequest(_StrictGetRequestModel):
    """Several references read at one coordinate and one detail: an SDK-internal route.

    Agents call ``get`` once per reference; the SDK reads a whole vocabulary
    (every ClaimType envelope, for ``world()``) in a few round trips with this,
    and resolves individual World Subjects without population-wide suggestions.
    Every result answers the coordinate the first one resolved.
    """

    tag: Literal["playbill-get-batch-request-v1"] = "playbill-get-batch-request-v1"
    refs: tuple[str, ...] = Field(min_length=1, max_length=GET_BATCH_MAX_REFS)
    detail: Literal["summary", "proof"] = "proof"
    at: AcceptedCoordinate | str | None = None
    evaluation_time: datetime | None = None
    surface: ReadSurface = "sdk"
    subject_suggestions: bool = Field(
        default=True,
        description=(
            "SDK-internal: suggest nearest Subject names when resolution fails. "
            "World sets false to bound absent Subject lookups to the identity "
            "indexes. Other kinds retain their ordinary suggestions."
        ),
    )
    allow_missing: bool = Field(
        default=False,
        description=(
            "SDK-internal: when true, refs that fail resolution with "
            "cruxible.get.ref_not_found are returned in `missing` instead of "
            "failing the batch with HTTP 404."
        ),
    )


__all__ = [
    "ByteRange",
    "GET_BATCH_MAX_REFS",
    "GET_BODY_DEFAULT_MAX_BYTES",
    "GET_BODY_RANGE_MAX_BYTES",
    "GET_HISTORY_DEFAULT_LIMIT",
    "GET_HISTORY_MAX_LIMIT",
    "GET_PAGED_DETAILS",
    "GetBatchRequest",
    "GetDetail",
    "GetRefKind",
    "GetRequest",
    "ReadSurface",
]
