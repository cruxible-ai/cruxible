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
#: ``edit()`` and ``edit.set()`` keywords that are not fields.
_EDIT_OPTIONS = frozenset({"based_on", "contend", "evidence", "role"})
_SET_OPTIONS = frozenset(
    {"because", "evidence", "role", "contend", "based_on", "dry_run", "accept"}
)
_ADD_OPTIONS = frozenset(
    {"because", "evidence", "role", "expect_absent", "based_on", "dry_run", "accept"}
)
_EDIT_ADD_OPTIONS = frozenset({"evidence", "role", "expect_absent", "based_on"})
_NEW_OPTIONS = frozenset({"evidence", "role", "based_on"})
#: Union of every write-method option keyword; fields colliding with any of
#: these stay out of shared TypedDicts and are emitted explicitly where free.
_ALL_WRITE_OPTIONS = (
    _DEFINE_OPTIONS | _EDIT_OPTIONS | _SET_OPTIONS | _ADD_OPTIONS | _EDIT_ADD_OPTIONS | _NEW_OPTIONS
)


def _pin_names(world: World, kind: str) -> list[str]:
    """Every ``pin(field)`` spelling runtime accepts for this kind, deterministically."""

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
    return _sorted(names)


_STUB_IMPORTS = (
    "from collections.abc import Iterator, Sequence",
    "from datetime import date, datetime",
    "from typing import Literal, Self, TypeAlias, TypedDict, Unpack",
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
    "from cruxible_client.contracts.shapes import FieldType",
    "from cruxible_client.contracts.write import (",
    "    Evidence,",
    "    WriteAccept,",
    "    WriteOutcome,",
    "    WriteRetireReason,",
    "    WriteRole,",
    ")",
)

