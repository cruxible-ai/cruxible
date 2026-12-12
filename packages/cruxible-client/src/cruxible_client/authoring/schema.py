"""Plain typed Python Subject models, Ref[K], Field(...), and schema introspection.

Declarative ``Subject`` subclasses compile directly to canonical Cruxible
``SubjectKindInput`` and ``ClaimTypeInput`` / ``ClaimTypeSuccessionInput``
artifacts without losing static type checking under pyright or mypy.
"""

from __future__ import annotations

import keyword
import re
import sys
import types
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    ClassVar,
    Generic,
    Literal,
    Self,
    TypeVar,
    Union,
    dataclass_transform,
    get_args,
    get_origin,
    get_type_hints,
)

from cruxible_client.contracts.authoring.inputs import (
    ClaimTypeInput,
    ClaimTypeSuccessionInput,
    SubjectKindInput,
)
from cruxible_client.contracts.claim_type_inputs import (
    ClaimTypeInputRecord,
    lower_claim_type_input,
)
from cruxible_client.contracts.claim_type_structure import ClaimRole
from cruxible_client.contracts.claim_types import (
    ClaimType,
    EvidenceRequirement,
    RevisionEvidence,
    claim_type_path,
    render_claim_type,
)
from cruxible_client.contracts.errors import CruxibleError
from cruxible_client.contracts.shapes import (
    BoolType,
    DateTimeType,
    DateType,
    EnumType,
    FieldType,
    IntType,
    ListType,
    NumberType,
    StringType,
    SubjectType,
)
from cruxible_client.contracts.write import ClaimValue

_MISSING: Any = object()

_CAMEL_BOUNDARY_1 = re.compile(r"(.)([A-Z][a-z]+)")
_CAMEL_BOUNDARY_2 = re.compile(r"([a-z0-9])([A-Z])")
_SUBJECT_PATH_RE = re.compile(r"^subjects/([a-z][a-z0-9_.]*)/([^/]+)\.json$")
_CANONICAL_REF_RE = re.compile(r"^([a-z][a-z0-9_.]*)/([^/]+)$")
_KIND_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}(?:\.[a-z][a-z0-9_]{0,63})*$")
_DEFAULT_LIST_VALUE_MAX_ITEMS = 256

K_co = TypeVar("K_co", covariant=True)
S = TypeVar("S", bound="Subject")


def _camel_to_snake(name: str) -> str:
    step = _CAMEL_BOUNDARY_1.sub(r"\1_\2", name)
    return _CAMEL_BOUNDARY_2.sub(r"\1_\2", step).lower()


def normalize_subject_ref(raw: str) -> tuple[str, str]:
    """Return canonical ``(kind, id)`` from ``kind/id``, ``@kind/id``, or ledger path."""
    text = raw.strip()
    if text.startswith("@"):
        text = text[1:]
    if text.startswith("Subject:"):
        text = text[len("Subject:") :]
    path_match = _SUBJECT_PATH_RE.fullmatch(text)
    if path_match is not None:
        return path_match.group(1), path_match.group(2)
    ref_match = _CANONICAL_REF_RE.fullmatch(text)
    if ref_match is not None:
        return ref_match.group(1), ref_match.group(2)
    if text.count("/") > 1:
        raise ValueError(
            f"invalid subject reference {raw!r}; expected canonical 'kind/id' with a single '/' "
            "(subject IDs cannot contain '/'; replace extra '/' in the slug, or pass Ref(kind, id))"
        )
    if "/" not in text:
        raise ValueError(
            f"invalid subject reference {raw!r}; expected canonical 'kind/id' separated by '/' "
            "(for example 'decision/d04'), or two arguments Ref(kind, id)"
        )
    raise ValueError(
        f"invalid subject reference {raw!r}; expected canonical 'kind/id' "
        "(for example 'decision/d04')"
    )


class SchemaDefinitionError(CruxibleError, ValueError):
    """Invalid declarative Subject model definition."""

    error_code = "cruxible.schema.invalid_model"


class ContendedClaimError(CruxibleError, ValueError):
    """Reading a single-valued Subject field that has two or more contending live Claims."""

    error_code = "cruxible.claim.contended"

    def __init__(
        self,
        subject: str,
        field: str,
        claims: tuple[Any, ...],
    ) -> None:
        self.subject = subject
        self.field = field
        self.claims = claims
        super().__init__(
            f"{self.error_code}: {subject}#{field} has {len(claims)} contending live claims; "
            f"inspect record.conflicts or record.claims({field!r})"
        )


class Ref(Generic[K_co]):
    """Typed bare canonical Subject reference (``kind/id``).

    Covariant in ``K`` so ``Ref[Premise]`` is assignable to
    ``Ref[Premise | Mitigation]``. Compares equal to both another ``Ref`` with
    the same canonical ``kind/id`` and the bare string ``"kind/id"``.
    """

    __slots__ = ("_id", "_kind", "_owner_tx_id", "_pending_key", "_target")

    def __init__(
        self,
        ref_or_kind: str,
        subject_id: str | None = None,
        *,
        pending_key: str | None = None,
        target: Any | None = None,
        owner_tx_id: str | None = None,
    ) -> None:
        if subject_id is None:
            kind, sid = normalize_subject_ref(ref_or_kind)
        else:
            kind = ref_or_kind.strip()
            sid = subject_id.strip()
            if "/" in kind:
                raise ValueError(
                    f"invalid subject reference ({ref_or_kind!r}, {subject_id!r}): "
                    f"first argument already contains '/' — pass either single-argument "
                    f"Ref({kind!r}) or two-argument Ref(kind, id) with a bare kind"
                )
            if "/" in sid:
                if sid.startswith(f"{kind}/"):
                    bare = sid[len(kind) + 1 :]
                    raise ValueError(
                        f"invalid subject reference ({ref_or_kind!r}, {subject_id!r}): "
                        f"subject_id must not contain '/' — pass bare id Ref({kind!r}, {bare!r}) "
                        f"or single-argument Ref({sid!r})"
                    )
                raise ValueError(
                    f"invalid subject reference ({ref_or_kind!r}, {subject_id!r}): "
                    f"subject_id must not contain '/' — if passing a full 'kind/id' reference, "
                    f"use single-argument Ref({sid!r}) instead of Ref(kind, subject_id)"
                )
            if not _KIND_RE.fullmatch(kind) or not sid:
                raise ValueError(f"invalid subject reference ({ref_or_kind!r}, {subject_id!r})")
        self._kind = kind
        self._id = sid
        self._pending_key = pending_key
        self._target = target
        self._owner_tx_id = owner_tx_id

    @classmethod
    def parse(cls, raw: str) -> Ref[Any]:
        """Parse ``kind/id``, ``@kind/id``, or ``subjects/kind/id.json`` into a bare ``Ref``."""
        kind, sid = normalize_subject_ref(raw)
        return cls(kind, sid)

    @property
    def kind(self) -> str:
        """The Subject kind name (for example ``'premise'`` or ``'sec.vuln'``)."""
        return self._kind

    @property
    def id(self) -> str:
        """The bare Subject id (for example ``'p4'``)."""
        return self._id

    @property
    def canonical(self) -> str:
        """Bare canonical ``kind/id`` spelling."""
        return f"{self._kind}/{self._id}"

    @property
    def subject_path(self) -> str:
        """Canonical ledger path used when lowering wire payloads."""
        return f"subjects/{self._kind}/{self._id}.json"

    @property
    def pending(self) -> bool:
        """True when this reference points to a keyed/minted Subject staged in an active tx."""
        return self._pending_key is not None

    def __str__(self) -> str:
        return self.canonical

    def __repr__(self) -> str:
        return f"Ref({self.canonical!r})"

    def __hash__(self) -> int:
        if self._pending_key is not None:
            return hash(self._pending_key)
        return hash(self.canonical)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, Ref):
            if self._pending_key is not None or other._pending_key is not None:
                return self._pending_key == other._pending_key
            return self._kind == other._kind and self._id == other._id
        if isinstance(other, str) and self._pending_key is None:
            return self.canonical == other
        return NotImplemented

    def __lt__(self, other: object) -> bool:
        if isinstance(other, Ref):
            return (self._kind, self._id) < (other._kind, other._id)
        if isinstance(other, str):
            return self.canonical < other
        return NotImplemented


