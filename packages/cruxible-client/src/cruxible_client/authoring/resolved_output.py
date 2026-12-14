"""Typed resolved authoring definitions with per-value attribution and policy/authority deltas.

Provides one uniform ``ResolvedAuthoringMap`` contract across:
- Dry-run transaction plans (``with cx.tx(..., dry_run=True) as preview:``)
- Proposal reviews (``cx.proposal(pid).review()``)
- Accepted transaction receipts pinned to ``tx.receipt.accepted_coordinate``

Designed around the :class:`ResolvedAuthoringDefinition` protocol so later
workstreams (e.g., W3C-1 pipelines, Lines, and Mandates) can register additional
resolved definition types in ``.resolved`` without breaking W4A callers.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal, Protocol, cast, runtime_checkable

from cruxible_client.authoring.approval import ReviewedProposal
from cruxible_client.authoring.schema import SubjectSchemaCompilation
from cruxible_client.contracts._provider_shared import (
    ProviderCasSourcePin,
    ProviderCasWheelPin,
)
from cruxible_client.contracts.artifacts import ArtifactIdentity, ArtifactLifecycle
from cruxible_client.contracts.authoring.inputs import lower_authoring_input
from cruxible_client.contracts.authoring.models import SubjectKindAuthoringPayload
from cruxible_client.contracts.claim_type_inputs import (
    ValueOrigin,
    format_human_iso_duration,
    infer_claim_type_baseline_attribution,
    infer_subject_kind_baseline_attribution,
)
from cruxible_client.contracts.claim_type_structure import HistoricalClaimRole
from cruxible_client.contracts.claim_types import (
    ClaimAttestationConsequencePolicy,
    ClaimEvidenceFreshness,
    ClaimInverse,
    ClaimPrecedence,
    ClaimType,
    ClaimTypeMemberDescription,
    EvidenceRequirement,
    RevisionEvidence,
    claim_type_digest,
)
from cruxible_client.contracts.identity_normalizers import NoneNormalizer
from cruxible_client.contracts.policies import (
    ClaimAdmissionPolicy,
    ClaimEvidenceAdmissionPolicy,
    ClaimResolutionPolicy,
    ClaimVerdict,
    CorroborationRequirement,
    FreezeRequirement,
)
from cruxible_client.contracts.procedure_mandates import (
    ProcedureMandate,
    procedure_mandate_digest,
)
from cruxible_client.contracts.procedures.artifacts import (
    ProcedureArtifact,
    procedure_artifact_digest,
)
from cruxible_client.contracts.procedures.claims import ClaimsNode
from cruxible_client.contracts.procedures.line_specs import (
    LineSpec,
    line_spec_digest,
)
from cruxible_client.contracts.projection import AcceptedCoordinate
from cruxible_client.contracts.providers import (
    NamedProviderBuild,
    provider_digest,
)
from cruxible_client.contracts.public_names import public_name
from cruxible_client.contracts.shapes import FieldType
from cruxible_client.contracts.subject_kinds import (
    SubjectKeyRule,
    SubjectKind,
    SubjectKindIdentityRule,
    SubjectKindKeys,
    SubjectKindMinted,
    subject_kind_digest,
)

if TYPE_CHECKING:
    from cruxible_client.authoring.pipeline import Pipeline
    from cruxible_client.authoring.pipeline_staging import (
        LineGrantPreview,
        ResolvedPipelineCode,
    )
    from cruxible_client.authoring.sdk import Cruxible
    from cruxible_client.contracts._root import ProposalReview
    from cruxible_client.contracts.artifacts import ArtifactPin
    from cruxible_client.contracts.canonical_forms import CanonicalTransform
    from cruxible_client.contracts.write import WriteDefinitionInput

ResolvedAuthoringAction = Literal["created", "revised", "unchanged", "retired"]
PolicyDeltaCategory = Literal[
    "scope",
    "evidence",
    "freshness",
    "resolution",
    "precedence",
    "admission",
    "roles",
    "attestation",
    "completeness",
    "inverse",
    "canonical_form",
    "sensitivity",
    "authority",
    "expiry",
    "code",
    "bindings",
    "targets",
    "subject_creation",
    "procedure",
]


@dataclass(frozen=True)
class PolicyAuthorityDelta:
    """One policy or authority change between a predecessor and candidate definition."""

    target: str
    field: str
    category: PolicyDeltaCategory
    before: Any
    after: Any
    summary: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "target": self.target,
            "field": self.field,
            "category": self.category,
            "before": self.before,
            "after": self.after,
            "summary": self.summary,
        }


@runtime_checkable
class ResolvedAuthoringDefinition(Protocol):
    """Uniform protocol for any resolved authoring artifact in ``.resolved``."""

    @property
    def kind(self) -> str: ...

    @property
    def name(self) -> str: ...

    @property
    def identity(self) -> str: ...

    @property
    def action(self) -> ResolvedAuthoringAction: ...

    @property
    def coordinate(self) -> AcceptedCoordinate | None: ...

    @property
    def base_coordinate(self) -> AcceptedCoordinate | None: ...

    @property
    def attribution(self) -> Mapping[str, ValueOrigin]: ...

    @property
    def policy_deltas(self) -> tuple[PolicyAuthorityDelta, ...]: ...

    def with_coordinate(
        self,
        coordinate: AcceptedCoordinate | None,
        *,
        base_coordinate: AcceptedCoordinate | None = None,
    ) -> ResolvedAuthoringDefinition: ...

    def to_dict(self) -> dict[str, Any]: ...


def _fmt_duration(duration: Any) -> str | None:
    if duration is None:
        return None
    return format_human_iso_duration(int(duration.microseconds))


def _non_self_contracts(policy: ClaimEvidenceAdmissionPolicy) -> tuple[str, ...]:
    from cruxible_client.contracts.captures import (
        COORDINATOR_SELF_SOURCE_CONTRACT_ID,
        DIRECT_SELF_ASSERTED_CONTRACT_ID,
    )

    own = {COORDINATOR_SELF_SOURCE_CONTRACT_ID, DIRECT_SELF_ASSERTED_CONTRACT_ID}
    names = {
        public_name(item.target.name)
        for rule in policy.rules
        for item in rule.capture_contracts
        if item.target.name not in own
    }
    return tuple(sorted(names, key=lambda item: item.encode("utf-8")))


def _summarize_evidence_policy(policy: ClaimEvidenceAdmissionPolicy) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for rule in policy.rules:
        rows.append(
            {
                "rule_id": rule.rule_id,
                "claim_roles": list(rule.claim_roles),
                "capture_contracts": [
                    {
                        "contract": public_name(item.target.name),
                        "logical_sources": list(item.logical_sources),
                    }
                    for item in rule.capture_contracts
                ],
                "capture_contract_families": list(rule.capture_contract_families),
                "admission": rule.admission,
                "subject_binding": rule.subject_binding,
                "attestation_requirement": rule.attestation_requirement,
            }
        )
    return rows


def compute_claim_type_policy_deltas(
    before: ClaimType | None,
    after: ClaimType,
) -> tuple[PolicyAuthorityDelta, ...]:
    """Compute granular before->after policy and authority deltas for a ClaimType revision."""
    if before is None:
        return ()
    target = after.predicate
    deltas: list[PolicyAuthorityDelta] = []

    def _check(
        field_name: str,
        category: PolicyDeltaCategory,
        old_val: Any,
        new_val: Any,
    ) -> None:
        if old_val != new_val:
            deltas.append(
                PolicyAuthorityDelta(
                    target=target,
                    field=field_name,
                    category=category,
                    before=old_val,
                    after=new_val,
                    summary=f"{target} {field_name}: {old_val!r} -> {new_val!r}",
                )
            )

    _check(
        "allowed_subject_kinds",
        "scope",
        before.allowed_subject_kinds,
        after.allowed_subject_kinds,
    )
    _check("permitted_roles", "roles", before.permitted_roles, after.permitted_roles)
    _check("default_role", "roles", before.default_role, after.default_role)
    _check(
        "evidence_requirement",
        "evidence",
        before.evidence_requirement,
        after.evidence_requirement,
    )
    _check("revision_evidence", "evidence", before.revision_evidence, after.revision_evidence)
    if before.evidence_admission_policy != after.evidence_admission_policy:
        _check(
            "evidence_admission_policy",
            "evidence",
            _summarize_evidence_policy(before.evidence_admission_policy),
            _summarize_evidence_policy(after.evidence_admission_policy),
        )
    _check(
        "evidence_stale_after",
        "freshness",
        _fmt_duration(
            None if before.evidence_freshness is None else before.evidence_freshness.stale_after
        ),
        _fmt_duration(
            None if after.evidence_freshness is None else after.evidence_freshness.stale_after
        ),
    )
    _check(
        "unsure_hold_for",
        "freshness",
        _fmt_duration(before.unsure_hold_for),
        _fmt_duration(after.unsure_hold_for),
    )
    _check(
        "resolution_policy.conflict_result",
        "resolution",
        before.resolution_policy.conflict_result,
        after.resolution_policy.conflict_result,
    )
    _check(
        "resolution_policy.eligible_verdicts",
        "resolution",
        before.resolution_policy.eligible_verdicts,
        after.resolution_policy.eligible_verdicts,
    )
    _check(
        "resolution_policy.required_basis_kinds",
        "resolution",
        before.resolution_policy.required_basis_kinds,
        after.resolution_policy.required_basis_kinds,
    )
    _check(
        "resolution_policy.require_current",
        "resolution",
        before.resolution_policy.require_current,
        after.resolution_policy.require_current,
    )
    _check(
        "resolution_policy.selector",
        "resolution",
        before.resolution_policy.selector,
        after.resolution_policy.selector,
    )
    _check(
        "precedence.roles",
        "precedence",
        before.precedence.roles,
        after.precedence.roles,
    )
    _check(
        "precedence.revisable_by_procedures",
        "precedence",
        before.precedence.revisable_by_procedures,
        after.precedence.revisable_by_procedures,
    )
    if (
        before.admission_policy.corroboration_requirements
        != after.admission_policy.corroboration_requirements
    ):
        _check(
            "admission_policy.corroboration_requirements",
            "admission",
            [r.model_dump(mode="json") for r in before.admission_policy.corroboration_requirements],
            [r.model_dump(mode="json") for r in after.admission_policy.corroboration_requirements],
        )
    if before.admission_policy.freeze_requirements != after.admission_policy.freeze_requirements:
        _check(
            "admission_policy.freeze_requirements",
            "admission",
            [r.model_dump(mode="json") for r in before.admission_policy.freeze_requirements],
            [r.model_dump(mode="json") for r in after.admission_policy.freeze_requirements],
        )
    if before.attestation_consequence_policy != after.attestation_consequence_policy:
        _check(
            "attestation_consequence_policy",
            "attestation",
            None
            if before.attestation_consequence_policy is None
            else before.attestation_consequence_policy.model_dump(mode="json"),
            None
            if after.attestation_consequence_policy is None
            else after.attestation_consequence_policy.model_dump(mode="json"),
        )
    _check(
        "requires_complete_input",
        "completeness",
        before.requires_complete_input,
        after.requires_complete_input,
    )
    _check(
        "incomplete_fallback",
        "completeness",
        before.incomplete_fallback,
        after.incomplete_fallback,
    )
    if before.inverse != after.inverse:
        _check(
            "inverse",
            "inverse",
            None if before.inverse is None else before.inverse.model_dump(mode="json"),
            None if after.inverse is None else after.inverse.model_dump(mode="json"),
        )
    _check("canonical_form", "canonical_form", before.canonical_form, after.canonical_form)
    _check(
        "referent_sensitivity",
        "sensitivity",
        before.referent_sensitivity,
        after.referent_sensitivity,
    )
    return tuple(deltas)


@dataclass(frozen=True)
class ResolvedClaimType:
    """Complete resolved ClaimType definition with per-value origin attribution."""

    claim_type: ClaimType
    action: ResolvedAuthoringAction
    attribution: Mapping[str, ValueOrigin]
    coordinate: AcceptedCoordinate | None = None
    base_coordinate: AcceptedCoordinate | None = None
    predecessor: ClaimType | None = None
    policy_deltas: tuple[PolicyAuthorityDelta, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.attribution, MappingProxyType):
            object.__setattr__(self, "attribution", MappingProxyType(dict(self.attribution)))

    @property
    def kind(self) -> Literal["claim_type"]:
        return "claim_type"

    @property
    def name(self) -> str:
        return self.claim_type.predicate

    @property
    def predicate(self) -> str:
        return self.claim_type.predicate

    @property
    def identity(self) -> str:
        return self.claim_type.identity.qualified

    @property
    def digest(self) -> str:
        return claim_type_digest(self.claim_type).tagged

    @property
    def allowed_subject_kinds(self) -> tuple[str, ...]:
        return self.claim_type.allowed_subject_kinds

    @property
    def value(self) -> FieldType:
        return self.claim_type.value

    @property
    def cardinality(self) -> Literal["one", "many"]:
        return self.claim_type.cardinality

    @property
    def permitted_roles(self) -> tuple[HistoricalClaimRole, ...]:
        return self.claim_type.permitted_roles

    @property
    def default_role(self) -> HistoricalClaimRole | None:
        return self.claim_type.default_role

    @property
    def referent_sensitivity(self) -> Literal["identity", "shell"]:
        return self.claim_type.referent_sensitivity

    @property
    def evidence_requirement(self) -> EvidenceRequirement:
        return self.claim_type.evidence_requirement

    @property
    def revision_evidence(self) -> RevisionEvidence:
        return self.claim_type.revision_evidence

    @property
    def evidence_admission_policy(self) -> ClaimEvidenceAdmissionPolicy:
        return self.claim_type.evidence_admission_policy

    @property
    def contracts(self) -> tuple[str, ...]:
        return _non_self_contracts(self.claim_type.evidence_admission_policy)

    @property
    def admission_policy(self) -> ClaimAdmissionPolicy:
        return self.claim_type.admission_policy

    @property
    def corroboration_requirements(self) -> tuple[CorroborationRequirement, ...]:
        return self.claim_type.admission_policy.corroboration_requirements

    @property
    def freeze_requirements(self) -> tuple[FreezeRequirement, ...]:
        return self.claim_type.admission_policy.freeze_requirements

    @property
    def resolution_policy(self) -> ClaimResolutionPolicy:
        return self.claim_type.resolution_policy

    @property
    def conflict_result(self) -> Literal["unresolved", "refuse"]:
        return self.claim_type.resolution_policy.conflict_result

    @property
    def eligible_verdicts(self) -> tuple[ClaimVerdict, ...]:
        return self.claim_type.resolution_policy.eligible_verdicts

    @property
    def required_basis_kinds(self) -> tuple[str, ...]:
        return self.claim_type.resolution_policy.required_basis_kinds

    @property
    def require_current(self) -> bool:
        return self.claim_type.resolution_policy.require_current

    @property
    def selector(self) -> Literal["all", "only_contender"]:
        return self.claim_type.resolution_policy.selector

    @property
    def precedence(self) -> ClaimPrecedence:
        return self.claim_type.precedence

    @property
    def evidence_freshness(self) -> ClaimEvidenceFreshness | None:
        return self.claim_type.evidence_freshness

    @property
    def evidence_stale_after(self) -> str | None:
        freshness = self.claim_type.evidence_freshness
        return None if freshness is None else _fmt_duration(freshness.stale_after)

    @property
    def attestation_consequence_policy(self) -> ClaimAttestationConsequencePolicy | None:
        return self.claim_type.attestation_consequence_policy

    @property
    def unsure_hold_for(self) -> str | None:
        return _fmt_duration(self.claim_type.unsure_hold_for)

    @property
    def canonical_form(self) -> tuple[CanonicalTransform, ...]:
        return self.claim_type.canonical_form

    @property
    def description(self) -> str | None:
        return self.claim_type.description

    @property
    def member_descriptions(self) -> tuple[ClaimTypeMemberDescription, ...]:
        return self.claim_type.member_descriptions

    @property
    def inverse(self) -> ClaimInverse | None:
        return self.claim_type.inverse

    @property
    def requires_complete_input(self) -> tuple[str | bool, ...]:
        return self.claim_type.requires_complete_input

    @property
    def incomplete_fallback(self) -> str | bool | None:
        return self.claim_type.incomplete_fallback

    @property
    def pins(self) -> tuple[ArtifactPin, ...]:
        return self.claim_type.pins

    def with_coordinate(
        self,
        coordinate: AcceptedCoordinate | None,
        *,
        base_coordinate: AcceptedCoordinate | None = None,
    ) -> ResolvedClaimType:
        return ResolvedClaimType(
            claim_type=self.claim_type,
            action=self.action,
            attribution=self.attribution,
            coordinate=coordinate,
            base_coordinate=(
                base_coordinate if base_coordinate is not None else self.base_coordinate
            ),
            predecessor=self.predecessor,
            policy_deltas=self.policy_deltas,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "identity": self.identity,
            "predicate": self.predicate,
            "action": self.action,
            "digest": self.digest,
            "coordinate": (
                None if self.coordinate is None else self.coordinate.model_dump(mode="json")
            ),
            "base_coordinate": (
                None
                if self.base_coordinate is None
                else self.base_coordinate.model_dump(mode="json")
            ),
            "evidence_stale_after": self.evidence_stale_after,
            "conflict_result": self.conflict_result,
            "definition": self.claim_type.model_dump(mode="json"),
            "attribution": dict(self.attribution),
            "policy_deltas": [delta.to_dict() for delta in self.policy_deltas],
        }


@dataclass(frozen=True)
class ResolvedSubjectKind:
    """Complete resolved SubjectKind definition with per-value origin attribution."""

    artifact: SubjectKind
    action: ResolvedAuthoringAction
    attribution: Mapping[str, ValueOrigin]
    coordinate: AcceptedCoordinate | None = None
    base_coordinate: AcceptedCoordinate | None = None
    predecessor: SubjectKind | None = None
    policy_deltas: tuple[PolicyAuthorityDelta, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.attribution, MappingProxyType):
            object.__setattr__(self, "attribution", MappingProxyType(dict(self.attribution)))

    @property
    def kind(self) -> Literal["subject_kind"]:
        return "subject_kind"

    @property
    def name(self) -> str:
        return self.artifact.subject_kind

    @property
    def subject_kind(self) -> str:
        return self.artifact.subject_kind

    @property
    def identity(self) -> str:
        return self.artifact.identity.qualified

    @property
    def digest(self) -> str:
        return subject_kind_digest(self.artifact).tagged

    @property
    def description(self) -> str | None:
        return self.artifact.description

    @property
    def identity_rule(self) -> SubjectKindIdentityRule:
        return self.artifact.identity_rule

    @property
    def keys(self) -> tuple[str, ...]:
        return self.artifact.keys

    @property
    def minted(self) -> bool:
        return self.artifact.minted

    @property
    def uniqueness(self) -> Literal["unique", "hint"] | None:
        rule = self.artifact.identity_rule
        return rule.uniqueness if isinstance(rule, SubjectKindKeys) else None

    def with_coordinate(
        self,
        coordinate: AcceptedCoordinate | None,
        *,
        base_coordinate: AcceptedCoordinate | None = None,
    ) -> ResolvedSubjectKind:
        return ResolvedSubjectKind(
            artifact=self.artifact,
            action=self.action,
            attribution=self.attribution,
            coordinate=coordinate,
            base_coordinate=(
                base_coordinate if base_coordinate is not None else self.base_coordinate
            ),
            predecessor=self.predecessor,
            policy_deltas=self.policy_deltas,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "identity": self.identity,
            "subject_kind": self.subject_kind,
            "action": self.action,
            "digest": self.digest,
            "coordinate": (
                None if self.coordinate is None else self.coordinate.model_dump(mode="json")
            ),
            "base_coordinate": (
                None
                if self.base_coordinate is None
                else self.base_coordinate.model_dump(mode="json")
            ),
            "definition": self.artifact.model_dump(mode="json"),
            "attribution": dict(self.attribution),
        }


def _procedure_targets_and_predicates(
    artifact: ProcedureArtifact,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    targets: set[str] = set()
    predicates: set[str] = set()
    for node in artifact.definition.nodes:
        if isinstance(node, ClaimsNode):
            for grp in node.target_groups():
                targets.add(grp.subject.kind)
                for tpl in grp.claims:
                    predicates.add(tpl.claim_type.target.name)
    return tuple(sorted(targets)), tuple(sorted(predicates))


def _summarize_line_bindings(line: LineSpec) -> dict[str, str]:
    return {
        slot: f"{binding.build.target.name}#{binding.operation}"
        for slot, binding in sorted(line.bindings.items())
    }


def _summarize_mandate_scope(mandate: ProcedureMandate) -> tuple[dict[str, Any], ...]:
    rows: list[dict[str, Any]] = []
    for item in mandate.scope:
        entry: dict[str, Any] = {
            "claim_type": item.claim_type.target.name,
            "changes": item.changes.model_dump(mode="json"),
        }
        if item.value is not None:
            entry["value"] = item.value.model_dump(mode="json")
        rows.append(entry)
    return tuple(rows)


def compute_procedure_policy_deltas(
    before: ProcedureArtifact | None,
    after: ProcedureArtifact,
) -> tuple[PolicyAuthorityDelta, ...]:
    """Compute granular before->after deltas for a Procedure revision."""
    if before is None:
        return ()
    target = after.identity.qualified
    deltas: list[PolicyAuthorityDelta] = []
    if before.activation_policy != after.activation_policy:
        deltas.append(
            PolicyAuthorityDelta(
                target=target,
                field="activation_policy",
                category="procedure",
                before=before.activation_policy,
                after=after.activation_policy,
                summary=(
                    f"{target} activation_policy: "
                    f"{before.activation_policy!r} -> {after.activation_policy!r}"
                ),
            )
        )
    before_targets, before_preds = _procedure_targets_and_predicates(before)
    after_targets, after_preds = _procedure_targets_and_predicates(after)
    if before_targets != after_targets:
        deltas.append(
            PolicyAuthorityDelta(
                target=target,
                field="targets",
                category="targets",
                before=before_targets,
                after=after_targets,
                summary=f"{target} targets: {before_targets!r} -> {after_targets!r}",
            )
        )
    if before_preds != after_preds:
        deltas.append(
            PolicyAuthorityDelta(
                target=target,
                field="predicates",
                category="targets",
                before=before_preds,
                after=after_preds,
                summary=f"{target} predicates: {before_preds!r} -> {after_preds!r}",
            )
        )
    if before.definition_digest != after.definition_digest:
        deltas.append(
            PolicyAuthorityDelta(
                target=target,
                field="definition_digest",
                category="procedure",
                before=before.definition_digest,
                after=after.definition_digest,
                summary=(
                    f"{target} definition_digest: "
                    f"{before.definition_digest[:19]} -> {after.definition_digest[:19]}"
                ),
            )
        )
    return tuple(deltas)


def compute_provider_policy_deltas(
    before: NamedProviderBuild | None,
    after: NamedProviderBuild,
    *,
    previous_source_digest: str | None = None,
    previous_wheel_digest: str | None = None,
) -> tuple[PolicyAuthorityDelta, ...]:
    """Compute granular before->after code/wheel/source deltas for a Provider build revision."""
    target = f"Provider:{after.provider_name}"
    deltas: list[PolicyAuthorityDelta] = []
    after_dist = after.runtime_artifact.distribution
    before_dist = None if before is None else before.runtime_artifact.distribution

    if isinstance(after_dist, ProviderCasWheelPin):
        prior_wheel = (
            before_dist.sha256
            if isinstance(before_dist, ProviderCasWheelPin)
            else (previous_wheel_digest if before is None else None)
        )
        if prior_wheel is not None and prior_wheel != after_dist.sha256:
            deltas.append(
                PolicyAuthorityDelta(
                    target=target,
                    field="wheel_digest",
                    category="code",
                    before=prior_wheel,
                    after=after_dist.sha256,
                    summary=(
                        f"{target} wheel_digest: {prior_wheel[:19]} -> {after_dist.sha256[:19]}"
                    ),
                )
            )
        prior_supplied_src = (
            before_dist.source_sha256
            if isinstance(before_dist, ProviderCasWheelPin)
            else (previous_source_digest if before is None else None)
        )
        is_known_revision = before is not None or previous_wheel_digest is not None
        if prior_supplied_src != after_dist.source_sha256 and (
            prior_supplied_src is not None
            or (after_dist.source_sha256 is not None and is_known_revision)
        ):
            deltas.append(
                PolicyAuthorityDelta(
                    target=target,
                    field="source_digest",
                    category="code",
                    before=prior_supplied_src,
                    after=after_dist.source_sha256,
                    summary=(
                        f"{target} source_digest: "
                        f"{(prior_supplied_src or 'none')[:19]} -> "
                        f"{(after_dist.source_sha256 or 'none')[:19]}"
                    ),
                )
            )
    else:
        prior_src = previous_source_digest if before is None else before.source_digest
        if prior_src is not None and prior_src != after.source_digest:
            deltas.append(
                PolicyAuthorityDelta(
                    target=target,
                    field="source_digest",
                    category="code",
                    before=prior_src,
                    after=after.source_digest,
                    summary=(
                        f"{target} source_digest: "
                        f"{prior_src[:19]} -> {(after.source_digest or '')[:19]}"
                    ),
                )
            )
    if before is not None and before.artifact_format != after.artifact_format:
        deltas.append(
            PolicyAuthorityDelta(
                target=target,
                field="artifact_format",
                category="code",
                before=before.artifact_format,
                after=after.artifact_format,
                summary=(
                    f"{target} artifact_format: "
                    f"{before.artifact_format!r} -> {after.artifact_format!r}"
                ),
            )
        )
    return tuple(deltas)


def compute_line_policy_deltas(
    before: LineSpec | None,
    after: LineSpec,
) -> tuple[PolicyAuthorityDelta, ...]:
    """Compute granular before->after authority, binding, and parameter deltas for a Line."""
    if before is None:
        return ()
    target = after.identity.qualified
    deltas: list[PolicyAuthorityDelta] = []
    if before.max_authority != after.max_authority:
        deltas.append(
            PolicyAuthorityDelta(
                target=target,
                field="max_authority",
                category="authority",
                before=before.max_authority,
                after=after.max_authority,
                summary=(
                    f"{target} max_authority: {before.max_authority!r} -> {after.max_authority!r}"
                ),
            )
        )
    if before.procedure.artifact_digest != after.procedure.artifact_digest:
        deltas.append(
            PolicyAuthorityDelta(
                target=target,
                field="procedure",
                category="procedure",
                before=before.procedure.artifact_digest,
                after=after.procedure.artifact_digest,
                summary=(
                    f"{target} procedure pin: "
                    f"{before.procedure.artifact_digest[:19]} -> "
                    f"{after.procedure.artifact_digest[:19]}"
                ),
            )
        )
    before_bindings = _summarize_line_bindings(before)
    after_bindings = _summarize_line_bindings(after)
    if before_bindings != after_bindings:
        deltas.append(
            PolicyAuthorityDelta(
                target=target,
                field="bindings",
                category="bindings",
                before=before_bindings,
                after=after_bindings,
                summary=f"{target} bindings: {before_bindings!r} -> {after_bindings!r}",
            )
        )
    if before.parameters != after.parameters:
        deltas.append(
            PolicyAuthorityDelta(
                target=target,
                field="parameters",
                category="bindings",
                before=before.parameters,
                after=after.parameters,
                summary=f"{target} parameters: {before.parameters!r} -> {after.parameters!r}",
            )
        )
    return tuple(deltas)


def compute_mandate_policy_deltas(
    before: ProcedureMandate | None,
    after: ProcedureMandate,
) -> tuple[PolicyAuthorityDelta, ...]:
    """Compute granular before->after authority, expiry, scope, and creation deltas."""
    if before is None:
        return ()
    target = after.identity.qualified
    deltas: list[PolicyAuthorityDelta] = []
    if before.grants != after.grants:
        deltas.append(
            PolicyAuthorityDelta(
                target=target,
                field="grants",
                category="authority",
                before=before.grants,
                after=after.grants,
                summary=f"{target} grants: {before.grants!r} -> {after.grants!r}",
            )
        )
    if before.expires_at != after.expires_at:
        deltas.append(
            PolicyAuthorityDelta(
                target=target,
                field="expires_at",
                category="expiry",
                before=before.expires_at.isoformat(),
                after=after.expires_at.isoformat(),
                summary=(
                    f"{target} expires_at: "
                    f"{before.expires_at.isoformat()} -> {after.expires_at.isoformat()}"
                ),
            )
        )
    if before.valid_from != after.valid_from:
        deltas.append(
            PolicyAuthorityDelta(
                target=target,
                field="valid_from",
                category="expiry",
                before=before.valid_from.isoformat(),
                after=after.valid_from.isoformat(),
                summary=(
                    f"{target} valid_from: "
                    f"{before.valid_from.isoformat()} -> {after.valid_from.isoformat()}"
                ),
            )
        )
    before_scope = _summarize_mandate_scope(before)
    after_scope = _summarize_mandate_scope(after)
    if before_scope != after_scope:
        deltas.append(
            PolicyAuthorityDelta(
                target=target,
                field="scope",
                category="scope",
                before=before_scope,
                after=after_scope,
                summary=(
                    f"{target} scope changed ({len(before_scope)} -> {len(after_scope)} entries)"
                ),
            )
        )
    if before.namespace != after.namespace:
        deltas.append(
            PolicyAuthorityDelta(
                target=target,
                field="namespace",
                category="scope",
                before=before.namespace,
                after=after.namespace,
                summary=f"{target} namespace: {before.namespace!r} -> {after.namespace!r}",
            )
        )
    if before.subject_creation != after.subject_creation:
        deltas.append(
            PolicyAuthorityDelta(
                target=target,
                field="subject_creation",
                category="subject_creation",
                before=before.subject_creation,
                after=after.subject_creation,
                summary=(
                    f"{target} subject_creation: "
                    f"{before.subject_creation!r} -> {after.subject_creation!r}"
                ),
            )
        )
    if before.suspended != after.suspended:
        deltas.append(
            PolicyAuthorityDelta(
                target=target,
                field="suspended",
                category="authority",
                before=before.suspended,
                after=after.suspended,
                summary=f"{target} suspended: {before.suspended!r} -> {after.suspended!r}",
            )
        )
    return tuple(deltas)


@dataclass(frozen=True)
class ResolvedProcedure:
    """Resolved Procedure definition with per-value origin attribution and deltas."""

    name: str
    action: ResolvedAuthoringAction
    attribution: Mapping[str, ValueOrigin]
    artifact: ProcedureArtifact | None = None
    description: str | None = None
    activation_policy: str | None = None
    inputs: tuple[str, ...] = ()
    targets: tuple[str, ...] = ()
    predicates: tuple[str, ...] = ()
    digest: str | None = None
    coordinate: AcceptedCoordinate | None = None
    base_coordinate: AcceptedCoordinate | None = None
    predecessor: ProcedureArtifact | None = None
    policy_deltas: tuple[PolicyAuthorityDelta, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.attribution, MappingProxyType):
            object.__setattr__(self, "attribution", MappingProxyType(dict(self.attribution)))

    @property
    def kind(self) -> Literal["procedure"]:
        return "procedure"

    @property
    def identity(self) -> str:
        return f"Procedure:{self.name}"

    def with_coordinate(
        self,
        coordinate: AcceptedCoordinate | None,
        *,
        base_coordinate: AcceptedCoordinate | None = None,
    ) -> ResolvedProcedure:
        return ResolvedProcedure(
            name=self.name,
            action=self.action,
            attribution=self.attribution,
            artifact=self.artifact,
            description=self.description,
            activation_policy=self.activation_policy,
            inputs=self.inputs,
            targets=self.targets,
            predicates=self.predicates,
            digest=self.digest,
            coordinate=coordinate,
            base_coordinate=(
                base_coordinate if base_coordinate is not None else self.base_coordinate
            ),
            predecessor=self.predecessor,
            policy_deltas=self.policy_deltas,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "identity": self.identity,
            "name": self.name,
            "action": self.action,
            "digest": self.digest,
            "description": self.description,
            "activation_policy": self.activation_policy,
            "inputs": list(self.inputs),
            "targets": list(self.targets),
            "predicates": list(self.predicates),
            "coordinate": (
                None if self.coordinate is None else self.coordinate.model_dump(mode="json")
            ),
            "base_coordinate": (
                None
                if self.base_coordinate is None
                else self.base_coordinate.model_dump(mode="json")
            ),
            "definition": (
                None if self.artifact is None else self.artifact.model_dump(mode="json")
            ),
            "attribution": dict(self.attribution),
            "policy_deltas": [delta.to_dict() for delta in self.policy_deltas],
        }


@dataclass(frozen=True)
class ResolvedProvider:
    """Resolved executable Provider definition with source/wheel pins, attribution, and deltas."""

    provider_name: str
    action: ResolvedAuthoringAction
    attribution: Mapping[str, ValueOrigin]
    build_key: str | None = None
    artifact: NamedProviderBuild | None = None
    artifact_kind: Literal["cas_python", "cas_wheel", "package"] | None = None
    source_digest: str | None = None
    wheel_digest: str | None = None
    filename: str | None = None
    function_name: str | None = None
    requires_admin: bool = False
    digest: str | None = None
    coordinate: AcceptedCoordinate | None = None
    base_coordinate: AcceptedCoordinate | None = None
    predecessor: NamedProviderBuild | None = None
    policy_deltas: tuple[PolicyAuthorityDelta, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.attribution, MappingProxyType):
            object.__setattr__(self, "attribution", MappingProxyType(dict(self.attribution)))

    @property
    def kind(self) -> Literal["provider"]:
        return "provider"

    @property
    def name(self) -> str:
        return self.provider_name

    @property
    def identity(self) -> str:
        if self.build_key:
            return f"Provider:{self.provider_name}/{self.build_key}"
        return f"Provider:{self.provider_name}"

    def with_coordinate(
        self,
        coordinate: AcceptedCoordinate | None,
        *,
        base_coordinate: AcceptedCoordinate | None = None,
    ) -> ResolvedProvider:
        return ResolvedProvider(
            provider_name=self.provider_name,
            action=self.action,
            attribution=self.attribution,
            build_key=self.build_key,
            artifact=self.artifact,
            artifact_kind=self.artifact_kind,
            source_digest=self.source_digest,
            wheel_digest=self.wheel_digest,
            filename=self.filename,
            function_name=self.function_name,
            requires_admin=self.requires_admin,
            digest=self.digest,
            coordinate=coordinate,
            base_coordinate=(
                base_coordinate if base_coordinate is not None else self.base_coordinate
            ),
            predecessor=self.predecessor,
            policy_deltas=self.policy_deltas,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "identity": self.identity,
            "provider_name": self.provider_name,
            "build_key": self.build_key,
            "action": self.action,
            "artifact_kind": self.artifact_kind,
            "source_digest": self.source_digest,
            "wheel_digest": self.wheel_digest,
            "filename": self.filename,
            "function_name": self.function_name,
            "requires_admin": self.requires_admin,
            "digest": self.digest,
            "coordinate": (
                None if self.coordinate is None else self.coordinate.model_dump(mode="json")
            ),
            "base_coordinate": (
                None
                if self.base_coordinate is None
                else self.base_coordinate.model_dump(mode="json")
            ),
            "definition": (
                None if self.artifact is None else self.artifact.model_dump(mode="json")
            ),
            "attribution": dict(self.attribution),
            "policy_deltas": [delta.to_dict() for delta in self.policy_deltas],
        }


@dataclass(frozen=True)
class ResolvedLine:
    """Resolved Line definition with per-value origin attribution and authority/binding deltas."""

    name: str
    procedure_name: str
    action: ResolvedAuthoringAction
    attribution: Mapping[str, ValueOrigin]
    artifact: LineSpec | None = None
    max_authority: Literal["observe", "propose", "settle"] = "propose"
    bindings: Mapping[str, str] = field(default_factory=dict)
    parameters: Mapping[str, Any] = field(default_factory=dict)
    digest: str | None = None
    coordinate: AcceptedCoordinate | None = None
    base_coordinate: AcceptedCoordinate | None = None
    predecessor: LineSpec | None = None
    policy_deltas: tuple[PolicyAuthorityDelta, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.attribution, MappingProxyType):
            object.__setattr__(self, "attribution", MappingProxyType(dict(self.attribution)))
        if not isinstance(self.bindings, MappingProxyType):
            object.__setattr__(self, "bindings", MappingProxyType(dict(self.bindings)))
        if not isinstance(self.parameters, MappingProxyType):
            object.__setattr__(self, "parameters", MappingProxyType(dict(self.parameters)))

    @property
    def kind(self) -> Literal["line"]:
        return "line"

    @property
    def identity(self) -> str:
        return f"Line:{self.name}"

    def with_coordinate(
        self,
        coordinate: AcceptedCoordinate | None,
        *,
        base_coordinate: AcceptedCoordinate | None = None,
    ) -> ResolvedLine:
        return ResolvedLine(
            name=self.name,
            procedure_name=self.procedure_name,
            action=self.action,
            attribution=self.attribution,
            artifact=self.artifact,
            max_authority=self.max_authority,
            bindings=self.bindings,
            parameters=self.parameters,
            digest=self.digest,
            coordinate=coordinate,
            base_coordinate=(
                base_coordinate if base_coordinate is not None else self.base_coordinate
            ),
            predecessor=self.predecessor,
            policy_deltas=self.policy_deltas,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "identity": self.identity,
            "name": self.name,
            "procedure_name": self.procedure_name,
            "action": self.action,
            "max_authority": self.max_authority,
            "bindings": dict(self.bindings),
            "parameters": dict(self.parameters),
            "digest": self.digest,
            "coordinate": (
                None if self.coordinate is None else self.coordinate.model_dump(mode="json")
            ),
            "base_coordinate": (
                None
                if self.base_coordinate is None
                else self.base_coordinate.model_dump(mode="json")
            ),
            "definition": (
                None if self.artifact is None else self.artifact.model_dump(mode="json")
            ),
            "attribution": dict(self.attribution),
            "policy_deltas": [delta.to_dict() for delta in self.policy_deltas],
        }


@dataclass(frozen=True)
class ResolvedProcedureMandate:
    """Resolved ProcedureMandate definition with per-value origin attribution and grant deltas."""

    name: str
    line_name: str
    action: ResolvedAuthoringAction
    attribution: Mapping[str, ValueOrigin]
    artifact: ProcedureMandate | None = None
    grants: Literal["propose", "settle"] = "propose"
    namespace: tuple[str, ...] = ()
    scope: tuple[dict[str, Any], ...] = ()
    subject_creation: tuple[str, ...] = ()
    valid_from: datetime | None = None
    expires: str | None = None
    expires_at: datetime | None = None
    suspended: bool = False
    digest: str | None = None
    coordinate: AcceptedCoordinate | None = None
    base_coordinate: AcceptedCoordinate | None = None
    predecessor: ProcedureMandate | None = None
    policy_deltas: tuple[PolicyAuthorityDelta, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.attribution, MappingProxyType):
            object.__setattr__(self, "attribution", MappingProxyType(dict(self.attribution)))

    @property
    def kind(self) -> Literal["procedure_mandate"]:
        return "procedure_mandate"

    @property
    def identity(self) -> str:
        return f"ProcedureMandate:{self.name}"

    def with_coordinate(
        self,
        coordinate: AcceptedCoordinate | None,
        *,
        base_coordinate: AcceptedCoordinate | None = None,
    ) -> ResolvedProcedureMandate:
        return ResolvedProcedureMandate(
            name=self.name,
            line_name=self.line_name,
            action=self.action,
            attribution=self.attribution,
            artifact=self.artifact,
            grants=self.grants,
            namespace=self.namespace,
            scope=self.scope,
            subject_creation=self.subject_creation,
            valid_from=self.valid_from,
            expires=self.expires,
            expires_at=self.expires_at,
            suspended=self.suspended,
            digest=self.digest,
            coordinate=coordinate,
            base_coordinate=(
                base_coordinate if base_coordinate is not None else self.base_coordinate
            ),
            predecessor=self.predecessor,
            policy_deltas=self.policy_deltas,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "identity": self.identity,
            "name": self.name,
            "line_name": self.line_name,
            "action": self.action,
            "grants": self.grants,
            "namespace": list(self.namespace),
            "scope": list(self.scope),
            "subject_creation": list(self.subject_creation),
            "valid_from": None if self.valid_from is None else self.valid_from.isoformat(),
            "expires": self.expires,
            "expires_at": None if self.expires_at is None else self.expires_at.isoformat(),
            "suspended": self.suspended,
            "digest": self.digest,
            "coordinate": (
                None if self.coordinate is None else self.coordinate.model_dump(mode="json")
            ),
            "base_coordinate": (
                None
                if self.base_coordinate is None
                else self.base_coordinate.model_dump(mode="json")
            ),
            "definition": (
                None if self.artifact is None else self.artifact.model_dump(mode="json")
            ),
            "attribution": dict(self.attribution),
            "policy_deltas": [delta.to_dict() for delta in self.policy_deltas],
        }


ResolvedDefinition = (
    ResolvedClaimType
    | ResolvedSubjectKind
    | ResolvedProcedure
    | ResolvedProvider
    | ResolvedLine
    | ResolvedProcedureMandate
    | ResolvedAuthoringDefinition
)


class ResolvedAuthoringMap(Mapping[str, Any]):
    """Immutable mapping of resolved authoring definitions keyed by canonical name or identity.

    Lookups accept either the short name (``"waiver.status"``, ``"waiver"``) or
    the qualified artifact identity (``"ClaimType:waiver.status"``,
    ``"SubjectKind:waiver"``). Extensible to additional definition kinds
    implementing :class:`ResolvedAuthoringDefinition`.
    """

    __slots__ = (
        "_base_coordinate",
        "_by_identity",
        "_colliding_names",
        "_coordinate",
        "_display_keys",
        "_items",
    )

    def __init__(
        self,
        definitions: tuple[ResolvedAuthoringDefinition, ...] = (),
        *,
        coordinate: AcceptedCoordinate | None = None,
        base_coordinate: AcceptedCoordinate | None = None,
    ) -> None:
        by_identity: dict[str, ResolvedAuthoringDefinition] = {}
        ordered_identities: list[str] = []
        for item in definitions:
            ident = item.identity
            if ident not in by_identity:
                ordered_identities.append(ident)
            by_identity[ident] = item
        items = tuple(by_identity[ident] for ident in ordered_identities)
        name_counts: dict[str, int] = {}
        for item in items:
            name_counts[item.name] = name_counts.get(item.name, 0) + 1
        colliding: dict[str, tuple[str, ...]] = {}
        display_keys: dict[str, ResolvedAuthoringDefinition] = {}
        for item in items:
            if name_counts[item.name] > 1:
                display_keys[item.identity] = item
                colliding[item.name] = (*colliding.get(item.name, ()), item.identity)
            else:
                display_keys[item.name] = item
        self._items = items
        self._by_identity = MappingProxyType(by_identity)
        self._display_keys = MappingProxyType(display_keys)
        self._colliding_names = MappingProxyType(colliding)
        self._coordinate = coordinate
        self._base_coordinate = base_coordinate

    @property
    def coordinate(self) -> AcceptedCoordinate | None:
        """Accepted coordinate these definitions are pinned to, or ``None`` if provisional."""
        return self._coordinate

    @property
    def base_coordinate(self) -> AcceptedCoordinate | None:
        """Base accepted coordinate against which provisional/revised definitions were computed."""
        return self._base_coordinate

    @property
    def claim_types(self) -> Mapping[str, ResolvedClaimType]:
        return MappingProxyType(
            {item.predicate: item for item in self._items if isinstance(item, ResolvedClaimType)}
        )

    @property
    def subject_kinds(self) -> Mapping[str, ResolvedSubjectKind]:
        return MappingProxyType(
            {
                item.subject_kind: item
                for item in self._items
                if isinstance(item, ResolvedSubjectKind)
            }
        )

    @property
    def procedures(self) -> Mapping[str, ResolvedProcedure]:
        return MappingProxyType(
            {item.name: item for item in self._items if isinstance(item, ResolvedProcedure)}
        )

    @property
    def providers(self) -> Mapping[str, ResolvedProvider]:
        return MappingProxyType(
            {item.provider_name: item for item in self._items if isinstance(item, ResolvedProvider)}
        )

    @property
    def lines(self) -> Mapping[str, ResolvedLine]:
        return MappingProxyType(
            {item.name: item for item in self._items if isinstance(item, ResolvedLine)}
        )

    @property
    def mandates(self) -> Mapping[str, ResolvedProcedureMandate]:
        return MappingProxyType(
            {item.name: item for item in self._items if isinstance(item, ResolvedProcedureMandate)}
        )

    @property
    def policy_deltas(self) -> tuple[PolicyAuthorityDelta, ...]:
        out: list[PolicyAuthorityDelta] = []
        for item in self._items:
            out.extend(item.policy_deltas)
        return tuple(out)

    def get_claim_type(self, predicate: str) -> ResolvedClaimType | None:
        item = self._by_identity.get(f"ClaimType:{predicate.removeprefix('ClaimType:')}")
        return item if isinstance(item, ResolvedClaimType) else None

    def get_subject_kind(self, kind: str) -> ResolvedSubjectKind | None:
        item = self._by_identity.get(f"SubjectKind:{kind.removeprefix('SubjectKind:')}")
        return item if isinstance(item, ResolvedSubjectKind) else None

    def get_procedure(self, name: str) -> ResolvedProcedure | None:
        item = self._by_identity.get(f"Procedure:{name.removeprefix('Procedure:')}")
        return item if isinstance(item, ResolvedProcedure) else None

    def get_provider(self, name: str) -> ResolvedProvider | None:
        clean = name.removeprefix("Provider:")
        exact = self._by_identity.get(f"Provider:{clean}")
        if isinstance(exact, ResolvedProvider):
            return exact
        base_name = clean.split("/", 1)[0]
        return self.providers.get(base_name)

    def get_line(self, name: str) -> ResolvedLine | None:
        item = self._by_identity.get(f"Line:{name.removeprefix('Line:')}")
        return item if isinstance(item, ResolvedLine) else None

    def get_mandate(self, name: str) -> ResolvedProcedureMandate | None:
        clean = name.removeprefix("ProcedureMandate:").removeprefix("Mandate:")
        item = self._by_identity.get(f"ProcedureMandate:{clean}")
        return item if isinstance(item, ResolvedProcedureMandate) else None

    def _lookup_alias(self, key: str) -> ResolvedAuthoringDefinition | None:
        if key.startswith("Mandate:"):
            return self._by_identity.get(f"ProcedureMandate:{key.removeprefix('Mandate:')}")
        if key.startswith("Provider:"):
            return self.get_provider(key)
        return None

    def __getitem__(self, key: str) -> Any:
        if key in self._by_identity:
            return self._by_identity[key]
        if key in self._display_keys:
            return self._display_keys[key]
        aliased = self._lookup_alias(key)
        if aliased is not None:
            return aliased
        if key in self._colliding_names:
            options = ", ".join(repr(ident) for ident in self._colliding_names[key])
            raise KeyError(
                f"ambiguous short name {key!r} matches multiple artifact kinds; use one of: "
                f"{options}"
            )
        raise KeyError(key)

    def __contains__(self, key: object) -> bool:
        return isinstance(key, str) and (
            key in self._display_keys
            or key in self._by_identity
            or self._lookup_alias(key) is not None
        )

    def __iter__(self) -> Iterator[str]:
        return iter(self._display_keys)

    def __len__(self) -> int:
        return len(self._display_keys)

    def __repr__(self) -> str:
        keys = ", ".join(repr(k) for k in self._display_keys)
        return f"ResolvedAuthoringMap([{keys}])"

    def __eq__(self, other: object) -> bool:
        if isinstance(other, ResolvedAuthoringMap):
            return self._items == other._items and self._coordinate == other._coordinate
        return super().__eq__(other)

    def with_coordinate(
        self,
        coordinate: AcceptedCoordinate | None,
        *,
        base_coordinate: AcceptedCoordinate | None = None,
    ) -> ResolvedAuthoringMap:
        eff_base = base_coordinate if base_coordinate is not None else self._base_coordinate
        return ResolvedAuthoringMap(
            tuple(
                item.with_coordinate(coordinate, base_coordinate=eff_base) for item in self._items
            ),
            coordinate=coordinate,
            base_coordinate=eff_base,
        )

    def merge(self, other: ResolvedAuthoringMap) -> ResolvedAuthoringMap:
        return ResolvedAuthoringMap(
            (*self._items, *other._items),
            coordinate=other._coordinate if other._coordinate is not None else self._coordinate,
            base_coordinate=(
                other._base_coordinate
                if other._base_coordinate is not None
                else self._base_coordinate
            ),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "coordinate": (
                None if self._coordinate is None else self._coordinate.model_dump(mode="json")
            ),
            "base_coordinate": (
                None
                if self._base_coordinate is None
                else self._base_coordinate.model_dump(mode="json")
            ),
            "definitions": {key: item.to_dict() for key, item in self._display_keys.items()},
            "policy_deltas": [delta.to_dict() for delta in self.policy_deltas],
        }


def _subject_kind_from_orient(orient_sk: Any) -> SubjectKind:
    name = str(orient_sk.kind)
    if getattr(orient_sk, "rule", None) == "minted":
        rule: SubjectKindIdentityRule = SubjectKindMinted()
    else:
        keys = tuple(getattr(orient_sk, "keys", ()) or ())
        rule = SubjectKindKeys(
            parts=tuple(
                SubjectKeyRule(claim_type=pred, normalizer=NoneNormalizer(version=1))
                for pred in keys
            ),
            uniqueness="unique",
        )
    return SubjectKind(
        identity=ArtifactIdentity(kind="SubjectKind", name=name),
        identity_rule=rule,
    )


def _subject_kind_from_payload(payload: SubjectKindAuthoringPayload) -> SubjectKind:
    rule: SubjectKindIdentityRule = (
        SubjectKindMinted()
        if payload.minted
        else SubjectKindKeys(parts=payload.key_rules(), uniqueness=payload.uniqueness or "unique")
    )
    return SubjectKind(
        identity=ArtifactIdentity(kind="SubjectKind", name=payload.name),
        description=payload.description,
        identity_rule=rule,
        lifecycle=ArtifactLifecycle(
            state="retired" if payload.retire else "live",
            predecessor_digest=payload.predecessor_digest,
        ),
    )


def resolved_from_schema_compilation(
    compilation: SubjectSchemaCompilation,
    *,
    accepted_subject_kinds: Mapping[str, SubjectKind] | None = None,
    base_coordinate: AcceptedCoordinate | None = None,
) -> ResolvedAuthoringMap:
    """Build a :class:`ResolvedAuthoringMap` from a :class:`SubjectSchemaCompilation`."""
    accepted_sks = accepted_subject_kinds or {}
    entries: list[ResolvedAuthoringDefinition] = []

    for sk_comp in compilation.subject_kinds:
        if sk_comp.member is not None:
            lowered = cast(SubjectKindAuthoringPayload, lower_authoring_input(sk_comp.member))
            entries.append(
                ResolvedSubjectKind(
                    artifact=_subject_kind_from_payload(lowered),
                    action="created",
                    attribution=sk_comp.attribution,
                    base_coordinate=base_coordinate,
                )
            )
        else:
            existing_art = accepted_sks.get(sk_comp.kind_name)
            if existing_art is None and isinstance(sk_comp.existing, SubjectKind):
                existing_art = sk_comp.existing
            elif existing_art is None and sk_comp.existing is not None:
                existing_art = _subject_kind_from_orient(sk_comp.existing)
            if existing_art is not None:
                entries.append(
                    ResolvedSubjectKind(
                        artifact=existing_art,
                        action="unchanged",
                        attribution=sk_comp.attribution,
                        base_coordinate=base_coordinate,
                        predecessor=existing_art,
                    )
                )

    for ct_comp in compilation.claim_types:
        deltas = compute_claim_type_policy_deltas(ct_comp.predecessor, ct_comp.claim_type)
        ct_attr = dict(ct_comp.attribution)
        if "contracts" not in ct_attr and "evidence_admission_policy" in ct_attr:
            ct_attr["contracts"] = ct_attr["evidence_admission_policy"]
        entries.append(
            ResolvedClaimType(
                claim_type=ct_comp.claim_type,
                action=ct_comp.action,
                attribution=ct_attr,
                base_coordinate=base_coordinate,
                predecessor=ct_comp.predecessor,
                policy_deltas=deltas,
            )
        )

    return ResolvedAuthoringMap(tuple(entries), base_coordinate=base_coordinate)


def _infer_claim_type_review_attribution(
    before: ClaimType | None,
    after: ClaimType,
    *,
    action: ResolvedAuthoringAction,
) -> dict[str, ValueOrigin]:
    """Derive deterministic per-value attribution for a reviewed ClaimType member."""
    return infer_claim_type_baseline_attribution(before, after, action=action)


def _infer_subject_kind_review_attribution(
    before: SubjectKind | None,
    after: SubjectKind,
) -> dict[str, ValueOrigin]:
    return infer_subject_kind_baseline_attribution(before, after)


def _infer_procedure_review_attribution(
    before: ProcedureArtifact | None,
    after: ProcedureArtifact,
) -> dict[str, ValueOrigin]:
    if before is None:
        return {
            "name": "explicit",
            "activation_policy": "defaulted",
            "targets": "inferred",
            "predicates": "inferred",
            "description": "inferred",
        }
    before_targets, before_preds = _procedure_targets_and_predicates(before)
    after_targets, after_preds = _procedure_targets_and_predicates(after)
    return {
        "name": "inherited",
        "activation_policy": (
            "inherited" if before.activation_policy == after.activation_policy else "explicit"
        ),
        "targets": "inherited" if before_targets == after_targets else "inferred",
        "predicates": "inherited" if before_preds == after_preds else "inferred",
        "description": (
            "inherited"
            if before.definition.description == after.definition.description
            else "explicit"
        ),
    }


def _infer_provider_review_attribution(
    after: NamedProviderBuild,
    *,
    is_revision: bool,
) -> dict[str, ValueOrigin]:
    dist = after.runtime_artifact.distribution
    if isinstance(dist, ProviderCasWheelPin):
        attr: dict[str, ValueOrigin] = {
            "provider_name": "inherited" if is_revision else "inferred",
            "wheel_digest": "explicit",
            "artifact_kind": "inferred",
            "filename": "explicit",
            "requires_admin": "inferred",
        }
        if dist.source_sha256 is not None:
            attr["source_digest"] = "explicit"
        return attr
    if isinstance(dist, ProviderCasSourcePin):
        return {
            "provider_name": "inherited" if is_revision else "inferred",
            "source_digest": "explicit",
            "artifact_kind": "inferred",
            "filename": "explicit",
            "requires_admin": "inferred",
        }
    return {
        "provider_name": "inherited" if is_revision else "inferred",
        "source_digest": "inferred",
        "artifact_kind": "inferred",
        "requires_admin": "inferred",
    }


def _infer_line_review_attribution(
    before: LineSpec | None,
    after: LineSpec,
) -> dict[str, ValueOrigin]:
    if before is None:
        return {
            "name": "explicit",
            "procedure_name": "explicit",
            "max_authority": "defaulted" if after.max_authority == "propose" else "explicit",
            "bindings": "inferred",
            "parameters": "defaulted" if not after.parameters else "explicit",
        }
    return {
        "name": "inherited",
        "procedure_name": (
            "inherited"
            if before.procedure.target.name == after.procedure.target.name
            else "explicit"
        ),
        "max_authority": (
            "inherited" if before.max_authority == after.max_authority else "explicit"
        ),
        "bindings": (
            "inherited"
            if _summarize_line_bindings(before) == _summarize_line_bindings(after)
            else "explicit"
        ),
        "parameters": "inherited" if before.parameters == after.parameters else "explicit",
    }


def _infer_mandate_review_attribution(
    before: ProcedureMandate | None,
    after: ProcedureMandate,
) -> dict[str, ValueOrigin]:
    if before is None:
        return {
            "grants": "defaulted" if after.grants == "propose" else "explicit",
            "expires_at": "explicit",
            "namespace": "inferred",
            "scope": "inferred",
            "subject_creation": "inferred",
            "suspended": "defaulted" if not after.suspended else "explicit",
        }
    return {
        "grants": "inherited" if before.grants == after.grants else "explicit",
        "expires_at": "inherited" if before.expires_at == after.expires_at else "explicit",
        "valid_from": "inherited" if before.valid_from == after.valid_from else "explicit",
        "namespace": "inherited" if before.namespace == after.namespace else "explicit",
        "scope": (
            "inherited"
            if _summarize_mandate_scope(before) == _summarize_mandate_scope(after)
            else "explicit"
        ),
        "subject_creation": (
            "inherited" if before.subject_creation == after.subject_creation else "explicit"
        ),
        "suspended": "inherited" if before.suspended == after.suspended else "explicit",
    }


def _provider_metadata_from_build(
    build: NamedProviderBuild,
) -> tuple[
    Literal["cas_python", "cas_wheel", "package"],
    str | None,
    str | None,
    bool,
    str | None,
    str | None,
]:
    dist = build.runtime_artifact.distribution
    if isinstance(dist, ProviderCasSourcePin):
        return "cas_python", dist.filename, dist.binding.function_name, True, None, dist.sha256
    if isinstance(dist, ProviderCasWheelPin):
        return "cas_wheel", dist.filename, None, True, dist.sha256, dist.source_sha256
    return "package", None, None, False, None, build.source_digest


def _resolved_provider_from_build(
    build: NamedProviderBuild,
    *,
    action: ResolvedAuthoringAction,
    attribution: Mapping[str, ValueOrigin],
    coordinate: AcceptedCoordinate | None,
    base_coordinate: AcceptedCoordinate | None,
    predecessor: NamedProviderBuild | None = None,
    previous_source_digest: str | None = None,
    previous_wheel_digest: str | None = None,
) -> ResolvedProvider:
    art_kind, filename, fn_name, req_admin, wheel_dig, src_dig = _provider_metadata_from_build(
        build
    )
    deltas = compute_provider_policy_deltas(
        predecessor,
        build,
        previous_source_digest=previous_source_digest,
        previous_wheel_digest=previous_wheel_digest,
    )
    return ResolvedProvider(
        provider_name=build.provider_name,
        build_key=build.build_key,
        action=action,
        attribution=attribution,
        artifact=build,
        artifact_kind=art_kind,
        source_digest=src_dig,
        wheel_digest=wheel_dig,
        filename=filename,
        function_name=fn_name,
        requires_admin=req_admin,
        digest=provider_digest(build).tagged,
        coordinate=coordinate,
        base_coordinate=base_coordinate,
        predecessor=predecessor,
        policy_deltas=deltas,
    )


def _resolved_procedure_from_artifact(
    artifact: ProcedureArtifact,
    *,
    action: ResolvedAuthoringAction,
    attribution: Mapping[str, ValueOrigin],
    coordinate: AcceptedCoordinate | None,
    base_coordinate: AcceptedCoordinate | None,
    predecessor: ProcedureArtifact | None = None,
    inputs: tuple[str, ...] = (),
) -> ResolvedProcedure:
    targets, predicates = _procedure_targets_and_predicates(artifact)
    deltas = compute_procedure_policy_deltas(predecessor, artifact)
    return ResolvedProcedure(
        name=artifact.identity.name,
        action=action,
        attribution=attribution,
        artifact=artifact,
        description=artifact.definition.description,
        activation_policy=artifact.activation_policy,
        inputs=inputs,
        targets=targets,
        predicates=predicates,
        digest=procedure_artifact_digest(artifact).tagged,
        coordinate=coordinate,
        base_coordinate=base_coordinate,
        predecessor=predecessor,
        policy_deltas=deltas,
    )


def _resolved_line_from_spec(
    spec: LineSpec,
    *,
    action: ResolvedAuthoringAction,
    attribution: Mapping[str, ValueOrigin],
    coordinate: AcceptedCoordinate | None,
    base_coordinate: AcceptedCoordinate | None,
    predecessor: LineSpec | None = None,
) -> ResolvedLine:
    deltas = compute_line_policy_deltas(predecessor, spec)
    raw_params = spec.parameters if isinstance(spec.parameters, Mapping) else {}
    return ResolvedLine(
        name=spec.identity.name,
        procedure_name=spec.procedure.target.name,
        action=action,
        attribution=attribution,
        artifact=spec,
        max_authority=spec.max_authority,
        bindings=_summarize_line_bindings(spec),
        parameters=dict(raw_params),
        digest=line_spec_digest(spec).tagged,
        coordinate=coordinate,
        base_coordinate=base_coordinate,
        predecessor=predecessor,
        policy_deltas=deltas,
    )


def _resolved_mandate_from_artifact(
    mandate: ProcedureMandate,
    *,
    action: ResolvedAuthoringAction,
    attribution: Mapping[str, ValueOrigin],
    coordinate: AcceptedCoordinate | None,
    base_coordinate: AcceptedCoordinate | None,
    predecessor: ProcedureMandate | None = None,
    expires: str | None = None,
) -> ResolvedProcedureMandate:
    deltas = compute_mandate_policy_deltas(predecessor, mandate)
    return ResolvedProcedureMandate(
        name=mandate.identity.name,
        line_name=mandate.line.target.name,
        action=action,
        attribution=attribution,
        artifact=mandate,
        grants=mandate.grants,
        namespace=mandate.namespace,
        scope=_summarize_mandate_scope(mandate),
        subject_creation=mandate.subject_creation,
        valid_from=mandate.valid_from,
        expires=expires,
        expires_at=mandate.expires_at,
        suspended=mandate.suspended,
        digest=procedure_mandate_digest(mandate).tagged,
        coordinate=coordinate,
        base_coordinate=base_coordinate,
        predecessor=predecessor,
        policy_deltas=deltas,
    )


def _fetch_proof_envelopes(
    cx: Cruxible,
    refs: Sequence[str],
    *,
    at: AcceptedCoordinate,
) -> dict[str, Mapping[str, Any]]:
    """Fetch accepted proof envelopes for ``refs`` at ``at`` in batched reads."""
    from cruxible_client.contracts.get_reads import GET_BATCH_MAX_REFS, GetBatchRequest

    unique_refs = tuple(dict.fromkeys(refs))
    if not unique_refs:
        return {}
    envelopes: dict[str, Mapping[str, Any]] = {}
    for start in range(0, len(unique_refs), GET_BATCH_MAX_REFS):
        chunk = unique_refs[start : start + GET_BATCH_MAX_REFS]
        batch = cx._client.get_batch(  # noqa: SLF001
            cx._instance_id,  # noqa: SLF001
            request=GetBatchRequest(
                refs=chunk,
                detail="proof",
                at=at,
                surface="sdk",
                allow_missing=True,
            ),
        )
        for item in batch.results:
            proof = item.proof
            env = (
                (proof.get("envelope") or proof.get("artifact"))
                if isinstance(proof, Mapping)
                else None
            )
            if isinstance(env, Mapping):
                envelopes[item.ref] = env
                ident = env.get("identity")
                if isinstance(ident, Mapping):
                    ikind = ident.get("kind")
                    iname = ident.get("name")
                    if isinstance(ikind, str) and isinstance(iname, str):
                        envelopes[f"{ikind}:{iname}"] = env
    return envelopes


def resolved_from_pipeline_staging(
    cx: Cruxible,
    *,
    pipe: Pipeline,
    compiled_defs: Sequence[WriteDefinitionInput],
    grant_preview: LineGrantPreview | None,
    resolved_code: ResolvedPipelineCode | None,
    explicit_line_name: str | None = None,
    explicit_mandate: Literal["propose", "settle", "none"] | None = None,
    explicit_expires: Any = None,
    explicit_valid_from: Any = None,
    explicit_scope: Any = None,
    explicit_allow_create: Any = None,
    explicit_parameters: Mapping[str, Any] | None = None,
    explicit_bindings: Mapping[str, str] | None = None,
    explicit_provider: Any = None,
    explicit_provider_name: str | None = None,
    explicit_wheel_source: Any = None,
    base_coordinate: AcceptedCoordinate | None = None,
    now: datetime | None = None,
) -> ResolvedAuthoringMap:
    """Build provisional ``ResolvedAuthoringMap`` for a staged pipeline, provider, Line, Mandate."""
    from cruxible_client.authoring.pipeline import PipelineError
    from cruxible_client.authoring.pipeline_staging import normalize_expires_shorthand
    from cruxible_client.contracts.authoring.inputs import (
        LineInput,
        ProcedureMandateInput,
        ProviderCodeInput,
    )
    from cruxible_client.contracts.temporal import resolve_mandate_validity_window

    eff_base = base_coordinate or pipe.coordinate
    line_inps = [d for d in compiled_defs if isinstance(d, LineInput)]
    mandate_inps = [d for d in compiled_defs if isinstance(d, ProcedureMandateInput)]
    prov_inps = [d for d in compiled_defs if isinstance(d, ProviderCodeInput)]

    probe_refs: list[str] = [f"Procedure:{pipe.name}"]
    for line_inp in line_inps:
        probe_refs.append(f"Line:{line_inp.name}")
    for m_inp in mandate_inps:
        probe_refs.append(f"ProcedureMandate:{m_inp.name}")
    existing_envelopes = _fetch_proof_envelopes(cx, probe_refs, at=eff_base)

    entries: list[ResolvedAuthoringDefinition] = []

    # 1. ResolvedProcedure
    prev_proc_raw = existing_envelopes.get(f"Procedure:{pipe.name}")
    prev_proc = (
        ProcedureArtifact.model_validate(prev_proc_raw) if prev_proc_raw is not None else None
    )
    proc_action: ResolvedAuthoringAction = "revised" if prev_proc is not None else "created"
    input_names = tuple(inp.name for inp in pipe.inputs)
    target_kinds = tuple(sorted({target.subject_kind for _, target in pipe.outputs}))
    target_preds = tuple(sorted({f.predicate for _, target in pipe.outputs for f in target.fields}))
    proc_deltas: list[PolicyAuthorityDelta] = []
    prev_targets_tuple: tuple[str, ...] = ()
    prev_preds_tuple: tuple[str, ...] = ()
    if prev_proc is not None:
        prev_targets_tuple, prev_preds_tuple = _procedure_targets_and_predicates(prev_proc)
        if prev_targets_tuple != target_kinds:
            proc_deltas.append(
                PolicyAuthorityDelta(
                    target=f"Procedure:{pipe.name}",
                    field="targets",
                    category="targets",
                    before=prev_targets_tuple,
                    after=target_kinds,
                    summary=(
                        f"Procedure:{pipe.name} targets: {prev_targets_tuple!r} -> {target_kinds!r}"
                    ),
                )
            )
        if prev_preds_tuple != target_preds:
            proc_deltas.append(
                PolicyAuthorityDelta(
                    target=f"Procedure:{pipe.name}",
                    field="predicates",
                    category="targets",
                    before=prev_preds_tuple,
                    after=target_preds,
                    summary=(
                        f"Procedure:{pipe.name} predicates: "
                        f"{prev_preds_tuple!r} -> {target_preds!r}"
                    ),
                )
            )
    raw_desc_origin: ValueOrigin = getattr(pipe, "_description_origin", "defaulted")
    eff_desc_origin: ValueOrigin = (
        "inherited"
        if (
            prev_proc is not None
            and raw_desc_origin != "explicit"
            and prev_proc.definition.description == pipe.description
        )
        else raw_desc_origin
    )
    raw_outputs_origin: ValueOrigin = getattr(pipe, "_outputs_origin", "explicit")
    proc_attr: dict[str, ValueOrigin] = {
        "name": "inherited" if prev_proc is not None else "explicit",
        "activation_policy": "inherited" if prev_proc is not None else "defaulted",
        "inputs": "explicit",
        "targets": (
            "inherited"
            if (prev_proc is not None and prev_targets_tuple == target_kinds)
            else raw_outputs_origin
        ),
        "predicates": (
            "inherited"
            if (prev_proc is not None and prev_preds_tuple == target_preds)
            else raw_outputs_origin
        ),
        "description": eff_desc_origin,
    }
    entries.append(
        ResolvedProcedure(
            name=pipe.name,
            action=proc_action,
            attribution=proc_attr,
            artifact=None,
            description=pipe.description,
            activation_policy=(prev_proc.activation_policy if prev_proc is not None else "drain"),
            inputs=input_names,
            targets=target_kinds,
            predicates=target_preds,
            digest=None,
            coordinate=None,
            base_coordinate=eff_base,
            predecessor=prev_proc,
            policy_deltas=tuple(proc_deltas),
        )
    )

    # 2. ResolvedProvider (when executable code is staged via ProviderCodeInput)
    prior_prov_by_line: dict[str, NamedProviderBuild] = {}
    if prov_inps:
        prov_probe_refs: list[str] = []
        line_to_prov_ref: dict[str, str] = {}
        for line_inp in line_inps:
            prev_line_raw = existing_envelopes.get(f"Line:{line_inp.name}")
            if prev_line_raw is None:
                continue
            prev_line_spec = LineSpec.model_validate(prev_line_raw)
            red = prev_line_spec.bindings.get("reduce")
            if red is None:
                red = next(
                    (
                        binding
                        for slot_name, binding in sorted(prev_line_spec.bindings.items())
                        if slot_name.startswith("derive_")
                    ),
                    None,
                )
            if red is not None:
                prov_ref = red.build.target.qualified
                prov_probe_refs.append(prov_ref)
                line_to_prov_ref[line_inp.name] = prov_ref
        if prov_probe_refs:
            prov_envs = _fetch_proof_envelopes(cx, prov_probe_refs, at=eff_base)
            for lname, pref in line_to_prov_ref.items():
                if pref in prov_envs:
                    prior_prov_by_line[lname] = NamedProviderBuild.model_validate(prov_envs[pref])

    for prov_inp in prov_inps:
        prior_prov = next(
            (
                pb
                for pb in prior_prov_by_line.values()
                if pb.provider_name == prov_inp.provider_name
            ),
            None,
        )
        is_prov_rev = prior_prov is not None
        prov_action: ResolvedAuthoringAction = "revised" if is_prov_rev else "created"
        inferred_code = bool(resolved_code is not None and resolved_code.inferred_from_fn)
        is_wheel = prov_inp.artifact_kind == "cas_wheel"
        eff_wheel_digest = prov_inp.source_digest if is_wheel else None
        eff_source_digest = prov_inp.source_sha256 if is_wheel else prov_inp.source_digest
        prov_name_origin: ValueOrigin = (
            "explicit"
            if explicit_provider_name is not None
            else ("inherited" if is_prov_rev else "inferred")
        )
        prov_attr: dict[str, ValueOrigin] = {
            "provider_name": prov_name_origin,
            "artifact_kind": "inferred",
            "filename": "inferred" if inferred_code else "explicit",
            "requires_admin": "inferred",
        }
        if is_wheel:
            prov_attr["wheel_digest"] = "explicit"
            if eff_source_digest is not None:
                prov_attr["source_digest"] = (
                    "explicit" if explicit_wheel_source is not None else "inferred"
                )
        else:
            prov_attr["source_digest"] = "inferred" if inferred_code else "explicit"
        prov_deltas: list[PolicyAuthorityDelta] = []
        if prior_prov is not None:
            prior_dist = prior_prov.runtime_artifact.distribution
            if is_wheel:
                prior_wheel = (
                    prior_dist.sha256 if isinstance(prior_dist, ProviderCasWheelPin) else None
                )
                if prior_wheel != eff_wheel_digest:
                    prov_deltas.append(
                        PolicyAuthorityDelta(
                            target=f"Provider:{prov_inp.provider_name}",
                            field="wheel_digest",
                            category="code",
                            before=prior_wheel,
                            after=eff_wheel_digest,
                            summary=(
                                f"Provider:{prov_inp.provider_name} wheel_digest: "
                                f"{(prior_wheel or 'none')[:19]} -> "
                                f"{(eff_wheel_digest or 'none')[:19]}"
                            ),
                        )
                    )
                prior_supplied = (
                    prior_dist.source_sha256
                    if isinstance(prior_dist, ProviderCasWheelPin)
                    else None
                )
                if prior_supplied != eff_source_digest and (
                    prior_supplied is not None or eff_source_digest is not None
                ):
                    prov_deltas.append(
                        PolicyAuthorityDelta(
                            target=f"Provider:{prov_inp.provider_name}",
                            field="source_digest",
                            category="code",
                            before=prior_supplied,
                            after=eff_source_digest,
                            summary=(
                                f"Provider:{prov_inp.provider_name} source_digest: "
                                f"{(prior_supplied or 'none')[:19]} -> "
                                f"{(eff_source_digest or 'none')[:19]}"
                            ),
                        )
                    )
            elif prior_prov.source_digest != eff_source_digest:
                prov_deltas.append(
                    PolicyAuthorityDelta(
                        target=f"Provider:{prov_inp.provider_name}",
                        field="source_digest",
                        category="code",
                        before=prior_prov.source_digest,
                        after=eff_source_digest,
                        summary=(
                            f"Provider:{prov_inp.provider_name} source_digest: "
                            f"{(prior_prov.source_digest or '')[:19]} -> "
                            f"{(eff_source_digest or '')[:19]}"
                        ),
                    )
                )
        entries.append(
            ResolvedProvider(
                provider_name=prov_inp.provider_name,
                build_key=None,
                action=prov_action,
                attribution=prov_attr,
                artifact=None,
                artifact_kind=prov_inp.artifact_kind,
                source_digest=eff_source_digest,
                wheel_digest=eff_wheel_digest,
                filename=prov_inp.filename,
                function_name=(
                    None
                    if prov_inp.pipeline_binding is None
                    else prov_inp.pipeline_binding.function_name
                ),
                requires_admin=True,
                digest=None,
                coordinate=None,
                base_coordinate=eff_base,
                predecessor=prior_prov,
                policy_deltas=tuple(prov_deltas),
            )
        )

    # 3. ResolvedLine
    for line_inp in line_inps:
        prev_line_raw = existing_envelopes.get(f"Line:{line_inp.name}")
        prev_line = LineSpec.model_validate(prev_line_raw) if prev_line_raw is not None else None
        is_line_rev = prev_line is not None
        line_action: ResolvedAuthoringAction = "revised" if is_line_rev else "created"
        eff_max_auth: Literal["observe", "propose", "settle"] = line_inp.max_authority or "propose"
        line_bindings = {str(k): str(v) for k, v in (line_inp.bindings or {}).items()}
        line_params = dict(line_inp.parameters or {})
        line_attr: dict[str, ValueOrigin] = {
            "name": (
                "inherited"
                if is_line_rev
                else ("explicit" if explicit_line_name is not None else "inferred")
            ),
            "procedure_name": "inherited" if is_line_rev else "explicit",
            "max_authority": (
                "explicit"
                if explicit_mandate is not None
                else ("inherited" if is_line_rev else "defaulted")
            ),
            "bindings": (
                "explicit"
                if (explicit_bindings or explicit_provider is not None)
                else (
                    "inferred"
                    if resolved_code is not None
                    else ("inherited" if is_line_rev else "inferred")
                )
            ),
            "parameters": (
                "explicit"
                if explicit_parameters is not None
                else ("inherited" if is_line_rev else "defaulted")
            ),
        }
        line_deltas: list[PolicyAuthorityDelta] = []
        if prev_line is not None:
            if prev_line.max_authority != eff_max_auth:
                line_deltas.append(
                    PolicyAuthorityDelta(
                        target=f"Line:{line_inp.name}",
                        field="max_authority",
                        category="authority",
                        before=prev_line.max_authority,
                        after=eff_max_auth,
                        summary=(
                            f"Line:{line_inp.name} max_authority: "
                            f"{prev_line.max_authority!r} -> {eff_max_auth!r}"
                        ),
                    )
                )
            prev_params = prev_line.parameters if isinstance(prev_line.parameters, Mapping) else {}
            if dict(prev_params) != line_params:
                line_deltas.append(
                    PolicyAuthorityDelta(
                        target=f"Line:{line_inp.name}",
                        field="parameters",
                        category="bindings",
                        before=dict(prev_params),
                        after=line_params,
                        summary=(
                            f"Line:{line_inp.name} parameters: "
                            f"{dict(prev_params)!r} -> {line_params!r}"
                        ),
                    )
                )
        entries.append(
            ResolvedLine(
                name=line_inp.name,
                procedure_name=line_inp.procedure_name or pipe.name,
                action=line_action,
                attribution=line_attr,
                artifact=None,
                max_authority=eff_max_auth,
                bindings=line_bindings,
                parameters=line_params,
                digest=None,
                coordinate=None,
                base_coordinate=eff_base,
                predecessor=prev_line,
                policy_deltas=tuple(line_deltas),
            )
        )

    # 4. ResolvedProcedureMandate
    eff_now = cx._clock() if now is None else now  # noqa: SLF001
    for m_inp in mandate_inps:
        prev_m_raw = existing_envelopes.get(f"ProcedureMandate:{m_inp.name}")
        prev_m = ProcedureMandate.model_validate(prev_m_raw) if prev_m_raw is not None else None
        if m_inp.retire:
            m_action: ResolvedAuthoringAction = "retired"
            m_attr: dict[str, ValueOrigin] = {"grants": "explicit"}
            m_deltas: tuple[PolicyAuthorityDelta, ...] = (
                (
                    PolicyAuthorityDelta(
                        target=f"ProcedureMandate:{m_inp.name}",
                        field="grants",
                        category="authority",
                        before=prev_m.grants,
                        after="none",
                        summary=(
                            f"ProcedureMandate:{m_inp.name} grants: "
                            f"{prev_m.grants!r} -> 'none' (retired)"
                        ),
                    ),
                )
                if prev_m is not None
                else ()
            )
            entries.append(
                ResolvedProcedureMandate(
                    name=m_inp.name,
                    line_name=(
                        prev_m.line.target.name
                        if prev_m is not None
                        else (m_inp.line_name or pipe.name)
                    ),
                    action=m_action,
                    attribution=m_attr,
                    artifact=None,
                    grants=prev_m.grants if prev_m is not None else "propose",
                    namespace=prev_m.namespace if prev_m is not None else (),
                    scope=_summarize_mandate_scope(prev_m) if prev_m is not None else (),
                    subject_creation=prev_m.subject_creation if prev_m is not None else (),
                    valid_from=prev_m.valid_from if prev_m is not None else None,
                    expires=None,
                    expires_at=prev_m.expires_at if prev_m is not None else None,
                    suspended=prev_m.suspended if prev_m is not None else False,
                    digest=None,
                    coordinate=None,
                    base_coordinate=eff_base,
                    predecessor=prev_m,
                    policy_deltas=m_deltas,
                )
            )
            continue

        is_m_rev = prev_m is not None
        m_action = "revised" if is_m_rev else "created"
        eff_grants: Literal["propose", "settle"] = m_inp.grants or "propose"
        eff_exp_str = None if m_inp.expires is None else normalize_expires_shorthand(m_inp.expires)
        try:
            eff_valid_from, eff_exp_at = resolve_mandate_validity_window(
                intent_time=eff_now,
                valid_from=m_inp.valid_from,
                expires=eff_exp_str,
                expires_at=m_inp.expires_at,
            )
        except ValueError as exc:
            raise PipelineError(f"mandate validity window is invalid: {exc}") from exc
        if eff_exp_at <= eff_valid_from:
            raise PipelineError(
                f"mandate expires_at {eff_exp_at.isoformat()} must be later than "
                f"valid_from {eff_valid_from.isoformat()}."
            )
        scope_dicts = tuple(
            item.model_dump(mode="json")
            if hasattr(item, "model_dump")
            else ({"claim_type": item} if isinstance(item, str) else dict(item))
            for item in (m_inp.scope or ())
        )
        ns = tuple(m_inp.namespace or ())
        subj_create = tuple(m_inp.subject_creation or ())
        m_attr = {
            "grants": (
                "explicit"
                if explicit_mandate is not None
                else ("inherited" if is_m_rev else "defaulted")
            ),
            "valid_from": (
                "explicit"
                if explicit_valid_from is not None
                else (
                    "inherited"
                    if (is_m_rev and prev_m is not None and prev_m.valid_from == eff_valid_from)
                    else "defaulted"
                )
            ),
            "expires_at": (
                "explicit"
                if explicit_expires is not None
                else ("inherited" if is_m_rev else "defaulted")
            ),
            "namespace": (
                "explicit"
                if explicit_allow_create is not None
                else (
                    "inherited"
                    if (is_m_rev and prev_m is not None and prev_m.namespace == ns)
                    else "inferred"
                )
            ),
            "scope": (
                "explicit"
                if explicit_scope is not None
                else ("inherited" if is_m_rev else "inferred")
            ),
            "subject_creation": (
                "explicit"
                if explicit_allow_create is not None
                else ("inherited" if is_m_rev else "inferred")
            ),
            "suspended": "inherited" if is_m_rev else "defaulted",
        }
        if grant_preview is not None and grant_preview.mandate_name == m_inp.name:
            for k, v in grant_preview.attribution.items():
                if k in m_attr:
                    m_attr[k] = v
        m_delta_list: list[PolicyAuthorityDelta] = []
        if prev_m is not None:
            if prev_m.grants != eff_grants:
                m_delta_list.append(
                    PolicyAuthorityDelta(
                        target=f"ProcedureMandate:{m_inp.name}",
                        field="grants",
                        category="authority",
                        before=prev_m.grants,
                        after=eff_grants,
                        summary=(
                            f"ProcedureMandate:{m_inp.name} grants: "
                            f"{prev_m.grants!r} -> {eff_grants!r}"
                        ),
                    )
                )
            if prev_m.expires_at != eff_exp_at:
                m_delta_list.append(
                    PolicyAuthorityDelta(
                        target=f"ProcedureMandate:{m_inp.name}",
                        field="expires_at",
                        category="expiry",
                        before=prev_m.expires_at.isoformat(),
                        after=eff_exp_at.isoformat(),
                        summary=(
                            f"ProcedureMandate:{m_inp.name} expires_at: "
                            f"{prev_m.expires_at.isoformat()} -> {eff_exp_at.isoformat()}"
                        ),
                    )
                )
            if prev_m.valid_from != eff_valid_from:
                m_delta_list.append(
                    PolicyAuthorityDelta(
                        target=f"ProcedureMandate:{m_inp.name}",
                        field="valid_from",
                        category="expiry",
                        before=prev_m.valid_from.isoformat(),
                        after=eff_valid_from.isoformat(),
                        summary=(
                            f"ProcedureMandate:{m_inp.name} valid_from: "
                            f"{prev_m.valid_from.isoformat()} -> {eff_valid_from.isoformat()}"
                        ),
                    )
                )
            if prev_m.namespace != ns:
                m_delta_list.append(
                    PolicyAuthorityDelta(
                        target=f"ProcedureMandate:{m_inp.name}",
                        field="namespace",
                        category="scope",
                        before=prev_m.namespace,
                        after=ns,
                        summary=(
                            f"ProcedureMandate:{m_inp.name} namespace: "
                            f"{prev_m.namespace!r} -> {ns!r}"
                        ),
                    )
                )
            if prev_m.subject_creation != subj_create:
                m_delta_list.append(
                    PolicyAuthorityDelta(
                        target=f"ProcedureMandate:{m_inp.name}",
                        field="subject_creation",
                        category="subject_creation",
                        before=prev_m.subject_creation,
                        after=subj_create,
                        summary=(
                            f"ProcedureMandate:{m_inp.name} subject_creation: "
                            f"{prev_m.subject_creation!r} -> {subj_create!r}"
                        ),
                    )
                )
        entries.append(
            ResolvedProcedureMandate(
                name=m_inp.name,
                line_name=m_inp.line_name or pipe.name,
                action=m_action,
                attribution=m_attr,
                artifact=None,
                grants=eff_grants,
                namespace=ns,
                scope=scope_dicts,
                subject_creation=subj_create,
                valid_from=eff_valid_from,
                expires=eff_exp_str,
                expires_at=eff_exp_at,
                suspended=bool(m_inp.suspended),
                digest=None,
                coordinate=None,
                base_coordinate=eff_base,
                predecessor=prev_m,
                policy_deltas=tuple(m_delta_list),
            )
        )

    return ResolvedAuthoringMap(tuple(entries), coordinate=None, base_coordinate=eff_base)


def hydrate_accepted_pipeline_resolved(
    cx: Cruxible,
    resolved: ResolvedAuthoringMap,
    *,
    accepted_coordinate: AcceptedCoordinate,
    base_coordinate: AcceptedCoordinate | None = None,
) -> ResolvedAuthoringMap:
    """Hydrate accepted Procedure/Provider/Line/Mandate envelopes at ``accepted_coordinate``."""
    has_pipeline_items = any(
        isinstance(
            item,
            (ResolvedProcedure, ResolvedProvider, ResolvedLine, ResolvedProcedureMandate),
        )
        for item in resolved._items  # noqa: SLF001
    )
    if not has_pipeline_items:
        return resolved.with_coordinate(accepted_coordinate, base_coordinate=base_coordinate)

    refs: list[str] = []
    for item in resolved._items:  # noqa: SLF001
        if isinstance(item, (ResolvedProcedure, ResolvedLine, ResolvedProcedureMandate)):
            refs.append(item.identity)
        elif isinstance(item, ResolvedProvider) and item.build_key:
            refs.append(item.identity)
    envelopes = _fetch_proof_envelopes(cx, refs, at=accepted_coordinate)

    # Discover exact accepted Provider build keys from hydrated Lines' bindings.
    provider_refs_by_name: dict[str, str] = {}
    for item in resolved._items:  # noqa: SLF001
        if isinstance(item, ResolvedLine):
            env = envelopes.get(item.identity)
            if env is not None:
                spec = LineSpec.model_validate(env)
                for binding in spec.bindings.values():
                    qualified = binding.build.target.qualified
                    prov_name = binding.build.target.name.split("/", 1)[0]
                    provider_refs_by_name[prov_name] = qualified
    missing_prov_refs: list[str] = []
    for item in resolved._items:  # noqa: SLF001
        if isinstance(item, ResolvedProvider):
            pref = provider_refs_by_name.get(item.provider_name)
            if pref is not None and pref not in envelopes:
                missing_prov_refs.append(pref)
    if missing_prov_refs:
        envelopes.update(_fetch_proof_envelopes(cx, missing_prov_refs, at=accepted_coordinate))

    eff_base = base_coordinate if base_coordinate is not None else resolved.base_coordinate
    hydrated: list[ResolvedAuthoringDefinition] = []
    for item in resolved._items:  # noqa: SLF001
        if isinstance(item, ResolvedProcedure):
            env = envelopes.get(item.identity)
            if env is not None:
                art = ProcedureArtifact.model_validate(env)
                hydrated.append(
                    _resolved_procedure_from_artifact(
                        art,
                        action=item.action,
                        attribution=item.attribution,
                        coordinate=accepted_coordinate,
                        base_coordinate=eff_base,
                        predecessor=item.predecessor,
                        inputs=item.inputs,
                    )
                )
                continue
        elif isinstance(item, ResolvedLine):
            env = envelopes.get(item.identity)
            if env is not None:
                spec = LineSpec.model_validate(env)
                hydrated.append(
                    _resolved_line_from_spec(
                        spec,
                        action=item.action,
                        attribution=item.attribution,
                        coordinate=accepted_coordinate,
                        base_coordinate=eff_base,
                        predecessor=item.predecessor,
                    )
                )
                continue
        elif isinstance(item, ResolvedProcedureMandate):
            env = envelopes.get(item.identity)
            if env is not None:
                mandate = ProcedureMandate.model_validate(env)
                hydrated.append(
                    _resolved_mandate_from_artifact(
                        mandate,
                        action=item.action,
                        attribution=item.attribution,
                        coordinate=accepted_coordinate,
                        base_coordinate=eff_base,
                        predecessor=item.predecessor,
                        expires=item.expires,
                    )
                )
                continue
        elif isinstance(item, ResolvedProvider):
            pref = provider_refs_by_name.get(item.provider_name) or item.identity
            env = envelopes.get(pref)
            if env is not None:
                build = NamedProviderBuild.model_validate(env)
                hydrated.append(
                    _resolved_provider_from_build(
                        build,
                        action=item.action,
                        attribution=item.attribution,
                        coordinate=accepted_coordinate,
                        base_coordinate=eff_base,
                        predecessor=item.predecessor,
                    )
                )
                continue
        hydrated.append(item.with_coordinate(accepted_coordinate, base_coordinate=eff_base))

    return ResolvedAuthoringMap(
        tuple(hydrated),
        coordinate=accepted_coordinate,
        base_coordinate=eff_base,
    )


def resolved_from_proposal_review(
    review: ProposalReview,
) -> tuple[ResolvedAuthoringMap, tuple[PolicyAuthorityDelta, ...]]:
    """Derive resolved schema, pipeline, provider, Line, and Mandate views from a review."""
    entries: list[ResolvedAuthoringDefinition] = []
    all_deltas: list[PolicyAuthorityDelta] = []
    base_coord = review.settlement_base
    stored_origins_raw = getattr(review, "authoring_origins", None)
    stored_origins: Mapping[str, Mapping[str, ValueOrigin]] = (
        stored_origins_raw if isinstance(stored_origins_raw, Mapping) else {}
    )
    code_diff_by_provider: dict[tuple[str, str | None], Any] = {
        (diff.provider.removeprefix("Provider:").split("/", 1)[0], diff.build): diff
        for diff in review.code_diffs
    }

    for member in review.members:
        disposition = member.disposition
        base_raw = member.base_semantic_artifact
        cand_raw = member.candidate_semantic_artifact
        persisted = stored_origins.get(member.path)
        if member.artifact_kind == "claim-type":
            before_ct = (
                ClaimType.model_validate(base_raw) if isinstance(base_raw, Mapping) else None
            )
            after_ct = ClaimType.model_validate(cand_raw) if isinstance(cand_raw, Mapping) else None
            effective_ct = after_ct or before_ct
            if effective_ct is None:
                continue
            if disposition in ("retire", "delete") or effective_ct.lifecycle.state == "retired":
                action: ResolvedAuthoringAction = "retired"
            elif before_ct is None:
                action = "created"
            else:
                action = "revised"
            deltas = compute_claim_type_policy_deltas(before_ct, effective_ct)
            all_deltas.extend(deltas)
            attribution = _infer_claim_type_review_attribution(
                before_ct, effective_ct, action=action
            )
            if isinstance(persisted, Mapping) and persisted:
                attribution.update(persisted)
                if "contracts" not in persisted and "evidence_admission_policy" in persisted:
                    attribution["contracts"] = persisted["evidence_admission_policy"]
            entries.append(
                ResolvedClaimType(
                    claim_type=effective_ct,
                    action=action,
                    attribution=attribution,
                    coordinate=None,
                    base_coordinate=base_coord,
                    predecessor=before_ct,
                    policy_deltas=deltas,
                )
            )
        elif member.artifact_kind == "subject-kind":
            before_sk = (
                SubjectKind.model_validate(base_raw) if isinstance(base_raw, Mapping) else None
            )
            after_sk = (
                SubjectKind.model_validate(cand_raw) if isinstance(cand_raw, Mapping) else None
            )
            effective_sk = after_sk or before_sk
            if effective_sk is None:
                continue
            if disposition in ("retire", "delete") or effective_sk.lifecycle.state == "retired":
                sk_action: ResolvedAuthoringAction = "retired"
            elif before_sk is None:
                sk_action = "created"
            else:
                sk_action = "revised"
            attribution = _infer_subject_kind_review_attribution(before_sk, effective_sk)
            if isinstance(persisted, Mapping) and persisted:
                attribution.update(persisted)
            entries.append(
                ResolvedSubjectKind(
                    artifact=effective_sk,
                    action=sk_action,
                    attribution=attribution,
                    coordinate=None,
                    base_coordinate=base_coord,
                    predecessor=before_sk,
                )
            )
        elif member.artifact_kind == "procedure":
            before_proc = (
                ProcedureArtifact.model_validate(base_raw)
                if isinstance(base_raw, Mapping)
                else None
            )
            after_proc = (
                ProcedureArtifact.model_validate(cand_raw)
                if isinstance(cand_raw, Mapping)
                else None
            )
            effective_proc = after_proc or before_proc
            if effective_proc is None:
                continue
            if disposition in ("retire", "delete") or effective_proc.lifecycle.state == "retired":
                proc_action: ResolvedAuthoringAction = "retired"
            elif before_proc is None:
                proc_action = "created"
            else:
                proc_action = "revised"
            attribution = _infer_procedure_review_attribution(before_proc, effective_proc)
            if isinstance(persisted, Mapping) and persisted:
                attribution.update(persisted)
            res_proc = _resolved_procedure_from_artifact(
                effective_proc,
                action=proc_action,
                attribution=attribution,
                coordinate=None,
                base_coordinate=base_coord,
                predecessor=before_proc,
            )
            all_deltas.extend(res_proc.policy_deltas)
            entries.append(res_proc)
        elif member.artifact_kind == "provider":
            if not isinstance(cand_raw, Mapping) and not isinstance(base_raw, Mapping):
                continue
            before_prov = (
                NamedProviderBuild.model_validate(base_raw)
                if isinstance(base_raw, Mapping)
                and base_raw.get("artifact_format")
                in ("cruxible-provider-v6", "cruxible-provider-v7", "cruxible-provider-v8")
                else None
            )
            after_prov = (
                NamedProviderBuild.model_validate(cand_raw)
                if isinstance(cand_raw, Mapping)
                and cand_raw.get("artifact_format")
                in ("cruxible-provider-v6", "cruxible-provider-v7", "cruxible-provider-v8")
                else None
            )
            effective_prov = after_prov or before_prov
            if effective_prov is None:
                continue
            diff_entry = code_diff_by_provider.get(
                (effective_prov.provider_name, effective_prov.build_key)
            ) or code_diff_by_provider.get((effective_prov.provider_name, None))
            prev_src_digest = None if diff_entry is None else diff_entry.predecessor_source_digest
            prev_wheel_digest = (
                None
                if diff_entry is None
                else getattr(diff_entry, "predecessor_wheel_digest", None)
            )
            if disposition in ("retire", "delete") or effective_prov.lifecycle.state == "retired":
                prov_action: ResolvedAuthoringAction = "retired"
            elif before_prov is not None or (
                diff_entry is not None and diff_entry.action == "revised"
            ):
                prov_action = "revised"
            else:
                prov_action = "created"
            attribution = _infer_provider_review_attribution(
                effective_prov, is_revision=(prov_action == "revised")
            )
            if isinstance(persisted, Mapping) and persisted:
                attribution.update(persisted)
            res_prov = _resolved_provider_from_build(
                effective_prov,
                action=prov_action,
                attribution=attribution,
                coordinate=None,
                base_coordinate=base_coord,
                predecessor=before_prov,
                previous_source_digest=prev_src_digest,
                previous_wheel_digest=prev_wheel_digest,
            )
            all_deltas.extend(res_prov.policy_deltas)
            entries.append(res_prov)
        elif member.artifact_kind == "line":
            before_line = (
                LineSpec.model_validate(base_raw) if isinstance(base_raw, Mapping) else None
            )
            after_line = (
                LineSpec.model_validate(cand_raw) if isinstance(cand_raw, Mapping) else None
            )
            effective_line = after_line or before_line
            if effective_line is None:
                continue
            if disposition in ("retire", "delete") or effective_line.lifecycle.state == "retired":
                line_action: ResolvedAuthoringAction = "retired"
            elif before_line is None:
                line_action = "created"
            else:
                line_action = "revised"
            attribution = _infer_line_review_attribution(before_line, effective_line)
            if isinstance(persisted, Mapping) and persisted:
                attribution.update(persisted)
            res_line = _resolved_line_from_spec(
                effective_line,
                action=line_action,
                attribution=attribution,
                coordinate=None,
                base_coordinate=base_coord,
                predecessor=before_line,
            )
            all_deltas.extend(res_line.policy_deltas)
            entries.append(res_line)
        elif member.artifact_kind == "procedure-mandate":
            before_m = (
                ProcedureMandate.model_validate(base_raw) if isinstance(base_raw, Mapping) else None
            )
            after_m = (
                ProcedureMandate.model_validate(cand_raw) if isinstance(cand_raw, Mapping) else None
            )
            effective_m = after_m or before_m
            if effective_m is None:
                continue
            if disposition in ("retire", "delete") or effective_m.lifecycle.state == "retired":
                m_action: ResolvedAuthoringAction = "retired"
            elif before_m is None:
                m_action = "created"
            else:
                m_action = "revised"
            attribution = _infer_mandate_review_attribution(before_m, effective_m)
            if isinstance(persisted, Mapping) and persisted:
                attribution.update(persisted)
            res_m = _resolved_mandate_from_artifact(
                effective_m,
                action=m_action,
                attribution=attribution,
                coordinate=None,
                base_coordinate=base_coord,
                predecessor=before_m,
            )
            all_deltas.extend(res_m.policy_deltas)
            entries.append(res_m)

    return ResolvedAuthoringMap(tuple(entries), base_coordinate=base_coord), tuple(all_deltas)


@dataclass(frozen=True, slots=True)
class ResolvedReviewedProposal(ReviewedProposal):
    """Immutable :class:`ReviewedProposal` with resolved definitions and policy/authority deltas."""

    resolved: ResolvedAuthoringMap = field(default_factory=ResolvedAuthoringMap, compare=False)
    policy_deltas: tuple[PolicyAuthorityDelta, ...] = field(default=(), compare=False)

    def format_policy_deltas(self) -> str:
        """Render a concise human-readable summary of changed policies and authority rules."""
        if not self.policy_deltas:
            return "No ClaimType policy or authority deltas."
        lines = [f"Policy / authority deltas ({len(self.policy_deltas)}):"]
        for delta in self.policy_deltas:
            lines.append(f"  [{delta.category}] {delta.summary}")
        return "\n".join(lines)


def enrich_reviewed_proposal(reviewed: ReviewedProposal) -> ResolvedReviewedProposal:
    """Attach resolved definitions and policy/authority deltas to a ``ReviewedProposal``."""
    resolved, deltas = resolved_from_proposal_review(reviewed.details)
    return ResolvedReviewedProposal(
        _owner=reviewed._owner,
        _instance_id=reviewed._instance_id,
        _snapshot=reviewed._snapshot,
        proposal_id=reviewed.proposal_id,
        candidate_digest=reviewed.candidate_digest,
        _summary=reviewed._summary,
        resolved=resolved,
        policy_deltas=deltas,
    )


__all__ = [
    "PolicyAuthorityDelta",
    "PolicyDeltaCategory",
    "ResolvedAuthoringAction",
    "ResolvedAuthoringDefinition",
    "ResolvedAuthoringMap",
    "ResolvedClaimType",
    "ResolvedDefinition",
    "ResolvedLine",
    "ResolvedProcedure",
    "ResolvedProcedureMandate",
    "ResolvedProvider",
    "ResolvedReviewedProposal",
    "ResolvedSubjectKind",
    "ValueOrigin",
    "compute_claim_type_policy_deltas",
    "compute_line_policy_deltas",
    "compute_mandate_policy_deltas",
    "compute_procedure_policy_deltas",
    "compute_provider_policy_deltas",
    "enrich_reviewed_proposal",
    "hydrate_accepted_pipeline_resolved",
    "resolved_from_pipeline_staging",
    "resolved_from_proposal_review",
    "resolved_from_schema_compilation",
]
