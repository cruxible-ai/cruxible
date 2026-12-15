"""The ``query`` read verb: any question over accepted state, one call.

Three modes, exactly one per call:

- **compact** -- ``kind`` and/or ``contains`` with optional ``where``, ``select``,
  ``follow`` and ``order_by``. A Subject-kind query lowers to a
  ``QueryDefinitionSpec`` wrapped as an inline definition (its own digest, no
  accepted path) and runs through the same evaluator as a governed
  QueryDefinition. ``kind: ClaimType`` / ``kind: Procedure`` select definitions
  through the artifact entry; ``kind: Trigger`` / ``kind: Line`` list those
  artifacts from the typed-state index (``listed_kinds``). ``contains`` with no
  kind searches the values of every live Claim.
- **spec** -- a full ``QueryDefinitionSpec``, pinned at the coordinate.
- **name** -- an accepted QueryDefinition with its ``params``, run exactly as
  its declaration states.

Lowered filters are the ones the accepted grammar states exactly: a
one-cardinality predicate compared, matched against a set or tested for
presence, and ``subject_id``. ``contains`` and value filters on many-valued
predicates are evaluated inline over the evaluator's rows with "any value"
semantics; they are never part of an accepted QueryDefinition. ``ne`` means no
value equals, so a Subject without the value matches.

Answers lead with values: typed columns, rows of values with verdict flags, and
list-page paging whose cursor binds the selection, the coordinate and the
listing it was cut from.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, cast

from cruxible_client.contracts.artifacts import ArtifactIdentity
from cruxible_client.contracts.canonical import Sha256Value, canonical_bytes, typed_digest
from cruxible_client.contracts.claim_types import (
    ClaimType,
    claim_type_contention,
    effective_evidence_requirement,
)
from cruxible_client.contracts.claim_verdicts import (
    EvidenceCurrency,
    EvidenceRelativeClaimVerdictV1,
)
from cruxible_client.contracts.claims import claim_path
from cruxible_client.contracts.compact_query import (
    QUERY_ANSWER_MAX_RESULTS,
    QueryClaim,
    QueryClaimStatus,
    QueryColumn,
    QueryFilter,
    QueryFilterOperator,
    QueryFlag,
    QueryFollowDirection,
    QueryMode,
    QueryNone,
    QueryReceipt,
    QueryReplay,
    QueryRequest,
    QueryResultRecord,
)
from cruxible_client.contracts.primitives import canonical_json
from cruxible_client.contracts.procedures.artifacts import (
    ProcedureArtifact,
)
from cruxible_client.contracts.projection import AcceptedCoordinate
from cruxible_client.contracts.query.definitions import (
    AcceptedQueryDefinition,
    QueryDefinition,
    QueryDefinitionSpec,
    QueryEvaluationPolicy,
    query_definition_digest,
    query_definition_path,
    validate_query_definition,
)
from cruxible_client.contracts.query.grammar import (
    QueryArtifactsEntry,
    QueryBudgets,
    QueryClaimFieldRef,
    QueryClaimPresenceFilter,
    QueryClaimValueRef,
    QueryComparisonFilter,
    QueryConjunctionFilter,
    QueryDisjunctionFilter,
    QueryEntry,
    QueryEvaluationTimeRef,
    QueryLiteralRef,
    QueryMembershipFilter,
    QueryNegationFilter,
    QueryOrdering,
    QuerySubjectFieldRef,
    QueryTraversalStep,
    QueryValueRef,
    QueryValueType,
    binding_name,
)
from cruxible_client.contracts.query.grammar import (
    QueryFilter as GrammarFilter,
)
from cruxible_client.contracts.query.results import ClaimQueryResult
from cruxible_client.contracts.read_values import summary_value, whole_value_read
from cruxible_client.contracts.shapes import subject_value_kinds
from cruxible_client.contracts.temporal import utc_now
from cruxible_core.indexes.projection import AcceptedProjectionCoordinate
from cruxible_core.indexes.subject_aliases import resolve_subject_ref
from cruxible_core.indexes.typed_state import LIVE_SUBJECT_PREDICATE_CLAIMS_SQL
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.runtime.request_scope import projection_request
from cruxible_core.service.discovery.contract_names import CaptureContractNames
from cruxible_core.service.discovery.field_names import reserved_meaning
from cruxible_core.service.discovery.kit_owners import kit_owners, owned_by
from cruxible_core.service.discovery.listed_kinds import LISTED_KINDS, listed_kind_answer
from cruxible_core.service.discovery.query import (
    evaluate_accepted_query,
)
from cruxible_core.service.discovery.query_values import (
    LiveNone,
    LiveValue,
    ValueIndex,
    distinct,
    ensure_values,
    read_live_nones,
    read_live_values,
    subject_labels,
    subject_lifecycles,
)
from cruxible_core.service.discovery.query_vocabulary import (
    ORDERABLE_TYPES,
    SUBJECT_ID_FIELD,
    PredicateInfo,
    QueryVocabulary,
    check_operator,
    check_value,
    claim_type_row,
    implied_role,
    load_query_vocabulary,
    object_label,
    query_not_found,
    query_refusal,
    render_duration,
    value_type_of,
)
from cruxible_core.service.discovery.read_flags import (
    ClaimRead,
    answer_flags,
    claim_flags,
    claim_reads,
    ordered_flags,
    verdict_flags,
)
from cruxible_core.service.discovery.recency import (
    LAST_CHANGED_FIELD,
    check_last_changed_filter,
    last_changed_matches,
    subject_last_changed,
)
from cruxible_core.service.list_pages import (
    ListCursorMismatch,
    ListCursorStale,
    list_snapshot,
)
from cruxible_core.service.read_refusals import (
    NEAREST_LIMIT,
    ReadRefusalError,
    nearest,
    resolve_read_coordinate,
)
from cruxible_core.storage.read_positions import positioned_read

LIST_NAME = "query"
COMPACT_QUERY_MAX_RESULTS = QUERY_ANSWER_MAX_RESULTS
ARTIFACT_QUERY_MAX_RESULTS = 2000
DEFAULT_COLUMN_CAP = 12
INLINE_DEFINITION_NAME = "inline"
ROOT = "subject"
ARTIFACT_KINDS = ("ClaimType", "Procedure")
_ALL_VERDICTS: tuple[EvidenceRelativeClaimVerdictV1, ...] = (
    "contradicted",
    "stale",
    "supported",
    "uncovered",
    "unresolved",
)
_ALL_CURRENCY: tuple[EvidenceCurrency, ...] = ("current", "not_applicable", "stale")
_CONTAINS_DIGEST_DOMAIN = "playbill-compact-contains-v1"
_KIND_SNAPSHOT_DIGEST_DOMAIN = "playbill-query-kind-snapshot-v1"
_ENGINE_TYPES: dict[str, QueryValueType] = {
    "string": "string",
    "enum": "string",
    "date": "string",
    "integer": "integer",
    "decimal": "decimal",
    "boolean": "boolean",
    "timestamp": "timestamp",
    "subject": "subject_reference",
}
_LOWERED_OPERATORS = frozenset({"eq", "ne", "lt", "lte", "gt", "gte", "in"})
_LIVE_ONLY: tuple[QueryClaimStatus, ...] = ("live",)
# A slot's answer: what resolution accepted, or its unresolved contenders.
_ANSWER_STATUSES = frozenset({"accepted", "conflicted"})


# -- mode and coordinate ------------------------------------------------------


def _mode(request: QueryRequest) -> QueryMode:
    compact = request.kind is not None or request.contains is not None
    shaping = bool(request.where or request.select or request.follow or request.order_by)
    chosen = [
        mode
        for mode, present in (
            ("inline", compact),
            ("spec", request.spec is not None),
            ("named", request.name is not None),
        )
        if present
    ]
    if len(chosen) != 1:
        raise query_refusal(
            "cruxible.query.mode_invalid",
            "a query takes exactly one mode: kind and/or contains (compact), spec, or name",
            repair=(
                'pass kind (e.g. kind="dev.roadmap_item"), contains, a spec, or a name; not several'
            ),
        )
    mode = cast(QueryMode, chosen[0])
    if mode != "inline" and shaping:
        raise query_refusal(
            "cruxible.query.mode_invalid",
            "where, select, follow and order_by shape a compact query only",
            repair="drop them, or pass kind instead of spec/name",
        )
    if request.params is not None and mode != "named":
        raise query_refusal(
            "cruxible.query.mode_invalid",
            "params bind a named query only",
            repair="pass name with params, or drop params",
        )
    if (request.budgets is not None or request.receipt != "compact") and mode != "named":
        raise query_refusal(
            "cruxible.query.mode_invalid",
            "budgets and receipt apply to a named query only",
            repair="pass name with budgets or receipt, or drop them",
        )
    shapes_cells = request.claims or request.status != _LIVE_ONLY
    if shapes_cells and (
        mode != "inline"
        or request.kind is None
        or request.kind in ARTIFACT_KINDS
        or request.kind in LISTED_KINDS
    ):
        raise query_refusal(
            "cruxible.query.mode_invalid",
            "status and claims shape the cells of a compact query on a Subject kind",
            repair='pass a Subject kind (e.g. kind="dev.roadmap_item"), or drop status and claims',
        )
    return mode


# -- answers ------------------------------------------------------------------


@dataclass
class _Answer:
    """Every candidate row in order, and how to render one page of them."""

    mode: QueryMode
    kind: str | None
    spec_digest: str
    columns: tuple[QueryColumn, ...]
    candidates: Sequence[Any]
    keys: Sequence[tuple[str, ...]]
    render: Callable[[Sequence[Any]], list[dict[str, Any]]]
    capped: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()
    replay: QueryReplay | None = None
    # The Claim paths the rendered rows served; ``render`` fills it.
    served: set[str] = field(default_factory=set)
    # Set when the producer already sliced the requested page from an indexed
    # total without materializing every candidate row.
    total_candidates: int | None = None
    snapshot: str | None = None


@dataclass(frozen=True)
class _Field:
    """One resolved field: which binding it reads and what it reads there."""

    name: str
    binding: str
    info: PredicateInfo | Literal["subject_id"]
    label: str

    @property
    def predicate(self) -> str | None:
        return None if isinstance(self.info, str) else self.info.predicate


@dataclass(frozen=True)
class _Follow:
    """One follow hop: ``forward`` along the kind's predicate, or ``reverse`` into it."""

    alias: str
    info: PredicateInfo
    target_kinds: tuple[str, ...]
    direction: QueryFollowDirection = "forward"

    @property
    def lowered_targets(self) -> tuple[str, ...]:
        """The Subject kinds the traversal step admits at the far end."""

        kinds = self.info.object_kinds if self.direction == "forward" else self.info.subject_kinds
        return tuple(sorted(kinds))


@dataclass(frozen=True)
class _Column:
    """A rendered column: a field, or a followed Subject reference."""

    name: str
    binding: str
    field: _Field | None


@dataclass
class _InlineFilter:
    field: _Field
    operator: QueryFilterOperator
    value: object


ROW_METADATA = frozenset({"subject", "subject_id", "flags", "claims", "lifecycle", "nones"})


def _out(name: str) -> str:
    """The row key a column's values are served under.

    ``subject``, ``subject_id`` and ``flags`` are row metadata on every Subject
    row, ``claims`` when a query asks for each cell's Claims, ``nones`` when a
    field holds live nones, and ``lifecycle`` when its ``status`` admits
    retired Subjects. A column named like one of them
    keeps its values under ``value.<name>`` instead of overwriting the metadata
    or losing its values.
    ``_column_keys`` then makes the keys unique across the whole column set; a
    projection needs no more, since its field names are distinct identifiers.
    """

    return f"value.{name}" if name in ROW_METADATA else name


@dataclass(frozen=True)
class _Wanted:
    """One column asking for a row key: its identity and its names, best first."""

    owner: tuple[str, ...]
    names: tuple[str, ...]
    item: _Field | _Follow


def _column_keys(wanted: Sequence[_Wanted]) -> list[str]:
    """Allocate every column's row key so no two distinct columns share one.

    The whole key set is built first (read-model spec, Addendum 3): row
    metadata is reserved, a column named like metadata moves under
    ``value.<name>``, and a key two columns both want goes to neither; each
    falls back to its next name (the full predicate). A column with no fallback
    keeps the contested key if it is the only one without a fallback; any key
    still taken refuses, so two distinct columns never read as one.
    """

    candidates = [tuple(dict.fromkeys(_out(name) for name in item.names)) for item in wanted]
    wants = Counter(names[0] for names in candidates)
    taken = set(ROW_METADATA)
    keys: list[str | None] = [None] * len(wanted)
    for index, names in enumerate(candidates):
        if wants[names[0]] == 1:
            keys[index] = names[0]
            taken.add(names[0])
    pending = [index for index, key in enumerate(keys) if key is None]
    fixed = [index for index in pending if len(candidates[index]) == 1]
    flexible = [index for index in pending if len(candidates[index]) > 1]
    for index in fixed:
        key = candidates[index][0]
        if key in taken:
            raise query_refusal(
                "cruxible.query.column_collision",
                f"two columns would both be served as {key!r}",
                repair="rename the follow alias, or select one of the two fields",
                field_path="select",
            )
        keys[index] = key
        taken.add(key)
    for index in flexible:
        fallback = next((name for name in candidates[index][1:] if name not in taken), None)
        if fallback is None:
            raise query_refusal(
                "cruxible.query.column_collision",
                f"two columns would both be served as {candidates[index][0]!r}",
                repair="rename the follow alias, or select one of the two fields",
                field_path="select",
            )
        keys[index] = fallback
        taken.add(fallback)
    return [key for key in keys if key is not None]


