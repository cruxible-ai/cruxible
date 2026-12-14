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

from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal, Protocol, cast, runtime_checkable

from cruxible_client.authoring.approval import ReviewedProposal
from cruxible_client.authoring.schema import SubjectSchemaCompilation
from cruxible_client.contracts.artifacts import ArtifactIdentity, ArtifactLifecycle
from cruxible_client.contracts.authoring.inputs import lower_authoring_input
from cruxible_client.contracts.authoring.models import SubjectKindAuthoringPayload
from cruxible_client.contracts.claim_type_inputs import (
    ValueOrigin,
    default_evidence_policy,
    default_resolution_policy,
    format_human_iso_duration,
    identity_evidence_policy,
)
from cruxible_client.contracts.claim_type_structure import HistoricalClaimRole, active_claim_roles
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
from cruxible_client.contracts.errors import FormatError
from cruxible_client.contracts.identity_normalizers import NoneNormalizer
from cruxible_client.contracts.policies import (
    ClaimAdmissionPolicy,
    ClaimEvidenceAdmissionPolicy,
    ClaimResolutionPolicy,
    ClaimVerdict,
    CorroborationRequirement,
    FreezeRequirement,
)
from cruxible_client.contracts.projection import AcceptedCoordinate
from cruxible_client.contracts.public_names import public_name
from cruxible_client.contracts.shapes import EnumType, FieldType, StringType, SubjectType
from cruxible_client.contracts.subject_kinds import (
    SubjectKeyRule,
    SubjectKind,
    SubjectKindIdentityRule,
    SubjectKindKeys,
    SubjectKindMinted,
    subject_kind_digest,
)

if TYPE_CHECKING:
    from cruxible_client.contracts._root import ProposalReview
    from cruxible_client.contracts.artifacts import ArtifactPin
    from cruxible_client.contracts.canonical_forms import CanonicalTransform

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