def ref(model: type[S], subject_id: str) -> Ref[S]:
    """Build a typed ``Ref[S]`` for ``model`` and bare ``subject_id``."""
    return Ref(model.subject_kind(), subject_id)


def _check_contract_entry(item: object) -> str:
    if not isinstance(item, str) or not item.strip():
        raise SchemaDefinitionError(
            "Field(..., contracts=...) entries must be non-empty CaptureContract names"
        )
    if "@" in item:
        bare = item.partition("@")[0].strip()
        suggestion = f" (drop the '@...' suffix, e.g. {bare!r})" if bare else " (drop '@...')"
        raise SchemaDefinitionError(
            f"Field(..., contracts=...) expects unversioned CaptureContract names, "
            f"got {item!r}{suggestion}"
        )
    return item


def _normalize_field_contracts(contracts: Sequence[str] | str | None) -> tuple[str, ...] | None:
    if contracts is None:
        return None
    if isinstance(contracts, str):
        return (_check_contract_entry(contracts),)
    if isinstance(contracts, Sequence) and not isinstance(contracts, (bytes, bytearray)):
        items = tuple(_check_contract_entry(item) for item in contracts)
        if not items:
            raise SchemaDefinitionError(
                "Field(..., contracts=...) requires at least one CaptureContract name"
            )
        if len(set(items)) != len(items):
            raise SchemaDefinitionError("Field(..., contracts=...) names each contract once")
        return items
    raise SchemaDefinitionError(
        f"Field(..., contracts=...) must be a CaptureContract name or sequence of names, "
        f"got {type(contracts).__name__}"
    )


def _validate_evidence_contracts(
    evidence: EvidenceRequirement | None,
    contracts: tuple[str, ...] | None,
) -> None:
    if evidence == "none" and contracts is not None:
        raise SchemaDefinitionError(
            "Field() cannot combine evidence='none' with contracts=...; "
            "omit evidence= or pass evidence='captured' or evidence='self'"
        )


@dataclass(frozen=True)
class FieldSpec:
    """Declarative metadata attached via ``Annotated[T, Field(...)]`` or ``= Field(...)``."""

    default: Any = _MISSING
    default_factory: Callable[[], Any] | None = None
    max_len: int | None = None
    min_len: int | None = None
    pattern: str | None = None
    min: int | float | Decimal | None = None
    max: int | float | Decimal | None = None
    role: ClaimRole | None = None
    permitted_roles: tuple[ClaimRole, ...] | None = None
    key: bool = False
    description: str | None = None
    predicate: str | None = None
    evidence: EvidenceRequirement | None = None
    revision_evidence: RevisionEvidence | None = None
    contracts: tuple[str, ...] | None = None
    ordered: bool = False
    max_items: int | None = None
    list_value: bool = False
    canonical_form: tuple[str, ...] | None = None
    referent_sensitivity: Literal["identity", "shell"] | None = None

    def merge(self, other: FieldSpec) -> FieldSpec:
        """Combine two ``FieldSpec`` objects; explicit attributes in ``other`` win."""
        merged_evidence = other.evidence if other.evidence is not None else self.evidence
        merged_contracts = other.contracts if other.contracts is not None else self.contracts
        _validate_evidence_contracts(merged_evidence, merged_contracts)
        return FieldSpec(
            default=other.default if other.default is not _MISSING else self.default,
            default_factory=(
                other.default_factory if other.default_factory is not None else self.default_factory
            ),
            max_len=other.max_len if other.max_len is not None else self.max_len,
            min_len=other.min_len if other.min_len is not None else self.min_len,
            pattern=other.pattern if other.pattern is not None else self.pattern,
            min=other.min if other.min is not None else self.min,
            max=other.max if other.max is not None else self.max,
            role=other.role if other.role is not None else self.role,
            permitted_roles=(
                other.permitted_roles if other.permitted_roles is not None else self.permitted_roles
            ),
            key=self.key or other.key,
            description=other.description if other.description is not None else self.description,
            predicate=other.predicate if other.predicate is not None else self.predicate,
            evidence=merged_evidence,
            revision_evidence=(
                other.revision_evidence
                if other.revision_evidence is not None
                else self.revision_evidence
            ),
            contracts=merged_contracts,
            ordered=self.ordered or other.ordered,
            max_items=other.max_items if other.max_items is not None else self.max_items,
            list_value=self.list_value or other.list_value,
            canonical_form=(
                other.canonical_form if other.canonical_form is not None else self.canonical_form
            ),
            referent_sensitivity=(
                other.referent_sensitivity
                if other.referent_sensitivity is not None
                else self.referent_sensitivity
            ),
        )


def Field(
    *,
    default: Any = _MISSING,
    default_factory: Callable[[], Any] | None = None,
    max_len: int | None = None,
    min_len: int | None = None,
    pattern: str | None = None,
    min: int | float | Decimal | None = None,
    max: int | float | Decimal | None = None,
    role: ClaimRole | None = None,
    permitted_roles: tuple[ClaimRole, ...] | None = None,
    key: bool = False,
    description: str | None = None,
    predicate: str | None = None,
    evidence: EvidenceRequirement | None = None,
    revision_evidence: RevisionEvidence | None = None,
    contracts: Sequence[str] | str | None = None,
    ordered: bool = False,
    max_items: int | None = None,
    list_value: bool = False,
    canonical_form: tuple[str, ...] | None = None,
    referent_sensitivity: Literal["identity", "shell"] | None = None,
) -> Any:
    """Declare field constraints or ClaimType metadata on a ``Subject`` subclass.

    Use either as metadata inside ``Annotated[str, Field(max_len=64)]`` or as a
    field default value ``owner: str = Field(max_len=64, role="observation")``.
    """
    if revision_evidence is not None and revision_evidence not in ("replace", "accumulate"):
        raise SchemaDefinitionError(
            f"Field(..., revision_evidence=...) must be 'replace' or 'accumulate', "
            f"got {revision_evidence!r}"
        )
    norm_contracts = _normalize_field_contracts(contracts)
    _validate_evidence_contracts(evidence, norm_contracts)
    return FieldSpec(
        default=default,
        default_factory=default_factory,
        max_len=max_len,
        min_len=min_len,
        pattern=pattern,
        min=min,
        max=max,
        role=role,
        permitted_roles=permitted_roles,
        key=key,
        description=description,
        predicate=predicate,
        evidence=evidence,
        revision_evidence=revision_evidence,
        contracts=norm_contracts,
        ordered=ordered,
        max_items=max_items,
        list_value=list_value,
        canonical_form=canonical_form,
        referent_sensitivity=referent_sensitivity,
    )


