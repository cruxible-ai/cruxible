"""Frozen semantic-candidate preimage and immutable PB-C candidate records."""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from typing import Annotated, Literal, cast

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from cruxible_client.contracts.canonical import (
    AcceptanceLawDigest,
    ArtifactDigest,
    CandidateDigest,
    DependencyEdgeRoot,
    GenerationRoot,
    SemanticDiffDigest,
    SemanticMerkleRoot,
    SemanticRoot,
    Sha256Value,
    _register_value_encoder,
    canonical_bytes,
    canonical_list_digest,
    model_canonical_bytes,
    normalize_canonical,
    normalize_manifest_paths,
    typed_digest,
)
from cruxible_client.contracts.content_memo import ValueMemo, request_derive, seal, sealed_memo
from cruxible_client.contracts.diagnostics import CompilerDiagnostic
from cruxible_client.contracts.governance import (
    ActivationPolicy,
    ApprovalRequirement,
    PermissionTier,
    governance_identifier,
    validate_approval_requirements,
)


class _StrictCandidateModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def canonical_candidate_timestamp(value: datetime) -> str:
    """Render the frozen six-fraction UTC timestamp spelling used by C_s."""

    if value.tzinfo is None:
        raise ValueError("candidate timestamp must be timezone-aware")
    normalized = value.astimezone(timezone.utc)
    return normalized.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def validate_candidate_timestamp(value: str) -> str:
    """Refuse timestamp spellings outside the frozen candidate wire format."""

    try:
        parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)
    except ValueError as exc:
        raise ValueError(
            "candidate timestamp must use UTC with exactly six fractional digits and Z"
        ) from exc
    if canonical_candidate_timestamp(parsed) != value:
        raise ValueError("candidate timestamp is not canonical")
    return value


def _validated_candidate_scope(value: tuple[str, ...]) -> tuple[str, ...]:
    if not value:
        raise ValueError("candidate scope must not be empty")
    normalized = tuple(normalize_manifest_paths(value))
    if value != normalized:
        raise ValueError("candidate scope must be normalized, sorted, and unique")
    return value


