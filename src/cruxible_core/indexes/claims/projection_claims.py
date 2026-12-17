"""Coordinate-labeled Claim reads over canonical and provisional projections."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Literal

from pydantic import BaseModel, ConfigDict

from cruxible_client.contracts.errors import ProjectionCoordinateError
from cruxible_client.contracts.projection_extensions import (
    ProjectionFact,
)
from cruxible_core.compiler.projection_artifacts import ArtifactEnvelopeRow
from cruxible_core.indexes.projection import AcceptedProjectionCoordinate


class _StrictClaimProjectionModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ProjectedClaimEnvelope(_StrictClaimProjectionModel):
    identity: str
    kind: Literal["claim"]
    format_tag: str
    path: str
    artifact_digest: str
    predecessor_digest: str | None
    revision: int


class ProjectedClaimFact(_StrictClaimProjectionModel):
    schema_id: str
    schema_version: int
    fact_key: str
    value: object


class ClaimProjectionView(_StrictClaimProjectionModel):
    tag: Literal["playbill-claim-projection-v1"] = "playbill-claim-projection-v1"
    coordinate_kind: Literal["canonical"]
    coordinate: AcceptedProjectionCoordinate
    envelope: ProjectedClaimEnvelope
    facts: tuple[ProjectedClaimFact, ...]


def claim_projection_view(
    envelope: ArtifactEnvelopeRow,
    facts: Iterable[ProjectionFact],
    *,
    coordinate: AcceptedProjectionCoordinate,
) -> ClaimProjectionView:
    if envelope.kind != "claim":
        raise ProjectionCoordinateError("Claim query received a non-Claim envelope")
    return ClaimProjectionView(
        coordinate_kind="canonical",
        coordinate=coordinate,
        envelope=ProjectedClaimEnvelope(
            identity=envelope.identity,
            kind="claim",
            format_tag=envelope.format_tag,
            path=envelope.path,
            artifact_digest=envelope.artifact_digest,
            predecessor_digest=envelope.predecessor_digest,
            revision=envelope.revision,
        ),
        facts=tuple(
            ProjectedClaimFact(
                schema_id=fact.schema_id,
                schema_version=fact.schema_version,
                fact_key=fact.fact_key,
                value=fact.value,
            )
            for fact in facts
        ),
    )


__all__ = [
    "ClaimProjectionView",
    "ProjectedClaimEnvelope",
    "ProjectedClaimFact",
    "claim_projection_view",
]