@dataclass(frozen=True)
class SubjectFieldInfo:
    """Resolved field descriptor for one declared attribute of a ``Subject`` subclass."""

    name: str
    predicate: str
    annotation: Any
    field_type: FieldType
    cardinality: Literal["one", "many"]
    optional: bool
    is_ref: bool
    ref_kinds: tuple[str, ...]
    spec: FieldSpec
    default: Any = _MISSING
    default_factory: Callable[[], Any] | None = None

    @property
    def is_key(self) -> bool:
        return self.spec.key

    @property
    def has_default(self) -> bool:
        return self.default is not _MISSING or self.default_factory is not None

    def make_default(self) -> Any:
        if self.default_factory is not None:
            return self.default_factory()
        if isinstance(self.default, list):
            return list(self.default)
        if isinstance(self.default, dict):
            return dict(self.default)
        if isinstance(self.default, set):
            return set(self.default)
        return self.default

    def claim_type_input_record(self, subject_kind: str) -> ClaimTypeInputRecord:
        """Build the canonical ``ClaimTypeInputRecord`` for this field."""
        payload: dict[str, Any] = {
            "predicate": self.predicate,
            "cardinality": self.cardinality,
            "allowed_subject_kinds": (subject_kind,),
            "value": self.field_type.model_dump(mode="json"),
            "description": self.spec.description or f"{self.name} of {subject_kind}",
        }
        if self.spec.role is not None:
            payload["default_role"] = self.spec.role
            if self.spec.permitted_roles is None:
                payload["permitted_roles"] = (self.spec.role,)
        if self.spec.permitted_roles is not None:
            payload["permitted_roles"] = self.spec.permitted_roles
        if self.spec.evidence is not None:
            payload["evidence_requirement"] = self.spec.evidence
        if self.spec.revision_evidence is not None:
            payload["revision_evidence"] = self.spec.revision_evidence
        if self.spec.contracts is not None:
            payload["evidence"] = self.spec.contracts
        if self.spec.canonical_form is not None:
            payload["canonical_form"] = self.spec.canonical_form
        if self.spec.referent_sensitivity is not None:
            payload["referent_sensitivity"] = self.spec.referent_sensitivity
        return ClaimTypeInputRecord.model_validate(payload)


def _is_union_origin(origin: Any) -> bool:
    return origin is Union or origin is types.UnionType


def _unwrap_annotated(annotation: Any) -> tuple[Any, FieldSpec]:
    spec = FieldSpec()
    current = annotation
    while get_origin(current) is Annotated:
        args = get_args(current)
        current = args[0]
        for meta in args[1:]:
            if isinstance(meta, FieldSpec):
                spec = spec.merge(meta)
    return current, spec


def _unwrap_optional(annotation: Any) -> tuple[Any, bool, FieldSpec]:
    current, spec = _unwrap_annotated(annotation)
    origin = get_origin(current)
    if _is_union_origin(origin):
        members = get_args(current)
        non_none = [m for m in members if m is not type(None)]
        if len(non_none) != len(members):
            if len(non_none) == 1:
                inner, inner_spec = _unwrap_annotated(non_none[0])
                return inner, True, spec.merge(inner_spec)
            raise SchemaDefinitionError(
                f"unsupported union annotation {annotation!r}; unions are only supported for "
                "T | None and inside Ref[KindA | KindB]"
            )
    return current, False, spec


def _resolve_ref_target_kinds(
    arg: Any, *, field_name: str, owner: type[Subject]
) -> tuple[str, ...]:
    origin = get_origin(arg)
    parts = get_args(arg) if _is_union_origin(origin) else (arg,)
    kinds: list[str] = []
    for part in parts:
        part, _ = _unwrap_annotated(part)
        if isinstance(part, type) and issubclass(part, Subject) and part is not Subject:
            kinds.append(part.subject_kind())
        elif part is Any:
            raise SchemaDefinitionError(
                f"{owner.__name__}.{field_name}: Ref[...] requires explicit Subject subclass(es), "
                "not Any"
            )
        else:
            raise SchemaDefinitionError(
                f"{owner.__name__}.{field_name}: Ref[...] target {part!r} "
                "must be a Subject subclass"
            )
    unique = tuple(sorted(set(kinds), key=lambda k: k.encode("utf-8")))
    if not unique:
        raise SchemaDefinitionError(
            f"{owner.__name__}.{field_name}: Ref[...] must name at least one Subject subclass"
        )
    return unique


def _annotation_to_field_type(
    annotation: Any,
    spec: FieldSpec,
    *,
    field_name: str,
    owner: type[Subject],
) -> tuple[FieldType, bool, tuple[str, ...]]:
    current, extra = _unwrap_annotated(annotation)
    spec = spec.merge(extra)
    origin = get_origin(current)

    if current is str:
        return (
            StringType(min_len=spec.min_len, max_len=spec.max_len, pattern=spec.pattern),
            False,
            (),
        )
    if current is bool:
        return BoolType(), False, ()
    if current is int:
        return (
            IntType(
                min=int(spec.min) if spec.min is not None else None,
                max=int(spec.max) if spec.max is not None else None,
            ),
            False,
            (),
        )
    if current is float or current is Decimal:
        return (
            NumberType(
                min=str(spec.min) if spec.min is not None else None,
                max=str(spec.max) if spec.max is not None else None,
            ),
            False,
            (),
        )
    if current is datetime:
        return DateTimeType(), False, ()
    if current is date:
        return DateType(), False, ()
    if origin is Literal:
        members = get_args(current)
        if not members or not all(isinstance(m, str) for m in members):
            raise SchemaDefinitionError(
                f"{owner.__name__}.{field_name}: Literal[...] enum members "
                "must be non-empty strings"
            )
        return EnumType(members=tuple(members), ordered=spec.ordered), False, ()
    if origin is Ref or current is Ref:
        args = get_args(current)
        if len(args) != 1:
            raise SchemaDefinitionError(
                f"{owner.__name__}.{field_name}: bare Ref must be parameterized as Ref[TargetKind]"
            )
        kinds = _resolve_ref_target_kinds(args[0], field_name=field_name, owner=owner)
        return SubjectType(subject_kinds=kinds), True, kinds
    if origin is list:
        args = get_args(current)
        if len(args) != 1:
            raise SchemaDefinitionError(
                f"{owner.__name__}.{field_name}: list must be parameterized as list[T]"
            )
        item_type, is_ref, ref_kinds = _annotation_to_field_type(
            args[0], FieldSpec(), field_name=field_name, owner=owner
        )
        max_items = spec.max_items or _DEFAULT_LIST_VALUE_MAX_ITEMS
        return ListType(item=item_type, max_items=max_items), is_ref, ref_kinds
    raise SchemaDefinitionError(
        f"{owner.__name__}.{field_name}: unsupported field annotation {annotation!r}; "
        "supported types are str, int, float, bool, date, datetime, Literal[...], "
        "Ref[Kind], list[T], T | None, and Annotated[T, Field(...)]"
    )


