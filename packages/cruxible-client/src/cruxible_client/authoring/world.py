"""Typed, attribute-addressed access to one accepted world.

Every authoring surface below `Cruxible` still speaks strings: a predicate is a
dotted name, a Subject is a `kind/id` shorthand, and a literal is whatever the
caller typed. That is exactly the ergonomics markdown already has, so the SDK
gave up its one structural advantage -- it knows the accepted ontology and can
hand it back as objects with fields. `cx.world()` reads the accepted ClaimType
vocabulary once and exposes it as a tree: kinds nest, Subjects answer by
attribute or index, predicates carry their own structure and their own
admissible values, and every ref it mints carries the coordinate it was read at.

The world is a READ, never an authority. It refuses once the connection's
orientation moves, under the same law as every other typed ref, because a name
that resolved at one coordinate may name something else at the next.

    w = cx.world()

    vulnerability = w.sec.vulnerability["cve-2026-69247"]
    vulnerability.severity                      # live Claims under that predicate
    w.sec.vuln.severity.cardinality             # the ClaimType's own structure

    click = w.sec.package.define("click", ecosystem="pypi")    # a new Subject, by its key
    w.write(
        click,
        vulnerability.edit().add(affects_package=click),       # the same change set names it
        because="The advisory names this package.",
    )
    click.address                               # the id core assigned, once accepted
"""

from __future__ import annotations

import keyword
import re
from collections import deque
from collections.abc import Generator, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, TypeAlias, TypeVar, cast, overload

from cruxible_client.authoring.sdk_types import (
    AbsentSubject,
    Cardinality,
    ClaimRef,
    ClaimRole,
    ClaimTypeRef,
    ClaimValueError,
    LiteralValue,
    ReferentSensitivity,
    SdkError,
    SubjectRef,
)
from cruxible_client.authoring.section_evidence import AuthoredSection
from cruxible_client.contracts.builtin_claim_types import DESCRIPTOR_KINDS
from cruxible_client.contracts.canonical import CanonicalValue, normalize_canonical
from cruxible_client.contracts.claim_type_structure import (
    ClaimTypeStructure,
    check_claim_type_structure,
)
from cruxible_client.contracts.claim_types import (
    ClaimTypeMemberDescription,
    EvidenceRequirement,
    RevisionEvidence,
)
from cruxible_client.contracts.projection import AcceptedCoordinate
from cruxible_client.contracts.records import RecordConstructor
from cruxible_client.contracts.shapes import (
    Contract,
    ContractRef,
    ContractResolver,
    FieldType,
    ListType,
    NestedType,
    SubjectType,
    claim_literal_problem,
    claim_value_kind,
    render_type,
    subject_value_kinds,
    value_members,
)
from cruxible_client.contracts.write import write_accept

if TYPE_CHECKING:  # pragma: no cover - typing only
    from cruxible_client.authoring.compact_query import CompactQuery
    from cruxible_client.authoring.sdk import ClaimView, Cruxible
    from cruxible_client.contracts.compact_query import QueryClaimValue
    from cruxible_client.contracts.orient import OrientSubjectKind
    from cruxible_client.contracts.subject_kinds import SubjectKeyValue
    from cruxible_client.contracts.write import (
        Change,
        CreateKey,
        CreateKeyPart,
        DocOp,
        Evidence,
        RetireChange,
        WriteAccept,
        WriteOutcome,
        WriteRetireReason,
        WriteRole,
    )

    #: What ``based_on=`` takes on a World write: Claim ids (``CLM-...``), the
    #: ``kind/id#field`` shorthand for a field's one Claim, ``ClaimRef``s, the
    #: ``ClaimView``s a Subject's field read answers, or ``draft.pin(field)``
    #: for the Claim a new Subject's draft writes in the same write.
    WorldBasedOn: TypeAlias = (
        "str | ClaimRef | ClaimView | WorldDraftPin"
        " | Sequence[str | ClaimRef | ClaimView | WorldDraftPin]"
    )
    WorldEvidence: TypeAlias = "Evidence | AuthoredSection | Sequence[Evidence | AuthoredSection]"

_SEGMENT_RE = re.compile(r"^[a-z][a-z0-9_]*$")

_T = TypeVar("_T")
#: One step of ``World.write``'s walk over drafts: it yields each step it needs
#: done first and is sent that step's result (driven by ``run`` in ``write``).
_Step: TypeAlias = Generator[Generator[Any, Any, Any], Any, _T]


def _world_based_on(claims: WorldBasedOn | None) -> tuple[str | WorldDraftPin, ...] | None:
    """``based_on`` as wire names, a draft's pin kept until ``World.write`` labels it.

    ``None`` keeps a revision's pins as they are.
    """

    from cruxible_client.authoring.sdk import ClaimView

    if claims is None:
        return None
    items: Sequence[object] = (
        (claims,) if isinstance(claims, str | ClaimRef | ClaimView | WorldDraftPin) else claims
    )
    if not isinstance(items, Sequence):
        raise TypeError(
            "based_on takes a Claim (CLM-..., kind/id#field, a ClaimRef, a ClaimView or "
            f"draft.pin(field)) or a list of them, not {type(claims).__name__}"
        )
    names: list[str | WorldDraftPin] = []
    for item in items:
        if isinstance(item, ClaimView):
            names.append(item.claim_id)
        elif isinstance(item, ClaimRef):
            names.append(item.address)
        elif isinstance(item, WorldDraftPin):
            names.append(item)
        elif isinstance(item, str):
            names.append(item.removeprefix("Claim:"))
        else:
            raise TypeError(
                "based_on names Claims as CLM-..., kind/id#field, a ClaimRef, a "
                f"ClaimView or draft.pin(field), not {type(item).__name__}"
            )
    return tuple(names)


def _write_value(value: object) -> Any:
    from cruxible_client.contracts.temporal import temporal_value_text

    if isinstance(value, SubjectRef):
        return value.address
    if isinstance(value, LiteralValue):
        return value.value
    if isinstance(value, list | tuple):
        return [_write_value(item) for item in value]
    # A date or datetime field holds its canonical text.
    temporal = temporal_value_text(value)
    return value if temporal is None else temporal


class WorldStructureError(SdkError):
    """The world cannot answer this name at the shape it was asked for."""

    code = "cruxible.sdk.world_structure_refused"


class WorldFieldValueRefused(WorldStructureError):
    """A field was given as something other than one ``field=value`` keyword.

    A list, tuple or set for one field, or a field passed positionally. Each
    keyword is one value: a many-valued field takes one more value per
    ``.add(field=value)``.
    """

    code = "cruxible.sdk.field_value_refused"


class WorldReservedKeyword(WorldStructureError):
    """A field shares its leaf with a write keyword (``role``, ``evidence``).

    The keyword means the write's Claim role or evidence, so the field is
    reached by its full predicate name (``**{"kind.role": ...}``) or renamed.
    """

    code = "cruxible.sdk.reserved_keyword"


#: Write keywords a field leaf may collide with, and what the keyword means instead.
_RESERVED_WRITE_KEYWORDS: dict[str, str] = {
    "role": "the Claim role (normative, observation or environment_binding)",
    "evidence": "the evidence the write cites (cx.section(...), cx.evidence(...))",
}

_COLLECTIONS = (list, tuple, set, frozenset)


def _refuse_positional_fields(method: str, positional: tuple[object, ...]) -> None:
    """A field is a keyword; say how to write the one given positionally."""

    if not positional:
        return
    if len(positional) == 2 and isinstance(positional[0], str) and positional[0].isidentifier():
        spelled = f".{method}({positional[0]}={positional[1]!r})"
    else:
        spelled = f".{method}(<field>=<value>)"
    raise WorldFieldValueRefused(
        f"{method}() takes each field as a keyword, not positionally: write {spelled}. "
        "A many-valued field's .add takes one value or a list of them: "
        ".add(<field>=[<a>, <b>])"
    )


def _check_collection_literal(field_name: str, value: object) -> None:
    """Refuse unordered sets anywhere in a list-typed field's value."""

    if isinstance(value, (set, frozenset)):
        raise WorldFieldValueRefused(
            f"{field_name} was given a {type(value).__name__}; a set has no order, so pass "
            "a list or a tuple"
        )
    if isinstance(value, (list, tuple)):
        for item in value:
            _check_collection_literal(field_name, item)


def _refuse_collection_value(field_name: str, value: object, *, many: bool) -> None:
    """One keyword is one value; a list is not a value of a scalar field.

    ``define()`` and ``add()`` on a many-valued field expand a list or a tuple
    (``_many_values``), and a single-valued ``list<T>`` field takes a list or
    tuple as its one value; everywhere else a collection refuses here.
    """

    if not isinstance(value, _COLLECTIONS):
        return
    if many and isinstance(value, (set, frozenset)):
        repair = (
            "a set has no order, so pass a list or a tuple: define() and add() add "
            "each item, in order"
        )
    elif many:
        repair = (
            f"it is many-valued, so add the values with .add({field_name}=[a, b]) "
            f"or define(..., {field_name}=[a, b]): each item is one added value"
        )
    else:
        repair = "it holds one value; pass that value"
    raise WorldFieldValueRefused(
        f"{field_name} was given a {type(value).__name__}; each field keyword takes one "
        f"value, and {repair}"
    )


def _many_values(
    field_name: str, value: object, *, value_type: FieldType | None = None
) -> tuple[object, ...]:
    """The values one keyword adds to a many-valued field, in the order given.

    A list or a tuple is one value per item; a string (or bytes) is one value,
    never its characters. A set refuses: its order would decide the changes'.
    An empty list adds nothing, so it refuses rather than write nothing.
    """

    if isinstance(value_type, ListType):
        _check_collection_literal(field_name, value)
        if isinstance(value, (list, tuple)):
            if (
                value
                and not isinstance(value_type.item, ListType)
                and all(isinstance(item, (list, tuple)) for item in value)
            ):
                return tuple(value)
            return (value,)
        return (value,)
    if isinstance(value, (list, tuple)):
        if not value:
            raise WorldFieldValueRefused(
                f"{field_name} was given an empty {type(value).__name__}; pass at least one "
                "value, or leave the keyword out"
            )
        for item in value:
            _refuse_collection_value(field_name, item, many=False)
        return tuple(value)
    _refuse_collection_value(field_name, value, many=True)
    return (value,)


class Names(tuple[str, ...]):
    """A byte-sorted tuple of names that also answers when called.

    ``w.kinds`` and ``w.kinds()`` are the same tuple, so neither spelling is a
    wrong guess. Next: ``w.kind(name)`` or ``w.claim_type(name)`` for one of
    them, or ``w.describe()`` for the whole vocabulary.
    """

    __slots__ = ()

    def __call__(self) -> tuple[str, ...]:
        """Return the names themselves. Next: ``w.kind(name)`` for one of them."""

        return tuple(self)


def _is_identifier(value: str) -> bool:
    """Return whether this ID can be spelled as a Python attribute."""

    return value.isidentifier() and not keyword.iskeyword(value)


# One law for every collision in this module: the fixed surface wins on
# attribute access, and index access reaches the discovered name. `w.sec.package`
# is the accepted structure even when a Subject is called `package`;
# `subject.claims` is every Claim even when a predicate leaf is called `claims`;
# `severity.cardinality` is the ClaimType's structure even when an enum member
# is called `cardinality`. Each of those names stays reachable -- by index, or
# by the ClaimType's call form -- and `__dir__` and the generated stub advertise
# only what attribute access really answers.
CLAIM_TYPE_MEMBERS = frozenset(
    {
        "address",
        "allowed_subject_kinds",
        "as_kind",
        "cardinality",
        "coordinate",
        "default_role",
        "description",
        "evidence_requirement",
        "kind",
        "member_descriptions",
        "members",
        "permitted_roles",
        "predicate",
        "referent_sensitivity",
        "revision_evidence",
        "value",
        "value_type",
    }
)

SUBJECT_MEMBERS = frozenset(
    {
        "add",
        "address",
        "claims",
        "coordinate",
        "edit",
        "explain",
        "kind",
        "retire",
        "set",
        "subject_id",
        "subject_kind",
    }
)


# ---------------------------------------------------------------------------
# Literal schema admission
# ---------------------------------------------------------------------------

_TYPE_CHECKS: Mapping[str, tuple[type, ...]] = {
    "array": (list, tuple),
    "boolean": (bool,),
    "integer": (int,),
    "null": (type(None),),
    # Claim values are canonical JSON, which holds no fractions: a number is an integer.
    "number": (int,),
    "object": (dict,),
    "string": (str,),
}


def _refuse(predicate: str, reason: str) -> ClaimValueError:
    return ClaimValueError(predicate=predicate, reason=reason)


def admit_literal(
    value: object, *, predicate: str, field_type: FieldType, resolve: ContractResolver | None = None
) -> CanonicalValue:
    canonical = normalize_canonical(value)
    problem = claim_literal_problem(canonical, field_type, resolve=resolve)
    if problem is not None:
        raise _refuse(predicate, f"value fails {render_type(field_type)}: {problem}")
    return canonical


# ---------------------------------------------------------------------------
# The world tree
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Node:
    """One dotted name in the world, which may be a kind, a predicate, or both."""

    path: str
    children: dict[str, _Node] = field(default_factory=dict)
    subject_kind: bool = False
    structure: ClaimTypeStructure | None = None
    meaning: _Meaning | None = None
    #: The kind's live SubjectKind: how a new Subject of it is named. None for a
    #: kind no SubjectKind declares, which no World can create Subjects of.
    identity: _Identity | None = None


@dataclass(frozen=True)
class _Identity:
    """One kind's SubjectKind identity rule: its key ClaimTypes in key order, or minted."""

    rule: Literal["keys", "minted"]
    keys: tuple[str, ...] = ()
    unique: bool = True
    #: What one Subject of the kind is, as authored on its SubjectKind.
    description: str | None = None

    def key_words(self) -> dict[str, str]:
        """Each key part's ``define()`` keyword (its leaf, keyword-escaped) -> its predicate."""

        from cruxible_client.authoring.compact_query import keyword_name

        words: dict[str, str] = {}
        for predicate in self.keys:
            spelled = keyword_name(predicate.rsplit(".", 1)[-1])
            if spelled is not None:
                words[spelled] = predicate
        return words


@dataclass(frozen=True)
class _Meaning:
    """What a predicate means and how its Claims are backed."""

    description: str | None = None
    member_descriptions: tuple[ClaimTypeMemberDescription, ...] = ()
    default_role: ClaimRole | None = None
    evidence_requirement: EvidenceRequirement = "self"
    revision_evidence: RevisionEvidence = "accumulate"


