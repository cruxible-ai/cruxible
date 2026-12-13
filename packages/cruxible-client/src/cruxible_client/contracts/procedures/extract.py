"""Flat typed JSON extract specs and CaptureKind JSON layout declarations.

``extract`` reads one JSON Capture's bytes as typed rows with Capture lineage.
``capture`` names a ``capture<K>`` field of an earlier acquiring call or native
Source read (``$steps.<alias>.<field>``); the field's accepted CaptureContract
declares JSON decoding and an optional :class:`CaptureLayout` describing its
header fields and named record sets.

:class:`DeclaredCaptureKind` pairs a kind's name, decoding, and layout for
provider registrations and binding coverage checks.
"""

from __future__ import annotations

import re
import unicodedata
from collections import deque
from collections.abc import Callable, Iterator
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from cruxible_client.contracts._capture_decodings import (
    DERIVED_CAPTURE_DECODINGS,
    CaptureCsvDecoding,
    CaptureDecoding,
)
from cruxible_client.contracts.canonical import ArtifactDigest, normalize_canonical, typed_digest
from cruxible_client.contracts.capability_fit import FitResult, Unfit
from cruxible_client.contracts.law_problems import LawProblem
from cruxible_client.contracts.procedures.model_base import (
    _ALIAS_RE,
    _canonical_identifier,
    _StrictProcedureModel,
)
from cruxible_client.contracts.provider_operations import ContractLookup
from cruxible_client.contracts.shapes import (
    ANY_CAPTURE_KIND,
    BoolType,
    CaptureType,
    Contract,
    ContractField,
    ContractRef,
    DateTimeType,
    DateType,
    DecimalType,
    FieldResultType,
    FieldType,
    IntType,
    ListType,
    StringType,
    all_field_refs,
    parse_contract_ref,
    parse_type,
    type_refs,
)

#: The immutable extractor version that reads each decoded format (JSON only).
EXTRACTOR_VERSIONS: dict[str, str] = {
    "json": "json-pointer-v1",
    "csv": "unsupported",
    "text": "unsupported",
    "bytes": "unsupported",
}

Parse = Literal["date", "datetime", "int", "decimal", "bool"]
_PARSE_TYPES: dict[str, FieldType] = {
    "date": DateType(),
    "datetime": DateTimeType(),
    "int": IntType(),
    "decimal": DecimalType(),
    "bool": BoolType(),
}

Projection = Literal["utc_date", "utc_start_of_day"]
#: Each projection's required ``parse`` and the type it yields. ``utc_date`` keeps
#: a moment's UTC calendar day; ``utc_start_of_day`` makes a day the moment it
#: begins (00:00 UTC), so a date-valued source field fits a datetime slot such
#: as a Claim's ``effective_from``. Both are declared reshapes: the value stays
#: ``extracted``.
PROJECTIONS: dict[str, tuple[Parse, FieldType]] = {
    "utc_date": ("datetime", DateType()),
    "utc_start_of_day": ("date", DateTimeType()),
}


