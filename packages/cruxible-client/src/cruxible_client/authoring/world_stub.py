"""Render one accepted world's vocabulary as a `.pyi` module stub.

A world is discovered at runtime, so an editor and a model both see `Any` where
the instance's own vocabulary is. This writes that vocabulary down as types: the
kinds it nests, every predicate, each enum member a literal schema names, and --
from each kind's SubjectKind -- the key ``define()`` takes for a new Subject.
Subjects are typed by kind (``world.<kind>["<id>"]``, iteration, ``in``), never
one attribute per Subject, so the stub depends on the vocabulary alone: its size
and its bytes move only when a ClaimType or a SubjectKind does, not with the
instance's data.

The stub's classes are CLOSED. They carry the concrete surface of the runtime
objects but do not inherit the `__getattr__` those objects use to resolve a name
discovered at runtime, because an inherited `__getattr__` is exactly what makes
a type checker accept `world.sec.vuln.sevrity` -- the misspelling the stub
exists to catch. Dynamic access stays on the runtime objects; the stub types the
names this coordinate actually accepted, and nothing else.

The stub is a read, not a pin. Its header names the digest of the vocabulary it
types, and it is byte-identical for the same vocabulary, so a regenerated stub
shows the vocabulary movement as an ordinary diff. With floor delivery on, the
daemon keeps ``.cruxible/world.pyi`` current itself: it re-renders the stub only
when an accepted generation changed a ClaimType or a SubjectKind.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING

from cruxible_client.authoring.compact_query import keyword_name
from cruxible_client.authoring.floor_apply import write_workspace_file
from cruxible_client.authoring.world import (
    CLAIM_TYPE_MEMBERS,
    WorldClaimType,
    _is_identifier,
    vocabulary_world,
)
from cruxible_client.contracts.projection import AcceptedCoordinate
from cruxible_client.contracts.shapes import (
    claim_value_kind,
    ordered_enum,
    subject_value_kinds,
    value_type_name,
)
from cruxible_client.contracts.workspace_layout import (
    WORLD_STUB_PATH,
    ensure_workspace_directory,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from cruxible_client.authoring.world import World, _Node
    from cruxible_client.contracts.orient import OrientSubjectKind
    from cruxible_client.transport.http import CruxibleClient

STUB_HEADER_TAG = "playbill-world-stub-v2"

_NAMESPACE_MEMBERS = frozenset({"define", "select", "subject_ids", "subject_kind", "where"})
_WORLD_MEMBERS = frozenset(
    {
        "claim_type",
        "coordinate",
        "describe",
        "kind",
        "kinds",
        "note",
        "predicates",
        "prefetch",
        "section",
        "stub",
        "unstructured_predicates",
        "write",
    }
)
#: ``define()`` keywords that are not fields: a field leaf spelled like one is
#: set with ``draft.set(...)`` instead.
_DEFINE_OPTIONS = frozenset({"create_new", "expect_new", "evidence", "role"})
#: ``edit()`` keywords that are not fields, as for ``define()``.
_EDIT_OPTIONS = frozenset({"based_on", "contend", "evidence", "role"})

#: ``based_on=`` on a write member: the Claims each value was judged from.
_BASED_ON_PARAMETER = (
    "    based_on: str | ClaimRef | ClaimView | WorldDraftPin"
    " | Sequence[str | ClaimRef | ClaimView | WorldDraftPin] | None = ...,"
)


def _pin_member(world: World, kind: str, returns: str) -> list[str]:
    """Type ``pin(field)`` over every field of this kind, its keys included, as runtime takes it.

    Each predicate in full, and an unambiguous leaf as it stands and as its
    escaped keyword (``keyword_name``: ``class_``, ``import_``). A leaf already
    ending in ``_`` is offered only escaped: runtime reads one trailing
    underscore as the escape (``World._write_field``).
    """

    names: set[str] = set()
    for leaf, predicates in world._leaf_map(kind).items():
        names.update(predicates)
        if len(predicates) != 1:
            continue
        if not leaf.endswith("_"):
            names.add(leaf)
        spelled = keyword_name(leaf)
        if spelled is not None:
            names.add(spelled)
    if not names:
        return []
    spelled = ", ".join(repr(name) for name in _sorted(names))
    return [
        "def pin(  # type: ignore[override]",
        f"    self, field: Literal[{spelled}] | ClaimTypeRef, /",
        f") -> {returns}: ...",
    ]


def _fields_beside(lines: Iterable[str], options: Iterable[str]) -> list[str]:
    """Field parameter lines less any a member's own keyword already spells.

    A field whose leaf is a write keyword (``role``, ``based_on``) is reached by
    its full predicate name; listing it again would repeat the parameter.
    """

    names = {option.strip().split(":", 1)[0] for option in options}
    return [line for line in lines if line.strip().split(":", 1)[0] not in names]


_STUB_IMPORTS = (
    "from collections.abc import Sequence",
    "from collections.abc import Iterator",
    "from datetime import date, datetime",
    "from typing import Literal",
    "",
    "from cruxible_client.authoring.compact_query import QueryResult",
    "from cruxible_client.authoring.sdk import ClaimView",
    "from cruxible_client.authoring.sdk_types import (",
    "    Cardinality,",
    "    ClaimRef,",
    "    ClaimRole,",
    "    ClaimTypeRef,",
    "    LiteralValue,",
    "    ReferentSensitivity,",
    "    SubjectRef,",
    ")",
    "from cruxible_client.authoring.section_evidence import AuthoredSection",
    "from cruxible_client.contracts.shapes import FieldType",
    "from cruxible_client.authoring.world import (",
    "    KindNamespace,",
    "    Names,",
    "    WorldClaimType,",
    "    WorldDraftPin,",
    "    WorldNewSubject,",
    "    WorldSubjectEdit,",
    "    WorldWritable,",
    ")",
    "from cruxible_client.contracts.claim_types import ClaimTypeMemberDescription",
    "from cruxible_client.contracts.compact_query import QueryRequest",
    "from cruxible_client.contracts.projection import AcceptedCoordinate",
    "from cruxible_client.contracts.write import (",
    "    Evidence,",
    "    WriteAccept,",
    "    WriteOutcome,",
    "    WriteRetireReason,",
    "    WriteRole,",
    ")",
)


def _encoded(path: str) -> str:
    """Return one dotted world path as an injective class-name suffix.

    A dot becomes a double underscore, which reads well -- but a segment may
    carry a double underscore of its own, and the accepted grammar admits both
    `a.b` and `a__b`, which would then claim the same class name and make the
    whole `.pyi` invalid. A path already spelling the separator is stamped with
    a digest of itself, so the readable form survives for every ordinary name
    and no two paths ever collide.
    """

    body = path.replace(".", "__")
    if "__" in path:
        body += "_" + hashlib.sha256(path.encode("utf-8")).hexdigest()[:8]
    return body


def _class_name(path: str) -> str:
    """Return the class one dotted world path resolves to as an attribute."""

    return "_W_" + _encoded(path)


def _kind_class_name(path: str) -> str:
    """Return the namespace class for a name that is also an accepted predicate."""

    return "_K_" + _encoded(path)


def _query_class_name(path: str) -> str:
    """Return the class a compact query over one accepted kind is typed as."""

    return "_Q_" + _encoded(path)


def _subject_class_name(path: str) -> str:
    """Return the class the Subjects of one accepted kind are typed as."""

    return "_S_" + _encoded(path)


def _new_class_name(path: str) -> str:
    """Return the class a new Subject's draft of one accepted kind is typed as."""

    return "_N_" + _encoded(path)