@dataclass(frozen=True, repr=False)
class WorldClaimType(ClaimTypeRef):
    """One accepted predicate, carrying its structure and its admissible values.

    Passing this where a predicate is wanted works exactly as a `ClaimTypeRef`
    does, because it is one. What it adds is the read every caller otherwise
    makes by hand: what the ClaimType admits as an object, at what cardinality,
    for which roles, and -- for a literal schema with an enum -- each member as
    a typed value that can only state a Claim under this predicate.
    """

    value_type: FieldType
    cardinality: Cardinality
    allowed_subject_kinds: tuple[str, ...]
    permitted_roles: tuple[ClaimRole, ...]
    referent_sensitivity: ReferentSensitivity
    #: What the predicate means, and what each enum member means.
    description: str | None
    member_descriptions: tuple[ClaimTypeMemberDescription, ...]
    #: The role a write takes when it names none.
    default_role: ClaimRole | None
    #: What backs a Claim: ``none``, ``self`` or ``captured``.
    evidence_requirement: EvidenceRequirement
    #: What a statement-changing revision keeps: ``replace`` or ``accumulate``.
    revision_evidence: RevisionEvidence
    _world: World = field(repr=False, compare=False)
    _node: _Node = field(repr=False, compare=False)

    @property
    def predicate(self) -> str:
        """The full dotted predicate. Next: ``cx.query(kind, select=[leaf])`` for its values."""

        return self.address

    @property
    def members(self) -> tuple[str, ...]:
        """Return the enum members this predicate's literal schema names.

        Next: ``claim_type.<member>`` or ``claim_type("<member>")`` for a typed value.
        """

        return value_members(self.value_type)

    @property
    def as_kind(self) -> KindNamespace:
        """Reach the Subject kind this dotted name also names.

        A ClaimType wins attribute access over a Subject kind of the same dotted
        name, which would otherwise leave `define()` and `subject_ids`
        unreachable. This is that escape.

        Next: ``claim_type.as_kind["<id>"]``.
        """

        self._world._assert_current()
        if not self._node.subject_kind:
            raise WorldStructureError(
                f"{self.address!r} is an accepted predicate but not an accepted "
                "Subject kind, so it names no Subjects"
            )
        return KindNamespace(self._world, self._node)

    def __call__(self, value: object) -> LiteralValue:
        """Mint one literal object for this predicate, admitted before the wire."""

        self._world._assert_current()
        if isinstance(self.value_type, SubjectType):
            raise WorldStructureError(
                f"ClaimType {self.address!r} takes a {claim_value_kind(self.value_type)} object, "
                "so it has no literal values to construct"
            )
        return LiteralValue(
            predicate=self.address,
            value=admit_literal(
                value,
                predicate=self.address,
                field_type=self.value_type,
                resolve=self._resolve_contract,
            ),
            coordinate=self.coordinate,
        )

    def value(self, **fields: object) -> LiteralValue:
        """Construct a structured literal using this accepted ClaimType's fields.

        Next: pass it as ``value=`` to a write.
        """
        if not isinstance(self.value_type, NestedType):
            raise WorldStructureError(f"{self.address!r} names no nested Contract")
        contract = self._resolve_contract(self.value_type.contract)
        if contract is None:
            raise WorldStructureError(f"{self.value_type.contract.spelling} is unavailable")
        return self(RecordConstructor(contract, _resolve=self._resolve_contract)(**fields))

    def _resolve_contract(self, ref: ContractRef) -> Contract | None:
        result = self._world._playbill._get(ref.identity.qualified, "proof", None, self.coordinate)
        if result.proof is None:
            return None
        return Contract.model_validate(result.proof["envelope"])

    def __getitem__(self, subject_id: str | SubjectRef | WorldSubjectEdit) -> WorldSubject:
        """Read a Subject when this dotted name is also an accepted kind."""

        return KindNamespace(self._world, self._node)[subject_id]

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        child = self._node.children.get(name)
        if child is not None:
            return self._world._materialize(child)
        members = self.members
        if name in members:
            return self(name)
        if self._node.subject_kind:
            raise AttributeError(
                f"{self.address!r} is an accepted predicate and an accepted Subject "
                f"kind, and the predicate wins attribute access, so it has no {name!r}; "
                f"reach the kind with {self.address.rsplit('.', 1)[-1]}.as_kind and a "
                f"Subject with {self.address.rsplit('.', 1)[-1]}[{name!r}]"
            )
        if members:
            spelled = ", ".join(sorted(members))
            raise AttributeError(
                f"{self.address!r} names no enum member {name!r}; its literal schema "
                f"admits: {spelled}"
            )
        raise AttributeError(
            f"{self.address!r} declares no enum in its literal schema, so it has no "
            f"member {name!r}; construct a value with {self.address.rsplit('.', 1)[-1]}(...)"
        )

    def __dir__(self) -> list[str]:
        # A member named like one of this class's own fields is shadowed by the
        # field. Advertising it would promise an attribute read that answers the
        # structure instead; the call form `severity('cardinality')` mints it.
        reachable = (member for member in self.members if member not in CLAIM_TYPE_MEMBERS)
        return sorted({*super().__dir__(), *self._node.children, *reachable})


@dataclass(frozen=True, repr=False, eq=False)
class WorldSubject(SubjectRef):
    """One accepted Subject, readable through the verbs that already serve it.

    A predicate's last segment answers as an attribute -- `vulnerability.severity`
    is the live Claims under `sec.vuln.severity`. A leaf that collides with one
    of this class's own names (`claims`, `explain`, `address`, `coordinate`,
    `kind`, `subject_kind`, `subject_id`) is shadowed by the member, so it is
    reachable only by index: `vulnerability["sec.vuln.claims"]`, which also takes
    a bare leaf and a `ClaimTypeRef`. `__dir__` advertises only the leaves
    attribute access really answers.
    """

    _world: World = field(repr=False)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, WorldSubject):
            return (
                self.address == other.address
                and self.coordinate == other.coordinate
                and self._world._instance_identity() == other._world._instance_identity()
            )
        if type(other) is SubjectRef:
            return self.address == other.address and self.coordinate == other.coordinate
        return False

    def __hash__(self) -> int:
        return hash((self.address, self.coordinate))

    @property
    def subject_kind(self) -> str:
        """The Subject's kind. Next: ``w.kind(subject.subject_kind)``."""

        return self.address.split("/", 1)[0]

    @property
    def subject_id(self) -> str:
        """The Subject's ID. Next: ``cx.get(subject)`` for its fields and flags."""

        return self.address.split("/", 1)[1]

    @property
    def claims(self) -> tuple[ClaimView, ...]:
        """Every live Claim this Subject is the subject of.

        Next: ``cx.get(view.claim_id, detail="evidence")`` for what backs one.
        """

        return self._world._claims_about(self.address)

    def explain(self) -> object:
        """Read this Subject's governance and provenance context.

        Next: Cruxible.orient() to map state, Cruxible.query() for rows, or Cruxible.get().
        """

        self._world._assert_current()
        return self._world._playbill._get(self.address, "why", None, self.coordinate).why

    def set(
        self,
        /,
        *positional: object,
        because: str,
        evidence: WorldEvidence | None = None,
        role: WriteRole | None = None,
        contend: bool = False,
        based_on: WorldBasedOn | None = None,
        dry_run: bool = False,
        accept: WriteAccept = "if_allowed",
        **fields: object,
    ) -> WriteOutcome:
        """Set single-value fields of this Subject, by leaf: ``set(status="done", because=...)``.

        ``evidence=cx.section(file, path, text=...)`` carries prose and its citation.
        ``based_on=`` names the Claims each value was judged from (``CLM-...``,
        ``kind/id#field`` for that field's one live Claim, or the ``ClaimView``s
        a field read answers); the write pins them.
        Every field set here is one change of one change set. The names are
        checked against this World before the wire; a leaf that is a Python
        keyword takes one trailing underscore (``class_``). A value may be a new
        Subject's draft (``w.<kind>.define(...)``), created in the same change
        set. References from this World stay valid after it: the next write is
        checked from this World's coordinate plus its own writes, so only a slot
        someone else moved refuses.

        Next: ``outcome.next`` for what is still needed; ``cx.get(subject)`` reads it back.
        """

        _refuse_positional_fields("set", positional)

        edit = self.edit().set(
            evidence=evidence, role=role, contend=contend, based_on=based_on, **fields
        )
        return edit.write(because=because, dry_run=dry_run, accept=accept)

    def add(
        self,
        /,
        *positional: object,
        because: str,
        evidence: WorldEvidence | None = None,
        role: WriteRole | None = None,
        expect_absent: bool = False,
        based_on: WorldBasedOn | None = None,
        dry_run: bool = False,
        accept: WriteAccept = "if_allowed",
        **fields: object,
    ) -> WriteOutcome:
        """Add one more value to many-valued fields of this Subject, by leaf.

        A value already there is answered as done; ``expect_absent=True`` refuses
        it instead (``cruxible.write.value_already_present``).

        Next: ``outcome.next`` for what is still needed.
        """

        _refuse_positional_fields("add", positional)

        edit = self.edit().add(
            evidence=evidence,
            role=role,
            expect_absent=expect_absent,
            based_on=based_on,
            **fields,
        )
        return edit.write(because=because, dry_run=dry_run, accept=accept)

    def retire(
        self,
        field: str | ClaimTypeRef,
        /,
        *,
        because: str,
        reason: WriteRetireReason = "was-rescinded",
        dry_run: bool = False,
        accept: WriteAccept = "if_allowed",
    ) -> WriteOutcome:
        """Retire the one live value of a field of this Subject.

        Next: ``outcome.next``; ``cx.get(subject)`` shows the field without it.
        """

        edit = self.edit().retire(field, reason=reason)
        return edit.write(because=because, dry_run=dry_run, accept=accept)

    def edit(
        self,
        /,
        *positional: object,
        evidence: WorldEvidence | None = None,
        role: WriteRole | None = None,
        contend: bool = False,
        based_on: WorldBasedOn | None = None,
        **fields: object,
    ) -> WorldSubjectEdit:
        """Start changes to this Subject that are written later, in one change set.

        ``edit().set(...)``, ``.add(...)`` and ``.retire(...)`` take exactly what
        ``set``, ``add`` and ``retire`` take, but return the edit instead of
        writing, so it can be sent beside new Subjects' drafts. Fields given
        here are set at once: ``edit(status="done")`` is ``edit().set(status="done")``
        (with ``evidence=``, ``role=``, ``contend=`` and ``based_on=`` as ``set``
        takes them),
        and the edit still chains ``.add(...)`` and ``.retire(...)``.

        Next: ``w.write(edit, *drafts, because=...)`` or ``edit.write(because=...)``.
        """

        _refuse_positional_fields("edit", positional)
        edit = WorldSubjectEdit(address=self.address, _world=self._world)
        if not fields:
            if evidence is not None or role is not None or contend or based_on is not None:
                raise TypeError(
                    "edit() takes evidence=, role=, contend= and based_on= only beside the "
                    "fields they set: edit(<field>=<value>, evidence=...)"
                )
            return edit
        return edit.set(evidence=evidence, role=role, contend=contend, based_on=based_on, **fields)

    def __getitem__(self, predicate: str | ClaimTypeRef) -> tuple[ClaimView, ...]:
        """Read the live Claims under one predicate, named in full or by leaf."""

        name = predicate.address if isinstance(predicate, ClaimTypeRef) else predicate
        kind = self.address.split("/", 1)[0]
        resolved = (
            self._world.claim_type(name)
            if "." in name and self._world._node_at(name) is not None
            else self._world._predicate_for(kind, name)
        )
        return self._world._claims_about(self.address, predicate=resolved.address)

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        if name in SUBJECT_MEMBERS:
            # Reaching here for one of this class's OWN names means the member
            # ran and raised: Python routes an AttributeError escaping a
            # property or a method back into __getattr__, which would then
            # report a real fault -- a mis-built contract object deep inside a
            # Claim read -- as "no accepted predicate 'claims' is admitted for
            # this Subject kind". A naming mistake and a broken read would look
            # identical, and only one of them is the caller's to fix.
            raise AttributeError(
                f"reading {name!r} on Subject {self.address!r} failed inside the member "
                f"itself; {name!r} is one of this Subject's own names, not a predicate"
            )
        predicate = self._world._predicate_for(self.address.split("/", 1)[0], name)
        return self._world._claims_about(self.address, predicate=predicate.address)

    def __dir__(self) -> list[str]:
        leaves = self._world._predicate_leaves(self.address.split("/", 1)[0])
        return sorted({*super().__dir__(), *leaves})


@dataclass(frozen=True, eq=False)
class _FieldChange:
    """One field change a draft or an edit carries until ``World.write`` sends it.

    Compared by identity: a change is sent once however many times one write
    reaches the draft or edit that carries it.
    """

    op: Literal["set", "add"]
    field: str
    value: object
    evidence: WorldEvidence | None = None
    role: WriteRole | None = None
    contend: bool = False
    expect_absent: bool = False
    based_on: tuple[str | WorldDraftPin, ...] | None = None


class _Landing:
    """Where one new Subject landed, once a write of its draft was accepted.

    ``accepted`` holds the changes an accepted write already sent, by identity,
    so a landed draft reused later sends only what it gained since.
    """

    __slots__ = ("accepted", "ref")

    def __init__(self) -> None:
        self.ref: str | None = None
        self.accepted: dict[int, _FieldChange] = {}


class WorldWritable:
    """What ``World.write`` sends: a new Subject's draft, an edit, or a drafted note."""

    __slots__ = ()


