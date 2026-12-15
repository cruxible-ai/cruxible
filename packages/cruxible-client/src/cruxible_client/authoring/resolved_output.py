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

import unicodedata
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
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
from cruxible_client.contracts.authoring.inputs import ProcedureMandateInput, lower_authoring_input
from cruxible_client.contracts.authoring.models import SubjectKindAuthoringPayload
from cruxible_client.contracts.canonical import normalize_canonical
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
from cruxible_client.contracts.errors import CanonicalEncodingError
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
from cruxible_client.contracts.write import PreviewLinePins

if TYPE_CHECKING:
    from cruxible_client.authoring.pipeline import Pipeline
    from cruxible_client.authoring.pipeline_staging import (
        LineGrantPreview,
        ResolvedPipelineCode,
    )
    from cruxible_client.authoring.sdk import Cruxible
    from cruxible_client.contracts._root import ProposalReview
    from cruxible_client.contracts.artifacts import ArtifactPin
    from cruxible_client.contracts.authoring.inputs import LineInput, ProviderCodeInput
    from cruxible_client.contracts.canonical_forms import CanonicalTransform
    from cruxible_client.contracts.procedures.authored import ProcedureSpec
    from cruxible_client.contracts.write import PipelinePreviewPins, WriteDefinitionInput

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


def _plain_value(value: Any) -> Any:
    """Recursively convert mappings to sorted plain dicts and NFC-normalize strings."""
    if isinstance(value, str):
        return (
            value
            if value.isascii() or unicodedata.is_normalized("NFC", value)
            else unicodedata.normalize("NFC", value)
        )
    if isinstance(value, Mapping):
        items = [(_plain_value(k), _plain_value(v)) for k, v in value.items()]
        if all(isinstance(k, str) for k, _ in items):
            items.sort(key=lambda item: item[0].encode("utf-8"))
        return dict(items)
    if isinstance(value, list):
        return [_plain_value(v) for v in value]
    if isinstance(value, tuple):
        return tuple(_plain_value(v) for v in value)
    return value


