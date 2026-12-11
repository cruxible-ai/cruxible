"""Lean reference contract for ResolutionContract pins on Line/Procedure run requests."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from cruxible_client.contracts.artifacts import ArtifactIdentity
from cruxible_client.contracts.canonical import ArtifactDigest
from cruxible_client.contracts.projection import AcceptedCoordinate


class ResolutionContractReference(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, json_schema_mode_override="validation")

    identity: ArtifactIdentity
    artifact_digest: str
    coordinate: AcceptedCoordinate

    @field_validator("artifact_digest")
    @classmethod
    def _digest(cls, value: str) -> str:
        ArtifactDigest.from_tagged(value)
        return value

    @model_validator(mode="after")
    def _kind(self) -> ResolutionContractReference:
        if self.identity.kind != "ResolutionContract":
            raise ValueError("investigation must reference a ResolutionContract")
        return self


__all__ = ["ResolutionContractReference"]