@dataclass(frozen=True, repr=False, eq=False)
class WorldNewSubject(WorldWritable):
    """A new Subject of one kind, drafted by ``w.<kind>.define(...)``; nothing is sent yet.

    ``.set``/``.add`` record their changes on this draft and return it, so both
    ``draft.set(...)`` as a statement and ``draft = draft.set(...)`` keep every
    change, and calls chain. Pass it as a Subject value anywhere in the same ``w.write`` (or to
    ``edit().set``): it is sent as a reference to its own ``create``, so the
    order of drafts never matters. ``w.write`` (or ``draft.write``) creates it,
    or lands on the one live Subject its key already names. Once accepted,
    ``address`` is the id core assigned, and the draft
    passed to a later write is a reference to that Subject: its key, fields and
    sections are not sent again, only changes added after the acceptance. Reads
    at this World's coordinate still do not see it: ``cx.world()`` again for those.
    """

    subject_kind: str
    _world: World = field(repr=False)
    _key: SubjectKeyValue | tuple[CreateKeyPart, ...] | None = None
    _key_drafts: tuple[tuple[str, SubjectKeyValue | WorldNewSubject | WorldSubjectEdit], ...] = ()
    _create_new: bool = False
    _expect_new: bool = False
    #: What the key Claims cite and their role, from ``define(evidence=, role=)``.
    _evidence: WorldEvidence | None = None
    _role: WriteRole | None = None
    _changes: tuple[_FieldChange, ...] = ()
    _landing: _Landing = field(default_factory=_Landing, repr=False)

    @property
    def address(self) -> str | None:
        """The Subject's ``kind/id`` once a write of it was accepted, else None.

        Next: ``cx.get(draft.address)`` reads it back.
        """

        return self._landing.ref

    def set(
        self,
        /,
        *positional: object,
        evidence: WorldEvidence | None = None,
        role: WriteRole | None = None,
        based_on: WorldBasedOn | None = None,
        **fields: object,
    ) -> WorldNewSubject:
        """Set fields on this draft and return it; evidence may carry ``cx.section(...)`` prose.

        The change is recorded on this draft, so ``draft.set(...)`` needs no
        reassignment; the draft is returned so calls chain. ``based_on=`` names
        the Claims the values were judged from, as ``WorldSubject.set`` takes
        it, or ``other.pin(field)`` for a Claim another draft of the same write
        makes.

        Next: ``.write(because=...)`` authors the section and creates this Subject.
        """

        _refuse_positional_fields("set", positional)

        changes = self._world._field_changes(
            self.subject_kind, "set", fields, evidence=evidence, role=role, based_on=based_on
        )
        self._extend(changes)
        return self

    def add(
        self,
        /,
        *positional: object,
        evidence: WorldEvidence | None = None,
        role: WriteRole | None = None,
        based_on: WorldBasedOn | None = None,
        **fields: object,
    ) -> WorldNewSubject:
        """Add one more value to many-valued fields of this draft, and return it.

        Recorded on this draft, as ``set`` records. Next: ``.write(because=...)``.
        """

        _refuse_positional_fields("add", positional)

        changes = self._world._field_changes(
            self.subject_kind, "add", fields, evidence=evidence, role=role, based_on=based_on
        )
        self._extend(changes)
        return self

    def pin(self, field: str | ClaimTypeRef, /) -> WorldDraftPin:
        """The Claim this draft writes in ``field``, for ``based_on=`` in the same write.

        A new Subject has no id until its write is accepted, so another change
        of the same ``w.write`` names the value this draft sets as
        ``based_on=draft.pin("field")``: the write pins the Claim it makes
        there (its ``CLM-...`` id, minted in that write). The field is checked
        against this World now; the draft must set it in that write, be created
        by it (a key field: its key Claim), or land on a Subject whose field
        holds one live value. A draft named only by a pin is created too. Once
        accepted, a pin names ``address#field``.

        Next: ``other.set(..., based_on=draft.pin("field"))``, then ``w.write(draft, other, ...)``.
        """

        name = field.address if isinstance(field, ClaimTypeRef) else field
        return WorldDraftPin(draft=self, field=self._world._write_field(self.subject_kind, name))

    def _extend(self, changes: tuple[_FieldChange, ...]) -> None:
        # The dataclass is frozen against field reassignment by callers; the
        # change list is the one member a draft grows, in place.
        object.__setattr__(self, "_changes", self._changes + changes)

    def write(
        self, *, because: str, dry_run: bool = False, accept: WriteAccept = "if_allowed"
    ) -> WriteOutcome:
        """Send this draft alone, as one change set: ``w.write(draft, because=...)``.

        Next: ``draft.address`` once accepted; ``outcome.next`` otherwise.
        """

        return self._world.write(self, because=because, dry_run=dry_run, accept=accept)

    def __repr__(self) -> str:
        landed = "" if self._landing.ref is None else f" -> {self._landing.ref}"
        return f"<WorldNewSubject {self.subject_kind} key={self._key!r}{landed}>"


@dataclass(frozen=True, eq=False)
class WorldDraftPin:
    """The Claim a new Subject's draft writes in one field: ``draft.pin(field)``.

    Passed to ``based_on=`` of another change of the same ``w.write``, it is
    sent as ``label#field`` (the draft's create label), which the write
    resolves to the Claim it makes there; once the draft was accepted, as
    ``kind/id#field``.
    """

    draft: WorldNewSubject
    #: The field's predicate, checked against the draft's World.
    field: str

    def __repr__(self) -> str:
        return f"<WorldDraftPin {self.draft!r}#{self.field}>"


@dataclass(frozen=True, repr=False, eq=False)
class WorldSubjectEdit(WorldWritable):
    """Changes to one accepted Subject, started by ``subject.edit()``; nothing is sent yet.

    ``.set``, ``.add`` and ``.retire`` record their change on this edit and
    return it, so a statement call and a reassignment both keep every change,
    and calls chain. ``w.write(edit, ...)`` sends it beside new Subjects' drafts.
    """

    address: str
    _world: World = field(repr=False)
    _changes: tuple[_FieldChange | RetireChange, ...] = ()
    _accepted: dict[int, _FieldChange | RetireChange] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        from cruxible_client.contracts.write import subject_reference

        canonical = subject_reference(self.address)
        if isinstance(canonical, str) and canonical != self.address:
            object.__setattr__(self, "address", canonical)

    @property
    def coordinate(self) -> AcceptedCoordinate:
        """The accepted coordinate this edit's World was read at."""

        return self._world.coordinate

    @property
    def subject_kind(self) -> str:
        """The edited Subject's kind."""

        return self.address.split("/", 1)[0]

    @property
    def subject_id(self) -> str:
        """The edited Subject's ID."""

        return self.address.split("/", 1)[1]

    def set(
        self,
        /,
        *positional: object,
        evidence: WorldEvidence | None = None,
        role: WriteRole | None = None,
        contend: bool = False,
        based_on: WorldBasedOn | None = None,
        **fields: object,
    ) -> WorldSubjectEdit:
        """Set fields on this edit and return it; evidence may carry ``cx.section(...)`` prose.

        Recorded on this edit, so ``edit.set(...)`` needs no reassignment.
        ``based_on=`` as ``WorldSubject.set`` takes it.

        Next: ``.write(because=...)``, then inspect ``outcome.docs`` for file conflicts.
        """

        _refuse_positional_fields("set", positional)

        kind = self.address.split("/", 1)[0]
        changes = self._world._field_changes(
            kind,
            "set",
            fields,
            evidence=evidence,
            role=role,
            contend=contend,
            based_on=based_on,
        )
        self._extend(changes)
        return self

    def add(
        self,
        /,
        *positional: object,
        evidence: WorldEvidence | None = None,
        role: WriteRole | None = None,
        expect_absent: bool = False,
        based_on: WorldBasedOn | None = None,
        **fields: object,
    ) -> WorldSubjectEdit:
        """Add one more value to many-valued fields on this edit, as ``WorldSubject.add``."""

        _refuse_positional_fields("add", positional)

        kind = self.address.split("/", 1)[0]
        changes = self._world._field_changes(
            kind,
            "add",
            fields,
            evidence=evidence,
            role=role,
            expect_absent=expect_absent,
            based_on=based_on,
        )
        self._extend(changes)
        return self

    def retire(
        self,
        field: str | ClaimTypeRef,
        /,
        *,
        reason: WriteRetireReason = "was-rescinded",
    ) -> WorldSubjectEdit:
        """Retire one field's live value on this edit, as ``WorldSubject.retire``."""

        from cruxible_client.contracts.write import RetireChange, SlotRef

        name = field.address if isinstance(field, ClaimTypeRef) else field
        predicate = (
            name
            if "." in name and self._world._node_at(name) is not None
            else self._world._write_field(self.address.split("/", 1)[0], name)
        )
        change = RetireChange(target=SlotRef(subject=self.address, field=predicate), reason=reason)
        self._extend((change,))
        return self

    def pin(self, field: str | ClaimTypeRef, /) -> str:
        """``kind/id#field`` for ``based_on=``: the field's one Claim after the write.

        Sent in the same ``w.write`` as this edit, it names the Claim this edit
        writes in that field (the revised or new one); otherwise the field's
        one live Claim. The field is checked against this World now.

        Next: ``other.set(..., based_on=edit.pin("field"))``.
        """

        name = field.address if isinstance(field, ClaimTypeRef) else field
        return f"{self.address}#{self._world._write_field(self.address.split('/', 1)[0], name)}"

    def _extend(self, changes: tuple[_FieldChange | RetireChange, ...]) -> None:
        # Frozen against reassignment by callers; the change list grows in place.
        object.__setattr__(self, "_changes", self._changes + changes)

    def write(
        self, *, because: str, dry_run: bool = False, accept: WriteAccept = "if_allowed"
    ) -> WriteOutcome:
        """Send this edit alone, as one change set. Next: ``outcome.next``."""

        return self._world.write(self, because=because, dry_run=dry_run, accept=accept)

    def __repr__(self) -> str:
        return f"<WorldSubjectEdit {self.address} changes={len(self._changes)}>"


@dataclass(frozen=True, repr=False, eq=False)
class WorldNote(WorldWritable):
    """A section note drafted by ``w.note(...)`` without ``because``; nothing is sent yet.

    Pass it to ``w.write(draft, note, because=...)`` (or ``note.write(because=...)``)
    to append the section and link it ``about`` accepted Subjects and/or
    ``WorldNewSubject`` drafts in one atomic write. A draft named only in
    ``about`` is created too.
    """

    file: str
    text: str
    about: tuple[str | SubjectRef | WorldNewSubject | WorldSubjectEdit, ...]
    _world: World = field(repr=False)
    under: str | tuple[str, ...] | None = None
    heading: str | None = None

    def write(
        self, *, because: str, dry_run: bool = False, accept: WriteAccept = "if_allowed"
    ) -> WriteOutcome:
        """Send this note (and any drafts it names) as one change set.

        Next: ``cx.backlinks(subject)`` lists the note.
        """

        return self._world.write(self, because=because, dry_run=dry_run, accept=accept)

    def __repr__(self) -> str:
        target = f"{self.file}#{self.heading}" if self.heading else self.file
        return f"<WorldNote {target} about={len(self.about)}>"


#: Collection-method names an agent reaches for on a kind (``w.<kind>.list()``).
#: As attributes they name no structure; unless a Subject holds the ID they
#: refuse with how to list instead of reading as an absent Subject.
_COLLECTION_METHODS = frozenset(
    {
        "all",
        "count",
        "filter",
        "find",
        "first",
        "get",
        "items",
        "keys",
        "list",
        "query",
        "search",
        "values",
    }
)


