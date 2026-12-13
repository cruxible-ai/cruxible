"""Exact-subject signed Claim evidence, distinct from change-set approval.

Frozen V1 acceptance-time ClaimAttestation verifiers live in
``cruxible_client.contracts._legacy.claim_attestations``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from datetime import datetime
from typing import Literal, TypeAlias

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from cruxible_client.contracts.artifacts import ArtifactIdentity
from cruxible_client.contracts.canonical import (
    CasDigest,
    Sha256Value,
    canonical_bytes,
    typed_digest,
)
from cruxible_client.contracts.errors import FormatError
from cruxible_client.contracts.projection import AcceptedCoordinate
from cruxible_client.contracts.temporal import ensure_utc
from cruxible_client.contracts.types import PrincipalRecord

ClaimStance = Literal["support", "contradict", "unsure"]
ClaimAttestationBasis: TypeAlias = Literal["examined_existing", "new_capture"]
AttestationGrade = Literal["verified_provider", "verified_principal"]
ClaimAttestationCoverage = Literal["exact_subject", "shell_stale"]

_SIGNATURE_RE = re.compile(r"^[0-9a-f]{128}$")


class ClaimAttestationError(FormatError):
    """A ClaimAttestation is malformed, misbound, stale, or cryptographically invalid."""


class _StrictClaimAttestationModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def accepted_referent_coordinates_from_tree(
    tree: Mapping[str, bytes],
    *,
    current: AcceptedCoordinate,
) -> frozenset[AcceptedCoordinate]:
    """Recover accepted bases recorded by immutable member-law evaluations."""

    coordinates = {current}
    for path in sorted(tree, key=lambda item: item.encode("utf-8")):
        if not re.fullmatch(r"changesets/cs-[0-9]{20}\.json", path):
            continue
        try:
            payload = json.loads(tree[path])
            law_evidence = payload.get("law_evidence", [])
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ClaimAttestationError(f"accepted change-set is malformed: {path}") from exc
        if not isinstance(law_evidence, list):
            continue
        for member in law_evidence:
            if not isinstance(member, dict):
                continue
            value = member.get("evaluation_coordinate")
            if not isinstance(value, dict):
                continue
            try:
                coordinates.add(
                    AcceptedCoordinate(
                        git_oid=value["git_oid"],
                        semantic_root=value["semantic_root"],
                        generation_root=value["generation_root"],
                        compiler_digest=value["compiler_digest"],
                    )
                )
            except (KeyError, TypeError, ValueError) as exc:
                raise ClaimAttestationError(
                    f"accepted law evaluation coordinate is malformed: {path}"
                ) from exc
    return frozenset(coordinates)


CLAIM_ATTESTATION_SIGNATURE_V2_DOMAIN = "playbill-claim-attestation-signature-v2"
CLAIM_ATTESTATION_STATEMENT_V2_DOMAIN = "playbill-claim-attestation-statement-v2"
CLAIM_ATTESTATION_ENVELOPE_V2_DOMAIN = "playbill-claim-attestation-envelope-v2"
CLAIM_ATTESTATION_VERIFICATION_ACCOUNT_V1_DOMAIN = (
    "playbill-claim-attestation-verification-account-v1"
)


class ClaimAttestationStatement(_StrictClaimAttestationModel):
    """Complete signed observation bound to one exact accepted Claim artifact."""

    tag: Literal["playbill-claim-attestation-v2"] = "playbill-claim-attestation-v2"
    instance_id: str
    referent_coordinate: AcceptedCoordinate
    claim_identity: ArtifactIdentity
    claim_artifact_digest: str
    claim_statement_digest: str
    subject_shell_digest: str
    object_shell_digest: str | None = None
    attesting_principal_id: str
    signing_key_digest: str
    attestation_basis: ClaimAttestationBasis
    stance: ClaimStance
    cited_capture_digests: tuple[str, ...]
    attested_at: datetime = Field(description="Reads ASSERTION TIME.")
    valid_until: datetime | None = Field(default=None, description="Reads VALIDITY WINDOW.")

    @field_validator(
        "claim_artifact_digest",
        "claim_statement_digest",
        "subject_shell_digest",
        "object_shell_digest",
        "signing_key_digest",
    )
    @classmethod
    def _sha256(cls, value: str | None) -> str | None:
        if value is not None:
            Sha256Value.from_tagged(value)
        return value

    @field_validator("cited_capture_digests")
    @classmethod
    def _capture_set(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if value != tuple(sorted(set(value), key=lambda item: item.encode("ascii"))):
            raise ValueError("V2 ClaimAttestationV1 captures must be ASCII-sorted and unique")
        for digest in value:
            CasDigest.from_tagged(digest)
        return value

    @field_validator("attested_at", "valid_until")
    @classmethod
    def _v2_time(cls, value: datetime | None) -> datetime | None:
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("V2 ClaimAttestationV1 times must be timezone-aware")
        return None if value is None else ensure_utc(value)

    @model_validator(mode="after")
    def _v2_shape(self) -> ClaimAttestationStatement:
        """ASSERTION TIME must belong to the declared VALIDITY WINDOW."""
        if self.claim_identity.kind != "Claim":
            raise ValueError("V2 ClaimAttestationV1 identity kind must be Claim")
        from cruxible_client.contracts.claims import claim_path

        claim_path(self.claim_identity.name)
        if self.valid_until is not None and self.valid_until <= self.attested_at:
            raise ValueError("V2 ClaimAttestationV1 validity interval must be increasing")
        if self.attestation_basis == "new_capture" and not self.cited_capture_digests:
            raise ValueError("new_capture ClaimAttestations require at least one Capture")
        return self


class ClaimAttestation(_StrictClaimAttestationModel):
    tag: Literal["playbill-claim-attestation-envelope-v2"] = (
        "playbill-claim-attestation-envelope-v2"
    )
    statement: ClaimAttestationStatement
    algorithm: Literal["ed25519-v1"] = "ed25519-v1"
    signature: str

    @field_validator("signature")
    @classmethod
    def _v2_signature(cls, value: str) -> str:
        if not _SIGNATURE_RE.fullmatch(value):
            raise ValueError("V2 ClaimAttestationV1 signature must be 64 lowercase-hex bytes")
        return value


class ClaimAttestationCaptureReference(_StrictClaimAttestationModel):
    tag: Literal["playbill-claim-attestation-capture-reference-v1"] = (
        "playbill-claim-attestation-capture-reference-v1"
    )
    capture_digest: str

    @field_validator("capture_digest")
    @classmethod
    def _capture_digest(cls, value: str) -> str:
        CasDigest.from_tagged(value)
        return value


class PreparedClaimAttestationRequest(_StrictClaimAttestationModel):
    """What the caller signs, before the exact Claim is read.

    The signed basis follows from the evidence (D-R42): Capture references (the
    Captures the attestation evidence step made or resolved) sign
    ``new_capture``; none sign ``examined_existing`` over the Claim's own
    evidence citations.
    """

    tag: Literal["playbill-prepared-claim-attestation-request-v1"] = (
        "playbill-prepared-claim-attestation-request-v1"
    )
    claim_id: str
    stance: ClaimStance
    capture_references: tuple[ClaimAttestationCaptureReference, ...] = ()
    referent_coordinate: AcceptedCoordinate | None = None
    attested_at: datetime = Field(description="Reads ASSERTION TIME.")
    valid_until: datetime | None = Field(default=None, description="Reads VALIDITY WINDOW.")

    @property
    def attestation_basis(self) -> ClaimAttestationBasis:
        return "new_capture" if self.capture_references else "examined_existing"

    @field_validator("capture_references")
    @classmethod
    def _references(
        cls, value: tuple[ClaimAttestationCaptureReference, ...]
    ) -> tuple[ClaimAttestationCaptureReference, ...]:
        digests = tuple(item.capture_digest for item in value)
        if digests != tuple(sorted(set(digests), key=lambda item: item.encode("ascii"))):
            raise ValueError("attestation Capture references must be ASCII-sorted and unique")
        return value

    @field_validator("attested_at", "valid_until")
    @classmethod
    def _prepared_time(cls, value: datetime | None) -> datetime | None:
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("prepared attestation times must be timezone-aware")
        return None if value is None else ensure_utc(value)

    @model_validator(mode="after")
    def _prepared_shape(self) -> PreparedClaimAttestationRequest:
        """ASSERTION TIME must belong to the declared VALIDITY WINDOW."""
        if self.valid_until is not None and self.valid_until <= self.attested_at:
            raise ValueError("prepared attestation validity interval must be increasing")
        return self


class ClaimAttestationResolvedArtifact(_StrictClaimAttestationModel):
    tag: Literal["playbill-claim-attestation-resolved-artifact-v1"] = (
        "playbill-claim-attestation-resolved-artifact-v1"
    )
    identity: ArtifactIdentity
    artifact_digest: str
    live_at_append: bool

    @field_validator("artifact_digest")
    @classmethod
    def _artifact_digest(cls, value: str) -> str:
        Sha256Value.from_tagged(value)
        return value


class VerifiedClaimAttestation(_StrictClaimAttestationModel):
    tag: Literal["playbill-verified-claim-attestation-v2"] = (
        "playbill-verified-claim-attestation-v2"
    )
    statement_digest: str
    envelope_digest: str
    statement: ClaimAttestationStatement
    referent_coordinate: AcceptedCoordinate
    append_coordinate: AcceptedCoordinate
    attesting_principal_id: str
    submitted_by: str
    current_at_append: bool
    resolved_artifacts: tuple[ClaimAttestationResolvedArtifact, ...] = ()
    admitted_capture_digests: tuple[str, ...] = ()
    recorded_at: datetime

    @field_validator("statement_digest", "envelope_digest")
    @classmethod
    def _account_digest(cls, value: str) -> str:
        Sha256Value.from_tagged(value)
        return value

    @field_validator("admitted_capture_digests")
    @classmethod
    def _admitted(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if value != tuple(sorted(set(value), key=lambda item: item.encode("ascii"))):
            raise ValueError("admitted Capture digests must be ASCII-sorted and unique")
        for digest in value:
            CasDigest.from_tagged(digest)
        return value

    @field_validator("recorded_at")
    @classmethod
    def _recorded_at(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("verification account recorded_at must be timezone-aware")
        return ensure_utc(value)

    @model_validator(mode="after")
    def _verification_shape(self) -> VerifiedClaimAttestation:
        if self.statement_digest != claim_attestation_v2_statement_digest(self.statement):
            raise ValueError("verification account statement digest differs")
        if self.referent_coordinate != self.statement.referent_coordinate:
            raise ValueError("verification account referent coordinate differs")
        if self.attesting_principal_id != self.statement.attesting_principal_id:
            raise ValueError("verification account principal differs")
        if not set(self.admitted_capture_digests).issubset(self.statement.cited_capture_digests):
            raise ValueError("verification account admits an uncited Capture")
        resolved_keys = tuple(
            (item.identity.qualified, item.artifact_digest) for item in self.resolved_artifacts
        )
        if resolved_keys != tuple(sorted(set(resolved_keys))):
            raise ValueError("verification account artifacts must be sorted and unique")
        return self


class ClaimAttestationAppendRequest(_StrictClaimAttestationModel):
    tag: Literal["playbill-claim-attestation-append-request-v1"] = (
        "playbill-claim-attestation-append-request-v1"
    )
    attestation: ClaimAttestation
    capture_references: tuple[ClaimAttestationCaptureReference, ...] = ()

    @field_validator("capture_references")
    @classmethod
    def _append_references(
        cls, value: tuple[ClaimAttestationCaptureReference, ...]
    ) -> tuple[ClaimAttestationCaptureReference, ...]:
        digests = tuple(item.capture_digest for item in value)
        if digests != tuple(sorted(set(digests), key=lambda item: item.encode("ascii"))):
            raise ValueError("attestation Capture references must be ASCII-sorted and unique")
        return value

    @model_validator(mode="after")
    def _request_shape(self) -> ClaimAttestationAppendRequest:
        stated = self.attestation.statement.cited_capture_digests
        referenced = tuple(item.capture_digest for item in self.capture_references)
        if referenced and referenced != stated:
            raise ValueError("append Capture references differ from the signed statement")
        if self.attestation.statement.attestation_basis == "new_capture" and referenced != stated:
            raise ValueError("new_capture append requires every signed Capture reference")
        if self.attestation.statement.attestation_basis == "examined_existing" and referenced:
            raise ValueError("examined_existing append accepts no Capture references")
        return self


class ClaimAttestationAppendResult(_StrictClaimAttestationModel):
    tag: Literal["playbill-claim-attestation-append-result-v1"] = (
        "playbill-claim-attestation-append-result-v1"
    )
    event_digest: str
    partition_digest: str
    statement_digest: str
    envelope_digest: str
    partition_sequence: int
    recorded_coordinate: AcceptedCoordinate
    recorded_head: str
    current_head: str
    submitted_by: str
    recorded_at: datetime

    @field_validator(
        "event_digest",
        "partition_digest",
        "statement_digest",
        "envelope_digest",
        "recorded_head",
        "current_head",
    )
    @classmethod
    def _result_digest(cls, value: str) -> str:
        Sha256Value.from_tagged(value)
        return value

    @field_validator("recorded_at")
    @classmethod
    def _result_time(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("append result recorded_at must be timezone-aware")
        return ensure_utc(value)


def claim_attestation_v2_statement_bytes(
    statement: ClaimAttestationStatement | ClaimAttestation,
) -> bytes:
    unsigned = statement.statement if isinstance(statement, ClaimAttestation) else statement
    return canonical_bytes(
        {
            "algorithm": "ed25519-v1",
            "domain": CLAIM_ATTESTATION_SIGNATURE_V2_DOMAIN,
            "instance_id": unsigned.instance_id,
            "statement": unsigned.model_dump(mode="json"),
        }
    )


def claim_attestation_v2_statement_digest(statement: ClaimAttestationStatement) -> str:
    payload = statement.model_dump(mode="json", exclude={"tag"})
    return typed_digest(
        Sha256Value,
        CLAIM_ATTESTATION_STATEMENT_V2_DOMAIN,
        payload,
    ).tagged


def claim_attestation_v2_envelope_digest(attestation: ClaimAttestation) -> str:
    payload = attestation.model_dump(mode="json", exclude={"tag"})
    return typed_digest(
        Sha256Value,
        CLAIM_ATTESTATION_ENVELOPE_V2_DOMAIN,
        payload,
    ).tagged


def claim_attestation_verification_account_digest(
    account: VerifiedClaimAttestation,
) -> str:
    payload = account.model_dump(mode="json", exclude={"tag"})
    return typed_digest(
        Sha256Value,
        CLAIM_ATTESTATION_VERIFICATION_ACCOUNT_V1_DOMAIN,
        payload,
    ).tagged


def verify_claim_attestation_v2_signature(
    attestation: ClaimAttestation,
    *,
    public_key: str,
) -> None:
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_key)).verify(
            bytes.fromhex(attestation.signature),
            claim_attestation_v2_statement_bytes(attestation),
        )
    except (InvalidSignature, ValueError) as exc:
        raise ClaimAttestationError(
            "V2 ClaimAttestationV1 Ed25519 signature does not verify"
        ) from exc


def verify_claim_attestation_v2_principal(
    attestation: ClaimAttestation,
    *,
    principal: PrincipalRecord,
) -> None:
    """Enforce the V2 ordinary-principal law at the crypto boundary."""

    statement = attestation.statement
    if principal.kind != "ordinary":
        raise ClaimAttestationError("V2 ClaimAttestationV1 signer must be an ordinary principal")
    if principal.status != "active":
        raise ClaimAttestationError("V2 ClaimAttestationV1 signer must be active")
    if principal.algorithm != "ed25519-v1":
        raise ClaimAttestationError(
            f"V2 ClaimAttestationV1 requires an ed25519-v1 principal, not {principal.algorithm!r}"
        )
    if principal.principal_id != statement.attesting_principal_id:
        raise ClaimAttestationError("V2 ClaimAttestationV1 signer identity differs")
    if principal.public_key_digest != statement.signing_key_digest:
        raise ClaimAttestationError("V2 ClaimAttestationV1 signing key digest differs")
    verify_claim_attestation_v2_signature(attestation, public_key=principal.public_key)


__all__ = [
    "AttestationGrade",
    "CLAIM_ATTESTATION_ENVELOPE_V2_DOMAIN",
    "CLAIM_ATTESTATION_SIGNATURE_V2_DOMAIN",
    "CLAIM_ATTESTATION_STATEMENT_V2_DOMAIN",
    "CLAIM_ATTESTATION_VERIFICATION_ACCOUNT_V1_DOMAIN",
    "ClaimAttestation",
    "ClaimAttestationAppendRequest",
    "ClaimAttestationAppendResult",
    "ClaimAttestationBasis",
    "ClaimAttestationCaptureReference",
    "ClaimAttestationCoverage",
    "ClaimAttestationError",
    "ClaimAttestationResolvedArtifact",
    "ClaimAttestationStatement",
    "ClaimStance",
    "PreparedClaimAttestationRequest",
    "VerifiedClaimAttestation",
    "accepted_referent_coordinates_from_tree",
    "claim_attestation_v2_envelope_digest",
    "claim_attestation_v2_statement_bytes",
    "claim_attestation_v2_statement_digest",
    "claim_attestation_verification_account_digest",
    "verify_claim_attestation_v2_principal",
    "verify_claim_attestation_v2_signature",
]