def _column(item: _Field | _Follow, *, name: str) -> QueryColumn:
    if isinstance(item, _Follow):
        return QueryColumn(
            name=name,
            predicate=item.info.predicate,
            type="subject",
            cardinality="one",
        )
    if isinstance(item.info, str):
        return QueryColumn(name=name, type="string", cardinality="one")
    info = item.info
    return QueryColumn(
        name=name,
        predicate=info.predicate,
        type=object_label(info),
        members=info.members or None,
        cardinality=info.cardinality,
    )


# -- the compact Subject-kind query -------------------------------------------


class _CompactPlan:
    """A validated compact request against one Subject kind."""

    def __init__(self, vocabulary: QueryVocabulary, request: QueryRequest) -> None:
        assert request.kind is not None
        self.vocabulary = vocabulary
        self.kind = vocabulary.require_kind(request.kind)
        self.follows: dict[str, _Follow] = {}
        roots = {name.split(".", 1)[0] for name in (*vocabulary.predicates, *vocabulary.kinds)}
        for index, follow in enumerate(request.follow):
            path = f"follow[{index}]"
            if follow.direction == "reverse":
                resolved = self._incoming(follow.field, field_path=f"{path}.field")
                targets = resolved.subject_kinds
            else:
                resolved = self._outgoing(follow.field, field_path=f"{path}.field")
                targets = resolved.object_kinds or vocabulary.kinds
            alias = follow.as_
            try:
                binding_name(alias)
            except ValueError:
                alias = ""
            if (
                not alias
                or alias in self.follows
                or alias in {ROOT, SUBJECT_ID_FIELD, LAST_CHANGED_FIELD, "value"}
                or alias in roots
            ):
                raise query_refusal(
                    "cruxible.query.alias_invalid",
                    f"alias {follow.as_!r} must be a new lower-case identifier that is not "
                    "subject, subject_id, last_changed, value, another alias, or a predicate "
                    "namespace",
                    repair='pick a short alias such as "parent"',
                    field_path=f"{path}.as",
                )
            self.follows[alias] = _Follow(
                alias=alias, info=resolved, target_kinds=targets, direction=follow.direction
            )

    def _outgoing(self, name: str, *, field_path: str) -> PredicateInfo:
        """A forward follow: a Subject-valued predicate of the kind itself."""

        relations = tuple(
            self.vocabulary.field_name(info, (self.kind,))
            for info in self.vocabulary.predicates_of(self.kind)
            if info.value_type == "subject"
        )
        incoming = self.vocabulary.resolve_incoming(self.kind, name)
        try:
            resolved = self.vocabulary.resolve_field(
                (self.kind,), name, field_path=field_path, owner=self.kind
            )
        except ReadRefusalError:
            if len(incoming) != 1:
                raise
            resolved = incoming[0]
        if (
            isinstance(resolved, str)
            or resolved.value_type != "subject"
            or self.kind not in resolved.subject_kinds
        ):
            repair = "follow a predicate whose values are Subjects"
            if len(incoming) == 1:
                repair = (
                    f"{incoming[0].predicate} points at {self.kind}; follow it backwards "
                    'with direction "reverse"'
                )
            raise query_refusal(
                "cruxible.query.follow_not_relation",
                f"{name!r} is not a Subject-valued predicate of {self.kind}",
                nearest=nearest(name, relations) or relations[:NEAREST_LIMIT],
                repair=repair,
                field_path=field_path,
            )
        return resolved

    def _incoming(self, name: str, *, field_path: str) -> PredicateInfo:
        """A reverse follow: another kind's Subject-valued predicate naming this kind."""

        found = self.vocabulary.resolve_incoming(self.kind, name)
        if len(found) == 1:
            return found[0]
        if found:
            raise query_refusal(
                "cruxible.query.ambiguous_field",
                f"{name!r} names {len(found)} predicates that point at {self.kind}",
                nearest=tuple(sorted(info.predicate for info in found))[:NEAREST_LIMIT],
                repair="name the predicate in full",
                field_path=field_path,
            )
        incoming = tuple(info.predicate for info in self.vocabulary.incoming(self.kind))
        if not incoming:
            message = f"no Subject-valued predicate points at {self.kind}"
        elif name in self.vocabulary.predicates:
            message = f"predicate {name!r} does not name {self.kind} Subjects"
        else:
            message = f"no predicate named {name!r} points at {self.kind}"
        raise query_refusal(
            "cruxible.query.follow_not_incoming",
            message,
            nearest=nearest(name, incoming) or incoming[:NEAREST_LIMIT],
            repair=(
                f"follow backwards along a predicate whose values are {self.kind} Subjects "
                f"(orient with kind {self.kind} lists them as incoming)"
                if incoming
                else "follow forward instead, or query the other kind"
            ),
            field_path=field_path,
        )

    def field(self, name: str, *, field_path: str) -> _Field:
        head, _, rest = name.partition(".")
        follow = self.follows.get(head) if rest else None
        if follow is not None:
            info = self.vocabulary.resolve_field(
                follow.target_kinds, rest, field_path=field_path, owner=f"{head} ({follow.alias})"
            )
            label = rest if isinstance(info, str) else f"{head}.{info.predicate}"
            return _Field(name=name, binding=follow.alias, info=info, label=label)
        info = self.vocabulary.resolve_field(
            (self.kind,),
            name,
            field_path=field_path,
            owner=self.kind,
            reserved=(LAST_CHANGED_FIELD,),
        )
        label = SUBJECT_ID_FIELD if isinstance(info, str) else info.predicate
        return _Field(name=name, binding=ROOT, info=info, label=label)

    def recency(self, name: str) -> bool:
        """Whether ``name`` is the reserved ``last_changed`` of the queried Subject.

        Like ``subject_id``, it keeps that meaning unless an accepted predicate's
        full name is exactly ``last_changed``.
        """

        return name == LAST_CHANGED_FIELD and reserved_meaning(name, self.vocabulary.predicates)

    def column_name(self, item: _Field) -> str:
        """The column a selected field is served as: its shared short name."""

        if isinstance(item.info, str):
            return item.name
        if item.binding == ROOT:
            return self.vocabulary.field_name(item.info, (self.kind,))
        follow = self.follows[item.binding]
        return f"{follow.alias}.{self.vocabulary.field_name(item.info, follow.target_kinds)}"


def _literal(value: object) -> QueryLiteralRef:
    return QueryLiteralRef(value=value)


def _engine_literal(info: PredicateInfo | Literal["subject_id"], value: object) -> object:
    if not isinstance(info, str) and info.value_type == "subject":
        return f"Subject:{value}"
    return value


def _value_ref(item: _Field) -> QueryValueRef:
    if isinstance(item.info, str):
        return QuerySubjectFieldRef(binding=item.binding, field="subject_id")
    return QueryClaimValueRef(binding=item.binding, predicate=item.info.predicate)


def _engine_type(item: _Field) -> QueryValueType:
    if isinstance(item.info, str):
        return "string"
    return _ENGINE_TYPES[item.info.value_type]


def _lowerable(item: _Field, operator: str) -> bool:
    if operator == "exists":
        return not isinstance(item.info, str)
    if operator not in _LOWERED_OPERATORS:
        return False
    if isinstance(item.info, str):
        return True
    return item.info.cardinality == "one" and item.info.value_type in _ENGINE_TYPES


def _lower_filter(item: _Field, operator: str, value: object) -> GrammarFilter:
    if operator == "exists":
        assert not isinstance(item.info, str)
        return QueryClaimPresenceFilter(
            binding=item.binding, predicate=item.info.predicate, negated=not value
        )
    left = _value_ref(item)
    value_type = _engine_type(item)
    if operator == "in":
        assert isinstance(value, tuple)
        literals = {
            canonical_bytes(ref.model_dump(mode="json")): ref
            for ref in (_literal(_engine_literal(item.info, entry)) for entry in value)
        }
        return QueryMembershipFilter(
            left=left,
            values=tuple(literals[key] for key in sorted(literals)),
            value_type=value_type,
        )
    right = _literal(_engine_literal(item.info, value))
    if operator == "ne":
        # No value equals: a Subject without the value matches, and a contested
        # slot matches no value filter (its comparison is a conflict, never true).
        differs = QueryComparisonFilter(
            left=left, operator="ne", right=right, value_type=value_type
        )
        if isinstance(item.info, str):
            return differs
        absent = QueryNegationFilter(
            operand=QueryClaimPresenceFilter(binding=item.binding, predicate=item.info.predicate)
        )
        operands: list[GrammarFilter] = [differs, absent]
        operands.sort(key=lambda entry: canonical_bytes(entry.model_dump(mode="json")))
        return QueryDisjunctionFilter(filters=tuple(operands))
    return QueryComparisonFilter(
        left=left,
        operator=cast(Literal["eq", "gt", "gte", "lt", "lte"], operator),
        right=right,
        value_type=value_type,
    )


def _all_of(filters: Sequence[GrammarFilter]) -> GrammarFilter | None:
    unique = {canonical_bytes(item.model_dump(mode="json")): item for item in filters}
    ordered = [unique[key] for key in sorted(unique)]
    if not ordered:
        return None
    if len(ordered) == 1:
        return ordered[0]
    return QueryConjunctionFilter(filters=tuple(ordered))


def _checked_filters(
    plan: _CompactPlan, where: Sequence[QueryFilter]
) -> list[tuple[_Field, QueryFilterOperator, object]]:
    checked: list[tuple[_Field, QueryFilterOperator, object]] = []
    for index, item in enumerate(where):
        if plan.recency(item.field):
            continue
        path = f"where[{index}]"
        resolved = plan.field(item.field, field_path=f"{path}.field")
        check_operator(resolved.info, item.operator, field_path=path, label=resolved.label)
        if item.operator == "in":
            raw = cast(tuple[object, ...], item.value)
            value: object = tuple(
                check_value(
                    resolved.info,
                    "eq",
                    entry,
                    field_path=f"{path}.in[{position}]",
                    label=resolved.label,
                )
                for position, entry in enumerate(raw)
            )
        else:
            value = check_value(
                resolved.info,
                item.operator,
                item.value,
                field_path=f"{path}.{item.operator}",
                label=resolved.label,
            )
        checked.append((resolved, item.operator, value))
    return checked


def _require_refs(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    plan: _CompactPlan,
    checked: Sequence[tuple[_Field, QueryFilterOperator, object]],
) -> list[tuple[_Field, QueryFilterOperator, object]]:
    """A Subject a filter names by reference or by id must exist; a wrong one refuses.

    A reference that names no Subject resolves through the aliases of its kind
    (``semantic.alias``): one match stands for the Subject it names, several
    refuse ``cruxible.query.alias_ambiguous`` naming each.
    """

    wanted: list[tuple[str, tuple[str, ...], str, int]] = []
    for index, (item, operator, value) in enumerate(checked):
        if operator not in {"eq", "ne", "in"}:
            continue
        values = cast(tuple[object, ...], value) if operator == "in" else (value,)
        if isinstance(item.info, str):
            kinds = (
                (plan.kind,) if item.binding == ROOT else plan.follows[item.binding].target_kinds
            )
            wanted.extend((str(entry), kinds, "id", index) for entry in values)
        elif item.info.value_type == "subject":
            wanted.extend(
                (str(entry), (str(entry).split("/", 1)[0],), "ref", index) for entry in values
            )
    if not wanted:
        return list(checked)
    from cruxible_core.indexes.subject_identity import KeyReader, KeyTuple, tree_key_reader

    rewritten: dict[tuple[int, str], str] = {}
    with instance.bind_accepted_projection(coordinate) as projection:
        connection = projection.typed.connection
        cached_key_reader: list[KeyReader] = []

        def key_reader(kind: str, text: str) -> KeyTuple | None:
            if not cached_key_reader:
                direct_sources = getattr(projection, "_direct_ledger_sources", None)
                if isinstance(direct_sources, Mapping):
                    cached_key_reader.append(tree_key_reader(direct_sources))
                else:
                    cached_key_reader.append(
                        tree_key_reader(instance.immutable_tree_at(coordinate.git_oid))
                    )
            return cached_key_reader[0](kind, text)

        for value, kinds, form, index in wanted:
            subject_id = value.split("/", 1)[1] if form == "ref" else value
            found: list[str] = []
            for kind in kinds:
                resolution = resolve_subject_ref(
                    connection, kind, subject_id, key_reader=key_reader
                )
                if resolution.ambiguous:
                    raise query_refusal(
                        "cruxible.query.alias_ambiguous",
                        f"{kind}/{subject_id} names no Subject, and an alias of {kind} names "
                        f"{len(resolution.candidates)} of them",
                        nearest=resolution.candidates,
                        repair="name one of the listed Subjects",
                        field_path=f"where[{index}]",
                    )
                if resolution.ref is not None:
                    found.append(resolution.ref)
            if found:
                if found[0].split("/", 1)[1] != subject_id or form == "ref":
                    rewritten[(index, value)] = (
                        found[0] if form == "ref" else found[0].split("/", 1)[1]
                    )
                continue
            marks = ",".join("?" for _ in kinds)
            known = {
                f"{kind}/{known_id}"
                for kind, known_id in connection.execute(
                    "SELECT subject_kind, subject_id FROM subjects "
                    f"WHERE subject_kind IN ({marks})",
                    kinds,
                )
            }
            names = sorted(known) if form == "ref" else [name.split("/", 1)[1] for name in known]
            raise query_refusal(
                "cruxible.query.unknown_ref",
                f"no accepted Subject {value!r} of {' / '.join(kinds)} exists",
                nearest=nearest(value, names),
                repair="name an existing Subject (query the kind without where to list them)",
                field_path=f"where[{index}]",
            )
    if not rewritten:
        return list(checked)
    result: list[tuple[_Field, QueryFilterOperator, object]] = []
    for index, (item, operator, value) in enumerate(checked):
        if operator == "in":
            entries = cast(tuple[object, ...], value)
            value = tuple(rewritten.get((index, str(entry)), entry) for entry in entries)
        elif operator in {"eq", "ne"}:
            value = rewritten.get((index, str(value)), value)
        result.append((item, operator, value))
    return result