class KindNamespace:
    """One dotted name in the world: a Subject kind, a prefix, or both.

    Attribute access resolves the world's own structure first -- a nested kind
    or a predicate -- and only then a Subject ID, because structure is what the
    world is for and a Subject named `severity` must not shadow the predicate.
    Index access always means a Subject ID, which is also how an ID that is not
    a Python identifier is spelled.

    Next: ``kind["<id>"]`` for a Subject, ``kind.where(...)`` for a query,
    ``kind.define(<key>, <field>=...)`` for a new one.
    """

    __slots__ = ("_node", "_world")

    def __init__(self, world: World, node: _Node) -> None:
        self._world = world
        self._node = node

    @property
    def subject_kind(self) -> str | None:
        """Return this namespace's Subject kind, or None if it is only a prefix.

        Next: ``kind.subject_ids``.
        """

        return self._node.path if self._node.subject_kind else None

    @property
    def subject_ids(self) -> tuple[str, ...]:
        """Return every accepted Subject ID of this kind, loading them on first ask.

        Next: ``kind["<id>"]`` for one Subject.
        """

        return tuple(self._subjects())

    def define(
        self,
        /,
        *key: SubjectKeyValue | SubjectRef | WorldNewSubject | WorldSubjectEdit,
        create_new: bool = False,
        expect_new: bool = False,
        evidence: WorldEvidence | None = None,
        role: WriteRole | None = None,
        **fields: object,
    ) -> WorldNewSubject:
        """Draft one new Subject of this kind by its key, with fields; core assigns its id.

        The kind's SubjectKind says what the key is: a one-key kind takes its
        value positionally or by its key's leaf; a composite kind takes each key
        part by its leaf; a minted kind takes none. Every other keyword is a
        field: set when it holds one value, added when it holds many.
        ``evidence=`` (``cx.section(..., heading=...)`` carries prose) and
        ``role=`` back the key Claims and these fields as ``.set`` backs its
        fields; without them they rest on the write's ``because``. A key one
        live Subject already holds lands on that Subject and creates nothing
        (``resolved: existing``, so a seed run again answers as done);
        ``expect_new=True`` refuses ``cruxible.write.subject_exists`` instead.
        ``create_new=True`` makes a further holder of a ``hint`` kind's key.

        Next: ``w.write(draft, ..., because=...)`` or ``draft.write(because=...)``.
        """

        kind = self._require_kind()
        self._world._assert_current()
        identity = self._node.identity
        if identity is None:
            raise WorldStructureError(
                f"no accepted SubjectKind declares {kind}, so no new {kind} Subject can be "
                "created; author one first (`cruxible authoring example subject-kind` prints "
                "one), then read a new World"
            )
        return self._world._define(
            kind,
            identity,
            key,
            dict(fields),
            create_new=create_new,
            expect_new=expect_new,
            evidence=evidence,
            role=role,
        )

    def emit(
        self,
        *,
        fields: Sequence[str] | Mapping[str, str],
        create: Literal["never", "if_absent"] = "if_absent",
        role: ClaimRole
        | Literal["normative", "observation", "environment_binding", "derivation"]
        | None = None,
        replaces: Sequence[
            ClaimRole | Literal["normative", "observation", "environment_binding", "derivation"]
        ]
        | None = None,
        key: Mapping[str, str] | None = None,
        records: str | None = None,
    ) -> Any:
        """Declare a typed ``cx.pipeline(...)`` target anchored on this accepted SubjectKind.

        ``fields`` lists non-key field leaves (or maps row field name -> leaf/predicate)
        to emit on each Subject of this kind. Key ClaimTypes are derived automatically
        from the SubjectKind's key definition and must not be repeated in ``fields`` when
        ``create != "never"``.

        Next: pass the returned ``PipelineTarget`` to ``cx.pipeline(..., outputs=...)``.
        """

        from cruxible_client.authoring.pipeline import (
            ClaimRoleName,
            PipelineFieldSpec,
            PipelineKeyPartSpec,
            build_pipeline_target,
        )

        kind = self._require_kind()
        self._world._assert_current()
        identity = self._node.identity
        if identity is None:
            raise WorldStructureError(
                f"no accepted SubjectKind declares {kind}, so no pipeline target can emit {kind}; "
                "author a SubjectKind first, then read a new World"
            )
        if not identity.keys:
            raise WorldStructureError(
                f"SubjectKind {kind!r} is minted (no key ClaimTypes); pipeline emit() requires "
                "a keyed SubjectKind"
            )

        key_map = {} if key is None else dict(key)
        key_specs: list[PipelineKeyPartSpec] = []
        for pred in identity.keys:
            leaf = pred.rsplit(".", 1)[-1]
            key_ct = self._world.claim_type(pred)
            source_field = key_map.get(leaf, leaf)
            key_specs.append(
                PipelineKeyPartSpec(
                    name=leaf,
                    predicate=pred,
                    value_type=render_type(key_ct.value_type),
                    source_field=source_field,
                )
            )

        if isinstance(fields, Mapping):
            field_pairs = [
                (str(row_field), str(target_field)) for row_field, target_field in fields.items()
            ]
        else:
            field_pairs = []
            for entry in fields:
                text = str(entry)
                row_field = text.rsplit(".", 1)[-1]
                field_pairs.append((row_field, text))

        def _role_str(raw: object) -> ClaimRoleName:
            val = raw.value if isinstance(raw, ClaimRole) else str(raw)
            if val not in ("normative", "observation", "environment_binding", "derivation"):
                raise WorldStructureError(f"unsupported claim role {raw!r}")
            return cast(ClaimRoleName, val)

        replaces_tuple: tuple[ClaimRoleName, ...] | None = (
            None if replaces is None else tuple(_role_str(item) for item in replaces)
        )

        field_specs: list[PipelineFieldSpec] = []
        for row_field, target_field in field_pairs:
            if "." in target_field:
                ct = self._world.claim_type(target_field)
                if kind not in ct.allowed_subject_kinds:
                    raise WorldStructureError(
                        f"ClaimType {target_field!r} is not allowed on SubjectKind {kind!r}"
                    )
            else:
                try:
                    ct = self._world._predicate_for(kind, target_field)
                except AttributeError as exc:
                    raise WorldStructureError(str(exc)) from exc
            permitted_strs = tuple(_role_str(r) for r in ct.permitted_roles)
            if role is not None:
                chosen_role = _role_str(role)
                if chosen_role not in permitted_strs:
                    raise WorldStructureError(
                        f"ClaimType {ct.predicate!r} does not permit role {chosen_role!r}; "
                        f"permitted roles: {', '.join(permitted_strs)}"
                    )
            elif ct.default_role is not None:
                chosen_role = _role_str(ct.default_role)
            elif "observation" in permitted_strs:
                chosen_role = "observation"
            elif len(permitted_strs) == 1:
                chosen_role = permitted_strs[0]
            else:
                raise WorldStructureError(
                    f"ClaimType {ct.predicate!r} has no default_role and permits multiple roles "
                    f"({', '.join(permitted_strs)}); pass role= to emit()"
                )
            card_str: Literal["one", "many"] = "many" if str(ct.cardinality) == "many" else "one"
            field_specs.append(
                PipelineFieldSpec(
                    row_field=row_field,
                    predicate=ct.predicate,
                    value_type=render_type(ct.value_type),
                    role=chosen_role,
                    evidence_requirement=ct.evidence_requirement,
                    cardinality=card_str,
                    replaces=replaces_tuple,
                )
            )

        return build_pipeline_target(
            subject_kind=kind,
            coordinate=self._world.coordinate,
            instance_id=self._world._playbill._instance_id,
            key_specs=key_specs,
            field_specs=field_specs,
            create=create,
            records_name=records,
        )

    def where(self, /, **filters: object) -> CompactQuery:
        """Start a compact query over this kind, filtered all-of by keyword.

        ``where(adoption_state="adopted", implementation_state__ne="completed")``;
        suffixes ``__ne``, ``__lt``, ``__lte``, ``__gt``, ``__gte``, ``__in``,
        ``__exists`` and ``__contains`` pick the operator. A leaf that is
        ``self``, a Python keyword, contains ``__`` or ends in ``_`` takes one
        trailing underscore before any suffix (``self_``, ``class___ne``).
        Names and enum values are checked against this World before the wire.

        Next: ``.select(...)``, then ``.run()`` or iterate it.
        """

        return self._query().where(**filters)

    def select(self, *fields: str) -> CompactQuery:
        """Start a compact query over this kind that shows only these columns.

        Next: ``.run()`` or iterate it.
        """

        return self._query().select(*fields)

    def _query(self) -> CompactQuery:
        from cruxible_client.authoring.compact_query import CompactQuery

        kind = self._require_kind()
        self._world._assert_current()
        return CompactQuery(self._world, kind)

    def _require_kind(self) -> str:
        if not self._node.subject_kind:
            spelled = ", ".join(sorted(self._node.children)) or "nothing"
            raise WorldStructureError(
                f"{self._node.path!r} is not an accepted Subject kind; it only nests: {spelled}"
            )
        return self._node.path

    def _subjects(self) -> Mapping[str, WorldSubject]:
        return self._world._subjects_of(self._require_kind())

    def __getitem__(self, subject_id: str | SubjectRef | WorldSubjectEdit) -> WorldSubject:
        kind = self._require_kind()
        resolved = self._world._resolve_kind_subject_id(kind, subject_id, strict=True)
        assert resolved is not None
        found = self._world._subject_of(kind, resolved)
        if found is None:
            raise AbsentSubject(
                subject_kind=kind,
                subject_id=resolved,
                coordinate=self._world.coordinate,
            )
        return found

    def __contains__(self, subject_id: object) -> bool:
        kind = self._require_kind()
        resolved = self._world._resolve_kind_subject_id(kind, subject_id, strict=False)
        return resolved is not None and self._world._subject_of(kind, resolved) is not None

    def __iter__(self) -> Iterator[WorldSubject]:
        return iter(self._subjects().values())

    def __len__(self) -> int:
        return len(self._subjects())

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        child = self._node.children.get(name)
        if child is not None:
            return self._world._materialize(child)
        if not self._node.subject_kind:
            spelled = ", ".join(sorted(self._node.children)) or "nothing"
            raise AttributeError(
                f"{self._node.path!r} is not an accepted Subject kind and nests no "
                f"{name!r}; it nests: {spelled}"
            )
        if name in _COLLECTION_METHODS and name not in self:
            # A collection verb is not a Subject ID: say how to list, not "no Subject".
            kind = self._node.path
            raise AttributeError(
                f"{kind} has no method {name}() and no Subject {name!r}; list its Subjects "
                f'with cx.query("{kind}", ...) or w.{kind}.where(...), iterate w.{kind}, '
                f'or read a Subject named {name!r} as w.{kind}["{name}"]'
            )
        return self[name]

    def __dir__(self) -> list[str]:
        names = {*super().__dir__(), *self._node.children}
        if self._node.subject_kind:
            names.update(item for item in self._subjects() if _is_identifier(item))
        return sorted(names)

    def __repr__(self) -> str:
        shape = "kind" if self._node.subject_kind else "namespace"
        return f"<KindNamespace {self._node.path!r} ({shape})>"


#: The verbs ``World.describe()`` names, as (call, what it does).
_DESCRIBED_VERBS: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
    (
        "Read:",
        (
            ("cx.orient()", "map accepted state; orient(kind=...) for one kind"),
            ('cx.query("<kind>", where=[...])', "one page of values with verdict flags"),
            ('cx.get("<ref>")', "one thing: kind/id, CLM-..., a predicate, CAP-..."),
            ("grep -r <text> .cruxible/floor/current/", "the exported floor, one file per Subject"),
            ('w.<kind>["<id>"].<field>', "the live Claims under one field"),
            ("w.<kind>.where(<field>=...)", "a compact query over one kind"),
        ),
    ),
    (
        "Write:",
        (
            ('w.<kind>["<id>"].set(<field>=...)', "replace a single value (because=...)"),
            ('w.<kind>["<id>"].add(<field>=...)', "add to a many-valued field"),
            ('w.<kind>["<id>"].retire("<field>")', "end the live value"),
            ("w.<kind>.define(<key>, <field>=...)", "draft a new Subject by its key"),
            (
                'w.write(*drafts, *edits, *notes, because="...")',
                "drafts, edit()s and note()s as one change set",
            ),
            ("w.section(FILE, heading=..., body=...)", "prose a write cites (evidence=)"),
            (
                "w.note(FILE, text=..., about=[...])",
                "draft a note for w.write (add because= to send now)",
            ),
            (
                'cx.rebind(claim, file="PATH#ANCHOR", because="...")',
                "re-cite a drifted Claim without restating it",
            ),
            (
                'cx.attest(claim, stance="affirms", signer=...)',
                "append a signed attestation on an exact Claim",
            ),
            (
                'cx.change_set(rationale="...")',
                "author Contracts, Capabilities, Procedures, Lines, Mandates, Triggers",
            ),
        ),
    ),
    ("Then:", (("cx.next(expiring_within=...)", "what needs attention"),)),
)


