"""Non-wire ClaimType structural primitives used before policy activation."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, ValidationError, field_validator, model_validator

from cruxible_client.contracts.canonical import Sha256Value, typed_digest
from cruxible_client.contracts.diagnostics import CompilerDiagnostic
from cruxible_client.contracts.shapes import FieldType, coerce_field_type

CLAIM_TYPE_STRUCTURAL_SIGNATURE_DOMAIN = "playbill-claim-type-structural-signature-v1"

ClaimRole = Literal["normative", "observation", "derivation"]
HistoricalClaimRole = Literal["normative", "observation", "environment_binding", "derivation"]
ClaimObjectKind = Literal["literal", "subject"]
ClaimCardinality = Literal["one", "many"]
ReferentSensitivity = Literal["identity", "shell"]


def active_claim_role(role: HistoricalClaimRole | None) -> ClaimRole | None:
    """Drop the retired ``environment_binding`` role when projecting active surfaces."""

    if role is None or role == "environment_binding":
        return None
    return role


def active_claim_roles(roles: Iterable[HistoricalClaimRole]) -> tuple[ClaimRole, ...]:
    """Return active roles from a historical role sequence, preserving order."""

    return tuple(role for role in roles if role != "environment_binding")


_SEMANTIC_KIND_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}(?:\.[a-z][a-z0-9_]{0,63})*$")


class _StrictClaimTypeStructureModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def _semantic_kind(value: str, *, label: str) -> str:
    if unicodedata.normalize("NFC", value) != value or not _SEMANTIC_KIND_RE.fullmatch(value):
        raise ValueError(f"{label} is not a canonical semantic kind")
    return value


class ClaimTypeStructure(_StrictClaimTypeStructureModel):
    """Policy-free ClaimType shape; deliberately not a governed artifact format."""

    predicate: str
    allowed_subject_kinds: tuple[str, ...]
    value: FieldType

    @field_validator("value", mode="before")
    @classmethod
    def _value(cls, value: Any) -> object:
        return coerce_field_type(value)

    cardinality: ClaimCardinality
    permitted_roles: tuple[HistoricalClaimRole, ...]
    referent_sensitivity: ReferentSensitivity = "identity"

    @field_validator("predicate")
    @classmethod
    def _predicate(cls, value: str) -> str:
        return _semantic_kind(value, label="ClaimType predicate")

    @field_validator("allowed_subject_kinds")
    @classmethod
    def _kinds(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if tuple(sorted(set(value), key=lambda item: item.encode("utf-8"))) != value:
            raise ValueError("ClaimType semantic kinds must be sorted and unique")
        for item in value:
            _semantic_kind(item, label="ClaimType semantic kind")
        return value

    @field_validator("permitted_roles")
    @classmethod
    def _roles(cls, value: tuple[HistoricalClaimRole, ...]) -> tuple[HistoricalClaimRole, ...]:
        if not value or tuple(sorted(set(value), key=lambda item: item.encode("utf-8"))) != value:
            raise ValueError("ClaimType roles must be nonempty, sorted, and unique")
        return value

    @model_validator(mode="after")
    def _subject_range(self) -> ClaimTypeStructure:
        if not self.allowed_subject_kinds:
            raise ValueError("ClaimType requires at least one allowed subject kind")
        return self


class ClaimTypeStructuralCheck(_StrictClaimTypeStructureModel):
    """Local compiler coverage that explicitly makes no acceptance claim."""

    tag: Literal["playbill-claim-type-structural-check-v1"] = (
        "playbill-claim-type-structural-check-v1"
    )
    coverage: Literal["local_only"] = "local_only"
    status: Literal["valid", "invalid"]
    structure: ClaimTypeStructure | None = None
    diagnostics: tuple[CompilerDiagnostic, ...] = ()

    @model_validator(mode="after")
    def _status_shape(self) -> "ClaimTypeStructuralCheck":
        if self.status == "valid" and (self.structure is None or self.diagnostics):
            raise ValueError("valid structural check requires a structure and no diagnostics")
        if self.status == "invalid" and (self.structure is not None or not self.diagnostics):
            raise ValueError("invalid structural check requires diagnostics only")
        return self


def claim_type_structural_signature(structure: ClaimTypeStructure) -> str:
    """Return the shape-only signature two ClaimTypes share when they mean the same.

    Write-time reuse checking and read-time discovery must agree on structural
    identity, so both derive it here instead of from private local copies.
    """

    return typed_digest(
        Sha256Value,
        CLAIM_TYPE_STRUCTURAL_SIGNATURE_DOMAIN,
        structure.model_dump(mode="json"),
    ).tagged


def check_claim_type_structure(value: object) -> ClaimTypeStructuralCheck:
    """Validate a local draft without registering, digesting, or accepting it."""

    try:
        structure = ClaimTypeStructure.model_validate(value)
    except ValidationError as exc:
        locations = sorted(
            {
                ".".join(str(part) for part in error["loc"]) or "$"
                for error in exc.errors(include_url=False)
            }
        )
        return ClaimTypeStructuralCheck(
            status="invalid",
            diagnostics=(
                CompilerDiagnostic(
                    code="cruxible.claim_type.structure_invalid",
                    severity="error",
                    message=("Local ClaimType structure is invalid at: " + ", ".join(locations)),
                ),
            ),
        )
    return ClaimTypeStructuralCheck(status="valid", structure=structure)


def is_observation_only_claim_type(claim_type: object) -> bool:
    """Whether a ClaimType permits the observation role and nothing else.

    ``claim_type`` is anything carrying ``permitted_roles`` (a ClaimType, its
    structure, or a card). Such a Claim records what a source reported, never a
    judgment made from it. A ClaimType that also permits ``normative`` (or any
    other role) is never observation-only: the settle verifier does not filter
    a changed Claim by its role, so a grant scoped to a mixed ClaimType would
    reach judgments too. Shared by every surface that grants or carries
    authority over observations only: the ``observations`` settle scope, and
    the carry of that authority across a pure, non-widening provider build
    move (compiler revision 74).
    """

    return tuple(getattr(claim_type, "permitted_roles", ())) == ("observation",)


__all__ = [
    "ClaimCardinality",
    "ClaimObjectKind",
    "ClaimRole",
    "HistoricalClaimRole",
    "ClaimTypeStructuralCheck",
    "ClaimTypeStructure",
    "ReferentSensitivity",
    "active_claim_role",
    "active_claim_roles",
    "check_claim_type_structure",
    "claim_type_structural_signature",
    "is_observation_only_claim_type",
]