def _to_wire_containers(value: Any) -> Any:
    """Convert read-only mappings and tuples into JSON-compatible dict/list containers."""
    if isinstance(value, Mapping):
        return {k: _to_wire_containers(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_wire_containers(v) for v in value]
    return value


def _canonical_parameters(value: Any) -> Any:
    """Normalize Line parameters identically to server ``LineSpec`` canonicalization."""
    wire = _to_wire_containers(value)
    try:
        return normalize_canonical(wire)
    except CanonicalEncodingError:
        return _plain_value(wire)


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
            "before": _plain_value(self.before),
            "after": _plain_value(self.after),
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


def _summarize_mandate_scope(
    mandate: ProcedureMandate | ProcedureMandateInput,
) -> tuple[dict[str, Any], ...]:
    """Compare authored and pinned scopes by the same semantic fields."""
    if mandate.scope == "observations":
        # Pipeline synthesis expands observations before building a grant.
        raise ValueError("Expected explicit pipeline scope entries")
    rows: list[dict[str, Any]] = []
    for item in mandate.scope:
        claim_type = (
            item.claim_type.removeprefix("ClaimType:")
            if isinstance(item.claim_type, str)
            else item.claim_type.target.name
        )
        entry: dict[str, Any] = {
            "claim_type": claim_type,
            "changes": item.changes.model_dump(mode="json"),
        }
        if item.binding_subject_role != "subject":
            entry["binding_subject_role"] = item.binding_subject_role
        if item.value is not None:
            entry["value"] = item.value.model_dump(mode="json")
        rows.append(entry)
    rows.sort(key=lambda entry: entry["claim_type"].encode("utf-8"))
    return tuple(rows)


def _policy_changes(
    target: str, *fields: tuple[str, PolicyDeltaCategory, Any, Any]
) -> tuple[PolicyAuthorityDelta, ...]:
    changes = []
    for name, category, old, new in fields:
        old = _plain_value(old)
        new = _plain_value(new)
        if old == new:
            continue
        if isinstance(old, datetime) and isinstance(new, datetime):
            old, new = old.isoformat(), new.isoformat()
        if name == "scope":
            summary = f"{target} scope changed ({len(old)} -> {len(new)} entries)"
        elif name in {"source_digest", "wheel_digest", "procedure", "definition_digest"}:
            label = "procedure pin" if name == "procedure" else name
            summary = f"{target} {label}: {(old or 'none')[:19]} -> {(new or 'none')[:19]}"
        else:
            summary = f"{target} {name}: {old!r} -> {new!r}"
        changes.append(PolicyAuthorityDelta(target, name, category, old, new, summary))
    return tuple(changes)


def _procedure_deltas(
    before: ProcedureArtifact | None,
    *,
    activation: str,
    targets: tuple[str, ...],
    predicates: tuple[str, ...],
    definition_digest: str | None = None,
) -> tuple[PolicyAuthorityDelta, ...]:
    if before is None:
        return ()
    old_targets, old_preds = _procedure_targets_and_predicates(before)
    return _policy_changes(
        before.identity.qualified,
        ("activation_policy", "procedure", before.activation_policy, activation),
        ("targets", "targets", old_targets, targets),
        ("predicates", "targets", old_preds, predicates),
        (
            "definition_digest",
            "procedure",
            before.definition_digest,
            definition_digest if definition_digest is not None else before.definition_digest,
        ),
    )


def compute_procedure_policy_deltas(
    before: ProcedureArtifact | None,
    after: ProcedureArtifact,
) -> tuple[PolicyAuthorityDelta, ...]:
    """Compute granular before->after deltas for a Procedure revision."""
    targets, predicates = _procedure_targets_and_predicates(after)
    return _procedure_deltas(
        before,
        activation=after.activation_policy,
        targets=targets,
        predicates=predicates,
        definition_digest=after.definition_digest,
    )


def _provider_deltas(
    before: NamedProviderBuild | None,
    *,
    name: str,
    source: str | None,
    wheel: str | None,
    artifact_format: str | None = None,
    previous_source_digest: str | None = None,
    previous_wheel_digest: str | None = None,
) -> tuple[PolicyAuthorityDelta, ...]:
    target = f"Provider:{name}"
    if before is not None:
        _, _, _, _, previous_wheel_digest, previous_source_digest = _provider_metadata_from_build(
            before
        )
    # A review may carry only a predecessor source digest. Never treat it as a wheel.
    if before is None and previous_wheel_digest is None and previous_source_digest is None:
        return ()
    changes = _policy_changes(
        target,
        (
            "wheel_digest",
            "code",
            previous_wheel_digest,
            wheel if before is not None or previous_wheel_digest is not None else None,
        ),
        ("source_digest", "code", previous_source_digest, source),
    )
    if before is not None and artifact_format is not None:
        changes += _policy_changes(
            target, ("artifact_format", "code", before.artifact_format, artifact_format)
        )
    return changes


def compute_provider_policy_deltas(
    before: NamedProviderBuild | None,
    after: NamedProviderBuild,
    *,
    previous_source_digest: str | None = None,
    previous_wheel_digest: str | None = None,
) -> tuple[PolicyAuthorityDelta, ...]:
    """Compute granular before->after code/wheel/source deltas for a Provider build revision."""
    _, _, _, _, wheel, source = _provider_metadata_from_build(after)
    return _provider_deltas(
        before,
        name=after.provider_name,
        source=source,
        wheel=wheel,
        artifact_format=after.artifact_format,
        previous_source_digest=previous_source_digest,
        previous_wheel_digest=previous_wheel_digest,
    )


def _line_deltas(
    before: LineSpec | None,
    *,
    authority: str,
    procedure: str,
    bindings: Mapping[str, str],
    parameters: object,
) -> tuple[PolicyAuthorityDelta, ...]:
    if before is None:
        return ()
    return _policy_changes(
        before.identity.qualified,
        ("max_authority", "authority", before.max_authority, authority),
        ("procedure", "procedure", before.procedure.artifact_digest, procedure),
        ("bindings", "bindings", PreviewLinePins.binding_refs(before), dict(bindings)),
        (
            "parameters",
            "bindings",
            _canonical_parameters(before.parameters),
            _canonical_parameters(parameters),
        ),
    )


def compute_line_policy_deltas(
    before: LineSpec | None,
    after: LineSpec,
) -> tuple[PolicyAuthorityDelta, ...]:
    """Compute granular before->after authority, binding, and parameter deltas for a Line."""
    return _line_deltas(
        before,
        authority=after.max_authority,
        procedure=after.procedure.artifact_digest,
        bindings=PreviewLinePins.binding_refs(after),
        parameters=after.parameters,
    )


def _mandate_deltas(
    before: ProcedureMandate | None,
    after: ProcedureMandate | ProcedureMandateInput,
    *,
    valid_from: datetime,
    expires_at: datetime,
    scope: tuple[dict[str, Any], ...],
    retired: bool = False,
) -> tuple[PolicyAuthorityDelta, ...]:
    if before is None:
        return ()
    target = before.identity.qualified
    if retired:
        return _policy_changes(target, ("grants", "authority", before.grants, "none"))
    after_ns = tuple(sorted(set(after.namespace or ()), key=str.encode))
    after_subject_creation = tuple(sorted(set(after.subject_creation or ()), key=str.encode))
    return _policy_changes(
        target,
        ("grants", "authority", before.grants, after.grants or "propose"),
        ("expires_at", "expiry", before.expires_at, expires_at),
        ("valid_from", "expiry", before.valid_from, valid_from),
        ("scope", "scope", _summarize_mandate_scope(before), scope),
        ("namespace", "scope", before.namespace, after_ns),
        ("subject_creation", "subject_creation", before.subject_creation, after_subject_creation),
        ("suspended", "authority", before.suspended, after.suspended),
    )


def compute_mandate_policy_deltas(
    before: ProcedureMandate | None,
    after: ProcedureMandate,
) -> tuple[PolicyAuthorityDelta, ...]:
    """Compute granular before->after authority, expiry, scope, and creation deltas."""
    return _mandate_deltas(
        before,
        after,
        valid_from=after.valid_from,
        expires_at=after.expires_at,
        scope=_summarize_mandate_scope(after),
        retired=after.lifecycle.state == "retired",
    )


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
            "parameters": _plain_value(self.parameters),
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
            "scope": _plain_value(list(self.scope)),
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

    def _with_preview_pins(self, preview: PipelinePreviewPins) -> ResolvedAuthoringMap:
        """Replace symbolic references without presenting a preview as accepted."""
        updated_lines: dict[str, ResolvedLine] = {}
        changed_slot_builds: dict[str, dict[str, None]] = {}
        all_preview_builds: dict[str, dict[str, None]] = {}

        def _record_build(target: dict[str, dict[str, None]], ref_str: str) -> None:
            prov_part = ref_str.partition("#")[0].removeprefix("Provider:")
            prov_name, sep, build_key = prov_part.partition("/")
            if sep and build_key:
                target.setdefault(prov_name, {})[build_key] = None

        for item in self._items:
            if not isinstance(item, ResolvedLine):
                continue
            pins = preview.lines.get(item.name)
            if pins is None:
                if item.predecessor is not None:
                    prior_bindings = PreviewLinePins.binding_refs(item.predecessor)
                    deltas = _line_deltas(
                        item.predecessor,
                        authority=item.max_authority,
                        procedure=item.predecessor.procedure.artifact_digest,
                        bindings=prior_bindings,
                        parameters=item.parameters,
                    )
                    updated_lines[item.name] = replace(
                        item,
                        action="unchanged" if not deltas else item.action,
                        bindings=prior_bindings,
                        policy_deltas=deltas,
                    )
                else:
                    updated_lines[item.name] = item
                continue
            prior_bindings = (
                PreviewLinePins.binding_refs(item.predecessor)
                if item.predecessor is not None
                else {}
            )
            for slot, ref_str in pins.bindings.items():
                _record_build(all_preview_builds, ref_str)
                if item.predecessor is None or prior_bindings.get(slot) != ref_str:
                    _record_build(changed_slot_builds, ref_str)
            deltas = _line_deltas(
                item.predecessor,
                authority=item.max_authority,
                procedure=pins.procedure_digest,
                bindings=pins.bindings,
                parameters=item.parameters,
            )
            updated_lines[item.name] = replace(
                item,
                action="revised" if item.predecessor is not None else item.action,
                bindings=pins.bindings,
                policy_deltas=deltas,
            )

        items: list[ResolvedAuthoringDefinition] = []
        for item in self._items:
            if isinstance(item, ResolvedLine):
                items.append(updated_lines[item.name])
            elif isinstance(item, ResolvedProcedure) and item.activation_policy is not None:
                compiled_digest = preview.definition_digests.get(item.name)
                if compiled_digest is None and item.predecessor is not None:
                    deltas = _procedure_deltas(
                        item.predecessor,
                        activation=item.activation_policy,
                        targets=item.targets,
                        predicates=item.predicates,
                        definition_digest=None,
                    )
                    items.append(
                        replace(
                            item,
                            action="unchanged" if not deltas else "revised",
                            policy_deltas=deltas,
                        )
                    )
                else:
                    deltas = _procedure_deltas(
                        item.predecessor,
                        activation=item.activation_policy,
                        targets=item.targets,
                        predicates=item.predicates,
                        definition_digest=compiled_digest,
                    )
                    items.append(
                        replace(
                            item,
                            action="revised" if item.predecessor is not None else item.action,
                            policy_deltas=deltas,
                        )
                    )
            elif isinstance(item, ResolvedProvider):
                changed_keys = changed_slot_builds.get(item.provider_name)
                all_keys = all_preview_builds.get(item.provider_name)
                bk: str | None
                if changed_keys:
                    bk = next(iter(changed_keys))
                elif item.build_key is not None:
                    bk = item.build_key
                elif item.predecessor is not None and not item.policy_deltas:
                    bk = item.predecessor.build_key
                elif all_keys:
                    bk = next(iter(all_keys))
                else:
                    bk = None
                if bk is not None:
                    is_same = (
                        item.predecessor is not None
                        and item.predecessor.build_key == bk
                        and not item.policy_deltas
                    )
                    items.append(
                        replace(
                            item,
                            build_key=bk,
                            action=(
                                "unchanged"
                                if is_same
                                else ("revised" if item.predecessor is not None else item.action)
                            ),
                        )
                    )
                else:
                    items.append(item)
            elif (
                isinstance(item, ResolvedProcedureMandate)
                and item.action != "retired"
                and item.predecessor is not None
            ):
                line_item = updated_lines.get(item.line_name)
                line_unchanged = line_item is not None and line_item.action == "unchanged"
                mandate_unchanged = (
                    not item.policy_deltas
                    and item.predecessor.line.target.name == item.line_name
                    and line_unchanged
                )
                items.append(
                    replace(
                        item,
                        action="unchanged" if mandate_unchanged else "revised",
                    )
                )
            else:
                items.append(item)
        return ResolvedAuthoringMap(tuple(items), base_coordinate=self._base_coordinate)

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
            if PreviewLinePins.binding_refs(before) == PreviewLinePins.binding_refs(after)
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
        bindings=PreviewLinePins.binding_refs(spec),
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


def _bound_provider_refs(
    lines: Iterable[LineSpec],
    names: set[str],
) -> dict[str, tuple[str, ...]]:
    refs: dict[str, dict[str, None]] = {}
    for line in lines:
        for binding in line.bindings.values():
            target = binding.build.target
            name = target.name.partition("/")[0]
            if name in names:
                refs.setdefault(name, {})[target.qualified] = None
    return {name: tuple(vals) for name, vals in refs.items()}


def _prior_provider_refs(
    line_inps: Sequence[LineInput],
    prev_lines: Mapping[str, LineSpec],
    staged_names: set[str],
    explicit_line_name: str | None,
) -> dict[str, str]:
    """Select the prior bound build ref per staged provider, preferring targeted Lines."""
    if not staged_names or not prev_lines:
        return {}
    all_refs = _bound_provider_refs(prev_lines.values(), staged_names)
    prior: dict[str, str] = {}
    for prov_name in staged_names:
        targeted_prev = [
            prev_lines[line_inp.name]
            for line_inp in line_inps
            if line_inp.name in prev_lines
            and (
                (explicit_line_name is not None and line_inp.name == explicit_line_name)
                or any(
                    str(val).removeprefix("Provider:").partition("#")[0] == prov_name
                    for val in (line_inp.bindings or {}).values()
                )
            )
        ]
        targeted_refs = _bound_provider_refs(targeted_prev, {prov_name}).get(prov_name, ())
        candidates = targeted_refs or all_refs.get(prov_name, ())
        if candidates:
            prior[prov_name] = candidates[0]
    return prior


def _provider_matches_prior(
    prov_inp: ProviderCodeInput,
    prior_prov: NamedProviderBuild | None,
    prov_deltas: tuple[PolicyAuthorityDelta, ...],
) -> bool:
    """Return True when staged provider code matches ``prior_prov`` without rebuilding."""
    if prior_prov is None or prov_deltas:
        return False
    dist = prior_prov.runtime_artifact.distribution
    if prov_inp.artifact_kind == "cas_python":
        return (
            isinstance(dist, ProviderCasSourcePin)
            and dist.sha256 == prov_inp.source_digest
            and dist.filename == prov_inp.filename
            and dist.version == prov_inp.version
            and dist.binding == prov_inp.pipeline_binding
        )
    if prov_inp.artifact_kind == "cas_wheel":
        return (
            isinstance(dist, ProviderCasWheelPin)
            and dist.sha256 == prov_inp.source_digest
            and dist.filename == prov_inp.filename
            and dist.version == prov_inp.version
            and dist.lock_sha256 == prov_inp.lock_digest
            and dist.dependency_wheels == prov_inp.dependency_wheels
            and dist.offline == prov_inp.offline
            and dist.extras == prov_inp.extras
            and dist.source_sha256 == prov_inp.source_sha256
        )
    return False


def _normalize_procedure_definition_for_compare(
    definition_dict: Mapping[str, Any],
    *,
    generated_roles: frozenset[str],
) -> dict[str, Any]:
    from cruxible_client.contracts.procedures.models import ProcedureDefinition

    data = ProcedureDefinition.model_validate(definition_dict).model_dump(mode="json")
    for slot in (data.get("slots") or {}).values():
        if isinstance(slot, dict) and isinstance(slot.get("capability"), dict):
            slot["capability"].pop("digest", None)
    for node in data.get("nodes") or ():
        if isinstance(node, dict) and node.get("kind") == "post_inbox":
            contract = node.get("contract")
            if isinstance(contract, dict):
                contract.pop("digest", None)
    role_fields = {
        "input": "contract_in",
        "output": "contract_out",
        "params": "parameter_contract",
    }
    for role in generated_roles:
        field_name = role_fields.get(role)
        if field_name and isinstance(data.get(field_name), dict):
            target = data[field_name].get("target")
            if isinstance(target, dict) and isinstance(target.get("name"), str):
                target["name"] = target["name"].partition("/v")[0]
    return data


def _procedure_definition_matches_prior(
    spec: ProcedureSpec,
    prev_proc: ProcedureArtifact,
) -> bool:
    """Compare non-pin compiled structure of ``spec`` against ``prev_proc`` locally."""
    from cruxible_client.contracts.procedures.authored import lower_procedure_spec
    from cruxible_client.contracts.procedures.decompile import decompile_procedure

    try:
        lowered_cur = lower_procedure_spec(spec)
        gen_roles = frozenset(lowered_cur.generated)
        lowered_prev = lower_procedure_spec(decompile_procedure(prev_proc))
        norm_cur = _normalize_procedure_definition_for_compare(
            lowered_cur.definition,
            generated_roles=gen_roles,
        )
        norm_prev = _normalize_procedure_definition_for_compare(
            lowered_prev.definition,
            generated_roles=gen_roles,
        )
    except (ValueError, KeyError):
        return False
    return norm_cur == norm_prev


def _select_hydrated_provider_build(
    item: ResolvedProvider,
    candidate_refs: Sequence[str],
    envelopes: Mapping[str, Mapping[str, Any]],
    *,
    changed_slot_refs: set[str],
) -> NamedProviderBuild | None:
    """Select the accepted provider build matching ``item`` across multi-Line refs."""
    candidates: list[tuple[str, NamedProviderBuild]] = []
    for pref in candidate_refs:
        env = envelopes.get(pref)
        if env is not None:
            candidates.append((pref, NamedProviderBuild.model_validate(env)))
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0][1]

    if item.build_key is not None:
        for pref, build in candidates:
            if pref == item.identity or build.build_key == item.build_key:
                return build

    def _matches_digests(build: NamedProviderBuild) -> bool:
        _, _, _, _, b_wheel, b_source = _provider_metadata_from_build(build)
        return b_wheel == item.wheel_digest and b_source == item.source_digest

    def _matches_metadata(build: NamedProviderBuild) -> bool:
        _, b_filename, b_fn_name, _, b_wheel, b_source = _provider_metadata_from_build(build)
        if b_wheel != item.wheel_digest or b_source != item.source_digest:
            return False
        if item.filename is not None and b_filename != item.filename:
            return False
        if item.function_name is not None and b_fn_name != item.function_name:
            return False
        return True

    for pref, build in candidates:
        if pref in changed_slot_refs and _matches_metadata(build):
            return build
    for pref, build in candidates:
        if pref in changed_slot_refs and _matches_digests(build):
            return build
    for _pref, build in candidates:
        if _matches_metadata(build):
            return build
    for _pref, build in candidates:
        if _matches_digests(build):
            return build
    for pref, build in candidates:
        if pref in changed_slot_refs:
            return build
    return candidates[0][1]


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
        ProcedureInput,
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
    input_names = tuple(inp.name for inp in pipe.inputs)
    target_kinds = tuple(sorted({target.subject_kind for _, target in pipe.outputs}))
    target_preds = tuple(sorted({f.predicate for _, target in pipe.outputs for f in target.fields}))
    prev_targets_tuple, prev_preds_tuple = (
        _procedure_targets_and_predicates(prev_proc) if prev_proc is not None else ((), ())
    )
    spec = next(
        (
            d.spec
            for d in compiled_defs
            if isinstance(d, ProcedureInput) and d.spec.procedure == pipe.name
        ),
        None,
    )
    if spec is None:
        raise PipelineError(f"Missing synthesized Procedure for {pipe.name!r}")
    activation = spec.activation
    proc_def_matches = prev_proc is not None and _procedure_definition_matches_prior(
        spec, prev_proc
    )
    proc_deltas = _procedure_deltas(
        prev_proc,
        activation=activation,
        targets=target_kinds,
        predicates=target_preds,
        definition_digest=(
            None if prev_proc is None or proc_def_matches else f"Procedure:{pipe.name}"
        ),
    )
    proc_unchanged = prev_proc is not None and proc_def_matches and not proc_deltas
    proc_action: ResolvedAuthoringAction = (
        "unchanged" if proc_unchanged else ("revised" if prev_proc is not None else "created")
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
        "activation_policy": (
            "inherited"
            if (prev_proc is not None and prev_proc.activation_policy == activation)
            else ("explicit" if prev_proc is not None else "defaulted")
        ),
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
            activation_policy=activation,
            inputs=input_names,
            targets=target_kinds,
            predicates=target_preds,
            digest=None,
            coordinate=None,
            base_coordinate=eff_base,
            predecessor=prev_proc,
            policy_deltas=proc_deltas,
        )
    )

    # 2. ResolvedProvider (when executable code is staged via ProviderCodeInput)
    prev_lines = {
        line.name: LineSpec.model_validate(existing_envelopes[f"Line:{line.name}"])
        for line in line_inps
        if f"Line:{line.name}" in existing_envelopes
    }
    # Slot names are user-defined for composed pipelines. Resolve each affected
    # provider once by its pinned identity, preferring targeted Lines when multi-Line.
    staged_names = {item.provider_name for item in prov_inps}
    prior_refs = _prior_provider_refs(line_inps, prev_lines, staged_names, explicit_line_name)
    prov_envs = _fetch_proof_envelopes(cx, list(prior_refs.values()), at=eff_base)
    unchanged_providers: dict[str, NamedProviderBuild] = {}
    for prov_inp in prov_inps:
        ref = prior_refs.get(prov_inp.provider_name)
        prior_prov = (
            NamedProviderBuild.model_validate(prov_envs[ref])
            if ref is not None and ref in prov_envs
            else None
        )
        is_prov_rev = prior_prov is not None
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
        prov_deltas = _provider_deltas(
            prior_prov,
            name=prov_inp.provider_name,
            source=eff_source_digest,
            wheel=eff_wheel_digest,
        )
        prov_unchanged = _provider_matches_prior(prov_inp, prior_prov, prov_deltas)
        if prov_unchanged and prior_prov is not None:
            unchanged_providers[prov_inp.provider_name] = prior_prov
        prov_action: ResolvedAuthoringAction = (
            "unchanged" if prov_unchanged else ("revised" if is_prov_rev else "created")
        )
        entries.append(
            ResolvedProvider(
                provider_name=prov_inp.provider_name,
                build_key=(
                    prior_prov.build_key if (prov_unchanged and prior_prov is not None) else None
                ),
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
                policy_deltas=prov_deltas,
            )
        )

    # 3. ResolvedLine
    line_actions_by_name: dict[str, ResolvedAuthoringAction] = {}
    for line_inp in line_inps:
        prev_line = prev_lines.get(line_inp.name)
        is_line_rev = prev_line is not None
        is_target_line = explicit_line_name is None or line_inp.name == explicit_line_name
        eff_max_auth: Literal["observe", "propose", "settle"] = line_inp.max_authority or "propose"
        line_bindings = {str(k): str(v) for k, v in (line_inp.bindings or {}).items()}
        if prev_line is not None and unchanged_providers:
            prior_binding_refs = PreviewLinePins.binding_refs(prev_line)
            for slot, ref_str in list(line_bindings.items()):
                prov_part, sep, op_part = ref_str.partition("#")
                if not sep or "/" in prov_part:
                    continue
                clean_prov = prov_part.removeprefix("Provider:")
                matched_prior = unchanged_providers.get(clean_prov)
                if matched_prior is None:
                    continue
                expected_pinned = f"{matched_prior.identity.name}#{op_part}"
                if prior_binding_refs.get(slot) == expected_pinned:
                    line_bindings[slot] = expected_pinned
        line_params = _canonical_parameters(dict(line_inp.parameters or {}))
        bindings_unchanged = (
            prev_line is not None and PreviewLinePins.binding_refs(prev_line) == line_bindings
        )
        line_attr: dict[str, ValueOrigin] = {
            "name": (
                "inherited"
                if is_line_rev
                else ("explicit" if explicit_line_name is not None else "inferred")
            ),
            "procedure_name": (
                "inherited"
                if (
                    prev_line is not None
                    and prev_line.procedure.target.name == (line_inp.procedure_name or pipe.name)
                )
                else "explicit"
            ),
            "max_authority": (
                "explicit"
                if (is_target_line and explicit_mandate is not None)
                else (
                    "inherited"
                    if (prev_line is not None and prev_line.max_authority == eff_max_auth)
                    else "defaulted"
                )
            ),
            "bindings": (
                "inherited"
                if (not is_target_line and bindings_unchanged)
                else (
                    "explicit"
                    if (is_target_line and (explicit_bindings or explicit_provider is not None))
                    else (
                        "inherited"
                        if bindings_unchanged
                        else (
                            "inferred"
                            if (is_target_line and resolved_code is not None)
                            else ("inherited" if is_line_rev else "inferred")
                        )
                    )
                )
            ),
            "parameters": (
                "explicit"
                if (is_target_line and explicit_parameters is not None)
                else (
                    "inherited"
                    if (
                        prev_line is not None
                        and _canonical_parameters(prev_line.parameters) == line_params
                    )
                    else "defaulted"
                )
            ),
        }
        # A local plan knows the procedure identity but has no compiler pins.
        # Surface a known revision symbolically until the compiled preview arrives.
        procedure = f"Procedure:{line_inp.procedure_name}"
        if (
            prev_line is not None
            and prev_line.procedure.target.name == line_inp.procedure_name
            and proc_unchanged
        ):
            procedure = prev_line.procedure.artifact_digest
        line_deltas = _line_deltas(
            prev_line,
            authority=eff_max_auth,
            procedure=procedure,
            bindings=line_bindings,
            parameters=line_params,
        )
        line_unchanged = (
            prev_line is not None and not line_deltas and line_inp.findings == prev_line.findings
        )
        line_action: ResolvedAuthoringAction = (
            "unchanged" if line_unchanged else ("revised" if is_line_rev else "created")
        )
        line_actions_by_name[line_inp.name] = line_action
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
                policy_deltas=line_deltas,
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
            m_deltas = (
                _mandate_deltas(
                    prev_m,
                    m_inp,
                    valid_from=prev_m.valid_from,
                    expires_at=prev_m.expires_at,
                    scope=(),
                    retired=True,
                )
                if prev_m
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
        m_line_name = m_inp.line_name or pipe.name
        is_target_mandate = explicit_line_name is None or m_line_name == explicit_line_name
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
        scope_dicts = _summarize_mandate_scope(m_inp)
        prev_scope = _summarize_mandate_scope(prev_m) if prev_m is not None else None
        ns = tuple(sorted(set(m_inp.namespace or ()), key=str.encode))
        subj_create = tuple(sorted(set(m_inp.subject_creation or ()), key=str.encode))
        m_attr = {
            "grants": (
                "explicit"
                if (is_target_mandate and explicit_mandate is not None)
                else (
                    "inherited"
                    if (prev_m is not None and prev_m.grants == eff_grants)
                    else "defaulted"
                )
            ),
            "valid_from": (
                "explicit"
                if (is_target_mandate and explicit_valid_from is not None)
                else (
                    "inherited"
                    if (prev_m is not None and prev_m.valid_from == eff_valid_from)
                    else "defaulted"
                )
            ),
            "expires_at": (
                "explicit"
                if (is_target_mandate and explicit_expires is not None)
                else (
                    "inherited"
                    if (prev_m is not None and prev_m.expires_at == eff_exp_at)
                    else "defaulted"
                )
            ),
            "namespace": (
                "explicit"
                if (is_target_mandate and explicit_allow_create is not None)
                else (
                    "inherited" if (prev_m is not None and prev_m.namespace == ns) else "inferred"
                )
            ),
            "scope": (
                "explicit"
                if (is_target_mandate and explicit_scope is not None)
                else (
                    "inherited"
                    if (prev_m is not None and prev_scope == scope_dicts)
                    else "inferred"
                )
            ),
            "subject_creation": (
                "explicit"
                if (is_target_mandate and explicit_allow_create is not None)
                else (
                    "inherited"
                    if (prev_m is not None and prev_m.subject_creation == subj_create)
                    else "inferred"
                )
            ),
            "suspended": (
                "inherited"
                if (prev_m is not None and prev_m.suspended == bool(m_inp.suspended))
                else ("explicit" if (prev_m is not None or m_inp.suspended) else "defaulted")
            ),
        }
        if (
            grant_preview is not None
            and is_target_mandate
            and grant_preview.line_name == m_line_name
            and grant_preview.mandate_name == m_inp.name
        ):
            for k, v in grant_preview.attribution.items():
                if k in m_attr:
                    m_attr[k] = v
        mandate_deltas = _mandate_deltas(
            prev_m, m_inp, valid_from=eff_valid_from, expires_at=eff_exp_at, scope=scope_dicts
        )
        mandate_unchanged = (
            prev_m is not None
            and not mandate_deltas
            and prev_m.line.target.name == m_line_name
            and line_actions_by_name.get(m_line_name) == "unchanged"
        )
        m_action = "unchanged" if mandate_unchanged else ("revised" if is_m_rev else "created")
        entries.append(
            ResolvedProcedureMandate(
                name=m_inp.name,
                line_name=m_line_name,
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
                policy_deltas=mandate_deltas,
            )
        )

    return ResolvedAuthoringMap(tuple(entries), coordinate=None, base_coordinate=eff_base)


def hydrate_accepted_pipeline_resolved(
    cx: Cruxible,
    resolved: ResolvedAuthoringMap,
    *,
    accepted_coordinate: AcceptedCoordinate,
    base_coordinate: AcceptedCoordinate | None = None,
    unchanged: bool = False,
    pin_coordinate: bool = True,
) -> ResolvedAuthoringMap:
    """Hydrate accepted Procedure/Provider/Line/Mandate envelopes at ``accepted_coordinate``."""
    target_coord = accepted_coordinate if pin_coordinate else None
    eff_base = base_coordinate if base_coordinate is not None else resolved.base_coordinate
    has_pipeline_items = any(
        isinstance(
            item,
            (ResolvedProcedure, ResolvedProvider, ResolvedLine, ResolvedProcedureMandate),
        )
        for item in resolved._items  # noqa: SLF001
    )
    if not has_pipeline_items:
        return resolved.with_coordinate(target_coord, base_coordinate=eff_base)

    def _effective_action(
        item: ResolvedAuthoringDefinition,
        hydrated_artifact: object,
        predecessor: object | None,
    ) -> ResolvedAuthoringAction:
        if unchanged:
            return "unchanged"
        if item.action == "retired":
            return "retired"
        if predecessor is None:
            return "created"
        if hydrated_artifact == predecessor:
            return "unchanged"
        return "revised"

    # Fast path for unchanged writes at the exact staging base: reuse predecessors
    # already fetched at base_coordinate without any extra HTTP calls.
    if (
        unchanged
        and resolved.base_coordinate is not None
        and accepted_coordinate.git_oid == resolved.base_coordinate.git_oid
        and all(
            item.predecessor is not None
            for item in resolved._items  # noqa: SLF001
            if isinstance(
                item,
                (ResolvedProcedure, ResolvedProvider, ResolvedLine, ResolvedProcedureMandate),
            )
        )
    ):
        reused: list[ResolvedAuthoringDefinition] = []
        for item in resolved._items:  # noqa: SLF001
            if isinstance(item, ResolvedProcedure) and item.predecessor is not None:
                reused.append(
                    _resolved_procedure_from_artifact(
                        item.predecessor,
                        action="unchanged",
                        attribution=item.attribution,
                        coordinate=target_coord,
                        base_coordinate=eff_base,
                        predecessor=item.predecessor,
                        inputs=item.inputs,
                    )
                )
            elif isinstance(item, ResolvedLine) and item.predecessor is not None:
                reused.append(
                    _resolved_line_from_spec(
                        item.predecessor,
                        action="unchanged",
                        attribution=item.attribution,
                        coordinate=target_coord,
                        base_coordinate=eff_base,
                        predecessor=item.predecessor,
                    )
                )
            elif isinstance(item, ResolvedProcedureMandate) and item.predecessor is not None:
                reused.append(
                    _resolved_mandate_from_artifact(
                        item.predecessor,
                        action="unchanged",
                        attribution=item.attribution,
                        coordinate=target_coord,
                        base_coordinate=eff_base,
                        predecessor=item.predecessor,
                        expires=item.expires,
                    )
                )
            elif isinstance(item, ResolvedProvider) and item.predecessor is not None:
                reused.append(
                    _resolved_provider_from_build(
                        item.predecessor,
                        action="unchanged",
                        attribution=item.attribution,
                        coordinate=target_coord,
                        base_coordinate=eff_base,
                        predecessor=item.predecessor,
                    )
                )
            elif isinstance(item, ResolvedClaimType):
                reused.append(
                    replace(item, action="unchanged", policy_deltas=()).with_coordinate(
                        target_coord, base_coordinate=eff_base
                    )
                )
            else:
                reused.append(item.with_coordinate(target_coord, base_coordinate=eff_base))
        return ResolvedAuthoringMap(
            tuple(reused),
            coordinate=target_coord,
            base_coordinate=eff_base,
        )

    refs: list[str] = []
    for item in resolved._items:  # noqa: SLF001
        if isinstance(item, (ResolvedProcedure, ResolvedLine, ResolvedProcedureMandate)):
            refs.append(item.identity)
        elif isinstance(item, ResolvedProvider) and item.build_key:
            refs.append(item.identity)
    envelopes = _fetch_proof_envelopes(cx, refs, at=accepted_coordinate)

    # Discover all distinct accepted Provider build keys from hydrated Lines' bindings.
    hydrated_lines: dict[str, LineSpec] = {
        item.name: LineSpec.model_validate(envelopes[item.identity])
        for item in resolved.lines.values()
        if item.identity in envelopes
    }
    changed_slot_refs: set[str] = set()
    for line_item in resolved.lines.values():
        hydrated_spec = hydrated_lines.get(line_item.name)
        if hydrated_spec is None:
            continue
        for slot, binding in hydrated_spec.bindings.items():
            if line_item.predecessor is None or line_item.predecessor.bindings.get(slot) != binding:
                changed_slot_refs.add(binding.build.target.qualified)

    provider_refs_by_name = _bound_provider_refs(
        hydrated_lines.values(),
        {item.provider_name for item in resolved.providers.values()},
    )
    missing_prov_refs: list[str] = []
    for item in resolved._items:  # noqa: SLF001
        if isinstance(item, ResolvedProvider):
            for pref in provider_refs_by_name.get(item.provider_name, ()):
                if pref not in envelopes:
                    missing_prov_refs.append(pref)
    if missing_prov_refs:
        envelopes.update(_fetch_proof_envelopes(cx, missing_prov_refs, at=accepted_coordinate))

    hydrated: list[ResolvedAuthoringDefinition] = []
    for item in resolved._items:  # noqa: SLF001
        if isinstance(item, ResolvedProcedure):
            env = envelopes.get(item.identity)
            if env is not None:
                art = ProcedureArtifact.model_validate(env)
                res_proc = _resolved_procedure_from_artifact(
                    art,
                    action=_effective_action(item, art, item.predecessor),
                    attribution=item.attribution,
                    coordinate=target_coord,
                    base_coordinate=eff_base,
                    predecessor=item.predecessor,
                    inputs=item.inputs,
                )
                hydrated.append(replace(res_proc, policy_deltas=()) if unchanged else res_proc)
                continue
        elif isinstance(item, ResolvedLine):
            spec = hydrated_lines.get(item.name)
            if spec is not None:
                res_line = _resolved_line_from_spec(
                    spec,
                    action=_effective_action(item, spec, item.predecessor),
                    attribution=item.attribution,
                    coordinate=target_coord,
                    base_coordinate=eff_base,
                    predecessor=item.predecessor,
                )
                hydrated.append(replace(res_line, policy_deltas=()) if unchanged else res_line)
                continue
        elif isinstance(item, ResolvedProcedureMandate):
            env = envelopes.get(item.identity)
            if env is not None:
                mandate = ProcedureMandate.model_validate(env)
                res_mandate = _resolved_mandate_from_artifact(
                    mandate,
                    action=_effective_action(item, mandate, item.predecessor),
                    attribution=item.attribution,
                    coordinate=target_coord,
                    base_coordinate=eff_base,
                    predecessor=item.predecessor,
                    expires=item.expires,
                )
                hydrated.append(
                    replace(res_mandate, policy_deltas=()) if unchanged else res_mandate
                )
                continue
        elif isinstance(item, ResolvedProvider):
            candidate_refs = dict.fromkeys(provider_refs_by_name.get(item.provider_name, ()))
            if item.build_key:
                candidate_refs[item.identity] = None
            build = _select_hydrated_provider_build(
                item,
                tuple(candidate_refs),
                envelopes,
                changed_slot_refs=changed_slot_refs,
            )
            if build is not None:
                res_prov = _resolved_provider_from_build(
                    build,
                    action=_effective_action(item, build, item.predecessor),
                    attribution=item.attribution,
                    coordinate=target_coord,
                    base_coordinate=eff_base,
                    predecessor=item.predecessor,
                )
                hydrated.append(replace(res_prov, policy_deltas=()) if unchanged else res_prov)
                continue
        elif unchanged and isinstance(item, ResolvedClaimType):
            hydrated.append(
                replace(item, action="unchanged", policy_deltas=()).with_coordinate(
                    target_coord, base_coordinate=eff_base
                )
            )
            continue
        hydrated.append(item.with_coordinate(target_coord, base_coordinate=eff_base))

    return ResolvedAuthoringMap(
        tuple(hydrated),
        coordinate=target_coord,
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
