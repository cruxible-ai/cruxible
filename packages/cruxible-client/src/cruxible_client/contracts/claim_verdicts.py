"""Deterministic evidence-relative Claim verdicts at explicit evaluation times."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from cruxible_client.contracts.accepted_attestations import ClaimAttestationEvidence
from cruxible_client.contracts.artifacts import ArtifactIdentity
from cruxible_client.contracts.canonical import ArtifactDigest, CasDigest, Sha256Value, typed_digest
from cruxible_client.contracts.captures import CanonicalDuration
from cruxible_client.contracts.claim_types import (
    ClaimType,
    effective_evidence_requirement,
    effective_inverse_stale_after,
)
from cruxible_client.contracts.content_memo import ValueMemo, seal, sealed_derive, sealed_memo
from cruxible_client.contracts.policies import ClaimEvidenceAdmissionPolicy
from cruxible_client.contracts.providers import ProviderAny

EvidenceBasisKind = Literal[
    "origin_only",
    "signature_verified",
    "replay_verified",
    "arithmetic_derived",
    "authority_ruled",
]
EvidenceProvenanceGrade = Literal["self-asserted", "daemon-fetched", "provider-signed", "witnessed"]
ObservationTrustGrade = Literal[
    "proposer_observed",
    "daemon_fetched",
    "provider_receipted",
    "witnessed",
]
EvidenceEpistemicGrade = Literal["observed", "derived", "predicted"]
EvidenceCurrency = Literal["current", "stale", "not_applicable"]
EvidenceRelativeClaimVerdictV1 = Literal[
    "supported", "uncovered", "stale", "contradicted", "unresolved"
]
EvidenceRelativeClaimVerdict = Literal[
    "supported",
    "uncovered",
    "stale",
    "stale_evidence",
    "contradicted",
    "unresolved",
]


class _StrictVerdictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def observation_trust_grade(
    provenance_grade: EvidenceProvenanceGrade,
) -> ObservationTrustGrade:
    """Present observation trust separately without rewriting verdict receipt values."""

    values: dict[EvidenceProvenanceGrade, ObservationTrustGrade] = {
        "self-asserted": "proposer_observed",
        "daemon-fetched": "daemon_fetched",
        "provider-signed": "provider_receipted",
        "witnessed": "witnessed",
    }
    return values[provenance_grade]


@sealed_memo
def _policy_digest(policy: ClaimEvidenceAdmissionPolicy) -> str:
    payload = policy.model_dump(mode="json")
    payload.pop("tag")
    return typed_digest(
        Sha256Value,
        policy.tag,
        payload,
    ).tagged


class ClaimAdjudicationRule(_StrictVerdictModel):
    """How one exact accepted ClaimType judges its Claims' evidence.

    ``origin_supports``: origin-only Captures count as admitted support in
    every branch of the verdict, so the Claim is ``supported`` on its origin
    alone (a ClaimType whose Claims need no evidence, or a key Claim written
    with its Subject's creation); contradicting attestations still contradict
    and freshness still ages it. ``origin_replay_exempt``: an origin-only entry
    never needs a current replay, so erasing that copy of a Claim's own words
    does not read it ``stale``; every other entry is judged as before.
    """

    tag: Literal["cruxible-claim-adjudication-rule-v4"] = "cruxible-claim-adjudication-rule-v4"
    claim_type_digest: str
    evidence_policy_digest: str
    shell_sensitive: bool
    max_evidence_age: CanonicalDuration | None = None
    require_current_replay: bool = False
    minimum_supporting_control_domains: int = 1
    minimum_contradicting_control_domains: int = 1
    conflict_behavior: Literal["unresolved", "contradiction_precedence"] = "unresolved"
    origin_supports: bool = False
    origin_replay_exempt: bool = False

    @field_validator("claim_type_digest", "evidence_policy_digest")
    @classmethod
    def _digest(cls, value: str) -> str:
        Sha256Value.from_tagged(value)
        return value

    @model_validator(mode="after")
    def _thresholds(self) -> "ClaimAdjudicationRule":
        if (
            self.minimum_supporting_control_domains < 1
            or self.minimum_contradicting_control_domains < 1
        ):
            raise ValueError("Claim adjudication independence floors must be positive")
        if self.origin_replay_exempt and not self.origin_supports:
            raise ValueError("only a rule whose origin supports can exempt it from replay")
        return self


def _admitted_kinds(rule: ClaimAdjudicationRule) -> frozenset[str]:
    if rule.origin_supports:
        return frozenset({"origin_only", "direct", "derivational"})
    return frozenset({"direct", "derivational"})


def _replay_required(rule: ClaimAdjudicationRule, evidence: CaptureVerdictEvidence) -> bool:
    """Whether this entry must replay currently to count."""

    if not rule.require_current_replay:
        return False
    return not (rule.origin_replay_exempt and evidence.admission == "origin_only")


def claim_adjudication_rule(
    claim_type: ClaimType,
    *,
    claim_type_digest: str,
    origin_supports: bool = False,
    origin_replay_exempt: bool = False,
    inverse: bool = False,
) -> ClaimAdjudicationRule:
    """Compile the conservative rule from the exact accepted ClaimType.

    The origin supports a Claim whose ClaimType's evidence requirement is
    ``none``, and wherever ``origin_supports`` asks it (the Claim law asks it
    for a key Claim written with its Subject's creation, which the creation
    itself covers). ``origin_replay_exempt`` exempts origin-only evidence from
    current replay wherever the origin supports. ``inverse``
    compiles the rule an inverse Claim (a none) is judged by: its evidence ages
    on the inverse's own ``stale_after`` (``effective_inverse_stale_after``),
    which is the type's freshness unless the inverse declares its own.
    """

    ArtifactDigest.from_tagged(claim_type_digest)
    # Only an inverse with its own horizon compiles a different rule.
    inverse = inverse and claim_type.inverse is not None
    # A pure function of the accepted ClaimType and these values: compiled
    # (and sealed, so its digest is taken once) once per sealed ClaimType.
    return sealed_derive(
        claim_type,
        (
            "claim_verdicts.claim_adjudication_rule",
            claim_type_digest,
            origin_supports,
            origin_replay_exempt,
            inverse,
        ),
        lambda: _sealed(
            _compile_claim_adjudication_rule(
                claim_type,
                claim_type_digest=claim_type_digest,
                origin_supports=origin_supports,
                origin_replay_exempt=origin_replay_exempt,
                inverse=inverse,
            )
        ),
    )


def _sealed(rule: ClaimAdjudicationRule) -> ClaimAdjudicationRule:
    seal(rule)
    return rule


def _compile_claim_adjudication_rule(
    claim_type: ClaimType,
    *,
    claim_type_digest: str,
    origin_supports: bool,
    origin_replay_exempt: bool = False,
    inverse: bool = False,
) -> ClaimAdjudicationRule:
    supports = origin_supports or effective_evidence_requirement(claim_type) == "none"
    horizon = (
        effective_inverse_stale_after(claim_type)
        if inverse
        else None
        if claim_type.evidence_freshness is None
        else claim_type.evidence_freshness.stale_after
    )
    return ClaimAdjudicationRule(
        claim_type_digest=claim_type_digest,
        evidence_policy_digest=_policy_digest(claim_type.evidence_admission_policy),
        shell_sensitive=claim_type.referent_sensitivity == "shell",
        max_evidence_age=(
            None
            if horizon is None
            else CanonicalDuration.model_validate(horizon.model_dump(mode="json"))
        ),
        require_current_replay=claim_type.resolution_policy.require_current,
        conflict_behavior=(
            "contradiction_precedence" if claim_type.cardinality == "one" else "unresolved"
        ),
        origin_supports=supports,
        origin_replay_exempt=supports and origin_replay_exempt,
    )


@sealed_memo
def claim_adjudication_rule_digest(rule: ClaimAdjudicationRule) -> str:
    payload = rule.model_dump(mode="json")
    payload.pop("tag")
    return typed_digest(
        Sha256Value,
        rule.tag,
        payload,
    ).tagged


class CaptureVerdictEvidence(_StrictVerdictModel):
    tag: Literal["playbill-capture-verdict-evidence-v1"] = "playbill-capture-verdict-evidence-v1"
    capture_digest: str
    admission: Literal["origin_only", "direct", "derivational"]
    basis_kind: EvidenceBasisKind
    producer: ArtifactIdentity
    control_domain: str
    upstream_provenance: tuple[ArtifactIdentity, ...] = ()
    epistemic_grade: EvidenceEpistemicGrade
    provenance_grade: EvidenceProvenanceGrade
    observed_at: datetime
    source_effective_until: datetime | None = None
    current_replay_available: bool

    @field_validator("capture_digest")
    @classmethod
    def _digest(cls, value: str) -> str:
        CasDigest.from_tagged(value)
        return value

    @field_validator("observed_at", "source_effective_until")
    @classmethod
    def _time(cls, value: datetime | None) -> datetime | None:
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("verdict evidence times must be timezone-aware")
        return value

    @field_validator("upstream_provenance")
    @classmethod
    def _upstream(cls, value: tuple[ArtifactIdentity, ...]) -> tuple[ArtifactIdentity, ...]:
        keys = tuple(item.qualified for item in value)
        if keys != tuple(sorted(set(keys), key=lambda item: item.encode("utf-8"))):
            raise ValueError("evidence upstream provenance must be sorted and unique")
        return value


class CaptureReobservationEvidence(_StrictVerdictModel):
    """One recorded re-observation of content a Claim already cites (identity-design-1009).

    A daemon-admitted Capture observed the same content as the cited Capture,
    under the same contract, and restating the Claim on it changed nothing. The
    record does not revise the Claim; it moves the cited content's freshness to
    ``observed_at`` once it was recorded (``recorded_at``) by the evaluation
    instant.
    """

    tag: Literal["cruxible-capture-reobservation-evidence-v1"] = (
        "cruxible-capture-reobservation-evidence-v1"
    )
    cited_capture_digest: str
    reobserving_capture_digest: str
    observed_at: datetime
    recorded_at: datetime

    @field_validator("cited_capture_digest", "reobserving_capture_digest")
    @classmethod
    def _digest(cls, value: str) -> str:
        CasDigest.from_tagged(value)
        return value

    @field_validator("observed_at", "recorded_at")
    @classmethod
    def _time(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("re-observation times must be timezone-aware")
        return value


def _freshest_observation(
    capture: CaptureVerdictEvidence,
    reobservations: tuple[CaptureReobservationEvidence, ...],
    evaluation_time: datetime,
) -> tuple[datetime, CaptureReobservationEvidence | None]:
    """When the cited content was last observed, as recorded by ``evaluation_time``.

    The cited Capture's own instant, or a later re-observation's when one was
    recorded (and made) by the evaluation instant; ties keep the cited Capture.
    """

    latest: CaptureReobservationEvidence | None = None
    for item in reobservations:
        if (
            item.cited_capture_digest != capture.capture_digest
            or item.recorded_at > evaluation_time
            or item.observed_at > evaluation_time
            or item.observed_at <= capture.observed_at
        ):
            continue
        if latest is None or (item.observed_at, item.reobserving_capture_digest) > (
            latest.observed_at,
            latest.reobserving_capture_digest,
        ):
            latest = item
    return (capture.observed_at, None) if latest is None else (latest.observed_at, latest)


class EvidenceControlComponent(_StrictVerdictModel):
    evidence_digests: tuple[str, ...]
    control_domains: tuple[str, ...]
    provider_identities: tuple[str, ...]


def _control_closure(
    *,
    control_domain: str,
    upstream: tuple[ArtifactIdentity, ...],
    providers: Mapping[str, ProviderAny],
) -> set[str]:
    closure = {f"control:{control_domain}"}
    pending = list(upstream)
    seen: set[str] = set()
    while pending:
        identity = pending.pop()
        if identity.qualified in seen:
            continue
        seen.add(identity.qualified)
        closure.add(f"provider:{identity.qualified}")
        provider = providers.get(identity.qualified)
        if provider is not None:
            closure.add(f"control:{provider.control_domain}")
            pending.extend(provider.upstream_provenance)
    return closure


_CONTROL_COMPONENTS: ValueMemo[EvidenceControlComponent] = ValueMemo(capacity=1024)


def evidence_control_components(
    captures: tuple[CaptureVerdictEvidence, ...],
    attestations: tuple[ClaimAttestationEvidence, ...],
    *,
    providers: Mapping[str, ProviderAny],
) -> tuple[EvidenceControlComponent, ...]:
    """Collapse shared ultimate control/upstream provenance into independence groups."""

    _require_unique_evidence_digests(captures, attestations)

    nodes: list[tuple[str, set[str]]] = []
    for capture in captures:
        nodes.append(
            (
                capture.capture_digest,
                _control_closure(
                    control_domain=capture.control_domain,
                    upstream=capture.upstream_provenance,
                    providers=providers,
                ),
            )
        )
    for attestation in attestations:
        nodes.append(
            (
                attestation.attestation_digest,
                _control_closure(
                    control_domain=attestation.control_domain,
                    upstream=attestation.upstream_provenance,
                    providers=providers,
                ),
            )
        )
    components: list[tuple[set[str], set[str]]] = []
    for evidence_digest, closure in sorted(nodes, key=lambda item: item[0]):
        touching = [index for index, (_, domains) in enumerate(components) if domains & closure]
        if not touching:
            components.append(({evidence_digest}, set(closure)))
            continue
        evidence = {evidence_digest}
        domains = set(closure)
        for index in reversed(touching):
            prior_evidence, prior_domains = components.pop(index)
            evidence.update(prior_evidence)
            domains.update(prior_domains)
        components.append((evidence, domains))
    result = []
    for evidence, domains in components:
        key = (
            tuple(sorted(evidence)),
            tuple(
                sorted(
                    item.removeprefix("control:") for item in domains if item.startswith("control:")
                )
            ),
            tuple(
                sorted(
                    item.removeprefix("provider:")
                    for item in domains
                    if item.startswith("provider:")
                )
            ),
        )

        def build(
            values: tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]] = key,
        ) -> EvidenceControlComponent:
            return EvidenceControlComponent(
                evidence_digests=values[0], control_domains=values[1], provider_identities=values[2]
            )

        weight = sum(len(value) for values in key for value in values)
        result.append(build() if weight > 8192 else _CONTROL_COMPONENTS.derive(key, build))
    return tuple(sorted(result, key=lambda item: item.evidence_digests))


def _require_unique_evidence_digests(
    captures: tuple[CaptureVerdictEvidence, ...],
    attestations: tuple[ClaimAttestationEvidence, ...],
) -> None:
    """Refuse one CAS object presented as more than one evidence node."""

    digests = tuple(item.capture_digest for item in captures) + tuple(
        item.attestation_digest for item in attestations
    )
    if len(digests) != len(set(digests)):
        raise ValueError("Claim verdict evidence digests must be globally unique")


class EvidenceFreshnessExpiration(_StrictVerdictModel):
    tag: Literal["playbill-evidence-freshness-expiration-v1"] = (
        "playbill-evidence-freshness-expiration-v1"
    )
    capture_digest: str
    observed_at: datetime
    expires_at: datetime
    #: The Capture whose recorded re-observation of the same content set
    #: ``expires_at``, and when it observed it; absent when none did.
    reobserved_by: str | None = Field(default=None, exclude_if=lambda value: value is None)
    reobserved_at: datetime | None = Field(default=None, exclude_if=lambda value: value is None)

    @field_validator("capture_digest")
    @classmethod
    def _capture_digest(cls, value: str) -> str:
        CasDigest.from_tagged(value)
        return value

    @field_validator("observed_at", "expires_at")
    @classmethod
    def _time(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("evidence freshness times must be timezone-aware")
        return value

    @model_validator(mode="after")
    def _positive_interval(self) -> "EvidenceFreshnessExpiration":
        if self.expires_at <= self.observed_at:
            raise ValueError("evidence freshness expiration must follow observation")
        return self


class ClaimVerdictResult(_StrictVerdictModel):
    """Verdict at one time; evidence digest tuples are lifetime stance inventory.

    ``freshness_expirations`` is the exact horizon-expiration vector, one entry
    per admitted Capture, when the rule ages evidence, and empty when it does
    not: horizon-free and horizon-bearing Claims share this one result.
    """

    tag: Literal["cruxible-claim-verdict-v3"] = "cruxible-claim-verdict-v3"
    claim_statement_digest: str
    adjudication_rule_digest: str
    evaluation_time: datetime
    verdict: EvidenceRelativeClaimVerdict
    currency: EvidenceCurrency
    basis_kinds: tuple[EvidenceBasisKind, ...]
    authority_basis: tuple[str, ...]
    provenance_grades: tuple[EvidenceProvenanceGrade, ...]
    epistemic_grades: tuple[EvidenceEpistemicGrade, ...]
    supporting_evidence_digests: tuple[str, ...]
    contradicting_evidence_digests: tuple[str, ...]
    unsure_evidence_digests: tuple[str, ...]
    control_components: tuple[EvidenceControlComponent, ...]
    freshness_expirations: tuple[EvidenceFreshnessExpiration, ...] = ()
    refusal_codes: tuple[str, ...] = ()

    @field_validator("claim_statement_digest", "adjudication_rule_digest")
    @classmethod
    def _digest(cls, value: str) -> str:
        Sha256Value.from_tagged(value)
        return value

    @field_validator("evaluation_time")
    @classmethod
    def _evaluation_time(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("Claim verdict evaluation time must be timezone-aware")
        return value

    @field_validator("freshness_expirations")
    @classmethod
    def _freshness_expirations(
        cls, value: tuple[EvidenceFreshnessExpiration, ...]
    ) -> tuple[EvidenceFreshnessExpiration, ...]:
        digests = tuple(item.capture_digest for item in value)
        if digests != tuple(sorted(set(digests), key=lambda item: item.encode("ascii"))):
            raise ValueError("freshness expirations must be byte-sorted and unique")
        return value


def reported_claim_verdict(result: ClaimVerdictResult) -> EvidenceRelativeClaimVerdictV1:
    """The verdict in the query vocabulary, which reads ``stale_evidence`` as ``stale``."""

    return "stale" if result.verdict == "stale_evidence" else result.verdict


def _expiration(
    item: CaptureVerdictEvidence,
    *,
    rule: ClaimAdjudicationRule,
    reobservations: tuple[CaptureReobservationEvidence, ...],
    evaluation_time: datetime,
) -> EvidenceFreshnessExpiration:
    assert rule.max_evidence_age is not None
    freshest, by = _freshest_observation(item, reobservations, evaluation_time)
    return EvidenceFreshnessExpiration(
        capture_digest=item.capture_digest,
        observed_at=item.observed_at,
        expires_at=freshest + timedelta(microseconds=rule.max_evidence_age.microseconds),
        reobserved_by=None if by is None else by.reobserving_capture_digest,
        reobserved_at=None if by is None else by.observed_at,
    )


def verify_claim_verdict_freshness(
    result: ClaimVerdictResult,
    *,
    rule: ClaimAdjudicationRule,
    captures: tuple[CaptureVerdictEvidence, ...],
    reobservations: tuple[CaptureReobservationEvidence, ...] = (),
) -> None:
    """Refuse a verdict whose committed expiration vector cannot reproduce."""

    admitted_kinds = _admitted_kinds(rule)
    if rule.max_evidence_age is None:
        if result.freshness_expirations:
            raise ValueError(
                "cruxible.claim.evidence_freshness_invalid: a rule without a freshness horizon "
                "commits no expirations"
            )
        return
    expected = tuple(
        _expiration(
            item,
            rule=rule,
            reobservations=reobservations,
            evaluation_time=result.evaluation_time,
        )
        for item in sorted(captures, key=lambda item: item.capture_digest.encode("ascii"))
        if item.admission in admitted_kinds
    )
    if result.freshness_expirations != expected:
        raise ValueError(
            "cruxible.claim.evidence_freshness_invalid: expiration vector does not reproduce"
        )


def _capture_current(
    evidence: CaptureVerdictEvidence,
    *,
    rule: ClaimAdjudicationRule,
    evaluation_time: datetime,
    reobservations: tuple[CaptureReobservationEvidence, ...] = (),
) -> bool:
    if evaluation_time < evidence.observed_at:
        return False
    if evidence.source_effective_until is not None and (
        evaluation_time >= evidence.source_effective_until
    ):
        return False
    freshest, _by = _freshest_observation(evidence, reobservations, evaluation_time)
    if rule.max_evidence_age is not None and evaluation_time >= freshest + timedelta(
        microseconds=rule.max_evidence_age.microseconds
    ):
        return False
    if _replay_required(rule, evidence) and not evidence.current_replay_available:
        return False
    return True


def evaluate_claim_verdict(
    *,
    claim_statement_digest: str,
    rule: ClaimAdjudicationRule,
    evaluation_time: datetime,
    captures: tuple[CaptureVerdictEvidence, ...],
    attestations: tuple[ClaimAttestationEvidence, ...],
    providers: Mapping[str, ProviderAny],
    claim_effective_from: datetime | None = None,
    claim_effective_until: datetime | None = None,
    referent_current: bool = True,
    resolved_authority_basis: tuple[str, ...] = (),
    reobservations: tuple[CaptureReobservationEvidence, ...] = (),
) -> ClaimVerdictResult:
    """Compute one replayable verdict from current evidence and resolved authority.

    ``resolved_authority_basis`` must already have been revalidated at
    ``evaluation_time`` and the evaluated accepted coordinate. Historical
    verdict output is never a valid input to this parameter.

    ``reobservations`` are the recorded re-observations of content the Claim
    cites: a cited Capture is as fresh as its latest one recorded by
    ``evaluation_time``. None leaves every verdict exactly as before.
    """

    Sha256Value.from_tagged(claim_statement_digest)
    if evaluation_time.tzinfo is None or evaluation_time.utcoffset() is None:
        raise ValueError("Claim verdict evaluation time must be timezone-aware")
    _require_unique_evidence_digests(captures, attestations)
    if resolved_authority_basis != tuple(sorted(set(resolved_authority_basis))):
        raise ValueError("Claim authority basis must be sorted and unique")
    rule_digest = claim_adjudication_rule_digest(rule)
    # Which admissions count as support: rule v2 also counts the origin.
    admitted_kinds = _admitted_kinds(rule)
    before_claim_interval = (
        claim_effective_from is not None and evaluation_time < claim_effective_from
    )
    after_claim_interval = (
        claim_effective_until is not None and evaluation_time >= claim_effective_until
    )

    current_captures = tuple(
        item
        for item in captures
        if _capture_current(
            item, rule=rule, evaluation_time=evaluation_time, reobservations=reobservations
        )
        and (not rule.shell_sensitive or referent_current)
    )
    current_attestations = tuple(
        item
        for item in attestations
        if item.statement.observed_at <= evaluation_time
        and (item.statement.valid_until is None or evaluation_time < item.statement.valid_until)
        and (not rule.shell_sensitive or item.current)
    )
    admitted_capture_digests = {
        item.capture_digest for item in current_captures if item.admission in admitted_kinds
    }
    started_admitted_capture_digests = {
        item.capture_digest
        for item in captures
        if item.admission in admitted_kinds and item.observed_at <= evaluation_time
    }

    def attestation_has_relevant_captures(item: ClaimAttestationEvidence) -> bool:
        cited = set(item.statement.capture_digests)
        return bool(cited) and cited.issubset(admitted_capture_digests)

    support_capture_digests = {
        item.capture_digest for item in current_captures if item.admission in admitted_kinds
    }
    support_attestations = {
        item.attestation_digest
        for item in current_attestations
        if item.statement.stance == "support" and attestation_has_relevant_captures(item)
    }
    contradicting = {
        item.attestation_digest
        for item in current_attestations
        if item.statement.stance == "contradict" and attestation_has_relevant_captures(item)
    }
    support = support_capture_digests | support_attestations
    all_support = {item.capture_digest for item in captures if item.admission in admitted_kinds} | {
        item.attestation_digest for item in attestations if item.statement.stance == "support"
    }
    all_contradicting = {
        item.attestation_digest for item in attestations if item.statement.stance == "contradict"
    }
    all_unsure = {
        item.attestation_digest for item in attestations if item.statement.stance == "unsure"
    }
    all_components = evidence_control_components(
        current_captures,
        current_attestations,
        providers=providers,
    )

    def independent_count(evidence: set[str]) -> int:
        return sum(bool(evidence.intersection(item.evidence_digests)) for item in all_components)

    support_satisfies = independent_count(support) >= rule.minimum_supporting_control_domains
    contradict_satisfies = (
        independent_count(contradicting) >= rule.minimum_contradicting_control_domains
    )
    if before_claim_interval:
        verdict: EvidenceRelativeClaimVerdict = "uncovered"
    elif after_claim_interval:
        verdict = "stale"
    elif support_satisfies and contradict_satisfies:
        verdict = (
            "contradicted" if rule.conflict_behavior == "contradiction_precedence" else "unresolved"
        )
    elif contradict_satisfies:
        verdict = "contradicted"
    elif support_satisfies or resolved_authority_basis:
        verdict = "supported"
    elif rule.max_evidence_age is not None and any(
        item.admission in admitted_kinds
        and item.observed_at <= evaluation_time
        and evaluation_time
        >= _freshest_observation(item, reobservations, evaluation_time)[0]
        + timedelta(microseconds=rule.max_evidence_age.microseconds)
        and (item.source_effective_until is None or evaluation_time < item.source_effective_until)
        and (not _replay_required(rule, item) or item.current_replay_available)
        and (not rule.shell_sensitive or referent_current)
        for item in captures
    ):
        verdict = "stale_evidence"
    elif captures or attestations:
        any_potentially_supporting = any(
            item.admission in admitted_kinds for item in captures
        ) or any(item.statement.stance != "unsure" for item in attestations)
        any_started_potential = any(
            item.observed_at <= evaluation_time and item.admission in admitted_kinds
            for item in captures
        ) or any(
            item.statement.observed_at <= evaluation_time
            and item.statement.stance != "unsure"
            and bool(item.statement.capture_digests)
            and set(item.statement.capture_digests).issubset(started_admitted_capture_digests)
            for item in attestations
        )
        any_current_potential = bool(support or contradicting)
        verdict = (
            "stale"
            if any_potentially_supporting and any_started_potential and not any_current_potential
            else "uncovered"
        )
    else:
        verdict = "uncovered"
    basis = {item.basis_kind for item in current_captures if item.capture_digest in support}
    if support_attestations or contradicting:
        basis.add("signature_verified")
    if resolved_authority_basis:
        basis.add("authority_ruled")
    provenance = {
        item.provenance_grade for item in current_captures if item.capture_digest in support
    }
    epistemic = {
        item.epistemic_grade for item in current_captures if item.capture_digest in support
    }
    currency: EvidenceCurrency = (
        "not_applicable"
        if before_claim_interval
        else ("stale" if verdict in {"stale", "stale_evidence"} else "current")
    )
    result = ClaimVerdictResult(
        claim_statement_digest=claim_statement_digest,
        adjudication_rule_digest=rule_digest,
        evaluation_time=evaluation_time,
        verdict=verdict,
        currency=currency,
        basis_kinds=tuple(sorted(basis)),
        authority_basis=resolved_authority_basis,
        provenance_grades=tuple(sorted(provenance)),
        epistemic_grades=tuple(sorted(epistemic)),
        supporting_evidence_digests=tuple(sorted(all_support)),
        contradicting_evidence_digests=tuple(sorted(all_contradicting)),
        unsure_evidence_digests=tuple(sorted(all_unsure)),
        control_components=all_components,
        freshness_expirations=(
            ()
            if rule.max_evidence_age is None
            else tuple(
                _expiration(
                    item,
                    rule=rule,
                    reobservations=reobservations,
                    evaluation_time=evaluation_time,
                )
                for item in sorted(captures, key=lambda item: item.capture_digest.encode("ascii"))
                if item.admission in admitted_kinds
            )
        ),
    )
    verify_claim_verdict_freshness(
        result, rule=rule, captures=captures, reobservations=reobservations
    )
    return result


__all__ = [
    "CaptureReobservationEvidence",
    "CaptureVerdictEvidence",
    "ClaimAdjudicationRule",
    "ClaimVerdictResult",
    "EvidenceBasisKind",
    "EvidenceControlComponent",
    "EvidenceCurrency",
    "EvidenceEpistemicGrade",
    "EvidenceProvenanceGrade",
    "EvidenceRelativeClaimVerdictV1",
    "EvidenceRelativeClaimVerdict",
    "EvidenceFreshnessExpiration",
    "reported_claim_verdict",
    "ObservationTrustGrade",
    "claim_adjudication_rule",
    "claim_adjudication_rule_digest",
    "evaluate_claim_verdict",
    "evidence_control_components",
    "observation_trust_grade",
    "verify_claim_verdict_freshness",
]