class World:
    """The accepted ontology of one instance, as objects rather than strings.

    Every name here answers at exactly one coordinate through a borrowed pinned
    context. Moving the live client's head does not move or invalidate this
    World. Vocabulary, lazy reads, pagination and caches share its coordinate.

    `kind()` and `claim_type()` are the escapes for a dotted name attribute
    access cannot spell: a Python keyword segment, or a kind a predicate of the
    same name wins.

    Next: ``print(w.describe())`` for every verb and field, ``w.kinds`` for the kinds,
    ``w.<kind>["<id>"]`` for one Subject.
    """

    __slots__ = (
        "_claim_cache",
        "_coordinate",
        "_write_basis",
        "_playbill",
        "_root",
        "_row_cache",
        "_subject_cache",
        "_subject_lookups",
        "_subjects_loaded",
        "_view_cache",
        "unstructured_predicates",
    )

    def __init__(
        self,
        cx: Cruxible,
        *,
        coordinate: AcceptedCoordinate,
        root: _Node,
        unstructured_predicates: tuple[str, ...],
    ) -> None:
        self._playbill = cx
        self._coordinate = coordinate
        self._root = root
        self._subject_cache: dict[str, dict[str, WorldSubject]] = {}
        self._subject_lookups: dict[tuple[str, str], WorldSubject | None] = {}
        self._subjects_loaded: set[str] = set()
        self._row_cache: dict[str, tuple[Mapping[str, object], ...]] = {}
        self._claim_cache: dict[tuple[str, str | None], tuple[ClaimView, ...]] = {}
        self._view_cache: dict[str, ClaimView] = {}
        self.unstructured_predicates = unstructured_predicates
        # The coordinate this World's writes are checked from: its own, advanced
        # past each of its own accepted writes while no one else wrote between.
        self._write_basis = coordinate.git_oid

    @property
    def coordinate(self) -> AcceptedCoordinate:
        """The accepted coordinate every name in this World answers at.

        Next: ``cx.at(w.coordinate)`` for other reads at the same state.
        """

        return self._coordinate

    @property
    def kinds(self) -> Names:
        """Every accepted Subject kind this world knows, byte-sorted.

        An attribute and a call alike: ``w.kinds`` or ``w.kinds()``. Next:
        ``w.kind("dev.batch")`` (or ``w.dev.batch``) for one kind, or
        ``cx.orient(kind=...)`` for its counts and sample Subjects.
        """

        self._assert_current()
        return Names(self._kind_paths())

    @property
    def predicates(self) -> Names:
        """Every accepted predicate this world knows, byte-sorted.

        An attribute and a call alike: ``w.predicates`` or ``w.predicates()``.
        Next: ``w.claim_type(predicate)`` for one predicate's structure.
        """

        self._assert_current()
        return Names(self._predicate_paths())

    def describe(self) -> str:
        """Name the verbs that act on this world, then its vocabulary, as text to read.

        Each Subject kind is listed with its description, then its fields: the
        leaf a Subject answers by attribute, then what the field holds (its type
        -- ``enum``, ``string{max_len: 120}`` with its bounds and pattern -- or
        ``-> kind`` for a Subject), its cardinality, ``key`` for a key field,
        enum members and description, and one line per enum member meaning.
        Next: ``print(w.describe())``, then one of the verbs it
        lists -- ``cx.query(kind, ...)`` to read values, ``cx.get(ref)`` for
        one thing, ``w.<kind>[id].set(...)`` to write.
        """

        self._assert_current()
        lines = [
            f"World at {self._coordinate.git_oid[:12]}: "
            f"{len(self._kind_paths())} Subject kinds, {len(self._predicate_paths())} predicates.",
        ]
        for heading, verbs in _DESCRIBED_VERBS:
            lines.append(heading)
            lines.extend(f"  {call:<40} {what}" for call, what in verbs)
        lines.append("Vocabulary:")
        for kind in self._kind_paths():
            kind_node = self._node_at(kind)
            identity = None if kind_node is None else kind_node.identity
            description = None if identity is None else identity.description
            lines.append(
                f"  {kind}" + ("" if not description else " -- " + description.splitlines()[0])
            )
            keys = () if identity is None else identity.keys
            for leaf, names in sorted(self._leaf_map(kind).items()):
                # A leaf two predicates share is reachable only by full name.
                for name in names:
                    label = leaf if len(names) == 1 else name
                    lines.extend(
                        "    " + line
                        for line in self._describe_field(label, name, key=name in keys)
                    )
        if self.unstructured_predicates:
            lines.append("  unreadable by this client: " + ", ".join(self.unstructured_predicates))
        return "\n".join(lines)

    def _describe_field(self, label: str, predicate: str, *, key: bool = False) -> list[str]:
        """A field's ``describe()`` lines: what it holds, how many, what it means,
        then one indented line per enum member meaning."""

        node = self._node_at(predicate)
        assert node is not None and node.structure is not None
        structure = node.structure
        value = structure.value
        members = value_members(value)
        if claim_value_kind(value) == "subject":
            held = "-> " + " | ".join(subject_value_kinds(value))
        elif members:
            held = value.kind
        else:
            held = render_type(value)
        parts = [f"{label}: {held}, {structure.cardinality}" + (", key" if key else "")]
        if members:
            parts.append("[" + ", ".join(members) + "]")
        meaning = node.meaning
        if meaning is not None and meaning.description:
            parts.append("-- " + meaning.description.splitlines()[0])
        lines = [" ".join(parts)]
        if meaning is not None:
            lines.extend(
                f"  {item.member}: {item.description.splitlines()[0]}"
                for item in meaning.member_descriptions
            )
        return lines

    def _kind_paths(self) -> tuple[str, ...]:
        return tuple(sorted(self._walk(lambda node: node.subject_kind)))

    def _predicate_paths(self) -> tuple[str, ...]:
        return tuple(sorted(self._walk(lambda node: node.structure is not None)))

    def stub(self) -> str:
        """Render this world as a `.pyi` module stub.

        Next: write it beside your script as a ``.pyi`` so an editor checks every name.
        """

        from cruxible_client.authoring.world_stub import render_world_stub

        return render_world_stub(self)

    def _walk(self, admits: Any) -> list[str]:
        found: list[str] = []
        stack = [self._root]
        while stack:
            node = stack.pop()
            if node.path and admits(node):
                found.append(node.path)
            stack.extend(node.children.values())
        return found

    def _assert_current(self) -> None:
        self._playbill._assert_coordinate(self._coordinate)

    def _instance_identity(self) -> tuple[str | None, str | None, str]:
        client = getattr(self._playbill, "_client", None)
        return (
            getattr(client, "socket_path", None),
            getattr(client, "base_url", None),
            getattr(self._playbill, "_instance_id", ""),
        )

    def _check_subject_handle(
        self,
        ref: SubjectRef | WorldSubjectEdit,
        *,
        expected_kind: str | None = None,
        require_same_world: bool = False,
    ) -> str:
        """Validate instance, coordinate, and kind of a typed Subject handle; return kind/id."""

        if isinstance(ref, WorldSubjectEdit):
            if require_same_world and ref._world is not self:
                if ref._world._instance_identity() != self._instance_identity():
                    raise WorldStructureError(
                        f"{ref!r} belongs to another Cruxible instance; draft it from this one"
                    )
                raise WorldStructureError(
                    f"{ref!r} was drafted from another World; draft it from this one"
                )
            if ref._world._instance_identity() != self._instance_identity():
                raise WorldStructureError(
                    f"{ref!r} belongs to another Cruxible instance; read or edit it from this one"
                )
            self._playbill._assert_coordinate(ref.coordinate)
        else:
            if (
                isinstance(ref, WorldSubject)
                and ref._world._instance_identity() != self._instance_identity()
            ):
                raise WorldStructureError(
                    f"{ref!r} belongs to another Cruxible instance; read it from this one"
                )
            self._playbill._assert_coordinate(ref.coordinate)
        address = ref.address
        if expected_kind is not None:
            actual_kind = address.partition("/")[0]
            if actual_kind != expected_kind:
                raise WorldStructureError(
                    f"{ref!r} is a {actual_kind!r} Subject, not {expected_kind!r}"
                )
        return address

    def _canonical_subject_address(self, ref: str | SubjectRef | WorldSubjectEdit) -> str:
        """Canonicalize a Subject address or typed handle to ``kind/id``."""

        from cruxible_client.contracts.write import subject_reference

        if isinstance(ref, (SubjectRef, WorldSubjectEdit)):
            return self._check_subject_handle(ref)
        canonical = subject_reference(ref)
        return canonical if isinstance(canonical, str) else ref

    def _resolve_kind_subject_id(
        self, subject_kind: str, ref: object, *, strict: bool
    ) -> str | None:
        """Extract the bare Subject id/key for ``subject_kind`` from a string or typed handle."""

        from cruxible_client.contracts.write import canonical_subject_ref

        self._assert_current()
        if isinstance(ref, (SubjectRef, WorldSubjectEdit)):
            if strict:
                address = self._check_subject_handle(
                    ref, expected_kind=subject_kind, require_same_world=False
                )
                return address.split("/", 1)[1]
            if (
                isinstance(ref, (WorldSubject, WorldSubjectEdit))
                and ref._world._instance_identity() != self._instance_identity()
            ):
                return None
            if ref.coordinate != self._coordinate:
                return None
            actual_kind, sep, subject_id = ref.address.partition("/")
            if not sep or actual_kind != subject_kind:
                return None
            return subject_id
        if not isinstance(ref, str):
            if strict:
                raise TypeError(
                    "Subject lookup takes a Subject id, address, SubjectRef, or "
                    f"WorldSubjectEdit, not {type(ref).__name__}"
                )
            return None
        if ref.startswith(("subjects/", "Subject:")):
            canonical = canonical_subject_ref(ref)
            if canonical is not None:
                actual_kind, _, subject_id = canonical.partition("/")
                if actual_kind != subject_kind:
                    if strict:
                        raise WorldStructureError(
                            f"{ref!r} is a {actual_kind!r} Subject, not {subject_kind!r}"
                        )
                    return None
                return subject_id
            return ref
        if ref.startswith("@"):
            canonical = canonical_subject_ref(ref)
            if canonical is not None:
                actual_kind, _, subject_id = canonical.partition("/")
                if actual_kind == subject_kind:
                    return subject_id
                other = self._node_at(actual_kind)
                if other is not None and other.subject_kind:
                    if strict:
                        raise WorldStructureError(
                            f"{ref!r} is a {actual_kind!r} Subject, not {subject_kind!r}"
                        )
                    return None
            return ref
        prefix, sep, rest = ref.partition("/")
        if sep and rest:
            if prefix == subject_kind:
                return rest
            other = self._node_at(prefix)
            if other is not None and other.subject_kind:
                if strict:
                    raise WorldStructureError(
                        f"{ref!r} is a {prefix!r} Subject, not {subject_kind!r}"
                    )
                return None
        return ref

    def _write_field(self, subject_kind: str, keyword_or_leaf: str) -> str:
        """The full predicate one write keyword names for a kind, checked here.

        A full predicate name admitted for the kind is taken as it is
        (``**{"oncall.shift.role": ...}``): it is how a leaf that is ambiguous, or
        that a write keyword already claims, is written.
        """

        if "." in keyword_or_leaf:
            leaf = keyword_or_leaf.rsplit(".", 1)[-1]
            if keyword_or_leaf in self._leaf_map(subject_kind).get(leaf, ()):
                return keyword_or_leaf
        # The keyword escape (`class_`, `self_`) adds exactly one underscore to a
        # leaf that could not be a keyword as it stands; no other leaf ends in one.
        leaf = keyword_or_leaf[:-1] if keyword_or_leaf.endswith("_") else keyword_or_leaf
        return self._predicate_for(subject_kind, leaf).address

    def write(
        self,
        *items: WorldWritable,
        because: str,
        dry_run: bool = False,
        accept: WriteAccept = "if_allowed",
    ) -> WriteOutcome:
        """Send new Subjects' drafts, accepted Subjects' edits, and notes as one change set.

        Each draft is one ``create`` change, sent first, and the drafts, edits
        and notes name it by a label the write assigns, so a draft may be the
        value of another or linked by a ``w.note(...)`` in any order; a draft
        named only as a value, pin, or note ``about`` target is created too. A
        ``based_on=draft.pin(field)`` (or ``edit.pin(field)``) pins the Claim
        this same write makes in that field, in any argument order.
        Checked from this World's write basis, like every write of it. Once
        accepted, each draft's ``address`` is the id the outcome reports.

        Next: ``outcome.next``; ``cx.world()`` again to read what landed.
        """

        from cruxible_client.authoring.sdk import _note_append
        from cruxible_client.contracts.write import (
            AboutChange,
            AddChange,
            CreateChange,
            CreatedSubject,
            CreateKeyPart,
            SetChange,
            subject_reference,
        )

        if not items:
            raise TypeError("write() needs at least one draft, edit, or note")
        labels: dict[int, str] = {}
        sent: dict[int, list[_FieldChange]] = {}
        sent_edits: dict[int, list[_FieldChange | RetireChange]] = {}
        used_edits: dict[int, WorldSubjectEdit] = {}
        creates: list[tuple[_Landing, CreateChange]] = []
        changes: list[Change] = []
        docs: list[DocOp] = []
        authored: set[int] = set()
        landings: dict[int, _Landing] = {}

        def mine(item: WorldWritable) -> None:
            owner = getattr(item, "_world", None)
            if owner is not self:
                if (
                    isinstance(owner, World)
                    and owner._instance_identity() != self._instance_identity()
                ):
                    raise WorldStructureError(
                        f"{item!r} belongs to another Cruxible instance; draft it from this one"
                    )
                raise WorldStructureError(
                    f"{item!r} was drafted from another World; draft it from this one"
                )
            if isinstance(item, WorldSubjectEdit):
                self._playbill._assert_coordinate(item.coordinate)

        # Drafts name each other (as values, key parts and pins) in chains as
        # long as a write's changes, so each step below is a generator that
        # yields the step it needs first, and ``run`` drives them from one
        # explicit stack: the same depth-first order and dedup a recursive walk
        # gives, without Python's recursion limit. Cost: linear in the changes.

        def run(step: _Step[_T]) -> _T:
            stack: list[Generator[Any, Any, Any]] = [step]
            result: Any = None
            while True:
                try:
                    needed = stack[-1].send(result)
                except StopIteration as stop:
                    stack.pop()
                    if not stack:
                        return cast("_T", stop.value)
                    result = stop.value
                    continue
                stack.append(needed)
                result = None

        def value(raw: object, *, field: str | None = None) -> _Step[Any]:
            if isinstance(raw, WorldNewSubject):
                if raw._landing.ref is not None:
                    return (yield landed(raw))
                return CreatedSubject(created=(yield label(raw)))
            if isinstance(raw, WorldSubjectEdit):
                return (yield flush_edit(raw))
            if isinstance(raw, SubjectRef):
                return self._check_subject_handle(raw)
            if isinstance(raw, list | tuple):
                resolved_items: list[Any] = []
                for entry in raw:
                    resolved_items.append((yield value(entry, field=field)))
                return resolved_items
            if isinstance(raw, str) and field is not None:
                node = self._node_at(field)
                if (
                    node is not None
                    and node.structure is not None
                    and claim_value_kind(node.structure.value) == "subject"
                ):
                    canonical = subject_reference(raw)
                    if isinstance(canonical, str):
                        return canonical
            return _write_value(raw)

        pending_drafts: deque[WorldNewSubject] = deque()
        pending_edits: deque[WorldSubjectEdit] = deque()
        queued_edits: set[int] = set()

        def ensure_landed(draft: WorldNewSubject) -> str:
            # Record an accepted draft without sending its changes yet (used while
            # resolving composite keys so a key part never re-enters label()).
            mine(draft)
            ref = draft._landing.ref
            assert ref is not None
            key = id(draft._landing)
            if key not in landings:
                landings[key] = draft._landing
                pending_drafts.append(draft)
            return ref

        def landed(draft: WorldNewSubject) -> _Step[str]:
            # An accepted draft is a reference to its Subject: only changes it
            # gained after that acceptance are sent, under the assigned id.
            ref = ensure_landed(draft)
            key = id(draft._landing)
            done = sent.setdefault(key, [])
            fresh = [c for c in draft._changes if id(c) not in draft._landing.accepted]
            yield send(ref, fresh, done)
            return ref

        def ensure_edit(edit: WorldSubjectEdit) -> str:
            # Record an edit without sending its changes yet (used while resolving
            # composite keys so a key part never re-enters flush_edit before create).
            mine(edit)
            key = id(edit)
            if key not in queued_edits:
                queued_edits.add(key)
                used_edits[key] = edit
                pending_edits.append(edit)
            return edit.address

        def flush_edit(edit: WorldSubjectEdit) -> _Step[str]:
            # Flush every unaccepted staged change on this edit once, via
            # sent_edits deduplication, and return its canonical kind/id address.
            mine(edit)
            key = id(edit)
            used_edits[key] = edit
            done = sent_edits.setdefault(key, [])
            for change in edit._changes:
                if id(change) in edit._accepted or any(change is earlier for earlier in done):
                    continue
                if isinstance(change, _FieldChange):
                    done.append(change)
                    evidence = cited(change.evidence)
                    based_on = yield pinned(change.based_on)
                    written = yield value(change.value, field=change.field)
                    changes.append(
                        SetChange(
                            subject=edit.address,
                            field=change.field,
                            value=written,
                            evidence=evidence,
                            role=change.role,
                            contend=change.contend,
                            based_on=based_on,
                        )
                        if change.op == "set"
                        else AddChange(
                            subject=edit.address,
                            field=change.field,
                            value=written,
                            evidence=evidence,
                            role=change.role,
                            expect_absent=change.expect_absent,
                            based_on=based_on,
                        )
                    )
                else:
                    done.append(change)
                    changes.append(change)
            return edit.address

        def pinned(
            names: tuple[str | WorldDraftPin, ...] | None,
        ) -> _Step[tuple[str, ...] | None]:
            # A draft's pin names its create label (or, once landed, its id).
            if names is None:
                return None
            sent_names: list[str] = []
            for name in names:
                if isinstance(name, WorldDraftPin):
                    draft = name.draft
                    mine(draft)
                    owner = (
                        (yield landed(draft))
                        if draft._landing.ref is not None
                        else (yield label(draft))
                    )
                    sent_names.append(f"{owner}#{name.field}")
                else:
                    sent_names.append(name)
            return tuple(sent_names)

        def send(
            subject: str | CreatedSubject,
            items: Sequence[_FieldChange],
            done: list[_FieldChange],
        ) -> _Step[None]:
            for item in items:
                if any(item is earlier for earlier in done):
                    continue
                done.append(item)
                evidence = cited(item.evidence)
                based_on = yield pinned(item.based_on)
                written = yield value(item.value, field=item.field)
                changes.append(
                    SetChange(
                        subject=subject,
                        field=item.field,
                        value=written,
                        evidence=evidence,
                        role=item.role,
                        contend=item.contend,
                        based_on=based_on,
                    )
                    if item.op == "set"
                    else AddChange(
                        subject=subject,
                        field=item.field,
                        value=written,
                        evidence=evidence,
                        role=item.role,
                        expect_absent=item.expect_absent,
                        based_on=based_on,
                    )
                )

        def cited(
            evidence: WorldEvidence | None,
        ) -> Evidence | tuple[Evidence, ...] | None:
            # A section carried as prose is authored once per write, however
            # many changes cite it. A sequence carries independent citations.
            if evidence is None:
                return None
            if isinstance(evidence, AuthoredSection):
                if id(evidence) not in authored:
                    authored.add(id(evidence))
                    docs.append(evidence.operation)
                return evidence.citation
            if isinstance(evidence, (set, frozenset)):
                raise ValueError("evidence sequence must be a list or tuple, not a set")
            if isinstance(evidence, Sequence) and not isinstance(evidence, (str, bytes)):
                if not evidence:
                    raise ValueError(
                        "evidence list must not be empty; pass at least one Evidence item "
                        "or omit evidence"
                    )
                resolved_items: list[Evidence] = []
                for item in evidence:
                    if isinstance(item, AuthoredSection):
                        if id(item) not in authored:
                            authored.add(id(item))
                            docs.append(item.operation)
                        resolved_items.append(item.citation)
                    else:
                        resolved_items.append(item)
                if len(resolved_items) == 1:
                    return resolved_items[0]
                return tuple(resolved_items)
            return evidence

        def key_of(draft: WorldNewSubject) -> _Step[CreateKey]:
            if not draft._key_drafts:
                return draft._key
            parts: list[CreateKeyPart] = []
            for predicate, part in draft._key_drafts:
                if isinstance(part, WorldNewSubject):
                    resolved: SubjectKeyValue | CreatedSubject = (
                        ensure_landed(part)
                        if part._landing.ref is not None
                        else CreatedSubject(created=(yield ensure_label(part)))
                    )
                    parts.append(CreateKeyPart(predicate=predicate, value=resolved))
                elif isinstance(part, WorldSubjectEdit):
                    parts.append(CreateKeyPart(predicate=predicate, value=ensure_edit(part)))
                else:
                    parts.append(CreateKeyPart(predicate=predicate, value=part))
            if len(parts) == 1 and not isinstance(parts[0].value, CreatedSubject):
                return parts[0].value
            return tuple(parts)

        def ensure_label(draft: WorldNewSubject) -> _Step[str]:
            # Register this draft and any transitive key-part drafts first without
            # sending their changes, so a key part whose change pins or references
            # the composite draft never re-enters label() before its label is set.
            mine(draft)
            key = id(draft._landing)
            name = labels.get(key)
            if name is None:
                resolved_key = yield key_of(draft)
                landings[key] = draft._landing
                name = labels[key] = f"new-{len(labels) + 1}"
                creates.append(
                    (
                        draft._landing,
                        CreateChange(
                            label=name,
                            subject_kind=draft.subject_kind,
                            key=resolved_key,
                            create_new=draft._create_new,
                            expect_new=draft._expect_new,
                            role=draft._role,
                            evidence=cited(draft._evidence),
                        ),
                    )
                )
                pending_drafts.append(draft)
            return name

        def label(draft: WorldNewSubject) -> _Step[str]:
            name: str = yield ensure_label(draft)
            key = id(draft._landing)
            yield send(CreatedSubject(created=name), draft._changes, sent.setdefault(key, []))
            return name

        def flush_pending() -> None:
            while pending_drafts or pending_edits:
                while pending_drafts:
                    draft = pending_drafts.popleft()
                    if draft._landing.ref is not None:
                        run(landed(draft))
                    else:
                        run(label(draft))
                while pending_edits:
                    edit = pending_edits.popleft()
                    run(flush_edit(edit))

        note_count = 0

        def note_subjects(
            about: tuple[str | SubjectRef | WorldNewSubject | WorldSubjectEdit, ...],
        ) -> _Step[tuple[str | CreatedSubject, ...]]:
            resolved: list[str | CreatedSubject] = []
            for target in about:
                if isinstance(target, WorldNewSubject):
                    if target._landing.ref is not None:
                        resolved.append((yield landed(target)))
                    else:
                        resolved.append(CreatedSubject(created=(yield label(target))))
                elif isinstance(target, WorldSubjectEdit):
                    resolved.append((yield flush_edit(target)))
                elif isinstance(target, SubjectRef):
                    resolved.append(self._check_subject_handle(target))
                elif isinstance(target, str):
                    canonical = subject_reference(target)
                    resolved.append(canonical if isinstance(canonical, str) else target)
                else:
                    resolved.append(target)
            return tuple(resolved)

        for item in items:
            if isinstance(item, WorldNewSubject):
                if item._landing.ref is not None:
                    run(landed(item))
                else:
                    run(label(item))
                flush_pending()
            elif isinstance(item, WorldSubjectEdit):
                run(flush_edit(item))
                flush_pending()
            elif isinstance(item, WorldNote):
                mine(item)
                note_count += 1
                ref = "note" if note_count == 1 else f"note-{note_count}"
                subjects = run(note_subjects(item.about))
                docs.append(
                    _note_append(
                        item.file,
                        under=item.under,
                        text=item.text,
                        heading=item.heading,
                        id=ref,
                    )
                )
                changes.append(AboutChange(ref=ref, subjects=subjects))
                flush_pending()
            else:
                raise TypeError(
                    f"write() takes drafts, edits, and notes, not {type(item).__name__}"
                )
        outcome = self._write(
            [create for _landing, create in creates] + changes,
            docs=docs,
            because=because,
            dry_run=dry_run,
            accept=write_accept(accept),
        )
        if outcome.status in {"accepted", "unchanged"}:
            for position, (landing, _create) in enumerate(creates):
                landing.ref = outcome.changes[position].subject
            for key, landing in landings.items():
                landing.accepted.update((id(change), change) for change in sent.get(key, ()))
            for key, edit in used_edits.items():
                edit._accepted.update((id(change), change) for change in sent_edits.get(key, ()))
        return outcome

    def section(
        self,
        file: str,
        heading_path: tuple[str, ...] | None = None,
        *,
        text: str | None = None,
        heading: str | None = None,
        body: str = "",
        under: str | tuple[str, ...] | None = None,
        replace: bool = False,
        expect: str | None = None,
    ) -> AuthoredSection:
        """A new section's text, carried as the evidence of one write: ``cx.section``.

        ``w.section(file, heading="slug", body="...", under="Notes")`` appends
        the section when the write is admitted and cites it; pass it as
        ``evidence=`` to ``set``/``add``/``define``/``edit``. Nothing is sent here.

        Next: ``subject.set(<field>=..., evidence=section, because=...)``.
        """

        return self._playbill.section(
            file,
            heading_path,
            text=text,
            heading=heading,
            body=body,
            under=under,
            replace=replace,
            expect=expect,
        )

    @overload
    def note(
        self,
        file: str,
        *,
        text: str,
        about: Sequence[str | SubjectRef | WorldNewSubject | WorldSubjectEdit],
        because: str,
        under: str | tuple[str, ...] | None = None,
        heading: str | None = None,
        dry_run: bool = False,
        accept: WriteAccept = "if_allowed",
    ) -> WriteOutcome: ...

    @overload
    def note(
        self,
        file: str,
        *,
        text: str,
        about: Sequence[str | SubjectRef | WorldNewSubject | WorldSubjectEdit],
        because: None = None,
        under: str | tuple[str, ...] | None = None,
        heading: str | None = None,
    ) -> WorldNote: ...

    def note(
        self,
        file: str,
        *,
        text: str,
        about: Sequence[str | SubjectRef | WorldNewSubject | WorldSubjectEdit],
        because: str | None = None,
        under: str | tuple[str, ...] | None = None,
        heading: str | None = None,
        dry_run: bool = False,
        accept: WriteAccept = "if_allowed",
    ) -> WriteOutcome | WorldNote:
        """Append a section to ``file`` linked ``about`` Subjects: a note, never a Claim.

        With ``because=``, sends immediately (as ``cx.note``, checked from this
        World's write basis; any ``WorldNewSubject`` in ``about`` is created in
        the same write). Without ``because``, returns a ``WorldNote``
        (``WorldWritable``) to batch inside ``w.write(draft, note, because=...)``;
        a draft named only in ``about`` is created too. ``text`` starts with the
        heading, or ``heading=`` names it once.

        Next: ``w.write(draft, note, because=...)`` (when drafted), ``cx.get(subject)``,
        or ``cruxible section FILE#Heading``.
        """

        drafted = WorldNote(
            file=file,
            text=text,
            about=tuple(about),
            _world=self,
            under=under,
            heading=heading,
        )
        if because is None:
            if dry_run or accept != "if_allowed":
                raise TypeError(
                    "dry_run and accept require because=; otherwise pass the note to "
                    "w.write(..., because=...)"
                )
            return drafted
        return self.write(drafted, because=because, dry_run=dry_run, accept=accept)

    def _define(
        self,
        kind: str,
        identity: _Identity,
        key: tuple[SubjectKeyValue | SubjectRef | WorldNewSubject | WorldSubjectEdit, ...],
        fields: dict[str, object],
        *,
        create_new: bool,
        expect_new: bool,
        evidence: WorldEvidence | None = None,
        role: WriteRole | None = None,
    ) -> WorldNewSubject:
        """One draft: its key read by the kind's identity rule, the other keywords as fields."""

        from cruxible_client.contracts.write import CreateKeyPart, subject_reference

        self._refuse_reserved_keywords(kind, "define", role=role, evidence=evidence)

        sent: SubjectKeyValue | tuple[CreateKeyPart, ...] | None = None
        key_drafts: tuple[
            tuple[str, SubjectKeyValue | WorldNewSubject | WorldSubjectEdit], ...
        ] = ()
        if identity.rule == "minted":
            if key or create_new:
                raise TypeError(
                    f"{kind} is minted: core names its Subjects, so define() takes no key"
                )
        else:
            words = identity.key_words()
            given = {words[name]: fields.pop(name) for name in list(fields) if name in words}
            if key:
                if len(key) != 1 or len(identity.keys) != 1 or given:
                    raise TypeError(
                        f"{kind} is named by its key ({', '.join(identity.keys)}): pass "
                        + (
                            "its value once, positionally or by keyword"
                            if len(identity.keys) == 1
                            else "each part by keyword"
                        )
                    )
                given = {identity.keys[0]: key[0]}
            missing = [predicate for predicate in identity.keys if predicate not in given]
            if missing:
                raise TypeError(f"define() needs the key of {kind}: {', '.join(missing)}")
            values: dict[str, SubjectKeyValue | WorldNewSubject | WorldSubjectEdit] = {}
            for predicate, raw in given.items():
                key_node = self._node_at(predicate)
                subject_key = (
                    key_node is not None
                    and key_node.structure is not None
                    and claim_value_kind(key_node.structure.value) == "subject"
                )
                if subject_key and isinstance(raw, WorldSubjectEdit):
                    self._check_subject_handle(raw, require_same_world=True)
                    part: object = raw
                elif subject_key and isinstance(raw, SubjectRef):
                    part = self._check_subject_handle(raw)
                elif subject_key and isinstance(raw, WorldNewSubject):
                    part = raw
                elif isinstance(raw, LiteralValue):
                    part = raw.value
                elif subject_key and isinstance(raw, str):
                    canonical = subject_reference(raw)
                    part = canonical if isinstance(canonical, str) else raw
                else:
                    part = raw
                if not (subject_key and isinstance(part, (WorldNewSubject, WorldSubjectEdit))) and (
                    not isinstance(part, (str, int, bool)) or part == ""
                ):
                    expected = (
                        "a Subject or kind/id string"
                        if subject_key
                        else "a non-empty string, an integer or a boolean"
                    )
                    raise TypeError(f"{predicate}: a key part is {expected}, not {part!r}")
                values[predicate] = part
            if create_new and identity.unique:
                raise TypeError(
                    f"{kind} keys are unique: a key names one Subject, so create_new does not apply"
                )
            if any(isinstance(v, (WorldNewSubject, WorldSubjectEdit)) for v in values.values()):
                key_drafts = tuple((predicate, values[predicate]) for predicate in identity.keys)
            else:
                plain = {predicate: values[predicate] for predicate in identity.keys}
                sent = (
                    plain[identity.keys[0]]  # type: ignore[assignment]
                    if len(identity.keys) == 1
                    else tuple(
                        CreateKeyPart(predicate=predicate, value=plain[predicate])  # type: ignore[arg-type]
                        for predicate in identity.keys
                    )
                )
        changes: list[_FieldChange] = []
        for name, raw in fields.items():
            predicate = self._write_field(kind, name)
            node = self._node_at(predicate)
            assert node is not None and node.structure is not None
            many = node.structure.cardinality == "many"
            collection = isinstance(node.structure.value, ListType)
            if many:
                # A many-valued field takes one value or a list of them: one add each.
                items = _many_values(name, raw, value_type=node.structure.value)
            elif collection:
                _check_collection_literal(name, raw)
                items = (raw,)
            else:
                _refuse_collection_value(name, raw, many=False)
                items = (raw,)
            changes.extend(
                _FieldChange(
                    op="add" if many else "set",
                    field=predicate,
                    value=item,
                    evidence=evidence,
                    role=role,
                )
                for item in items
            )
        return WorldNewSubject(
            subject_kind=kind,
            _world=self,
            _key=sent,
            _key_drafts=key_drafts,
            _create_new=create_new,
            _expect_new=expect_new,
            _evidence=evidence,
            _role=role,
            _changes=tuple(changes),
        )

    def _field_changes(
        self,
        kind: str,
        op: Literal["set", "add"],
        fields: Mapping[str, object],
        *,
        evidence: WorldEvidence | None,
        role: WriteRole | None,
        contend: bool = False,
        expect_absent: bool = False,
        based_on: WorldBasedOn | None = None,
    ) -> tuple[_FieldChange, ...]:
        """One change per field keyword, each name checked against this World."""

        self._assert_current()
        pins = _world_based_on(based_on)
        self._refuse_reserved_keywords(kind, op, role=role, evidence=evidence)
        if not fields:
            raise TypeError("a write needs at least one field=value")
        changes: list[_FieldChange] = []
        for name, value in fields.items():
            predicate = self._write_field(kind, name)
            items: tuple[object, ...] = (value,)
            if isinstance(value, _COLLECTIONS):
                node = self._node_at(predicate)
                structure = None if node is None else node.structure
                many = structure is not None and structure.cardinality == "many"
                collection = structure is not None and isinstance(structure.value, ListType)
                if many and op == "add":
                    # add(<many field>=[a, b]): one added value per item, in order.
                    items = _many_values(
                        name, value, value_type=None if structure is None else structure.value
                    )
                elif not many and collection and op == "set":
                    _check_collection_literal(name, value)
                    items = (value,)
                else:
                    _refuse_collection_value(name, value, many=many)
            changes.extend(
                _FieldChange(
                    op=op,
                    field=predicate,
                    value=item,
                    evidence=evidence,
                    role=role,
                    contend=contend,
                    expect_absent=expect_absent,
                    based_on=pins,
                )
                for item in items
            )
        return tuple(changes)

    def _refuse_reserved_keywords(
        self,
        kind: str,
        method: str,
        *,
        role: object,
        evidence: object,
    ) -> None:
        """Refuse a field value given through a write keyword that shares its leaf.

        Only a value the keyword itself cannot take is read as a field, so the
        check costs nothing on a well-formed call.
        """

        from typing import get_args

        from cruxible_client.contracts.write import WriteRole

        misused: list[tuple[str, object]] = []
        if role is not None and role not in get_args(WriteRole):
            misused.append(("role", role))
        if isinstance(
            evidence,
            (str, int, float, bool, SubjectRef, LiteralValue, WorldSubjectEdit, WorldNewSubject),
        ):
            misused.append(("evidence", evidence))
        for keyword_name, given in misused:
            meaning = _RESERVED_WRITE_KEYWORDS[keyword_name]
            fields = self._leaf_map(kind).get(keyword_name, ())
            if not fields:
                if keyword_name == "role":
                    raise WorldReservedKeyword(
                        f"{method}(role={given!r}): role= is {meaning}, and {given!r} is "
                        "none of those"
                    )
                continue
            full = sorted(fields)[0]
            raise WorldReservedKeyword(
                f"{method}({keyword_name}={given!r}): {keyword_name}= is reserved for "
                f"{meaning}, so {kind}'s field {full} cannot be passed as {keyword_name}=. "
                f"Pass it by its full name, {method}(**{{{full!r}: {given!r}}}), or name "
                "the field differently (a ClaimType succession: cruxible vocabulary export, "
                "edit, plan, apply)"
            )

    def _write(
        self,
        changes: Sequence[Change],
        *,
        because: str,
        dry_run: bool,
        docs: Sequence[DocOp] = (),
        accept: WriteAccept,
    ) -> WriteOutcome:
        """Send this World's changes, checked from its write basis; keep references valid.

        A World is a snapshot, so its references would go stale the moment its
        own write moved the head. Instead its writes are checked from its
        coordinate advanced past its own accepted writes -- as long as nothing
        else was accepted in between -- so a field refuses only when someone
        else changed it.
        """

        from cruxible_client.contracts.write import WriteRequest

        if not changes:
            raise TypeError("a write needs at least one field=value")
        outcome = self._playbill._write(
            WriteRequest(
                because=because,
                changes=tuple(changes),
                docs=tuple(docs),
                dry_run=dry_run,
                accept=write_accept(accept),
                at=self._write_basis,
                surface="sdk",
                full_coordinate=True,
            )
        )
        base = outcome.base
        if (
            outcome.status == "accepted"
            and base is not None
            and self._write_basis[: len(base.git_oid)] == base.git_oid
        ):
            self._write_basis = outcome.coordinate.git_oid
        if dry_run and outcome.status in {"would_accept", "would_await_approval"}:
            # A World pins its own write basis, so its write methods take no ``at``:
            # the commit is the same call without the dry run.
            kept = ', accept="never"' if accept == "never" else ""
            outcome = outcome.model_copy(update={"next": f"Call it again with dry_run=False{kept}"})
        return outcome

    def _materialize(self, node: _Node) -> KindNamespace | WorldClaimType:
        """Resolve one node to the object its accepted structure makes it.

        A predicate wins over a bare namespace: names it nests stay reachable
        through the ClaimType's own attribute access, and Subject IDs, when the
        same dotted name is also an accepted Subject kind, stay reachable by
        index. That keeps one deterministic answer for a name that is both.
        """

        self._assert_current()
        structure = node.structure
        if structure is None:
            return KindNamespace(self, node)
        meaning = node.meaning or _Meaning()
        return WorldClaimType(
            address=structure.predicate,
            coordinate=self._coordinate,
            value_type=structure.value,
            cardinality=Cardinality(structure.cardinality),
            allowed_subject_kinds=structure.allowed_subject_kinds,
            permitted_roles=tuple(ClaimRole(role) for role in structure.permitted_roles),
            referent_sensitivity=ReferentSensitivity(structure.referent_sensitivity),
            description=meaning.description,
            member_descriptions=meaning.member_descriptions,
            default_role=meaning.default_role,
            evidence_requirement=meaning.evidence_requirement,
            revision_evidence=meaning.revision_evidence,
            _world=self,
            _node=node,
        )

    def _node_at(self, path: str) -> _Node | None:
        node = self._root
        for segment in path.split("."):
            child = node.children.get(segment)
            if child is None:
                return None
            node = child
        return node

    def claim_type(self, predicate: str) -> WorldClaimType:
        """Read one accepted predicate by its full dotted name.

        Next: its ``members``, ``cardinality`` and ``description``; ``cx.query(kind,
        select=[...])`` for its values.
        """

        node = self._node_at(predicate)
        if node is None or node.structure is None:
            raise WorldStructureError(f"{predicate!r} is not an accepted predicate")
        built = self._materialize(node)
        assert isinstance(built, WorldClaimType)
        return built

    def kind(self, subject_kind: str) -> KindNamespace:
        """Read one accepted Subject kind by its full dotted name.

        The escape for a kind whose segments attribute access cannot spell -- a
        Python keyword such as `dev.class` -- and for one a predicate of the same
        dotted name wins, exactly as `claim_type` is the escape for a predicate.

        Next: ``kind["<id>"]`` for one Subject, ``kind.where(...)`` to query it.
        """

        node = self._node_at(subject_kind)
        if node is None or not node.subject_kind:
            raise WorldStructureError(f"{subject_kind!r} is not an accepted Subject kind")
        self._assert_current()
        return KindNamespace(self, node)

    def _leaf_map(self, subject_kind: str) -> Mapping[str, list[str]]:
        """Map each predicate last segment to every predicate it names for a kind."""

        by_leaf: dict[str, list[str]] = {}
        for predicate in self._predicate_paths():
            node = self._node_at(predicate)
            assert node is not None and node.structure is not None
            if subject_kind not in node.structure.allowed_subject_kinds:
                continue
            by_leaf.setdefault(predicate.rsplit(".", 1)[-1], []).append(predicate)
        return by_leaf

    def _predicate_leaves(self, subject_kind: str) -> Mapping[str, str]:
        """Map each leaf attribute access really answers to the predicate it names.

        A leaf that is ambiguous, or that a `WorldSubject` member already claims,
        is left out: it is reachable by index, and advertising it here -- in
        `dir()` and in the generated stub -- would promise an attribute read that
        answers something else.
        """

        return {
            leaf: names[0]
            for leaf, names in self._leaf_map(subject_kind).items()
            if len(names) == 1 and leaf not in SUBJECT_MEMBERS and _is_identifier(leaf)
        }

    def _predicate_for(self, subject_kind: str, leaf: str) -> WorldClaimType:
        by_leaf = self._leaf_map(subject_kind)
        candidates = sorted(by_leaf.get(leaf, ()))
        if len(candidates) == 1:
            return self.claim_type(candidates[0])
        if candidates:
            spelled = ", ".join(candidates)
            raise AttributeError(
                f"{leaf!r} names more than one predicate admitted for {subject_kind!r}: "
                f"{spelled}; read the one you mean by its full name"
            )
        spelled = ", ".join(sorted(self._predicate_leaves(subject_kind))) or "nothing"
        raise AttributeError(
            f"no accepted predicate {leaf!r} is admitted for Subject kind "
            f"{subject_kind!r}; it admits: {spelled}"
        )

    def _subject_of(self, subject_kind: str, subject_id: str) -> WorldSubject | None:
        """Resolve one id, alias or key at this World's coordinate, once per spelling."""

        from cruxible_client.contracts.errors import ReadRefusalError
        from cruxible_client.contracts.get_reads import GetSubjectCard

        self._assert_current()
        # Canonical live ids always win over aliases and keys, including when
        # an explicit inventory read already populated this kind's cache.
        subjects = self._subject_cache.get(subject_kind, {})
        if subject_id in subjects:
            return subjects[subject_id]
        lookup = (subject_kind, subject_id)
        if lookup in self._subject_lookups:
            return self._subject_lookups[lookup]
        try:
            result = self._playbill._get_subject(
                f"Subject:{subject_kind}/{subject_id}",
                self._coordinate,
            )
        except ReadRefusalError as exc:
            if exc.error_code != "cruxible.get.ref_not_found":
                raise
            self._subject_lookups[lookup] = None
            return None
        card = result.card
        if (
            result.kind != "subject"
            or not isinstance(card, GetSubjectCard)
            or card.kind != subject_kind
            or not card.subject.startswith(subject_kind + "/")
            or card.subject != result.ref
            or card.lifecycle not in ("live", "retired")
        ):
            raise WorldStructureError(
                "Subject lookup did not return the requested kind and lifecycle"
            )
        found = None
        if card.lifecycle == "live":
            canonical_id = card.subject.split("/", 1)[1]
            subjects = self._subject_cache.setdefault(subject_kind, {})
            found = subjects.get(canonical_id)
            if found is None:
                found = subjects[canonical_id] = WorldSubject(
                    address=card.subject, coordinate=self._coordinate, _world=self
                )
        self._subject_lookups[lookup] = found
        return found

    def _subjects_of(self, subject_kind: str) -> Mapping[str, WorldSubject]:
        """Read a complete kind only for explicit enumeration, never for a lookup."""

        self._assert_current()
        if subject_kind not in self._subjects_loaded:
            # Finish every page before installing the inventory. Keep handles
            # already resolved by id/alias/key, in the inventory's id order.
            ids = self._live_subject_ids(subject_kind)
            previous = self._subject_cache.get(subject_kind, {})
            self._subject_cache[subject_kind] = {
                subject_id: previous[subject_id]
                if subject_id in previous
                else WorldSubject(
                    address=f"{subject_kind}/{subject_id}",
                    coordinate=self._coordinate,
                    _world=self,
                )
                for subject_id in ids
            }
            self._subjects_loaded.add(subject_kind)
        return self._subject_cache[subject_kind]

    def _live_subject_ids(self, subject_kind: str) -> list[str]:
        from cruxible_client.contracts.compact_query import (
            QUERY_MAX_LIMIT,
            QueryRequest,
        )

        cx = self._playbill
        live: list[str] = []
        after: str | None = None
        while True:
            last: str | None = None
            cursor: str | None = None
            while True:
                page = cx._client.query(
                    cx._instance_id,
                    request=QueryRequest.model_validate(
                        {
                            "kind": subject_kind,
                            "select": ("subject_id",),
                            "where": ()
                            if after is None
                            else ({"field": "subject_id", "gt": after},),
                            "order_by": ("subject_id",),
                            "status": ("live", "retired"),
                            "limit": QUERY_MAX_LIMIT,
                            "cursor": cursor,
                            "at": None
                            if cursor is not None
                            else self._coordinate.model_dump(mode="json"),
                        }
                    ),
                )
                if page.receipt.coordinate.model_dump(mode="json") != (
                    self._coordinate.model_dump(mode="json")
                ):
                    raise WorldStructureError(
                        "Subject listing returned a different accepted coordinate"
                    )
                for row in page.rows:
                    lifecycle = row.get("lifecycle")
                    if lifecycle not in ("live", "retired"):
                        raise WorldStructureError(
                            f"the {subject_kind} Subject listing did not state each "
                            "Subject's lifecycle"
                        )
                    last = str(row["subject_id"])
                    if lifecycle == "live":
                        live.append(last)
                if page.next_cursor is None:
                    break
                if not page.rows or page.next_cursor == cursor:
                    raise WorldStructureError(
                        f"the {subject_kind} Subject listing is truncated and its cursor "
                        "does not advance; no Subjects were cached"
                    )
                cursor = page.next_cursor
            if not page.truncated:
                return live
            if not page.capped:
                raise WorldStructureError(
                    f"the {subject_kind} Subject listing is truncated with no cursor to "
                    "continue it; no Subjects were cached"
                )
            if last is None or (after is not None and last <= after):
                raise WorldStructureError(
                    f"the {subject_kind} Subject listing hit the server cap "
                    f"({', '.join(page.capped)}) without advancing; no Subjects were cached"
                )
            after = last

    def prefetch(
        self,
        *,
        subjects: Sequence[str | SubjectRef | WorldSubjectEdit],
        predicates: Sequence[str | ClaimTypeRef] = (),
        page_size: int = 128,
        max_claims: int = 4096,
    ) -> tuple[ClaimView, ...]:
        """Fill selected attribute caches in bounded, coordinate-pinned pages.

        Strings are subject kind/id addresses or paths and fully qualified predicates.
        Every live contender is retained. A selection wider than one batched read
        admits (256 Subjects or predicates) is read in as many batches as it
        needs, all at this World's coordinate. If the explicit budget is
        exceeded, no partial attribute cache is installed and the caller can
        narrow the selection or increase ``max_claims``.

        Next: Cruxible.orient() to map state, Cruxible.query() for rows, or Cruxible.get().
        """
        from datetime import datetime

        from cruxible_client.contracts.claim_reads import (
            MAX_CLAIM_READ_BATCH,
            ClaimReadBatchRequest,
        )

        self._assert_current()
        if max_claims < 1:
            raise ValueError("max_claims must be positive")
        for ref in predicates:
            if isinstance(ref, ClaimTypeRef):
                self._playbill._assert_coordinate(ref.coordinate)
        addresses = tuple(self._canonical_subject_address(ref) for ref in subjects)
        paths = tuple(f"subjects/{address}.json" for address in addresses)
        names = tuple(ref.address if isinstance(ref, ClaimTypeRef) else ref for ref in predicates)
        for values in (addresses, names):
            if len(set(values)) != len(values) or any(not value for value in values):
                raise ValueError("selectors must be nonempty and unique")
        evaluation_time = datetime.fromisoformat(self._playbill._evaluation_time())
        wanted_paths = set(paths)
        wanted_names = set(names)
        seen: set[str] = set()
        views: list[ClaimView] = []
        # Disjoint Subject and predicate batches: each Claim falls in exactly one.
        # An empty selection still builds its one request, which refuses it.
        batch = MAX_CLAIM_READ_BATCH
        for subject_start in range(0, max(len(paths), 1), batch):
            for name_start in range(0, max(len(names), 1), batch):
                request = ClaimReadBatchRequest.model_validate(
                    {
                        "at": self._coordinate.model_dump(mode="json"),
                        "subject_paths": paths[subject_start : subject_start + batch],
                        "predicates": names[name_start : name_start + batch],
                        "limit": page_size,
                        "evaluation_time": evaluation_time,
                    }
                )
                cursor: str | None = None
                while True:
                    result = self._playbill._client.read_claim_batch(
                        self._playbill._instance_id,
                        request=request.model_copy(update={"cursor": cursor}),
                    )
                    self._assert_current()
                    if result.coordinate.model_dump(mode="json") != self._coordinate.model_dump(
                        mode="json"
                    ):
                        raise WorldStructureError(
                            "prefetch returned a different accepted coordinate"
                        )
                    for raw in result.claims:
                        if raw.coordinate != result.coordinate:
                            raise WorldStructureError(
                                "prefetch Claim returned a different coordinate"
                            )
                        view = self._playbill._typed_claim_view(raw)
                        if (
                            view.claim_id in seen
                            or view.subject not in request.subject_paths
                            or view.subject not in wanted_paths
                            or (names and view.predicate not in request.predicates)
                            or (names and view.predicate not in wanted_names)
                            or view.lifecycle_state != "live"
                        ):
                            raise WorldStructureError(
                                "prefetch returned an invalid or duplicate selection"
                            )
                        seen.add(view.claim_id)
                        views.append(view)
                    if len(views) > max_claims:
                        raise WorldStructureError(
                            "prefetch exceeds max_claims; narrow the selection"
                        )
                    if not result.truncated:
                        if result.cursor is not None:
                            raise WorldStructureError(
                                "complete prefetch page unexpectedly has a cursor"
                            )
                        break
                    if not result.claims or result.cursor is None or result.cursor == cursor:
                        raise WorldStructureError("prefetch pagination does not advance")
                    cursor = result.cursor
        # Commit only complete selections, including genuinely empty attributes.
        for address, path in zip(addresses, paths, strict=True):
            selected = tuple(view for view in views if view.subject == path)
            for name in names or (None,):
                self._claim_cache[(address, name)] = tuple(
                    view for view in selected if name is None or view.predicate == name
                )
            if not names:
                for name in {view.predicate for view in selected}:
                    self._claim_cache[(address, name)] = tuple(
                        view for view in selected if view.predicate == name
                    )
        for view in views:
            self._view_cache[view.claim_id] = view
        return tuple(views)

    def values(
        self,
        *,
        subjects: Sequence[str | SubjectRef | WorldSubjectEdit],
        predicates: Sequence[str | ClaimTypeRef] = (),
        whole: bool = False,
    ) -> tuple[QueryClaimValue, ...]:
        """Each live Claim's value, verdict and status for these Subjects, through ``query``.

        Lighter than ``prefetch`` when only values and verdicts are wanted: one
        ``query`` per Subject kind asks for each cell's Claims, including those
        resolution overturned or found ineligible. Strings are subject kind/id addresses
        or paths and fully qualified predicates. A string value over 500
        characters is a ``TruncatedText`` (``preview``, ``length``), never the
        value: ``cx.read_whole(item.value)`` reads it whole at this World's coordinate.
        ``whole=True`` reads every such value whole, in a few batched reads
        (``Cruxible.read_whole_many``), and returns it in place of its preview.
        An object value is a ``ShownObject`` whose ``object`` is the value, whole.

        Next: Cruxible.orient() to map state, Cruxible.query() for rows, or Cruxible.get().
        """
        from cruxible_client.contracts.compact_query import QUERY_MAX_SELECT

        self._assert_current()
        for ref in predicates:
            if isinstance(ref, ClaimTypeRef):
                self._playbill._assert_coordinate(ref.coordinate)
        addresses = [self._canonical_subject_address(ref) for ref in subjects]
        names = {ref.address if isinstance(ref, ClaimTypeRef) else ref for ref in predicates}
        by_kind: dict[str, list[str]] = {}
        for address in dict.fromkeys(addresses):
            kind, _, subject_id = address.partition("/")
            by_kind.setdefault(kind, []).append(subject_id)
        cx = self._playbill
        # Every page is one answer: this World's coordinate and one evaluation
        # instant, however many Subject and predicate batches it takes.
        evaluation_time = cx._evaluation_time()
        values: list[QueryClaimValue] = []
        for kind, ids in by_kind.items():
            admitted = {full for group in self._leaf_map(kind).values() for full in group}
            select = sorted(admitted & names if names else admitted)
            for start in range(0, len(ids), 256) if select else ():
                for first in range(0, len(select), QUERY_MAX_SELECT):
                    values.extend(
                        self._value_page(
                            kind,
                            ids[start : start + 256],
                            select[first : first + QUERY_MAX_SELECT],
                            evaluation_time=evaluation_time,
                        )
                    )
        if not whole:
            return tuple(values)
        from cruxible_client.contracts.read_values import TruncatedText

        previews = [item.value for item in values if isinstance(item.value, TruncatedText)]
        read = cx.read_whole_many(previews) if previews else {}
        return tuple(
            item.model_copy(update={"value": read[item.value.read_whole.ref]})
            if isinstance(item.value, TruncatedText) and item.value.read_whole is not None
            else item
            for item in values
        )

    def _value_page(
        self,
        kind: str,
        ids: Sequence[str],
        select: Sequence[str],
        *,
        evaluation_time: str,
    ) -> list[QueryClaimValue]:
        """Every Claim value of one Subject and predicate batch, every page of it."""
        from cruxible_client.contracts.compact_query import (
            QUERY_MAX_LIMIT,
            QueryClaim,
            QueryClaimValue,
            QueryRequest,
        )

        cx = self._playbill
        values: list[QueryClaimValue] = []
        cursor: str | None = None
        while True:
            page = cx._client.query(
                cx._instance_id,
                request=QueryRequest.model_validate(
                    {
                        "kind": kind,
                        "where": [{"field": "subject_id", "in": list(ids)}],
                        "select": list(select),
                        "status": ("live", "overturned", "ineligible"),
                        "claims": True,
                        "limit": QUERY_MAX_LIMIT,
                        "cursor": cursor,
                        "at": None
                        if cursor is not None
                        else self._coordinate.model_dump(mode="json"),
                        "evaluation_time": None if cursor is not None else evaluation_time,
                    }
                ),
            )
            self._assert_current()
            if page.receipt.coordinate.model_dump(mode="json") != (
                self._coordinate.model_dump(mode="json")
            ):
                raise WorldStructureError("Claim values returned a different accepted coordinate")
            predicate_of = {
                column.name: column.predicate for column in page.columns if column.predicate
            }
            for row in page.rows:
                cells = row.get("claims") or {}
                if not isinstance(cells, dict):
                    raise WorldStructureError("Claim values returned a row with no Claim cells")
                for column, entries in cells.items():
                    if not isinstance(entries, list):
                        raise WorldStructureError("Claim values returned a malformed Claim cell")
                    values.extend(
                        QueryClaimValue(
                            **dict(QueryClaim.model_validate(entry)),
                            subject=str(row["subject"]),
                            predicate=predicate_of[column],
                        )
                        for entry in entries
                    )
            if not page.truncated:
                return values
            if page.next_cursor is None or page.next_cursor == cursor or not page.rows:
                raise WorldStructureError(
                    f"the {kind} Claim values are truncated and cannot be continued"
                )
            cursor = page.next_cursor

    def _claims_about(
        self,
        subject_address: str,
        *,
        predicate: str | None = None,
    ) -> tuple[ClaimView, ...]:
        self._assert_current()
        cached = self._claim_cache.get((subject_address, predicate))
        if cached is None and (subject_address, None) in self._claim_cache:
            cached = tuple(
                view
                for view in self._claim_cache[(subject_address, None)]
                if predicate is None or view.predicate == predicate
            )
        if cached is not None:
            return cached
        # One bounded, coordinate-pinned batch read of every live Claim about
        # the Subject (or of one predicate), walked to its last page.
        self.prefetch(
            subjects=(subject_address,), predicates=() if predicate is None else (predicate,)
        )
        return self._claim_cache[(subject_address, predicate)]

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        child = self._root.children.get(name)
        if child is None:
            spelled = ", ".join(sorted(self._root.children)) or "nothing"
            raise AttributeError(
                f"this world names no {name!r}; it names: {spelled}. Repair: refresh "
                "the connection if the vocabulary was accepted after this world was read."
            )
        return self._materialize(child)

    def __dir__(self) -> list[str]:
        return sorted({*super().__dir__(), *self._root.children})

    def __repr__(self) -> str:
        # Deliberately does not assert the coordinate: a debugger looking at a
        # stale world must still be able to see what it was.
        return (
            f"<World at {self._coordinate.git_oid} "
            f"kinds={len(self._kind_paths())} predicates={len(self._predicate_paths())}>"
        )