class ExtractField(_StrictProcedureModel):
    """Where one JSON field is read, and how its lexeme becomes a typed value.

    ``at`` is a JSON Pointer relative to the record (or to the document, for a
    header field). ``parse`` converts a text lexeme (``date``, ``datetime``,
    ``int``, ``decimal``, ``bool``); ``type`` states the field's type where no
    row Contract does (keys and header fields); ``canonicalize: claim_type``
    matches an enum member case-insensitively. ``presence`` overrides the row
    Contract's optionality. ``project`` reshapes the parsed value: ``utc_date``
    (``parse: datetime``) keeps its UTC calendar day; ``utc_start_of_day``
    (``parse: date``) is that day at 00:00 UTC.
    """

    at: str = Field(min_length=1, max_length=512)
    type: str | None = Field(default=None, exclude_if=lambda value: value is None)
    project: Projection | None = Field(default=None, exclude_if=lambda value: value is None)
    parse: Parse | None = Field(default=None, exclude_if=lambda value: value is None)
    canonicalize: Literal["claim_type"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    presence: Literal["required", "optional"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @field_validator("type")
    @classmethod
    def _type(cls, value: str | None) -> str | None:
        if value is not None:
            parse_type(value)
        return value

    @model_validator(mode="after")
    def _projection(self) -> ExtractField:
        if self.project is not None and self.parse != PROJECTIONS[self.project][0]:
            raise ValueError(f"{self.project} requires parse: {PROJECTIONS[self.project][0]}")
        return self

    def field_type(self) -> FieldType:
        """The declared type; else the parse's type; else a string."""

        if self.project is not None:
            return PROJECTIONS[self.project][1]
        if self.type is not None:
            return parse_type(self.type)
        if self.parse is not None:
            return _PARSE_TYPES[self.parse]
        return StringType()


class CompleteWhen(_StrictProcedureModel):
    """The extract is complete only when the count stated at ``count_at`` is the records read."""

    count_at: str = Field(min_length=1, max_length=512)


class ExtractNode(_StrictProcedureModel):
    """Read one JSON Capture's records, typed, with per-field results and a completeness verdict."""

    kind: Literal["extract"] = "extract"
    node_id: str
    capture: str
    records: str = Field(min_length=1, max_length=512)
    complete_when: CompleteWhen | None = Field(default=None, exclude_if=lambda value: value is None)
    key: dict[str, ExtractField] = Field(default_factory=dict, exclude_if=lambda value: not value)
    duplicates: Literal["refuse_run", "refuse_key", "first"] = "refuse_key"
    only_keys: object = Field(default=None, exclude_if=lambda value: value is None)
    row: ContractRef
    fields: dict[str, ExtractField] = Field(min_length=1, max_length=256)
    header: dict[str, ExtractField] = Field(
        default_factory=dict, exclude_if=lambda value: not value
    )
    as_: str = Field(alias="as")
    next: str | None = None

    _only_keys = field_validator("only_keys", mode="before")(normalize_canonical)

    @field_validator("capture")
    @classmethod
    def _capture(cls, value: str) -> str:
        parts = value.split(".")
        if len(parts) != 3 or parts[0] != "$steps":
            raise ValueError("an extract reads one capture field: $steps.<alias>.<field>")
        for part in parts[1:]:
            _canonical_identifier(part, _ALIAS_RE, label="extract capture reference")
        return value

    @field_validator("key", "fields", "header")
    @classmethod
    def _names(cls, value: dict[str, ExtractField]) -> dict[str, ExtractField]:
        for name in value:
            _canonical_identifier(name, _ALIAS_RE, label="extract field")
        return dict(sorted(value.items(), key=lambda item: item[0].encode("utf-8")))

    @model_validator(mode="after")
    def _shape(self) -> ExtractNode:
        if self.records.count("*") > 1:
            raise ValueError("an extract's records selector has at most one '*'")
        if self.only_keys is not None and not self.key:
            raise ValueError("only_keys selects by key; declare the extract's key")
        overlap = set(self.key) & set(self.fields)
        if overlap:
            raise ValueError(f"a key field is not also a row field: {sorted(overlap)}")
        return self

    @property
    def capture_alias(self) -> str:
        return self.capture.split(".")[1]

    @property
    def capture_field(self) -> str:
        return self.capture.split(".")[2]


def extract_spec_digest(value: object) -> str:
    """A cache key for one declaration: the canonical digest of its JSON form."""

    def dumped(item: object) -> object:
        if isinstance(item, BaseModel):
            return item.model_dump(mode="json", by_alias=True)
        if isinstance(item, dict):
            return {str(key): dumped(member) for key, member in item.items()}
        if isinstance(item, list | tuple):
            return [dumped(member) for member in item]
        return item

    return typed_digest(
        ArtifactDigest, "cruxible-extract-spec-v1", {"declaration": dumped(value)}
    ).tagged


# -- CaptureKind JSON layout declarations ----------------------------------------------------

MAX_LAYOUT_HEADER_FIELDS = 64
MAX_LAYOUT_RECORD_SETS = 64
MAX_LAYOUT_KEY_PARTS = 16
MAX_LAYOUT_FIELDS = 256
DECLARED_CAPTURE_KIND_DIGEST_DOMAIN = "cruxible-declared-capture-kind-v1"
#: How a coverage gap renders the side that lacks an entry.
ABSENT = "absent"

_LAYOUT_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_FIELD_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,127}$")
_KIND_NAME_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,255}$")

