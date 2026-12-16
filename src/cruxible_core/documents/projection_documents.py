"""Coordinate-labeled Document reads over canonical and provisional projections."""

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
from cruxible_core.storage.cas import BodyAccessContext

_PROTECTED_DOCUMENT_SCHEMAS = frozenset({"cruxible.document.source_mapping"})


class _StrictDocumentProjectionModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ProjectedDocumentEnvelope(_StrictDocumentProjectionModel):
    identity: str
    kind: Literal["document"]
    format_tag: str
    path: str
    artifact_digest: str
    predecessor_digest: str | None
    revision: int


class ProjectedDocumentFact(_StrictDocumentProjectionModel):
    schema_id: str
    schema_version: int
    fact_key: str
    value: object


class DocumentProjectionView(_StrictDocumentProjectionModel):
    """A deterministic Document view that always discloses its read coordinate."""

    tag: Literal["playbill-document-projection-v1"] = "playbill-document-projection-v1"
    coordinate_kind: Literal["canonical"]
    coordinate: AcceptedProjectionCoordinate
    envelope: ProjectedDocumentEnvelope
    facts: tuple[ProjectedDocumentFact, ...]


def document_projection_view(
    envelope: ArtifactEnvelopeRow,
    facts: Iterable[ProjectionFact],
    *,
    coordinate: AcceptedProjectionCoordinate,
    access: BodyAccessContext,
) -> DocumentProjectionView:
    """Apply the protected-body metadata boundary to normalized compiler facts."""

    if envelope.kind != "document":
        raise ProjectionCoordinateError("Document query received a non-Document envelope")
    visible = tuple(
        ProjectedDocumentFact(
            schema_id=fact.schema_id,
            schema_version=fact.schema_version,
            fact_key=fact.fact_key,
            value=fact.value,
        )
        for fact in facts
        if access.can_read_body or fact.schema_id not in _PROTECTED_DOCUMENT_SCHEMAS
    )
    return DocumentProjectionView(
        coordinate_kind="canonical",
        coordinate=coordinate,
        envelope=ProjectedDocumentEnvelope(
            identity=envelope.identity,
            kind="document",
            format_tag=envelope.format_tag,
            path=envelope.path,
            artifact_digest=envelope.artifact_digest,
            predecessor_digest=envelope.predecessor_digest,
            revision=envelope.revision,
        ),
        facts=visible,
    )


__all__ = [
    "DocumentProjectionView",
    "ProjectedDocumentEnvelope",
    "ProjectedDocumentFact",
    "document_projection_view",
]
