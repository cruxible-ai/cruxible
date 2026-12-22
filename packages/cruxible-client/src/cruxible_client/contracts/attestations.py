"""Externally produced Cruxible approval attestations and quorum verification."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal, TypeAlias

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator, model_validator

from cruxible_client.contracts.candidates import (
    CandidateRecord,
    SemanticCandidate,
    candidate_digest,
)
from cruxible_client.contracts.canonical import (
    ApprovalDigest,
    CandidateDigest,
    SemanticRoot,
    canonical_bytes,
    typed_digest,
)
from cruxible_client.contracts.errors import ApprovalIntegrityError, PrincipalIntegrityError
from cruxible_client.contracts.governance import governance_identifier
from cruxible_client.contracts.principals import PrincipalRegistrySnapshot
from cruxible_client.contracts.types import PrincipalAlgorithm
from cruxible_client.contracts.webauthn import (
    WebAuthnAssertionEvidence,
    validate_p256_der_signature_b64url,
    verify_webauthn_es256_assertion,
    webauthn_challenge,
)

_SIGNATURE_RE = re.compile(r"^[0-9a-f]{128}$")
ApprovalPurpose = Literal["ordinary-artifact", "principal-lifecycle"]


class _StrictAttestationModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ApprovalStatement(_StrictAttestationModel):
    """The exact unsigned `playbill-attest-v1` signature preimage."""

    tag: str = "playbill-attest-v1"
    signer_id: str
    signing_semantic_root: str
    payload_digest: str

    @field_validator("tag")
    @classmethod
    def _tag(cls, value: str) -> str:
        if value != "playbill-attest-v1":
            raise ValueError("approval statement tag is unsupported")
        return value

    @field_validator("signer_id")
    @classmethod
    def _signer_id(cls, value: str) -> str:
        return governance_identifier(value, label="approval signer_id")

    @field_validator("signing_semantic_root")
    @classmethod
    def _signing_semantic_root(cls, value: str) -> str:
        SemanticRoot.from_tagged(value)
        return value

    @field_validator("payload_digest")
    @classmethod
    def _payload_digest(cls, value: str) -> str:
        CandidateDigest.from_tagged(value)
        return value


class ApprovalAttestation(ApprovalStatement):
    """One frozen v1 public Ed25519 approval envelope; it contains no private material."""

    tag: Literal["playbill-attest-v1"] = "playbill-attest-v1"
    sig: str

    @field_validator("sig")
    @classmethod
    def _sig(cls, value: str) -> str:
        if not _SIGNATURE_RE.fullmatch(value):
            raise ValueError("approval signature must be 64 bytes of lowercase Ed25519 hex")
        return value

    @property
    def statement(self) -> ApprovalStatement:
        return ApprovalStatement(
            signer_id=self.signer_id,
            signing_semantic_root=self.signing_semantic_root,
            payload_digest=self.payload_digest,
        )


class ApprovalAttestationV2(_StrictAttestationModel):
    """Explicit-algorithm v2 public approval envelope (Ed25519 or offline WebAuthn ES256)."""

    tag: Literal["cruxible-attest-v2"] = "cruxible-attest-v2"
    signer_id: str
    signing_semantic_root: str
    payload_digest: str
    algorithm: PrincipalAlgorithm
    signature: str
    webauthn: WebAuthnAssertionEvidence | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )

    @field_validator("signer_id")
    @classmethod
    def _signer_id(cls, value: str) -> str:
        return governance_identifier(value, label="approval signer_id")

    @field_validator("signing_semantic_root")
    @classmethod
    def _signing_semantic_root(cls, value: str) -> str:
        SemanticRoot.from_tagged(value)
        return value

    @field_validator("payload_digest")
    @classmethod
    def _payload_digest(cls, value: str) -> str:
        CandidateDigest.from_tagged(value)
        return value

    @model_validator(mode="after")
    def _validate_algorithm_payload(self) -> ApprovalAttestationV2:
        if self.algorithm == "ed25519-v1":
            if not _SIGNATURE_RE.fullmatch(self.signature):
                raise ValueError("ed25519-v1 approval signature must be 64 bytes of lowercase hex")
            if self.webauthn is not None:
                raise ValueError("ed25519-v1 approval envelope must not carry webauthn evidence")
        elif self.algorithm == "webauthn-es256-v1":
            if self.webauthn is None:
                raise ValueError("webauthn-es256-v1 approval envelope requires webauthn evidence")
            validate_p256_der_signature_b64url(self.signature)
        return self

    @property
    def statement(self) -> ApprovalStatement:
        return ApprovalStatement(
            signer_id=self.signer_id,
            signing_semantic_root=self.signing_semantic_root,
            payload_digest=self.payload_digest,
        )


AnyApprovalAttestation: TypeAlias = ApprovalAttestationV2 | ApprovalAttestation

_ANY_APPROVAL_ATTESTATION_ADAPTER: TypeAdapter[AnyApprovalAttestation] = TypeAdapter(
    AnyApprovalAttestation
)


def parse_approval_attestation(payload: object) -> AnyApprovalAttestation:
    """Validate either a frozen v1 or explicit-algorithm v2 approval envelope."""

    return _ANY_APPROVAL_ATTESTATION_ADAPTER.validate_python(payload)


class ApprovalSubmission(_StrictAttestationModel):
    """Authentication context recorded separately from cryptographic signer authority."""

    tag: str = "playbill-approval-submission-v1"
    submitted_by: str
    attestation: AnyApprovalAttestation

    @field_validator("tag")
    @classmethod
    def _tag(cls, value: str) -> str:
        if value != "playbill-approval-submission-v1":
            raise ValueError("approval submission tag is unsupported")
        return value

    @field_validator("submitted_by")
    @classmethod
    def _submitted_by(cls, value: str) -> str:
        return governance_identifier(value, label="authenticated approval submitter")


def approval_statement_bytes(
    statement: ApprovalStatement | AnyApprovalAttestation,
) -> bytes:
    """Return exactly the four-field canonical statement signed by the client."""

    unsigned = (
        statement.statement
        if isinstance(statement, (ApprovalAttestation, ApprovalAttestationV2))
        else statement
    )
    return canonical_bytes(unsigned.model_dump(mode="json"))


def webauthn_approval_challenge(
    statement: ApprovalStatement | AnyApprovalAttestation,
) -> str:
    """Return the deterministic unpadded base64url WebAuthn challenge for an approval statement."""

    return webauthn_challenge(approval_statement_bytes(statement))


def approval_digest(attestation: AnyApprovalAttestation) -> ApprovalDigest:
    payload = attestation.model_dump(mode="json")
    tag = payload.pop("tag")
    return typed_digest(ApprovalDigest, tag, payload)


@dataclass(frozen=True)
class VerifiedApproval:
    submission: ApprovalSubmission
    digest: ApprovalDigest
    signer_key_digest: str
    signer_key_history_ref: str

    @property
    def signer_id(self) -> str:
        return self.submission.attestation.signer_id


def verify_approval(
    submission: ApprovalSubmission,
    *,
    candidate: SemanticCandidate,
    principals: PrincipalRegistrySnapshot,
    purpose: ApprovalPurpose = "ordinary-artifact",
    require_low_s: bool = False,
) -> VerifiedApproval:
    """Verify one public attestation against the exact signing-root registry.

    The expected payload digest is taken under the candidate's own tag
    domain, so an attestation cannot be replayed over a different candidate
    that happens to carry the same five values. Only new submissions require
    low-S. Store reads and accepted history must verify the original bytes.
    """

    attestation = submission.attestation
    expected_digest = candidate_digest(candidate).tagged
    if principals.semantic_root != candidate.parent_semantic_root:
        raise ApprovalIntegrityError("principal registry does not name the candidate parent root")
    if attestation.signing_semantic_root != candidate.parent_semantic_root:
        raise ApprovalIntegrityError("approval signing root differs from the candidate parent")
    if attestation.payload_digest != expected_digest:
        raise ApprovalIntegrityError("approval payload differs from the complete candidate digest")
    try:
        principal = principals.require_active(attestation.signer_id)
    except PrincipalIntegrityError as exc:
        raise ApprovalIntegrityError(str(exc)) from exc
    if principal.kind == "daemon":
        raise ApprovalIntegrityError("the daemon principal cannot provide client approval")
    if purpose == "ordinary-artifact" and principal.kind == "recovery":
        raise ApprovalIntegrityError("recovery principals cannot approve ordinary artifacts")
    statement_bytes = approval_statement_bytes(attestation)
    if isinstance(attestation, ApprovalAttestation):
        if principal.algorithm != "ed25519-v1":
            raise ApprovalIntegrityError(
                f"v1 approval envelope requires an ed25519-v1 principal, "
                f"not {principal.algorithm!r}"
            )
        try:
            public_key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(principal.public_key))
            public_key.verify(bytes.fromhex(attestation.sig), statement_bytes)
        except (InvalidSignature, ValueError) as exc:
            raise ApprovalIntegrityError("approval Ed25519 signature does not verify") from exc
    else:
        if attestation.algorithm != principal.algorithm:
            raise ApprovalIntegrityError(
                f"approval algorithm {attestation.algorithm!r} does not match "
                f"principal algorithm {principal.algorithm!r}"
            )
        if attestation.algorithm == "ed25519-v1":
            try:
                public_key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(principal.public_key))
                public_key.verify(bytes.fromhex(attestation.signature), statement_bytes)
            except (InvalidSignature, ValueError) as exc:
                raise ApprovalIntegrityError("approval Ed25519 signature does not verify") from exc
        elif attestation.algorithm == "webauthn-es256-v1":
            if principal.webauthn is None or attestation.webauthn is None:
                raise ApprovalIntegrityError(
                    "webauthn-es256-v1 approval requires governed principal and assertion metadata"
                )
            try:
                verify_webauthn_es256_assertion(
                    statement_bytes=statement_bytes,
                    signature_b64url=attestation.signature,
                    evidence=attestation.webauthn,
                    public_key_hex=principal.public_key,
                    binding=principal.webauthn,
                    require_low_s=require_low_s,
                )
            except ValueError as exc:
                raise ApprovalIntegrityError(
                    f"approval WebAuthn ES256 signature does not verify: {exc}"
                ) from exc
        else:  # pragma: no cover - closed PrincipalAlgorithm union
            raise ApprovalIntegrityError(
                f"unsupported approval algorithm: {attestation.algorithm!r}"
            )
    return VerifiedApproval(
        submission=submission,
        digest=approval_digest(attestation),
        signer_key_digest=principal.public_key_digest,
        signer_key_history_ref=principals.key_history_reference(principal.principal_id),
    )


def verify_candidate_approvals(
    candidate: CandidateRecord,
    submissions: tuple[ApprovalSubmission, ...],
    *,
    principals: PrincipalRegistrySnapshot,
    creator_principal_id: str,
    purpose: ApprovalPurpose = "ordinary-artifact",
) -> tuple[VerifiedApproval, ...]:
    """Verify voluntary approvals against active, non-daemon principal keys."""

    try:
        principals.require_active(creator_principal_id)
    except PrincipalIntegrityError as exc:
        raise ApprovalIntegrityError(str(exc)) from exc

    ordered = tuple(
        sorted(
            submissions,
            key=lambda item: (
                item.attestation.signer_id.encode("utf-8"),
                item.attestation.payload_digest,
            ),
        )
    )
    if submissions != ordered:
        raise ApprovalIntegrityError("approval submissions must be canonically sorted")
    signer_ids = [submission.attestation.signer_id for submission in submissions]
    if len(signer_ids) != len(set(signer_ids)):
        raise ApprovalIntegrityError("a signer may submit only one approval per candidate")
    verified = tuple(
        verify_approval(
            submission,
            candidate=candidate.candidate,
            principals=principals,
            purpose=purpose,
        )
        for submission in submissions
    )
    creator_present = any(item.signer_id == creator_principal_id for item in verified)
    independent_required = bool(candidate.approval_requirements)
    if purpose == "ordinary-artifact" and independent_required and creator_present:
        raise ApprovalIntegrityError(
            "cruxible.approval.creator_forbidden: independent_approval_required mode needs "
            "an active ordinary approver other than the candidate creator, whose "
            "approval activates it"
        )
    if not approval_requirements_satisfied(
        candidate,
        verified,
        principals=principals,
        creator_principal_id=creator_principal_id,
    ):
        raise ApprovalIntegrityError(
            "cruxible.approval.requirement_unsatisfied: independent_approval_required mode "
            "needs one active ordinary approver other than the candidate creator"
        )

    return verified


def approval_requirements_satisfied(
    candidate: CandidateRecord,
    approvals: tuple[VerifiedApproval, ...] | list[VerifiedApproval],
    *,
    principals: PrincipalRegistrySnapshot,
    creator_principal_id: str,
) -> bool:
    """Evaluate the one closed approval profile without role inference."""

    if not candidate.approval_requirements:
        return True
    eligible = {
        approval.signer_id
        for approval in approvals
        if approval.signer_id != creator_principal_id
        and principals.require_active(approval.signer_id).kind == "ordinary"
    }
    return len(eligible) >= candidate.approval_requirements[0].minimum_distinct_signers


__all__ = [
    "AnyApprovalAttestation",
    "ApprovalAttestation",
    "ApprovalAttestationV2",
    "ApprovalStatement",
    "ApprovalSubmission",
    "ApprovalPurpose",
    "VerifiedApproval",
    "approval_digest",
    "approval_statement_bytes",
    "approval_requirements_satisfied",
    "parse_approval_attestation",
    "verify_approval",
    "verify_candidate_approvals",
    "webauthn_approval_challenge",
]