LAYOUT_DECODING_UNSUPPORTED: Final = "cruxible.capture_kind.layout_decoding_unsupported"
LAYOUT_ROW_UNRESOLVED: Final = "cruxible.capture_kind.layout_row_unresolved"
LAYOUT_FIELD_UNKNOWN: Final = "cruxible.capture_kind.layout_field_unknown"
LAYOUT_FIELD_MISSING: Final = "cruxible.capture_kind.layout_field_missing"
LAYOUT_REF_UNRESOLVED: Final = "cruxible.capture_kind.layout_ref_unresolved"
LAYOUT_SUCCESSION_BREAK: Final = "cruxible.capture_kind.layout_succession_break"

#: Every code the layout law and the succession check return.
LayoutLawCode = Literal[
    "cruxible.capture_kind.layout_decoding_unsupported",
    "cruxible.capture_kind.layout_row_unresolved",
    "cruxible.capture_kind.layout_field_unknown",
    "cruxible.capture_kind.layout_field_missing",
    "cruxible.capture_kind.layout_ref_unresolved",
    "cruxible.capture_kind.layout_succession_break",
]


class _Shape(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, json_schema_mode_override="validation")


def _not_none(value: object) -> bool:
    return value is None


def _empty(value: object) -> bool:
    return not value


def _canonical(value: str, pattern: re.Pattern[str], *, label: str) -> str:
    if unicodedata.normalize("NFC", value) != value or not pattern.fullmatch(value):
        raise ValueError(f"{label} {value!r} is not a canonical lowercase identifier")
    return value


def validate_record_set_name(value: str) -> str:
    """A record set name: a canonical lowercase identifier of at most 64 characters."""

    return _canonical(value, _LAYOUT_NAME_RE, label="layout record set")


def validate_layout_field_name(value: str) -> str:
    """A header field, key part or row field name, as an extract field name."""

    return _canonical(value, _FIELD_NAME_RE, label="layout field")


def _sorted_rules(value: dict[str, ExtractField], *, label: str) -> dict[str, ExtractField]:
    for name in value:
        _canonical(name, _FIELD_NAME_RE, label=label)
    return dict(sorted(value.items(), key=lambda item: item[0].encode("utf-8")))


class LayoutRecordSet(_Shape):
    """One named JSON record set: path, optional key, row Contract, field rules, count_at."""

    at: str = Field(min_length=1, max_length=512)
    key: dict[str, ExtractField] = Field(
        default_factory=dict, max_length=MAX_LAYOUT_KEY_PARTS, exclude_if=_empty
    )
    row: ContractRef
    fields: dict[str, ExtractField] = Field(min_length=1, max_length=MAX_LAYOUT_FIELDS)
    count_at: str | None = Field(default=None, min_length=1, max_length=512, exclude_if=_not_none)

    @field_validator("row", mode="before")
    @classmethod
    def _row(cls, value: object) -> object:
        return parse_contract_ref(value) if isinstance(value, str) else value

    @field_validator("key")
    @classmethod
    def _key(cls, value: dict[str, ExtractField]) -> dict[str, ExtractField]:
        return _sorted_rules(value, label="layout key part")

    @field_validator("fields")
    @classmethod
    def _fields(cls, value: dict[str, ExtractField]) -> dict[str, ExtractField]:
        return _sorted_rules(value, label="layout field")

    @model_validator(mode="after")
    def _shape(self) -> LayoutRecordSet:
        if self.at.count("*") > 1:
            raise ValueError("a record set's path has at most one '*'")
        overlap = set(self.key) & set(self.fields)
        if overlap:
            raise ValueError(f"a key part is not also a row field: {sorted(overlap)}")
        return self


class CaptureLayout(_Shape):
    """A CaptureKind's declared JSON document shape: header fields and named record sets."""

    header: dict[str, ExtractField] = Field(
        default_factory=dict, max_length=MAX_LAYOUT_HEADER_FIELDS, exclude_if=_empty
    )
    records: dict[str, LayoutRecordSet] = Field(min_length=1, max_length=MAX_LAYOUT_RECORD_SETS)

    @field_validator("header")
    @classmethod
    def _header(cls, value: dict[str, ExtractField]) -> dict[str, ExtractField]:
        return _sorted_rules(value, label="layout header field")

    @field_validator("records")
    @classmethod
    def _records(cls, value: dict[str, LayoutRecordSet]) -> dict[str, LayoutRecordSet]:
        for name in value:
            validate_record_set_name(name)
        return dict(sorted(value.items(), key=lambda item: item[0].encode("utf-8")))

    def row_refs(self) -> tuple[ContractRef, ...]:
        """Every record set's row Contract, in record set order."""

        return tuple(item.row for item in self.records.values())