def _insert(root: _Node, path: str) -> _Node:
    node = root
    for segment in path.split("."):
        child = node.children.get(segment)
        if child is None:
            prefix = f"{node.path}.{segment}" if node.path else segment
            child = _Node(path=prefix)
            node.children[segment] = child
        node = child
    return node


def _replace(root: _Node, path: str, **updates: object) -> None:
    parent = root
    segments = path.split(".")
    for segment in segments[:-1]:
        parent = parent.children[segment]
    existing = parent.children[segments[-1]]
    parent.children[segments[-1]] = _Node(
        path=existing.path,
        children=existing.children,
        subject_kind=cast(bool, updates.get("subject_kind", existing.subject_kind)),
        structure=cast("ClaimTypeStructure | None", updates.get("structure", existing.structure)),
        meaning=cast("_Meaning | None", updates.get("meaning", existing.meaning)),
        identity=cast("_Identity | None", updates.get("identity", existing.identity)),
    )


def _meaning(envelope: Mapping[str, object]) -> _Meaning:
    """Read a ClaimType's v7 meaning; anything unreadable keeps the pre-v7 meaning."""

    description = envelope.get("description")
    members: list[ClaimTypeMemberDescription] = []
    raw_members = envelope.get("member_descriptions")
    for item in raw_members if isinstance(raw_members, list) else ():
        try:
            members.append(ClaimTypeMemberDescription.model_validate(item))
        except ValueError:
            continue
    role = envelope.get("default_role")
    requirement = envelope.get("evidence_requirement")
    revision = envelope.get("revision_evidence")
    return _Meaning(
        description=description if isinstance(description, str) else None,
        member_descriptions=tuple(members),
        default_role=ClaimRole(role) if role in {item.value for item in ClaimRole} else None,
        evidence_requirement=(
            cast(EvidenceRequirement, requirement)
            if requirement in {"none", "self", "captured"}
            else "self"
        ),
        revision_evidence=(
            cast(RevisionEvidence, revision)
            if revision in {"replace", "accumulate"}
            else "accumulate"
        ),
    )