def _comparable(info: PredicateInfo | Literal["subject_id"], value: object) -> object:
    if isinstance(info, str):
        return value
    ranked = info.ranked if info.value_type == "enum" else None
    if ranked is not None:
        # An ordered enum compares by declared rank; a non-member has none.
        return ranked.rank(value)
    if info.value_type == "decimal":
        from decimal import Decimal

        try:
            return Decimal(str(value))
        except ArithmeticError:  # pragma: no cover - checked values are numeric
            return value
    if info.value_type == "timestamp" and isinstance(value, str):
        from cruxible_core.service.discovery.query_vocabulary import _parse_instant

        return _parse_instant(value) or value
    return value


def _contested(cardinality: str, values: Sequence[object]) -> bool:
    """A one-value slot holding more than one live value: no value filter matches it."""

    return cardinality == "one" and len(distinct(values)) > 1


def _inline_matches(item: _InlineFilter, values: Sequence[object]) -> bool:
    operator = item.operator
    if operator == "contains":
        needle = str(item.value).casefold()
        return any(isinstance(value, str) and needle in value.casefold() for value in values)
    info = item.field.info
    typed = [_comparable(info, value) for value in values]
    if operator == "in":
        wanted = {
            _member_key(_comparable(info, entry)) for entry in cast(tuple[object, ...], item.value)
        }
        return any(_member_key(value) in wanted for value in typed)
    target = _comparable(info, item.value)
    if operator == "eq":
        return any(value == target for value in typed)
    if operator == "ne":
        return not any(value == target for value in typed)
    return any(_ordered_match(operator, value, target) for value in typed)


def _ordered_match(operator: str, left: Any, right: Any) -> bool:
    try:
        if operator == "lt":
            return bool(left < right)
        if operator == "lte":
            return bool(left <= right)
        if operator == "gt":
            return bool(left > right)
        return bool(left >= right)
    except TypeError:
        return False


def _member_key(value: object) -> tuple[str, object]:
    """A hashable membership key over comparable forms: instants, decimals, text.

    The key is (type tag, form), so no two types meet: a boolean stays apart from
    the integers it would otherwise equal, and a JSON array or object is keyed by
    its sorted JSON text under its own tag, never equal to a string spelling it.
    """

    if isinstance(value, bool):
        return ("boolean", value)
    try:
        hash(value)
    except TypeError:
        return ("json", canonical_json(value, default=repr))
    return ("scalar", value)


def _accepted(query: QueryDefinition) -> AcceptedQueryDefinition:
    strict = validate_query_definition(query)
    return AcceptedQueryDefinition(
        path=query_definition_path(strict.identity.name),
        query=strict,
        artifact_digest=query_definition_digest(strict).tagged,
    )


def _refuse_engine(result: ClaimQueryResult, *, declared: Sequence[str] = ()) -> None:
    if result.refusal is None:
        return
    code = result.refusal.code
    repair = None
    if code in {
        "cruxible.query.parameter_undeclared",
        "cruxible.query.parameter_missing",
        "cruxible.query.parameter_type_mismatch",
    }:
        repair = (
            f"give a value for each declared parameter: {', '.join(declared)}"
            if declared
            else "give no parameters"
        )
    raise query_refusal(code, result.refusal.message, nearest=declared, repair=repair)


def _server_budgets(budgets: QueryBudgets, ceiling: int) -> QueryBudgets:
    """A definition's own budgets held under the query surface's server ceiling."""

    return budgets.model_copy(
        update={
            "max_results": min(budgets.max_results, ceiling),
            "max_paths": None if budgets.max_paths is None else min(budgets.max_paths, ceiling),
            "max_paths_per_result": (
                None
                if budgets.max_paths_per_result is None
                else min(budgets.max_paths_per_result, ceiling)
            ),
        }
    )