def layout_decoding_problem(layout: CaptureLayout, decoding: CaptureDecoding | None) -> str | None:
    """Why ``layout`` cannot sit on a kind with ``decoding``, or ``None``.

    Retains frozen CSV layout validation so historical CSV CaptureContracts and
    DeclaredCaptureKinds parse and verify cleanly; new authoring and live
    extraction are JSON-only.
    """

    if decoding is None:
        return "a layout needs the kind's decoding (json or csv)"
    if decoding.format not in DERIVED_CAPTURE_DECODINGS:
        return f"core reads a layout over json or csv, not {decoding.format}"
    if decoding.format == "csv":
        if layout.header:
            return "a CSV layout declares no header fields"
        for name, item in layout.records.items():
            if item.at != "/*":
                return f"CSV record set {name!r} is at /*: every data row"
            if item.count_at is not None:
                return f"CSV record set {name!r} declares no count_at"
    return None


class DeclaredCaptureKind(_Shape):
    """A CaptureKind's name, decoding and layout: what a provider copies and promises."""

    name: str
    decoding: CaptureDecoding | None = Field(default=None, exclude_if=_not_none)
    layout: CaptureLayout | None = Field(default=None, exclude_if=_not_none)

    _name = field_validator("name")(
        lambda value: _canonical(value, _KIND_NAME_RE, label="CaptureKind name")
    )

    @model_validator(mode="after")
    def _layout(self) -> DeclaredCaptureKind:
        if self.layout is not None:
            problem = layout_decoding_problem(self.layout, self.decoding)
            if problem is not None:
                raise ValueError(problem)
        return self


def declared_capture_kind_digest(kind: DeclaredCaptureKind) -> ArtifactDigest:
    """The digest of one declared copy (name, decoding, layout), for ``built_against``."""

    return typed_digest(
        ArtifactDigest, DECLARED_CAPTURE_KIND_DIGEST_DOMAIN, kind.model_dump(mode="json")
    )


def capture_kinds_of(field_type: FieldType) -> Iterator[str]:
    """Every named CaptureKind (``capture<K>``, K not ``*``) one type names directly."""

    if isinstance(field_type, CaptureType):
        if field_type.capture_kind != ANY_CAPTURE_KIND:
            yield field_type.capture_kind
    elif isinstance(field_type, ListType):
        yield from capture_kinds_of(field_type.item)
    elif isinstance(field_type, FieldResultType):
        yield from capture_kinds_of(field_type.value)


def layout_rule_types(layout: CaptureLayout) -> Iterator[tuple[str, FieldType]]:
    """Each field rule's effective type with its entry path."""

    for name, rule in layout.header.items():
        yield f"header.{name}", rule.field_type()
    for set_name, item in layout.records.items():
        for part, rule in item.key.items():
            yield f"records.{set_name}.key.{part}", rule.field_type()
        for field, rule in item.fields.items():
            yield f"records.{set_name}.fields.{field}", rule.field_type()