def build_world(
    cx: Cruxible,
    *,
    coordinate: AcceptedCoordinate,
    claim_type_envelopes: Sequence[Mapping[str, object]],
    subject_kinds: Sequence[OrientSubjectKind] = (),
) -> World:
    """Assemble one world from the accepted ClaimType vocabulary and its SubjectKinds.

    Subject kinds come from the vocabulary rather than from the Subjects
    themselves, which is what lets `cx.world()` name every kind without reading
    a single Subject: a kind with no ClaimType admitting it is a kind nothing
    can be said about. Each kind's SubjectKind (``subject_kinds``) says how a
    new Subject of it is named, which is what ``define()`` takes.
    """

    root = _Node(path="")
    unstructured: list[str] = []
    kinds: set[str] = set()
    for envelope in claim_type_envelopes:
        lifecycle = envelope.get("lifecycle")
        if isinstance(lifecycle, Mapping) and lifecycle.get("state") == "retired":
            continue
        check = check_claim_type_structure(
            {
                "predicate": envelope.get("predicate"),
                "allowed_subject_kinds": envelope.get("allowed_subject_kinds", ()),
                "value": envelope.get("value"),
                "cardinality": envelope.get("cardinality"),
                "permitted_roles": envelope.get("permitted_roles", ()),
                "referent_sensitivity": envelope.get("referent_sensitivity", "identity"),
            }
        )
        predicate = envelope.get("predicate")
        if check.status != "valid" or check.structure is None:
            # Structure this client cannot read is daemon/client skew, not a
            # caller mistake. Naming it on the world keeps it visible instead of
            # dropping a predicate silently.
            if isinstance(predicate, str):
                unstructured.append(predicate)
            continue
        structure = check.structure
        _insert(root, structure.predicate)
        _replace(root, structure.predicate, structure=structure, meaning=_meaning(envelope))
        kinds.update(structure.allowed_subject_kinds)
        kinds.update(subject_value_kinds(structure.value))
    # A descriptor ClaimType (semantic.alias) admits the pseudo-kind
    # semantic.subject -- every Subject -- which is never a kind of its own.
    kinds.difference_update(DESCRIPTOR_KINDS)
    declared_kinds: set[str] = set()
    for subject_kind in sorted(kinds):
        if not all(_SEGMENT_RE.fullmatch(segment) for segment in subject_kind.split(".")):
            continue
        _insert(root, subject_kind)
        _replace(root, subject_kind, subject_kind=True)
        declared_kinds.add(subject_kind)
    for declared in subject_kinds:
        # A SubjectKind no accepted ClaimType admits names a kind nothing can be
        # said about: the World has no node to put it on.
        if declared.kind not in declared_kinds:
            continue
        _replace(
            root,
            declared.kind,
            identity=_Identity(
                rule=declared.rule,
                keys=tuple(declared.keys),
                unique=declared.uniqueness != "hint",
                description=declared.description,
            ),
        )
    return World(
        cx,
        coordinate=coordinate,
        root=root,
        unstructured_predicates=tuple(sorted(set(unstructured))),
    )