def _edit_class_name(path: str) -> str:
    """Return the class an edit of one accepted kind's Subject is typed as."""

    return "_E_" + _encoded(path)


def _sorted(values: Iterable[str]) -> list[str]:
    return sorted(values, key=lambda item: item.encode("utf-8"))


class _Body:
    """One class body, which must carry a statement even when it declares nothing."""

    def __init__(self) -> None:
        self._lines: list[str] = []
        self._statements = 0

    def declare(self, line: str) -> None:
        self._lines.append(f"    {line}")
        self._statements += 1

    def declare_lines(self, lines: list[str]) -> None:
        """Declare one statement spelled over several lines."""

        self._lines.extend(f"    {line}" for line in lines)
        self._statements += 1

    def note(self, line: str) -> None:
        self._lines.append(f"    # {line}")

    def rendered(self) -> list[str]:
        if self._statements:
            return list(self._lines)
        return [*self._lines, "    ..."]


_DOC_MEMBERS = 12
_DOC_LINE_CHARS = 120


def _escaped(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"')


def _clipped(text: str) -> str:
    return text if len(text) <= _DOC_LINE_CHARS else text[: _DOC_LINE_CHARS - 1] + "\u2026"


def _meaning_docstring(claim_type: WorldClaimType) -> list[str]:
    """The attribute docstring after a predicate leaf: its meaning, member by member.

    Empty for a predicate that describes nothing, so a world without ClaimType
    v7 descriptions renders exactly as before.
    """

    if claim_type.description is None and not claim_type.member_descriptions:
        return []
    lines = [] if claim_type.description is None else claim_type.description.splitlines()
    members = [
        _clipped(f"{item.member!r} \u2014 {' '.join(item.description.split())}")
        for item in claim_type.member_descriptions
    ]
    if members:
        if lines:
            lines.append("")
        lines.extend(members[:_DOC_MEMBERS])
        if len(members) > _DOC_MEMBERS:
            lines.append(f"... and {len(members) - _DOC_MEMBERS} more members")
    escaped = [_escaped(line) for line in lines]
    if len(escaped) == 1:
        return [f'"""{escaped[0]}"""']
    return [f'"""{escaped[0]}', *escaped[1:], '"""']


def _children(
    node: _Node, body: _Body, *, reserved: frozenset[str], world: World | None = None
) -> None:
    """Declare every child segment attribute access can actually spell.

    A segment may be a Python keyword (`dev.class`) or collide with a name the
    class already declares. Emitting one anyway produced a `.pyi` no parser would
    read -- and one such segment broke the whole file, not just its own line --
    so those are named in a comment carrying the escape that reaches them.
    """

    for child in _sorted(node.children):
        path = node.children[child].path
        if not _is_identifier(child):
            body.note(
                f"{child!r} is not a Python attribute; reach it with "
                f"world.kind({path!r}) or world.claim_type({path!r})"
            )
            continue
        if child in reserved:
            body.note(
                f"{child!r} is shadowed by a member of this class; reach it with "
                f"world.kind({path!r}) or world.claim_type({path!r})"
            )
            continue
        body.declare(f"{child}: {_class_name(path)}")
        if world is not None and node.children[child].structure is not None:
            claim_type = world.claim_type(path)
            if isinstance(claim_type, WorldClaimType):
                doc = _meaning_docstring(claim_type)
                if doc:
                    body.declare_lines(doc)


def _subject_block(world: World, node: _Node) -> list[str]:
    """Type the Subjects of one accepted kind, predicate leaf by predicate leaf."""

    lines = [f"class {_subject_class_name(node.path)}(SubjectRef):"]
    lines.append(f'    """Subjects of accepted kind {node.path}."""')
    lines.append("")
    body = _Body()
    body.declare("address: str")
    body.declare("coordinate: AcceptedCoordinate")
    body.declare("subject_kind: str")
    body.declare("subject_id: str")
    body.declare("claims: tuple[ClaimView, ...]")
    body.declare("def explain(self) -> object: ...")
    body.declare(
        "def __getitem__(self, predicate: str | ClaimTypeRef) -> tuple[ClaimView, ...]: ..."
    )
    reachable = world._predicate_leaves(node.path)
    for leaf in _sorted(reachable):
        body.declare(f"{leaf}: tuple[ClaimView, ...]")
        doc = _meaning_docstring(world.claim_type(reachable[leaf]))
        if doc:
            body.declare_lines(doc)
    _write_members(world, node.path, body)
    # edit() alone starts an empty edit; field keywords are set on it at once.
    body.declare_lines(
        [
            "def edit(",
            "    self,",
            "    /,",
            "    *,",
            "    evidence: Evidence | AuthoredSection | None = ...,",
            "    role: WriteRole | None = ...,",
            "    contend: bool = ...,",
            _BASED_ON_PARAMETER,
            *(
                line
                for line in _field_parameters(world, node.path)["one"]
                if line.strip().split(":", 1)[0] not in _EDIT_OPTIONS
            ),
            f") -> {_edit_class_name(node.path)}: ...",
        ]
    )
    for leaf, predicates in sorted(world._leaf_map(node.path).items()):
        if leaf in reachable or len(predicates) != 1:
            continue
        body.note(
            f"predicate leaf {leaf!r} is not readable as an attribute; reach it with "
            f"subject[{predicates[0]!r}]"
        )
    lines.extend(body.rendered())
    return lines


#: A date or datetime field also takes the Python value, sent as its canonical text.
_TEMPORAL_ANNOTATIONS = {"date": "str | date", "datetime": "str | datetime"}


def _write_annotation(claim_type: WorldClaimType) -> str:
    """The value one write keyword takes: an enum member is a ``Literal``."""

    object_kind = claim_value_kind(claim_type.value_type)
    if object_kind == "subject":
        return "str | SubjectRef | WorldNewSubject"
    if claim_type.members:
        return "Literal[" + ", ".join(repr(member) for member in claim_type.members) + "]"
    temporal = _TEMPORAL_ANNOTATIONS.get(claim_type.value_type.kind)
    if temporal is not None:
        return temporal
    declared = value_type_name(claim_type.value_type)
    return {"string": "str", "integer": "int", "number": "int", "boolean": "bool"}.get(
        str(declared), "str | int | bool"
    )


def _field_parameters(
    world: World, kind: str, *, skip: frozenset[str] = frozenset()
) -> dict[str, list[str]]:
    """Each write keyword of a kind, as a parameter line, by the cardinality it holds.

    A many-valued field takes one value or a sequence of them (``define()`` and
    ``add()`` add each item, in order), so its annotation admits both.
    """

    by_cardinality: dict[str, list[str]] = {"one": [], "many": []}
    for leaf, predicates in sorted(world._leaf_map(kind).items()):
        spelled = keyword_name(leaf)
        if len(predicates) != 1 or spelled is None or predicates[0] in skip:
            continue
        claim_type = world.claim_type(predicates[0])
        annotation = _write_annotation(claim_type)
        if claim_type.cardinality.value == "many":
            annotation = f"{annotation} | Sequence[{annotation}]"
        by_cardinality[claim_type.cardinality.value].append(f"    {spelled}: {annotation} = ...,")
    return by_cardinality


def _write_members(world: World, kind: str, body: _Body) -> None:
    """Type ``set`` over single-value leaves and ``add`` over many-valued ones."""

    by_cardinality = _field_parameters(world, kind)
    common = [
        "    because: str,",
        "    evidence: Evidence | AuthoredSection | None = ...,",
        "    role: WriteRole | None = ...,",
    ]
    tail = ["    dry_run: bool = ...,", "    accept: WriteAccept = ...,"]
    set_options = [*common, "    contend: bool = ...,", _BASED_ON_PARAMETER, *tail]
    body.declare_lines(
        ["def set(", "    self,", "    /,", "    *,", *set_options]
        + _fields_beside(by_cardinality["one"], set_options)
        + [") -> WriteOutcome: ..."]
    )
    add_options = [*common, "    expect_absent: bool = ...,", _BASED_ON_PARAMETER, *tail]
    body.declare_lines(
        ["def add(", "    self,", "    /,", "    *,", *add_options]
        + _fields_beside(by_cardinality["many"], add_options)
        + [") -> WriteOutcome: ..."]
    )
    body.declare_lines(
        [
            "def retire(",
            "    self,",
            "    field: str | ClaimTypeRef,",
            "    /,",
            "    *,",
            "    because: str,",
            "    reason: WriteRetireReason = ...,",
            *tail,
            ") -> WriteOutcome: ...",
        ]
    )


_SEND_MEMBER = [
    "def write(",
    "    self, *, because: str, dry_run: bool = ..., accept: WriteAccept = ...",
    ") -> WriteOutcome: ...",
]


def _edit_block(world: World, node: _Node) -> list[str]:
    """Type ``subject.edit()``: the same changes as ``set``/``add``/``retire``, sent later."""

    edit = _edit_class_name(node.path)
    lines = [f"class {edit}(WorldSubjectEdit):"]
    lines.append(f'    """Changes to one Subject of accepted kind {node.path}, sent by write()."""')
    lines.append("")
    body = _Body()
    by_cardinality = _field_parameters(world, node.path)
    common = [
        "    evidence: Evidence | AuthoredSection | None = ...,",
        "    role: WriteRole | None = ...,",
    ]
    # ``address`` is the runtime edit's own.
    set_options = [*common, "    contend: bool = ...,", _BASED_ON_PARAMETER]
    body.declare_lines(
        ["def set(  # type: ignore[override]", "    self,", "    /,", "    *,", *set_options]
        + [*_fields_beside(by_cardinality["one"], set_options), f") -> {edit}: ..."]
    )
    add_options = [*common, "    expect_absent: bool = ...,", _BASED_ON_PARAMETER]
    body.declare_lines(
        ["def add(  # type: ignore[override]", "    self,", "    /,", "    *,", *add_options]
        + [*_fields_beside(by_cardinality["many"], add_options), f") -> {edit}: ..."]
    )
    body.declare_lines(
        [
            "def retire(",
            "    self, field: str | ClaimTypeRef, /, *, reason: WriteRetireReason = ...",
            f") -> {edit}: ...",
        ]
    )
    pin = _pin_member(world, node.path, "str")
    if pin:
        body.declare_lines(pin)
    body.declare_lines(_SEND_MEMBER)
    lines.extend(body.rendered())
    return lines


def _new_block(world: World, node: _Node) -> list[str]:
    """Type a new Subject's draft: ``define()`` returns it; ``set``/``add`` extend it."""

    draft = _new_class_name(node.path)
    lines = [f"class {draft}(WorldNewSubject):"]
    lines.append(f'    """A new Subject of accepted kind {node.path}, drafted by define()."""')
    lines.append("")
    body = _Body()
    # The key is the creation's to write: a draft takes every other field.
    keys = frozenset(() if node.identity is None else node.identity.keys)
    by_cardinality = _field_parameters(world, node.path, skip=keys)
    common = [
        "    evidence: Evidence | AuthoredSection | None = ...,",
        "    role: WriteRole | None = ...,",
    ]
    # ``subject_kind`` and ``address`` are the runtime draft's own.
    options = [*common, _BASED_ON_PARAMETER]
    body.declare_lines(
        ["def set(  # type: ignore[override]", "    self,", "    /,", "    *,", *options]
        + [*_fields_beside(by_cardinality["one"], options), f") -> {draft}: ..."]
    )
    body.declare_lines(
        ["def add(  # type: ignore[override]", "    self,", "    /,", "    *,", *options]
        + [*_fields_beside(by_cardinality["many"], options), f") -> {draft}: ..."]
    )
    pin = _pin_member(world, node.path, "WorldDraftPin")
    if pin:
        body.declare_lines(pin)
    body.declare_lines(_SEND_MEMBER)
    lines.extend(body.rendered())
    return lines


def _define_member(world: World, node: _Node, body: _Body) -> None:
    """Type ``define()`` by the kind's SubjectKind: its key, then every field as a keyword.

    A kind no live SubjectKind declares has no ``define()``: no new Subject of
    it can be created until one is authored.
    """

    identity = node.identity
    if identity is None:
        body.note(
            f"no live SubjectKind declares {node.path}, so it has no define(); "
            "`cruxible authoring example subject-kind` prints one"
        )
        return
    keys = set(identity.keys)
    fields = _field_parameters(world, node.path, skip=frozenset(keys))
    parameters = [
        line
        for line in (*fields["one"], *fields["many"])
        if line.strip().split(":", 1)[0] not in _DEFINE_OPTIONS
    ]
    key_lines: list[str] = []
    for word, predicate in identity.key_words().items():
        key_node = world._node_at(predicate)
        annotation = (
            _write_annotation(world.claim_type(predicate))
            if key_node is not None and key_node.structure is not None
            else "str | int | bool"
        )
        key_lines.append(f"    {word}: {annotation},")
    options = [] if identity.rule == "minted" else ["    expect_new: bool = ...,"]
    if identity.rule == "keys" and not identity.unique:
        options.insert(0, "    create_new: bool = ...,")
    options += [
        "    evidence: Evidence | AuthoredSection | None = ...,",
        "    role: WriteRole | None = ...,",
    ]
    # One key is positional or by its leaf; a composite key's parts are keywords.
    positional = key_lines if len(identity.keys) == 1 else []
    keywords = [
        *([] if positional else key_lines),
        *options,
        *sorted(parameters),
    ]
    body.declare_lines(
        ["def define(", "    self,", *positional, *(["    *,", *keywords] if keywords else [])]
        + [f") -> {_new_class_name(node.path)}: ..."]
    )


def _namespace_block(world: World, node: _Node, *, class_name: str) -> list[str]:
    lines = [f"class {class_name}:"]
    lines.append(f'    """{node.path}"""')
    lines.append("")
    body = _Body()
    if node.subject_kind:
        subject = _subject_class_name(node.path)
        body.declare("subject_kind: str")
        body.declare("subject_ids: tuple[str, ...]")
        _define_member(world, node, body)
        body.declare(f"def __getitem__(self, subject_id: str) -> {subject}: ...")
        body.declare("def __contains__(self, subject_id: object) -> bool: ...")
        body.declare(f"def __iter__(self) -> Iterator[{subject}]: ...")
        body.declare("def __len__(self) -> int: ...")
        _query_members(world, node.path, body, include_run=False)
    else:
        body.declare("subject_kind: None")
    # Subjects are reached by id (`__getitem__`), never as attributes: one
    # attribute per Subject made the stub grow, and change, with the data.
    _children(node, body, reserved=_NAMESPACE_MEMBERS, world=world)
    lines.extend(body.rendered())
    return lines


_ORDERED_OPERATORS = ("lt", "lte", "gt", "gte")


def _value_annotation(claim_type: WorldClaimType) -> tuple[str, tuple[str, ...]]:
    """The keyword value type of one predicate and the operators that apply to it.

    Mirrors the daemon's value checks, so a filter the stub accepts is one the
    daemon evaluates, and an enum member outside the schema is a type error.
    """

    object_kind = claim_value_kind(claim_type.value_type)
    if object_kind == "subject":
        return "str | SubjectRef", ("eq", "ne", "in", "exists", "contains")
    members = claim_type.members
    if members:
        spelled = ", ".join(repr(member) for member in members)
        if ordered_enum(claim_type.value_type) is not None:
            # An ordered enum also compares by declared rank.
            return f"Literal[{spelled}]", (
                "eq",
                "ne",
                *_ORDERED_OPERATORS,
                "in",
                "exists",
                "contains",
            )
        return f"Literal[{spelled}]", ("eq", "ne", "in", "exists", "contains")
    declared = value_type_name(claim_type.value_type)
    if declared == "string":
        annotation = _TEMPORAL_ANNOTATIONS.get(claim_type.value_type.kind, "str")
        return annotation, ("eq", "ne", *_ORDERED_OPERATORS, "in", "exists", "contains")
    if declared == "integer":
        return "int", ("eq", "ne", *_ORDERED_OPERATORS, "in", "exists")
    if declared == "number":
        return "int | str", ("eq", "ne", *_ORDERED_OPERATORS, "in", "exists")
    if declared == "boolean":
        return "bool", ("eq", "ne", "in", "exists")
    return "str | int | bool", ("eq", "ne", "in", "exists")


def _filter_parameters(world: World, kind: str) -> tuple[list[str], list[str]]:
    """Keyword filters and selectable field names for one kind, deterministically.

    A leaf spelled with the documented escape (`keyword_name`: `self_`,
    `class_`, `status__ne_`) never repeats the `self` parameter or collides
    with another leaf's operator-suffixed keyword.
    """

    parameters: list[str] = []
    fields: list[str] = ["subject_id", "last_changed"]
    for leaf, predicates in sorted(world._leaf_map(kind).items()):
        fields.extend(predicates)
        spelled = keyword_name(leaf)
        if len(predicates) != 1 or spelled is None or leaf in {"subject_id", "last_changed"}:
            continue
        fields.append(leaf)
        annotation, operators = _value_annotation(world.claim_type(predicates[0]))
        for operator in operators:
            name = spelled if operator == "eq" else f"{spelled}__{operator}"
            if operator == "in":
                value = f"Sequence[{annotation}]"
            elif operator == "exists":
                value = "bool"
            elif operator == "contains":
                value = "str"
            else:
                value = annotation
            parameters.append(f"{name}: {value} | None = ...,")
    for operator in ("eq", "ne", *_ORDERED_OPERATORS, "in", "contains"):
        name = "subject_id" if operator == "eq" else f"subject_id__{operator}"
        value = "Sequence[str]" if operator == "in" else "str"
        parameters.append(f"{name}: {value} | None = ...,")
    # The generation the Subject last changed in (shell or any Claim about it).
    for operator in ("eq", "ne", *_ORDERED_OPERATORS, "in"):
        name = "last_changed" if operator == "eq" else f"last_changed__{operator}"
        value = "Sequence[int]" if operator == "in" else "int"
        parameters.append(f"{name}: {value} | None = ...,")
    return parameters, sorted(set(fields), key=lambda item: item.encode("utf-8"))


def _query_members(world: World, kind: str, body: _Body, *, include_run: bool) -> None:
    query = _query_class_name(kind)
    parameters, fields = _filter_parameters(world, kind)
    body.declare_lines(
        ["def where(", "    self,", "    *,", *(f"    {item}" for item in parameters)]
        + [f") -> {query}: ..."]
    )
    spelled = ", ".join(f'"{name}"' for name in fields)
    body.declare_lines(
        ["def select(", f"    self, *fields: Literal[{spelled}]", f") -> {query}: ..."]
    )
    if include_run:
        body.declare(f"def order_by(self, *fields: str) -> {query}: ...")
        body.declare(f"def limit(self, count: int) -> {query}: ...")
        body.declare("def request(self) -> QueryRequest: ...")
        body.declare("def run(self) -> QueryResult: ...")
        body.declare("def __iter__(self) -> Iterator[dict[str, object]]: ...")


def _query_block(world: World, node: _Node) -> list[str]:
    """Type the compact query over one accepted kind, filter by filter."""

    lines = [f"class {_query_class_name(node.path)}:"]
    lines.append(f'    """A compact query over accepted kind {node.path}."""')
    lines.append("")
    body = _Body()
    _query_members(world, node.path, body, include_run=True)
    lines.extend(body.rendered())
    return lines


def _predicate_block(world: World, node: _Node) -> list[str]:
    claim_type = world.claim_type(node.path)
    assert isinstance(claim_type, WorldClaimType)
    lines = [f"class {_class_name(node.path)}(ClaimTypeRef):"]
    lines.append(f'    """{node.path}"""')
    lines.append("")
    lines.append(
        f"    # object_kind={claim_value_kind(claim_type.value_type)}"
        f" cardinality={claim_type.cardinality.value}"
        f" referent_sensitivity={claim_type.referent_sensitivity.value}"
    )
    lines.append(
        "    # permitted_roles=" + ",".join(role.value for role in claim_type.permitted_roles)
    )
    lines.append("    # allowed_subject_kinds=" + ",".join(claim_type.allowed_subject_kinds))
    if ordered_enum(claim_type.value_type) is not None:
        lines.append("    # ordered=true (members in ascending rank)")
    if subject_value_kinds(claim_type.value_type):
        lines.append(
            "    # subject_value_kinds=" + ",".join(subject_value_kinds(claim_type.value_type))
        )
    body = _Body()
    body.declare("address: str")
    body.declare("coordinate: AcceptedCoordinate")
    body.declare("predicate: str")
    body.declare("value_type: FieldType")
    body.declare("cardinality: Cardinality")
    body.declare("allowed_subject_kinds: tuple[str, ...]")
    body.declare("permitted_roles: tuple[ClaimRole, ...]")
    body.declare("referent_sensitivity: ReferentSensitivity")
    body.declare("members: tuple[str, ...]")
    body.declare("description: str | None")
    body.declare("member_descriptions: tuple[ClaimTypeMemberDescription, ...]")
    body.declare("default_role: ClaimRole | None")
    body.declare('evidence_requirement: Literal["none", "self", "captured"]')
    body.declare('revision_evidence: Literal["replace", "accumulate"]')
    body.declare("def __call__(self, value: object) -> LiteralValue: ...")
    if node.subject_kind:
        body.declare(f"as_kind: {_kind_class_name(node.path)}")
        body.declare(
            f"def __getitem__(self, subject_id: str) -> {_subject_class_name(node.path)}: ..."
        )
    _children(node, body, reserved=CLAIM_TYPE_MEMBERS, world=world)
    leaf = node.path.rsplit(".", 1)[-1]
    for member in _sorted(claim_type.members):
        if member in node.children:
            continue
        if member in CLAIM_TYPE_MEMBERS:
            body.note(
                f"enum member {member!r} is shadowed by this ClaimType's own structure; "
                f"mint it with {leaf}({member!r})"
            )
            continue
        if not _is_identifier(member):
            body.note(
                f"enum member {member!r} is not a Python attribute; mint it with {leaf}({member!r})"
            )
            continue
        body.declare(f"{member}: LiteralValue")
    lines.extend(body.rendered())
    return lines


def _blocks(world: World, node: _Node) -> list[list[str]]:
    """Emit every descendant block, children before the parent that names them."""

    blocks: list[list[str]] = []
    for name in _sorted(node.children):
        blocks.extend(_blocks(world, node.children[name]))
    if not node.path:
        return blocks
    if node.subject_kind:
        blocks.append(_subject_block(world, node))
        blocks.append(_edit_block(world, node))
        if node.identity is not None:
            blocks.append(_new_block(world, node))
        blocks.append(_query_block(world, node))
    if node.structure is not None:
        if node.subject_kind:
            blocks.append(_namespace_block(world, node, class_name=_kind_class_name(node.path)))
        blocks.append(_predicate_block(world, node))
    else:
        blocks.append(_namespace_block(world, node, class_name=_class_name(node.path)))
    return blocks


def render_world_stub(world: World) -> str:
    """Return the `.pyi` source for one world's vocabulary, byte-identical per vocabulary."""

    lines = [*_STUB_IMPORTS, ""]
    for block in _blocks(world, world._root):
        lines.extend(block)
        lines.append("")
    lines.append("class World:")
    lines.append('    """The accepted vocabulary at the coordinate in this header."""')
    lines.append("")
    body = _Body()
    body.declare("coordinate: AcceptedCoordinate")
    body.declare("kinds: Names")
    body.declare("predicates: Names")
    body.declare("unstructured_predicates: tuple[str, ...]")
    body.declare("def describe(self) -> str: ...")
    body.declare("def claim_type(self, predicate: str) -> WorldClaimType: ...")
    body.declare("def kind(self, subject_kind: str) -> KindNamespace: ...")
    body.declare("def stub(self) -> str: ...")
    body.declare(
        "def prefetch(self, *, subjects: Sequence[str | SubjectRef], "
        "predicates: Sequence[str | ClaimTypeRef] = (), page_size: int = 128, "
        "max_claims: int = 4096) -> tuple[ClaimView, ...]: ..."
    )
    body.declare_lines(
        [
            "def write(",
            "    self,",
            "    *items: WorldWritable,",
            "    because: str,",
            "    dry_run: bool = ...,",
            "    accept: WriteAccept = ...,",
            ") -> WriteOutcome: ...",
        ]
    )
    body.declare_lines(
        [
            "def section(",
            "    self,",
            "    file: str,",
            "    heading_path: tuple[str, ...] | None = ...,",
            "    *,",
            "    text: str | None = ...,",
            "    heading: str | None = ...,",
            "    body: str = ...,",
            "    under: str | tuple[str, ...] | None = ...,",
            "    replace: bool = ...,",
            "    expect: str | None = ...,",
            ") -> AuthoredSection: ...",
        ]
    )
    body.declare_lines(
        [
            "def note(",
            "    self,",
            "    file: str,",
            "    *,",
            "    text: str,",
            "    about: Sequence[str | SubjectRef],",
            "    because: str,",
            "    under: str | tuple[str, ...] | None = ...,",
            "    heading: str | None = ...,",
            "    dry_run: bool = ...,",
            "    accept: WriteAccept = ...,",
            ") -> WriteOutcome: ...",
        ]
    )
    _children(world._root, body, reserved=_WORLD_MEMBERS)
    lines.extend(body.rendered())
    lines.append("")
    rendered = "\n".join(lines)
    digest = "sha256:" + hashlib.sha256(rendered.encode("utf-8")).hexdigest()
    header = [
        f"# {STUB_HEADER_TAG}: generated by `cruxible stub` (floor delivery keeps",
        f"# {WORLD_STUB_PATH} current).",
        f"# Vocabulary digest: {digest}",
        "# The stub types the accepted vocabulary -- kinds, predicates, enum members,",
        "# the keys define() takes -- and nothing else: it changes exactly when a",
        "# ClaimType or a SubjectKind does. Subjects are typed by kind",
        '# (world.<kind>["<id>"]), never one attribute per Subject.',
        "#",
        "# These classes are closed: a name the vocabulary did not accept is a type",
        "# error, not `Any`. Bind the runtime object to them once --",
        '#   world = cast("World", cx.world())',
        "# -- and every kind, predicate and enum member below is checked.",
        "#",
        "# Query many Subjects of a kind in one call (avoid per-Subject loops):",
        "#   rows = world.<kind>.where(...).select(...).run().rows",
        "",
    ]
    return "\n".join(header) + "\n" + rendered


def render_world_stub_for(
    client: CruxibleClient,
    instance_id: str,
    *,
    workspace: str | Path,
) -> str:
    """Render the `.pyi` for one instance's accepted world over an open client.

    The sanctioned entry point for a caller that holds a client rather than a
    `Cruxible` -- the CLI leaf, and anything else outside this package -- so no
    caller has to reach for a private constructor. The workspace is only the
    root a relative source selection would resolve against; this reads nothing
    from it, so a directory with no Cruxible workspace is fine.
    """

    from cruxible_client.authoring.sdk import Cruxible

    return (
        Cruxible._from_client(
            client,
            instance_id=instance_id,
            workspace=Path(workspace),
        )
        .world()
        .stub()
    )


def stub_vocabulary_digest(rendered: str) -> str | None:
    """The vocabulary digest a rendered stub's header names, or None for no stub."""

    prefix = "# Vocabulary digest: "
    for line in rendered.splitlines()[:4]:
        if line.startswith(prefix):
            return line[len(prefix) :].strip()
    return None


def render_vocabulary_stub(
    claim_type_envelopes: Iterable[Mapping[str, object]],
    *,
    coordinate: AcceptedCoordinate,
    subject_kinds: Iterable[OrientSubjectKind] = (),
) -> str:
    """Render the stub from accepted ClaimType envelopes and SubjectKinds, with no session.

    The daemon's floor delivery calls this with the ClaimTypes its floor index
    already holds and the live SubjectKinds of its projection; it renders the
    same bytes `cruxible stub` does for the same vocabulary. ``coordinate`` only
    stamps the transient World; the stub does not carry it.
    """

    return render_world_stub(
        vocabulary_world(
            coordinate=coordinate,
            claim_type_envelopes=tuple(claim_type_envelopes),
            subject_kinds=tuple(subject_kinds),
        )
    )


def write_world_stub(workspace: Path, rendered: str) -> bool:
    """Write the stub to the workspace's ``.cruxible/world.pyi``; False when already so.

    The floor's own write: no path component is followed through a link, and
    the bytes land by a staged file renamed over the old one.
    """

    root = ensure_workspace_directory(Path(workspace).expanduser().resolve())
    return write_workspace_file(root, WORLD_STUB_PATH, rendered.encode("utf-8"))


__all__ = [
    "STUB_HEADER_TAG",
    "render_vocabulary_stub",
    "render_world_stub",
    "render_world_stub_for",
    "stub_vocabulary_digest",
    "write_world_stub",
]