def _resolve_model_hints(
    cls: type[Subject], localns: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    # Precedence (lowest -> highest): global registry fallback, typing helpers,
    # defining module globals, exec() globals, enclosing function Subject locals,
    # explicit caller localns, and the model itself.
    merged_locals: dict[str, Any] = dict(_REGISTERED_MODELS_BY_NAME)
    merged_locals.update(
        {
            "Annotated": Annotated,
            "Any": Any,
            "ClassVar": ClassVar,
            "Decimal": Decimal,
            "Field": Field,
            "Literal": Literal,
            "Ref": Ref,
            "Subject": Subject,
            "date": date,
            "datetime": datetime,
        }
    )
    mod = sys.modules.get(cls.__module__)
    if mod is not None and cls.__module__ != "builtins":
        merged_locals.update(vars(mod))
    captured_globals = getattr(cls, "__subject_defining_globals__", None)
    if captured_globals:
        merged_locals.update(captured_globals)
    captured_locals = getattr(cls, "__subject_defining_locals__", None)
    if captured_locals:
        merged_locals.update(captured_locals)
    if localns:
        merged_locals.update(localns)
    merged_locals[cls.__name__] = cls
    try:
        return get_type_hints(cls, localns=merged_locals, include_extras=True)
    except NameError as exc:
        raise SchemaDefinitionError(
            f"{cls.__name__}: unresolved forward reference in field annotations: {exc}"
        ) from exc


_REGISTERED_MODELS_BY_NAME: dict[str, type[Subject]] = {}
_RESERVED_CLASS_ATTRS = frozenset(
    {"kind", "id_prefix", "key", "description", "uniqueness", "minted"}
)
_INTERNAL_INSTANCE_ATTRS = frozenset(
    {
        "_cx_values",
        "_cx_claims",
        "_cx_conflicts",
        "_cx_coordinate",
        "_cx_set_fields",
        "_cx_key",
        "_cx_key_conflict",
        "id",
    }
)


class _SubjectKeyDescriptor:
    """Class ``Model.key`` returns key field names; instance ``row.key`` returns authored key."""

    def __init__(self, declared: tuple[str, ...] = ()) -> None:
        self.declared = declared

    def __get__(self, instance: Subject | None, owner: type[Subject] | None = None) -> Any:
        if instance is None:
            return self.declared
        return instance._instance_key()  # noqa: SLF001

    def __set__(self, instance: Subject, value: Any) -> None:
        raise AttributeError(f"{type(instance).__name__}.key is read-only")


def _is_classvar(annotation: Any) -> bool:
    if annotation is ClassVar or get_origin(annotation) is ClassVar:
        return True
    if isinstance(annotation, str):
        stripped = annotation.strip()
        return stripped == "ClassVar" or stripped.startswith(("ClassVar[", "typing.ClassVar["))
    return False


@dataclass_transform(kw_only_default=True, field_specifiers=(Field,))
class _SubjectMeta(type):
    """Metaclass supplying PEP 681 dataclass_transform to Subject and all subclasses."""


class Subject(metaclass=_SubjectMeta):
    """Declarative base class for typed Cruxible Subjects.

    Subclasses define fields using standard Python type annotations::

        class Mitigation(Subject):
            owner: str
            active: bool

        class Decision(Subject):
            status: Literal["active", "waived_temporary", "accepted_risk", "invalidated"]
            depends_on: list[Ref[Premise | Mitigation]] = []
    """

    kind: ClassVar[str]
    id_prefix: ClassVar[str] = ""
    if TYPE_CHECKING:
        key: ClassVar[Any]
    else:
        key = _SubjectKeyDescriptor()
    uniqueness: ClassVar[Literal["unique", "hint"] | None] = None
    minted: ClassVar[bool] = False
    description: ClassVar[str | None] = None

    __subject_fields_cache__: ClassVar[dict[str, SubjectFieldInfo] | None] = None
    __subject_kind_name__: ClassVar[str] = ""
    __subject_key_names__: ClassVar[tuple[str, ...]] = ()
    __subject_raw_defaults__: ClassVar[dict[str, Any]] = {}

    id: str = ""

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        explicit_kind = cls.__dict__.get("kind")
        if explicit_kind is not None:
            if not isinstance(explicit_kind, str) or not _KIND_RE.fullmatch(explicit_kind):
                raise SchemaDefinitionError(
                    f"{cls.__name__}.kind={explicit_kind!r} must be a lowercase identifier "
                    "(optionally dotted, e.g. 'decision' or 'sec.vuln')"
                )
            kind_name = explicit_kind
        else:
            inherited_kind = next(
                (
                    base.__subject_kind_name__
                    for base in cls.__mro__[1:]
                    if base is not Subject
                    and issubclass(base, Subject)
                    and base.__subject_kind_name__
                ),
                None,
            )
            kind_name = inherited_kind or _camel_to_snake(cls.__name__)
        cls.__subject_kind_name__ = kind_name
        cls.__subject_fields_cache__ = None

        raw_key = cls.__dict__.get("key", _MISSING)
        if raw_key is not _MISSING:
            if isinstance(raw_key, _SubjectKeyDescriptor):
                declared_key = raw_key.declared
            elif isinstance(raw_key, tuple) and all(isinstance(k, str) for k in raw_key):
                declared_key = raw_key
            else:
                raise SchemaDefinitionError(
                    f"{cls.__name__}.key must be a tuple of field name strings, got {raw_key!r}"
                )
            cls.__subject_key_names__ = declared_key
            setattr(cls, "key", _SubjectKeyDescriptor(declared_key))
        else:
            inherited_key = next(
                (
                    base.__subject_key_names__
                    for base in cls.__mro__[1:]
                    if base is not Subject and issubclass(base, Subject)
                ),
                (),
            )
            cls.__subject_key_names__ = inherited_key

        raw_defaults: dict[str, Any] = {}
        for base in reversed(cls.__mro__[1:]):
            if base is Subject or not issubclass(base, Subject):
                continue
            raw_defaults.update(base.__subject_raw_defaults__)
        own_annotations = cls.__dict__.get("__annotations__", {})
        for attr_name in own_annotations:
            if attr_name == "id" or attr_name.startswith("_") or attr_name in _RESERVED_CLASS_ATTRS:
                continue
            if _is_classvar(own_annotations[attr_name]):
                continue
            if attr_name in cls.__dict__:
                val = cls.__dict__[attr_name]
                raw_defaults[attr_name] = val
                if isinstance(val, FieldSpec):
                    delattr(cls, attr_name)
        cls.__subject_raw_defaults__ = raw_defaults
        defining_globals: Mapping[str, Any] | None = None
        defining_locals: dict[str, Any] | None = None
        try:
            frame: Any = sys._getframe(1)
            while frame is not None and frame.f_globals is globals():
                frame = frame.f_back
            if frame is not None:
                if cls.__module__ not in sys.modules or cls.__module__ == "builtins":
                    defining_globals = frame.f_globals
                if frame.f_locals is not frame.f_globals:
                    defining_locals = {
                        k: v
                        for k, v in frame.f_locals.items()
                        if isinstance(v, type) and issubclass(v, Subject)
                    } or None
        except ValueError:
            defining_globals = None
            defining_locals = None
        cls.__subject_defining_globals__ = defining_globals  # type: ignore[attr-defined]
        cls.__subject_defining_locals__ = defining_locals  # type: ignore[attr-defined]
        _REGISTERED_MODELS_BY_NAME[cls.__name__] = cls

    @classmethod
    def subject_kind(cls) -> str:
        """Return the canonical Cruxible SubjectKind name for this model."""
        if cls is Subject:
            raise SchemaDefinitionError("Subject base class has no concrete kind")
        return cls.__subject_kind_name__

    @classmethod
    def subject_fields(
        cls, *, localns: Mapping[str, Any] | None = None
    ) -> dict[str, SubjectFieldInfo]:
        """Resolve and cache all declared field descriptors for this ``Subject`` subclass."""
        if cls is Subject:
            return {}
        if cls.__subject_fields_cache__ is not None and localns is None:
            return cls.__subject_fields_cache__

        hints = _resolve_model_hints(cls, localns=localns)
        kind_name = cls.subject_kind()
        declared_keys = set(cls.key)
        fields: dict[str, SubjectFieldInfo] = {}
        seen_names: list[str] = []
        for base in reversed(cls.__mro__):
            if base is Subject or not issubclass(base, Subject):
                continue
            for name in base.__dict__.get("__annotations__", {}):
                if name not in seen_names:
                    seen_names.append(name)

        for name in seen_names:
            if name == "id" or name.startswith("_") or name in _RESERVED_CLASS_ATTRS:
                continue
            hint = hints.get(name)
            if hint is None or _is_classvar(hint):
                continue
            unwrapped, is_optional, ann_spec = _unwrap_optional(hint)
            raw_default = cls.__subject_raw_defaults__.get(name, _MISSING)
            if isinstance(raw_default, FieldSpec):
                spec = ann_spec.merge(raw_default)
                default = spec.default
                default_factory = spec.default_factory
            else:
                spec = ann_spec
                default = raw_default
                default_factory = spec.default_factory
            if name in declared_keys and not spec.key:
                spec = spec.merge(FieldSpec(key=True))
            if is_optional and default is _MISSING and default_factory is None:
                default = None

            origin = get_origin(unwrapped)
            if origin is list and not spec.list_value:
                args = get_args(unwrapped)
                if len(args) != 1:
                    raise SchemaDefinitionError(
                        f"{cls.__name__}.{name}: list must be parameterized as list[T]"
                    )
                item_type, is_ref, ref_kinds = _annotation_to_field_type(
                    args[0], spec, field_name=name, owner=cls
                )
                cardinality: Literal["one", "many"] = "many"
                field_type = item_type
            else:
                field_type, is_ref, ref_kinds = _annotation_to_field_type(
                    unwrapped, spec, field_name=name, owner=cls
                )
                cardinality = "one"

            predicate = spec.predicate or f"{kind_name}.{name}"
            if spec.key and cardinality != "one":
                raise SchemaDefinitionError(
                    f"{cls.__name__}.{name}: key fields must be single-valued (not list[T])"
                )
            fields[name] = SubjectFieldInfo(
                name=name,
                predicate=predicate,
                annotation=hint,
                field_type=field_type,
                cardinality=cardinality,
                optional=is_optional,
                is_ref=is_ref,
                ref_kinds=ref_kinds,
                spec=spec,
                default=default,
                default_factory=default_factory,
            )

        unknown_keys = declared_keys - set(fields)
        if unknown_keys:
            raise SchemaDefinitionError(
                f"{cls.__name__}.key names unknown field(s): {', '.join(sorted(unknown_keys))}"
            )
        if localns is None:
            cls.__subject_fields_cache__ = fields
        return fields

    @classmethod
    def key_fields(cls) -> tuple[SubjectFieldInfo, ...]:
        """Return declared key fields in declaration (or explicit ``key`` tuple) order."""
        fields = cls.subject_fields()
        if cls.key:
            return tuple(fields[name] for name in cls.key)
        return tuple(info for info in fields.values() if info.is_key)

    @classmethod
    def ref_for(cls, subject_id: str) -> Ref[Self]:
        """Return a typed bare canonical ``Ref`` for ``subject_id`` of this kind."""
        return Ref(cls.subject_kind(), subject_id)

    @classmethod
    def emit(
        cls,
        cx: Any,
        *,
        fields: Sequence[str] | Mapping[str, str] | None = None,
        create: Literal["never", "if_absent"] = "if_absent",
        role: Any = None,
        replaces: Sequence[Any] | None = None,
        key: Mapping[str, str] | None = None,
        records: str | None = None,
    ) -> Any:
        """Build a canonical ``PipelineTarget`` targeting this ``Subject`` kind."""
        from cruxible_client.authoring.pipeline import build_subject_pipeline_target

        return build_subject_pipeline_target(
            cx,
            cls,
            fields=fields,
            create=create,
            role=role,
            replaces=replaces,
            key=key,
            records=records,
        )

    def __init__(self, *, id: str = "", key: Any = None, **kwargs: Any) -> None:
        cls = type(self)
        fields = cls.subject_fields()
        unknown = set(kwargs) - set(fields)
        if unknown:
            names = ", ".join(sorted(unknown))
            raise TypeError(f"{cls.__name__}() got unexpected field(s): {names}")
        values: dict[str, Any] = {}
        set_fields: set[str] = set()
        for name, info in fields.items():
            if name in kwargs:
                values[name] = _coerce_field_value(info, kwargs[name], owner=cls)
                set_fields.add(name)
            elif info.has_default:
                values[name] = info.make_default()
            else:
                raise TypeError(f"{cls.__name__}() missing required field: {name!r}")
        key_fields = cls.key_fields()
        cx_key: Any = None
        if key_fields:
            if key is not None:
                key_names = ", ".join(kf.name for kf in key_fields)
                raise TypeError(
                    f"{cls.__name__}() declares key field(s) {key_names}; "
                    "pass those field(s) instead of key="
                )
        elif cls.minted:
            if key is not None:
                raise TypeError(f"{cls.__name__}() is minted and does not accept an authored key")
        elif key is not None:
            if not isinstance(key, (str, int, bool)):
                raise TypeError(
                    f"{cls.__name__}.key: expected str, int, bool, or None, "
                    f"got {type(key).__name__}"
                )
            if isinstance(key, str) and not key:
                raise ValueError(f"{cls.__name__}.key must be a non-empty string")
            cx_key = key
        else:
            cx_key = id or None
        object.__setattr__(self, "id", id)
        object.__setattr__(self, "_cx_key", cx_key)
        object.__setattr__(self, "_cx_key_conflict", ())
        object.__setattr__(self, "_cx_values", values)
        object.__setattr__(self, "_cx_claims", {})
        object.__setattr__(self, "_cx_conflicts", {})
        object.__setattr__(self, "_cx_coordinate", None)
        object.__setattr__(self, "_cx_set_fields", frozenset(set_fields))

    @classmethod
    def _from_read(
        cls,
        *,
        subject_id: str,
        values: Mapping[str, Any],
        claims_by_field: Mapping[str, tuple[Any, ...]],
        conflicts_by_field: Mapping[str, tuple[Any, ...]],
        coordinate: Any = None,
        default_key: Any = None,
        default_key_conflict: tuple[Any, ...] = (),
    ) -> Self:
        instance = cls.__new__(cls)
        object.__setattr__(instance, "id", subject_id)
        object.__setattr__(instance, "_cx_key", default_key)
        object.__setattr__(instance, "_cx_key_conflict", tuple(default_key_conflict))
        object.__setattr__(instance, "_cx_values", dict(values))
        object.__setattr__(
            instance, "_cx_claims", {k: tuple(v) for k, v in claims_by_field.items()}
        )
        object.__setattr__(
            instance, "_cx_conflicts", {k: tuple(v) for k, v in conflicts_by_field.items()}
        )
        object.__setattr__(instance, "_cx_coordinate", coordinate)
        object.__setattr__(instance, "_cx_set_fields", frozenset(values))
        return instance

    def _instance_key(self) -> Any:
        cls = type(self)
        key_fields = cls.key_fields()
        if len(key_fields) == 1:
            return getattr(self, key_fields[0].name)
        if len(key_fields) > 1:
            return {kf.name: getattr(self, kf.name) for kf in key_fields}
        if cls.minted:
            return None
        key_conflict = object.__getattribute__(self, "_cx_key_conflict")
        if key_conflict:
            sid = object.__getattribute__(self, "id")
            raise ContendedClaimError(f"{cls.subject_kind()}/{sid}", "id", key_conflict)
        return object.__getattribute__(self, "_cx_key")

    if not TYPE_CHECKING:

        def __getattribute__(self, name: str) -> Any:
            if name.startswith("__") or name in _INTERNAL_INSTANCE_ATTRS:
                return object.__getattribute__(self, name)
            cls = object.__getattribute__(self, "__class__")
            fields = cls.__subject_fields_cache__
            if fields is not None and name in fields:
                conflicts = object.__getattribute__(self, "_cx_conflicts")
                if name in conflicts:
                    sid = object.__getattribute__(self, "id")
                    raise ContendedClaimError(f"{cls.subject_kind()}/{sid}", name, conflicts[name])
                values = object.__getattribute__(self, "_cx_values")
                if name in values:
                    return values[name]
                info = fields[name]
                if info.cardinality == "many":
                    return []
                if info.optional:
                    return None
                if info.has_default:
                    return info.make_default()
                return None
            return object.__getattribute__(self, name)

    def __setattr__(self, name: str, value: Any) -> None:
        if name in _INTERNAL_INSTANCE_ATTRS:
            object.__setattr__(self, name, value)
            return
        fields = type(self).subject_fields()
        if name in fields:
            values = object.__getattribute__(self, "_cx_values")
            values[name] = _coerce_field_value(fields[name], value, owner=type(self))
            conflicts = object.__getattribute__(self, "_cx_conflicts")
            conflicts.pop(name, None)
            return
        raise AttributeError(f"{type(self).__name__!r} has no field {name!r}")

    @property
    def ref(self) -> Ref[Self]:
        """Bare canonical ``Ref[Self]`` for this Subject (requires non-empty ``id``)."""
        if not self.id:
            raise ValueError(f"{type(self).__name__} has no id yet")
        return Ref(type(self).subject_kind(), self.id)

    @property
    def conflicts(self) -> dict[str, tuple[Any, ...]]:
        """Map of contended single-valued field names to their contending live Claim views."""
        return dict(object.__getattribute__(self, "_cx_conflicts"))

    def claims(self, field: str | None = None) -> tuple[Any, ...]:
        """Return live Claim views for ``field``, or all fields when ``field`` is None."""
        by_field: Mapping[str, tuple[Any, ...]] = object.__getattribute__(self, "_cx_claims")
        if field is not None:
            return by_field.get(field, ())
        out: list[Any] = []
        for items in by_field.values():
            out.extend(items)
        return tuple(out)

    def proof(self, field: str) -> Any:
        """Return opt-in provenance (``ClaimView``) for ``field``.

        Single-valued fields return the single ``ClaimView`` (or ``None`` when
        absent, or a tuple of views when contended). Cardinality-many fields
        return a tuple of ``ClaimView``s.
        """
        fields = type(self).subject_fields()
        info = fields.get(field)
        items = self.claims(field)
        if info is not None and info.cardinality == "many":
            return items
        if not items:
            return None
        if len(items) == 1:
            return items[0]
        return items

    def to_dict(self) -> dict[str, Any]:
        """Return plain field values (including ``id`` and authored default ``key``);
        raises on contended fields.
        """
        out: dict[str, Any] = {"id": self.id}
        cls = type(self)
        if not cls.minted and not cls.key_fields():
            authored_key = self._instance_key()
            if authored_key is not None:
                out["key"] = authored_key
        for name in cls.subject_fields():
            out[name] = getattr(self, name)
        return out

    def __repr__(self) -> str:
        parts = [f"id={self.id!r}"] if self.id else []
        cls = type(self)
        if not cls.minted and not cls.key_fields():
            key_conflict = object.__getattribute__(self, "_cx_key_conflict")
            cx_key = object.__getattribute__(self, "_cx_key")
            if key_conflict:
                parts.append(f"key=<contended:{len(key_conflict)}>")
            elif cx_key is not None and (not isinstance(cx_key, str) or cx_key != self.id):
                parts.append(f"key={cx_key!r}")
        conflicts = object.__getattribute__(self, "_cx_conflicts")
        values = object.__getattribute__(self, "_cx_values")
        for name in cls.subject_fields():
            if name in conflicts:
                parts.append(f"{name}=<contended:{len(conflicts[name])}>")
            elif name in values:
                parts.append(f"{name}={values[name]!r}")
        return f"{cls.__name__}({', '.join(parts)})"

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Subject) or type(self) is not type(other):
            return NotImplemented
        self_key = object.__getattribute__(self, "_cx_key")
        other_key = object.__getattribute__(other, "_cx_key")
        return bool(
            self.id == other.id
            and type(self_key) is type(other_key)
            and self_key == other_key
            and object.__getattribute__(self, "_cx_values")
            == object.__getattribute__(other, "_cx_values")
            and object.__getattribute__(self, "_cx_conflicts")
            == object.__getattribute__(other, "_cx_conflicts")
        )


