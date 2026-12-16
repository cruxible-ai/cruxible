"""Authoring-only ClaimType profiles that expand before semantic law."""

from __future__ import annotations

from typing import Literal, cast

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from cruxible_client.contracts.artifacts import ArtifactIdentity
from cruxible_client.contracts.canonical import (
    Sha256Value,
    normalize_canonical,
    typed_digest,
)
from cruxible_client.contracts.claim_types import ClaimType, claim_type_digest, render_claim_type
from cruxible_client.contracts.errors import FormatError
from cruxible_client.contracts.policies import (
    CAPTURE_CONTRACT_REF_ROLE,
    CaptureContractAdmission,
)
from cruxible_client.contracts.public_names import stored_contract_name

ClaimTypeProfileId = Literal[
    "ordinary-project-fact-v2",
    "append-only-source-observation-v2",
    "policy-owner-normative-claim-v2",
    "replay-verifiable-derivation-v3",
    "source-backed-scientific-result-v2",
]


class AuthoringProfileError(FormatError):
    """A compact authoring profile cannot be expanded unambiguously."""


class _StrictProfileModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ClaimTypeProfileDefinition(_StrictProfileModel):
    tag: Literal["playbill-claim-type-profile-definition-v1"] = (
        "playbill-claim-type-profile-definition-v1"
    )
    profile_id: str
    required_parameters: tuple[str, ...]
    optional_parameters: tuple[str, ...] = ()
    allowed_overrides: tuple[Literal["conflict_result", "require_current"], ...] = (
        "conflict_result",
        "require_current",
    )
    profile_digest: str

    @field_validator("required_parameters", "optional_parameters", "allowed_overrides")
    @classmethod
    def _sets(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if value != tuple(sorted(set(value), key=lambda item: item.encode("utf-8"))):
            raise ValueError("profile definition sets must be sorted and unique")
        return value

    @field_validator("profile_digest")
    @classmethod
    def _digest(cls, value: str) -> str:
        Sha256Value.from_tagged(value)
        return value

    @model_validator(mode="after")
    def _self_digest(self) -> "ClaimTypeProfileDefinition":
        payload = self.model_dump(mode="json")
        payload.pop("tag")
        payload.pop("profile_digest")
        expected = typed_digest(
            Sha256Value,
            "playbill-claim-type-profile-definition-v1",
            payload,
        ).tagged
        if expected != self.profile_digest:
            raise ValueError("authoring profile digest does not reproduce")
        if set(self.required_parameters).intersection(self.optional_parameters):
            raise ValueError("profile parameter cannot be both required and optional")
        return self


def _profile(
    profile_id: ClaimTypeProfileId,
    *,
    required: tuple[str, ...] = (),
    optional: tuple[str, ...] = (),
) -> ClaimTypeProfileDefinition:
    values: dict[str, object] = {
        "profile_id": profile_id,
        "required_parameters": list(required),
        "optional_parameters": list(optional),
        "allowed_overrides": ["conflict_result", "require_current"],
    }
    digest = typed_digest(
        Sha256Value,
        "playbill-claim-type-profile-definition-v1",
        values,
    ).tagged
    return ClaimTypeProfileDefinition(
        profile_id=profile_id,
        required_parameters=required,
        optional_parameters=optional,
        allowed_overrides=("conflict_result", "require_current"),
        profile_digest=digest,
    )


CLAIM_TYPE_AUTHORING_PROFILES: tuple[ClaimTypeProfileDefinition, ...] = (
    _profile(
        "append-only-source-observation-v2",
        required=("capture_contract",),
        optional=("attestation_requirement",),
    ),
    _profile("ordinary-project-fact-v2"),
    _profile("policy-owner-normative-claim-v2"),
    _profile(
        "replay-verifiable-derivation-v3",
        required=("capture_contract",),
        optional=("attestation_requirement",),
    ),
    _profile(
        "source-backed-scientific-result-v2",
        required=("capture_contract",),
        optional=("attestation_requirement",),
    ),
)


class ClaimTypeExpansionEvidence(_StrictProfileModel):
    tag: Literal["playbill-claim-type-expansion-evidence-v1"] = (
        "playbill-claim-type-expansion-evidence-v1"
    )
    profile_id: str
    profile_digest: str
    authoring_source_digest: str
    compiler_digest: str
    overrides: dict[str, object]
    overrides_digest: str
    expanded_output_digest: str
    expanded_artifact_digest: str

    @field_validator(
        "profile_digest",
        "authoring_source_digest",
        "compiler_digest",
        "overrides_digest",
        "expanded_output_digest",
        "expanded_artifact_digest",
    )
    @classmethod
    def _digest(cls, value: str) -> str:
        Sha256Value.from_tagged(value)
        return value

    @field_validator("overrides")
    @classmethod
    def _overrides(cls, value: dict[str, object]) -> dict[str, object]:
        normalized = normalize_canonical(value)
        if not isinstance(normalized, dict):  # pragma: no cover - field type proves this
            raise ValueError("profile overrides must be a canonical object")
        return {str(key): item for key, item in normalized.items()}

    @model_validator(mode="after")
    def _override_binding(self) -> "ClaimTypeExpansionEvidence":
        expected = typed_digest(
            Sha256Value,
            "playbill-claim-type-profile-overrides-v1",
            self.overrides,
        ).tagged
        if self.overrides_digest != expected:
            raise ValueError("profile overrides digest does not reproduce")
        return self


def _definitions() -> dict[str, ClaimTypeProfileDefinition]:
    return {item.profile_id: item for item in CLAIM_TYPE_AUTHORING_PROFILES}


def _contract_ref(parameters: dict[str, object], key: str) -> CaptureContractAdmission:
    """The CaptureContract a profile rule names, by identity: any accepted version."""

    value = parameters[key]
    if not isinstance(value, str) or not value:
        raise AuthoringProfileError(f"profile parameter {key!r} must name a CaptureContract")
    # Public (``cruxible.``) and stored spellings of a reserved contract name
    # the same stored identity.
    name = stored_contract_name(value.removeprefix("CaptureContract:"))
    try:
        target = ArtifactIdentity(kind="CaptureContract", name=name)
    except ValueError as exc:
        raise AuthoringProfileError(
            f"profile parameter {key!r} must name a CaptureContract"
        ) from exc
    return CaptureContractAdmission(role=CAPTURE_CONTRACT_REF_ROLE, target=target)


def verify_claim_type_expansion_evidence(
    evidence: ClaimTypeExpansionEvidence,
    *,
    claim_type: ClaimType,
    compiler_digest: str,
) -> None:
    """Verify profile identity and every digest against the exact expanded bytes."""

    definition = _definitions().get(evidence.profile_id)
    historical = {
        "append-only-source-observation-v1": ("capture_contract", "evidence_kind"),
        "ordinary-project-fact-v1": (),
        "policy-owner-normative-claim-v1": (),
        "replay-verifiable-derivation-v2": ("capture_contract", "evidence_kind"),
        "source-backed-scientific-result-v1": ("capture_contract", "evidence_kind"),
    }
    if evidence.profile_id in historical:
        definition = _profile(
            cast(ClaimTypeProfileId, evidence.profile_id),
            required=historical[evidence.profile_id],
            optional=("attestation_requirement",) if historical[evidence.profile_id] else (),
        )
    if evidence.profile_id == "replay-verifiable-derivation-v1":
        definition = _profile(
            cast(ClaimTypeProfileId, evidence.profile_id),
            required=("capture_contract_digest", "evidence_kind", "reducer_digest"),
            optional=("attestation_requirement",),
        )
    if definition is None or definition.profile_digest != evidence.profile_digest:
        raise AuthoringProfileError("ClaimType expansion names an unknown or stale profile")
    if evidence.compiler_digest != compiler_digest:
        raise AuthoringProfileError("ClaimType expansion names a different compiler")
    rendered = render_claim_type(claim_type)
    expected_output = typed_digest(
        Sha256Value,
        "playbill-claim-type-profile-output-v1",
        {"canonical_bytes_hex": rendered.hex()},
    ).tagged
    if evidence.expanded_output_digest != expected_output:
        raise AuthoringProfileError("ClaimType expansion output digest does not reproduce")
    if evidence.expanded_artifact_digest != claim_type_digest(claim_type).tagged:
        raise AuthoringProfileError("ClaimType expansion artifact digest does not reproduce")


__all__ = [
    "AuthoringProfileError",
    "CLAIM_TYPE_AUTHORING_PROFILES",
    "ClaimTypeProfileId",
    "ClaimTypeExpansionEvidence",
    "ClaimTypeProfileDefinition",
    "verify_claim_type_expansion_evidence",
]