ResolvedDefinition = ResolvedClaimType | ResolvedSubjectKind | ResolvedAuthoringDefinition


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

    def __getitem__(self, key: str) -> Any:
        if key in self._by_identity:
            return self._by_identity[key]
        if key in self._display_keys:
            return self._display_keys[key]
        if key in self._colliding_names:
            options = ", ".join(repr(ident) for ident in self._colliding_names[key])
            raise KeyError(
                f"ambiguous short name {key!r} matches multiple artifact kinds; use one of: "
                f"{options}"
            )
        raise KeyError(key)

    def __contains__(self, key: object) -> bool:
        return isinstance(key, str) and (key in self._display_keys or key in self._by_identity)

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
    if before is not None:
        attr: dict[str, ValueOrigin] = {
            "predicate": "inherited",
            "allowed_subject_kinds": (
                "inherited"
                if before.allowed_subject_kinds == after.allowed_subject_kinds
                else "explicit"
            ),
            "cardinality": "inherited" if before.cardinality == after.cardinality else "explicit",
            "value": "inherited" if before.value == after.value else "explicit",
            "value_type": "inherited" if before.value == after.value else "explicit",
            "permitted_roles": (
                "inherited" if before.permitted_roles == after.permitted_roles else "explicit"
            ),
            "default_role": (
                "inherited" if before.default_role == after.default_role else "explicit"
            ),
            "referent_sensitivity": (
                "inherited"
                if before.referent_sensitivity == after.referent_sensitivity
                else "explicit"
            ),
            "evidence_requirement": (
                "inherited"
                if before.evidence_requirement == after.evidence_requirement
                else "explicit"
            ),
            "revision_evidence": (
                "inherited" if before.revision_evidence == after.revision_evidence else "explicit"
            ),
            "evidence_admission_policy": (
                "inherited"
                if before.evidence_admission_policy == after.evidence_admission_policy
                else "explicit"
            ),
            "evidence_freshness": (
                "inherited" if before.evidence_freshness == after.evidence_freshness else "explicit"
            ),
            "attestation_consequence_policy": (
                "inherited"
                if before.attestation_consequence_policy == after.attestation_consequence_policy
                else "explicit"
            ),
            "unsure_hold_for": (
                "inherited" if before.unsure_hold_for == after.unsure_hold_for else "explicit"
            ),
            "description": "inherited" if before.description == after.description else "explicit",
            "member_descriptions": (
                "inherited"
                if before.member_descriptions == after.member_descriptions
                else "explicit"
            ),
            "canonical_form": (
                "inherited" if before.canonical_form == after.canonical_form else "explicit"
            ),
            "inverse": "inherited" if before.inverse == after.inverse else "explicit",
            "requires_complete_input": (
                "inherited"
                if before.requires_complete_input == after.requires_complete_input
                else "explicit"
            ),
            "incomplete_fallback": (
                "inherited"
                if before.incomplete_fallback == after.incomplete_fallback
                else "explicit"
            ),
            "pins": "inherited" if before.pins == after.pins else "explicit",
        }
        if isinstance(after.value, EnumType):
            attr["enum_members"] = attr["value"]
        if isinstance(after.value, SubjectType):
            attr["ref_target_kind"] = attr["value"]
        attr["contracts"] = (
            "inherited"
            if _non_self_contracts(before.evidence_admission_policy)
            == _non_self_contracts(after.evidence_admission_policy)
            else "explicit"
        )
        attr["evidence_freshness.stale_after"] = attr["evidence_freshness"]
        attr["evidence_stale_after"] = attr["evidence_freshness"]

        prec_roles_o: ValueOrigin = (
            "inherited" if before.precedence.roles == after.precedence.roles else "explicit"
        )
        prec_rev_o: ValueOrigin = (
            "inherited"
            if before.precedence.revisable_by_procedures == after.precedence.revisable_by_procedures
            else "explicit"
        )
        attr["precedence.roles"] = prec_roles_o
        attr["precedence.revisable_by_procedures"] = prec_rev_o
        attr["precedence"] = "explicit" if "explicit" in (prec_roles_o, prec_rev_o) else "inherited"

        res_any_explicit = False
        for sub in (
            "cardinality",
            "eligible_verdicts",
            "required_basis_kinds",
            "require_current",
            "selector",
            "conflict_result",
        ):
            sub_origin: ValueOrigin = (
                "inherited"
                if getattr(before.resolution_policy, sub) == getattr(after.resolution_policy, sub)
                else "explicit"
            )
            if sub_origin == "explicit":
                res_any_explicit = True
            attr[f"resolution_policy.{sub}"] = sub_origin
            if sub != "cardinality":
                attr[sub] = sub_origin
        attr["resolution_policy"] = "explicit" if res_any_explicit else "inherited"

        corrob_o: ValueOrigin = (
            "inherited"
            if before.admission_policy.corroboration_requirements
            == after.admission_policy.corroboration_requirements
            else "explicit"
        )
        freeze_o: ValueOrigin = (
            "inherited"
            if before.admission_policy.freeze_requirements
            == after.admission_policy.freeze_requirements
            else "explicit"
        )
        attr["admission_policy.corroboration_requirements"] = corrob_o
        attr["corroboration_requirements"] = corrob_o
        attr["admission_policy.freeze_requirements"] = freeze_o
        attr["freeze_requirements"] = freeze_o
        attr["admission_policy"] = "explicit" if "explicit" in (corrob_o, freeze_o) else "inherited"
        if action == "retired":
            attr["lifecycle"] = "explicit"
        return attr

    # Created ClaimType: compare against canonical new-ClaimType defaults.
    inferred_kind = after.predicate.rpartition(".")[0]
    default_roles = (after.default_role or "normative",)
    default_ev_req = "captured" if set(after.permitted_roles) == {"observation"} else "self"
    default_cf = ("nfc", "trim") if isinstance(after.value, (StringType, EnumType)) else ()
    default_res = ClaimResolutionPolicy.model_validate(default_resolution_policy(after.cardinality))
    default_prec = ClaimPrecedence()
    default_adm = ClaimAdmissionPolicy()

    # Check if evidence_admission_policy matches default_evidence_policy with zero shaped contracts.
    ev_policy_defaulted = False
    try:
        base_ev = ClaimEvidenceAdmissionPolicy.model_validate(
            identity_evidence_policy(
                default_evidence_policy(
                    active_claim_roles(after.permitted_roles), after.evidence_requirement, ()
                ),
                identities={},
            )
        )
        ev_policy_defaulted = base_ev == after.evidence_admission_policy
    except (FormatError, ValueError):
        ev_policy_defaulted = False

    attr = {
        "predicate": "explicit",
        "allowed_subject_kinds": (
            "inferred" if after.allowed_subject_kinds == (inferred_kind,) else "explicit"
        ),
        "cardinality": "explicit",
        "value": "explicit",
        "value_type": "explicit",
        "permitted_roles": "defaulted" if after.permitted_roles == default_roles else "explicit",
        "default_role": "defaulted" if after.default_role is None else "explicit",
        "referent_sensitivity": (
            "defaulted" if after.referent_sensitivity == "identity" else "explicit"
        ),
        "evidence_requirement": (
            "defaulted" if after.evidence_requirement == default_ev_req else "explicit"
        ),
        "revision_evidence": ("defaulted" if after.revision_evidence == "replace" else "explicit"),
        "evidence_admission_policy": "defaulted" if ev_policy_defaulted else "explicit",
        "evidence_freshness": "defaulted" if after.evidence_freshness is None else "explicit",
        "attestation_consequence_policy": (
            "defaulted" if after.attestation_consequence_policy is None else "explicit"
        ),
        "unsure_hold_for": "defaulted" if after.unsure_hold_for is None else "explicit",
        "description": "defaulted" if after.description is None else "explicit",
        "member_descriptions": "defaulted" if not after.member_descriptions else "explicit",
        "canonical_form": "defaulted" if after.canonical_form == default_cf else "explicit",
        "inverse": "defaulted" if after.inverse is None else "explicit",
        "requires_complete_input": (
            "defaulted" if not after.requires_complete_input else "explicit"
        ),
        "incomplete_fallback": "defaulted" if after.incomplete_fallback is None else "explicit",
        "pins": "defaulted" if not after.pins else "explicit",
    }
    if isinstance(after.value, EnumType):
        attr["enum_members"] = "explicit"
    if isinstance(after.value, SubjectType):
        attr["ref_target_kind"] = "explicit"
    attr["contracts"] = (
        "explicit" if _non_self_contracts(after.evidence_admission_policy) else "defaulted"
    )
    attr["evidence_freshness.stale_after"] = attr["evidence_freshness"]
    attr["evidence_stale_after"] = attr["evidence_freshness"]

    prec_roles_d: ValueOrigin = (
        "defaulted" if after.precedence.roles == default_prec.roles else "explicit"
    )
    prec_rev_d: ValueOrigin = (
        "defaulted"
        if after.precedence.revisable_by_procedures == default_prec.revisable_by_procedures
        else "explicit"
    )
    attr["precedence.roles"] = prec_roles_d
    attr["precedence.revisable_by_procedures"] = prec_rev_d
    attr["precedence"] = "explicit" if "explicit" in (prec_roles_d, prec_rev_d) else "defaulted"

    res_any_explicit = False
    for sub in (
        "cardinality",
        "eligible_verdicts",
        "required_basis_kinds",
        "require_current",
        "selector",
        "conflict_result",
    ):
        sub_origin = (
            "defaulted"
            if getattr(after.resolution_policy, sub) == getattr(default_res, sub)
            else "explicit"
        )
        if sub_origin == "explicit":
            res_any_explicit = True
        attr[f"resolution_policy.{sub}"] = sub_origin
        if sub != "cardinality":
            attr[sub] = sub_origin
    attr["resolution_policy"] = "explicit" if res_any_explicit else "defaulted"

    corrob_d: ValueOrigin = (
        "defaulted"
        if after.admission_policy.corroboration_requirements
        == default_adm.corroboration_requirements
        else "explicit"
    )
    freeze_d: ValueOrigin = (
        "defaulted"
        if after.admission_policy.freeze_requirements == default_adm.freeze_requirements
        else "explicit"
    )
    attr["admission_policy.corroboration_requirements"] = corrob_d
    attr["corroboration_requirements"] = corrob_d
    attr["admission_policy.freeze_requirements"] = freeze_d
    attr["freeze_requirements"] = freeze_d
    attr["admission_policy"] = "explicit" if "explicit" in (corrob_d, freeze_d) else "defaulted"
    return attr