def _coerce_single_value(info: SubjectFieldInfo, value: Any, *, owner: type[Subject]) -> Any:
    if info.is_ref:
        if isinstance(value, Ref):
            if info.ref_kinds and value.kind not in info.ref_kinds:
                allowed = " | ".join(info.ref_kinds)
                raise TypeError(
                    f"{owner.__name__}.{info.name}: expected Ref[{allowed}], got {value!r}"
                )
            return value
        if isinstance(value, Subject):
            return _coerce_single_value(info, value.ref, owner=owner)
        if isinstance(value, str):
            parsed = Ref.parse(value)
            if info.ref_kinds and parsed.kind not in info.ref_kinds:
                allowed = " | ".join(info.ref_kinds)
                raise TypeError(
                    f"{owner.__name__}.{info.name}: expected Ref[{allowed}], got {value!r}"
                )
            return parsed
        raise TypeError(
            f"{owner.__name__}.{info.name}: expected Ref or canonical 'kind/id', "
            f"got {type(value).__name__}"
        )
    if isinstance(info.field_type, BoolType) and not isinstance(value, bool):
        raise TypeError(f"{owner.__name__}.{info.name}: expected bool, got {type(value).__name__}")
    if isinstance(info.field_type, IntType) and (
        isinstance(value, bool) or not isinstance(value, int)
    ):
        raise TypeError(f"{owner.__name__}.{info.name}: expected int, got {type(value).__name__}")
    if isinstance(info.field_type, NumberType) and (
        isinstance(value, bool) or not isinstance(value, (int, float, Decimal))
    ):
        raise TypeError(
            f"{owner.__name__}.{info.name}: expected float/int/Decimal, got {type(value).__name__}"
        )
    if isinstance(info.field_type, StringType) and not isinstance(value, str):
        raise TypeError(f"{owner.__name__}.{info.name}: expected str, got {type(value).__name__}")
    if isinstance(info.field_type, EnumType):
        if not isinstance(value, str) or value not in info.field_type.members:
            raise ValueError(
                f"{owner.__name__}.{info.name}: invalid enum value {value!r}; "
                f"expected one of {', '.join(info.field_type.members)}"
            )
    if isinstance(info.field_type, DateTimeType) and not isinstance(value, (datetime, str)):
        raise TypeError(
            f"{owner.__name__}.{info.name}: expected datetime, got {type(value).__name__}"
        )
    if isinstance(info.field_type, DateType) and (
        isinstance(value, datetime) or not isinstance(value, (date, str))
    ):
        raise TypeError(f"{owner.__name__}.{info.name}: expected date, got {type(value).__name__}")
    return value