def evaluate_layout_law(
    layout: CaptureLayout,
    *,
    decoding: CaptureDecoding | None,
    resolve: ContractLookup,
    capture_kind_exists: Callable[[str], bool] | None = None,
) -> tuple[LawProblem, ...]:
    """Judge one JSON layout against its kind's decoding and the definitions it names."""

    problems: list[LawProblem] = []
    decoding_problem = layout_decoding_problem(layout, decoding)
    if decoding_problem is not None:
        problems.append(LawProblem(LAYOUT_DECODING_UNSUPPORTED, decoding_problem))
    pending: deque[tuple[ContractRef, str]] = deque()
    kinds: dict[str, str] = {}

    def reached(contract: Contract, where: str) -> None:
        through = f"{where} via {contract.ref.spelling}"
        pending.extend((nested, through) for nested in all_field_refs(contract))
        for field_name, declared in contract.fields.items():
            for kind in capture_kinds_of(declared.type):
                kinds.setdefault(kind, f"{through}.{field_name}")

    for name, item in layout.records.items():
        row = resolve(item.row)
        if row is None:
            problems.append(
                LawProblem(
                    LAYOUT_ROW_UNRESOLVED,
                    f"record set {name!r}: row {item.row.spelling} is not an accepted Contract"
                    + (" at its pinned digest." if item.row.digest is not None else "."),
                )
            )
            continue
        reached(row, f"records.{name}.row")
        unknown = sorted(set(item.fields) - set(row.fields))
        if unknown:
            problems.append(
                LawProblem(
                    LAYOUT_FIELD_UNKNOWN,
                    f"record set {name!r} reads fields its row Contract {item.row.spelling} "
                    f"does not declare: {unknown}",
                )
            )
        for field in sorted(set(row.fields) - set(item.fields)):
            problems.append(
                LawProblem(
                    LAYOUT_FIELD_MISSING,
                    f"records.{name}.fields.{field}: row Contract {item.row.spelling} declares "
                    f"{field!r}, which the record set gives no field rule; every row field needs "
                    "a rule, so each record is a whole record of its row",
                )
            )
    for entry, field_type in layout_rule_types(layout):
        pending.extend((ref, entry) for ref in type_refs(field_type))
        for kind in capture_kinds_of(field_type):
            kinds.setdefault(kind, entry)
    seen: set[tuple[str, int, str | None]] = set()
    while pending:
        ref, where = pending.popleft()
        key = (ref.name, ref.version, ref.digest)
        if key in seen:
            continue
        seen.add(key)
        found = resolve(ref)
        if found is None:
            problems.append(
                LawProblem(
                    LAYOUT_REF_UNRESOLVED,
                    f"{where}: {ref.spelling} is not an accepted Contract"
                    + (" at its pinned digest." if ref.digest is not None else "."),
                )
            )
            continue
        reached(found, where)
    if capture_kind_exists is not None:
        for kind, where in kinds.items():
            if not capture_kind_exists(kind):
                problems.append(
                    LawProblem(
                        LAYOUT_REF_UNRESOLVED,
                        f"{where}: capture<{kind}> names no CaptureKind here.",
                    )
                )
    return tuple(dict.fromkeys(problems))


def layout_succession_message(entry: str) -> str:
    """The refusal text for a successor that changes ``entry`` instead of growing."""

    return (
        f"layout entry {entry} changes on succession; a layout may only add header fields, "
        "record sets, and optional row fields: declare a new kind"
    )


def _same_ref(left: ContractRef, right: ContractRef) -> bool:
    return (left.name, left.version, left.digest) == (right.name, right.version, right.digest)


def _field_shape(field: ContractField) -> dict[str, object]:
    return field.model_dump(mode="json", exclude={"description"})


def layout_successor_break(
    previous: CaptureLayout | None,
    successor: CaptureLayout | None,
    *,
    resolve: ContractLookup,
) -> str | None:
    """Name the first layout entry a kind's successor changes instead of growing, or ``None``."""

    if previous is None:
        return None
    if successor is None:
        return "layout"
    for name, rule in previous.header.items():
        if successor.header.get(name) != rule:
            return f"header.{name}"
    for name, old in previous.records.items():
        entry = f"records.{name}"
        new = successor.records.get(name)
        if new is None:
            return entry
        if new.at != old.at:
            return f"{entry}.at"
        if new.key != old.key:
            return f"{entry}.key"
        if new.count_at != old.count_at:
            return f"{entry}.count_at"
        for field, rule in old.fields.items():
            if new.fields.get(field) != rule:
                return f"{entry}.fields.{field}"
        added_rules = set(new.fields) - set(old.fields)
        if _same_ref(old.row, new.row):
            if added_rules:
                return f"{entry}.fields.{sorted(added_rules)[0]}"
            continue
        if new.row.name != old.row.name or new.row.version <= old.row.version:
            return f"{entry}.row"
        old_row, new_row = resolve(old.row), resolve(new.row)
        if old_row is None or new_row is None:
            return f"{entry}.row"
        for field, declared in old_row.fields.items():
            moved = new_row.fields.get(field)
            if moved is None or _field_shape(moved) != _field_shape(declared):
                return f"{entry}.row.{field}"
        added_fields = set(new_row.fields) - set(old_row.fields)
        for field in sorted(added_fields):
            if not new_row.fields[field].optional:
                return f"{entry}.row.{field}"
        if added_rules != added_fields:
            missing = sorted(added_rules ^ added_fields)
            return f"{entry}.fields.{missing[0]}"
    return None