class SemanticCandidate(_StrictCandidateModel):
    """The complete locator-free object signed by reviewers, with a merkle manifest root.

    The validator asks for exactly this root type and nothing else parses: a
    `sha256:` digest of any kind is refused here, so the structure of a
    candidate's commitment can never be ambiguous.
    """

    tag: Literal["playbill-candidate-v2"] = "playbill-candidate-v2"
    parent_semantic_root: str
    candidate_manifest_root: str
    semantic_diff_digest: str
    scope: tuple[str, ...]
    timestamp: str

    @field_validator("parent_semantic_root")
    @classmethod
    def _parent_semantic_root(cls, value: str) -> str:
        SemanticRoot.from_tagged(value)
        return value

    @field_validator("candidate_manifest_root")
    @classmethod
    def _candidate_manifest_root(cls, value: str) -> str:
        SemanticMerkleRoot.from_tagged(value)
        return value

    @field_validator("semantic_diff_digest")
    @classmethod
    def _semantic_diff_digest(cls, value: str) -> str:
        SemanticDiffDigest.from_tagged(value)
        return value

    @field_validator("scope")
    @classmethod
    def _scope(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return _validated_candidate_scope(value)

    @field_validator("timestamp")
    @classmethod
    def _timestamp(cls, value: str) -> str:
        return validate_candidate_timestamp(value)


@sealed_memo
def candidate_digest(candidate: SemanticCandidate) -> CandidateDigest:
    """Hash exactly the five C_s fields under the candidate's own tag domain."""

    payload = candidate.model_dump(mode="json")
    domain = str(payload.pop("tag"))
    return typed_digest(CandidateDigest, domain, payload)


class DependencyProofReference(_StrictCandidateModel):
    """Exact artifact dependency edge read while evaluating one member."""

    tag: Literal["playbill-dependency-proof-ref-v1"] = "playbill-dependency-proof-ref-v1"
    source_path: str
    source_artifact_digest: str
    target_path: str
    target_artifact_digest: str
    pin_role: str

    @field_validator("source_path", "target_path")
    @classmethod
    def _path(cls, value: str) -> str:
        normalized = tuple(normalize_manifest_paths((value,)))
        if normalized != (value,):
            raise ValueError("dependency proof path must be canonical")
        return value

    @field_validator("source_artifact_digest", "target_artifact_digest")
    @classmethod
    def _artifact_digest(cls, value: str) -> str:
        ArtifactDigest.from_tagged(value)
        return value

    @field_validator("pin_role")
    @classmethod
    def _pin_role(cls, value: str) -> str:
        return governance_identifier(value, label="dependency proof pin role")


_PROOF_ENCODINGS: ValueMemo[bytes] = ValueMemo(capacity=4096)
_PROOF_FIELDS = tuple(DependencyProofReference.model_fields)


def _proof_canonical_bytes(model: BaseModel) -> bytes:
    reference = cast(DependencyProofReference, model)
    if type(reference) is not DependencyProofReference:
        return canonical_bytes(reference.model_dump(mode="json"))
    key = tuple(getattr(reference, field) for field in _PROOF_FIELDS)
    # model_copy can bypass validation. Retain only exact strings; unusual
    # copied values still take the ordinary encoder and all its refusals.
    if not all(type(value) is str for value in key) or sum(map(len, key)) > 8192:
        return canonical_bytes(reference.model_dump(mode="json"))
    return _PROOF_ENCODINGS.derive(key, lambda: canonical_bytes(reference.model_dump(mode="json")))


def _proof_wire_order(reference: DependencyProofReference) -> bytes:
    """Canonical wire bytes of ``reference`` as serialized inside candidate records.

    ``CandidateMemberLawEvidence`` and ``MemberLawEvaluation`` serialize nested
    ``DependencyProofReference`` values under the declared six-field base schema,
    dropping extra fields declared on Python subclasses. Proof-set sorting and
    cross-member deduplication use these exact wire bytes so in-memory validation
    agrees with JSON round-tripping while ``dependency_proof_order`` preserves full
    subclass dumps.
    """
    if type(reference) is DependencyProofReference:
        return dependency_proof_order(reference)
    return canonical_bytes({field: getattr(reference, field) for field in _PROOF_FIELDS})


_register_value_encoder(DependencyProofReference, _proof_canonical_bytes)


def _proof_fast_dedup_key(
    reference: DependencyProofReference,
) -> tuple[str, str, str, str, str, str] | None:
    """Fast-path deduplication key for exact ASCII ``DependencyProofReference`` records.

    Exact ASCII strings are already NFC and surrogate-free, so two validated
    ``DependencyProofReference`` records with exact ``str`` ASCII fields share
    canonical bytes if and only if their six scalar fields match. Returns
    ``None`` for any subclass, ``str`` subclass, extra-field, or non-ASCII
    record so the caller falls back to a single canonical-bytes domain across
    the complete proof set.
    """
    if type(reference) is DependencyProofReference and not getattr(reference, "model_extra", None):
        fields = (
            reference.tag,
            reference.source_path,
            reference.source_artifact_digest,
            reference.target_path,
            reference.target_artifact_digest,
            reference.pin_role,
        )
        if all(type(value) is str and value.isascii() for value in fields):
            return fields
    return None


@sealed_memo
def dependency_proof_order(reference: DependencyProofReference) -> bytes:
    """A proof reference's canonical bytes: the order proof sets are sorted and unique in.

    Every field joins the value key. Sorting, validation and nested record
    encoding share these same bytes, including after a detached model copy.
    """

    return _proof_canonical_bytes(reference)


def _sorted_unique_proofs(
    value: tuple[DependencyProofReference, ...], *, message: str
) -> tuple[DependencyProofReference, ...]:
    # Candidate/evidence/receipt wrappers validate the same exact proof set.
    # Retain only a successful check, keyed by every validated scalar field;
    # copies and reordered/changed proofs therefore never inherit a verdict.
    key = tuple(
        (
            item.tag,
            item.source_path,
            item.source_artifact_digest,
            item.target_path,
            item.target_artifact_digest,
            item.pin_role,
        )
        for item in value
    )

    def validate() -> bool:
        encoded = tuple(_proof_wire_order(item) for item in value)
        if encoded != tuple(sorted(set(encoded))):
            raise ValueError(message)
        return True

    try:
        hash(key)
    except TypeError:
        # model_copy can bypass field validation as well as proof ordering.
        # Re-enter the ordinary validators before comparing such copied values.
        for item in value:
            type(item).model_validate(item.model_dump(warnings=False))
        validate()
    else:
        request_derive(("client.sorted_unique_proofs", key), validate)
    return value


class LawEvaluationCoordinate(_StrictCandidateModel):
    """Path-free accepted coordinate at which a member law was evaluated."""

    tag: Literal["playbill-law-evaluation-coordinate-v1"] = "playbill-law-evaluation-coordinate-v1"
    git_oid: str
    semantic_root: str
    generation_root: str
    compiler_digest: str

    @field_validator("git_oid")
    @classmethod
    def _git_oid(cls, value: str) -> str:
        malformed = any(character not in "0123456789abcdef" for character in value)
        if len(value) not in {40, 64} or malformed:
            raise ValueError("law-evaluation Git OID is malformed")
        return value

    @field_validator("semantic_root")
    @classmethod
    def _semantic_root(cls, value: str) -> str:
        SemanticRoot.from_tagged(value)
        return value

    @field_validator("generation_root")
    @classmethod
    def _generation_root(cls, value: str) -> str:
        GenerationRoot.from_tagged(value)
        return value

    @field_validator("compiler_digest")
    @classmethod
    def _compiler_digest(cls, value: str) -> str:
        Sha256Value.from_tagged(value)
        return value


class MemberLawEvaluation(_StrictCandidateModel):
    """Structured output whose digest is recorded beside one changed member."""

    tag: Literal["playbill-member-law-evaluation-v2"] = "playbill-member-law-evaluation-v2"
    path: str
    law_identifier: str
    law_digest: str
    evaluation_time: str
    evaluation_coordinate: LawEvaluationCoordinate
    dependency_proof_refs: tuple[DependencyProofReference, ...] = ()
    policy_digests: tuple[str, ...] = ()
    query_receipt_digests: tuple[str, ...] = ()
    result: dict[str, object]
    diagnostics: tuple[CompilerDiagnostic, ...] = ()

    @field_validator("path")
    @classmethod
    def _path(cls, value: str) -> str:
        if tuple(normalize_manifest_paths((value,))) != (value,):
            raise ValueError("member law-evidence path must be canonical")
        return value

    @field_validator("law_identifier")
    @classmethod
    def _law_identifier(cls, value: str) -> str:
        return governance_identifier(value, label="member law-evidence identifier")

    @field_validator("law_digest")
    @classmethod
    def _law_digest(cls, value: str) -> str:
        AcceptanceLawDigest.from_tagged(value)
        return value

    @field_validator("evaluation_time")
    @classmethod
    def _evaluation_time(cls, value: str) -> str:
        return validate_candidate_timestamp(value)

    @field_validator("dependency_proof_refs")
    @classmethod
    def _proofs(
        cls, value: tuple[DependencyProofReference, ...]
    ) -> tuple[DependencyProofReference, ...]:
        return _sorted_unique_proofs(
            value, message="dependency proof refs must be canonically sorted and unique"
        )

    @field_validator("policy_digests", "query_receipt_digests")
    @classmethod
    def _digests(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if value != tuple(sorted(set(value))):
            raise ValueError("law-evidence digests must be sorted and unique")
        for item in value:
            Sha256Value.from_tagged(item)
        return value

    @field_validator("result")
    @classmethod
    def _result(cls, value: dict[str, object]) -> dict[str, object]:
        normalized = normalize_canonical(value)
        if not isinstance(normalized, dict):  # pragma: no cover - field type proves this
            raise ValueError("member law result must be a canonical object")
        return {str(key): item for key, item in normalized.items()}

    @model_validator(mode="after")
    def _sealed(self) -> "MemberLawEvaluation":
        # A validated member entry is final, so it is sealed at once (see
        # ``content_memo``): one parse of a candidate or receipt checks its law
        # evidence digest, the closure digest, the receipt digest and the
        # canonical form, and each reads this entry's one remembered encoding.
        # Copies (``model_copy``, ``deepcopy``) are never sealed.
        seal(self)
        return self


class MemberLawEvaluationV3(_StrictCandidateModel):
    """Structured output whose digest is recorded beside one changed member.

    Proof references live once on ``CandidateMemberLawEvidence`` (deduplicated
    across the change set under ``playbill-closure-proof-v4``) rather than
    repeated inside each member's law evaluation.
    """

    tag: Literal["playbill-member-law-evaluation-v3"] = "playbill-member-law-evaluation-v3"
    path: str
    law_identifier: str
    law_digest: str
    evaluation_time: str
    evaluation_coordinate: LawEvaluationCoordinate
    policy_digests: tuple[str, ...] = ()
    query_receipt_digests: tuple[str, ...] = ()
    result: dict[str, object]
    diagnostics: tuple[CompilerDiagnostic, ...] = ()

    @field_validator("path")
    @classmethod
    def _path(cls, value: str) -> str:
        if tuple(normalize_manifest_paths((value,))) != (value,):
            raise ValueError("member law-evidence path must be canonical")
        return value

    @field_validator("law_identifier")
    @classmethod
    def _law_identifier(cls, value: str) -> str:
        return governance_identifier(value, label="member law-evidence identifier")

    @field_validator("law_digest")
    @classmethod
    def _law_digest(cls, value: str) -> str:
        AcceptanceLawDigest.from_tagged(value)
        return value

    @field_validator("evaluation_time")
    @classmethod
    def _evaluation_time(cls, value: str) -> str:
        return validate_candidate_timestamp(value)

    @field_validator("policy_digests", "query_receipt_digests")
    @classmethod
    def _digests(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if value != tuple(sorted(set(value))):
            raise ValueError("law-evidence digests must be sorted and unique")
        for item in value:
            Sha256Value.from_tagged(item)
        return value

    @field_validator("result")
    @classmethod
    def _result(cls, value: dict[str, object]) -> dict[str, object]:
        normalized = normalize_canonical(value)
        if not isinstance(normalized, dict):  # pragma: no cover - field type proves this
            raise ValueError("member law result must be a canonical object")
        return {str(key): item for key, item in normalized.items()}

    @model_validator(mode="after")
    def _sealed(self) -> "MemberLawEvaluationV3":
        seal(self)
        return self


MemberLawEvaluationRecord = Annotated[
    MemberLawEvaluation | MemberLawEvaluationV3,
    Field(discriminator="tag"),
]


@sealed_memo
def member_law_evidence_digest(evidence: MemberLawEvaluation | MemberLawEvaluationV3) -> str:
    # The record's frozen tag is exactly this digest's domain. Its ordinary
    # canonical bytes are therefore the complete hash preimage; rendering and
    # digesting a sealed entry can share that one encoding, including proofs.
    if evidence.tag in {
        "playbill-member-law-evaluation-v2",
        "playbill-member-law-evaluation-v3",
    }:
        return Sha256Value(hashlib.sha256(model_canonical_bytes(evidence)).hexdigest()).tagged
    payload = evidence.model_dump(mode="json")
    payload.pop("tag")
    domain = (
        "playbill-member-law-evaluation-v3"
        if isinstance(evidence, MemberLawEvaluationV3)
        else "playbill-member-law-evaluation-v2"
    )
    return typed_digest(
        Sha256Value,
        domain,
        payload,
    ).tagged


class CandidateMemberLawEvidence(_StrictCandidateModel):
    tag: Literal["playbill-candidate-member-law-evidence-v2"] = (
        "playbill-candidate-member-law-evidence-v2"
    )
    path: str
    artifact_kind: str
    disposition: Literal["create", "replace", "retire", "delete"]
    predecessor_artifact_digest: str | None
    candidate_artifact_digest: str | None
    law_identifier: str
    law_digest: str
    law_evidence_digest: str
    closure_role: Literal["authored", "generated_successor", "invalidation"]
    dependency_proof_refs: tuple[DependencyProofReference, ...] = ()

    @field_validator("path")
    @classmethod
    def _path(cls, value: str) -> str:
        if tuple(normalize_manifest_paths((value,))) != (value,):
            raise ValueError("candidate member path must be canonical")
        return value

    @field_validator("artifact_kind", "law_identifier")
    @classmethod
    def _identifier(cls, value: str, info: object) -> str:
        return governance_identifier(value, label=str(getattr(info, "field_name", "identifier")))

    @field_validator("predecessor_artifact_digest", "candidate_artifact_digest")
    @classmethod
    def _artifact_digest(cls, value: str | None) -> str | None:
        if value is not None:
            ArtifactDigest.from_tagged(value)
        return value

    @field_validator("law_digest")
    @classmethod
    def _law_digest(cls, value: str) -> str:
        AcceptanceLawDigest.from_tagged(value)
        return value

    @field_validator("law_evidence_digest")
    @classmethod
    def _law_evidence_digest(cls, value: str) -> str:
        Sha256Value.from_tagged(value)
        return value

    @field_validator("dependency_proof_refs")
    @classmethod
    def _proofs(
        cls, value: tuple[DependencyProofReference, ...]
    ) -> tuple[DependencyProofReference, ...]:
        return _sorted_unique_proofs(
            value, message="member dependency proofs must be sorted and unique"
        )

    @model_validator(mode="after")
    def _digest_shape(self) -> "CandidateMemberLawEvidence":
        if self.disposition == "create":
            valid = (
                self.predecessor_artifact_digest is None
                and self.candidate_artifact_digest is not None
            )
        elif self.disposition == "delete":
            valid = (
                self.predecessor_artifact_digest is not None
                and self.candidate_artifact_digest is None
            )
        else:
            valid = (
                self.predecessor_artifact_digest is not None
                and self.candidate_artifact_digest is not None
            )
        if not valid:
            raise ValueError("candidate member disposition and before/after digests disagree")
        return self

    @model_validator(mode="after")
    def _sealed(self) -> "CandidateMemberLawEvidence":
        seal(self)  # final once validated, as MemberLawEvaluation._sealed
        return self


def _validated_closure_proof_paths(value: tuple[str, ...]) -> tuple[str, ...]:
    if not value or tuple(normalize_manifest_paths(value)) != value:
        raise ValueError("closure proof paths must be nonempty, sorted, and unique")
    return value


class ClosureProof(_StrictCandidateModel):
    """Incrementally maintainable closure proof over the candidate edge root.

    ``playbill-closure-proof-v3`` (``dependency-closure-v3``) is the frozen
    historical format where each member carried all incident edges and repeated
    them inside ``MemberLawEvaluation`` (v2). ``playbill-closure-proof-v4``
    (``dependency-closure-v4``) keeps the exact same edge-root commitment and
    union of dependency edges while assigning each scoped edge once (to its
    ``source_path`` when in scope, otherwise its ``target_path``) on
    ``members`` alone.
    """

    tag: Literal["playbill-closure-proof-v3", "playbill-closure-proof-v4"] = (
        "playbill-closure-proof-v4"
    )
    strategy: Literal["dependency-closure-v3", "dependency-closure-v4"] = "dependency-closure-v4"
    paths: tuple[str, ...]
    dependency_edge_root: str
    member_evidence_digest: str

    @field_validator("paths")
    @classmethod
    def _paths(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return _validated_closure_proof_paths(value)

    @field_validator("dependency_edge_root")
    @classmethod
    def _edge_root(cls, value: str) -> str:
        DependencyEdgeRoot.from_tagged(value)
        return value

    @field_validator("member_evidence_digest")
    @classmethod
    def _digest(cls, value: str) -> str:
        Sha256Value.from_tagged(value)
        return value

    @model_validator(mode="after")
    def _tag_strategy_lockstep(self) -> "ClosureProof":
        expected = (
            "dependency-closure-v3"
            if self.tag == "playbill-closure-proof-v3"
            else "dependency-closure-v4"
        )
        if self.strategy != expected:
            raise ValueError("closure proof tag and strategy disagree")
        return self


def candidate_member_evidence_digest(
    members: tuple[CandidateMemberLawEvidence, ...],
) -> str:
    """Hash the ordered member evidence under its own unchanged frozen domain.

    The preimage is composed from each member's own canonical bytes, which a
    sealed member keeps: re-verifying a candidate built from sealed members
    re-encodes none of them.
    """

    return Sha256Value(
        canonical_list_digest(
            "playbill-candidate-member-evidence-v2",
            "members",
            [model_canonical_bytes(item) for item in members],
        )
    ).tagged


def _verify_multi_member_binding(
    *,
    candidate_tag: Literal["playbill-validated-candidate-v3", "playbill-validated-candidate-v4"],
    candidate: SemanticCandidate,
    candidate_digest_value: str,
    closure_proof: ClosureProof,
    members: tuple[CandidateMemberLawEvidence, ...],
    law_evidence: tuple[MemberLawEvaluationRecord, ...],
    law_digests: dict[str, str],
    label: str,
) -> None:
    """Check the closed candidate/member/law correspondence of one candidate record."""

    if candidate_digest(candidate).tagged != candidate_digest_value:
        raise ValueError(f"{label} candidate digest does not reproduce")
    paths = tuple(member.path for member in members)
    if paths != candidate.scope or closure_proof.paths != candidate.scope:
        raise ValueError(f"{label} member/closure paths differ from C_s.scope")
    if tuple(item.path for item in law_evidence) != paths:
        raise ValueError(f"{label} structured law evidence differs from member paths")
    if {item.law_identifier for item in members} != set(law_digests):
        raise ValueError(f"{label} members and law mapping differ")
    if candidate_tag == "playbill-validated-candidate-v3":
        if closure_proof.tag != "playbill-closure-proof-v3":
            raise ValueError(f"{label} closure proof version disagrees with candidate version")
        for member, evidence in zip(members, law_evidence, strict=True):
            if (
                not isinstance(evidence, MemberLawEvaluation)
                or member.law_identifier != evidence.law_identifier
                or member.law_digest != evidence.law_digest
                or law_digests[member.law_identifier] != member.law_digest
                or member.dependency_proof_refs != evidence.dependency_proof_refs
                or member.law_evidence_digest != member_law_evidence_digest(evidence)
            ):
                raise ValueError(f"{label} member does not reproduce its structured law evidence")
    else:
        if closure_proof.tag != "playbill-closure-proof-v4":
            raise ValueError(f"{label} closure proof version disagrees with candidate version")
        scope_set = set(paths)
        all_proofs: list[DependencyProofReference] = []
        for member, evidence in zip(members, law_evidence, strict=True):
            if (
                not isinstance(evidence, MemberLawEvaluationV3)
                or member.law_identifier != evidence.law_identifier
                or member.law_digest != evidence.law_digest
                or law_digests[member.law_identifier] != member.law_digest
                or member.law_evidence_digest != member_law_evidence_digest(evidence)
            ):
                raise ValueError(f"{label} member does not reproduce its structured law evidence")
            for ref in member.dependency_proof_refs:
                owner = ref.source_path if ref.source_path in scope_set else ref.target_path
                if owner != member.path:
                    raise ValueError(
                        f"{label} member dependency proof ref is not owned by {member.path}"
                    )
                all_proofs.append(ref)
        seen_fast: set[tuple[str, str, str, str, str, str]] = set()
        needs_canonical_fallback = False
        for ref in all_proofs:
            fast_key = _proof_fast_dedup_key(ref)
            if fast_key is None:
                needs_canonical_fallback = True
                break
            if fast_key in seen_fast:
                raise ValueError(f"{label} duplicate dependency proof reference across members")
            seen_fast.add(fast_key)
        if needs_canonical_fallback:
            seen_bytes: set[bytes] = set()
            for ref in all_proofs:
                raw_key = _proof_wire_order(ref)
                if raw_key in seen_bytes:
                    raise ValueError(f"{label} duplicate dependency proof reference across members")
                seen_bytes.add(raw_key)
    if candidate_member_evidence_digest(members) != closure_proof.member_evidence_digest:
        raise ValueError(f"{label} closure member-evidence digest does not reproduce")


def _validated_multi_member_approval_requirements(
    value: tuple[ApprovalRequirement, ...],
    *,
    label: str,
) -> tuple[ApprovalRequirement, ...]:
    return validate_approval_requirements(value, label=label)


def _validated_multi_member_law_digests(
    value: dict[str, str],
    *,
    label: str,
) -> dict[str, str]:
    if not value or list(value) != sorted(value, key=lambda item: item.encode("utf-8")):
        raise ValueError(f"{label} acceptance-law mapping must be nonempty and sorted")
    for identifier, digest in value.items():
        governance_identifier(identifier, label=f"{label} acceptance-law identifier")
        AcceptanceLawDigest.from_tagged(digest)
    return value


class CandidateRecord(_StrictCandidateModel):
    """Validated semantic candidate with its closure proof and member law evidence.

    Accepts both the frozen ``playbill-validated-candidate-v3`` format (for
    verifying and replaying historical v3 change sets) and
    ``playbill-validated-candidate-v4`` (produced for new proposals, with
    deduplicated member proof refs and proof-free ``MemberLawEvaluationV3``).
    """

    tag: Literal["playbill-validated-candidate-v3", "playbill-validated-candidate-v4"] = (
        "playbill-validated-candidate-v4"
    )
    candidate: SemanticCandidate
    candidate_digest: str
    required_tier: PermissionTier
    approval_requirements: tuple[ApprovalRequirement, ...]
    activation_policy: ActivationPolicy
    closure_proof: ClosureProof
    members: tuple[CandidateMemberLawEvidence, ...]
    law_evidence: tuple[MemberLawEvaluationRecord, ...]
    law_digests: dict[str, str]
    compiler_digest: str

    @field_validator("candidate_digest")
    @classmethod
    def _candidate_digest(cls, value: str) -> str:
        CandidateDigest.from_tagged(value)
        return value

    @field_validator("approval_requirements")
    @classmethod
    def _approval_requirements(
        cls, value: tuple[ApprovalRequirement, ...]
    ) -> tuple[ApprovalRequirement, ...]:
        return _validated_multi_member_approval_requirements(value, label="candidate")

    @field_validator("law_digests")
    @classmethod
    def _law_digests(cls, value: dict[str, str]) -> dict[str, str]:
        return _validated_multi_member_law_digests(value, label="candidate")

    @field_validator("compiler_digest")
    @classmethod
    def _compiler_digest(cls, value: str) -> str:
        Sha256Value.from_tagged(value)
        return value

    @model_validator(mode="after")
    def _complete_binding(self) -> "CandidateRecord":
        label = "v3" if self.tag == "playbill-validated-candidate-v3" else "v4"
        _verify_multi_member_binding(
            candidate_tag=self.tag,
            candidate=self.candidate,
            candidate_digest_value=self.candidate_digest,
            closure_proof=self.closure_proof,
            members=self.members,
            law_evidence=self.law_evidence,
            law_digests=self.law_digests,
            label=label,
        )
        return self


def render_candidate_record(record: CandidateRecord) -> bytes:
    return model_canonical_bytes(record) + b"\n"


__all__ = [
    "CandidateMemberLawEvidence",
    "CandidateRecord",
    "ClosureProof",
    "DependencyProofReference",
    "LawEvaluationCoordinate",
    "MemberLawEvaluation",
    "MemberLawEvaluationRecord",
    "MemberLawEvaluationV3",
    "SemanticCandidate",
    "candidate_digest",
    "candidate_member_evidence_digest",
    "canonical_candidate_timestamp",
    "dependency_proof_order",
    "render_candidate_record",
    "member_law_evidence_digest",
    "validate_candidate_timestamp",
]