def _coerce_field_value(info: SubjectFieldInfo, value: Any, *, owner: type[Subject]) -> Any:
    if value is None:
        if info.optional:
            return None
        raise TypeError(f"{owner.__name__}.{info.name}: field is not optional (got None)")
    if info.cardinality == "many":
        if not isinstance(value, (list, tuple)):
            raise TypeError(
                f"{owner.__name__}.{info.name}: expected list, got {type(value).__name__}"
            )
        return [_coerce_single_value(info, item, owner=owner) for item in value]
    if isinstance(info.field_type, ListType):
        if not isinstance(value, (list, tuple)):
            raise TypeError(
                f"{owner.__name__}.{info.name}: expected list, got {type(value).__name__}"
            )
        item_info = SubjectFieldInfo(
            name=info.name,
            predicate=info.predicate,
            annotation=info.annotation,
            field_type=info.field_type.item,
            cardinality="one",
            optional=False,
            is_ref=info.is_ref,
            ref_kinds=info.ref_kinds,
            spec=FieldSpec(),
        )
        return [_coerce_single_value(item_info, item, owner=owner) for item in value]
    return _coerce_single_value(info, value, owner=owner)


def to_wire_claim_value(info: SubjectFieldInfo, value: Any) -> ClaimValue:
    """Convert a Python field value (single item for cardinality-many) to a wire ClaimValue."""
    if isinstance(value, Ref):
        if value._target is not None:
            return value._target  # type: ignore[no-any-return]
        return value.canonical
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, float):
        return value  # type: ignore[return-value]
    if isinstance(value, list):
        return [to_wire_claim_value(info, item) for item in value]
    return value  # type: ignore[no-any-return]