class LayoutGap(_Shape):
    """The first layout entry a producer's declaration does not cover, with both sides."""

    entry: str = Field(min_length=1)
    producer: str
    reader: str


TypeFit = Callable[[FieldType, FieldType], FitResult]
RowFit = Callable[[ContractRef, ContractRef], FitResult]


def render_field_rule(rule: ExtractField) -> str:
    """One field rule as plain text: ``at /count, parse int``."""

    parts = [f"at {rule.at}"]
    for name in ("type", "parse", "project", "canonicalize", "presence"):
        value = getattr(rule, name)
        if value is not None:
            parts.append(f"{name} {value}")
    return ", ".join(parts)


def _policy(rule: ExtractField) -> tuple[object, ...]:
    return (rule.at, rule.parse, rule.project, rule.canonicalize, rule.presence)


def _rule_gap(
    entry: str, producer: ExtractField | None, reader: ExtractField, type_fits: TypeFit
) -> LayoutGap | None:
    if producer is None:
        return LayoutGap(entry=entry, producer=ABSENT, reader=render_field_rule(reader))
    if _policy(producer) != _policy(reader):
        return LayoutGap(
            entry=entry, producer=render_field_rule(producer), reader=render_field_rule(reader)
        )
    fit = type_fits(producer.field_type(), reader.field_type())
    if isinstance(fit, Unfit):
        return LayoutGap(entry=f"{entry}.type", producer=fit.sender, reader=fit.receiver)
    return None


def _render_decoding_value(value: object) -> str:
    if value is None:
        return ABSENT
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _decoding_gap(
    producer: CaptureDecoding | None, reader: CaptureDecoding | None
) -> LayoutGap | None:
    """The first decoding entry that differs: format, encoding, then CSV dialect."""

    produced_format = ABSENT if producer is None else producer.format
    read_format = ABSENT if reader is None else reader.format
    if produced_format != read_format:
        return LayoutGap(entry="decoding.format", producer=produced_format, reader=read_format)
    if producer is None or reader is None:
        return None
    if producer.encoding != reader.encoding:
        return LayoutGap(
            entry="decoding.encoding", producer=producer.encoding, reader=reader.encoding
        )
    if producer.csv is None or reader.csv is None:
        return None
    for field in CaptureCsvDecoding.model_fields:
        offered, wanted = getattr(producer.csv, field), getattr(reader.csv, field)
        if offered != wanted:
            return LayoutGap(
                entry=f"decoding.dialect.{field}",
                producer=_render_decoding_value(offered),
                reader=_render_decoding_value(wanted),
            )
    return None


def _may_reach_capture(field_type: FieldType) -> bool:
    """Whether a rule type names a ``capture<J>`` or a Contract (whose fields may)."""

    return next(capture_kinds_of(field_type), None) is not None or bool(type_refs(field_type))


def _shared_layout_gap(
    layout: CaptureLayout, *, type_fits: TypeFit, row_fits: RowFit
) -> LayoutGap | None:
    for name, rule in layout.header.items():
        field_type = rule.field_type()
        if _may_reach_capture(field_type):
            fit = type_fits(field_type, field_type)
            if isinstance(fit, Unfit):
                return LayoutGap(
                    entry=f"header.{name}.type", producer=fit.sender, reader=fit.receiver
                )
    for set_name, item in layout.records.items():
        entry = f"records.{set_name}"
        reaching = [
            (f"{entry}.{group}.{name}", field_type)
            for group, rules in (("key", item.key), ("fields", item.fields))
            for name, rule in rules.items()
            if _may_reach_capture(field_type := rule.field_type())
        ]
        row = row_fits(item.row, item.row)
        if isinstance(row, Unfit):
            return LayoutGap(
                entry=f"{entry}.row.{row.path}", producer=row.sender, reader=row.receiver
            )
        for rule_entry, field_type in reaching:
            fit = type_fits(field_type, field_type)
            if isinstance(fit, Unfit):
                return LayoutGap(
                    entry=f"{rule_entry}.type", producer=fit.sender, reader=fit.receiver
                )
    return None


