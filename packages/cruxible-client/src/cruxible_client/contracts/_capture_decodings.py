"""Leaf capture-decoding models shared by ``captures`` and ``procedures.extract``."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

#: The most bytes, nesting depth and records any decoding may declare.
MAX_DECODED_BYTES = 1 << 34
MAX_DECODED_DEPTH = 256
MAX_DECODED_RECORDS = 10_000_000

#: The decodings a stored derived CaptureKind or layout may declare (includes
#: frozen historical CSV for provenance verification; new authoring is JSON-only).
DERIVED_CAPTURE_DECODINGS: frozenset[str] = frozenset({"json", "csv"})


class _StrictDecodingModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class CaptureDecodingLimits(_StrictDecodingModel):
    """What decoding one Capture of this kind may produce before it refuses."""

    decoded_bytes: int = Field(ge=1, le=MAX_DECODED_BYTES)
    depth: int = Field(ge=1, le=MAX_DECODED_DEPTH)
    records: int = Field(ge=1, le=MAX_DECODED_RECORDS)


class CaptureCsvDecoding(_StrictDecodingModel):
    """How a CSV Capture is read: an optional comment prefix and a header row."""

    comment_prefix: str | None = Field(
        default=None, min_length=1, max_length=8, exclude_if=lambda value: value is None
    )
    header: bool = True


class CaptureDecoding(_StrictDecodingModel):
    """How the bytes of a Capture of this kind decode, for an ``extract`` that reads them.

    ``format`` names the decoded shape, ``encoding`` the transfer encoding the
    bytes carry (gzip is decoded as a stream, never past ``limits.decoded_bytes``),
    ``csv`` the CSV dialect when ``format`` is ``csv``. It is accepted state:
    core decodes with exactly these declarations, and nothing else adapts them.
    """

    format: Literal["json", "csv", "text", "bytes"]
    encoding: Literal["identity", "gzip"] = "identity"
    csv: CaptureCsvDecoding | None = Field(default=None, exclude_if=lambda value: value is None)
    limits: CaptureDecodingLimits

    @model_validator(mode="after")
    def _dialect(self) -> CaptureDecoding:
        if (self.format == "csv") != (self.csv is not None):
            raise ValueError("a csv decoding declares its csv dialect, and only csv does")
        return self


__all__ = [
    "CaptureCsvDecoding",
    "CaptureDecoding",
    "CaptureDecodingLimits",
    "DERIVED_CAPTURE_DECODINGS",
    "MAX_DECODED_BYTES",
    "MAX_DECODED_DEPTH",
    "MAX_DECODED_RECORDS",
]