def from_wire_claim_value(info: SubjectFieldInfo, value: Any) -> Any:
    """Convert a decoded Claim literal/subject value into its typed Python runtime value."""
    if value is None:
        return None
    if info.is_ref:
        if isinstance(value, Ref):
            return value
        if isinstance(value, list):
            return [Ref.parse(str(item)) for item in value]
        if isinstance(value, str):
            return Ref.parse(value)
        if isinstance(value, Mapping) and "subject_path" in value:
            return Ref.parse(str(value["subject_path"]))
    if isinstance(info.field_type, DateTimeType) and isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return value
    if isinstance(info.field_type, DateType) and isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError:
            return value
    if isinstance(info.field_type, NumberType) and isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return value
    return value


def _claim_type_matches(
    existing: ClaimType,
    desired: ClaimTypeInputRecord,
    *,
    explicit_description: bool = False,
) -> bool:
    """Return True when the desired declarative schema matches the accepted ClaimType."""
    if desired.cardinality is not None and existing.cardinality != desired.cardinality:
        return False
    if desired.value is not None:
        from cruxible_client.contracts.shapes import coerce_field_type

        if existing.value != coerce_field_type(desired.value):
            return False
    if desired.allowed_subject_kinds is not None and not set(
        desired.allowed_subject_kinds
    ).issubset(set(existing.allowed_subject_kinds)):
        return False
    if desired.default_role is not None and existing.default_role != desired.default_role:
        return False
    if desired.permitted_roles is not None and set(existing.permitted_roles) != set(
        desired.permitted_roles
    ):
        return False
    if (
        desired.evidence_requirement is not None
        and existing.evidence_requirement != desired.evidence_requirement
    ):
        return False
    if (
        desired.revision_evidence is not None
        and existing.revision_evidence != desired.revision_evidence
    ):
        return False
    if desired.evidence is not None:
        from cruxible_client.contracts.public_names import stored_contract_name

        wanted_contracts = {stored_contract_name(name) for name in desired.evidence}
        existing_contracts = {
            item.target.name
            for rule in existing.evidence_admission_policy.rules
            if rule.rule_id == "evidence"
            for item in rule.capture_contracts
        }
        if existing_contracts != wanted_contracts:
            return False
    if desired.canonical_form is not None and tuple(existing.canonical_form) != tuple(
        desired.canonical_form
    ):
        return False
    if (
        desired.referent_sensitivity is not None
        and existing.referent_sensitivity != desired.referent_sensitivity
    ):
        return False
    if (
        explicit_description
        and desired.description is not None
        and (existing.description != desired.description)
    ):
        return False
    return True


def _shared_predicate_signature(info: SubjectFieldInfo) -> tuple[Any, ...]:
    permitted_roles = tuple(info.spec.permitted_roles or (info.spec.role or "normative",))
    evidence = info.spec.evidence or (
        "captured" if set(permitted_roles) == {"observation"} else "self"
    )
    default_cf: tuple[str, ...] = (
        ("nfc", "trim") if info.field_type.kind in {"string", "enum", "enum_of"} else ()
    )
    canonical_form = (
        tuple(info.spec.canonical_form) if info.spec.canonical_form is not None else default_cf
    )
    contracts = tuple(sorted(set(info.spec.contracts))) if info.spec.contracts is not None else ()
    return (
        info.cardinality,
        info.field_type.model_dump(mode="json"),
        info.spec.role,
        permitted_roles,
        evidence,
        info.spec.revision_evidence or "replace",
        contracts,
        canonical_form,
        info.spec.referent_sensitivity or "identity",
    )


