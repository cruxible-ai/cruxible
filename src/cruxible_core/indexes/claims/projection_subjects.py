"""Coordinate-labeled Subject reads over canonical and provisional projections."""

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


class _StrictSubjectProjectionModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ProjectedSubjectEnvelope(_StrictSubjectProjectionModel):
    identity: str
    kind: Literal["subject"]
    format_tag: str
    path: str
    artifact_digest: str
    predecessor_digest: str | None
    revision: int


class ProjectedSubjectFact(_StrictSubjectProjectionModel):
    schema_id: str
    schema_version: int
    fact_key: str
    value: object


class SubjectProjectionView(_StrictSubjectProjectionModel):
    tag: Literal["playbill-subject-projection-v1"] = "playbill-subject-projection-v1"
    coordinate_kind: Literal["canonical"]
    coordinate: AcceptedProjectionCoordinate
    envelope: ProjectedSubjectEnvelope
    facts: tuple[ProjectedSubjectFact, ...]


def subject_projection_view(
    envelope: ArtifactEnvelopeRow,
    facts: Iterable[ProjectionFact],
    *,
    coordinate: AcceptedProjectionCoordinate,
) -> SubjectProjectionView:
    if envelope.kind != "subject":
        raise ProjectionCoordinateError("Subject query received a non-Subject envelope")
    return SubjectProjectionView(
        coordinate_kind="canonical",
        coordinate=coordinate,
        envelope=ProjectedSubjectEnvelope(
            identity=envelope.identity,
            kind="subject",
            format_tag=envelope.format_tag,
            path=envelope.path,
            artifact_digest=envelope.artifact_digest,
            predecessor_digest=envelope.predecessor_digest,
            revision=envelope.revision,
        ),
        facts=tuple(
            ProjectedSubjectFact(
                schema_id=fact.schema_id,
                schema_version=fact.schema_version,
                fact_key=fact.fact_key,
                value=fact.value,
            )
            for fact in facts
        ),
    )


__all__ = [
    "ProjectedSubjectEnvelope",
    "ProjectedSubjectFact",
    "SubjectProjectionView",
    "subject_projection_view",
]
