"""Governed incremental evidence attachments for existing live Claims.

A ``ClaimEvidenceAttachment`` (``claim-evidence/<2hex>/CEV-<32hex>.json``)
records newly attached distinct citations (and their backing Captures, source
mappings, and provenance pins) for an existing live Claim without rewriting
``claims/<2hex>/CLM-<32hex>.json`` or copying all prior citations forward.

Attachments are immutable once accepted and transition only from ``live`` to
``retired`` (for example, when ``rebind`` explicitly drops an attached citation).
They carry no closure pin to their target Claim, Subject, or ClaimType so
revising those artifacts never incurs O(attachments) closure work.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, ValidationError, field_validator, model_validator

from cruxible_client.contracts.artifacts import (
    ArtifactIdentity,
    ArtifactLifecycle,
    ArtifactPin,
)
from cruxible_client.contracts.canonical import (
    AcceptanceLawDigest,
    ArtifactDigest,
    Sha256Value,
    canonical_bytes,
    typed_digest,
)
from cruxible_client.contracts.capture_erasure import RecordedCaptureErasure
from cruxible_client.contracts.captures import (
    AcceptedCaptureContract,
    CaptureObjectStoreProtocol,
    CaptureProductionUnproven,
    LazyKeyedOverlay,
    LedgerMaterialResolverProtocol,
    ProducerReceiptResolverProtocol,
    ProducerVersions,
    capture_contract_digest,
    capture_contract_is_self_asserted,
    producer_version_admitted,
    verify_capture,
)
from cruxible_client.contracts.claim_types import (
    AcceptedClaimType,
    claim_type_digest,
    claim_type_path,
    effective_revision_evidence,
    parse_claim_type,
)
from cruxible_client.contracts.claim_verdicts import (
    CaptureVerdictEvidence,
    claim_adjudication_rule,
    evaluate_claim_verdict,
)
from cruxible_client.contracts.claims import (
    AcceptedClaim,
    ClaimBacking,
    ClaimCitation,
    ClaimFormatError,
    NoneClaimObject,
    SubjectClaimObject,
    _citation_origin_refusal,
    _governed_erasures,
    _named_capture_contract,
    _pin_key,
    _ProviderHeadDigests,
    _request_verdict_capture,
    _required_pin,
    _stored_capture_envelope,
    capture_citation_eligible,
    claim_artifact_digest,
    claim_citation_id,
    claim_path,
    claim_replaces_attachments,
    claim_statement_address,
    evaluate_capture_evidence_admissions,
    parse_claim,
    projection_window_cited,
)
from cruxible_client.contracts.content_memo import ParseMemo, seal, sealed_memo
from cruxible_client.contracts.diagnostics import CompilerDiagnostic
from cruxible_client.contracts.errors import CruxibleError, FormatError
from cruxible_client.contracts.governance import ActivationPolicy, PermissionTier
from cruxible_client.contracts.providers import ProviderAny, provider_digest
from cruxible_client.contracts.semantic import SemanticAddress
from cruxible_client.contracts.source_references import EvidenceCommitment
from cruxible_client.contracts.subjects import AcceptedSubject

CLAIM_EVIDENCE_PREFIX = "claim-evidence/"
CLAIM_EVIDENCE_ID_PATTERN = r"^CEV-[0-9a-f]{32}$"
CLAIM_EVIDENCE_ID_RE = re.compile(CLAIM_EVIDENCE_ID_PATTERN)
CLAIM_EVIDENCE_PATH_RE = re.compile(r"^claim-evidence/[0-9a-f]{2}/CEV-[0-9a-f]{32}\.json$")
_CLAIM_ID_RE = re.compile(r"^CLM-[0-9a-f]{32}$")

CLAIM_EVIDENCE_PROVENANCE_ROLES: frozenset[str] = frozenset(
    {"capture-contract", "provider", "procedure", "line"}
)


class _StrictAttachmentModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def claim_evidence_id(
    claim_identity: ArtifactIdentity,
    *,
    claim_artifact_digest: str,
    claim_statement_digest: str,
    citations: tuple[ClaimCitation, ...],
) -> str:
    """Derive the deterministic identity for one evidence attachment."""

    if claim_identity.kind != "Claim" or not _CLAIM_ID_RE.fullmatch(claim_identity.name):
        raise ValueError("claim evidence identity requires a Claim identity")
    ArtifactDigest.from_tagged(claim_artifact_digest)
    Sha256Value.from_tagged(claim_statement_digest)
    if not citations:
        raise ValueError("claim evidence attachment requires at least one citation")
    citation_ids = sorted(
        {item.citation_id for item in citations}, key=lambda item: item.encode("ascii")
    )
    digest = typed_digest(
        Sha256Value,
        "cruxible-claim-evidence-id-v1",
        {
            "claim": claim_identity.model_dump(mode="json"),
            "claim_artifact_digest": claim_artifact_digest,
            "claim_statement_digest": claim_statement_digest,
            "citation_ids": citation_ids,
        },
    )
    return f"CEV-{digest.value[:32]}"


def claim_evidence_path(evidence_id: str) -> str:
    """Return the canonical sharded ledger path for one ClaimEvidenceAttachment."""

    if not CLAIM_EVIDENCE_ID_RE.fullmatch(evidence_id):
        raise ValueError("claim evidence ID must be CEV-<32 lowercase hex>")
    return f"claim-evidence/{evidence_id[4:6]}/{evidence_id}.json"


class ClaimEvidenceAttachment(_StrictAttachmentModel):
    """Governed incremental evidence attachment bound to an accepted live Claim."""

    artifact_format: Literal["cruxible-claim-evidence-v1"] = "cruxible-claim-evidence-v1"
    identity: ArtifactIdentity
    claim: ArtifactIdentity
    claim_artifact_digest: str
    claim_statement_digest: str
    backing: ClaimBacking
    pins: tuple[ArtifactPin, ...] = ()
    lifecycle: ArtifactLifecycle = ArtifactLifecycle()

    @field_validator("identity")
    @classmethod
    def _identity(cls, value: ArtifactIdentity) -> ArtifactIdentity:
        if value.kind != "ClaimEvidence" or not CLAIM_EVIDENCE_ID_RE.fullmatch(value.name):
            raise ValueError("ClaimEvidenceAttachment identity must be ClaimEvidence:CEV-<32hex>")
        return value

    @field_validator("claim")
    @classmethod
    def _claim(cls, value: ArtifactIdentity) -> ArtifactIdentity:
        if value.kind != "Claim" or not _CLAIM_ID_RE.fullmatch(value.name):
            raise ValueError("ClaimEvidenceAttachment claim must be Claim:CLM-<32hex>")
        return value

    @field_validator("claim_artifact_digest")
    @classmethod
    def _claim_artifact_digest(cls, value: str) -> str:
        ArtifactDigest.from_tagged(value)
        return value

    @field_validator("claim_statement_digest")
    @classmethod
    def _claim_statement_digest(cls, value: str) -> str:
        Sha256Value.from_tagged(value)
        return value

    @field_validator("pins")
    @classmethod
    def _pins(cls, value: tuple[ArtifactPin, ...]) -> tuple[ArtifactPin, ...]:
        keys = tuple(_pin_key(pin) for pin in value)
        if keys != tuple(sorted(set(keys))):
            raise ValueError("ClaimEvidenceAttachment pins must be canonically sorted and unique")
        for pin in value:
            if pin.role not in CLAIM_EVIDENCE_PROVENANCE_ROLES:
                raise ValueError(
                    f"ClaimEvidenceAttachment pin role {pin.role!r} is not a permitted "
                    "provenance pin role"
                )
        return value

    @model_validator(mode="after")
    def _shape(self) -> "ClaimEvidenceAttachment":
        backing = self.backing
        if not backing.citations or not backing.capture_digests:
            raise ValueError("ClaimEvidenceAttachment requires non-empty citations and captures")
        if (
            backing.attestation_digests
            or backing.input_claim_digests
            or backing.reducer_digest is not None
            or backing.procedure_evidence is not None
        ):
            raise ValueError(
                "ClaimEvidenceAttachment carries direct Capture citations only, "
                "never attestations or derivations"
            )
        cited_captures = {item.capture_digest for item in backing.citations}
        if cited_captures != set(backing.capture_digests):
            raise ValueError(
                "ClaimEvidenceAttachment capture_digests must match its citations exactly"
            )
        for citation in backing.citations:
            expected_id = claim_citation_id(
                self.claim,
                capture_digest=citation.capture_digest,
                role=citation.role,
                origin=citation.origin,
            ).tagged
            if citation.citation_id != expected_id:
                raise ValueError("ClaimEvidenceAttachment citation_id does not reproduce")
        expected_identity = claim_evidence_id(
            self.claim,
            claim_artifact_digest=self.claim_artifact_digest,
            claim_statement_digest=self.claim_statement_digest,
            citations=backing.citations,
        )
        if self.identity.name != expected_identity:
            raise ValueError("ClaimEvidenceAttachment identity does not reproduce")
        return self


@sealed_memo
def claim_evidence_digest(attachment: ClaimEvidenceAttachment) -> ArtifactDigest:
    """Return the exact content-addressed digest of one ClaimEvidenceAttachment."""

    payload = attachment.model_dump(mode="json")
    payload.pop("artifact_format")
    return typed_digest(ArtifactDigest, "cruxible-claim-evidence-v1", payload)


def render_claim_evidence(attachment: ClaimEvidenceAttachment) -> bytes:
    """Render one ClaimEvidenceAttachment as exact canonical JSON bytes."""

    return canonical_bytes(attachment.model_dump(mode="json")) + b"\n"


_CLAIM_EVIDENCE_PARSES: ParseMemo[ClaimEvidenceAttachment] = ParseMemo(
    capacity=4096, max_bytes=32 * 1024 * 1024, max_entry_bytes=2 * 1024 * 1024
)


def parse_claim_evidence(content: bytes, *, path: str) -> ClaimEvidenceAttachment:
    """Parse one ClaimEvidenceAttachment and enforce canonical bytes and path match."""

    return _CLAIM_EVIDENCE_PARSES.parse(
        content,
        path,
        None,
        lambda: _parse_claim_evidence(content, path=path),
    )


def _parse_claim_evidence(content: bytes, *, path: str) -> ClaimEvidenceAttachment:
    try:
        attachment = ClaimEvidenceAttachment.model_validate_json(content)
    except (ValidationError, ValueError) as exc:
        raise ClaimFormatError(f"claim-evidence artifact is invalid: {path}") from exc
    if render_claim_evidence(attachment) != content:
        raise ClaimFormatError(f"claim-evidence artifact is not canonical: {path}")
    if claim_evidence_path(attachment.identity.name) != path:
        raise ClaimFormatError(f"claim-evidence path does not match identity: {path}")
    seal(attachment)
    return attachment


class ClaimEvidenceLawEvidence(_StrictAttachmentModel):
    """Structured acceptance-law output recorded beside one ClaimEvidenceAttachment."""

    tag: Literal["cruxible-claim-evidence-law-evidence-v1"] = (
        "cruxible-claim-evidence-law-evidence-v1"
    )
    claim_evidence_identity: str
    claim_evidence_digest: str
    claim_identity: str
    claim_artifact_digest: str
    claim_statement_digest: str
    lifecycle: Literal["live", "retired"]
    law_digest: str
    evaluation_time: datetime
    verdict_captures: tuple[CaptureVerdictEvidence, ...] = ()
    attachment_supports: bool = False

    @field_validator("claim_evidence_digest", "claim_artifact_digest")
    @classmethod
    def _artifact_digest(cls, value: str) -> str:
        ArtifactDigest.from_tagged(value)
        return value

    @field_validator("claim_statement_digest")
    @classmethod
    def _statement_digest(cls, value: str) -> str:
        Sha256Value.from_tagged(value)
        return value

    @field_validator("law_digest")
    @classmethod
    def _law_digest(cls, value: str) -> str:
        AcceptanceLawDigest.from_tagged(value)
        return value

    @field_validator("evaluation_time")
    @classmethod
    def _evaluation_time(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("claim-evidence law evaluation_time must be timezone-aware")
        return value.astimezone(timezone.utc)


def parse_claim_evidence_law_evidence(payload: Mapping[str, object]) -> ClaimEvidenceLawEvidence:
    """Parse structured law evidence from a change-set member evaluation."""

    return ClaimEvidenceLawEvidence.model_validate(payload)


@dataclass(frozen=True)
class AcceptedClaimEvidence:
    """One accepted ClaimEvidenceAttachment version and its digest."""

    path: str
    attachment: ClaimEvidenceAttachment
    artifact_digest: str


@dataclass(frozen=True)
class ClaimEvidenceLawResult:
    """Outcome of evaluating one ClaimEvidenceAttachment."""

    verdict: Literal["accepted", "refused"]
    diagnostics: tuple[CompilerDiagnostic, ...] = ()
    artifact_digest: str | None = None
    statement_digest: str | None = None
    required_tier: PermissionTier | None = None
    activation_policy: ActivationPolicy = "drain"
    law_evidence: ClaimEvidenceLawEvidence | None = None


def _diagnostic(code: str, message: str, *, path: str) -> ClaimEvidenceLawResult:
    return ClaimEvidenceLawResult(
        verdict="refused",
        diagnostics=(
            CompilerDiagnostic(
                code=code,
                severity="error",
                message=message,
                subject=SemanticAddress.whole_artifact(path),
            ),
        ),
    )


def evaluate_claim_evidence_law(
    attachment: ClaimEvidenceAttachment,
    *,
    path: str,
    target_claim: AcceptedClaim | None,
    predecessor: AcceptedClaimEvidence | None,
    subjects: Mapping[str, AcceptedSubject],
    claim_types: Mapping[str, AcceptedClaimType],
    capture_contracts: Mapping[str, AcceptedCaptureContract],
    capture_store: CaptureObjectStoreProtocol,
    providers: Mapping[str, ProviderAny] | None = None,
    ledger_resolver: LedgerMaterialResolverProtocol | None = None,
    producer_artifact_digests: Mapping[str, str] | ProducerVersions | None = None,
    producer_receipt_resolver: ProducerReceiptResolverProtocol | None = None,
    law_digest: str,
    evaluation_time: datetime | None = None,
    historical_capture_contract: Callable[[str], AcceptedCaptureContract | None] | None = None,
    require_new_citation_proof: bool = False,
    erasure_records: Callable[[tuple[str, ...]], Mapping[str, RecordedCaptureErasure]]
    | None = None,
    erasure_contract: Any = None,
    surviving_citations: Callable[[], tuple[tuple[ClaimCitation, ...], tuple[ClaimCitation, ...]]]
    | None = None,
    claim_replacing: bool = False,
) -> ClaimEvidenceLawResult:
    """Judge one ClaimEvidenceAttachment under ``cruxible.claim-evidence.v1``."""

    if claim_evidence_path(attachment.identity.name) != path:
        return _diagnostic(
            "cruxible.claim_evidence.path_mismatch",
            "ClaimEvidenceAttachment path does not match its identity.",
            path=path,
        )
    digest = claim_evidence_digest(attachment)
    evaluated_at = (
        datetime(2026, 1, 1, tzinfo=timezone.utc)
        if evaluation_time is None
        else evaluation_time.astimezone(timezone.utc)
    )

    if target_claim is None:
        return _diagnostic(
            "cruxible.claim_evidence.claim_missing",
            "ClaimEvidenceAttachment names no accepted Claim.",
            path=path,
        )
    if target_claim.claim.identity != attachment.claim:
        return _diagnostic(
            "cruxible.claim_evidence.claim_mismatch",
            "ClaimEvidenceAttachment claim identity differs from target Claim.",
            path=path,
        )
    claim_type_entry = claim_types.get(target_claim.claim.statement.claim_type.qualified)
    if claim_type_entry is None:
        return _diagnostic(
            "cruxible.claim_evidence.claim_type_missing",
            "Target Claim's ClaimType is missing.",
            path=path,
        )
    contract = claim_type_entry.claim_type

    if predecessor is None:
        if (
            attachment.lifecycle.state != "live"
            or attachment.lifecycle.predecessor_digest is not None
        ):
            return _diagnostic(
                "cruxible.claim_evidence.lifecycle_invalid",
                "A new ClaimEvidenceAttachment must start live with no predecessor.",
                path=path,
            )
    else:
        if predecessor.attachment.lifecycle.state != "live":
            return _diagnostic(
                "cruxible.claim_evidence.lifecycle_invalid",
                "A retired ClaimEvidenceAttachment cannot be revived or revised.",
                path=path,
            )
        if attachment.lifecycle.state != "retired":
            return _diagnostic(
                "cruxible.claim_evidence.lifecycle_invalid",
                "A ClaimEvidenceAttachment is immutable; succession may only retire it.",
                path=path,
            )
        if attachment.lifecycle.predecessor_digest != predecessor.artifact_digest:
            return _diagnostic(
                "cruxible.claim_evidence.predecessor_mismatch",
                "ClaimEvidenceAttachment retirement must pin its exact predecessor digest.",
                path=path,
            )
        if (
            attachment.identity != predecessor.attachment.identity
            or attachment.claim != predecessor.attachment.claim
            or attachment.claim_artifact_digest != predecessor.attachment.claim_artifact_digest
            or attachment.claim_statement_digest != predecessor.attachment.claim_statement_digest
            or attachment.backing != predecessor.attachment.backing
            or attachment.pins != predecessor.attachment.pins
        ):
            return _diagnostic(
                "cruxible.claim_evidence.retirement_mutated",
                "Retiring a ClaimEvidenceAttachment may change only its lifecycle state.",
                path=path,
            )
        if target_claim.claim.lifecycle.state != "live":
            return _diagnostic(
                "cruxible.claim_evidence.claim_not_live",
                "Cannot retire a ClaimEvidenceAttachment on a retired Claim.",
                path=path,
            )
        if not claim_replacing and surviving_citations is not None:
            from cruxible_client.contracts.claims import (
                _describe_rebind_mismatch,
                _rebind_replaces,
            )

            current_citations, previous_citations = surviving_citations()
            current_ids = {cit.citation_id for cit in current_citations}
            dropped = tuple(
                cit for cit in attachment.backing.citations if cit.citation_id not in current_ids
            )
            if dropped and not _rebind_replaces(
                dropped,
                current_citations,
                previous_citations,
                store=capture_store,
                capture_contracts=capture_contracts,
                historical_capture_contract=historical_capture_contract,
                claim_id=attachment.claim.name,
                allow_held=True,
            ):
                return _diagnostic(
                    "cruxible.claim.rebind_unmatched",
                    _describe_rebind_mismatch(
                        dropped,
                        current_citations,
                        previous_citations,
                        store=capture_store,
                        capture_contracts=capture_contracts,
                        historical_capture_contract=historical_capture_contract,
                        claim_id=attachment.claim.name,
                        allow_held=True,
                    ),
                    path=path,
                )
        evidence = ClaimEvidenceLawEvidence(
            claim_evidence_identity=attachment.identity.qualified,
            claim_evidence_digest=digest.tagged,
            claim_identity=attachment.claim.qualified,
            claim_artifact_digest=attachment.claim_artifact_digest,
            claim_statement_digest=attachment.claim_statement_digest,
            lifecycle="retired",
            law_digest=law_digest,
            evaluation_time=evaluated_at,
            verdict_captures=(),
        )
        return ClaimEvidenceLawResult(
            verdict="accepted",
            artifact_digest=digest.tagged,
            statement_digest=attachment.claim_statement_digest,
            required_tier="governed_write",
            activation_policy="drain",
            law_evidence=evidence,
        )

    # Live creation checks.
    if target_claim.claim.lifecycle.state != "live":
        return _diagnostic(
            "cruxible.claim_evidence.claim_not_live",
            "Evidence may only be attached to a live Claim.",
            path=path,
        )
    if target_claim.statement_digest != attachment.claim_statement_digest:
        return _diagnostic(
            "cruxible.claim_evidence.statement_mismatch",
            "ClaimEvidenceAttachment statement digest differs from the live Claim.",
            path=path,
        )
    if target_claim.artifact_digest != attachment.claim_artifact_digest:
        return _diagnostic(
            "cruxible.claim_evidence.claim_digest_mismatch",
            "ClaimEvidenceAttachment claim_artifact_digest differs from the live Claim.",
            path=path,
        )
    if claim_type_entry.claim_type.lifecycle.state != "live":
        return _diagnostic(
            "cruxible.claim_evidence.claim_type_retired",
            "Cannot attach new evidence under a retired ClaimType.",
            path=path,
        )
    statement = target_claim.claim.statement
    subject_entry = subjects.get(statement.subject.artifact_path)
    if subject_entry is None or subject_entry.shell.lifecycle.state != "live":
        return _diagnostic(
            "cruxible.claim_evidence.subject_not_live",
            "Target Claim's Subject is missing or retired.",
            path=path,
        )
    expected_object_digest: str | None = None
    if isinstance(statement.object, SubjectClaimObject):
        object_entry = subjects.get(statement.object.address.artifact_path)
        if object_entry is None or object_entry.shell.lifecycle.state != "live":
            return _diagnostic(
                "cruxible.claim_evidence.object_not_live",
                "Target Claim's object Subject is missing or retired.",
                path=path,
            )
        expected_object_digest = object_entry.artifact_digest
    if (
        attachment.backing.referent_context.subject_content_digest != subject_entry.artifact_digest
        or attachment.backing.referent_context.object_content_digest != expected_object_digest
    ):
        return _diagnostic(
            "cruxible.claim_evidence.referent_mismatch",
            "ClaimEvidenceAttachment referent_context differs from the live Subject state.",
            path=path,
        )
    inline_ids = {item.citation_id for item in target_claim.claim.backing.citations}
    if any(item.citation_id in inline_ids for item in attachment.backing.citations):
        return _diagnostic(
            "cruxible.claim_evidence.duplicate_inline_citation",
            "ClaimEvidenceAttachment cannot duplicate a citation already inline on the Claim.",
            path=path,
        )
    statement_address = claim_statement_address(claim_path(attachment.claim.name))
    if any(mapping.subject != statement_address for mapping in attachment.backing.source_mappings):
        return _diagnostic(
            "cruxible.claim.source_mapping_subject_mismatch",
            "Every Claim source mapping must target its exact statement address.",
            path=path,
        )

    virtual_claim = target_claim.claim.model_copy(
        update={"backing": attachment.backing, "pins": attachment.pins}
    )
    resolved_providers = providers or {}
    capture_contract_pin_digests = {
        pin.artifact_digest for pin in attachment.pins if pin.role == "capture-contract"
    }
    contracts_by_digest: dict[str, list[AcceptedCaptureContract]] = {}
    contracts_by_digest_seen: set[tuple[str, str]] = set()
    scanned_all_contracts = False

    def _record_contract(candidate: AcceptedCaptureContract) -> None:
        contract_digest_key = capture_contract_digest(candidate.contract).tagged
        pair = (contract_digest_key, candidate.path)
        if pair not in contracts_by_digest_seen:
            contracts_by_digest_seen.add(pair)
            contracts_by_digest.setdefault(contract_digest_key, []).append(candidate)

    for pin in attachment.pins:
        if pin.role != "capture-contract":
            continue
        live_candidate = capture_contracts.get(pin.target.qualified)
        resolved_version: AcceptedCaptureContract | None = (
            live_candidate
            if live_candidate is not None and live_candidate.artifact_digest == pin.artifact_digest
            else None
        )
        if resolved_version is None and historical_capture_contract is not None:
            resolved_version = historical_capture_contract(pin.artifact_digest)
        if resolved_version is not None and resolved_version.contract.identity == pin.target:
            _record_contract(resolved_version)
        elif historical_capture_contract is not None:
            return _diagnostic(
                "cruxible.claim.capture_contract_pin_unresolved",
                "A capture-contract pin names no accepted version of its CaptureContract.",
                path=path,
            )

    def _contracts_for_digest(digest_value: str) -> list[AcceptedCaptureContract]:
        nonlocal scanned_all_contracts
        found = contracts_by_digest.get(digest_value)
        if found:
            return found
        if historical_capture_contract is not None:
            historical = historical_capture_contract(digest_value)
            if historical is not None:
                _record_contract(historical)
                return contracts_by_digest.get(digest_value, [])
            if getattr(historical_capture_contract, "authoritative", False):
                return []
        if not scanned_all_contracts:
            scanned_all_contracts = True
            for candidate in capture_contracts.values():
                _record_contract(candidate)
        return contracts_by_digest.get(digest_value, [])

    known_producer_digests: Mapping[str, str] | None = None
    cited_contract_versions: set[str] = set()
    verified_commitments: dict[str, EvidenceCommitment] = {}
    verdict_capture_evidence: list[CaptureVerdictEvidence] = []
    evidence_requirement = contract.evidence_requirement

    for capture_digest_value in attachment.backing.capture_digests:
        envelope = None
        resolved_contract = None
        if known_producer_digests is None:
            provider_heads = _ProviderHeadDigests(resolved_providers)
            known_producer_digests = (
                producer_artifact_digests.overlay(provider_heads)
                if isinstance(producer_artifact_digests, ProducerVersions)
                else LazyKeyedOverlay(
                    provider_heads,
                    {} if producer_artifact_digests is None else producer_artifact_digests,
                )
            )
        verified = (
            None
            if producer_receipt_resolver is None
            else producer_receipt_resolver.recall_verified(capture_digest_value)
        )
        named = (
            verified.envelope.capture_contract_digest
            if verified is not None
            else _named_capture_contract(capture_store, capture_digest_value)
        )
        production_gap: CaptureProductionUnproven | None = None
        for contract_candidate in _contracts_for_digest(named) if named else ():
            try:
                candidate_envelope = verify_capture(
                    capture_digest_value,
                    store=capture_store,
                    contract=contract_candidate.contract,
                    ledger_resolver=ledger_resolver,
                    producer_artifact_digests=known_producer_digests,
                    producer_receipt_resolver=producer_receipt_resolver,
                    require_production_proof=require_new_citation_proof,
                )
            except CaptureProductionUnproven as exc:
                production_gap = exc
                continue
            except (FormatError, ValueError):
                continue
            envelope = candidate_envelope
            resolved_contract = contract_candidate
            break
        if (envelope is None or resolved_contract is None) and production_gap is not None:
            return _diagnostic(
                "cruxible.claim.capture_production_unproven",
                "A newly cited Capture has no daemon proof that a run produced it: "
                + str(production_gap),
                path=path,
            )
        destroyed: frozenset[str] = frozenset()
        if (
            (envelope is None or resolved_contract is None)
            and erasure_records is not None
            and named
            and not require_new_citation_proof
            and (examined := _stored_capture_envelope(capture_store, capture_digest_value))
            is not None
        ):
            destroyed = _governed_erasures(
                examined,
                records=erasure_records,
                contracts_for_digest=_contracts_for_digest,
                erasure_contract=erasure_contract,
            )
            if destroyed:
                for contract_candidate in _contracts_for_digest(named):
                    try:
                        envelope = verify_capture(
                            capture_digest_value,
                            store=capture_store,
                            contract=contract_candidate.contract,
                            ledger_resolver=ledger_resolver,
                            producer_artifact_digests=known_producer_digests,
                            producer_receipt_resolver=producer_receipt_resolver,
                            require_production_proof=False,
                            erased_bodies=destroyed,
                        )
                    except (FormatError, ValueError):
                        continue
                    resolved_contract = contract_candidate
                    break
        if envelope is None or resolved_contract is None:
            return _diagnostic(
                "cruxible.claim.capture_unverified",
                "A backing Capture or its exact CaptureContract cannot be verified.",
                path=path,
            )
        if resolved_contract.artifact_digest not in capture_contract_pin_digests:
            return _diagnostic(
                "cruxible.claim.capture_contract_pin_missing",
                "A backing CaptureContract is not pinned by the ClaimEvidenceAttachment.",
                path=path,
            )
        cited_contract_versions.add(resolved_contract.artifact_digest)
        origin_refusal = (
            None
            if destroyed and not require_new_citation_proof
            else _citation_origin_refusal(
                virtual_claim,
                capture_digest=capture_digest_value,
                envelope=envelope,
                contract=resolved_contract.contract,
                store=capture_store,
            )
        )
        if origin_refusal is not None:
            return _diagnostic(origin_refusal[0], origin_refusal[1], path=path)
        cited = projection_window_cited(
            envelope,
            store=capture_store,
            memo=(
                None
                if producer_receipt_resolver is None
                else producer_receipt_resolver.recall_verified(capture_digest_value)
            ),
        )
        if cited is not None:
            resolved, window = cited
            return _diagnostic(
                "cruxible.projection.evidence_from_projection",
                "A citation reaches into a projection block: bytes "
                f"[{resolved.start_byte}, {resolved.end_byte}) of source "
                f"{resolved.source_id or envelope.commitment.digest!r} intersect stamped "
                f"block {window.block_id!r}. A projection block is never evidence; cite "
                "the Claims it reflects, or prose outside the block.",
                path=path,
            )
        verified_commitments[envelope.commitment.digest] = envelope.commitment
        producer_provider = resolved_providers.get(envelope.producer.qualified)
        executable_provider = resolved_providers.get(
            envelope.run_coordinate.executable_identity.qualified
        )
        required_providers = {
            item.identity.qualified: item
            for item in (producer_provider, executable_provider)
            if item is not None
        }
        executable = envelope.run_coordinate
        for required_provider in required_providers.values():
            versions = (
                {executable.executable_digest}
                if required_provider.identity == executable.executable_identity
                else {provider_digest(required_provider).tagged}
            )
            if not any(
                _required_pin(
                    virtual_claim,
                    role="provider",
                    identity=required_provider.identity,
                    digest=version,
                )
                for version in versions
            ):
                return _diagnostic(
                    "cruxible.claim.provider_pin_missing",
                    "A Provider-produced Capture requires every exact accepted Provider pin.",
                    path=path,
                )
        for procedure_identity in {
            identity
            for identity in (envelope.producer, envelope.run_coordinate.executable_identity)
            if identity.kind == "Procedure"
        }:
            procedure_versions = (
                {executable.executable_digest}
                if procedure_identity == executable.executable_identity
                and producer_version_admitted(
                    producer_artifact_digests,
                    procedure_identity.qualified,
                    executable.executable_digest,
                )
                else {
                    version
                    for version in (
                        None
                        if producer_artifact_digests is None
                        else producer_artifact_digests.get(procedure_identity.qualified),
                    )
                    if version is not None
                }
            )
            if not any(
                _required_pin(
                    virtual_claim,
                    role="procedure",
                    identity=procedure_identity,
                    digest=version,
                )
                for version in procedure_versions
            ):
                return _diagnostic(
                    "cruxible.claim.procedure_pin_missing",
                    "A Procedure-produced Capture requires its exact accepted Procedure pin.",
                    path=path,
                )
        eligible = capture_citation_eligible(
            virtual_claim,
            claim_type=contract,
            capture_contract=resolved_contract,
            capture_digest=capture_digest_value,
            envelope=envelope,
            historical_capture_contract=historical_capture_contract,
        )
        if not eligible and evidence_requirement != "none":
            continue
        capture_admissions: set[Literal["origin_only", "direct", "derivational"]] = set()
        decisions = (
            evaluate_capture_evidence_admissions(
                virtual_claim,
                claim_type=contract,
                capture_digest=capture_digest_value,
                capture_contract=resolved_contract,
                envelope=envelope,
                verified_attestations=(),
                historical_capture_contract=historical_capture_contract,
            )
            if eligible
            else ()
        )
        for decision in decisions:
            admission = decision.trace.result
            if admission.verdict == "eligible" and admission.admission is not None:
                capture_admissions.add(admission.admission)
        if "derivational" in capture_admissions:
            capture_admission: Literal["origin_only", "direct", "derivational"] = "derivational"
        elif "direct" in capture_admissions:
            capture_admission = "direct"
        else:
            capture_admission = "origin_only"
        control_domain = (
            producer_provider.control_domain
            if producer_provider is not None
            else f"{envelope.producer.kind.casefold()}.{envelope.producer.name}"
        )
        upstream = () if producer_provider is None else producer_provider.upstream_provenance
        verdict_capture_evidence.append(
            _request_verdict_capture(
                capture_digest=capture_digest_value,
                admission=capture_admission,
                basis_kind=(
                    "arithmetic_derived"
                    if capture_admission == "derivational"
                    else ("replay_verified" if capture_admission == "direct" else "origin_only")
                ),
                producer=envelope.producer,
                control_domain=control_domain,
                upstream_provenance=upstream,
                epistemic_grade=resolved_contract.contract.epistemic_grade,
                provenance_grade=(
                    "self-asserted"
                    if capture_contract_is_self_asserted(resolved_contract.contract)
                    else "daemon-fetched"
                ),
                observed_at=envelope.observed_at,
                source_effective_until=(
                    None
                    if envelope.source_effective_time is None
                    else envelope.source_effective_time.effective_until
                ),
                current_replay_available=(
                    envelope.commitment.materialization in {"ledger", "cas", "external"}
                ),
            )
        )

    if not capture_contract_pin_digests.issubset(cited_contract_versions):
        return _diagnostic(
            "cruxible.claim.capture_contract_pin_unbacked",
            "Every capture-contract pin on a ClaimEvidenceAttachment must name "
            "the contract version of a Capture it cites.",
            path=path,
        )
    for mapping in attachment.backing.source_mappings:
        for span in mapping.spans:
            commitment = verified_commitments.get(span.content_digest)
            if (
                commitment is None
                or getattr(commitment, "digest_kind", None) != "exact_bytes"
                or getattr(commitment, "byte_length", None) is None
                or span.end_byte > getattr(commitment, "byte_length")
            ):
                return _diagnostic(
                    "cruxible.claim.source_mapping_unverified",
                    "A source span is not bounded by an exact verified Capture commitment.",
                    path=path,
                )

    rule = claim_adjudication_rule(
        contract,
        claim_type_digest=claim_type_entry.artifact_digest,
        origin_supports=False,
        origin_replay_exempt=False,
        inverse=isinstance(statement.object, NoneClaimObject),
    )
    attachment_supports = False
    if rule.minimum_supporting_control_domains == 1 and verdict_capture_evidence:
        verdict_result = evaluate_claim_verdict(
            claim_statement_digest=attachment.claim_statement_digest,
            rule=rule,
            evaluation_time=evaluated_at,
            captures=tuple(verdict_capture_evidence),
            attestations=(),
            providers=resolved_providers,
            claim_effective_from=statement.effective_from,
            claim_effective_until=statement.effective_until,
        )
        attachment_supports = verdict_result.verdict == "supported"

    evidence = ClaimEvidenceLawEvidence(
        claim_evidence_identity=attachment.identity.qualified,
        claim_evidence_digest=digest.tagged,
        claim_identity=attachment.claim.qualified,
        claim_artifact_digest=attachment.claim_artifact_digest,
        claim_statement_digest=attachment.claim_statement_digest,
        lifecycle="live",
        law_digest=law_digest,
        evaluation_time=evaluated_at,
        verdict_captures=tuple(verdict_capture_evidence),
        attachment_supports=attachment_supports,
    )
    return ClaimEvidenceLawResult(
        verdict="accepted",
        artifact_digest=digest.tagged,
        statement_digest=attachment.claim_statement_digest,
        required_tier="governed_write",
        activation_policy="drain",
        law_evidence=evidence,
    )


@dataclass(frozen=True)
class RequiredAttachmentRetirementProof:
    """Compiler proof whether retiring one ClaimEvidenceAttachment is required by a Claim revision.

    A mandate authorizing a Claim revision extends ONLY to retirements of that
    Claim's own ``ClaimEvidenceAttachment``s that Core independently proves are
    strictly required by that exact Claim revision under the owning ClaimType's
    revision policy (``claim_replaces_attachments``).
    """

    required: bool
    owner_claim_path: str | None = None
    reason: str | None = None


def prove_required_attachment_retirement(
    attachment_path: str,
    *,
    scope: Collection[str],
    current_tree: Mapping[str, bytes],
    candidate_tree: Mapping[str, bytes],
) -> RequiredAttachmentRetirementProof:
    """Independently prove against accepted state whether retiring ``attachment_path`` is required.

    Checks against ``current_tree`` (accepted parent) and ``candidate_tree``:
    1. ``attachment_path`` is an existing live ``ClaimEvidenceAttachment`` retired
       with its exact accepted predecessor digest and unchanged payload/backing/pins.
    2. Its owning Claim is revised in this same ``scope`` (live -> live) with its
       exact accepted predecessor digest and unchanged slot (subject, claim_type,
       predicate, qualifier).
    3. The owning ClaimType at accepted state pins the same digest and
       ``claim_replaces_attachments`` proves attachment retirement is strictly
       required (not optional under ``accumulate``, not a same-statement rebind,
       not standalone, not another Claim's attachment).
    """

    if not CLAIM_EVIDENCE_PATH_RE.fullmatch(attachment_path):
        return RequiredAttachmentRetirementProof(
            required=False,
            reason=f"{attachment_path!r} is not a canonical ClaimEvidenceAttachment path.",
        )
    prev_raw = current_tree.get(attachment_path)
    if prev_raw is None:
        return RequiredAttachmentRetirementProof(
            required=False,
            reason=(
                f"ClaimEvidenceAttachment {attachment_path!r} is new; a Claim revision "
                "mandate covers only required retirements of existing live attachments."
            ),
        )
    cand_raw = candidate_tree.get(attachment_path)
    if cand_raw is None:
        return RequiredAttachmentRetirementProof(
            required=False,
            reason=f"ClaimEvidenceAttachment {attachment_path!r} is deleted rather than retired.",
        )
    try:
        prev_att = parse_claim_evidence(prev_raw, path=attachment_path)
    except ClaimFormatError:
        return RequiredAttachmentRetirementProof(
            required=False,
            reason=f"Accepted ClaimEvidenceAttachment {attachment_path!r} is not parseable.",
        )
    try:
        cand_att = parse_claim_evidence(cand_raw, path=attachment_path)
    except ClaimFormatError:
        return RequiredAttachmentRetirementProof(
            required=False,
            reason=f"Candidate ClaimEvidenceAttachment {attachment_path!r} is not parseable.",
        )
    if prev_att.lifecycle.state != "live":
        return RequiredAttachmentRetirementProof(
            required=False,
            reason=(
                f"ClaimEvidenceAttachment {attachment_path!r} is not live at the accepted parent."
            ),
        )
    if cand_att.lifecycle.state != "retired":
        return RequiredAttachmentRetirementProof(
            required=False,
            reason=(
                f"ClaimEvidenceAttachment {attachment_path!r} is not retired "
                f"(candidate state is {cand_att.lifecycle.state!r})."
            ),
        )
    if cand_att.lifecycle.predecessor_digest != claim_evidence_digest(prev_att).tagged:
        return RequiredAttachmentRetirementProof(
            required=False,
            reason=(
                f"ClaimEvidenceAttachment {attachment_path!r} retirement does not pin "
                "its exact accepted predecessor digest."
            ),
        )
    if (
        cand_att.identity != prev_att.identity
        or cand_att.claim != prev_att.claim
        or cand_att.claim_artifact_digest != prev_att.claim_artifact_digest
        or cand_att.claim_statement_digest != prev_att.claim_statement_digest
        or cand_att.backing != prev_att.backing
        or cand_att.pins != prev_att.pins
    ):
        return RequiredAttachmentRetirementProof(
            required=False,
            reason=(
                f"ClaimEvidenceAttachment {attachment_path!r} retirement mutates fields "
                "other than lifecycle state."
            ),
        )

    owner_path = claim_path(prev_att.claim.name)
    if owner_path not in scope:
        return RequiredAttachmentRetirementProof(
            required=False,
            owner_claim_path=owner_path,
            reason=(
                f"ClaimEvidenceAttachment {attachment_path!r} belongs to "
                f"{prev_att.claim.qualified} ({owner_path!r}), which is not revised "
                "in this change set."
            ),
        )
    prev_claim_raw = current_tree.get(owner_path)
    cand_claim_raw = candidate_tree.get(owner_path)
    if prev_claim_raw is None or cand_claim_raw is None:
        return RequiredAttachmentRetirementProof(
            required=False,
            owner_claim_path=owner_path,
            reason=(
                f"Owning Claim {owner_path!r} for ClaimEvidenceAttachment "
                f"{attachment_path!r} is not an existing revised Claim."
            ),
        )
    if prev_claim_raw == cand_claim_raw:
        return RequiredAttachmentRetirementProof(
            required=False,
            owner_claim_path=owner_path,
            reason=(
                f"Owning Claim {owner_path!r} for ClaimEvidenceAttachment "
                f"{attachment_path!r} is unchanged in this change set."
            ),
        )
    try:
        prev_claim = parse_claim(prev_claim_raw, path=owner_path)
        cand_claim = parse_claim(cand_claim_raw, path=owner_path)
    except ClaimFormatError:
        return RequiredAttachmentRetirementProof(
            required=False,
            owner_claim_path=owner_path,
            reason=(
                f"Owning Claim {owner_path!r} for ClaimEvidenceAttachment "
                f"{attachment_path!r} is not a parseable Claim."
            ),
        )
    if prev_claim.identity != prev_att.claim or cand_claim.identity != prev_att.claim:
        return RequiredAttachmentRetirementProof(
            required=False,
            owner_claim_path=owner_path,
            reason=(
                f"ClaimEvidenceAttachment {attachment_path!r} owner {prev_att.claim.qualified} "
                f"does not match Claim {owner_path!r}."
            ),
        )
    if prev_claim.lifecycle.state != "live" or cand_claim.lifecycle.state != "live":
        return RequiredAttachmentRetirementProof(
            required=False,
            owner_claim_path=owner_path,
            reason=(
                f"ClaimEvidenceAttachment {attachment_path!r} retirement is not required "
                f"unless owning Claim {owner_path!r} is a live-to-live revision."
            ),
        )
    if cand_claim.lifecycle.predecessor_digest != claim_artifact_digest(prev_claim).tagged:
        return RequiredAttachmentRetirementProof(
            required=False,
            owner_claim_path=owner_path,
            reason=(
                f"Owning Claim {owner_path!r} for ClaimEvidenceAttachment "
                f"{attachment_path!r} does not pin its exact accepted predecessor digest."
            ),
        )
    if (
        cand_claim.statement.subject != prev_claim.statement.subject
        or cand_claim.statement.claim_type != prev_claim.statement.claim_type
        or cand_claim.statement.predicate != prev_claim.statement.predicate
        or cand_claim.statement.qualifier != prev_claim.statement.qualifier
    ):
        return RequiredAttachmentRetirementProof(
            required=False,
            owner_claim_path=owner_path,
            reason=(
                f"Owning Claim {owner_path!r} for ClaimEvidenceAttachment "
                f"{attachment_path!r} does not match its accepted slot, subject, or predicate."
            ),
        )

    ct_path = claim_type_path(cand_claim.statement.predicate)
    ct_raw = current_tree.get(ct_path)
    if ct_raw is None:
        return RequiredAttachmentRetirementProof(
            required=False,
            owner_claim_path=owner_path,
            reason=(
                f"Owning ClaimType {cand_claim.statement.predicate!r} for "
                f"ClaimEvidenceAttachment {attachment_path!r} is absent at the accepted parent."
            ),
        )
    try:
        claim_type = parse_claim_type(ct_raw, path=ct_path)
    except (CruxibleError, ValueError):
        return RequiredAttachmentRetirementProof(
            required=False,
            owner_claim_path=owner_path,
            reason=(
                f"Owning ClaimType {cand_claim.statement.predicate!r} for "
                f"ClaimEvidenceAttachment {attachment_path!r} is not parseable."
            ),
        )
    expected_ct_digest = claim_type_digest(claim_type).tagged
    if (
        claim_type.lifecycle.state != "live"
        or claim_type.identity != cand_claim.statement.claim_type
        or claim_type.predicate != cand_claim.statement.predicate
        or prev_claim.statement.claim_type_digest != expected_ct_digest
        or cand_claim.statement.claim_type_digest != expected_ct_digest
    ):
        return RequiredAttachmentRetirementProof(
            required=False,
            owner_claim_path=owner_path,
            reason=(
                f"Owning ClaimType {cand_claim.statement.predicate!r} for "
                f"ClaimEvidenceAttachment {attachment_path!r} does not match the accepted "
                "ClaimType pinned by the revised Claim."
            ),
        )
    revision_evidence = effective_revision_evidence(claim_type)
    if not claim_replaces_attachments(
        statement=cand_claim.statement,
        predecessor_statement=prev_claim.statement,
        revision_evidence=revision_evidence,
    ):
        return RequiredAttachmentRetirementProof(
            required=False,
            owner_claim_path=owner_path,
            reason=(
                f"ClaimEvidenceAttachment {attachment_path!r} retirement is not required "
                f"by the revision of {owner_path!r} under ClaimType "
                f"{claim_type.predicate} (revision_evidence={revision_evidence!r})."
            ),
        )
    return RequiredAttachmentRetirementProof(
        required=True,
        owner_claim_path=owner_path,
    )


def mandate_namespace_target_paths(
    *,
    scope: tuple[str, ...],
    current_tree: Mapping[str, bytes],
    candidate_tree: Mapping[str, bytes],
) -> tuple[str, ...]:
    """Return paths ``evaluate_procedure_mandate`` must verify against ``mandate.namespace``.

    Every path remains verbatim EXCEPT a ``claim-evidence/`` path that Core
    independently proves is a strictly required attachment retirement of a
    revised Claim in ``scope`` (whose own ``claims/`` path stays in the returned
    tuple and is checked against ``mandate.namespace``). Any unproved, standalone,
    optional, or unrelated ``claim-evidence/`` path remains verbatim so namespace
    enforcement refuses it.
    """

    if not any(path.startswith(CLAIM_EVIDENCE_PREFIX) for path in scope):
        return scope
    scope_set = frozenset(scope)
    checked: list[str] = []
    for path in scope:
        if path.startswith(CLAIM_EVIDENCE_PREFIX):
            proof = prove_required_attachment_retirement(
                path,
                scope=scope_set,
                current_tree=current_tree,
                candidate_tree=candidate_tree,
            )
            if proof.required:
                continue
        checked.append(path)
    return tuple(checked)


__all__ = [
    "AcceptedClaimEvidence",
    "CLAIM_EVIDENCE_ID_PATTERN",
    "CLAIM_EVIDENCE_ID_RE",
    "CLAIM_EVIDENCE_PATH_RE",
    "CLAIM_EVIDENCE_PREFIX",
    "CLAIM_EVIDENCE_PROVENANCE_ROLES",
    "ClaimEvidenceAttachment",
    "ClaimEvidenceLawEvidence",
    "ClaimEvidenceLawResult",
    "RequiredAttachmentRetirementProof",
    "claim_evidence_digest",
    "claim_evidence_id",
    "claim_evidence_path",
    "evaluate_claim_evidence_law",
    "mandate_namespace_target_paths",
    "parse_claim_evidence",
    "parse_claim_evidence_law_evidence",
    "prove_required_attachment_retirement",
    "render_claim_evidence",
]