def subject_schema_inputs(
    models: Iterable[type[Subject]],
    *,
    existing_kinds: Mapping[str, Any] | None = None,
    existing_claim_types: Mapping[str, ClaimType] | None = None,
    localns: Mapping[str, Any] | None = None,
) -> list[SubjectKindInput | ClaimTypeInput | ClaimTypeSuccessionInput]:
    """Compile declarative ``Subject`` classes into canonical authoring input members.

    Skips kinds and ClaimTypes that already match accepted state. Groups shared
    predicates declared across multiple models, checks structural agreement, and
    emits their union of ``allowed_subject_kinds`` once. Emits
    ``ClaimTypeSuccessionInput(carry_all=True)`` when an accepted ClaimType
    changes structurally.
    """
    model_list = list(models)
    namespace: dict[str, Any] = {m.__name__: m for m in model_list}
    if localns:
        namespace.update(localns)

    known_kinds = dict(existing_kinds or {})
    known_types = dict(existing_claim_types or {})
    members: list[SubjectKindInput | ClaimTypeInput | ClaimTypeSuccessionInput] = []
    emitted_kinds: set[str] = set()
    emitted_predicates: set[str] = set()

    # Pass 1: emit SubjectKind declarations and collect field declarations grouped by predicate.
    grouped_fields: dict[str, list[tuple[str, SubjectFieldInfo]]] = {}
    predicate_order: list[str] = []

    for model in model_list:
        if not (isinstance(model, type) and issubclass(model, Subject) and model is not Subject):
            raise SchemaDefinitionError(f"expected a Subject subclass, got {model!r}")
        kind_name = model.subject_kind()
        fields = model.subject_fields(localns=namespace)
        key_infos = (
            tuple(fields[name] for name in model.key)
            if model.key
            else tuple(info for info in fields.values() if info.is_key)
        )
        key_predicates = tuple(info.predicate for info in key_infos)

        if kind_name not in emitted_kinds and kind_name not in known_kinds:
            if key_predicates:
                members.append(
                    SubjectKindInput(
                        kind="subject_kind",
                        name=kind_name,
                        description=model.description or (model.__doc__ or "").strip() or None,
                        keys=key_predicates,
                        uniqueness=model.uniqueness or "unique",
                    )
                )
            elif model.minted:
                members.append(
                    SubjectKindInput(
                        kind="subject_kind",
                        name=kind_name,
                        description=model.description or (model.__doc__ or "").strip() or None,
                        minted=True,
                    )
                )
            else:
                id_predicate = f"{kind_name}.id"
                if id_predicate not in emitted_predicates and id_predicate not in known_types:
                    id_record = ClaimTypeInputRecord(
                        predicate=id_predicate,
                        cardinality="one",
                        allowed_subject_kinds=(kind_name,),
                        value=StringType(min_len=1),
                        description=f"Identifier of {kind_name}",
                        evidence_requirement="none",
                        canonical_form=("nfc", "trim"),
                    )
                    members.append(
                        ClaimTypeInput(
                            kind="claim_type",
                            claim_type=lower_claim_type_input(id_record, tree={}),
                        )
                    )
                    emitted_predicates.add(id_predicate)
                members.append(
                    SubjectKindInput(
                        kind="subject_kind",
                        name=kind_name,
                        description=model.description or (model.__doc__ or "").strip() or None,
                        keys=(id_predicate,),
                        uniqueness=model.uniqueness or "unique",
                    )
                )
            emitted_kinds.add(kind_name)

        for info in fields.values():
            if info.predicate not in grouped_fields:
                grouped_fields[info.predicate] = []
                predicate_order.append(info.predicate)
            grouped_fields[info.predicate].append((kind_name, info))

    # Pass 2: validate shared predicates and emit one ClaimType / succession per predicate.
    for predicate in predicate_order:
        if predicate in emitted_predicates:
            continue
        emitted_predicates.add(predicate)
        group = grouped_fields[predicate]
        first_kind, first_info = group[0]
        if len(group) > 1:
            first_sig = _shared_predicate_signature(first_info)
            for other_kind, other_info in group[1:]:
                if _shared_predicate_signature(other_info) != first_sig:
                    raise SchemaDefinitionError(
                        f"shared predicate {predicate!r} declared with incompatible definitions on "
                        f"{first_kind!r} and {other_kind!r}"
                    )
        declared_kinds = tuple(sorted({k for k, _ in group}))
        explicit_descriptions = [
            info.spec.description for _, info in group if info.spec.description is not None
        ]
        explicit_desc = bool(explicit_descriptions)
        record = first_info.claim_type_input_record(first_kind).model_copy(
            update={
                "allowed_subject_kinds": declared_kinds,
                **({"description": explicit_descriptions[0]} if explicit_descriptions else {}),
            }
        )
        existing = known_types.get(predicate)
        if existing is None:
            lowered = lower_claim_type_input(record, tree={})
            members.append(ClaimTypeInput(kind="claim_type", claim_type=lowered))
        elif not _claim_type_matches(existing, record, explicit_description=explicit_desc):
            merged_kinds = tuple(sorted(set(existing.allowed_subject_kinds) | set(declared_kinds)))
            update_fields: dict[str, Any] = {"allowed_subject_kinds": merged_kinds}
            if not explicit_desc and existing.description is not None:
                update_fields["description"] = existing.description
            evolved = record.model_copy(update=update_fields)
            pred_tree = {claim_type_path(existing.predicate): render_claim_type(existing)}
            successor = lower_claim_type_input(evolved, tree=pred_tree)
            members.append(
                ClaimTypeSuccessionInput(
                    kind="claim_type_succession",
                    successor=successor,
                    carry_all=True,
                )
            )

    return members


_SUBJECT_RESERVED_FIELD_NAMES = (
    frozenset(name for name in dir(Subject) if not name.startswith("_"))
    | _RESERVED_CLASS_ATTRS
    | {"id", "ref", "claims", "proof", "conflicts"}
)


def safe_python_field_name(leaf: str) -> str:
    """Return a valid Python identifier for a ClaimType predicate leaf."""
    cleaned = re.sub(r"[^0-9a-zA-Z_]", "_", leaf)
    if not cleaned or cleaned[0].isdigit():
        cleaned = f"f_{cleaned}"
    if keyword.iskeyword(cleaned) or cleaned in _SUBJECT_RESERVED_FIELD_NAMES:
        cleaned = f"{cleaned}_"
    return cleaned


def kind_to_class_name(kind: str) -> str:
    """Convert a dotted or snake_case SubjectKind name into a clean PascalCase class name."""
    parts = [segment for chunk in kind.split(".") for segment in chunk.split("_") if segment]
    name = "".join(part[0].upper() + part[1:] for part in parts) or "Item"
    if name[0].isdigit() or keyword.iskeyword(name):
        name = f"Kind{name}"
    return name


__all__ = [
    "ContendedClaimError",
    "Field",
    "FieldSpec",
    "Ref",
    "SchemaDefinitionError",
    "Subject",
    "SubjectFieldInfo",
    "from_wire_claim_value",
    "kind_to_class_name",
    "normalize_subject_ref",
    "ref",
    "safe_python_field_name",
    "subject_schema_inputs",
    "to_wire_claim_value",
]