def layout_covers(
    producer: DeclaredCaptureKind,
    reader: DeclaredCaptureKind,
    *,
    type_fits: TypeFit,
    row_fits: RowFit,
) -> LayoutGap | None:
    """``None`` when the producer's declared JSON layout covers the reader's, else the first gap."""

    if producer.name != reader.name:
        return LayoutGap(entry="name", producer=producer.name, reader=reader.name)
    wanted = reader.layout
    if wanted is None:
        return None
    if producer == reader:
        return _shared_layout_gap(wanted, type_fits=type_fits, row_fits=row_fits)
    offered = producer.layout
    if offered is None:
        return LayoutGap(
            entry="layout", producer=ABSENT, reader="record sets " + ", ".join(wanted.records)
        )
    gap = _decoding_gap(producer.decoding, reader.decoding)
    if gap is not None:
        return gap
    for name, rule in wanted.header.items():
        gap = _rule_gap(f"header.{name}", offered.header.get(name), rule, type_fits)
        if gap is not None:
            return gap
    for name, wanted_set in wanted.records.items():
        entry = f"records.{name}"
        offered_set = offered.records.get(name)
        if offered_set is None:
            return LayoutGap(entry=entry, producer=ABSENT, reader=f"at {wanted_set.at}")
        if offered_set.at != wanted_set.at:
            return LayoutGap(entry=f"{entry}.at", producer=offered_set.at, reader=wanted_set.at)
        for part in sorted(set(wanted_set.key) | set(offered_set.key)):
            offered_part, wanted_part = offered_set.key.get(part), wanted_set.key.get(part)
            if offered_part != wanted_part:
                return LayoutGap(
                    entry=f"{entry}.key.{part}",
                    producer=ABSENT if offered_part is None else render_field_rule(offered_part),
                    reader=ABSENT if wanted_part is None else render_field_rule(wanted_part),
                )
        if wanted_set.count_at is not None and offered_set.count_at != wanted_set.count_at:
            return LayoutGap(
                entry=f"{entry}.count_at",
                producer=offered_set.count_at or ABSENT,
                reader=wanted_set.count_at,
            )
        row = row_fits(offered_set.row, wanted_set.row)
        if isinstance(row, Unfit):
            return LayoutGap(
                entry=f"{entry}.row.{row.path}", producer=row.sender, reader=row.receiver
            )
        for field, rule in wanted_set.fields.items():
            gap = _rule_gap(
                f"{entry}.fields.{field}", offered_set.fields.get(field), rule, type_fits
            )
            if gap is not None:
                return gap
    return None


__all__ = [
    "ABSENT",
    "DECLARED_CAPTURE_KIND_DIGEST_DOMAIN",
    "EXTRACTOR_VERSIONS",
    "LAYOUT_DECODING_UNSUPPORTED",
    "LAYOUT_FIELD_MISSING",
    "LAYOUT_FIELD_UNKNOWN",
    "LAYOUT_REF_UNRESOLVED",
    "LAYOUT_ROW_UNRESOLVED",
    "LAYOUT_SUCCESSION_BREAK",
    "MAX_LAYOUT_FIELDS",
    "MAX_LAYOUT_HEADER_FIELDS",
    "MAX_LAYOUT_KEY_PARTS",
    "MAX_LAYOUT_RECORD_SETS",
    "CaptureLayout",
    "CompleteWhen",
    "DeclaredCaptureKind",
    "ExtractField",
    "ExtractNode",
    "LayoutGap",
    "LayoutLawCode",
    "LayoutRecordSet",
    "PROJECTIONS",
    "Parse",
    "Projection",
    "RowFit",
    "TypeFit",
    "capture_kinds_of",
    "declared_capture_kind_digest",
    "evaluate_layout_law",
    "extract_spec_digest",
    "layout_covers",
    "layout_decoding_problem",
    "layout_rule_types",
    "layout_succession_message",
    "layout_successor_break",
    "render_field_rule",
    "validate_layout_field_name",
    "validate_record_set_name",
]