_STUB_PREAMBLE = (
    "_Ev: TypeAlias = Evidence | AuthoredSection | None",
    "_BasedOn: TypeAlias = str | ClaimRef | ClaimView | WorldDraftPin"
    " | Sequence[str | ClaimRef | ClaimView | WorldDraftPin] | None",
    "_SubjVal: TypeAlias = str | SubjectRef | WorldNewSubject",
    "_SubjMany: TypeAlias = _SubjVal | Sequence[_SubjVal]",
    "_SubjFilter: TypeAlias = str | SubjectRef",
    '_BaseSel: TypeAlias = Literal["last_changed", "subject_id"]',
    "",
    "class _NewOpts(TypedDict, total=False):",
    "    evidence: _Ev; role: WriteRole | None; based_on: _BasedOn",
    "class _EditSetOpts(_NewOpts, total=False):",
    "    contend: bool",
    "class _EditAddOpts(_NewOpts, total=False):",
    "    expect_absent: bool",
    "class _RunOpts(TypedDict, total=False):",
    "    dry_run: bool; accept: WriteAccept",
    "class _SetOpts(_EditSetOpts, _RunOpts, total=False): ...",
    "class _AddOpts(_EditAddOpts, _RunOpts, total=False): ...",
    "",
    "class _ClaimType(ClaimTypeRef):",
    "    address: str",
    "    coordinate: AcceptedCoordinate",
    "    predicate: str",
    "    value_type: FieldType",
    "    cardinality: Cardinality",
    "    allowed_subject_kinds: tuple[str, ...]",
    "    permitted_roles: tuple[ClaimRole, ...]",
    "    referent_sensitivity: ReferentSensitivity",
    "    members: tuple[str, ...]",
    "    description: str | None",
    "    member_descriptions: tuple[ClaimTypeMemberDescription, ...]",
    "    default_role: ClaimRole | None",
    '    evidence_requirement: Literal["none", "self", "captured"]',
    '    revision_evidence: Literal["replace", "accumulate"]',
    "    def __call__(self, value: object) -> LiteralValue: ...",
    "",
    "class _Subject(SubjectRef):",
    "    address: str",
    "    coordinate: AcceptedCoordinate",
    "    subject_kind: str",
    "    subject_id: str",
    "    claims: tuple[ClaimView, ...]",
    "    def explain(self) -> object: ...",
    "    def __getitem__(self, predicate: str | ClaimTypeRef) -> tuple[ClaimView, ...]: ...",
    "    def set(self, /, *, because: str, **f: Unpack[_SetOpts]) -> WriteOutcome: ...",
    "    def add(self, /, *, because: str, **f: Unpack[_AddOpts]) -> WriteOutcome: ...",
    "    def retire(self, field: str | ClaimTypeRef, /, *, because: str,"
    " reason: WriteRetireReason = ..., dry_run: bool = ...,"
    " accept: WriteAccept = ...) -> WriteOutcome: ...",
    "",
    "class _Edit(WorldSubjectEdit):",
    "    def set(self, /, **f: Unpack[_EditSetOpts]) -> Self: ...  # type: ignore[override]",
    "    def add(self, /, **f: Unpack[_EditAddOpts]) -> Self: ...  # type: ignore[override]",
    "    def retire(self, field: str | ClaimTypeRef, /, *,"
    " reason: WriteRetireReason = ...) -> Self: ...",
    "    def write(self, *, because: str, dry_run: bool = ...,"
    " accept: WriteAccept = ...) -> WriteOutcome: ...",
    "",
    "class _New(WorldNewSubject):",
    "    def set(self, /, **f: Unpack[_NewOpts]) -> Self: ...  # type: ignore[override]",
    "    def add(self, /, **f: Unpack[_NewOpts]) -> Self: ...  # type: ignore[override]",
    "    def write(self, *, because: str, dry_run: bool = ...,"
    " accept: WriteAccept = ...) -> WriteOutcome: ...",
    "",
    "class _Query:",
    "    def order_by(self, *fields: str) -> Self: ...",
    "    def limit(self, count: int) -> Self: ...",
    "    def request(self) -> QueryRequest: ...",
    "    def run(self) -> QueryResult: ...",
    "    def __iter__(self) -> Iterator[dict[str, object]]: ...",
    "",
    "class _Kind:",
    "    subject_kind: str",
    "    subject_ids: tuple[str, ...]",
    "    def __contains__(self, subject_id: object) -> bool: ...",
    "    def __len__(self) -> int: ...",
    "",
    "class _BaseWhere(TypedDict, total=False):",
    "    subject_id: str | None; subject_id__ne: str | None; subject_id__lt: str | None;"
    " subject_id__lte: str | None; subject_id__gt: str | None; subject_id__gte: str | None;"
    " subject_id__in: Sequence[str] | None; subject_id__contains: str | None",
    "    last_changed: int | None; last_changed__ne: int | None; last_changed__lt: int | None;"
    " last_changed__lte: int | None; last_changed__gt: int | None; last_changed__gte: int | None;"
    " last_changed__in: Sequence[int] | None",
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


def _filter_mixin_name(path: str) -> str:
    """Return the shared where/select mixin inherited by a kind and its query."""

    return "_F_" + _encoded(path)


def _where_dict_name(path: str) -> str:
    """Return the TypedDict carrying one kind's keyword filter parameters."""

    return "_Where_" + _encoded(path)


def _subject_class_name(path: str) -> str:
    """Return the class the Subjects of one accepted kind are typed as."""

    return "_S_" + _encoded(path)


def _new_class_name(path: str) -> str:
    """Return the class a new Subject's draft of one accepted kind is typed as."""

    return "_N_" + _encoded(path)


def _edit_class_name(path: str) -> str:
    """Return the class an edit of one accepted kind's Subject is typed as."""

    return "_E_" + _encoded(path)


def _enum_alias_name(predicate: str) -> str:
    """Return the module-level Literal alias name for an enum ClaimType."""

    return "_L_" + _encoded(predicate)


def _pin_alias_name(path: str) -> str:
    """Return the module-level Literal alias name for one kind's ``pin()`` fields."""

    return "_P_" + _encoded(path)


def _sorted(values: Iterable[str]) -> list[str]:
    return sorted(values, key=lambda item: item.encode("utf-8"))


def _needs_predicate_class(world: World, node: _Node) -> bool:
    """Whether a predicate node declares anything beyond ``_ClaimType``."""

    if node.subject_kind or node.children:
        return True
    claim_type = world.claim_type(node.path)
    return bool(claim_type.members)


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
        child_node = node.children[child]
        path = child_node.path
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
        if (
            world is not None
            and child_node.structure is not None
            and not _needs_predicate_class(world, child_node)
        ):
            target = "_ClaimType"
        else:
            target = _class_name(path)
        body.declare(f"{child}: {target}")


#: A date or datetime field also takes the Python value, sent as its canonical text.
_TEMPORAL_ANNOTATIONS = {"date": "str | date", "datetime": "str | datetime"}


def _enum_aliases(world: World) -> list[str]:
    """Module-level ``Literal`` aliases for every enum ClaimType, deterministically."""

    lines: list[str] = []
    for predicate in _sorted(world.predicates):
        claim_type = world.claim_type(predicate)
        if not claim_type.members:
            continue
        spelled = ", ".join(repr(member) for member in claim_type.members)
        lines.append(f"{_enum_alias_name(predicate)}: TypeAlias = Literal[{spelled}]")
    return lines


def _write_annotation(claim_type: WorldClaimType) -> str:
    """The value one write keyword takes: an enum member is its ``Literal`` alias."""

    object_kind = claim_value_kind(claim_type.value_type)
    if object_kind == "subject":
        return "_SubjVal"
    if claim_type.members:
        return _enum_alias_name(claim_type.predicate)
    temporal = _TEMPORAL_ANNOTATIONS.get(claim_type.value_type.kind)
    if temporal is not None:
        return temporal
    declared = value_type_name(claim_type.value_type)
    return {"string": "str", "integer": "int", "number": "int", "boolean": "bool"}.get(
        str(declared), "str | int | bool"
    )


def _many_annotation(claim_type: WorldClaimType) -> str:
    """Annotation for a many-valued write field (one item or a sequence)."""

    if claim_value_kind(claim_type.value_type) == "subject":
        return "_SubjMany"
    item = _write_annotation(claim_type)
    return f"{item} | Sequence[{item}]"


def _field_entries(
    world: World, kind: str, *, skip: frozenset[str] = frozenset()
) -> dict[str, list[tuple[str, str]]]:
    """Each write keyword of a kind as ``(name, annotation)``, grouped by cardinality."""

    by_cardinality: dict[str, list[tuple[str, str]]] = {"one": [], "many": []}
    for leaf, predicates in sorted(world._leaf_map(kind).items()):
        spelled = keyword_name(leaf)
        if len(predicates) != 1 or spelled is None or predicates[0] in skip:
            continue
        claim_type = world.claim_type(predicates[0])
        if claim_type.cardinality.value == "many":
            annotation = _many_annotation(claim_type)
        else:
            annotation = _write_annotation(claim_type)
        by_cardinality[claim_type.cardinality.value].append((spelled, annotation))
    return by_cardinality


def _split_write_entries(
    entries: list[tuple[str, str]],
) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """Split field entries into TypedDict-safe entries and write-option-colliding entries."""

    safe: list[tuple[str, str]] = []
    colliding: list[tuple[str, str]] = []
    for name, annotation in entries:
        if name in _ALL_WRITE_OPTIONS:
            colliding.append((name, annotation))
        else:
            safe.append((name, annotation))
    return safe, colliding


def _extra_params(entries: list[tuple[str, str]], forbidden: frozenset[str]) -> list[str]:
    """Explicit optional keyword parameters for entries that do not collide with ``forbidden``."""

    return [f"{name}: {annotation} = ..." for name, annotation in entries if name not in forbidden]


def _typed_dict_block(
    name: str, bases: tuple[str, ...], fields: Iterable[tuple[str, str]]
) -> list[str]:
    base_list = ", ".join((*bases, "TypedDict") if not bases else bases)
    header = f"class {name}({base_list}, total=False):"
    items = [f"{field_name}: {annotation}" for field_name, annotation in fields]
    if not items:
        return [f"{header} ..."]
    return [header, f"    {'; '.join(items)}"]


class _KindSchema:
    """Shared TypedDict names, pin alias, and colliding extras for one Subject kind."""

    def __init__(self, world: World, node: _Node) -> None:
        self.kind = node.path
        enc = _encoded(node.path)
        keys = frozenset(() if node.identity is None else node.identity.keys)
        all_fields = _field_entries(world, node.path)
        non_key_fields = _field_entries(world, node.path, skip=keys)

        one_non_key, one_non_key_extra = _split_write_entries(non_key_fields["one"])
        one_all, one_all_extra = _split_write_entries(all_fields["one"])
        one_key_only = [item for item in one_all if item not in one_non_key]

        many_non_key, many_non_key_extra = _split_write_entries(non_key_fields["many"])
        many_all, many_all_extra = _split_write_entries(all_fields["many"])
        many_key_only = [item for item in many_all if item not in many_non_key]

        self.one_extra_all = one_all_extra
        self.one_extra_non_key = one_non_key_extra
        self.many_extra_all = many_all_extra
        self.many_extra_non_key = many_non_key_extra

        self.blocks: list[list[str]] = []
        # Pure field TypedDicts (no write options) feed define() and option-bearing dicts.
        one_pure: str | None = None
        many_pure: str | None = None
        self.new_set_td: str | None = None
        self.edit_set_td: str | None = None
        self.subj_set_td: str | None = None
        self.new_add_td: str | None = None
        self.edit_add_td: str | None = None
        self.subj_add_td: str | None = None
        self.def_td: str | None = None

        if one_non_key:
            one_pure = f"_One_{enc}"
            self.blocks.append(_typed_dict_block(one_pure, (), one_non_key))
            if node.identity is not None:
                self.new_set_td = f"_N1_{enc}"
                self.blocks.append(_typed_dict_block(self.new_set_td, (one_pure, "_NewOpts"), ()))
        if one_non_key or one_key_only:
            self.edit_set_td = f"_E1_{enc}"
            bases = (one_pure, "_EditSetOpts") if one_pure else ("_EditSetOpts",)
            self.blocks.append(_typed_dict_block(self.edit_set_td, bases, one_key_only))
            self.subj_set_td = f"_S1_{enc}"
            self.blocks.append(
                _typed_dict_block(self.subj_set_td, (self.edit_set_td, "_RunOpts"), ())
            )

        if many_non_key:
            many_pure = f"_Many_{enc}"
            self.blocks.append(_typed_dict_block(many_pure, (), many_non_key))
            if node.identity is not None:
                self.new_add_td = f"_NM_{enc}"
                self.blocks.append(_typed_dict_block(self.new_add_td, (many_pure, "_NewOpts"), ()))
        if many_non_key or many_key_only:
            self.edit_add_td = f"_EM_{enc}"
            bases = (many_pure, "_EditAddOpts") if many_pure else ("_EditAddOpts",)
            self.blocks.append(_typed_dict_block(self.edit_add_td, bases, many_key_only))
            self.subj_add_td = f"_SM_{enc}"
            self.blocks.append(
                _typed_dict_block(self.subj_add_td, (self.edit_add_td, "_RunOpts"), ())
            )

        if node.identity is not None:
            if one_pure and many_pure:
                self.def_td = f"_Def_{enc}"
                self.blocks.append(_typed_dict_block(self.def_td, (one_pure, many_pure), ()))
            else:
                self.def_td = one_pure or many_pure

        self.pin_names = _pin_names(world, node.path)
        self.pin_alias: str | None = None
        self.pin_type: str | None = None
        if self.pin_names:
            spelled = ", ".join(repr(name) for name in self.pin_names)
            alias = _pin_alias_name(node.path)
            self.blocks.append([f"{alias}: TypeAlias = Literal[{spelled}]"])
            self.pin_alias = alias
            self.pin_type = alias


def _unpack_method(
    name: str,
    prefix: list[str],
    *,
    extras: list[str],
    unpack_td: str,
    returns: str,
    override: bool = False,
) -> str:
    params = [*prefix, *extras, f"**f: Unpack[{unpack_td}]"]
    suffix = "  # type: ignore[override]" if override else ""
    return f"def {name}({', '.join(params)}) -> {returns}: ...{suffix}"


def _subject_block(world: World, node: _Node, schema: _KindSchema) -> list[str]:
    """Type the Subjects of one accepted kind, predicate leaf by predicate leaf."""

    lines = [f"class {_subject_class_name(node.path)}(_Subject):"]
    body = _Body()
    reachable = world._predicate_leaves(node.path)
    for leaf in _sorted(reachable):
        body.declare(f"{leaf}: tuple[ClaimView, ...]")
        doc = _meaning_docstring(world.claim_type(reachable[leaf]))
        if doc:
            body.declare_lines(doc)

    set_extras = _extra_params(schema.one_extra_all, _SET_OPTIONS)
    if schema.subj_set_td is not None or set_extras:
        body.declare(
            _unpack_method(
                "set",
                ["self", "/", "*", "because: str"],
                extras=set_extras,
                unpack_td=schema.subj_set_td or "_SetOpts",
                returns="WriteOutcome",
                override=True,
            )
        )
    add_extras = _extra_params(schema.many_extra_all, _ADD_OPTIONS)
    if schema.subj_add_td is not None or add_extras:
        body.declare(
            _unpack_method(
                "add",
                ["self", "/", "*", "because: str"],
                extras=add_extras,
                unpack_td=schema.subj_add_td or "_AddOpts",
                returns="WriteOutcome",
                override=True,
            )
        )
    # edit() alone starts an empty edit; field keywords are set on it at once.
    edit_extras = _extra_params(schema.one_extra_all, _EDIT_OPTIONS)
    edit_prefix = ["self", "/", "*"] if edit_extras else ["self", "/"]
    body.declare(
        _unpack_method(
            "edit",
            edit_prefix,
            extras=edit_extras,
            unpack_td=schema.edit_set_td or "_EditSetOpts",
            returns=_edit_class_name(node.path),
        )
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


def _edit_block(node: _Node, schema: _KindSchema) -> list[str]:
    """Type ``subject.edit()``: the same changes as ``set``/``add``/``retire``, sent later."""

    edit = _edit_class_name(node.path)
    lines = [f"class {edit}(_Edit):"]
    body = _Body()
    set_extras = _extra_params(schema.one_extra_all, _EDIT_OPTIONS)
    if schema.edit_set_td is not None or set_extras:
        body.declare(
            _unpack_method(
                "set",
                ["self", "/", "*"] if set_extras else ["self", "/"],
                extras=set_extras,
                unpack_td=schema.edit_set_td or "_EditSetOpts",
                returns="Self",
                override=True,
            )
        )
    add_extras = _extra_params(schema.many_extra_all, _EDIT_ADD_OPTIONS)
    if schema.edit_add_td is not None or add_extras:
        body.declare(
            _unpack_method(
                "add",
                ["self", "/", "*"] if add_extras else ["self", "/"],
                extras=add_extras,
                unpack_td=schema.edit_add_td or "_EditAddOpts",
                returns="Self",
                override=True,
            )
        )
    if schema.pin_type is not None:
        body.declare(
            f"def pin(self, field: {schema.pin_type} | ClaimTypeRef, /) -> str: ..."
            "  # type: ignore[override]"
        )
    lines.extend(body.rendered())
    return lines


def _new_block(node: _Node, schema: _KindSchema) -> list[str]:
    """Type a new Subject's draft: ``define()`` returns it; ``set``/``add`` extend it."""

    draft = _new_class_name(node.path)
    lines = [f"class {draft}(_New):"]
    body = _Body()
    set_extras = _extra_params(schema.one_extra_non_key, _NEW_OPTIONS)
    if schema.new_set_td is not None or set_extras:
        body.declare(
            _unpack_method(
                "set",
                ["self", "/", "*"] if set_extras else ["self", "/"],
                extras=set_extras,
                unpack_td=schema.new_set_td or "_NewOpts",
                returns="Self",
                override=True,
            )
        )
    add_extras = _extra_params(schema.many_extra_non_key, _NEW_OPTIONS)
    if schema.new_add_td is not None or add_extras:
        body.declare(
            _unpack_method(
                "add",
                ["self", "/", "*"] if add_extras else ["self", "/"],
                extras=add_extras,
                unpack_td=schema.new_add_td or "_NewOpts",
                returns="Self",
                override=True,
            )
        )
    if schema.pin_type is not None:
        body.declare(
            f"def pin(self, field: {schema.pin_type} | ClaimTypeRef, /) -> WorldDraftPin: ..."
            "  # type: ignore[override]"
        )
    lines.extend(body.rendered())
    return lines


def _define_member(world: World, node: _Node, schema: _KindSchema, body: _Body) -> None:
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
    key_params: list[str] = []
    for word, predicate in identity.key_words().items():
        key_node = world._node_at(predicate)
        annotation = (
            _write_annotation(world.claim_type(predicate))
            if key_node is not None and key_node.structure is not None
            else "str | int | bool"
        )
        key_params.append(f"{word}: {annotation}")
    options = [] if identity.rule == "minted" else ["expect_new: bool = ..."]
    if identity.rule == "keys" and not identity.unique:
        options.insert(0, "create_new: bool = ...")
    options += ["evidence: _Ev = ...", "role: WriteRole | None = ..."]
    # One key is positional or by its leaf; a composite key's parts are keywords.
    positional = key_params if len(identity.keys) == 1 else []
    extras = sorted(
        _extra_params(
            [*schema.one_extra_non_key, *schema.many_extra_non_key],
            _DEFINE_OPTIONS,
        )
    )
    keywords = [*([] if positional else key_params), *options, *extras]
    if schema.def_td is not None:
        keywords.append(f"**f: Unpack[{schema.def_td}]")
    params = ["self", *positional, *(["*", *keywords] if keywords else [])]
    body.declare(f"def define({', '.join(params)}) -> {_new_class_name(node.path)}: ...")


def _namespace_block(
    world: World, node: _Node, *, class_name: str, schema: _KindSchema | None
) -> list[str]:
    if node.subject_kind:
        lines = [f"class {class_name}(_Kind, {_filter_mixin_name(node.path)}):"]
    else:
        lines = [f"class {class_name}:"]
    body = _Body()
    if node.subject_kind:
        assert schema is not None
        subject = _subject_class_name(node.path)
        _define_member(world, node, schema, body)
        body.declare(f"def __getitem__(self, subject_id: str) -> {subject}: ...")
        body.declare(f"def __iter__(self) -> Iterator[{subject}]: ...")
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
        return "_SubjFilter", ("eq", "ne", "in", "exists", "contains")
    members = claim_type.members
    if members:
        alias = _enum_alias_name(claim_type.predicate)
        if ordered_enum(claim_type.value_type) is not None:
            # An ordered enum also compares by declared rank.
            return alias, (
                "eq",
                "ne",
                *_ORDERED_OPERATORS,
                "in",
                "exists",
                "contains",
            )
        return alias, ("eq", "ne", "in", "exists", "contains")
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


def _filter_groups(world: World, kind: str) -> tuple[list[list[str]], list[str]]:
    """Keyword filters grouped one line per field (beyond ``_BaseWhere``) and selectable fields."""

    groups: list[list[str]] = []
    fields: list[str] = ["subject_id", "last_changed"]
    for leaf, predicates in sorted(world._leaf_map(kind).items()):
        fields.extend(predicates)
        spelled = keyword_name(leaf)
        if len(predicates) != 1 or spelled is None or leaf in {"subject_id", "last_changed"}:
            continue
        fields.append(leaf)
        annotation, operators = _value_annotation(world.claim_type(predicates[0]))
        group: list[str] = []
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
            group.append(f"{name}: {value} | None")
        groups.append(group)
    return groups, sorted(set(fields), key=lambda item: item.encode("utf-8"))


def _query_blocks(world: World, node: _Node, schema: _KindSchema) -> list[list[str]]:
    """Emit the shared where/select mixin and query class for one accepted kind."""

    query = _query_class_name(node.path)
    mixin = _filter_mixin_name(node.path)
    groups, fields = _filter_groups(world, node.path)
    blocks: list[list[str]] = []
    if groups:
        where_dict = _where_dict_name(node.path)
        blocks.append(
            [
                f"class {where_dict}(_BaseWhere, total=False):",
                *(f"    {'; '.join(group)}" for group in groups),
            ]
        )
    else:
        where_dict = "_BaseWhere"
    if schema.pin_alias is not None and set(fields) == set(schema.pin_names) | {
        "last_changed",
        "subject_id",
    }:
        select_type = f"{schema.pin_alias} | _BaseSel"
    else:
        spelled = ", ".join(f'"{name}"' for name in fields)
        select_type = f"Literal[{spelled}]"
    blocks.append(
        [
            f"class {mixin}:",
            f"    def where(self, **f: Unpack[{where_dict}]) -> {query}: ...",
            f"    def select(self, *fields: {select_type}) -> {query}: ...",
        ]
    )
    blocks.append([f"class {query}({mixin}, _Query): ..."])
    return blocks


def _predicate_block(world: World, node: _Node) -> list[str]:
    claim_type = world.claim_type(node.path)
    assert isinstance(claim_type, WorldClaimType)
    lines = [f"class {_class_name(node.path)}(_ClaimType):"]
    meta = (
        f"    # object_kind={claim_value_kind(claim_type.value_type)}"
        f" cardinality={claim_type.cardinality.value}"
        f" referent_sensitivity={claim_type.referent_sensitivity.value}"
        f" permitted_roles={','.join(role.value for role in claim_type.permitted_roles)}"
        f" allowed_subject_kinds={','.join(claim_type.allowed_subject_kinds)}"
    )
    if subject_value_kinds(claim_type.value_type):
        meta += " subject_value_kinds=" + ",".join(subject_value_kinds(claim_type.value_type))
    lines.append(meta)
    if ordered_enum(claim_type.value_type) is not None:
        lines.append("    # ordered=true (members in ascending rank)")
    body = _Body()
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
    schema: _KindSchema | None = None
    if node.subject_kind:
        schema = _KindSchema(world, node)
        blocks.extend(schema.blocks)
        blocks.append(_subject_block(world, node, schema))
        blocks.append(_edit_block(node, schema))
        if node.identity is not None:
            blocks.append(_new_block(node, schema))
        blocks.extend(_query_blocks(world, node, schema))
    if node.structure is not None:
        if node.subject_kind:
            blocks.append(
                _namespace_block(world, node, class_name=_kind_class_name(node.path), schema=schema)
            )
        if _needs_predicate_class(world, node):
            blocks.append(_predicate_block(world, node))
    else:
        blocks.append(
            _namespace_block(world, node, class_name=_class_name(node.path), schema=schema)
        )
    return blocks


def render_world_stub(world: World) -> str:
    """Return the `.pyi` source for one world's vocabulary, byte-identical per vocabulary."""

    lines = [*_STUB_IMPORTS, "", *_STUB_PREAMBLE, ""]
    enum_aliases = _enum_aliases(world)
    if enum_aliases:
        lines.extend(enum_aliases)
        lines.append("")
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
    _children(world._root, body, reserved=_WORLD_MEMBERS, world=world)
    lines.extend(body.rendered())
    lines.append("")
    rendered = "\n".join(lines)
    digest = "sha256:" + hashlib.sha256(rendered.encode("utf-8")).hexdigest()
    header = [
        f"# {STUB_HEADER_TAG}: generated by `cruxible stub`"
        f" (floor delivery keeps {WORLD_STUB_PATH} current).",
        f"# Vocabulary digest: {digest}",
        "# Closed vocabulary stub: unknown kinds, fields, and enum literals are type errors.",
        "#",
        "# Quickstart (type-check with `cruxible python --check script.py`):",
        "#   from typing import TYPE_CHECKING, cast",
        "#   from cruxible_client import Cruxible, FileEvidence",
        "#   if TYPE_CHECKING: from world import World",
        "#   with Cruxible.connect() as cx:",
        '#       w = cast("World", cx.world())',
        "#       rows = w.<kind>.where(...).select(...).run().rows",
        '#       a = w.<kind>.define(slug="...").set('
        'field=..., evidence=FileEvidence(file="PATH#ANCHOR"),'
        ' based_on=["kind/id#field"]).add(many_field=...)',
        '#       b = w.<kind>["id"].edit(field=...)'
        '  # or FileEvidence(file="PATH", lines=(10, 20)) for line range',
        '#       w.write(a, b, because="...")  # atomic multi-subject write',
        '#       cx.get("kind/id", detail="dependents")  # blast-radius inspection',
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