def _format_capped(
    clipped: tuple[str, ...], limits: Mapping[str, int | None]
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    if not clipped:
        return (), ()
    capped = tuple(f"{name}={limits.get(name)}" for name in clipped)
    note = (
        f"the answer hit the server cap {', '.join(capped)}; rows past it are not listed; "
        "narrow the query with where"
    )
    return capped, (note,)


def _capped(result: ClaimQueryResult) -> tuple[tuple[str, ...], tuple[str, ...]]:
    clipped = tuple(
        item for item in result.truncation.clipped_budgets if item != "include_max_items"
    )
    limits = {
        "max_results": result.budgets.max_results,
        "max_paths": result.budgets.max_paths,
        "max_paths_per_result": result.budgets.max_paths_per_result,
    }
    return _format_capped(clipped, limits)


def _default_columns(
    vocabulary: QueryVocabulary, kind: str
) -> tuple[list[PredicateInfo], tuple[str, ...]]:
    def shown_as(info: PredicateInfo) -> str:
        return vocabulary.field_name(info, (kind,))

    predicates = sorted(
        vocabulary.predicates_of(kind), key=lambda info: (shown_as(info), info.predicate)
    )
    shown = predicates[:DEFAULT_COLUMN_CAP]
    left_out = tuple(shown_as(info) for info in predicates[DEFAULT_COLUMN_CAP:])
    notes: tuple[str, ...] = ()
    if left_out:
        notes = (
            f"showing {DEFAULT_COLUMN_CAP} of {len(predicates)} predicates; left out: "
            f"{', '.join(left_out)} (name them in select)",
        )
    return shown, notes


@dataclass
class _RowRenderer:
    """Render rows of bound Subjects into values and flags, reading only one page.

    ``status`` selects which Claims each cell shows (``live`` is the slot's
    answer as ``get`` shows it); ``claims`` also answers each cell's Claims.
    """

    instance: PlaybillInstance
    coordinate: AcceptedProjectionCoordinate
    vocabulary: QueryVocabulary
    evaluation_time: datetime
    columns: Sequence[_Column]
    values: ValueIndex = field(default_factory=ValueIndex)
    status: tuple[QueryClaimStatus, ...] = _LIVE_ONLY
    claims: bool = False
    retired: ValueIndex = field(default_factory=ValueIndex)
    # Rows also state their Subject's lifecycle: a compact query whose status
    # admits retired Subjects lists them beside the live ones.
    lifecycle: bool = False
    # The Claim paths behind every cell rendered so far.
    served: set[str] = field(default_factory=set)

    def _shown(
        self, path: str, predicate: str, reads: Mapping[str, ClaimRead]
    ) -> tuple[list[LiveValue], list[LiveValue]]:
        """The live and retired Claims one cell shows, in index order."""

        slot = self.values.slot(path, predicate)
        answer = [
            item
            for item in slot
            if item.identity in reads and reads[item.identity].status in _ANSWER_STATUSES
        ] or list(slot)
        live = [
            item
            for item in slot
            if ("live" in self.status and item in answer)
            or (item.identity in reads and reads[item.identity].status in self.status)
        ]
        retired = self.retired.slot(path, predicate) if "retired" in self.status else []
        return live, list(retired)

    def _cell_claim(self, item: LiveValue, reads: Mapping[str, ClaimRead]) -> QueryClaim:
        value: object = item.value
        read = reads.get(item.identity)
        return QueryClaim(
            claim=item.identity.removeprefix("Claim:"),
            value=summary_value(
                value, read_whole=whole_value_read(item.identity, self.coordinate.git_oid)
            ),
            verdict="retired" if read is None else read.verdict,
            status=cast(Any, "retired" if read is None else read.status),
            role=cast(Any, item.role),
            qualifier=item.qualifier,
        )

    def render(
        self,
        rows: Sequence[dict[str, str | None]],
        *,
        extra_flags: Sequence[set[QueryFlag]] | None = None,
    ) -> list[dict[str, Any]]:
        by_binding: dict[str, set[str]] = {}
        predicates: dict[str, set[str]] = {}
        for column in self.columns:
            if column.field is not None and column.field.predicate is not None:
                predicates.setdefault(column.binding, set()).add(column.field.predicate)
        for row in rows:
            for binding, path in row.items():
                if path is not None:
                    by_binding.setdefault(binding, set()).add(path)
        paths = {path for bound in by_binding.values() for path in bound}
        for binding, wanted in predicates.items():
            ensure_values(
                self.values,
                self.instance,
                self.coordinate,
                paths=by_binding.get(binding, set()),
                predicates=wanted,
            )
            if "retired" in self.status:
                ensure_values(
                    self.retired,
                    self.instance,
                    self.coordinate,
                    paths=by_binding.get(binding, set()),
                    predicates=wanted,
                    lifecycle="retired",
                )
        with self.instance.bind_accepted_projection(self.coordinate) as projection:
            labels = subject_labels(projection.typed.connection, paths)
            lifecycles = (
                subject_lifecycles(
                    projection.typed.connection,
                    {path for row in rows if (path := row.get(ROOT)) is not None},
                )
                if self.lifecycle
                else {}
            )
        slot_members: list[LiveValue] = []
        for row in rows:
            for column in self.columns:
                path = row.get(column.binding)
                if path is None or column.field is None or column.field.predicate is None:
                    continue
                slot_members.extend(self.values.slot(path, column.field.predicate))
        # The page's nones (inverse Claims), read only for its inverse-bearing
        # columns' slots: never values, listed beside them under ``nones``.
        inverse_predicates: dict[str, set[str]] = {}
        for column in self.columns:
            info = None if column.field is None else column.field.info
            if not isinstance(info, str) and info is not None and info.claim_type.inverse:
                inverse_predicates.setdefault(column.binding, set()).add(info.predicate)
        nones: dict[tuple[str, str], list[LiveNone]] = {}
        if inverse_predicates:
            with self.instance.bind_accepted_projection(self.coordinate) as projection:
                for binding, wanted in sorted(inverse_predicates.items()):
                    for found_none in read_live_nones(
                        projection.typed.connection,
                        subject_paths=by_binding.get(binding, set()),
                        predicates=wanted,
                    ):
                        nones.setdefault(
                            (found_none.subject_path, found_none.predicate), []
                        ).append(found_none)
        # A none contends in its slot, so each slot's resolution reads it too.
        reads = claim_reads(
            self.instance,
            self.coordinate,
            identities=[
                *(item.identity for item in slot_members),
                *(item.identity for found in nones.values() for item in found),
            ],
            evaluation_time=self.evaluation_time,
        )
        rendered: list[dict[str, Any]] = []
        for position, row in enumerate(rows):
            root = row.get(ROOT)
            label = labels.get(root or "", root or "")
            out: dict[str, Any] = {
                "subject": label,
                "subject_id": label.split("/", 1)[1] if "/" in label else label,
            }
            if self.lifecycle:
                out["lifecycle"] = lifecycles.get(root or "", "live")
            row_flags: set[QueryFlag] = set(extra_flags[position]) if extra_flags else set()
            cell_claims: dict[str, list[dict[str, Any]]] = {}
            cell_nones: dict[str, list[dict[str, Any]]] = {}
            for column in self.columns:
                path = row.get(column.binding)
                if column.field is None:
                    out[column.name] = None if path is None else labels.get(path, path)
                    continue
                if isinstance(column.field.info, str):
                    bound = None if path is None else labels.get(path, path)
                    out[column.name] = None if bound is None else bound.split("/", 1)[-1]
                    continue
                info = column.field.info
                live, retired = (
                    ([], []) if path is None else self._shown(path, info.predicate, reads)
                )
                self.served.update(
                    claim_path(item.identity.removeprefix("Claim:")) for item in (*live, *retired)
                )
                for item in live:
                    row_flags.update(reads[item.identity].flags if item.identity in reads else ())
                row_flags.update(
                    answer_flags(
                        info.cardinality, len(distinct(_value_identity(item) for item in live))
                    )
                )
                values = distinct(_value_identity(item) for item in (*live, *retired))
                listed = info.cardinality == "many" or len(values) > 1
                if listed:
                    out[column.name] = values
                else:
                    out[column.name] = values[0] if values else None
                if self.claims and (live or retired):
                    cell_claims[column.name] = [
                        self._cell_claim(item, reads).model_dump(mode="json")
                        for item in (*live, *retired)
                    ]
                slot_nones = [] if path is None else nones.get((path, info.predicate), [])
                shown_nones = [
                    (none, reads[none.identity])
                    for none in slot_nones
                    if none.identity in reads
                    and ("live" in self.status or reads[none.identity].status in self.status)
                ]
                for none, read in shown_nones:
                    row_flags.update(read.flags)
                    self.served.add(claim_path(none.identity.removeprefix("Claim:")))
                if shown_nones:
                    cell_nones[column.name] = [
                        QueryNone(
                            claim=none.identity.removeprefix("Claim:"),
                            of=summary_value(none.of),
                            verdict=read.verdict,
                            status=cast(Any, read.status),
                            flags=read.flags,
                            qualifier=none.qualifier,
                        ).model_dump(mode="json")
                        for none, read in shown_nones
                    ]
            out["flags"] = ordered_flags(row_flags)
            if self.claims:
                out["claims"] = cell_claims
            if cell_nones:
                out["nones"] = cell_nones
            rendered.append(out)
        return rendered


def _value_identity(item: LiveValue) -> object:
    """Canonical native literal or Subject value used for deduplication."""

    return item.value


def _searchable(item: LiveValue) -> str | None:
    """The native string ``contains`` matches."""

    return item.value if isinstance(item.value, str) else None


def _compact_columns(
    plan: _CompactPlan, request: QueryRequest
) -> tuple[list[_Column], list[QueryColumn], tuple[str, ...]]:
    """The columns a compact query serves, each under its own row key."""

    wanted: dict[tuple[str, ...], _Wanted] = {}

    def want(item: _Field | _Follow, names: tuple[str, ...]) -> None:
        if isinstance(item, _Follow):
            owner: tuple[str, ...] = ("follow", item.alias)
        else:
            owner = ("field", item.binding, item.predicate or SUBJECT_ID_FIELD)
        wanted.setdefault(owner, _Wanted(owner=owner, names=names, item=item))

    notes: tuple[str, ...] = ()
    if request.select:
        for index, name in enumerate(request.select):
            if name in plan.follows:
                want(plan.follows[name], (name,))
                continue
            if plan.recency(name):
                continue
            resolved = plan.field(name, field_path=f"select[{index}]")
            if resolved.binding == ROOT and isinstance(resolved.info, str):
                continue
            if isinstance(resolved.info, str):
                want(resolved, (plan.column_name(resolved),))
                continue
            full = resolved.info.predicate
            if resolved.binding != ROOT:
                full = f"{resolved.binding}.{full}"
            want(resolved, (plan.column_name(resolved), full))
    else:
        shown, notes = _default_columns(plan.vocabulary, plan.kind)
        for info in shown:
            name = plan.vocabulary.field_name(info, (plan.kind,))
            want(
                _Field(name=name, binding=ROOT, info=info, label=info.predicate),
                (name, info.predicate),
            )
        for follow in plan.follows.values():
            want(follow, (follow.alias,))
    items = list(wanted.values())
    columns: list[_Column] = []
    output: list[QueryColumn] = []
    for item, key in zip(items, _column_keys(items), strict=True):
        if isinstance(item.item, _Follow):
            columns.append(_Column(name=key, binding=item.item.alias, field=None))
        else:
            columns.append(_Column(name=key, binding=item.item.binding, field=item.item))
        output.append(_column(item.item, name=key))
    return columns, output, notes


def _validate_continuation(
    continuation: _QueryCursor | None,
    *,
    snapshot: str,
    total: int,
) -> int:
    if continuation is None:
        return 0
    if continuation.snapshot != _digest_part(snapshot):
        raise ListCursorStale(
            f"{ListCursorStale.error_code}: the query answer changed since the "
            "cursor's first page; query again without a cursor"
        )
    if continuation.offset > total:
        raise _cursor_mismatch("the cursor's place is past the end of the answer")
    return continuation.offset


def _plain_kind_page(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    *,
    kind: str,
    with_retired: bool,
    max_results: int,
    limit: int,
    continuation: _QueryCursor | None,
) -> tuple[list[dict[str, str | None]], int, str, tuple[str, ...], tuple[str, ...]]:
    """Slice one byte-ordered page of Subjects of ``kind`` directly from indexes.

    Every accepted Subject path is ASCII ``subjects/<kind>/<id>.json`` using
    only ``[a-z0-9_./-]`` (every byte ``> ord('"')`` with no JSON escaping), so
    SQLite's BINARY ``ORDER BY path`` matches ``_Row.identity()`` byte order.
    The exact total comes from the trigger-maintained ``query_subject_counts``
    table, avoiding parsing Subject blobs or constructing ``QueryRowBinding``
    for unreturned rows.
    """

    from cruxible_client.contracts.errors import ProjectionIntegrityError

    with instance.bind_accepted_projection(coordinate) as projection:
        connection = projection.typed.connection
        if with_retired:
            row = connection.execute(
                "SELECT coalesce(sum(amount), 0) FROM query_subject_counts WHERE subject_kind=?",
                (kind,),
            ).fetchone()
        else:
            row = connection.execute(
                "SELECT coalesce(sum(amount), 0) FROM query_subject_counts "
                "WHERE subject_kind=? AND lifecycle='live'",
                (kind,),
            ).fetchone()
        total_count = 0 if row is None else int(row[0])
        total_candidates = min(total_count, max_results)
        capped, cap_notes = _format_capped(
            ("max_results",) if total_count > max_results else (),
            {"max_results": max_results},
        )
        snapshot = typed_digest(
            Sha256Value,
            _KIND_SNAPSHOT_DIGEST_DOMAIN,
            {
                "coordinate": AcceptedCoordinate.from_internal(coordinate).model_dump(mode="json"),
                "kind": kind,
                "with_retired": with_retired,
                "max_results": max_results,
                "total_candidates": total_candidates,
            },
        ).tagged
        start = _validate_continuation(continuation, snapshot=snapshot, total=total_candidates)
        fetch_limit = min(limit, max(0, total_candidates - start))
        if fetch_limit <= 0:
            paths: tuple[str, ...] = ()
        elif with_retired:
            prefix = f"subjects/{kind}/"
            upper = prefix[:-1] + chr(ord("/") + 1)
            paths = tuple(
                str(item[0])
                for item in connection.execute(
                    "SELECT path FROM subjects WHERE path>=? AND path<? "
                    "ORDER BY path LIMIT ? OFFSET ?",
                    (prefix, upper, fetch_limit, start),
                )
            )
        else:
            paths = tuple(
                str(item[0])
                for item in connection.execute(
                    "SELECT path FROM subjects INDEXED BY subjects_by_kind_lifecycle_path "
                    "WHERE subject_kind=? AND lifecycle='live' "
                    "ORDER BY path LIMIT ? OFFSET ?",
                    (kind, fetch_limit, start),
                )
            )
    if len(paths) != fetch_limit:
        raise ProjectionIntegrityError(
            f"query_subject_counts disagrees with subjects for kind {kind!r}: "
            f"expected {fetch_limit} page row(s) at offset {start}, found {len(paths)}"
        )
    return [{ROOT: path} for path in paths], total_candidates, snapshot, capped, cap_notes


def _compact_subject_query(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    vocabulary: QueryVocabulary,
    request: QueryRequest,
    evaluation_time: datetime,
    *,
    continuation: _QueryCursor | None = None,
) -> _Answer:
    plan = _CompactPlan(vocabulary, request)
    checked = _require_refs(instance, coordinate, plan, _checked_filters(plan, request.where))
    lowered: list[GrammarFilter] = []
    inline: list[_InlineFilter] = []
    for resolved, operator, value in checked:
        if _lowerable(resolved, operator):
            lowered.append(_lower_filter(resolved, operator, value))
        else:
            inline.append(_InlineFilter(field=resolved, operator=operator, value=value))
    recent = [
        (
            item.operator,
            check_last_changed_filter(item.operator, item.value, field_path=f"where[{index}]"),
        )
        for index, item in enumerate(request.where)
        if plan.recency(item.field)
    ]
    recency_order: Literal["ascending", "descending"] | None = None
    orderings: list[QueryOrdering] = []
    for index, raw in enumerate(request.order_by):
        path = f"order_by[{index}]"
        descending = raw.startswith("-")
        name = raw.removeprefix("-").removeprefix("+")
        if plan.recency(name):
            if recency_order is not None:
                raise query_refusal(
                    "cruxible.query.order_repeated",
                    "order_by names the same field twice",
                    repair="name each field once",
                    field_path="order_by",
                )
            if index != 0:
                raise query_refusal(
                    "cruxible.query.order_not_applicable",
                    f"{LAST_CHANGED_FIELD} orders only as the first key",
                    repair=f"put {LAST_CHANGED_FIELD} (or -{LAST_CHANGED_FIELD}) first in order_by",
                    field_path=path,
                )
            recency_order = "descending" if descending else "ascending"
            continue
        resolved = plan.field(name, field_path=path)
        if not isinstance(resolved.info, str) and (
            resolved.info.cardinality != "one" or resolved.info.value_type not in ORDERABLE_TYPES
        ):
            raise query_refusal(
                "cruxible.query.order_not_applicable",
                f"cannot order by {resolved.label} "
                f"({resolved.info.cardinality}-valued {resolved.info.value_type})",
                repair="order by a one-valued scalar predicate or subject_id",
                field_path=path,
            )
        orderings.append(
            QueryOrdering(
                key=_value_ref(resolved),
                direction="descending" if descending else "ascending",
                value_type=_engine_type(resolved),
            )
        )
    kind_predicates = vocabulary.predicates_of(plan.kind)
    columns, output, notes = _compact_columns(plan, request)
    recency_column = (
        bool(recent)
        or recency_order is not None
        or any(plan.recency(name) for name in request.select)
    )
    if recency_column:
        output.append(QueryColumn(name=LAST_CHANGED_FIELD, type="integer", cardinality="one"))

    follows = tuple(plan.follows.values())
    path_shape = bool(follows)
    budgets = QueryBudgets(
        max_results=COMPACT_QUERY_MAX_RESULTS,
        max_traversal_depth=len(follows),
        max_paths=COMPACT_QUERY_MAX_RESULTS if path_shape else None,
        max_paths_per_result=COMPACT_QUERY_MAX_RESULTS if path_shape else None,
    )
    ordering_keys = {canonical_bytes(item.key.model_dump(mode="json")) for item in orderings}
    if len(ordering_keys) != len(orderings):
        raise query_refusal(
            "cruxible.query.order_repeated",
            "order_by names the same field twice",
            repair="name each field once",
            field_path="order_by",
        )
    draft: dict[str, Any] = {
        "artifact_format": "cruxible-query-definition-v3",
        "identity": ArtifactIdentity(kind="QueryDefinition", name=INLINE_DEFINITION_NAME),
        "entry": QueryEntry(binding=ROOT, subject_kinds=(plan.kind,)),
        "traversal": tuple(
            QueryTraversalStep(
                binding=follow.alias,
                from_binding=ROOT,
                predicate=follow.info.predicate,
                direction=follow.direction,
                required=False,
                target_subject_kinds=follow.lowered_targets,
            )
            for follow in follows
        ),
        "where": _all_of(lowered),
        "result_binding": ROOT,
        "result_shape": "path" if path_shape else "subject",
        "result_cardinality": "many",
        "dedupe": "path" if path_shape else "subject",
        "orderings": tuple(orderings),
        "evaluation_policy": QueryEvaluationPolicy(
            visible_verdicts=_ALL_VERDICTS,
            visible_currency=_ALL_CURRENCY,
            conflict_behavior="surface_conflicts",
        ),
        "default_budgets": budgets,
        "maximum_budgets": budgets,
    }
    spec = QueryDefinitionSpec(**draft)
    definition = _accepted(spec)
    with_retired = "retired" in request.status
    renderer = _RowRenderer(
        instance=instance,
        coordinate=coordinate,
        vocabulary=vocabulary,
        evaluation_time=evaluation_time,
        columns=columns,
        status=request.status,
        claims=request.claims,
        lifecycle=with_retired,
    )
    changed: dict[str, int] = {}

    def render(page: Sequence[Any]) -> list[dict[str, Any]]:
        rendered = renderer.render(cast(Sequence[dict[str, str | None]], page))
        if not recency_column:
            return rendered
        roots = [row.get(ROOT) for row in page]
        missing = {root for root in roots if root is not None and root not in changed}
        if missing:
            changed.update(subject_last_changed(instance, coordinate, missing))
        for row, root in zip(rendered, roots, strict=True):
            row[LAST_CHANGED_FIELD] = None if root is None else changed.get(root, 0)
        return rendered

    if (
        not request.where
        and request.contains is None
        and not follows
        and not orderings
        and recency_order is None
    ):
        page_candidates, total_candidates, snapshot, capped, cap_notes = _plain_kind_page(
            instance,
            coordinate,
            kind=plan.kind,
            with_retired=with_retired,
            max_results=COMPACT_QUERY_MAX_RESULTS,
            limit=request.limit,
            continuation=continuation,
        )
        return _Answer(
            mode="inline",
            kind=plan.kind,
            spec_digest=definition.artifact_digest,
            columns=tuple(output),
            candidates=page_candidates,
            keys=(),
            render=render,
            capped=capped,
            notes=(*notes, *cap_notes),
            served=renderer.served,
            total_candidates=total_candidates,
            snapshot=snapshot,
        )

    result = evaluate_accepted_query(
        instance,
        definition,
        coordinate=coordinate,
        evaluation_time=evaluation_time,
        live_subjects_only=not with_retired and not follows,
    )
    _refuse_engine(result)
    capped, cap_notes = _capped(result)
    bindings = (ROOT, *(follow.alias for follow in follows))
    candidates, _keys = _bound_rows(result.rows, bindings)
    if not with_retired:
        # A retired Subject is not part of the kind's live state (orient counts
        # and samples live Subjects only); status "retired" lists it, marked.
        with instance.bind_accepted_projection(coordinate) as projection:
            lifecycles = subject_lifecycles(
                projection.typed.connection,
                {bound for row in candidates if (bound := row.get(ROOT)) is not None},
            )
        candidates = [row for row in candidates if lifecycles.get(row.get(ROOT) or "") != "retired"]
    if inline or request.contains is not None:
        candidates = _apply_inline(
            instance,
            coordinate,
            renderer.values,
            candidates,
            inline,
            contains=request.contains,
            kind_predicates=tuple(info.predicate for info in kind_predicates),
            cardinality_of={
                predicate: info.cardinality for predicate, info in vocabulary.predicates.items()
            },
        )
    # last_changed is read for every candidate only when the answer is filtered
    # or ordered by it; a column alone reads it for the rendered page.
    if recent or recency_order is not None:
        changed = subject_last_changed(
            instance,
            coordinate,
            (bound for row in candidates if (bound := row.get(ROOT)) is not None),
        )
        candidates = [
            row
            for row in candidates
            if all(
                last_changed_matches(operator, expected, changed.get(row.get(ROOT) or "", 0))
                for operator, expected in recent
            )
        ]
    keys = [tuple(row.get(binding) or "" for binding in bindings) for row in candidates]
    if follows and not orderings:
        # Rows about one Subject belong together: with no order_by, a follow
        # answer sorts by the queried Subject, then each follow alias in request
        # order (an unbound alias first). The key is the page key, so cursors
        # continue this same total order.
        order = sorted(range(len(keys)), key=keys.__getitem__)
        candidates = [candidates[index] for index in order]
        keys = [keys[index] for index in order]
    if recency_order is not None:
        # Sorted on the generation; ties keep the evaluator's order (the rest of
        # order_by, else the Subject path), so the page key and cursor continue
        # one total order.
        sign = -1 if recency_order == "descending" else 1
        order = sorted(
            range(len(candidates)),
            key=lambda index: (sign * changed.get(candidates[index].get(ROOT) or "", 0), index),
        )
        candidates = [candidates[index] for index in order]
        keys = [keys[index] for index in order]
        if capped:
            notes = (
                *notes,
                f"{LAST_CHANGED_FIELD} orders only the rows under the server cap; narrow the "
                "query with where (e.g. last_changed>=N) to see the most recent",
            )

    return _Answer(
        mode="inline",
        kind=plan.kind,
        spec_digest=definition.artifact_digest,
        columns=tuple(output),
        candidates=candidates,
        keys=keys,
        render=render,
        capped=capped,
        notes=(*notes, *cap_notes),
        served=renderer.served,
    )


def _bound_rows(
    rows: Sequence[Any], bindings: tuple[str, ...]
) -> tuple[list[dict[str, str | None]], list[tuple[str, ...]]]:
    """One row per bound Subject and followed target, in the evaluator's order.

    Two relation Claims can bind the same (Subject, target) pair, which the
    evaluator reports as two paths. A row shows the bound Subjects, not the
    relation Claims, so the pair is one row; its bindings are its page key.
    """

    candidates: list[dict[str, str | None]] = []
    keys: list[tuple[str, ...]] = []
    seen: set[tuple[str, ...]] = set()
    for row in rows:
        bound = {binding.binding: binding.subject_path for binding in row.bindings}
        key = tuple(bound.get(binding) or "" for binding in bindings)
        if key in seen:
            continue
        seen.add(key)
        candidates.append(bound)
        keys.append(key)
    return candidates, keys


def _apply_inline(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    values: ValueIndex,
    candidates: list[dict[str, str | None]],
    inline: Sequence[_InlineFilter],
    *,
    contains: str | None,
    kind_predicates: tuple[str, ...],
    cardinality_of: Mapping[str, str],
) -> list[dict[str, str | None]]:
    wanted: dict[str, set[str]] = {}
    for item in inline:
        if item.field.predicate is not None:
            wanted.setdefault(item.field.binding, set()).add(item.field.predicate)
    if contains is not None:
        wanted.setdefault(ROOT, set()).update(kind_predicates)
    for binding, predicates in wanted.items():
        ensure_values(
            values,
            instance,
            coordinate,
            paths={row[binding] for row in candidates if row.get(binding) is not None},  # type: ignore[misc]
            predicates=predicates,
        )
    labels: dict[str, str] = {}
    if any(isinstance(item.field.info, str) for item in inline):
        with instance.bind_accepted_projection(coordinate) as projection:
            labels = subject_labels(
                projection.typed.connection,
                {path for row in candidates for path in row.values() if path is not None},
            )
    needle = None if contains is None else contains.casefold()
    kept: list[dict[str, str | None]] = []
    for row in candidates:
        matched = True
        for item in inline:
            path = row.get(item.field.binding)
            if isinstance(item.field.info, str):
                label = None if path is None else labels.get(path)
                cell: list[object] = [] if label is None else [label.split("/", 1)[1]]
            else:
                cell = (
                    []
                    if path is None
                    else [value.value for value in values.slot(path, item.field.info.predicate)]
                )
                identities = (
                    []
                    if path is None
                    else [
                        _value_identity(value)
                        for value in values.slot(path, item.field.info.predicate)
                    ]
                )
                if _contested(item.field.info.cardinality, identities):
                    matched = False
                    break
            if not _inline_matches(item, cell):
                matched = False
                break
        if matched and needle is not None:
            root = row.get(ROOT)
            matched = root is not None and any(
                (text := _searchable(value)) is not None
                and needle in text.casefold()
                and not _contested(
                    cardinality_of.get(value.predicate, "many"),
                    [_value_identity(mate) for mate in values.slot(root, value.predicate)],
                )
                for value in values.subject(root)
            )
        if matched:
            kept.append(row)
    return kept


# -- contains across every kind ------------------------------------------------


def _contains_everywhere(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    vocabulary: QueryVocabulary,
    request: QueryRequest,
    evaluation_time: datetime,
) -> _Answer:
    assert request.contains is not None
    needle = request.contains.casefold()
    matches = [
        item
        for item in read_live_values(instance, coordinate, subject_paths=None, predicates=None)
        if (text := _searchable(item)) is not None and needle in text.casefold()
    ]
    matches.sort(key=lambda item: (item.subject_path, item.predicate, item.identity))
    spec_digest = typed_digest(
        Sha256Value, _CONTAINS_DIGEST_DOMAIN, {"contains": request.contains}
    ).tagged
    served: set[str] = set()

    def render(page: Sequence[Any]) -> list[dict[str, Any]]:
        items = cast(Sequence[LiveValue], page)
        served.update(claim_path(item.identity.removeprefix("Claim:")) for item in items)
        slots = sorted({(item.subject_path, item.predicate) for item in items})
        slot_values = ValueIndex()
        for path, predicate in slots:
            ensure_values(slot_values, instance, coordinate, paths=(path,), predicates=(predicate,))
        mates = [value for path, predicate in slots for value in slot_values.slot(path, predicate)]
        flags = claim_flags(
            instance,
            coordinate,
            identities=[item.identity for item in mates],
            evaluation_time=evaluation_time,
        )
        with instance.bind_accepted_projection(coordinate) as projection:
            labels = subject_labels(
                projection.typed.connection, {item.subject_path for item in items}
            )
        rows: list[dict[str, Any]] = []
        for item in items:
            label = labels.get(item.subject_path, item.subject_path)
            marks = set(flags.get(item.identity, ()))
            info = vocabulary.predicates.get(item.predicate)
            slot = slot_values.slot(item.subject_path, item.predicate)
            if info is not None:
                marks.update(
                    answer_flags(
                        info.cardinality, len(distinct(_value_identity(value) for value in slot))
                    )
                )
            row: dict[str, Any] = {
                "subject": label,
                "subject_id": label.split("/", 1)[-1],
                "kind": label.split("/", 1)[0],
                "predicate": item.predicate,
                "value": item.value,
                "claim": item.identity.removeprefix("Claim:"),
            }
            rows.append({**row, "flags": ordered_flags(marks)})
        return rows

    return _Answer(
        mode="inline",
        kind=None,
        spec_digest=spec_digest,
        columns=(
            QueryColumn(name="kind", type="string"),
            QueryColumn(name="predicate", type="string"),
            QueryColumn(name="value", type="string"),
            QueryColumn(name="claim", type="string"),
        ),
        candidates=matches,
        keys=[(item.identity,) for item in matches],
        render=render,
        served=served,
    )


# -- ClaimType and Procedure definitions ---------------------------------------

_ARTIFACT_FIELDS: dict[str, tuple[str, ...]] = {
    "ClaimType": (
        "namespace",
        "name",
        "subject_kind",
        "role",
        "selector",
        "on_conflict",
        "captured_required",
        "kit",
    ),
    "Procedure": ("namespace", "name"),
}
#: A definition filter's name where its column is named otherwise, so ``select``
#: and ``order_by`` take the names ``where`` does.
_ARTIFACT_FIELD_COLUMNS: dict[str, dict[str, str]] = {
    "ClaimType": {"name": "predicate", "subject_kind": "subject_kinds"},
}
#: Definition filters whose values are true or false.
_ARTIFACT_BOOLEAN_FIELDS = frozenset({"captured_required"})
_ROLES = ("derivation", "normative", "observation")
_ARTIFACT_COLUMNS: dict[str, tuple[QueryColumn, ...]] = {
    "ClaimType": (
        QueryColumn(name="predicate", type="string"),
        QueryColumn(name="subject_kinds", type="string", cardinality="many"),
        QueryColumn(name="object", type="string"),
        QueryColumn(name="cardinality", type="enum", members=("many", "one"), cardinality="one"),
        QueryColumn(name="members", type="string", cardinality="many"),
        QueryColumn(name="description", type="string"),
        QueryColumn(name="evidence", type="string", cardinality="many"),
        # Selected only: how a write is shaped, how rivals settle, who owns it.
        QueryColumn(name="role", type="enum", members=_ROLES),
        QueryColumn(name="roles", type="enum", members=_ROLES, cardinality="many"),
        QueryColumn(name="stale_after", type="string"),
        QueryColumn(name="selector", type="enum", members=("all", "only_contender")),
        QueryColumn(name="on_conflict", type="enum", members=("refuse", "unresolved")),
        QueryColumn(name="captured_required", type="boolean"),
        QueryColumn(name="kit", type="string"),
    ),
    "Procedure": (
        QueryColumn(name="name", type="string"),
        QueryColumn(
            name="runnable",
            type="enum",
            members=("direct", "line", "unsupported"),
        ),
    ),
}


#: The columns a definition row shows without ``select``.
_ARTIFACT_DEFAULT_COLUMNS: dict[str, int] = {"ClaimType": 7, "Procedure": 2}


def _claim_type_detail(claim_type: ClaimType, owners: Mapping[str, str]) -> dict[str, Any]:
    """A ClaimType row's selected-only cells, read off the parsed ClaimType and its kit."""

    contention = claim_type_contention(claim_type)
    freshness = claim_type.evidence_freshness
    cells: dict[str, Any] = {
        "role": implied_role(claim_type),
        "roles": [role for role in claim_type.permitted_roles if role != "environment_binding"],
        "stale_after": (
            None if freshness is None else render_duration(freshness.stale_after.microseconds)
        ),
        "selector": contention.selector,
        "on_conflict": contention.on_conflict,
        "captured_required": effective_evidence_requirement(claim_type) == "captured",
        "kit": owned_by(owners, "ClaimType", claim_type.predicate),
    }
    return {name: value for name, value in cells.items() if value is not None}


def _namespace(name: str) -> str:
    return name.rsplit(".", 1)[0] if "." in name else ""


def _artifact_facets(kind: str, row: dict[str, Any]) -> dict[str, list[object]]:
    name = str(row["predicate"] if kind == "ClaimType" else row["name"])
    facets: dict[str, list[object]] = {"name": [name], "namespace": [_namespace(name)]}
    if kind == "ClaimType":
        facets["subject_kind"] = list(row.get("subject_kinds", ()))
        for name in ("role", "selector", "on_conflict", "captured_required", "kit"):
            facets[name] = [row[name]] if name in row else []
    return facets


def _artifact_answer(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    vocabulary: QueryVocabulary,
    *,
    kind: str,
    definition: AcceptedQueryDefinition,
    evaluation_time: datetime,
    mode: QueryMode,
    request: QueryRequest | None,
    budgets: QueryBudgets | None = None,
) -> _Answer:
    result = evaluate_accepted_query(
        instance,
        definition,
        coordinate=coordinate,
        evaluation_time=evaluation_time,
        budgets=budgets,
    )
    _refuse_engine(result)
    capped, cap_notes = _capped(result)
    contracts = CaptureContractNames(instance, coordinate)
    runnable: dict[str, str] = {}
    owners: Mapping[str, str] = {}
    with instance.bind_accepted_projection(coordinate) as projection:
        if kind == "Procedure":
            runnable = {
                row.identity: row.runnable for row in projection.typed.procedure_inventory()
            }
        else:
            # The installed kits' receipts: one range read, each parsed once per process.
            owners = kit_owners(instance, projection.typed.connection)
    rows: list[dict[str, Any]] = []
    identities: list[str] = []
    for item in result.rows:
        assert item.artifact is not None
        source = item.artifact.definition
        if isinstance(source, ClaimType):
            info = vocabulary.predicates.get(source.predicate)
            if info is None:
                value_type, members = value_type_of(source)
                info = PredicateInfo(
                    predicate=source.predicate,
                    claim_type=source,
                    claim_type_digest=item.artifact.artifact_digest,
                    value_type=value_type,
                    members=members,
                    cardinality=source.cardinality,
                    subject_kinds=tuple(source.allowed_subject_kinds),
                    object_kinds=tuple(subject_value_kinds(source.value)),
                )
            rows.append({**claim_type_row(info, contracts), **_claim_type_detail(source, owners)})
        else:
            assert isinstance(source, ProcedureArtifact)
            rows.append(
                {
                    "name": source.identity.name,
                    "runnable": runnable.get(source.identity.qualified, "unsupported"),
                }
            )
        identities.append(item.artifact.identity)
    # A spec or named query answers the default columns; a compact one shapes its own.
    rows, identities, columns = _shape_artifact_rows(
        kind, rows, identities, request or QueryRequest(kind=kind)
    )
    return _Answer(
        mode=mode,
        kind=kind,
        spec_digest=definition.artifact_digest,
        columns=columns,
        candidates=rows,
        keys=[(identity,) for identity in identities],
        render=lambda page: [dict(row) for row in page],
        capped=capped,
        notes=cap_notes,
    )


def _shape_artifact_rows(
    kind: str,
    rows: list[dict[str, Any]],
    identities: list[str],
    request: QueryRequest,
) -> tuple[list[dict[str, Any]], list[str], tuple[QueryColumn, ...]]:
    fields = _ARTIFACT_FIELDS[kind]
    checks: list[tuple[str, QueryFilterOperator, object]] = []
    for index, item in enumerate(request.where):
        path = f"where[{index}]"
        if item.field not in fields:
            raise query_refusal(
                "cruxible.query.unknown_field",
                f"{kind} definitions have no field {item.field!r}",
                nearest=nearest(item.field, fields) or fields,
                repair=f"filter {kind} on {', '.join(fields)}",
                field_path=f"{path}.field",
            )
        if item.operator not in {"eq", "ne", "in", "contains"}:
            raise query_refusal(
                "cruxible.query.operator_not_applicable",
                f"{item.operator!r} does not apply to {kind} {item.field}",
                nearest=("contains", "eq", "in", "ne"),
                repair="use eq, ne, in or contains",
                field_path=path,
            )
        value = item.value
        if item.field in _ARTIFACT_BOOLEAN_FIELDS:
            if item.operator not in {"eq", "ne"}:
                raise query_refusal(
                    "cruxible.query.operator_not_applicable",
                    f"{item.operator!r} does not apply to {kind} {item.field}",
                    nearest=("eq", "ne"),
                    repair="use eq or ne",
                    field_path=path,
                )
            if isinstance(value, str) and value in {"true", "false"}:
                value = value == "true"
            if not isinstance(value, bool):
                raise query_refusal(
                    "cruxible.query.value_type_mismatch",
                    f"{kind} {item.field} values are true or false",
                    repair=f"pass {item.field}=true or {item.field}=false",
                    field_path=f"{path}.{item.operator}",
                )
            checks.append((item.field, item.operator, value))
            continue
        if item.operator == "in":
            if not all(isinstance(entry, str) for entry in cast(tuple[object, ...], value)):
                raise query_refusal(
                    "cruxible.query.value_type_mismatch",
                    f"{kind} {item.field} values are strings",
                    repair='pass strings, for example ["dev"]',
                    field_path=f"{path}.in",
                )
        elif not isinstance(value, str):
            raise query_refusal(
                "cruxible.query.value_type_mismatch",
                f"{kind} {item.field} values are strings",
                repair='pass a string, for example "dev"',
                field_path=f"{path}.{item.operator}",
            )
        checks.append((item.field, item.operator, value))
    needle = None if request.contains is None else request.contains.casefold()
    kept_rows: list[dict[str, Any]] = []
    kept_ids: list[str] = []
    for row, identity in zip(rows, identities, strict=True):
        facets = _artifact_facets(kind, row)
        matched = True
        for name, operator, value in checks:
            cell = facets.get(name, [])
            if operator == "eq":
                matched = value in cell
            elif operator == "ne":
                matched = value not in cell
            elif operator == "in":
                matched = any(entry in cell for entry in cast(tuple[object, ...], value))
            else:
                matched = any(str(value).casefold() in str(entry).casefold() for entry in cell)
            if not matched:
                break
        if matched and needle is not None:
            texts: list[str] = []
            for cell in row.values():
                texts.extend(str(entry) for entry in (cell if isinstance(cell, list) else [cell]))
            matched = any(needle in text.casefold() for text in texts)
        if matched:
            kept_rows.append(row)
            kept_ids.append(identity)
    columns = _ARTIFACT_COLUMNS[kind]
    names = [column.name for column in columns]
    aliases = _ARTIFACT_FIELD_COLUMNS.get(kind, {})
    for index, raw in enumerate(request.order_by):
        bare = raw.removeprefix("-").removeprefix("+")
        name = aliases.get(bare, bare)
        if name not in names:
            raise query_refusal(
                "cruxible.query.unknown_field",
                f"{kind} rows have no column {name!r}",
                nearest=nearest(name, names) or tuple(names),
                repair=f"order by one of {', '.join(names)}",
                field_path=f"order_by[{index}]",
            )
    for raw in reversed(request.order_by):
        name = raw.removeprefix("-").removeprefix("+")
        name = aliases.get(name, name)
        order = sorted(
            range(len(kept_rows)),
            key=lambda position: str(kept_rows[position].get(name, "")),
            reverse=raw.startswith("-"),
        )
        kept_rows = [kept_rows[position] for position in order]
        kept_ids = [kept_ids[position] for position in order]
    chosen: list[QueryColumn] = list(columns[: _ARTIFACT_DEFAULT_COLUMNS[kind]])
    if request.select:
        chosen = []
        for index, name in enumerate(request.select):
            name = aliases.get(name, name)
            match = next((column for column in columns if column.name == name), None)
            if match is None:
                raise query_refusal(
                    "cruxible.query.unknown_field",
                    f"{kind} rows have no column {name!r}",
                    nearest=nearest(name, names) or tuple(names),
                    repair=f"select from {', '.join(names)}",
                    field_path=f"select[{index}]",
                )
            if match not in chosen:
                chosen.append(match)
    key = "predicate" if kind == "ClaimType" else "name"
    # The key column always leads, so a selected row still says what it is.
    chosen = [
        *(column for column in columns if column.name == key and column not in chosen),
        *chosen,
    ]
    selected = {column.name for column in chosen}
    kept_rows = [
        {name: value for name, value in row.items() if name in selected} for row in kept_rows
    ]
    return kept_rows, kept_ids, tuple(chosen)


def _require_artifact_names(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    vocabulary: QueryVocabulary,
    request: QueryRequest,
) -> None:
    """A definition filter naming a namespace, name or kind that is not accepted refuses."""

    if request.kind == "ClaimType":
        names = set(vocabulary.predicates)
        known = {
            "name": names,
            "namespace": {_namespace(name) for name in names},
            "subject_kind": set(vocabulary.kinds),
        }
    else:
        with instance.bind_accepted_projection(coordinate) as projection:
            names = {
                row.identity.removeprefix("Procedure:")
                for row in projection.typed.procedure_inventory()
                if row.lifecycle == "live"
            }
        known = {"name": names, "namespace": {_namespace(name) for name in names}}
    for index, item in enumerate(request.where):
        if item.operator not in {"eq", "in"} or item.field not in known:
            continue
        values = cast(tuple[object, ...], item.value) if item.operator == "in" else (item.value,)
        for value in values:
            if isinstance(value, str) and value not in known[item.field]:
                raise query_refusal(
                    "cruxible.query.unknown_ref",
                    f"no accepted {request.kind} has {item.field} {value!r}",
                    nearest=nearest(value, known[item.field]),
                    repair=f"use an accepted {item.field}; query kind={request.kind} lists them",
                    field_path=f"where[{index}]",
                )


def _artifact_definition(
    vocabulary: QueryVocabulary, request: QueryRequest
) -> AcceptedQueryDefinition:
    kind = cast(Literal["ClaimType", "Procedure"], request.kind)
    selection: Literal["all", "namespaces", "name_prefixes"] = "all"
    namespaces: tuple[str, ...] = ()
    prefixes: tuple[str, ...] = ()
    for item in request.where:
        if item.field != "namespace" or item.operator not in {"eq", "in"}:
            continue
        raw = cast(tuple[object, ...], item.value) if item.operator == "in" else (item.value,)
        names = tuple(sorted({str(entry) for entry in raw}, key=lambda value: value.encode()))
        try:
            if kind == "ClaimType":
                QueryArtifactsEntry(artifact_kind=kind, selection="namespaces", namespaces=names)
                selection, namespaces = "namespaces", names
            else:
                candidate = tuple(sorted(f"{name}." for name in names))
                QueryArtifactsEntry(
                    artifact_kind=kind, selection="name_prefixes", name_prefixes=candidate
                )
                selection, prefixes = "name_prefixes", candidate
        except ValueError:
            known = {_namespace(name) for name in vocabulary.predicates}
            raise query_refusal(
                "cruxible.query.value_type_mismatch",
                f"{names!r} is not a {kind} namespace",
                nearest=nearest(names[0], known) if names else (),
                repair="pass a dotted lower-case namespace such as dev.roadmap_item",
                field_path="where",
            ) from None
        break
    budgets = QueryBudgets(max_results=ARTIFACT_QUERY_MAX_RESULTS, max_traversal_depth=0)
    query = QueryDefinitionSpec(
        artifact_format="cruxible-query-definition-v3",
        identity=ArtifactIdentity(kind="QueryDefinition", name=INLINE_DEFINITION_NAME),
        entry=QueryArtifactsEntry(
            artifact_kind=kind,
            selection=selection,
            namespaces=namespaces,
            name_prefixes=prefixes,
        ),
        result_binding="definition",
        result_shape="artifact_definition",
        result_cardinality="many",
        dedupe="artifact",
        evaluation_policy=QueryEvaluationPolicy(
            visible_verdicts=_ALL_VERDICTS,
            visible_currency=_ALL_CURRENCY,
            conflict_behavior="surface_conflicts",
        ),
        default_budgets=budgets,
        maximum_budgets=budgets,
    )
    return _accepted(query)


# -- spec and named queries -------------------------------------------------------


def _resolved_spec(vocabulary: QueryVocabulary, spec: QueryDefinitionSpec) -> QueryDefinition:
    if isinstance(spec.entry, QueryEntry):
        for index, kind in enumerate(spec.entry.subject_kinds):
            vocabulary.require_kind(kind, field_path=f"spec.entry.subject_kinds[{index}]")
    referenced = spec.referenced_predicates
    for predicate in referenced:
        if predicate not in vocabulary.predicates:
            raise query_refusal(
                "cruxible.query.unknown_field",
                f"the spec reads predicate {predicate!r}, which is not an accepted ClaimType",
                nearest=nearest(predicate, vocabulary.predicates),
                repair="use accepted predicates (query kind=ClaimType lists them)",
                field_path="spec",
            )
    return validate_query_definition(spec)


def _field_column(vocabulary: QueryVocabulary, name: str, ref: QueryValueRef) -> QueryColumn:
    if isinstance(ref, QueryClaimValueRef):
        info = vocabulary.predicates.get(ref.predicate)
        if info is not None:
            return QueryColumn(
                name=name,
                predicate=info.predicate,
                type=object_label(info),
                members=info.members or None,
                cardinality=info.cardinality,
            )
        return QueryColumn(name=name, predicate=ref.predicate, type="json")
    if isinstance(ref, QueryClaimFieldRef):
        # A Claim's role or verdict: a string from its closed value set, a list
        # of them for a many-valued predicate.
        info = vocabulary.predicates.get(ref.predicate)
        return QueryColumn(
            name=name,
            predicate=ref.predicate,
            type="string",
            members=ref.vocabulary,
            cardinality="one" if info is None else info.cardinality,
        )
    if isinstance(ref, QuerySubjectFieldRef):
        return QueryColumn(name=name, type="string")
    if isinstance(ref, QueryEvaluationTimeRef):
        return QueryColumn(name=name, type="timestamp")
    return QueryColumn(name=name, type="json")


def _engine_answer(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    vocabulary: QueryVocabulary,
    *,
    definition: AcceptedQueryDefinition,
    result: ClaimQueryResult,
    evaluation_time: datetime,
    mode: QueryMode,
) -> _Answer:
    """Shape a governed evaluation's rows as values and flags."""

    query = definition.query
    capped, cap_notes = _capped(result)
    projection = query.projection
    notes: tuple[str, ...] = ()
    renderer_columns: list[_Column] = []
    output: list[QueryColumn] = []
    if projection is not None:
        output = [
            _field_column(vocabulary, _out(item.name), item.value) for item in projection.fields
        ]
    elif (
        isinstance(query.entry, QueryEntry)
        and len(query.entry.subject_kinds) == 1
        and (query.result_binding == query.entry.binding)
    ):
        kind = query.entry.subject_kinds[0]
        shown, notes = _default_columns(vocabulary, kind)
        wanted = [
            _Wanted(
                owner=(info.predicate,),
                names=(name, info.predicate),
                item=_Field(name=name, binding=ROOT, info=info, label=info.predicate),
            )
            for info in shown
            for name in (vocabulary.field_name(info, (kind,)),)
        ]
        for item, key in zip(wanted, _column_keys(wanted), strict=True):
            assert isinstance(item.item, _Field)
            renderer_columns.append(_Column(name=key, binding=ROOT, field=item.item))
            output.append(_column(item.item, name=key))
    renderer = _RowRenderer(
        instance=instance,
        coordinate=coordinate,
        vocabulary=vocabulary,
        evaluation_time=evaluation_time,
        columns=renderer_columns,
    )
    # Fields whose values are Subject references, by their typed reference and
    # the predicate's declared object kind: only these read as kind/id. A
    # literal that happens to start with "Subject:" is shown exactly.
    subject_fields: set[str] = set()
    if projection is not None:
        for projected_field in projection.fields:
            ref = projected_field.value
            if not isinstance(ref, QueryClaimValueRef):
                continue
            info = vocabulary.predicates.get(ref.predicate)
            if info is not None and info.value_type == "subject":
                subject_fields.add(_out(projected_field.name))
    candidates = list(result.rows)
    keys = [
        (
            *(binding.subject_path or "" for binding in row.bindings),
            *(item.claim_path for item in row.path),
        )
        for row in candidates
    ]

    served: set[str] = set()

    def render(page: Sequence[Any]) -> list[dict[str, Any]]:
        rows = page
        bound = [{ROOT: _subject_path_of(row, query.result_binding)} for row in rows]
        extra: list[set[QueryFlag]] = []
        read_identities: set[str] = set()
        for row in rows:
            marks: set[QueryFlag] = set()
            for visibility in row.read_claims:
                marks.update(verdict_flags(visibility.verdict))
                read_identities.add(visibility.claim_path)
            if row.conflicts:
                marks.add("contested")
            extra.append(marks)
        # The Claims the engine read for these rows are the ones they serve.
        served.update(read_identities)
        by_path = _flags_for_paths(instance, coordinate, read_identities, evaluation_time)
        for row, marks in zip(rows, extra, strict=True):
            for item in row.read_claims:
                marks.update(by_path.get(item.claim_path, ()))
        for row, marks in zip(rows, extra, strict=True):
            if any(projected.state == "conflict" for projected in row.fields):
                marks.add("contested")
        rendered = renderer.render(bound, extra_flags=extra)
        # And the Claims behind every cell the renderer showed: a definition
        # without a projection renders its Subjects' value cells itself.
        served.update(renderer.served)
        for out, row in zip(rendered, rows, strict=True):
            flags = out.pop("flags")
            for projected in row.fields:
                key = _out(projected.name)
                value = projected.value if projected.state == "present" else None
                if key in subject_fields:
                    value = (
                        [_subject_value(item) for item in value]
                        if isinstance(value, list)
                        else _subject_value(value)
                    )
                out[key] = value
            out["flags"] = flags
        return rendered

    return _Answer(
        mode=mode,
        kind=(
            query.entry.subject_kinds[0]
            if isinstance(query.entry, QueryEntry) and len(query.entry.subject_kinds) == 1
            else None
        ),
        spec_digest=definition.artifact_digest,
        columns=tuple(output),
        candidates=candidates,
        keys=keys,
        render=render,
        capped=capped,
        notes=(*notes, *cap_notes),
        served=served,
    )


def _subject_value(value: object) -> object:
    """A projected Subject reference as compact mode shows it: kind/id.

    Only for values of a Subject-object predicate: the caller decides that from
    the projection's typed reference, never from the string's spelling.
    """

    if isinstance(value, str) and value.startswith("Subject:"):
        return value.removeprefix("Subject:")
    return value


def _subject_path_of(row: Any, binding: str) -> str | None:
    for item in row.bindings:
        if item.binding == binding:
            return cast(str | None, item.subject_path)
    return None


def _flags_for_paths(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    claim_paths: set[str],
    evaluation_time: datetime,
) -> dict[str, tuple[QueryFlag, ...]]:
    """The shared flags of the Claims a governed evaluation read, by Claim path.

    Flags are derived over every live contender of each slot those Claims sit
    in, so a slot's resolution status and its ``unsure`` holds are the whole
    slot's, exactly as ``next`` decides them.
    """

    if not claim_paths:
        return {}
    path_of: dict[str, str] = {}
    slots: set[tuple[str, str]] = set()
    ordered = sorted(claim_paths)
    with instance.bind_accepted_projection(coordinate) as projection:
        connection = projection.typed.connection
        for start in range(0, len(ordered), 400):
            chunk = ordered[start : start + 400]
            marks = ",".join("?" for _ in chunk)
            for identity, path, subject_path, predicate in connection.execute(
                "SELECT identity, path, subject_path, predicate FROM claims "
                f"WHERE path IN ({marks})",
                tuple(chunk),
            ):
                path_of[str(identity)] = str(path)
                slots.add((str(subject_path), str(predicate)))
        contenders = set(path_of)
        for subject_path, predicate in sorted(slots):
            contenders.update(
                str(row[0])
                for row in connection.execute(
                    LIVE_SUBJECT_PREDICATE_CLAIMS_SQL, (subject_path, predicate)
                )
            )
    flags = claim_flags(
        instance, coordinate, identities=contenders, evaluation_time=evaluation_time
    )
    return {path: flags.get(identity, ()) for identity, path in path_of.items()}


def _named_answer(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    vocabulary: QueryVocabulary,
    request: QueryRequest,
    evaluation_time: datetime,
) -> _Answer:
    from cruxible_core.service.discovery.query import service_run_playbill_query

    assert request.name is not None
    with instance.bind_accepted_projection(coordinate) as projection:
        names = tuple(
            row.identity.removeprefix("QueryDefinition:")
            for row in projection.typed.envelopes(kind="query-definition")
        )
    if request.name not in names:
        raise query_not_found(request.name, nearest=nearest(request.name, names))
    from cruxible_core.service.discovery.query_definitions import accepted_query_definition

    definition = accepted_query_definition(instance, name=request.name, coordinate=coordinate)
    artifacts = isinstance(definition.query.entry, QueryArtifactsEntry)
    # A caller's own budgets run as given, up to the definition's maximum (the
    # engine refuses past it). A full receipt is a replay, so it runs the
    # definition's declared budgets exactly: its result and
    # digest never depend on the compact surface's ceiling or the page size.
    # Otherwise the definition's budgets are held under that ceiling.
    if request.budgets is not None:
        budgets = request.budgets
    elif request.receipt == "full":
        budgets = definition.query.default_budgets
    else:
        budgets = _server_budgets(
            definition.query.default_budgets,
            ARTIFACT_QUERY_MAX_RESULTS if artifacts else COMPACT_QUERY_MAX_RESULTS,
        )
    run = service_run_playbill_query(
        instance,
        name=request.name,
        evaluation_time=evaluation_time,
        parameters=dict(request.params or {}),
        at=AcceptedCoordinate.from_internal(coordinate),
        budgets=budgets,
    )
    _refuse_engine(run.result, declared=tuple(item.name for item in definition.query.parameters))
    replay = (
        QueryReplay(
            definition_path=run.definition_path,
            result=run.result,
            execution=run.receipt,
        )
        if request.receipt == "full"
        else None
    )
    if isinstance(definition.query.entry, QueryArtifactsEntry):
        answer = _artifact_answer(
            instance,
            coordinate,
            vocabulary,
            kind=definition.query.entry.artifact_kind,
            definition=definition,
            evaluation_time=evaluation_time,
            mode="named",
            request=None,
            budgets=budgets,
        )
    else:
        answer = _engine_answer(
            instance,
            coordinate,
            vocabulary,
            definition=definition,
            result=run.result,
            evaluation_time=evaluation_time,
            mode="named",
        )
    answer.replay = replay
    return answer


def _spec_answer(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    vocabulary: QueryVocabulary,
    request: QueryRequest,
    evaluation_time: datetime,
) -> _Answer:
    assert request.spec is not None
    definition = _accepted(_resolved_spec(vocabulary, request.spec))
    # The server ceiling is an execution input, never part of the spec, so the
    # submitted spec keeps its digest while every budget is clipped.
    artifacts = isinstance(definition.query.entry, QueryArtifactsEntry)
    budgets = _server_budgets(
        definition.query.default_budgets,
        ARTIFACT_QUERY_MAX_RESULTS if artifacts else COMPACT_QUERY_MAX_RESULTS,
    )
    if isinstance(definition.query.entry, QueryArtifactsEntry):
        return _artifact_answer(
            instance,
            coordinate,
            vocabulary,
            kind=definition.query.entry.artifact_kind,
            definition=definition,
            evaluation_time=evaluation_time,
            mode="spec",
            request=None,
            budgets=budgets,
        )
    result = evaluate_accepted_query(
        instance,
        definition,
        coordinate=coordinate,
        evaluation_time=evaluation_time,
        budgets=budgets,
    )
    _refuse_engine(result, declared=tuple(item.name for item in definition.query.parameters))
    return _engine_answer(
        instance,
        coordinate,
        vocabulary,
        definition=definition,
        result=result,
        evaluation_time=evaluation_time,
        mode="spec",
    )


# -- the verb ---------------------------------------------------------------------


def _selection(request: QueryRequest, mode: QueryMode) -> dict[str, Any]:
    """The digest of everything that shapes the listing, so a cursor binds to it compactly."""

    body = request.model_dump(
        mode="json", exclude={"cursor", "limit", "at", "evaluation_time"}, by_alias=True
    )
    body["mode"] = mode
    return {"query": typed_digest(Sha256Value, "playbill-query-selection-v1", body).tagged}


# q2 counts the instant from 0001-01-01Z, so every representable instant is a
# nonnegative count; a q1 cursor (counted from 1970) no longer decodes.
_CURSOR_TAG = "q2"
_CURSOR_OID = 16
_CURSOR_DIGEST = 12
_EPOCH = datetime.min.replace(tzinfo=UTC)
_LAST_INSTANT = datetime.max.replace(tzinfo=UTC)
_MAX_MICROS = (_LAST_INSTANT - _EPOCH) // timedelta(microseconds=1)
_BASE36 = "0123456789abcdefghijklmnopqrstuvwxyz"
_CURSOR_TIME_DIGITS = 12  # base-36 digits of _MAX_MICROS
_CURSOR_OFFSET_DIGITS = 9


@dataclass(frozen=True)
class _QueryCursor:
    """What a short query cursor pins: the generation, the instant, the listing, the place."""

    git_oid: str
    evaluation_time: datetime
    selection: str
    snapshot: str
    offset: int


def _base36(value: int) -> str:
    if value < 0:
        raise ValueError("a cursor counts only nonnegative values")
    digits = ""
    while True:
        value, digit = divmod(value, 36)
        digits = _BASE36[digit] + digits
        if not value:
            return digits


def _digest_part(tagged: str) -> str:
    return tagged.partition(":")[2][:_CURSOR_DIGEST]


def _encode_cursor(
    *,
    served: AcceptedCoordinate,
    evaluation_time: datetime,
    selection: str,
    snapshot: str,
    offset: int,
) -> str:
    """A query cursor in about 60 characters.

    It names the accepted generation by a 16-hex git oid prefix, the
    evaluation instant in microseconds, 12-hex prefixes of the selection and
    listing digests, and the row offset. A listing that matches its snapshot
    prefix is the same listing, so the offset is the place to continue.
    """

    micros = (evaluation_time - _EPOCH) // timedelta(microseconds=1)
    return ".".join(
        (
            _CURSOR_TAG,
            served.git_oid[:_CURSOR_OID],
            _base36(micros),
            _digest_part(selection),
            _digest_part(snapshot),
            str(offset),
        )
    )


def _cursor_mismatch(detail: str) -> ListCursorMismatch:
    return ListCursorMismatch(
        f"{ListCursorMismatch.error_code}: {detail}; query again without a cursor"
    )


def _decode_cursor(cursor: str, *, selection: str) -> _QueryCursor:
    parts = cursor.split(".")
    if (
        len(parts) != 6
        or parts[0] != _CURSOR_TAG
        or len(parts[1]) != _CURSOR_OID
        or not all(char in "0123456789abcdef" for char in parts[1])
        or not 0 < len(parts[2]) <= _CURSOR_TIME_DIGITS
        or not all(char in _BASE36 for char in parts[2])
        or not all(len(part) == _CURSOR_DIGEST for part in parts[3:5])
        or not 0 < len(parts[5]) <= _CURSOR_OFFSET_DIGITS
        # str.isdigit admits non-ASCII digits (such as superscripts) int() refuses.
        or not all(char in "0123456789" for char in parts[5])
    ):
        raise _cursor_mismatch("the cursor is not a query cursor")
    micros = int(parts[2], 36)
    if micros > _MAX_MICROS:
        raise _cursor_mismatch("the cursor is not a query cursor")
    if parts[3] != _digest_part(selection):
        raise _cursor_mismatch("the cursor was minted for a different query")
    return _QueryCursor(
        git_oid=parts[1],
        evaluation_time=_EPOCH + timedelta(microseconds=micros),
        selection=parts[3],
        snapshot=parts[4],
        offset=int(parts[5]),
    )


@positioned_read
def _bare_kind_names_query(instance: PlaybillInstance, request: QueryRequest) -> bool:
    """Whether a compact query's kind, given alone, names an accepted QueryDefinition.

    Only a request that carries nothing but the kind (and paging or a
    coordinate) qualifies, and only when no Subject kind holds that name.
    Cost: one indexed envelope lookup; the vocabulary is read only on a match.
    """

    kind = request.kind
    if (
        kind is None
        or kind in ARTIFACT_KINDS
        or kind in LISTED_KINDS
        or request.contains is not None
        or request.where
        or request.select
        or request.follow
        or request.order_by
        or request.claims
        or request.status != _LIVE_ONLY
    ):
        return False
    from cruxible_core.runtime.direct_ledger import needs_historical_rebuild

    coordinate = resolve_read_coordinate(instance, request.at)
    if needs_historical_rebuild(instance, coordinate):
        if instance.blob_at(coordinate.git_oid, query_definition_path(kind)) is None:
            return False
        if instance._ledger.list_tree_with_sizes(
            coordinate.git_oid, paths=(f"subject-kinds/{kind}.json", f"subjects/{kind}")
        ):
            return False
        from cruxible_core.runtime.direct_ledger import (
            _BASE_VOCABULARY_PREFIXES,
            DirectLedgerReadScope,
            run_with_direct_ledger_fallback,
        )

        def _check_query_def() -> bool:
            with instance.bind_accepted_projection(coordinate) as projection:
                if projection.typed.envelope(f"QueryDefinition:{kind}") is None:
                    return False
            return kind not in load_query_vocabulary(instance, coordinate).kinds

        from cruxible_core.service.evidence.body_access import active_body_access

        matched, _notices = run_with_direct_ledger_fallback(
            instance,
            coordinate,
            scope_factory=lambda: DirectLedgerReadScope(
                tree_prefixes=(*_BASE_VOCABULARY_PREFIXES, "query-definitions"),
                include_citations=False,
                include_backlinks=False,
                exact_lookup=True,
                label="bare_kind_query_def_check",
            ),
            operation=_check_query_def,
            access=active_body_access(),
        )
        return matched
    with instance.bind_accepted_projection(coordinate) as projection:
        if projection.typed.envelope(f"QueryDefinition:{kind}") is None:
            return False
    return kind not in load_query_vocabulary(instance, coordinate).kinds


@projection_request
@positioned_read
def service_playbill_query(
    instance: PlaybillInstance,
    *,
    request: QueryRequest,
    served_claims: set[str] | None = None,
) -> QueryResultRecord:
    """Answer one ``query`` call: one page of values, flags and paging.

    Exact-content values read as their text, for every caller.
    ``served_claims`` receives the path of every Claim the page's rows served
    (whether or not the answer names Claims), for consumption receipts.
    """

    from cruxible_core.runtime.direct_ledger import (
        run_with_direct_ledger_fallback,
        scope_for_query,
    )

    mode = _mode(request)
    if mode == "inline" and _bare_kind_names_query(instance, request):
        # `query NAME` alone, where NAME is an accepted QueryDefinition and no
        # Subject kind: run it by name rather than refuse an unknown kind.
        request = request.model_copy(update={"kind": None, "name": request.kind})
        mode = "named"
    selection = _selection(request, mode)["query"]
    continuation = (
        None if request.cursor is None else _decode_cursor(request.cursor, selection=selection)
    )
    evaluation_time = request.evaluation_time
    at: AcceptedCoordinate | str | None = request.at
    if continuation is not None:
        pinned = AcceptedCoordinate.from_internal(
            resolve_read_coordinate(instance, continuation.git_oid)
        )
        if at is not None:
            requested = AcceptedCoordinate.from_internal(resolve_read_coordinate(instance, at))
            if requested != pinned:
                raise _cursor_mismatch("the cursor continues a different coordinate")
        at = pinned
        pinned_time = continuation.evaluation_time
        if evaluation_time is not None and evaluation_time != pinned_time:
            raise ListCursorStale(
                f"{ListCursorStale.error_code}: the cursor continues an answer "
                f"evaluated at {pinned_time.isoformat()}, not {evaluation_time.isoformat()}; "
                "omit evaluation_time to continue it, or query again without a cursor"
            )
        evaluation_time = pinned_time
    if evaluation_time is None:
        evaluation_time = utc_now()
    if evaluation_time.tzinfo is None or evaluation_time.utcoffset() is None:
        raise query_refusal(
            "cruxible.query.evaluation_time_invalid",
            "evaluation_time must carry a timezone",
            repair="pass an ISO-8601 instant such as 2026-09-28T12:00:00Z",
            field_path="evaluation_time",
        )
    if not _EPOCH <= evaluation_time <= _LAST_INSTANT:
        # A cursor counts the instant in UTC, so an offset instant must also
        # fall inside the UTC range a cursor can carry back.
        raise query_refusal(
            "cruxible.query.evaluation_time_invalid",
            "evaluation_time must lie in UTC between 0001-01-01T00:00:00Z and "
            "9999-12-31T23:59:59.999999Z",
            repair="pass an ISO-8601 instant such as 2026-09-28T12:00:00Z",
            field_path="evaluation_time",
        )
    coordinate = resolve_read_coordinate(instance, at)
    eval_time = evaluation_time

    def _run_query() -> QueryResultRecord:
        return _execute_playbill_query_at_coordinate(
            instance,
            coordinate=coordinate,
            mode=mode,
            request=request,
            selection=selection,
            continuation=continuation,
            evaluation_time=eval_time,
            served_claims=served_claims,
        )

    from cruxible_core.service.evidence.body_access import active_body_access

    result, notices = run_with_direct_ledger_fallback(
        instance,
        coordinate,
        scope_factory=lambda: scope_for_query(request),
        operation=_run_query,
        access=active_body_access(),
    )
    if notices:
        merged_notes = tuple(dict.fromkeys((*result.notes, *notices)))
        result = result.model_copy(update={"notes": merged_notes})
    return result


def _execute_playbill_query_at_coordinate(
    instance: PlaybillInstance,
    *,
    coordinate: AcceptedProjectionCoordinate,
    mode: QueryMode,
    request: QueryRequest,
    selection: str,
    continuation: _QueryCursor | None,
    evaluation_time: datetime,
    served_claims: set[str] | None,
) -> QueryResultRecord:
    vocabulary = load_query_vocabulary(instance, coordinate)
    if mode == "named":
        answer = _named_answer(instance, coordinate, vocabulary, request, evaluation_time)
    elif mode == "spec":
        answer = _spec_answer(instance, coordinate, vocabulary, request, evaluation_time)
    elif request.kind in ARTIFACT_KINDS:
        if request.follow:
            raise query_refusal(
                "cruxible.query.follow_not_relation",
                f"{request.kind} definitions have no relations to follow",
                repair="drop follow",
                field_path="follow",
            )
        _require_artifact_names(instance, coordinate, vocabulary, request)
        answer = _artifact_answer(
            instance,
            coordinate,
            vocabulary,
            kind=request.kind,
            definition=_artifact_definition(vocabulary, request),
            evaluation_time=evaluation_time,
            mode="inline",
            request=request,
        )
    elif request.kind in LISTED_KINDS:
        listed = listed_kind_answer(
            instance,
            coordinate,
            request,
            vocabulary=vocabulary,
            evaluation_time=evaluation_time,
        )
        answer = _Answer(
            mode="inline",
            kind=request.kind,
            spec_digest=listed.spec_digest,
            columns=listed.columns,
            candidates=listed.rows,
            keys=listed.keys,
            render=lambda page: [dict(row) for row in page],
            capped=listed.capped,
            notes=listed.notes,
        )
    elif request.kind is None:
        if request.where or request.select or request.follow or request.order_by:
            raise query_refusal(
                "cruxible.query.mode_invalid",
                "where, select, follow and order_by need a kind",
                repair="pass kind, or search values with contains alone",
            )
        answer = _contains_everywhere(instance, coordinate, vocabulary, request, evaluation_time)
    else:
        answer = _compact_subject_query(
            instance,
            coordinate,
            vocabulary,
            request,
            evaluation_time,
            continuation=continuation,
        )

    served = AcceptedCoordinate.from_internal(coordinate)
    snapshot = (
        answer.snapshot
        if answer.snapshot is not None
        else list_snapshot([list(key) for key in answer.keys])
    )
    pre_sliced = answer.total_candidates is not None
    total_candidates = (
        len(answer.candidates) if answer.total_candidates is None else answer.total_candidates
    )
    start = _validate_continuation(continuation, snapshot=snapshot, total=total_candidates)
    page = (
        tuple(answer.candidates)
        if pre_sliced
        else tuple(answer.candidates[start : start + request.limit])
    )
    truncated = start + len(page) < total_candidates
    # Every row is bounded by get's card rule: a string over 500 characters is
    # a TruncatedText preview and an object value a ShownObject. A row cell
    # names no whole read (no one Claim backs it); claims=True gives each
    # cell's Claims with theirs, already shown.
    rows: list[dict[str, Any]] = [
        {
            key: value if key in {"flags", "claims", "nones"} else summary_value(value)
            for key, value in row.items()
        }
        for row in answer.render(page)
    ]
    if served_claims is not None:
        served_claims.update(answer.served)
    next_cursor = None
    if truncated and page:
        next_cursor = _encode_cursor(
            served=served,
            evaluation_time=evaluation_time,
            selection=selection,
            snapshot=snapshot,
            offset=start + len(page),
        )
    result = QueryResultRecord(
        kind=answer.kind,
        columns=answer.columns,
        rows=tuple(rows),
        truncated=truncated or bool(answer.capped),
        next_cursor=next_cursor,
        remaining=total_candidates - start - len(page),
        capped=answer.capped,
        notes=answer.notes,
        receipt=QueryReceipt(
            mode=answer.mode,
            spec_digest=answer.spec_digest,
            coordinate=served,
            evaluation_time=evaluation_time,
            replay=answer.replay,
        ),
    )
    if not request.full_ids:
        from cruxible_core.service.claims.shorten_payloads import shorten_query_result

        result = shorten_query_result(result)
    return result


__all__ = [
    "COMPACT_QUERY_MAX_RESULTS",
    "DEFAULT_COLUMN_CAP",
    "service_playbill_query",
]