class _VocabularyOnly:
    """The session of a World built for its vocabulary alone: it reads nothing.

    The daemon renders the world stub from the ClaimTypes its floor index holds,
    with no client; a World over this answers names and structure, and any read
    of state fails because there is no session to read with.
    """

    def _assert_coordinate(self, coordinate: AcceptedCoordinate) -> None:
        return None


def vocabulary_world(
    *,
    coordinate: AcceptedCoordinate,
    claim_type_envelopes: Sequence[Mapping[str, object]],
    subject_kinds: Sequence[OrientSubjectKind] = (),
) -> World:
    """A World over accepted ClaimType envelopes and SubjectKinds alone, for its stub."""

    return build_world(
        cast("Cruxible", _VocabularyOnly()),
        coordinate=coordinate,
        claim_type_envelopes=claim_type_envelopes,
        subject_kinds=subject_kinds,
    )


__all__ = [
    "CLAIM_TYPE_MEMBERS",
    "KindNamespace",
    "Names",
    "SUBJECT_MEMBERS",
    "World",
    "WorldClaimType",
    "WorldDraftPin",
    "WorldNewSubject",
    "WorldNote",
    "WorldStructureError",
    "WorldSubject",
    "WorldSubjectEdit",
    "WorldWritable",
    "admit_literal",
    "build_world",
    "vocabulary_world",
]
