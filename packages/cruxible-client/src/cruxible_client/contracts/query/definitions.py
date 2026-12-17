"""Governed QueryDefinition artifact, identity/path law, and acceptance law.

A QueryDefinition is the only governed way to name a canonical read of accepted
Claim state. Every accepted definition declares which verdicts and currencies it
may see, what it does when a one-cardinality read finds competing Claims, and
that execution must bind an explicit accepted coordinate and evaluation time.
There is no last-write-wins disposition anywhere in the grammar.
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Callable, Iterator, Mapping
from typing import Any, ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from cruxible_client.contracts.artifacts import (
    ArtifactIdentity,
    ArtifactLifecycle,
    ArtifactPin,
)
from cruxible_client.contracts.canonical import (
    ArtifactDigest,
    pretty_canonical_bytes,
    typed_digest,
)
from cruxible_client.contracts.captures import CanonicalDuration
from cruxible_client.contracts.claim_verdicts import (
    EvidenceCurrency,
    EvidenceRelativeClaimVerdictV1,
)
from cruxible_client.contracts.diagnostics import CompilerDiagnostic
from cruxible_client.contracts.errors import (
    CanonicalEncodingError,
    FormatError,
    path_addressable_refusal,
    path_addressable_value_error,
)
from cruxible_client.contracts.governance import PermissionTier
from cruxible_client.contracts.query.grammar import (
    QueryArtifactsEntry,
    QueryBudgets,
    QueryClaimValueRef,
    QueryComparisonFilter,
    QueryConjunctionFilter,
    QueryDisjunctionFilter,
    QueryEntry,
    QueryEvaluationTimeRef,
    QueryFilter,
    QueryInclude,
    QueryLiteralRef,
    QueryNegationFilter,
    QueryOrdering,
    QueryPairStep,
    QueryParameterDeclaration,
    QueryParameterRef,
    QueryProjection,
    QueryReferenceInventory,
    QueryTraversalStep,
    query_filter_uses_retired_claim_role,
    require_union_discriminators,
    sorted_unique,
    validate_ordering_keys,
)
from cruxible_client.contracts.semantic import SemanticAddress
from cruxible_client.contracts.shapes import (
    Contract,
    ContractRef,
    EnumType,
    parse_contract_ref,
)

_QUERY_NAME_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,255}$")
_DESCRIPTION_MAX = 512

CLAIM_TYPE_PIN_ROLE = "claim-type"
PARAMETER_CONTRACT_PIN_ROLE = "parameter-contract"
RESULT_CONTRACT_PIN_ROLE = "result-contract"
_CONTRACT_PIN_ROLES = frozenset({PARAMETER_CONTRACT_PIN_ROLE, RESULT_CONTRACT_PIN_ROLE})

QueryResultShape = Literal["subject", "relation_claim", "path", "artifact_definition"]
QueryResultCardinality = Literal["one", "many"]
QueryDedupe = Literal["subject", "path", "none", "artifact"]
QueryConflictBehavior = Literal["surface_conflicts", "refuse_on_conflict"]

#: v3 is every definition without a shifted ``now``; v4 is exactly the
#: definitions that shift it (``now - 3d``). A definition is written in the one
#: format its content needs, so one meaning has one wire form and one digest,
#: and every v3 definition accepted before v4 existed keeps its bytes.
QueryDefinitionFormat = Literal["cruxible-query-definition-v3", "cruxible-query-definition-v4"]
QUERY_DEFINITION_FORMATS: tuple[QueryDefinitionFormat, ...] = (
    "cruxible-query-definition-v3",
    "cruxible-query-definition-v4",
)


def shifts_evaluation_time(value: object) -> bool:
    """Whether any evaluation-time ref in ``value`` carries an offset. O(definition)."""

    if isinstance(value, QueryEvaluationTimeRef):
        return value.offset_seconds != 0
    if isinstance(value, BaseModel):
        return any(
            shifts_evaluation_time(getattr(value, name)) for name in type(value).model_fields
        )
    if isinstance(value, tuple | list):
        return any(shifts_evaluation_time(item) for item in value)
    return False


def _states_shifted_time(data: object) -> bool:
    """Whether raw spec data holds an evaluation-time ref with an offset."""

    if isinstance(data, Mapping):
        if data.get("kind") == "evaluation_time" and data.get("offset_seconds"):
            return True
        return any(_states_shifted_time(item) for item in data.values())
    if isinstance(data, list | tuple):
        return any(_states_shifted_time(item) for item in data)
    return shifts_evaluation_time(data)


class QueryDefinitionFormatError(FormatError):
    """A QueryDefinition envelope, path, or declaration grammar is invalid."""


class _StrictQueryDefinitionModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, json_schema_mode_override="validation")

    @model_validator(mode="before")
    @classmethod
    def _require_discriminators(cls, data: Any) -> Any:
        require_union_discriminators(cls, data)
        return data


class QueryEvaluationPolicy(_StrictQueryDefinitionModel):
    """The visibility, conflict, coordinate, and time law of one canonical query.

    Verdict and currency vocabulary is the accepted evidence-relative Claim
    vocabulary; this policy never introduces a parallel verdict scale.
    """

    tag: Literal["playbill-query-evaluation-policy-v1"] = "playbill-query-evaluation-policy-v1"
    visible_verdicts: tuple[EvidenceRelativeClaimVerdictV1, ...]
    visible_currency: tuple[EvidenceCurrency, ...]
    conflict_behavior: QueryConflictBehavior
    requires_accepted_coordinate: Literal[True] = True
    requires_explicit_evaluation_time: Literal[True] = True
    result_expiry: CanonicalDuration | None = None

    @field_validator("visible_verdicts")
    @classmethod
    def _verdicts(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if not value:
            raise ValueError("a query verdict policy must admit at least one Claim verdict")
        return sorted_unique(value, label="query visible verdicts")

    @field_validator("visible_currency")
    @classmethod
    def _currency(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if not value:
            raise ValueError("a query verdict policy must admit at least one Claim currency")
        return sorted_unique(value, label="query visible currency")


class QueryDefinition(_StrictQueryDefinitionModel):
    """One governed, named, Claim-native canonical query declaration."""

    artifact_format: QueryDefinitionFormat = "cruxible-query-definition-v3"
    identity: ArtifactIdentity
    description: str | None = None
    entry: QueryEntry | QueryArtifactsEntry
    traversal: tuple[QueryTraversalStep | QueryPairStep, ...] = ()
    where: QueryFilter | None = None
    result_binding: str
    result_shape: QueryResultShape
    result_cardinality: QueryResultCardinality
    dedupe: QueryDedupe
    projection: QueryProjection | None = None
    orderings: tuple[QueryOrdering, ...] = ()
    includes: tuple[QueryInclude, ...] = ()
    parameters: tuple[QueryParameterDeclaration, ...] = ()
    #: The Contract the parameters a Procedure read supplies must satisfy
    #: (``name@N``, pinned by exact digest at acceptance). Enforced at runtime
    #: for a Procedure ``read``; interactive query callers are unaffected.
    parameter_contract: ContractRef | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    #: The Contract every projected row a Procedure ``read`` receives satisfies
    #: (``name@N``, exact digest), enforced at runtime row by row; it types the
    #: read's output.
    row_contract: ContractRef | None = Field(default=None, exclude_if=lambda value: value is None)
    evaluation_policy: QueryEvaluationPolicy
    default_budgets: QueryBudgets
    maximum_budgets: QueryBudgets
    pins: ClassVar[tuple[ArtifactPin, ...]] = ()
    lifecycle: ArtifactLifecycle = ArtifactLifecycle()

    @field_validator("description")
    @classmethod
    def _description(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if unicodedata.normalize("NFC", value) != value:
            raise ValueError("QueryDefinition description must already be NFC-normalized")
        if not value or len(value) > _DESCRIPTION_MAX:
            raise ValueError("QueryDefinition description is empty or exceeds its byte budget")
        if any(character.isspace() and character != " " for character in value):
            raise ValueError("QueryDefinition description must be one single-spaced line")
        return value

    @field_validator("parameters")
    @classmethod
    def _parameters(
        cls, value: tuple[QueryParameterDeclaration, ...]
    ) -> tuple[QueryParameterDeclaration, ...]:
        sorted_unique(tuple(item.name for item in value), label="QueryDefinition parameters")
        return value

    @field_validator("parameter_contract", "row_contract", mode="before")
    @classmethod
    def _contract_spelling(cls, value: object) -> object:
        return parse_contract_ref(value) if isinstance(value, str) else value

    @field_validator("includes")
    @classmethod
    def _includes(cls, value: tuple[QueryInclude, ...]) -> tuple[QueryInclude, ...]:
        sorted_unique(tuple(item.name for item in value), label="QueryDefinition includes")
        return value

    @model_validator(mode="before")
    @classmethod
    def _wire_defaults(cls, data: Any) -> Any:
        return _query_wire_defaults(data)

    @model_validator(mode="after")
    def _shape(self) -> "QueryDefinition":
        if self.identity.kind != "QueryDefinition" or not _QUERY_NAME_RE.fullmatch(
            self.identity.name
        ):
            if self.identity.kind != "QueryDefinition":
                suggested = (
                    self.identity.name
                    if _QUERY_NAME_RE.fullmatch(self.identity.name)
                    else _normalized_query_name(self.identity.name)
                )
                detail: str | None = (
                    f"must be kind QueryDefinition; nearest: QueryDefinition:{suggested}"
                    if suggested is not None
                    else "must be kind QueryDefinition"
                )
            else:
                detail = _query_name_hint(self.identity.name)
            raise path_addressable_value_error(
                code="cruxible.query.identity_invalid",
                kind="QueryDefinition",
                value=self.identity.qualified,
                pattern=_QUERY_NAME_RE.pattern,
                detail=detail,
            )
        if (self.artifact_format == "cruxible-query-definition-v4") != shifts_evaluation_time(
            (self.entry, self.where, self.traversal, self.includes, self.orderings, self.projection)
        ):
            raise ValueError(
                "a QueryDefinition that shifts now (now - 3d) is cruxible-query-definition-v4; "
                "one that does not is cruxible-query-definition-v3"
            )
        if isinstance(self.entry, QueryArtifactsEntry):
            if (self.result_shape, self.result_cardinality, self.dedupe) != (
                "artifact_definition",
                "many",
                "artifact",
            ) or self.result_binding != self.entry.binding:
                raise ValueError("Artifact queries return many artifact-deduplicated definitions")
            if (
                self.traversal
                or self.where
                or self.projection
                or self.orderings
                or self.includes
                or self.parameters
                or self.pins
                or self.parameter_contract
                or self.row_contract
            ):
                raise ValueError(
                    "Artifact queries only admit definition selectors and result budgets"
                )
            if any(
                b.max_paths is not None or b.max_traversal_depth != 0
                for b in (self.default_budgets, self.maximum_budgets)
            ):
                raise ValueError("Artifact queries do not traverse paths")
            if not self.default_budgets.within(self.maximum_budgets):
                raise ValueError("default budgets exceed maximum budgets")
            return self
        if self.result_shape == "artifact_definition" or self.dedupe == "artifact":
            raise ValueError("Claim traversal cannot return artifact definitions")
        if self.row_contract is not None and self.projection is None:
            raise ValueError("a row Contract requires a declared projection to produce it")
        if self.parameter_contract is not None and not self.parameters:
            raise ValueError("a parameter Contract requires declared parameters")
        self._validate_bindings()
        self._validate_reference_scopes()
        self._validate_shape_rules()
        self._validate_budgets()
        return self

    # -- structural laws -------------------------------------------------

    def _step_bindings(self) -> tuple[str, ...]:
        return tuple(step.binding for step in self.traversal)

    @property
    def row_bindings(self) -> tuple[str, ...]:
        """Return the entry and traversal bindings a result row may name."""

        return (self.entry.binding, *self._step_bindings())

    @property
    def subject_kinds(self) -> tuple[str, ...]:
        """Return the complete declared Subject-kind vocabulary of this query."""

        kinds = set(self.entry.subject_kinds)
        for step in self.traversal:
            kinds.update(step.target_subject_kinds)
        return tuple(sorted(kinds, key=lambda item: item.encode("utf-8")))

    @property
    def referenced_predicates(self) -> tuple[str, ...]:
        """Return every ClaimType predicate this declaration traverses or reads."""

        inventory = self._inventory()
        return tuple(sorted(inventory.predicates, key=lambda item: item.encode("utf-8")))

    def _inventory(self) -> QueryReferenceInventory:
        inventory = self.entry.references
        for step in self.traversal:
            inventory = inventory.merged(step.references)
        if self.where is not None:
            inventory = inventory.merged(self.where.references)
        if self.projection is not None:
            inventory = inventory.merged(self.projection.references)
        for ordering in self.orderings:
            inventory = inventory.merged(ordering.references)
        for include in self.includes:
            inventory = inventory.merged(include.references)
        return inventory

    def _validate_bindings(self) -> None:
        seen = [self.entry.binding]
        for step in self.traversal:
            if any(source not in seen for source in step.source_bindings):
                raise ValueError(
                    "a QueryDefinition traversal step must extend an earlier declared binding"
                )
            if step.binding in seen:
                raise ValueError("QueryDefinition bindings must be unique")
            seen.append(step.binding)
        for include in self.includes:
            if include.from_binding not in seen:
                raise ValueError("a QueryDefinition include must attach to a declared row binding")
            if include.binding in seen:
                raise ValueError("QueryDefinition include bindings must be unique")
            seen.append(include.binding)
        if self.result_binding not in self.row_bindings:
            raise ValueError("QueryDefinition result_binding must name a declared row binding")

    def _validate_reference_scopes(self) -> None:
        declared = {item.name for item in self.parameters}
        inventory = self._inventory()
        unknown = inventory.parameters - declared
        if unknown:
            raise ValueError("QueryDefinition references an undeclared parameter")
        in_scope = [self.entry.binding]
        for step in self.traversal:
            in_scope.append(step.binding)
            if step.where is not None and not step.where.references.bindings.issubset(
                set(in_scope)
            ):
                raise ValueError(
                    "a QueryDefinition traversal filter may only reference bindings already bound"
                )
        row_bindings = set(self.row_bindings)
        if self.where is not None and not self.where.references.bindings.issubset(row_bindings):
            raise ValueError("a QueryDefinition where filter may only reference row bindings")
        if self.projection is not None and not self.projection.references.bindings.issubset(
            row_bindings
        ):
            raise ValueError("a QueryDefinition projection may only reference row bindings")
        for ordering in self.orderings:
            if not ordering.references.bindings.issubset(row_bindings):
                raise ValueError("QueryDefinition orderings may only reference row bindings")
        validate_ordering_keys(self.orderings, label="QueryDefinition orderings")

    def _validate_shape_rules(self) -> None:
        optional_steps = any(not step.required for step in self.traversal)
        if self.result_shape == "subject":
            if self.dedupe != "subject":
                raise ValueError("a Subject-shaped query requires Subject dedupe")
            if optional_steps:
                raise ValueError(
                    "optional traversal steps require a path or relation_claim result shape"
                )
        else:
            if not self.traversal:
                raise ValueError(
                    "path and relation_claim result shapes require at least one traversal step"
                )
            if self.dedupe == "subject":
                raise ValueError(
                    "path and relation_claim result shapes require path or none dedupe"
                )
        if self.result_shape == "relation_claim":
            if self.result_binding == self.entry.binding:
                raise ValueError(
                    "a relation_claim result shape must resolve to a traversal binding"
                )
            if optional_steps and not self.traversal[-1].required:
                raise ValueError(
                    "a relation_claim result shape requires its final traversal step to be required"
                )
        if self.result_cardinality == "one":
            if self.default_budgets.max_results != 1 or self.maximum_budgets.max_results != 1:
                raise ValueError("a one-cardinality query must bound both budgets to one result")
        elif self.evaluation_policy.conflict_behavior != "surface_conflicts":
            raise ValueError("a many-cardinality query must surface conflicts rather than refuse")

    def _validate_budgets(self) -> None:
        if not self.default_budgets.within(self.maximum_budgets):
            raise ValueError("QueryDefinition default budgets exceed their declared ceiling")
        if len(self.traversal) > self.default_budgets.max_traversal_depth:
            raise ValueError("QueryDefinition traversal depth exceeds its declared depth budget")
        path_budgets_declared = self.default_budgets.max_paths is not None
        if (self.result_shape == "subject") == path_budgets_declared:
            raise ValueError(
                "path budgets are required for path and relation_claim shapes "
                "and prohibited for Subject shapes"
            )


#: Spec fields an author may leave out; the defaults are stated in the stored definition.
SPEC_DEFAULTED_FIELDS = (
    "result_shape",
    "result_cardinality",
    "dedupe",
    "evaluation_policy",
    "default_budgets",
    "maximum_budgets",
)

_ARTIFACTS_ENTRY_TAG = "playbill-query-artifacts-entry-v2"


def _spec_schema(schema: dict[str, Any]) -> None:
    required = schema.get("required")
    if isinstance(required, list):
        schema["required"] = [name for name in required if name not in SPEC_DEFAULTED_FIELDS]


def _query_wire_defaults(data: Any) -> Any:
    if not isinstance(data, Mapping) or data.get("artifact_format") not in QUERY_DEFINITION_FORMATS:
        return data
    stated = dict(data)
    entry = stated.get("entry")
    if isinstance(entry, Mapping):
        stated.setdefault(
            "result_binding",
            entry.get("binding", "definition" if "artifact_kind" in entry else None),
        )
    stated.setdefault("result_cardinality", "many")
    if "default_budgets" not in stated and "maximum_budgets" in stated:
        stated["default_budgets"] = stated["maximum_budgets"]
    return stated


def query_spec_defaults(data: Mapping[str, Any]) -> dict[str, Any]:
    """The spec with each omitted defaulted field stated.

    - ``result_shape``: ``subject`` for a Subject entry;
      ``artifact_definition`` for an artifacts entry.
    - ``result_cardinality``: ``many``.
    - ``dedupe``: ``subject`` or ``artifact`` for those shapes; other shapes state it.
    - ``evaluation_policy``: supported, current Claims; conflicts surfaced.
    - budgets: 100 results by default, 1000 at most, the traversal's own depth.

    A minimal spec and its spelled-out equivalent are one definition, one digest.
    """

    stated = dict(data)
    entry = stated.get("entry")
    artifacts = isinstance(entry, QueryArtifactsEntry) or (
        isinstance(entry, Mapping) and entry.get("tag") == _ARTIFACTS_ENTRY_TAG
    )
    shape = stated.setdefault("result_shape", "artifact_definition" if artifacts else "subject")
    stated.setdefault("result_cardinality", "many")
    if shape in ("subject", "artifact_definition"):
        stated.setdefault("dedupe", "artifact" if shape == "artifact_definition" else "subject")
    stated.setdefault(
        "evaluation_policy",
        {
            "visible_verdicts": ["supported"],
            "visible_currency": ["current"],
            "conflict_behavior": "surface_conflicts",
        },
    )
    traversal = stated.get("traversal")
    depth = len(traversal) if isinstance(traversal, list | tuple) else 0
    path_fields = (
        {"max_paths": 20000, "max_paths_per_result": 100}
        if shape in {"path", "relation_claim"}
        else {}
    )
    stated.setdefault(
        "default_budgets", {"max_results": 100, "max_traversal_depth": depth, **path_fields}
    )
    stated.setdefault(
        "maximum_budgets", {"max_results": 1000, "max_traversal_depth": depth, **path_fields}
    )
    return stated


class QueryDefinitionSpec(QueryDefinition):
    """Authoring grammar with stated defaults and named dependencies.

    The shape, cardinality, dedupe, evaluation policy and budgets may be left
    out (``query_spec_defaults``); the stored definition states them.
    """

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        json_schema_mode_override="validation",
        json_schema_extra=_spec_schema,
    )

    @model_validator(mode="before")
    @classmethod
    def _defaults(cls, data: Any) -> Any:
        if isinstance(data, Mapping):
            if "artifact_format" not in data and _states_shifted_time(data):
                # The spec leaves the format to its content, as a stored one states it.
                data = {**data, "artifact_format": "cruxible-query-definition-v4"}
            data = _query_wire_defaults(data)
            return query_spec_defaults(data)
        return data

    @model_validator(mode="after")
    def _refuse_retired_claim_roles(self) -> "QueryDefinitionSpec":
        filters = (
            self.where,
            *(step.where for step in self.traversal),
            *(include.where for include in self.includes),
        )
        if any(query_filter_uses_retired_claim_role(item) for item in filters):
            raise ValueError(
                "QueryDefinitionSpec compares against retired Claim role "
                "'environment_binding'; use active roles (normative, observation, derivation)"
            )
        return self


def _normalized_query_name(name: str) -> str | None:
    """Normalize a candidate query name into a valid spelling when possible."""
    words = re.sub(r"([A-Z])([A-Z][a-z])", r"\1_\2", name)
    words = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", words)
    candidate = re.sub(r"[^a-z0-9_.-]+", "_", words.lower()).strip("_.-")
    if candidate != name and _QUERY_NAME_RE.fullmatch(candidate):
        return candidate
    return None


def _query_name_hint(name: str) -> str | None:
    """Suggest one valid spelling without changing the submitted identity."""
    candidate = _normalized_query_name(name)
    return f"nearest: {candidate}" if candidate is not None else None


def query_definition_path(name: str) -> str:
    """Return the one canonical ledger path for a QueryDefinition identity name."""

    if not _QUERY_NAME_RE.fullmatch(name):
        raise path_addressable_refusal(
            QueryDefinitionFormatError,
            code="cruxible.query.identity_invalid",
            kind="QueryDefinition",
            value=name,
            pattern=_QUERY_NAME_RE.pattern,
            detail=_query_name_hint(name),
        )
    return f"query-definitions/{name}.json"


def query_definition_address(path: str) -> SemanticAddress:
    """Return the whole-artifact semantic address of one QueryDefinition."""

    return SemanticAddress.whole_artifact(path)


def validate_query_definition_path(
    query: QueryDefinition,
    path: str,
) -> str:
    expected = query_definition_path(query.identity.name)
    if expected != path:
        raise QueryDefinitionFormatError(
            f"QueryDefinition identity/path disagreement: {query.identity.qualified!r} "
            f"requires {expected!r}"
        )
    return path


def query_definition_wire(query: QueryDefinition) -> dict[str, Any]:
    def compact(model: BaseModel, output: dict[str, Any]) -> None:
        # Tags belong to declared model positions, never to opaque JSON data.
        output.pop("tag", None)
        if "kind" in type(model).model_fields:
            output["kind"] = getattr(model, "kind")
        for name in type(model).model_fields:
            child = getattr(model, name)
            if name not in output:
                continue
            if isinstance(child, BaseModel) and isinstance(output[name], dict):
                compact(child, output[name])
            elif isinstance(child, tuple) and isinstance(output[name], list):
                for source, target in zip(child, output[name], strict=True):
                    if isinstance(source, BaseModel) and isinstance(target, dict):
                        compact(source, target)

    body = query.model_dump(mode="json", exclude_defaults=True)
    compact(query, body)
    body["artifact_format"] = query.artifact_format
    if query.result_binding == query.entry.binding:
        body.pop("result_binding", None)
    if query.result_cardinality == "many":
        body.pop("result_cardinality", None)
    if query.default_budgets == query.maximum_budgets:
        body.pop("default_budgets", None)
    return body


def render_query_definition(query: QueryDefinition) -> bytes:
    return pretty_canonical_bytes(query_definition_wire(query))


def validate_query_definition(payload: Any) -> QueryDefinition:
    """Strictly select the stored owner model without changing the payload."""
    if type(payload) is QueryDefinition and payload.artifact_format in QUERY_DEFINITION_FORMATS:
        return payload
    if isinstance(payload, QueryDefinition):
        payload = payload.model_dump(mode="json")
    return QueryDefinition.model_validate(payload)


def parse_query_definition(
    content: bytes,
    *,
    path: str,
) -> QueryDefinition:
    try:
        payload = json.loads(content)
    except (UnicodeDecodeError, ValueError) as exc:
        raise QueryDefinitionFormatError("QueryDefinition is not strict JSON") from exc
    if (
        not isinstance(payload, dict)
        or payload.get("artifact_format") not in QUERY_DEFINITION_FORMATS
    ):
        declared = payload.get("artifact_format") if isinstance(payload, dict) else None
        raise QueryDefinitionFormatError(
            f"unsupported QueryDefinition artifact format: {declared!r}"
        )
    try:
        query = validate_query_definition(payload)
    except (ValueError, CanonicalEncodingError) as exc:
        raise QueryDefinitionFormatError(
            f"QueryDefinition failed strict {payload['artifact_format']} validation"
        ) from exc
    validate_query_definition_path(query, path)
    if render_query_definition(query) != content:
        raise QueryDefinitionFormatError("QueryDefinition is not in canonical wire form")
    return query


def query_definition_digest(query: QueryDefinition) -> ArtifactDigest:
    return typed_digest(
        ArtifactDigest,
        "playbill-envelope-v1",
        query_definition_wire(query),
    )


class AcceptedQueryDefinition(_StrictQueryDefinitionModel):
    path: str
    query: QueryDefinition
    artifact_digest: str

    @field_validator("query", mode="before")
    @classmethod
    def _query_owner(cls, value: Any) -> QueryDefinition:
        return validate_query_definition(value)

    @model_validator(mode="after")
    def _binding(self) -> "AcceptedQueryDefinition":
        validate_query_definition_path(self.query, self.path)
        if self.artifact_digest != query_definition_digest(self.query).tagged:
            raise ValueError("accepted QueryDefinition digest differs from its exact envelope")
        return self


class QueryDefinitionLawResult(_StrictQueryDefinitionModel):
    verdict: Literal["accepted", "refused"]
    artifact_digest: str | None = None
    required_tier: PermissionTier | None = None
    approval_scope: tuple[str, ...] = ()
    diagnostics: tuple[CompilerDiagnostic, ...] = ()

    @model_validator(mode="after")
    def _shape(self) -> "QueryDefinitionLawResult":
        if self.verdict == "accepted":
            if self.artifact_digest is None or self.required_tier is None:
                raise ValueError("accepted QueryDefinition law result is incomplete")
            if self.diagnostics:
                raise ValueError("accepted QueryDefinition law result cannot carry diagnostics")
        elif self.artifact_digest is not None or self.required_tier is not None:
            raise ValueError("refused QueryDefinition law result cannot carry acceptance fields")
        return self


def _refusal(code: str, message: str, *, path: str) -> QueryDefinitionLawResult:
    return QueryDefinitionLawResult(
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


def evaluate_query_definition_law(
    query: QueryDefinition,
    *,
    path: str,
    predecessor: AcceptedQueryDefinition | None,
    accepted_artifacts: Mapping[str, tuple[ArtifactIdentity, str]] | None = None,
    by_name: bool = False,
    contracts: Callable[[ContractRef], Contract | None] | None = None,
) -> QueryDefinitionLawResult:
    """Evaluate exact path, digest-pinned dependencies, Contracts, and lifecycle.

    A declared ``parameter_contract``/``row_contract`` must be exact-pinned and
    resolve through ``contracts``; its fields must name declared parameters
    (respectively projected fields). Values are enforced at runtime, where a
    Procedure ``read`` supplies parameters and receives rows -- acceptance
    proves only that the Contract exists and can describe the Query.
    """

    try:
        validate_query_definition_path(query, path)
    except QueryDefinitionFormatError as exc:
        return _refusal("cruxible.query_definition.path_mismatch", str(exc), path=path)
    # No acceptance-time proof that rows satisfy the Contract (refinements,
    # Claim-sourced kinds and cardinality made such proofs unsound): the
    # Contract is pinned and checked against every row a Procedure read
    # receives, at runtime.
    declared = (
        ("parameter", query.parameter_contract, {item.name for item in query.parameters}),
        (
            "row",
            query.row_contract,
            set() if query.projection is None else {item.name for item in query.projection.fields},
        ),
    )
    for label, ref, names in declared:
        if ref is None:
            continue
        if ref.digest is None:
            return _refusal(
                "cruxible.query_definition.contract_unpinned",
                f"The {label} Contract {ref.spelling} carries no exact digest.",
                path=path,
            )
        if contracts is None:
            continue
        contract = contracts(ref)
        if contract is None:
            return _refusal(
                "cruxible.query_definition.contract_unresolved",
                f"The {label} Contract {ref.spelling} is not accepted at its pinned digest.",
                path=path,
            )
        undeclared = sorted(set(contract.fields) - names)
        if undeclared:
            what = "declared parameters" if label == "parameter" else "projected fields"
            return _refusal(
                "cruxible.query_definition.contract_field_unknown",
                f"The {label} Contract {ref.spelling} names fields that are not {what}: "
                f"{undeclared}.",
                path=path,
            )
    if accepted_artifacts is not None:
        for predicate in query.referenced_predicates:
            if accepted_artifacts.get(f"ClaimType:{predicate}") is None:
                return _refusal(
                    "cruxible.query_definition.pin_unresolved",
                    f"Query predicate {predicate!r} names no accepted ClaimType.",
                    path=path,
                )
    digest = query_definition_digest(query).tagged
    if predecessor is None:
        if query.lifecycle.state != "live" or query.lifecycle.predecessor_digest is not None:
            return _refusal(
                "cruxible.query_definition.unexpected_predecessor",
                "A new QueryDefinition must begin live without a predecessor.",
                path=path,
            )
    else:
        previous = predecessor.query
        if previous.identity != query.identity or predecessor.path != path:
            return _refusal(
                "cruxible.query_definition.predecessor_identity_mismatch",
                "The live predecessor has a different QueryDefinition identity.",
                path=path,
            )
        if digest == predecessor.artifact_digest:
            return _refusal(
                "cruxible.query_definition.no_semantic_change",
                "QueryDefinition succession must produce a new artifact digest.",
                path=path,
            )
        if query.lifecycle.predecessor_digest != predecessor.artifact_digest:
            return _refusal(
                "cruxible.query_definition.stale_predecessor",
                "The QueryDefinition does not name the exact live predecessor digest.",
                path=path,
            )
        if previous.lifecycle.state == "retired":
            return _refusal(
                "cruxible.query_definition.lifecycle_invalid",
                "A retired QueryDefinition cannot be revived or revised.",
                path=path,
            )
    return QueryDefinitionLawResult(
        verdict="accepted",
        artifact_digest=digest,
        required_tier="governed_write",
        approval_scope=(),
    )


#: The comparison operators that order their operands.
QUERY_ORDERING_OPERATORS = frozenset({"lt", "lte", "gt", "gte"})


def _filter_comparisons(filter_: QueryFilter | None) -> Iterator[QueryComparisonFilter]:
    if filter_ is None:
        return
    if isinstance(filter_, QueryConjunctionFilter | QueryDisjunctionFilter):
        for item in filter_.filters:
            yield from _filter_comparisons(item)
    elif isinstance(filter_, QueryNegationFilter):
        yield from _filter_comparisons(filter_.operand)
    elif isinstance(filter_, QueryComparisonFilter):
        yield filter_


def query_comparisons(query: QueryDefinition) -> Iterator[QueryComparisonFilter]:
    """Every comparison a definition declares: its ``where``, each hop's and each include's."""

    yield from _filter_comparisons(query.where)
    for step in query.traversal:
        yield from _filter_comparisons(step.where)
    for include in query.includes:
        yield from _filter_comparisons(include.where)


def enum_comparison_problem(
    filter_: QueryComparisonFilter, enum_of: Callable[[str], EnumType | None]
) -> str | None:
    """Why an ordering comparison over an enum ClaimType's values cannot run, or None.

    ``lt``/``lte``/``gt``/``gte`` order an enum value by its declared rank, so
    the ClaimType must say ``ordered``, and the other side must be a member
    literal, a parameter, or the same predicate's value: one enum's ``high`` is
    not another's. ``enum_of`` names the enum value of a predicate, if any.
    """

    if filter_.operator not in QUERY_ORDERING_OPERATORS:
        return None
    operands = (filter_.left, filter_.right)
    enums = {
        ref.predicate: found
        for ref in operands
        if isinstance(ref, QueryClaimValueRef) and (found := enum_of(ref.predicate)) is not None
    }
    if not enums:
        return None
    for predicate, enum in enums.items():
        if not enum.ordered:
            return (
                f"{predicate} is an unordered enum, so {filter_.operator} does not apply; "
                "compare with eq, ne or in, or declare the ClaimType's enum ordered"
            )
    if len(enums) > 1:
        return (
            f"{' and '.join(sorted(enums))} are different enums; {filter_.operator} compares "
            "an ordered enum only with its own members"
        )
    ((predicate, enum),) = enums.items()
    if filter_.value_type != "string":
        return f"{predicate} is an ordered enum; it compares as value_type string"
    for ref in operands:
        if isinstance(ref, QueryClaimValueRef) and ref.predicate == predicate:
            continue
        if isinstance(ref, QueryParameterRef):
            continue
        if isinstance(ref, QueryLiteralRef):
            if enum.rank(ref.value) is None:
                return (
                    f"{ref.value!r} is not a member of {predicate}; its members, lowest "
                    f"first: {', '.join(enum.members)}"
                )
            continue
        return (
            f"{predicate} is an ordered enum; {filter_.operator} compares it only with a "
            "member, a parameter or its own values"
        )
    return None


def query_enum_comparison_problem(
    query: QueryDefinition, enum_of: Callable[[str], EnumType | None]
) -> str | None:
    """The first :func:`enum_comparison_problem` among a definition's comparisons, or None."""

    for comparison in query_comparisons(query):
        problem = enum_comparison_problem(comparison, enum_of)
        if problem is not None:
            return problem
    return None


__all__ = [
    "AcceptedQueryDefinition",
    "QUERY_ORDERING_OPERATORS",
    "enum_comparison_problem",
    "query_comparisons",
    "query_enum_comparison_problem",
    "CLAIM_TYPE_PIN_ROLE",
    "PARAMETER_CONTRACT_PIN_ROLE",
    "QueryConflictBehavior",
    "QueryDedupe",
    "QueryDefinitionFormatError",
    "QueryDefinitionLawResult",
    "QueryDefinition",
    "QueryDefinitionSpec",
    "SPEC_DEFAULTED_FIELDS",
    "query_spec_defaults",
    "QueryEvaluationPolicy",
    "QueryResultCardinality",
    "QueryResultShape",
    "RESULT_CONTRACT_PIN_ROLE",
    "evaluate_query_definition_law",
    "parse_query_definition",
    "query_definition_address",
    "query_definition_digest",
    "query_definition_path",
    "render_query_definition",
    "validate_query_definition_path",
]