def _infer_subject_kind_review_attribution(
    before: SubjectKind | None,
    after: SubjectKind,
) -> dict[str, ValueOrigin]:
    if before is not None:
        return {
            "kind": "inherited",
            "identity_rule": (
                "inherited" if before.identity_rule == after.identity_rule else "explicit"
            ),
            "keys": "inherited" if before.keys == after.keys else "explicit",
            "minted": "inherited" if before.minted == after.minted else "explicit",
            "uniqueness": (
                "inherited"
                if getattr(before.identity_rule, "uniqueness", None)
                == getattr(after.identity_rule, "uniqueness", None)
                else "explicit"
            ),
            "description": "inherited" if before.description == after.description else "explicit",
        }
    implicit_id = after.keys == (f"{after.subject_kind}.id",)
    rule_origin: ValueOrigin = "inferred" if implicit_id else "explicit"
    uniq = getattr(after.identity_rule, "uniqueness", None)
    return {
        "kind": "explicit",
        "identity_rule": rule_origin,
        "keys": "defaulted" if after.minted else rule_origin,
        "minted": "explicit" if after.minted else "defaulted",
        "uniqueness": "explicit" if uniq == "hint" else "defaulted",
        "description": "explicit" if after.description is not None else "defaulted",
    }


def resolved_from_proposal_review(
    review: ProposalReview,
) -> tuple[ResolvedAuthoringMap, tuple[PolicyAuthorityDelta, ...]]:
    """Derive resolved schema/ClaimType definitions and policy/authority deltas from a review."""
    entries: list[ResolvedAuthoringDefinition] = []
    all_deltas: list[PolicyAuthorityDelta] = []
    base_coord = review.settlement_base
    stored_origins_raw = getattr(review, "authoring_origins", None)
    stored_origins: Mapping[str, Mapping[str, ValueOrigin]] = (
        stored_origins_raw if isinstance(stored_origins_raw, Mapping) else {}
    )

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
            if isinstance(persisted, Mapping) and persisted:
                attribution = dict(persisted)
                if "contracts" not in attribution and "evidence_admission_policy" in attribution:
                    attribution["contracts"] = attribution["evidence_admission_policy"]
            else:
                attribution = _infer_claim_type_review_attribution(
                    before_ct, effective_ct, action=action
                )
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
            if isinstance(persisted, Mapping) and persisted:
                attribution = dict(persisted)
            else:
                attribution = _infer_subject_kind_review_attribution(before_sk, effective_sk)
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
    "ResolvedReviewedProposal",
    "ResolvedSubjectKind",
    "ValueOrigin",
    "compute_claim_type_policy_deltas",
    "enrich_reviewed_proposal",
    "resolved_from_proposal_review",
    "resolved_from_schema_compilation",
]
