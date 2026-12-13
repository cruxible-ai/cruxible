"""Frozen legacy verifier for V1 Capture envelopes and V1 run coordinates.

Active Capture envelopes use ``CaptureEnvelope`` (``playbill-capture-envelope-v2``)
and ``CaptureRunCoordinate`` (``playbill-capture-run-coordinate-v2``) in
``cruxible_client.contracts.captures``. Frozen V1 envelope and run-coordinate
models remain here strictly for historical read/replay verification and
self-asserted direct-authoring compatibility under their exact frozen preimages.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from cruxible_client.contracts.artifacts import ArtifactIdentity
from cruxible_client.contracts.canonical import Sha256Value
from cruxible_client.contracts.source_references import (
    EvidenceCommitment,
    ExternalSourceReference,
    SourceEffectiveTime,
    SourceReference,
    validate_source_commitment,
)

_RUN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_.:-]{0,255}$")


class _StrictLegacyCaptureModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class CaptureRunCoordinateV1(_StrictLegacyCaptureModel):
    tag: Literal["playbill-capture-run-coordinate-v1"] = "playbill-capture-run-coordinate-v1"
    run_kind: Literal["procedure", "watcher", "provider"]
    run_id: str
    bound_generation: str
    executable_identity: ArtifactIdentity
    executable_digest: str

    @field_validator("run_id")
    @classmethod
    def _run_id(cls, value: str) -> str:
        if not _RUN_ID_RE.fullmatch(value):
            raise ValueError("Capture run_id is not canonical")
        return value

    @field_validator("bound_generation", "executable_digest")
    @classmethod
    def _digest(cls, value: str) -> str:
        Sha256Value.from_tagged(value)
        return value


class CaptureEnvelopeV1(_StrictLegacyCaptureModel):
    tag: Literal["playbill-capture-envelope-v1"] = "playbill-capture-envelope-v1"
    capture_contract_digest: str
    source: SourceReference
    commitment: EvidenceCommitment
    run_coordinate: CaptureRunCoordinateV1
    run_receipt_digest: str
    producer: ArtifactIdentity
    producer_binding_digest: str
    observed_at: datetime
    source_effective_time: SourceEffectiveTime | None = None
    reducer_digest: str | None = None
    input_receipt_set_manifest_digest: str | None = None

    @field_validator(
        "capture_contract_digest",
        "run_receipt_digest",
        "producer_binding_digest",
        "reducer_digest",
        "input_receipt_set_manifest_digest",
    )
    @classmethod
    def _digest(cls, value: str | None) -> str | None:
        if value is not None:
            Sha256Value.from_tagged(value)
        return value

    @field_validator("observed_at")
    @classmethod
    def _observed_at(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("Capture observed_at must be timezone-aware")
        return value

    @model_validator(mode="after")
    def _envelope_shape(self) -> CaptureEnvelopeV1:
        validate_source_commitment(self.source, self.commitment)
        if isinstance(self.source, ExternalSourceReference):
            if self.source.producer_binding_digest != self.producer_binding_digest:
                raise ValueError("external source and envelope producer bindings differ")
        derived = (
            self.reducer_digest is not None or self.input_receipt_set_manifest_digest is not None
        )
        if derived != (
            self.reducer_digest is not None and self.input_receipt_set_manifest_digest is not None
        ):
            raise ValueError("derived Captures require reducer and input receipt-set together")
        return self


__all__ = [
    "CaptureEnvelopeV1",
    "CaptureRunCoordinateV1",
    "_RUN_ID_RE",
]
