"""Contracts: one data shape, its field-type grammar, typed values and edges.

A Contract is a named, versioned, immutable data shape (``contracts/<name>/v<N>.json``).
Every field has a declared type from one closed grammar. There is no ``json``
type and no untyped map: an opaque blob enters as a Capture. A list always
states ``max_items``. No type names a Claim, a statement, a role, a predicate,
``revises`` or ``retires``: those are decided by core, never carried as data.

This module is a library. It holds the type grammar (structured models and the
author spelling, ``decimal{0..1}``, ``list<int>{max_items: 10}``,
``security.declined@1``), the Contract artifact with its path, digest and
canonical bytes, the runtime value shapes (``field_result``, ``record``,
``result``, ``refusal``), a value validator that never raises on a field
problem, the edge rule :func:`assignable`, explicit casts, and the closed
three-valued predicate evaluator.
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Context, Decimal, InvalidOperation
from typing import Annotated, Any, Literal, Protocol, TypeAlias, cast

from pydantic import (
    BaseModel,
    ConfigDict,
    Discriminator,
    Field,
    StrictBool,
    StrictStr,
    Tag,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_validator,
)

from cruxible_client.contracts.artifacts import ArtifactIdentity, ArtifactLifecycle
from cruxible_client.contracts.canonical import (
    ArtifactDigest,
    pretty_canonical_bytes,
    typed_digest,
)
from cruxible_client.contracts.errors import FormatError, path_addressable_refusal
from cruxible_client.contracts.refs import Ref
from cruxible_client.contracts.temporal import format_datetime, parse_datetime

CONTRACT_ARTIFACT_FORMAT = "cruxible-contract-v1"
CONTRACT_DIGEST_DOMAIN = "cruxible-contract-v1"
CONTRACT_PREFIX = "contracts/"
CONTRACT_PIN_ROLE = "contract"
#: Refusal codes a Contract definition can earn.
CONTRACT_TYPE_REFUSED = "contract_type_refused"
CONTRACT_TYPE_INVALID = "contract_type_invalid"

MAX_CONTRACT_FIELDS = 256
MAX_LIST_ITEMS = 1_000_000
MAX_TYPE_DEPTH = 16
MAX_ENUM_MEMBERS = 1024
MAX_VARIANT_ARMS = 64

_CONTRACT_NAME_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,127}$")
_FIELD_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_KIND_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}(?:\.[a-z][a-z0-9_]{0,63})*$")
_ARTIFACT_NAME_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,255}$")
_PREDICATE_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}(?:\.[a-z][a-z0-9_]{0,63})+$")
_CONTRACT_PATH_RE = re.compile(r"^contracts/([a-z][a-z0-9_.-]{0,127})/v([1-9][0-9]{0,8})\.json$")
_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")

#: Type spellings refused at definition time. ``json`` and untyped maps carry no
#: shape; the others name what only core decides about a Claim.
REFUSED_TYPE_NAMES = frozenset(
    {
        "json",
        "object",
        "map",
        "dict",
        "any",
        "claim",
        "claims",
        "claim_ref",
        "statement",
        "role",
        "predicate",
        "revises",
        "retires",
    }
)


class ContractFormatError(FormatError, ValueError):
    """A Contract artifact, path, or type spelling is invalid.

    Also a ``ValueError``, so a bad spelling inside a model validates as an
    ordinary validation failure that :func:`contract_type_refusal` can read.
    """

    code: str = CONTRACT_TYPE_INVALID


class ContractTypeRefused(ContractFormatError):
    """A field type the grammar refuses at definition time (``contract_type_refused``)."""

    code = CONTRACT_TYPE_REFUSED


class _Shape(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, json_schema_mode_override="validation")


def _nfc_identifier(value: str, pattern: re.Pattern[str], *, label: str) -> str:
    if unicodedata.normalize("NFC", value) != value or not pattern.fullmatch(value):
        raise ValueError(f"{label} {value!r} is not a canonical identifier")
    return value


def _not_none(value: object) -> bool:
    return value is None


# -- the field-type grammar ---------------------------------------------------------


class ContractRef(_Shape):
    """A pin to one Contract version. Authors write ``name@N``; acceptance adds the digest."""

    name: str
    version: int = Field(ge=1, le=999_999_999)
    digest: str | None = Field(default=None, exclude_if=_not_none)

    _name = field_validator("name")(
        lambda value: _nfc_identifier(value, _CONTRACT_NAME_RE, label="Contract name")
    )

    @field_validator("digest")
    @classmethod
    def _digest(cls, value: str | None) -> str | None:
        if value is not None and not _DIGEST_RE.fullmatch(value):
            raise ValueError("a Contract pin digest is a sha256 digest")
        return value

    @property
    def identity(self) -> ArtifactIdentity:
        return contract_identity(self.name, self.version)

    @property
    def spelling(self) -> str:
        return f"{self.name}@{self.version}"


class StringType(_Shape):
    kind: Literal["string"] = "string"
    pattern: str | None = Field(default=None, exclude_if=_not_none)
    min_len: int | None = Field(default=None, ge=0, exclude_if=_not_none)
    max_len: int | None = Field(default=None, ge=0, exclude_if=_not_none)

    @model_validator(mode="after")
    def _bounds(self) -> StringType:
        if self.pattern is not None:
            try:
                re.compile(self.pattern)
            except re.error as exc:
                raise ValueError(f"string pattern does not compile: {exc}") from exc
        if self.min_len is not None and self.max_len is not None and self.min_len > self.max_len:
            raise ValueError("string min_len exceeds max_len")
        return self


class IntType(_Shape):
    kind: Literal["int"] = "int"
    min: int | None = Field(default=None, exclude_if=_not_none)
    max: int | None = Field(default=None, exclude_if=_not_none)

    @model_validator(mode="after")
    def _bounds(self) -> IntType:
        if self.min is not None and self.max is not None and self.min > self.max:
            raise ValueError("int min exceeds max")
        return self


class DecimalType(_Shape):
    """A decimal; bounds are canonical decimal strings, never floats."""

    kind: Literal["decimal"] = "decimal"
    min: str | None = Field(default=None, exclude_if=_not_none)
    max: str | None = Field(default=None, exclude_if=_not_none)

    @field_validator("min", "max", mode="before")
    @classmethod
    def _decimal(cls, value: object) -> object:
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
            raise ValueError("decimal bounds are written as decimal strings or integers")
        try:
            parsed = Decimal(str(value))
        except InvalidOperation as exc:
            raise ValueError(f"decimal bound {value!r} is not a decimal") from exc
        if not parsed.is_finite():
            raise ValueError("decimal bounds are finite")
        return _decimal_text(parsed)

    @model_validator(mode="after")
    def _bounds(self) -> DecimalType:
        if self.min is not None and self.max is not None and Decimal(self.min) > Decimal(self.max):
            raise ValueError("decimal min exceeds max")
        return self


class NumberType(_Shape):
    """A number, integral or not. Its canonical encoding is an integer when the value
    is integral and canonical decimal text otherwise, so ``1`` and ``1.0`` are equal
    (:func:`canonical_number`). Bounds are canonical decimal strings, never floats."""

    kind: Literal["number"] = "number"
    min: str | None = Field(default=None, exclude_if=_not_none)
    max: str | None = Field(default=None, exclude_if=_not_none)

    @field_validator("min", "max", mode="before")
    @classmethod
    def _decimal(cls, value: object) -> object:
        return DecimalType._decimal(value)

    @model_validator(mode="after")
    def _bounds(self) -> NumberType:
        if self.min is not None and self.max is not None and Decimal(self.min) > Decimal(self.max):
            raise ValueError("number min exceeds max")
        return self


def canonical_number(value: object) -> int | str:
    """A number's canonical encoding: an integer when integral, else canonical decimal text.

    ``1``, ``"1"``, ``"1.0"`` and ``Decimal("1.00")`` all encode as ``1``;
    ``"0.50"`` encodes as ``"0.5"``. Floats, booleans and non-finite values refuse.
    """

    if isinstance(value, bool) or not isinstance(value, (int, str, Decimal)):
        raise ValueError(f"{value!r} is not a number")
    if isinstance(value, int):
        return value
    try:
        number = Decimal(value.strip() if isinstance(value, str) else value)
    except InvalidOperation as exc:
        raise ValueError(f"{value!r} is not a number") from exc
    if not number.is_finite():
        raise ValueError(f"{value!r} is not a finite number")
    if number == number.to_integral_value():
        return int(number)
    return _decimal_text(number)


class BoolType(_Shape):
    kind: Literal["bool"] = "bool"


class DateType(_Shape):
    kind: Literal["date"] = "date"


class DateTimeType(_Shape):
    kind: Literal["datetime"] = "datetime"


class DurationType(_Shape):
    kind: Literal["duration"] = "duration"


def _not_true(value: object) -> bool:
    return value is not True


class EnumType(_Shape):
    """A closed set of string members.

    ``ordered`` (compiler revision 74) declares the members in ascending rank:
    the first is lowest, the last highest. Queries then compare and order the
    stored member strings by that rank; values are never remapped. Unordered,
    the field is omitted from the canonical bytes, so existing digests hold.
    """

    kind: Literal["enum"] = "enum"
    members: tuple[str, ...] = Field(min_length=1, max_length=MAX_ENUM_MEMBERS)
    ordered: StrictBool = Field(default=False, exclude_if=_not_true)

    def rank(self, member: object) -> int | None:
        """The declared rank of ``member`` (0 is lowest), or None when not a member."""

        if not isinstance(member, str):
            return None
        try:
            return self.members.index(member)
        except ValueError:
            return None

    @field_validator("members")
    @classmethod
    def _members(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(value)) != len(value):
            raise ValueError("enum members are unique")
        for member in value:
            if not member or unicodedata.normalize("NFC", member) != member:
                raise ValueError("enum members are non-empty NFC strings")
        return value


class EnumOfType(_Shape):
    """The members a ClaimType's enum value admits, read from that ClaimType."""

    kind: Literal["enum_of"] = "enum_of"
    claim_type: str

    _claim_type = field_validator("claim_type")(
        lambda value: _nfc_identifier(value, _PREDICATE_RE, label="enum_of ClaimType")
    )


class ListType(_Shape):
    kind: Literal["list"] = "list"
    item: FieldType
    max_items: int = Field(ge=1, le=MAX_LIST_ITEMS)

    @model_validator(mode="before")
    @classmethod
    def _required_bound(cls, data: Any) -> Any:
        if isinstance(data, Mapping) and data.get("max_items") is None:
            raise ContractTypeRefused("a list type requires max_items")
        return data


class NestedType(_Shape):
    """A field holding one record of another Contract version."""

    kind: Literal["contract"] = "contract"
    contract: ContractRef


class VariantType(_Shape):
    """A tagged choice; each arm is one Contract version."""

    kind: Literal["variant"] = "variant"
    arms: dict[str, ContractRef] = Field(min_length=1, max_length=MAX_VARIANT_ARMS)

    @field_validator("arms")
    @classmethod
    def _arms(cls, value: dict[str, ContractRef]) -> dict[str, ContractRef]:
        for tag in value:
            _nfc_identifier(tag, _FIELD_NAME_RE, label="variant tag")
        return value


class KeyType(_Shape):
    """A Subject key of one kind; core canonicalizes it with the kind's identity rule.

    The value is the key: the bare value for a one-key kind, or a mapping of
    every key part to its value for a composite one (canonically keyed by each
    part's last name under the kind; a conversion also reads full predicates).
    Core canonicalizes each part with its key ClaimType's canonical form and the
    SubjectKind's normalizer for it.
    """

    kind: Literal["key"] = "key"
    subject_kind: str

    _subject_kind = field_validator("subject_kind")(
        lambda value: _nfc_identifier(value, _KIND_NAME_RE, label="SubjectKind")
    )


class KeyPartType(_Shape):
    """``key_part<K:part>``: one key part of kind ``K``, canonicalized by that part's rule.

    ``part`` names the key ClaimType by predicate or by its last name under the
    kind (``key_part<security.vulnerability:cve_id>``).
    """

    kind: Literal["key_part"] = "key_part"
    subject_kind: str
    part: str

    _subject_kind = field_validator("subject_kind")(
        lambda value: _nfc_identifier(value, _KIND_NAME_RE, label="SubjectKind")
    )
    _part = field_validator("part")(
        lambda value: _nfc_identifier(value, _KIND_NAME_RE, label="key part")
    )


class SubjectType(_Shape):
    """A Subject of one of the explicitly named kinds, in canonical order."""

    kind: Literal["subject"] = "subject"
    subject_kinds: tuple[str, ...] = Field(min_length=1)

    @field_validator("subject_kinds")
    @classmethod
    def _kinds(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(value)) != len(value):
            raise ValueError("subject union members must be unique")
        for member in value:
            _nfc_identifier(member, _KIND_NAME_RE, label="SubjectKind")
        return tuple(sorted(value, key=lambda member: member.encode("utf-8")))


#: ``capture<*>``: a Capture of any CaptureKind.
ANY_CAPTURE_KIND = "*"


class CaptureType(_Shape):
    """Retained bytes of one CaptureKind (``*``: any), by Capture digest."""

    kind: Literal["capture"] = "capture"
    capture_kind: str

    _capture_kind = field_validator("capture_kind")(
        lambda value: (
            value
            if value == ANY_CAPTURE_KIND
            else _nfc_identifier(value, _ARTIFACT_NAME_RE, label="CaptureKind")
        )
    )


class FieldResultType(_Shape):
    """``variant{present: {value: T, at}, absent: {}, invalid: {problem}}``."""

    kind: Literal["field_result"] = "field_result"
    value: FieldType


class RecordType(_Shape):
    """``{record: <locator>, key, fields: {f: field_result<C.f>}}``."""

    kind: Literal["record"] = "record"
    contract: ContractRef


class ResultType(_Shape):
    """``variant{record: record<C>, invalid_record, duplicate}``; consumed via ``.records``."""

    kind: Literal["result"] = "result"
    contract: ContractRef


class RefusalType(_Shape):
    """One operation refusal code's typed body."""

    kind: Literal["refusal"] = "refusal"
    contract: ContractRef


FieldType: TypeAlias = Annotated[
    StringType
    | IntType
    | DecimalType
    | NumberType
    | BoolType
    | DateType
    | DateTimeType
    | DurationType
    | EnumType
    | EnumOfType
    | ListType
    | NestedType
    | VariantType
    | KeyType
    | KeyPartType
    | SubjectType
    | CaptureType
    | FieldResultType
    | RecordType
    | ResultType
    | RefusalType,
    Field(discriminator="kind"),
]

ListType.model_rebuild()
FieldResultType.model_rebuild()
_FIELD_TYPE: Any = TypeAdapter(FieldType)

_SCALAR_KINDS = frozenset(
    {"string", "int", "decimal", "number", "bool", "date", "datetime", "duration"}
)
_SIMPLE_TYPES: dict[str, type[_Shape]] = {
    "bool": BoolType,
    "date": DateType,
    "datetime": DateTimeType,
    "duration": DurationType,
}


def _refused_type_message(name: str) -> str:
    if name.lower() in {"json", "object", "map", "dict", "any"}:
        return (
            f"the field type {name!r} is refused: declare its shape -- a nested Contract "
            "(name@N), list<T>{max_items: N}, a variant{...}, or a capture<K> for opaque bytes"
        )
    return (
        f"the field type {name!r} is refused: only core decides what a Claim is; "
        "declare a typed value shape"
    )


def _refuse_structured(value: object, *, depth: int = 0) -> None:
    """Refuse the definition-time exclusions in a structured (wire) type."""

    if depth > MAX_TYPE_DEPTH:
        raise ContractFormatError("a field type nests too deeply")
    if isinstance(value, BaseModel):
        return
    if isinstance(value, str):
        return
    if not isinstance(value, Mapping):
        return
    kind = value.get("kind")
    if isinstance(kind, str) and kind in REFUSED_TYPE_NAMES:
        raise ContractTypeRefused(_refused_type_message(kind))
    if kind == "list" and value.get("max_items") is None:
        raise ContractTypeRefused("a list type requires max_items")
    for key in ("item", "value"):
        if key in value:
            _refuse_structured(value[key], depth=depth + 1)


# -- the author spelling --------------------------------------------------------------


class _Spelling:
    """A small recursive-descent reader for one type spelling."""

    _TOKEN = re.compile(
        r'\s*(?:(?P<str>"(?:[^"\\]|\\.)*")|(?P<num>-?[0-9]+(?:\.[0-9]+)?)'
        r"|(?P<range>\.\.)|(?P<name>[A-Za-z_][A-Za-z0-9_.\-]*)|(?P<sym>[<>{}\[\],:@?|=*]))"
    )

    def __init__(self, text: str) -> None:
        self.text = text
        self.tokens: list[tuple[str, str]] = []
        position = 0
        while position < len(text):
            match = self._TOKEN.match(text, position)
            if match is None or match.end() == position:
                if text[position:].strip() == "":
                    break
                raise ContractFormatError(
                    f"cannot read the type {text!r} at {position}" + _enum_spelling_hint(text)
                )
            group = match.lastgroup
            assert group is not None
            self.tokens.append((group, match.group(group)))
            position = match.end()
        self.index = 0

    def peek(self, offset: int = 0) -> tuple[str, str] | None:
        at = self.index + offset
        return self.tokens[at] if at < len(self.tokens) else None

    def take(self, kind: str | None = None, value: str | None = None) -> tuple[str, str]:
        token = self.peek()
        if (
            token is None
            or (kind is not None and token[0] != kind)
            or (value is not None and token[1] != value)
        ):
            expected = value or kind or "a token"
            raise ContractFormatError(f"the type {self.text!r} expected {expected}")
        self.index += 1
        return token

    def at_symbol(self, value: str) -> bool:
        token = self.peek()
        return token is not None and token == ("sym", value)

    def done(self) -> bool:
        return self.index >= len(self.tokens)


def _read_type(reader: _Spelling, depth: int = 0) -> dict[str, Any]:
    if depth > MAX_TYPE_DEPTH:
        raise ContractFormatError("a field type nests too deeply")
    _kind, name = reader.take("name")
    lowered = name.lower()
    if lowered in REFUSED_TYPE_NAMES:
        raise ContractTypeRefused(_refused_type_message(name))
    if reader.at_symbol("@"):
        reader.take("sym", "@")
        _n, version = reader.take("num")
        return {"kind": "contract", "contract": _ref(name, version)}
    if name == "string":
        return {"kind": "string", **_read_refinement(reader, ("pattern", "min_len", "max_len"))}
    if name in ("int", "decimal", "number"):
        return {"kind": name, **_read_refinement(reader, ("min", "max"), numeric=name)}
    if name in _SIMPLE_TYPES:
        return {"kind": name}
    if name in ("enum", "ordered_enum"):
        try:
            reader.take("sym", "[")
            members = [_read_literal_text(reader)]
            while reader.at_symbol(","):
                reader.take("sym", ",")
                members.append(_read_literal_text(reader))
            reader.take("sym", "]")
        except ContractFormatError as error:
            raise ContractFormatError(str(error) + _enum_spelling_hint(reader.text)) from error
        if name == "ordered_enum":
            return {"kind": "enum", "members": members, "ordered": True}
        return {"kind": "enum", "members": members}
    if name == "enum_of":
        if reader.at_symbol(":"):
            reader.take("sym", ":")
        _k, claim_type = reader.take("name")
        return {"kind": "enum_of", "claim_type": claim_type}
    if name == "list":
        reader.take("sym", "<")
        item = _read_type(reader, depth + 1)
        reader.take("sym", ">")
        if not reader.at_symbol("{"):
            raise ContractTypeRefused("a list type requires max_items: list<T>{max_items: N}")
        bound = _read_refinement(reader, ("max_items",), numeric="int", bare="max_items")
        if "max_items" not in bound:
            raise ContractTypeRefused("a list type requires max_items")
        return {"kind": "list", "item": item, "max_items": bound["max_items"]}
    if name == "variant":
        reader.take("sym", "{")
        arms: dict[str, Any] = {}
        while True:
            _t, tag = reader.take("name")
            reader.take("sym", ":")
            arms[tag] = _read_ref(reader)
            if reader.at_symbol(","):
                reader.take("sym", ",")
                continue
            break
        reader.take("sym", "}")
        return {"kind": "variant", "arms": arms}
    if name == "key_part":
        reader.take("sym", "<")
        _k, target = reader.take("name")
        reader.take("sym", ":")
        _p, part = reader.take("name")
        reader.take("sym", ">")
        return {"kind": "key_part", "subject_kind": target, "part": part}
    if name == "subject":
        reader.take("sym", "<")
        members = [reader.take("name")[1]]
        while reader.peek() == ("sym", "|"):
            reader.take("sym", "|")
            members.append(reader.take("name")[1])
        reader.take("sym", ">")
        return {"kind": "subject", "subject_kinds": members}
    if name in ("key", "capture"):
        reader.take("sym", "<")
        if name == "capture" and reader.at_symbol("*"):
            # capture<*>: a Capture of any CaptureKind (a derive's input).
            _k, target = reader.take("sym", "*")
        else:
            _k, target = reader.take("name")
        reader.take("sym", ">")
        field = "subject_kind" if name == "key" else "capture_kind"
        return {"kind": name, field: target}
    if name == "field_result":
        reader.take("sym", "<")
        value = _read_type(reader, depth + 1)
        reader.take("sym", ">")
        return {"kind": "field_result", "value": value}
    if name in ("record", "result", "refusal"):
        reader.take("sym", "<")
        ref = _read_ref(reader)
        reader.take("sym", ">")
        return {"kind": name, "contract": ref}
    hint = _FIELD_TYPE_HINTS.get(name)
    raise ContractFormatError(
        f"unknown field type {name!r}" + (f"; did you mean {hint!r}?" if hint else "")
    )


#: Type names other systems use, and the field type that means the same here.
_FIELD_TYPE_HINTS = {
    "timestamp": "datetime",
    "instant": "datetime",
    "time": "datetime",
    "integer": "int",
    "boolean": "bool",
    "float": "decimal",
    "text": "string",
    "str": "string",
}


def _ref(name: str, version: str) -> dict[str, Any]:
    if not version.isdigit():
        raise ContractFormatError(f"a Contract version is a positive integer, not {version!r}")
    return {"name": name, "version": int(version)}


def _read_ref(reader: _Spelling) -> dict[str, Any]:
    _k, name = reader.take("name")
    reader.take("sym", "@")
    _n, version = reader.take("num")
    return _ref(name, version)


def _enum_spelling_hint(text: str) -> str:
    """The repair for an enum spelling that does not read, else nothing."""

    if not text.lstrip().startswith(("enum", "ordered_enum")):
        return ""
    return (
        ": quote a member that is not a plain name or number, such as a version "
        '(enum["0.5.0", next]), or pass the model: EnumType(members=("0.5.0", "next"))'
    )


def _read_literal_text(reader: _Spelling) -> str:
    kind, value = reader.take()
    if kind == "str":
        return cast(str, json.loads(value))
    if kind in ("name", "num"):
        return value
    raise ContractFormatError(f"the type {reader.text!r} has an invalid enum member")


def _read_number(reader: _Spelling, numeric: str) -> int | str:
    _k, value = reader.take("num")
    if numeric == "int":
        if "." in value:
            raise ContractFormatError(f"an int bound is an integer, not {value!r}")
        return int(value)
    return value


def _read_refinement(
    reader: _Spelling,
    keys: tuple[str, ...],
    *,
    numeric: str | None = None,
    bare: str | None = None,
) -> dict[str, Any]:
    if not reader.at_symbol("{"):
        return {}
    reader.take("sym", "{")
    found: dict[str, Any] = {}
    token = reader.peek()
    if numeric is not None and token is not None and token[0] in ("num", "range"):
        if bare is not None:
            found[bare] = _read_number(reader, numeric)
        else:
            if token[0] == "num":
                found["min"] = _read_number(reader, numeric)
            reader.take("range")
            following = reader.peek()
            if following is not None and following[0] == "num":
                found["max"] = _read_number(reader, numeric)
        reader.take("sym", "}")
        return found
    while not reader.at_symbol("}"):
        _k, key = reader.take("name")
        if key not in keys:
            raise ContractFormatError(f"the refinement {key!r} does not apply here")
        if reader.at_symbol(":"):
            reader.take("sym", ":")
        else:
            reader.take("sym", "=")
        if key == "pattern":
            found[key] = _read_literal_text(reader)
        else:
            found[key] = _read_number(reader, numeric or "int")
        if reader.at_symbol(","):
            reader.take("sym", ",")
    reader.take("sym", "}")
    return found


def parse_type(spelling: str) -> FieldType:
    """Read one author type spelling (without the ``?`` optional marker)."""

    reader = _Spelling(spelling)
    data = _read_type(reader)
    if not reader.done():
        raise ContractFormatError(f"the type {spelling!r} has trailing text")
    return cast(FieldType, _FIELD_TYPE.validate_python(data))


def parse_field_spelling(spelling: str) -> tuple[FieldType, bool]:
    """Read a field spelling: a type, optionally followed by ``?`` (key absent, no null)."""

    text = spelling.strip()
    optional = text.endswith("?")
    return parse_type(text[:-1] if optional else text), optional


def render_type(field_type: FieldType) -> str:
    """The author spelling of one type: the inverse of :func:`parse_type`."""

    kind = field_type.kind
    if isinstance(field_type, StringType):
        parts = []
        if field_type.pattern is not None:
            parts.append(f"pattern: {json.dumps(field_type.pattern)}")
        if field_type.min_len is not None:
            parts.append(f"min_len: {field_type.min_len}")
        if field_type.max_len is not None:
            parts.append(f"max_len: {field_type.max_len}")
        return "string" + ("{" + ", ".join(parts) + "}" if parts else "")
    if isinstance(field_type, IntType | DecimalType | NumberType):
        if field_type.min is None and field_type.max is None:
            return kind
        low = "" if field_type.min is None else str(field_type.min)
        high = "" if field_type.max is None else str(field_type.max)
        return f"{kind}{{{low}..{high}}}"
    if isinstance(field_type, EnumType):
        spelled = ", ".join(json.dumps(member) for member in field_type.members)
        return ("ordered_enum[" if field_type.ordered else "enum[") + spelled + "]"
    if isinstance(field_type, EnumOfType):
        return f"enum_of {field_type.claim_type}"
    if isinstance(field_type, ListType):
        return f"list<{render_type(field_type.item)}>{{max_items: {field_type.max_items}}}"
    if isinstance(field_type, NestedType):
        return field_type.contract.spelling
    if isinstance(field_type, VariantType):
        arms = ", ".join(f"{tag}: {ref.spelling}" for tag, ref in field_type.arms.items())
        return "variant{" + arms + "}"
    if isinstance(field_type, SubjectType):
        return "subject<" + " | ".join(field_type.subject_kinds) + ">"
    if isinstance(field_type, KeyType):
        return f"{kind}<{field_type.subject_kind}>"
    if isinstance(field_type, KeyPartType):
        return f"key_part<{field_type.subject_kind}:{field_type.part}>"
    if isinstance(field_type, CaptureType):
        return f"capture<{field_type.capture_kind}>"
    if isinstance(field_type, FieldResultType):
        return f"field_result<{render_type(field_type.value)}>"
    if isinstance(field_type, RecordType | ResultType | RefusalType):
        return f"{kind}<{field_type.contract.spelling}>"
    return kind


def value_type_name(value: FieldType) -> str:
    return {
        "int": "integer",
        "number": "number",
        "decimal": "number",
        "bool": "boolean",
        "enum": "string",
        "datetime": "string",
        "date": "string",
    }.get(value.kind, value.kind)


def claim_value_kind(value: FieldType | None) -> Literal["literal", "subject"]:
    return "subject" if isinstance(value, SubjectType) else "literal"


def subject_value_kinds(value: FieldType | None) -> tuple[str, ...]:
    return value.subject_kinds if isinstance(value, SubjectType) else ()


def value_members(value: FieldType | None) -> tuple[str, ...]:
    return value.members if isinstance(value, EnumType) else ()


def ordered_enum(value: FieldType | None) -> EnumType | None:
    """``value`` when it is an ordered enum (members in ascending rank), else None."""

    return value if isinstance(value, EnumType) and value.ordered else None


def declares_ordered_enum(value: FieldType) -> bool:
    """Whether ``value`` declares an ordered enum anywhere (compiler revision 74)."""

    if isinstance(value, EnumType):
        return value.ordered
    if isinstance(value, ListType):
        return declares_ordered_enum(value.item)
    if isinstance(value, FieldResultType):
        return declares_ordered_enum(value.value)
    return False


def claim_has_line_break(value: object) -> bool:
    """Apply the Claim prose rule to every string in a structured value."""
    if isinstance(value, str):
        return any(char in value for char in "\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029")
    if isinstance(value, Mapping):
        return any(claim_has_line_break(member) for member in value.values())
    if isinstance(value, (list, tuple)):
        return any(claim_has_line_break(member) for member in value)
    return False


#: Physical UTF-8 byte ceiling for any single string stored inside a Claim value.
CLAIM_STRING_MAX_BYTES = 65_536


def claim_has_oversized_string(value: object) -> bool:
    """Return True if any string inside a Claim value exceeds the physical byte bound."""
    if isinstance(value, str):
        return len(value.encode("utf-8")) > CLAIM_STRING_MAX_BYTES
    if isinstance(value, Mapping):
        return any(claim_has_oversized_string(member) for member in value.values())
    if isinstance(value, (list, tuple)):
        return any(claim_has_oversized_string(member) for member in value)
    return False


def claim_value_has_unbounded_string(
    value: FieldType, resolve: ContractResolver | None = None
) -> bool:
    """Visit each reachable Contract once, checking opt-in max_len stays within physical bounds."""
    seen: set[tuple[str, int]] = set()

    def visit(field_type: FieldType) -> bool:
        if isinstance(field_type, StringType):
            return field_type.max_len is not None and field_type.max_len > CLAIM_STRING_MAX_BYTES
        if isinstance(field_type, ListType):
            return visit(field_type.item)
        refs = (
            (field_type.contract,)
            if isinstance(field_type, NestedType)
            else tuple(field_type.arms.values())
            if isinstance(field_type, VariantType)
            else ()
        )
        for ref in refs:
            key = (ref.name, ref.version)
            if key in seen:
                continue
            seen.add(key)
            contract = resolve(ref) if resolve is not None else None
            if contract is not None and any(
                visit(field.type) for field in contract.fields.values()
            ):
                return True
        return False

    return visit(value)


def claim_literal_problem(
    value: object,
    field_type: FieldType,
    *,
    resolve: ContractResolver | None = None,
    enums: EnumResolver | None = None,
    keys: KeyCanonicalizer | None = None,
) -> str | None:
    if claim_has_line_break(value):
        return "multiline_string: use a Document section for prose"
    if claim_has_oversized_string(value):
        return f"string_too_large: exceeds {CLAIM_STRING_MAX_BYTES} UTF-8 bytes"
    result = check_value(
        value,
        field_type,
        at="value",
        resolve=resolve,
        enum_members=enums,
        keys=keys,
        _problem_only=True,
    )
    return result.problem.code if isinstance(result, FieldInvalid) else None


def claim_literal_detail(value: object, field_type: FieldType, problem: str) -> str:
    """Explain a native scalar refinement with its bound and the received value."""
    shown = json.dumps(value, ensure_ascii=False, default=str)
    if len(shown) > 80:
        shown = shown[:77] + "…"
    if problem == "out_of_range":
        if isinstance(field_type, ListType) and isinstance(value, (list, tuple)):
            return f"max_items {field_type.max_items}, got {len(value)}"
        if isinstance(field_type, StringType) and isinstance(value, str):
            size = len(value)
            if field_type.min_len is not None and size < field_type.min_len:
                return f"min_len {field_type.min_len}, got {size}"
            return f"max_len {field_type.max_len}, got {size}"
        if isinstance(field_type, (IntType, NumberType)) and isinstance(value, (int, float)):
            if field_type.min is not None and Decimal(str(value)) < Decimal(str(field_type.min)):
                return f"min {field_type.min}, got {shown}"
            return f"max {field_type.max}, got {shown}"
    if problem == "pattern_mismatch" and isinstance(field_type, StringType):
        return f"pattern {json.dumps(field_type.pattern)}, got {shown}"
    if problem == "type_mismatch":
        actual = (
            "boolean"
            if isinstance(value, bool)
            else "integer"
            if isinstance(value, int)
            else "string"
            if isinstance(value, str)
            else type(value).__name__
        )
        return f"type {render_type(field_type)}, got {actual} {shown}"
    if problem == "not_in_enum" and isinstance(field_type, EnumType):
        return "its members are: " + ", ".join(field_type.members)
    return problem


#: A Claim rationale is one line of at most this many characters.
CLAIM_RATIONALE_MAX = 280


def claim_rationale_problems(value: str) -> tuple[str, ...]:
    """What keeps ``value`` from being a Claim rationale, in words; empty when it is one."""

    problems: list[str] = []
    if not value.replace("\x00", "").strip():
        problems.append("no text")
    if len(value) > CLAIM_RATIONALE_MAX:
        problems.append(f"{len(value)} characters")
    if claim_has_line_break(value):
        problems.append("a line break")
    return tuple(problems)


def claim_rationale(value: str) -> str:
    if claim_rationale_problems(value):
        raise ValueError(
            "cruxible.claim.rationale_invalid: rationale must be one line of at most "
            f"{CLAIM_RATIONALE_MAX} characters; put prose in a Document section"
        )
    return value


# -- the Contract artifact --------------------------------------------------------------


def validate_complete_input_policy(
    field_type: FieldType | None,
    members: tuple[str | bool, ...],
    fallback: str | bool | None,
) -> None:
    """Completeness gates name enum members (or false), never a whole type."""
    if not members and fallback is None:
        return
    if isinstance(field_type, EnumType):
        admitted: tuple[str | bool, ...] = field_type.members
    elif isinstance(field_type, BoolType):
        admitted = (False, True)
        if any(type(member) is not bool or member is not False for member in members):
            raise ValueError("bool requires_complete_input may list only false")
    else:
        raise ValueError("requires_complete_input needs an enum or bool member type")
    if len(set(members)) != len(members):
        raise ValueError("requires_complete_input members must be unique")
    if any(type(member) is not type(admitted[0]) or member not in admitted for member in members):
        raise ValueError("requires_complete_input names a non-member")
    if fallback is not None:
        if not members or type(fallback) is not type(admitted[0]) or fallback not in admitted:
            raise ValueError("incomplete_fallback needs requires_complete_input and a member")
        if fallback in members:
            raise ValueError("incomplete_fallback must not itself require complete input")


def requires_complete_input(value: object, members: tuple[str | bool, ...]) -> bool:
    return any(type(value) is type(member) and value == member for member in members)


class ContractField(_Shape):
    """One field: its type, whether its key may be absent, and what it means."""

    type: FieldType
    optional: StrictBool = Field(default=False, exclude_if=lambda value: value is False)
    requires_complete_input: tuple[StrictStr | StrictBool, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )
    incomplete_fallback: StrictStr | StrictBool | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    description: str | None = Field(default=None, exclude_if=_not_none)

    @model_validator(mode="before")
    @classmethod
    def _spelling(cls, data: Any) -> Any:
        if isinstance(data, str):
            field_type, optional = parse_field_spelling(data)
            return {"type": field_type, "optional": optional}
        if isinstance(data, Mapping) and "type" in data:
            stated = dict(data)
            raw = stated["type"]
            if isinstance(raw, str):
                field_type, optional = parse_field_spelling(raw)
                if optional and stated.get("optional") is False:
                    raise ValueError("a field spelled optional cannot also state optional: false")
                stated["type"] = field_type
                if optional:
                    stated["optional"] = True
            else:
                _refuse_structured(raw)
            return stated
        return data

    @model_validator(mode="after")
    def _complete_input_policy(self) -> ContractField:
        validate_complete_input_policy(
            self.type, self.requires_complete_input, self.incomplete_fallback
        )
        return self

    @field_validator("description")
    @classmethod
    def _description(cls, value: str | None) -> str | None:
        if value is not None and (not value or unicodedata.normalize("NFC", value) != value):
            raise ValueError("a field description is non-empty NFC text")
        return value

    @property
    def spelling(self) -> str:
        return render_type(self.type) + ("?" if self.optional else "")


def key_types(field_type: FieldType) -> Iterator[KeyType | KeyPartType]:
    """Every key type ``field_type`` is, or nests in a list or a field_result."""

    if isinstance(field_type, KeyType | KeyPartType):
        yield field_type
    elif isinstance(field_type, ListType):
        yield from key_types(field_type.item)
    elif isinstance(field_type, FieldResultType):
        yield from key_types(field_type.value)


class Contract(_Shape):
    """One immutable data shape. A successor version names its predecessor's digest.

    ``fields`` may be empty: the closed empty record, which accepts only ``{}``
    (an empty selector, a refusal without detail, a parameterless operation).
    """

    artifact_format: Literal["cruxible-contract-v1"] = "cruxible-contract-v1"
    name: str
    version: int = Field(ge=1, le=999_999_999)
    description: str | None = Field(default=None, exclude_if=_not_none)
    fields: dict[str, ContractField] = Field(max_length=MAX_CONTRACT_FIELDS)
    predecessor_digest: str | None = Field(default=None, exclude_if=_not_none)

    _name = field_validator("name")(
        lambda value: _nfc_identifier(value, _CONTRACT_NAME_RE, label="Contract name")
    )

    @field_validator("fields")
    @classmethod
    def _fields(cls, value: dict[str, ContractField]) -> dict[str, ContractField]:
        for name in value:
            _nfc_identifier(name, _FIELD_NAME_RE, label="Contract field name")
        return value

    @field_validator("predecessor_digest")
    @classmethod
    def _predecessor(cls, value: str | None) -> str | None:
        if value is not None:
            ArtifactDigest.from_tagged(value)
        return value

    @model_validator(mode="after")
    def _succession(self) -> Contract:
        if (self.version == 1) != (self.predecessor_digest is None):
            raise ValueError(
                "version 1 of a Contract has no predecessor; every later version names "
                "its predecessor's digest"
            )
        return self

    @property
    def identity(self) -> ArtifactIdentity:
        return contract_identity(self.name, self.version)

    @property
    def lifecycle(self) -> ArtifactLifecycle:
        """Contracts are immutable and never retire; succession is a new version."""

        return ArtifactLifecycle()

    @property
    def ref(self) -> ContractRef:
        return ContractRef(name=self.name, version=self.version)

    def refs(self) -> tuple[ContractRef, ...]:
        """Every Contract version this shape pins, in field order, without repeats.

        For dependency listing only (``get``, ``orient``, closure): use
        :func:`all_field_refs` to judge the acceptance law, which must see
        every occurrence, not just the first.
        """

        found: dict[tuple[str, int], ContractRef] = {}
        for ref in all_field_refs(self):
            found.setdefault((ref.name, ref.version), ref)
        return tuple(found.values())


def coerce_field_type(value: FieldType | str | Mapping[str, object]) -> FieldType:
    """A type from its spelling or its structured form; refusals carry their code."""

    if (
        value == "exact_content"
        or isinstance(value, Mapping)
        and value.get("kind") == "exact_content"
    ):
        raise ContractTypeRefused(
            "cruxible.claim.exact_content_retired: prose lives in Documents; "
            "cite a Document section"
        )
    if isinstance(value, str):
        return parse_type(value)
    _refuse_structured(value)
    return cast(FieldType, _FIELD_TYPE.validate_python(value))


def all_field_refs(contract: Contract) -> tuple[ContractRef, ...]:
    """Every Contract pin this shape names, in field order, including repeats.

    Two fields may pin the same ``name@N`` with different (or missing) digest
    annotations; the acceptance law and :func:`parse_contract` must judge each
    occurrence on its own, not just the first one found.
    """

    found: list[ContractRef] = []
    for item in contract.fields.values():
        found.extend(type_refs(item.type))
    return tuple(found)


def type_refs(field_type: FieldType) -> tuple[ContractRef, ...]:
    """The Contract pins one type names, depth first."""

    if isinstance(field_type, NestedType | RecordType | ResultType | RefusalType):
        return (field_type.contract,)
    if isinstance(field_type, VariantType):
        return tuple(field_type.arms.values())
    if isinstance(field_type, ListType):
        return type_refs(field_type.item)
    if isinstance(field_type, FieldResultType):
        return type_refs(field_type.value)
    return ()


def map_type_refs(field_type: FieldType, pin: Callable[[ContractRef], ContractRef]) -> FieldType:
    """The same type with every Contract pin replaced by ``pin(ref)``."""

    if isinstance(field_type, NestedType | RecordType | ResultType | RefusalType):
        return field_type.model_copy(update={"contract": pin(field_type.contract)})
    if isinstance(field_type, VariantType):
        return field_type.model_copy(
            update={"arms": {tag: pin(ref) for tag, ref in field_type.arms.items()}}
        )
    if isinstance(field_type, ListType):
        return field_type.model_copy(update={"item": map_type_refs(field_type.item, pin)})
    if isinstance(field_type, FieldResultType):
        return field_type.model_copy(update={"value": map_type_refs(field_type.value, pin)})
    return field_type


def pin_contract_refs(contract: Contract, pin: Callable[[ContractRef], ContractRef]) -> Contract:
    """The same Contract with every nested pin resolved by ``pin``."""

    return contract.model_copy(
        update={
            "fields": {
                name: item.model_copy(update={"type": map_type_refs(item.type, pin)})
                for name, item in contract.fields.items()
            }
        }
    )


def parse_contract_ref(spelling: str) -> ContractRef:
    """``name@N`` as a Contract pin (the digest is added where the pin resolves)."""

    name, at, version = spelling.strip().partition("@")
    if not at or not version.isdigit():
        raise ContractFormatError(f"a Contract pin is written name@N, not {spelling!r}")
    return ContractRef(name=name, version=int(version))


def contract_identity(name: str, version: int) -> ArtifactIdentity:
    return ArtifactIdentity(kind="Contract", name=f"{name}/v{version}")


def contract_ref_for_identity(identity: ArtifactIdentity) -> ContractRef:
    if identity.kind != "Contract":
        raise ContractFormatError("a Contract pin targets a Contract identity")
    name, slash, version = identity.name.rpartition("/v")
    if not slash or not version.isdigit():
        raise ContractFormatError("a Contract identity is <name>/v<N>")
    return ContractRef(name=name, version=int(version))


def contract_path(name: str, version: int) -> str:
    if not _CONTRACT_NAME_RE.fullmatch(name) or version < 1:
        raise path_addressable_refusal(
            ContractFormatError,
            code="cruxible.contract.identity_invalid",
            kind="Contract",
            value=f"{name}/v{version}",
            pattern=_CONTRACT_NAME_RE.pattern,
            detail="name must match pattern and version must be >= 1",
        )
    return f"{CONTRACT_PREFIX}{name}/v{version}.json"


def contract_path_for_identity(identity_name: str) -> str:
    ref = contract_ref_for_identity(ArtifactIdentity(kind="Contract", name=identity_name))
    return contract_path(ref.name, ref.version)


def contract_path_parts(path: str) -> tuple[str, int] | None:
    match = _CONTRACT_PATH_RE.fullmatch(path)
    return None if match is None else (match.group(1), int(match.group(2)))


def render_contract(contract: Contract) -> bytes:
    return pretty_canonical_bytes(contract.model_dump(mode="json"))


def contract_digest(contract: Contract) -> ArtifactDigest:
    return typed_digest(ArtifactDigest, CONTRACT_DIGEST_DOMAIN, contract.model_dump(mode="json"))


def tree_contract_resolver(
    tree: Mapping[str, bytes],
) -> Callable[[ContractRef], Contract | None]:
    """Read Contract versions from a (candidate or accepted) tree.

    A reference that pins a digest resolves only to the version with that digest.
    """

    found: dict[tuple[str, int], Contract | None] = {}

    def resolve(ref: ContractRef) -> Contract | None:
        key = (ref.name, ref.version)
        if key not in found:
            path = contract_path(ref.name, ref.version)
            content = tree.get(path)
            found[key] = None if content is None else parse_contract(content, path=path)
        contract = found[key]
        if contract is None or (
            ref.digest is not None and contract_digest(contract).tagged != ref.digest
        ):
            return None
        return contract

    return resolve


def contract_type_refusal(exc: BaseException) -> ContractTypeRefused | None:
    """The definition-time type refusal inside a validation failure, if that is what it is."""

    if isinstance(exc, ContractTypeRefused):
        return exc
    cause = exc.__cause__
    if cause is not None and cause is not exc:
        found = contract_type_refusal(cause)
        if found is not None:
            return found
    if isinstance(exc, ValidationError):
        for error in exc.errors():
            inner = (error.get("ctx") or {}).get("error")
            if isinstance(inner, ContractTypeRefused):
                return inner
    return None


def validate_contract(data: object) -> Contract:
    """A Contract from data; a refused type raises :class:`ContractTypeRefused`."""

    try:
        return Contract.model_validate(data)
    except ValidationError as exc:
        refused = contract_type_refusal(exc)
        if refused is not None:
            raise ContractTypeRefused(str(refused)) from exc
        raise ContractFormatError(f"Contract failed strict validation: {exc}") from exc


def parse_contract(content: bytes, *, path: str) -> Contract:
    """Strict canonical parse of one accepted Contract; every nested pin carries its digest."""

    try:
        data = json.loads(content)
    except (UnicodeDecodeError, ValueError) as exc:
        raise ContractFormatError("Contract is not canonical JSON") from exc
    contract = validate_contract(data)
    if any(ref.digest is None for ref in all_field_refs(contract)):
        raise ContractFormatError("an accepted Contract pins every nested Contract by digest")
    if not contract_path(contract.name, contract.version) == path:
        raise ContractFormatError("Contract identity/path disagreement")
    if render_contract(contract) != content:
        raise ContractFormatError("Contract is not in canonical wire form")
    return contract


# -- the acceptance law ------------------------------------------------------------------


@dataclass(frozen=True)
class ContractLawProblem:
    code: str
    message: str


def evaluate_contract_law(
    contract: Contract,
    *,
    path: str,
    lookup: Callable[[str], bytes | None],
    parent_content: bytes | None,
    content: bytes,
) -> tuple[ContractLawProblem, ...]:
    """Judge one Contract version against its candidate tree.

    A version is immutable, its predecessor is the accepted previous version,
    every nested pin resolves to the exact accepted Contract it names, and every
    ``key<K>`` / ``key_part<K:p>`` names a live keyed SubjectKind (and one of
    its keys).
    """

    problems: list[ContractLawProblem] = []
    if parent_content is not None and parent_content != content:
        problems.append(
            ContractLawProblem(
                "cruxible.contract.immutable",
                f"{contract.identity.qualified} is accepted and immutable; "
                "author the next version instead.",
            )
        )
    if contract.version > 1:
        previous_path = contract_path(contract.name, contract.version - 1)
        previous = lookup(previous_path)
        if previous is None:
            problems.append(
                ContractLawProblem(
                    "cruxible.contract.predecessor_missing",
                    f"{contract.ref.spelling} succeeds version {contract.version - 1}, "
                    "which is not accepted.",
                )
            )
        else:
            expected = contract_digest(parse_contract(previous, path=previous_path)).tagged
            if contract.predecessor_digest != expected:
                problems.append(
                    ContractLawProblem(
                        "cruxible.contract.predecessor_mismatch",
                        f"{contract.ref.spelling} must name {expected} as its predecessor.",
                    )
                )
    for ref in all_field_refs(contract):
        if (ref.name, ref.version) == (contract.name, contract.version):
            problems.append(
                ContractLawProblem(
                    "cruxible.contract.self_reference", "A Contract cannot contain itself."
                )
            )
            continue
        target_path = contract_path(ref.name, ref.version)
        target = lookup(target_path)
        if target is None:
            problems.append(
                ContractLawProblem(
                    "cruxible.contract.pin_unresolved",
                    f"{ref.spelling} is not an accepted Contract.",
                )
            )
            continue
        digest = contract_digest(parse_contract(target, path=target_path)).tagged
        if ref.digest != digest:
            problems.append(
                ContractLawProblem(
                    "cruxible.contract.pin_digest_mismatch",
                    f"{ref.spelling} pins {ref.digest}, but the accepted version is {digest}.",
                )
            )
    for name, declared in contract.fields.items():
        for found in key_types(declared.type):
            problem = key_type_problem(found, lookup)
            if problem is not None:
                problems.append(
                    ContractLawProblem(
                        "cruxible.contract.key_kind_invalid", f"field {name!r}: {problem}"
                    )
                )
    # Several occurrences of the same pin can earn the identical problem; keep
    # one of each so a repeated reference does not multiply the diagnostics.
    return tuple(dict.fromkeys(problems))


def key_type_problem(
    field_type: KeyType | KeyPartType, lookup: Callable[[str], bytes | None]
) -> str | None:
    """Why ``key<K>`` / ``key_part<K:p>`` names no key here: K live and keyed, p one of its keys."""

    from cruxible_client.contracts.subject_kinds import (
        SubjectKindFormatError,
        key_predicate,
        parse_subject_kind,
        subject_kind_path,
    )

    kind = field_type.subject_kind
    try:
        path = subject_kind_path(kind)
    except SubjectKindFormatError:
        return f"{render_type(field_type)} names no Subject kind"
    content = lookup(path)
    declared = None if content is None else parse_subject_kind(content, path=path)
    if declared is None or declared.lifecycle.state != "live":
        return (
            f"{render_type(field_type)}: no live SubjectKind declares {kind}; a key is read "
            "by its kind's identity rules"
        )
    if declared.minted:
        return f"{render_type(field_type)}: {kind} is minted, so it has no key"
    if isinstance(field_type, KeyPartType) and key_predicate(declared, field_type.part) is None:
        return (
            f"{render_type(field_type)}: {field_type.part!r} is not a key of {kind}; its keys "
            "are " + ", ".join(declared.keys)
        )
    return None


# -- runtime values ------------------------------------------------------------------------

ProblemCode = Literal[
    "absent_required",
    "type_mismatch",
    "out_of_range",
    "not_in_enum",
    "canonical_form_failed",
    "pattern_mismatch",
    "key_unparseable",
    "key_absent",
    "header_invalid",
    # A record refused whole at extract (D-R40): not an object, or a key part
    # outside its key ClaimType's declared values.
    "not_an_object",
    "key_part_out_of_bounds",
]


class Problem(_Shape):
    """``problem@1``: why one value is invalid, with the offending lexeme if any."""

    code: ProblemCode
    field: str | None = Field(default=None, exclude_if=_not_none)
    lexeme: str | None = Field(default=None, exclude_if=_not_none)


class FieldPresent(_Shape):
    tag: Literal["present"] = "present"
    value: Any
    at: str


# Presence-only checks share the validator without allocating an unused value model.
_VALID_VALUE = FieldPresent(value=None, at="")


class FieldAbsent(_Shape):
    tag: Literal["absent"] = "absent"


class FieldInvalid(_Shape):
    tag: Literal["invalid"] = "invalid"
    problem: Problem


FieldResult: TypeAlias = Annotated[
    FieldPresent | FieldAbsent | FieldInvalid, Field(discriminator="tag")
]


class RecordValue(_Shape):
    """``record<C>``: one record's locator, key and per-field results."""

    record: str
    key: dict[str, Any] = Field(default_factory=dict)
    fields: dict[str, FieldResult]


class RecordArm(_Shape):
    tag: Literal["record"] = "record"
    record: RecordValue


class InvalidRecordArm(_Shape):
    """Key or enumeration failures only; a field problem stays inside its record."""

    tag: Literal["invalid_record"] = "invalid_record"
    record: str
    problems: tuple[Problem, ...] = Field(min_length=1)


class DuplicateArm(_Shape):
    tag: Literal["duplicate"] = "duplicate"
    record: str
    key: dict[str, Any]
    first: str


ResultValue: TypeAlias = Annotated[
    RecordArm | InvalidRecordArm | DuplicateArm, Field(discriminator="tag")
]


ContractResolver = Callable[[ContractRef], "Contract | None"]
EnumResolver = Callable[[str], "tuple[str, ...] | None"]


class KeyValueRefused(ValueError):
    """A value that is not a key of its kind; the message says why."""


class KeyPartOutOfBounds(KeyValueRefused):
    """A key part whose canonical value its key ClaimType's declared value type refuses.

    No Subject can hold it (its key Claim would be refused at publication), so
    a reader refuses it where it meets it: an extract refuses that record alone
    (``key_part_out_of_bounds``, D-R40).
    """


class KeyCanonicalizer(Protocol):
    """Core's SubjectKind identity rules, as a value check reads them (D4).

    ``canonical`` returns the canonical key ``value`` names -- one part's value
    for ``part``, else the whole key (the bare value of a one-key kind, or a
    mapping of each part by its last name) -- or raises ``KeyValueRefused``.
    ``rule_token`` is everything that canonicalization depends on for a kind
    (its normalizers and key ClaimTypes' canonical forms), for cache keys.
    """

    def canonical(self, subject_kind: str, part: str | None, value: object) -> object: ...

    def rule_token(self, subject_kind: str) -> object: ...


def check_key_value(
    value: object,
    field_type: KeyType | KeyPartType,
    *,
    at: str,
    field: str | None,
    keys: KeyCanonicalizer | None,
    convert: bool = False,
) -> FieldPresent | FieldInvalid:
    """``key<K>`` / ``key_part<K:p>``: the canonical key, by K's identity rules.

    A checked value must already be canonical (``canonical_form_failed``
    otherwise, as a non-NFC string is): a value crossing a Contract boundary
    states its key. ``convert`` -- an explicit conversion (an ``extract`` key
    or field read, a ``shape`` cast ``as: key<K>``) -- returns the canonical key
    instead, so two raw keys that canonicalize to one key become one key.
    Without the rules (``keys`` None) no value can be confirmed as a key, so
    every value fails closed ``key_unparseable``.
    """

    if keys is None:
        return _invalid("key_unparseable", field, value)
    part = field_type.part if isinstance(field_type, KeyPartType) else None
    try:
        canonical = keys.canonical(field_type.subject_kind, part, value)
    except KeyValueRefused:
        return _invalid("key_unparseable", field, value)
    if not convert and canonical != value:
        return _invalid("canonical_form_failed", field, value)
    return FieldPresent(value=canonical, at=at)


def records(results: Iterable[RecordArm | InvalidRecordArm | DuplicateArm]) -> list[RecordValue]:
    """``$steps.x.records``: the record arm of each result, and only that arm."""

    return [item.record for item in results if isinstance(item, RecordArm)]


def _invalid(code: ProblemCode, field: str | None, lexeme: object = None) -> FieldInvalid:
    text = None
    if lexeme is not None:
        text = lexeme if isinstance(lexeme, str) else json.dumps(lexeme, default=str)
        text = text[:256]
    return FieldInvalid(problem=Problem(code=code, field=field, lexeme=text))


def _decimal_text(value: Decimal) -> str:
    # normalize() has unary-plus semantics: under the thread's ambient context
    # (default precision 28) it can round away digits the author declared. A
    # context sized to the value's own coefficient strips trailing zeros
    # without ever rounding a digit the author wrote.
    _sign, digits, _exponent = value.as_tuple()
    precision = max(len(digits), 1)
    text = format(value.normalize(Context(prec=precision)), "f")
    return "0" if text in {"-0", ""} else text


def _in_range(value: Any, low: Any, high: Any) -> bool:
    return (low is None or value >= low) and (high is None or value <= high)


def check_value(
    value: object,
    field_type: FieldType,
    *,
    at: str,
    field: str | None = None,
    resolve: ContractResolver | None = None,
    enum_members: EnumResolver | None = None,
    keys: KeyCanonicalizer | None = None,
    _problem_only: bool = False,
) -> FieldPresent | FieldInvalid:
    """Check one present value against one type; a problem is a result, never an exception."""

    def present(value: Any, at: str) -> FieldPresent:
        return _VALID_VALUE if _problem_only else FieldPresent(value=value, at=at)

    if isinstance(field_type, StringType):
        if not isinstance(value, str):
            return _invalid("type_mismatch", field, value)
        if unicodedata.normalize("NFC", value) != value:
            return _invalid("canonical_form_failed", field, value)
        if not _in_range(len(value), field_type.min_len, field_type.max_len):
            return _invalid("out_of_range", field, value)
        if field_type.pattern is not None and re.fullmatch(field_type.pattern, value) is None:
            return _invalid("pattern_mismatch", field, value)
        return present(value=value, at=at)
    if isinstance(field_type, IntType):
        if isinstance(value, bool) or not isinstance(value, int):
            return _invalid("type_mismatch", field, value)
        if not _in_range(value, field_type.min, field_type.max):
            return _invalid("out_of_range", field, value)
        return present(value=value, at=at)
    if isinstance(field_type, DecimalType):
        if isinstance(value, bool) or not isinstance(value, (int, str, Decimal)):
            return _invalid("type_mismatch", field, value)
        try:
            number = Decimal(str(value))
        except InvalidOperation:
            return _invalid("type_mismatch", field, value)
        if not number.is_finite():
            return _invalid("type_mismatch", field, value)
        low = None if field_type.min is None else Decimal(field_type.min)
        high = None if field_type.max is None else Decimal(field_type.max)
        if not _in_range(number, low, high):
            return _invalid("out_of_range", field, value)
        return present(value=number, at=at)
    if isinstance(field_type, NumberType):
        try:
            canonical = canonical_number(value)
        except ValueError:
            return _invalid("type_mismatch", field, value)
        low = None if field_type.min is None else Decimal(field_type.min)
        high = None if field_type.max is None else Decimal(field_type.max)
        if not _in_range(Decimal(canonical), low, high):
            return _invalid("out_of_range", field, value)
        return present(value=canonical, at=at)
    if isinstance(field_type, BoolType):
        if not isinstance(value, bool):
            return _invalid("type_mismatch", field, value)
        return present(value=value, at=at)
    if isinstance(field_type, DateType):
        if isinstance(value, date) and not isinstance(value, datetime):
            return present(value=value, at=at)
        if not isinstance(value, str):
            return _invalid("type_mismatch", field, value)
        try:
            parsed_date = date.fromisoformat(value)
        except ValueError:
            return _invalid("type_mismatch", field, value)
        if parsed_date.isoformat() != value:
            return _invalid("canonical_form_failed", field, value)
        return present(value=parsed_date, at=at)
    if isinstance(field_type, DateTimeType):
        if isinstance(value, datetime):
            return present(value=parse_datetime(value), at=at)
        if not isinstance(value, str):
            return _invalid("type_mismatch", field, value)
        try:
            moment = parse_datetime(value)
        except ValueError:
            return _invalid("type_mismatch", field, value)
        if format_datetime(moment) != value.replace("Z", "+00:00"):
            return _invalid("canonical_form_failed", field, value)
        return present(value=moment, at=at)
    if isinstance(field_type, DurationType):
        from cruxible_client.contracts.captures import CanonicalDuration

        try:
            return present(value=CanonicalDuration.model_validate(value), at=at)
        except ValidationError:
            return _invalid("type_mismatch", field, value)
    if isinstance(field_type, EnumType | EnumOfType):
        if not isinstance(value, str):
            return _invalid("type_mismatch", field, value)
        members: tuple[str, ...] | None
        if isinstance(field_type, EnumType):
            members = field_type.members
        else:
            members = None if enum_members is None else enum_members(field_type.claim_type)
        if members is None:
            # No resolver at all, or the ClaimType did not resolve: membership
            # can never be confirmed. Fail closed rather than letting every
            # string pass unchecked ("unconfirmed" is not "unbounded").
            return _invalid("not_in_enum", field, value)
        if value not in members:
            return _invalid("not_in_enum", field, value)
        return present(value=value, at=at)
    if isinstance(field_type, ListType):
        if not isinstance(value, (list, tuple)):
            return _invalid("type_mismatch", field, value)
        if len(value) > field_type.max_items:
            return _invalid("out_of_range", field, len(value))
        items = []
        for index, member in enumerate(value):
            checked = check_value(
                member,
                field_type.item,
                at=f"{at}/{index}",
                field=f"{field or ''}[{index}]",
                resolve=resolve,
                enum_members=enum_members,
                keys=keys,
            )
            if isinstance(checked, FieldInvalid):
                return checked
            items.append(checked.value)
        return present(value=items, at=at)
    if isinstance(field_type, NestedType | VariantType):
        if isinstance(field_type, VariantType):
            if not isinstance(value, Mapping) or value.get("tag") not in field_type.arms:
                return _invalid("type_mismatch", field, value)
            ref = field_type.arms[cast(str, value["tag"])]
            body = {key: item for key, item in value.items() if key != "tag"}
        else:
            if not isinstance(value, Mapping):
                return _invalid("type_mismatch", field, value)
            ref, body = field_type.contract, dict(value)
        target = None if resolve is None else resolve(ref)
        if target is None:
            return _invalid("type_mismatch", field, value)
        nested = check_record(
            body, target, record=at, resolve=resolve, enum_members=enum_members, keys=keys, base=at
        )
        for name, result in nested.fields.items():
            if isinstance(result, FieldInvalid):
                inner = result.problem
                return FieldInvalid(
                    problem=inner.model_copy(
                        update={"field": f"{field or ''}.{inner.field or name}"}
                    )
                )
        return present(value=dict(value), at=at)
    if isinstance(field_type, KeyType | KeyPartType):
        return check_key_value(value, field_type, at=at, field=field, keys=keys)
    if isinstance(field_type, SubjectType):
        if isinstance(value, str) and value:
            reference = value.removeprefix("subjects/").removesuffix(".json")
            kind, separator, identity = reference.partition("/")
            if separator and identity and (kind in field_type.subject_kinds):
                return present(value=value, at=at)
        return _invalid("type_mismatch", field, value)
    if isinstance(field_type, CaptureType):
        if isinstance(value, str) and _DIGEST_RE.fullmatch(value):
            return present(value=value, at=at)
        return _invalid("type_mismatch", field, value)
    if isinstance(field_type, FieldResultType):
        return _check_field_result(
            value,
            field_type,
            at=at,
            field=field,
            resolve=resolve,
            enum_members=enum_members,
            keys=keys,
        )
    if isinstance(field_type, RecordType):
        target = None if resolve is None else resolve(field_type.contract)
        if target is None:
            return _invalid("type_mismatch", field, value)
        envelope = _check_record_envelope(
            value, target, at=at, resolve=resolve, enum_members=enum_members, keys=keys
        )
        if envelope is None:
            return _invalid("type_mismatch", field, value)
        return present(value=envelope, at=at)
    if isinstance(field_type, ResultType):
        return _check_result(
            value,
            field_type,
            at=at,
            field=field,
            resolve=resolve,
            enum_members=enum_members,
            keys=keys,
        )
    if isinstance(field_type, RefusalType):
        return _check_refusal(
            value,
            field_type,
            at=at,
            field=field,
            resolve=resolve,
            enum_members=enum_members,
            keys=keys,
        )
    raise AssertionError(f"unreachable field type {field_type!r}")  # pragma: no cover


def _check_field_result(
    value: object,
    field_type: FieldResultType,
    *,
    at: str,
    field: str | None,
    resolve: ContractResolver | None,
    enum_members: EnumResolver | None,
    keys: KeyCanonicalizer | None,
) -> FieldPresent | FieldInvalid:
    """``field_result<T>``: the ``present`` arm's value is checked against ``T``."""

    if not isinstance(value, Mapping) or "tag" not in value:
        return _invalid("type_mismatch", field, value)
    tag = value.get("tag")
    if tag == "present":
        inner_at = value.get("at")
        if "value" not in value or not isinstance(inner_at, str):
            return _invalid("type_mismatch", field, value)
        inner = check_value(
            value["value"],
            field_type.value,
            at=inner_at,
            field=field,
            resolve=resolve,
            enum_members=enum_members,
            keys=keys,
        )
        if isinstance(inner, FieldInvalid):
            return _invalid("type_mismatch", field, value)
        return FieldPresent(value={"tag": "present", "value": inner.value, "at": inner.at}, at=at)
    if tag == "absent":
        if set(value) - {"tag"}:
            return _invalid("type_mismatch", field, value)
        return FieldPresent(value={"tag": "absent"}, at=at)
    if tag == "invalid":
        try:
            problem = Problem.model_validate(value.get("problem"))
        except ValidationError:
            return _invalid("type_mismatch", field, value)
        return FieldPresent(
            value={"tag": "invalid", "problem": problem.model_dump(mode="json")}, at=at
        )
    return _invalid("type_mismatch", field, value)


def _check_record_envelope(
    value: object,
    contract: Contract,
    *,
    at: str,
    resolve: ContractResolver | None,
    enum_members: EnumResolver | None,
    keys: KeyCanonicalizer | None,
) -> dict[str, Any] | None:
    """``{record, key, fields: {f: field_result<C.f>}}`` against ``contract``'s own fields.

    ``None`` on any structural or per-field mismatch; the caller turns that
    into the one ``type_mismatch`` the field earns.
    """

    if not isinstance(value, Mapping):
        return None
    record_locator = value.get("record")
    fields_data = value.get("fields")
    if not isinstance(record_locator, str) or not isinstance(fields_data, Mapping):
        return None
    if set(fields_data) != set(contract.fields):
        return None
    key = value.get("key", {})
    if not isinstance(key, Mapping):
        return None
    checked_fields: dict[str, Any] = {}
    for name, declared in contract.fields.items():
        checked = _check_field_result(
            fields_data[name],
            FieldResultType(value=declared.type),
            at=f"{at}/fields/{name}",
            field=name,
            resolve=resolve,
            enum_members=enum_members,
            keys=keys,
        )
        if isinstance(checked, FieldInvalid):
            return None
        checked_fields[name] = checked.value
    return {"record": record_locator, "key": dict(key), "fields": checked_fields}


def _check_result(
    value: object,
    field_type: ResultType,
    *,
    at: str,
    field: str | None,
    resolve: ContractResolver | None,
    enum_members: EnumResolver | None,
    keys: KeyCanonicalizer | None,
) -> FieldPresent | FieldInvalid:
    """``result<C>``: the ``record`` arm is checked against ``C``; the other arms are shape-only."""

    if not isinstance(value, Mapping) or "tag" not in value:
        return _invalid("type_mismatch", field, value)
    tag = value.get("tag")
    if tag == "record":
        target = None if resolve is None else resolve(field_type.contract)
        if target is None:
            return _invalid("type_mismatch", field, value)
        checked = _check_record_envelope(
            value.get("record"),
            target,
            at=at,
            resolve=resolve,
            enum_members=enum_members,
            keys=keys,
        )
        if checked is None:
            return _invalid("type_mismatch", field, value)
        return FieldPresent(value={"tag": "record", "record": checked}, at=at)
    if tag in ("invalid_record", "duplicate"):
        model = InvalidRecordArm if tag == "invalid_record" else DuplicateArm
        try:
            validated = model.model_validate(value)
        except ValidationError:
            return _invalid("type_mismatch", field, value)
        return FieldPresent(value=validated.model_dump(mode="json"), at=at)
    return _invalid("type_mismatch", field, value)


def _check_refusal(
    value: object,
    field_type: RefusalType,
    *,
    at: str,
    field: str | None,
    resolve: ContractResolver | None,
    enum_members: EnumResolver | None,
    keys: KeyCanonicalizer | None,
) -> FieldPresent | FieldInvalid:
    """``refusal<C>``: the body is checked against the exact ``C`` the type names."""

    if not isinstance(value, Mapping) or "code" not in value or "body" not in value:
        return _invalid("type_mismatch", field, value)
    contract_ref = value.get("contract")
    if not isinstance(contract_ref, Mapping) or (
        contract_ref.get("name"),
        contract_ref.get("version"),
    ) != (field_type.contract.name, field_type.contract.version):
        return _invalid("type_mismatch", field, value)
    target = None if resolve is None else resolve(field_type.contract)
    if target is None:
        return _invalid("type_mismatch", field, value)
    # Name and version agreeing is not a pin: the value's own claimed digest
    # must match the exact accepted version, the same way any other pin is
    # judged. A missing or wrong digest is indistinguishable from a refusal
    # claiming a Contract it is not.
    if contract_ref.get("digest") != contract_digest(target).tagged:
        return _invalid("type_mismatch", field, value)
    body = value["body"]
    if not isinstance(body, Mapping):
        return _invalid("type_mismatch", field, value)
    nested = check_record(
        body, target, record=at, resolve=resolve, enum_members=enum_members, keys=keys, base=at
    )
    for result in nested.fields.values():
        if isinstance(result, FieldInvalid):
            return _invalid("type_mismatch", field, value)
    code = value["code"]
    if not isinstance(code, str):
        return _invalid("type_mismatch", field, value)
    return FieldPresent(
        value={"code": code, "contract": dict(contract_ref), "body": dict(body)}, at=at
    )


def check_record(
    data: Mapping[str, object],
    contract: Contract,
    *,
    record: str,
    key: Mapping[str, object] | None = None,
    resolve: ContractResolver | None = None,
    enum_members: EnumResolver | None = None,
    keys: KeyCanonicalizer | None = None,
    base: str = "",
) -> RecordValue:
    """``record<C>`` from raw data: every field gets its own result; siblings never taint.

    A missing required field is ``invalid{absent_required}``, a missing optional
    one is ``absent``. Keys the Contract does not declare are ignored here.
    """

    fields: dict[str, FieldPresent | FieldAbsent | FieldInvalid] = {}
    for name, declared in contract.fields.items():
        if name not in data:
            fields[name] = FieldAbsent() if declared.optional else _invalid("absent_required", name)
            continue
        fields[name] = check_value(
            data[name],
            declared.type,
            at=f"{base}/{name}",
            field=name,
            resolve=resolve,
            enum_members=enum_members,
            keys=keys,
        )
    return RecordValue(record=record, key=dict(key or {}), fields=fields)


# -- casts ----------------------------------------------------------------------------------


def cast_value(
    result: FieldPresent | FieldAbsent | FieldInvalid,
    to: FieldType,
    *,
    field: str | None = None,
    enum_members: EnumResolver | None = None,
    keys: KeyCanonicalizer | None = None,
) -> FieldPresent | FieldAbsent | FieldInvalid:
    """``shape`` ``as: <type>``: an explicit conversion of one field result.

    Absent and invalid inputs pass through. A value that cannot convert becomes
    ``invalid{type_mismatch}``; one that converts but breaks a refinement is
    ``invalid{out_of_range}`` (or the refinement's own code).
    """

    if not isinstance(result, FieldPresent):
        return result
    value = result.value
    converted: object = value
    if isinstance(to, IntType) and isinstance(value, str):
        try:
            converted = int(value.strip(), 10)
        except ValueError:
            return _invalid("type_mismatch", field, value)
    elif isinstance(to, DecimalType) and isinstance(value, str):
        try:
            converted = Decimal(value.strip())
        except InvalidOperation:
            return _invalid("type_mismatch", field, value)
    elif isinstance(to, BoolType) and isinstance(value, str):
        if value not in ("true", "false"):
            return _invalid("type_mismatch", field, value)
        converted = value == "true"
    elif isinstance(to, DateType) and isinstance(value, datetime):
        return _invalid("type_mismatch", field, format_datetime(value))
    elif isinstance(to, StringType) and isinstance(value, Decimal):
        return _invalid("type_mismatch", field, str(value))
    elif isinstance(to, DecimalType) and isinstance(value, int) and not isinstance(value, bool):
        converted = Decimal(value)
    elif isinstance(to, KeyType | KeyPartType):
        cast_key = check_key_value(value, to, at=result.at, field=field, keys=keys, convert=True)
        return (
            _invalid("type_mismatch", field, value)
            if isinstance(cast_key, FieldInvalid)
            else cast_key
        )
    elif isinstance(to, NumberType) and isinstance(value, Decimal):
        converted = canonical_number(value) if value.is_finite() else value
    checked = check_value(
        converted, to, at=result.at, field=field, enum_members=enum_members, keys=keys
    )
    if isinstance(checked, FieldInvalid) and checked.problem.code in (
        "canonical_form_failed",
        "key_unparseable",
    ):
        return _invalid("type_mismatch", field, value)
    return checked


def cast_record(
    record: RecordValue,
    casts: Mapping[str, FieldType],
    *,
    key_fields: Iterable[str] = (),
    enum_members: EnumResolver | None = None,
    keys: KeyCanonicalizer | None = None,
) -> RecordArm | InvalidRecordArm:
    """Cast named fields. Only a failed cast of a key field invalidates the record."""

    key_names = frozenset(key_fields)
    fields = dict(record.fields)
    key_problems: list[Problem] = []
    for name, to in casts.items():
        source = fields.get(name, FieldAbsent())
        cast_result = cast_value(source, to, field=name, enum_members=enum_members, keys=keys)
        fields[name] = cast_result
        if name in key_names and isinstance(cast_result, FieldInvalid):
            key_problems.append(cast_result.problem.model_copy(update={"code": "key_unparseable"}))
    if key_problems:
        return InvalidRecordArm(record=record.record, problems=tuple(key_problems))
    return RecordArm(record=record.model_copy(update={"fields": fields}))


# -- the edge rule ----------------------------------------------------------------------------

EdgeVia = Literal["records", "field"]


def _same_ref(left: ContractRef, right: ContractRef) -> bool:
    if (left.name, left.version) != (right.name, right.version):
        return False
    return left.digest is None or right.digest is None or left.digest == right.digest


def _within(low: Any, high: Any, outer_low: Any, outer_high: Any) -> bool:
    if outer_low is not None and (low is None or low < outer_low):
        return False
    return not (outer_high is not None and (high is None or high > outer_high))


def edge_refusal(src: FieldType, dst: FieldType, *, via: EdgeVia | None = None) -> str | None:
    """Why ``src`` may not flow into ``dst``; ``None`` when the edge is admitted.

    Admitted: identical types; a narrower refinement into a wider one; a
    ``result<C>`` list read through its record arm (``via="records"``) as
    ``record<C>``; a ``field_result<T>`` read through ``$item.fields.f``
    (``via="field"``) as ``T``. Every other conversion is an explicit cast.
    """

    if via == "records":
        if isinstance(src, ListType) and isinstance(src.item, ResultType):
            return edge_refusal(
                ListType(item=RecordType(contract=src.item.contract), max_items=src.max_items),
                dst,
            )
        if isinstance(src, ResultType):
            return edge_refusal(RecordType(contract=src.contract), dst)
        return "only a result<C> is read through .records"
    if via == "field":
        if isinstance(src, FieldResultType):
            return edge_refusal(src.value, dst)
        return "only a field_result<T> is read through $item.fields"
    if src == dst:
        return None
    if isinstance(src, EnumType) and isinstance(dst, StringType):
        return (
            None
            if all(
                isinstance(check_value(member, dst, at="edge"), FieldPresent)
                for member in src.members
            )
            else "enum members do not fit string refinements"
        )
    if src.kind != dst.kind:
        if isinstance(src, ResultType) or (
            isinstance(src, ListType) and isinstance(src.item, ResultType)
        ):
            return "a result<C> is consumed only through its record arm: for_each $steps.x.records"
        if isinstance(src, FieldResultType):
            return "a field_result<T> is read through $item.fields.f, never as a value"
        return f"{render_type(src)} does not flow into {render_type(dst)}; cast it with as:"
    if isinstance(src, SubjectType) and isinstance(dst, SubjectType):
        return (
            None
            if set(src.subject_kinds) <= set(dst.subject_kinds)
            else "the source Subject kinds exceed the destination union"
        )
    if isinstance(src, StringType) and isinstance(dst, StringType):
        if dst.pattern is not None and src.pattern != dst.pattern:
            return "the destination string pattern is not implied by the source"
        if not _within(src.min_len, src.max_len, dst.min_len, dst.max_len):
            return "the source string length is not within the destination's"
        return None
    if isinstance(src, IntType) and isinstance(dst, IntType):
        return (
            None
            if _within(src.min, src.max, dst.min, dst.max)
            else ("the source int range is wider than the destination's")
        )
    if (isinstance(src, DecimalType) and isinstance(dst, DecimalType)) or (
        isinstance(src, NumberType) and isinstance(dst, NumberType)
    ):
        bounds = [None if item is None else Decimal(item) for item in (src.min, src.max)]
        outer = [None if item is None else Decimal(item) for item in (dst.min, dst.max)]
        return (
            None
            if _within(*bounds, *outer)
            else ("the source decimal range is wider than the destination's")
        )
    if isinstance(src, EnumType) and isinstance(dst, EnumType):
        if not set(src.members) <= set(dst.members):
            return "the source enum has members the destination does not"
        if src.ordered and dst.ordered:
            # Both rank their members: the destination must keep the source's order,
            # or a comparison would change meaning across the edge.
            ranks = [dst.members.index(member) for member in src.members]
            if ranks != sorted(ranks):
                return "the destination enum ranks the source's members in another order"
        return None
    if isinstance(src, ListType) and isinstance(dst, ListType):
        if src.max_items > dst.max_items:
            return "the source list may hold more items than the destination admits"
        inner = edge_refusal(src.item, dst.item)
        return None if inner is None else f"list item: {inner}"
    if isinstance(src, NestedType | RecordType | ResultType | RefusalType) and isinstance(
        dst, NestedType | RecordType | ResultType | RefusalType
    ):
        return (
            None
            if _same_ref(src.contract, dst.contract)
            else (f"{src.contract.spelling} is not {dst.contract.spelling}")
        )
    if isinstance(src, VariantType) and isinstance(dst, VariantType):
        if not set(src.arms) <= set(dst.arms) or any(
            not _same_ref(ref, dst.arms[tag]) for tag, ref in src.arms.items()
        ):
            return "the source variant has arms the destination does not"
        return None
    if isinstance(src, FieldResultType) and isinstance(dst, FieldResultType):
        inner = edge_refusal(src.value, dst.value)
        return None if inner is None else f"field_result value: {inner}"
    if isinstance(src, CaptureType) and isinstance(dst, CaptureType):
        # capture<K> flows into capture<*>; one kind never into another.
        return (
            None
            if dst.capture_kind in (ANY_CAPTURE_KIND, src.capture_kind)
            else f"{render_type(src)} is not {render_type(dst)}"
        )
    return f"{render_type(src)} is not {render_type(dst)}"


def assignable(src: FieldType, dst: FieldType, *, via: EdgeVia | None = None) -> bool:
    """Whether a value of ``src`` may flow into ``dst`` without an explicit cast."""

    return edge_refusal(src, dst, via=via) is None


# -- the closed three-valued predicate -------------------------------------------------------

Truth = Literal["true", "false", "unknown"]
Scalar: TypeAlias = str | int | bool | Decimal | date | datetime


class LiteralOperand(_Shape):
    literal: str | int | bool

    @field_validator("literal", mode="before")
    @classmethod
    def _no_float(cls, value: object) -> object:
        if isinstance(value, float):
            raise ValueError("predicate literals are strings, integers or booleans")
        return value


class CountOperand(_Shape):
    """The number of elements of the referenced list (guards and repeat ``until`` only)."""

    count: Ref


def _operand_tag(value: object) -> str | None:
    if isinstance(value, Ref):
        return "ref"
    if isinstance(value, LiteralOperand):
        return "literal"
    if isinstance(value, CountOperand):
        return "count"
    if isinstance(value, Mapping):
        if "$ref" in value:
            return "ref"
        if "literal" in value:
            return "literal"
        if "count" in value:
            return "count"
    return None


Operand: TypeAlias = Annotated[
    Annotated[Ref, Tag("ref")]
    | Annotated[LiteralOperand, Tag("literal")]
    | Annotated[CountOperand, Tag("count")],
    Discriminator(_operand_tag),
]
ComparisonOp = Literal["eq", "ne", "lt", "le", "gt", "ge"]


class Comparison(_Shape):
    op: ComparisonOp
    left: Operand
    right: Operand


class Membership(_Shape):
    """``left`` is (``in``) or is not (``not_in``) one of the literal members or a list."""

    op: Literal["in", "not_in"]
    left: Operand
    right: tuple[str | int | bool, ...] | Ref


class Presence(_Shape):
    """Whether the referenced value is ``present`` (or ``absent``)."""

    op: Literal["present", "absent"]
    of: Ref


class AllOf(_Shape):
    op: Literal["all_of"] = "all_of"
    of: tuple[Predicate, ...] = Field(min_length=1)


class AnyOf(_Shape):
    op: Literal["any_of"] = "any_of"
    of: tuple[Predicate, ...] = Field(min_length=1)


class Not(_Shape):
    op: Literal["not"] = "not"
    of: Predicate


Predicate: TypeAlias = Annotated[
    Comparison | Membership | Presence | AllOf | AnyOf | Not, Field(discriminator="op")
]
for _model in (AllOf, AnyOf, Not):
    _model.model_rebuild()
_PREDICATE: Any = TypeAdapter(Predicate)

PredicateContext = Literal["record", "run"]


def predicate_refs(predicate: Predicate) -> Iterator[Ref]:
    """Every reference a predicate reads, in order."""

    if isinstance(predicate, AllOf | AnyOf):
        for part in predicate.of:
            yield from predicate_refs(part)
        return
    if isinstance(predicate, Not):
        yield from predicate_refs(predicate.of)
        return
    if isinstance(predicate, Presence):
        yield predicate.of
        return
    for operand in (predicate.left, predicate.right):
        if isinstance(operand, Ref):
            yield operand
        elif isinstance(operand, CountOperand):
            yield operand.count


def _has_count(predicate: Predicate) -> bool:
    if isinstance(predicate, AllOf | AnyOf):
        return any(_has_count(part) for part in predicate.of)
    if isinstance(predicate, Not):
        return _has_count(predicate.of)
    if isinstance(predicate, Presence):
        return False
    return any(isinstance(operand, CountOperand) for operand in (predicate.left, predicate.right))


def predicate_context_problem(predicate: Predicate, context: PredicateContext) -> str | None:
    """Why ``predicate`` cannot be evaluated where it is used, or ``None``.

    A ``record`` predicate (a transform's ``where``/``when``) reads the current
    record's fields (``item`` references ``fields.<f>``) and Line parameters; a
    ``run`` predicate (a guard, a repeat ``until``) reads the Procedure input,
    parameters and earlier steps, and may count a list.
    """

    for ref in predicate_refs(predicate):
        if ref.root == "param":
            if len(ref.path) != 1:
                return f"a predicate reads one parameter by name, not {ref.render()!r}"
            continue
        if context == "record":
            if ref.root != "item" or len(ref.path) != 2 or ref.path[0] != "fields":
                return (
                    "a record predicate reads the record's fields ($item.fields.<f>) and "
                    f"parameters, not {ref.render()!r}"
                )
        elif ref.root == "item":
            return f"a guard or repeat predicate cannot read the current item {ref.render()!r}"
    if context == "record" and _has_count(predicate):
        return "a record predicate cannot count a list; aggregate it with a transform"
    return None


_UNKNOWN = object()
_ABSENT = object()


def _not(value: Truth) -> Truth:
    return {"true": "false", "false": "true", "unknown": "unknown"}[value]  # type: ignore[return-value]


def _record_value(
    ref: Ref,
    fields: Mapping[str, FieldPresent | FieldAbsent | FieldInvalid],
    parameters: Mapping[str, object],
    required: frozenset[str],
) -> object:
    if ref.root == "param":
        return parameters.get(ref.path[0], _UNKNOWN)
    name = ref.path[-1]
    result = fields.get(name)
    if isinstance(result, FieldPresent):
        return result.value
    if isinstance(result, FieldAbsent) and name not in required:
        return _ABSENT
    return _UNKNOWN


def _operand(
    operand: Operand,
    fields: Mapping[str, FieldPresent | FieldAbsent | FieldInvalid],
    parameters: Mapping[str, object],
    required: frozenset[str],
) -> object:
    if isinstance(operand, LiteralOperand):
        return operand.literal
    if isinstance(operand, CountOperand):
        return _UNKNOWN
    return _record_value(operand, fields, parameters, required)


def _comparable(left: object, right: object) -> tuple[Any, Any] | None:
    numbers = (int, Decimal)
    if isinstance(left, bool) or isinstance(right, bool):
        return (left, right) if isinstance(left, bool) and isinstance(right, bool) else None
    if isinstance(left, numbers) and isinstance(right, numbers):
        return left, right
    if isinstance(left, Decimal) and isinstance(right, str):
        try:
            return left, Decimal(right)
        except InvalidOperation:
            return None
    if isinstance(left, str) and isinstance(right, Decimal):
        flipped = _comparable(right, left)
        return None if flipped is None else (flipped[1], flipped[0])
    for kind, reader in ((datetime, parse_datetime), (date, date.fromisoformat)):
        if isinstance(left, kind) and isinstance(right, str):
            try:
                return left, reader(right)
            except ValueError:
                return None
        if isinstance(right, kind) and isinstance(left, str):
            try:
                return reader(left), right
            except ValueError:
                return None
    if type(left) is type(right) or (isinstance(left, str) and isinstance(right, str)):
        return left, right
    return None


def evaluate_predicate(
    predicate: Predicate,
    *,
    fields: Mapping[str, FieldPresent | FieldAbsent | FieldInvalid] | RecordValue,
    parameters: Mapping[str, object] | None = None,
    required: Iterable[str] = (),
) -> Truth:
    """Kleene evaluation: an invalid field, or an absent required one, is ``unknown``.

    An absent optional field has no value: a comparison or membership over it is
    ``false``; ``present``/``absent`` test it directly. ``not unknown`` is
    ``unknown``; ``all_of`` is false if any part is false, else unknown if any is;
    ``any_of`` is true if any part is true, else unknown if any is.
    """

    values = fields.fields if isinstance(fields, RecordValue) else fields
    stated = parameters or {}
    needed = frozenset(required)
    if isinstance(predicate, Presence):
        if predicate.of.root == "param":
            present = predicate.of.path[0] in stated
            return "true" if present == (predicate.op == "present") else "false"
        name = predicate.of.path[-1]
        result = values.get(name)
        if isinstance(result, FieldInvalid) or (
            isinstance(result, FieldAbsent | type(None)) and name in needed
        ):
            return "unknown"
        present = isinstance(result, FieldPresent)
        return "true" if present == (predicate.op == "present") else "false"
    if isinstance(predicate, Not):
        return _not(
            evaluate_predicate(predicate.of, fields=values, parameters=stated, required=needed)
        )
    if isinstance(predicate, AllOf | AnyOf):
        parts = [
            evaluate_predicate(part, fields=values, parameters=stated, required=needed)
            for part in predicate.of
        ]
        decisive, other = ("false", "true") if isinstance(predicate, AllOf) else ("true", "false")
        if decisive in parts:
            return decisive  # type: ignore[return-value]
        return "unknown" if "unknown" in parts else other  # type: ignore[return-value]
    left = _operand(predicate.left, values, stated, needed)
    if left is _UNKNOWN:
        return "unknown"
    if isinstance(predicate, Membership):
        if isinstance(predicate.right, Ref):
            members = _record_value(predicate.right, values, stated, needed)
            if members is _UNKNOWN or not isinstance(members, (list, tuple, frozenset, set)):
                return "unknown"
        else:
            members = predicate.right
        if left is _ABSENT:
            return "false"
        inside = any(
            (pair := _comparable(left, member)) is not None and pair[0] == pair[1]
            for member in cast(Iterable[object], members)
        )
        return "true" if inside == (predicate.op == "in") else "false"
    right = _operand(predicate.right, values, stated, needed)
    if right is _UNKNOWN:
        return "unknown"
    if left is _ABSENT or right is _ABSENT:
        return "false"
    pair = _comparable(left, right)
    if pair is None:
        return "unknown"
    a, b = pair
    # Evaluate only the chosen operator. Building every comparison eagerly
    # (as a dict literal of values would) means an operator the pair does not
    # support -- an unordered type under "lt", a decimal NaN under ordering --
    # defeats even an "eq" the pair supports perfectly well.
    comparisons: dict[ComparisonOp, Callable[[], bool]] = {
        "eq": lambda: a == b,
        "ne": lambda: a != b,
        "lt": lambda: a < b,
        "le": lambda: a <= b,
        "gt": lambda: a > b,
        "ge": lambda: a >= b,
    }
    try:
        outcome = comparisons[predicate.op]()
    except (TypeError, InvalidOperation):
        return "unknown"
    return "true" if outcome else "false"


def as_predicate(value: Predicate | Mapping[str, object]) -> Predicate:
    """A predicate from its structured form; expression strings are not a predicate form."""

    if isinstance(value, str):
        raise ContractFormatError(
            "a predicate is a typed structure ({op, left, right}, {op, of}); "
            "expression strings are not accepted"
        )
    if isinstance(value, BaseModel):
        return value
    return cast(Predicate, _PREDICATE.validate_python(value))


__all__ = [
    "CONTRACT_ARTIFACT_FORMAT",
    "CONTRACT_PIN_ROLE",
    "CONTRACT_TYPE_INVALID",
    "CONTRACT_TYPE_REFUSED",
    "REFUSED_TYPE_NAMES",
    "AllOf",
    "AnyOf",
    "BoolType",
    "ANY_CAPTURE_KIND",
    "CaptureType",
    "Comparison",
    "CountOperand",
    "Contract",
    "ContractField",
    "ContractFormatError",
    "ContractLawProblem",
    "ContractRef",
    "ContractTypeRefused",
    "DateTimeType",
    "DateType",
    "DecimalType",
    "NumberType",
    "canonical_number",
    "tree_contract_resolver",
    "DuplicateArm",
    "DurationType",
    "EnumOfType",
    "EnumType",
    "declares_ordered_enum",
    "ordered_enum",
    "FieldAbsent",
    "FieldInvalid",
    "FieldPresent",
    "FieldResult",
    "FieldResultType",
    "FieldType",
    "IntType",
    "InvalidRecordArm",
    "KeyCanonicalizer",
    "KeyPartType",
    "KeyType",
    "KeyPartOutOfBounds",
    "KeyValueRefused",
    "ListType",
    "LiteralOperand",
    "Membership",
    "NestedType",
    "Not",
    "Predicate",
    "PredicateContext",
    "Presence",
    "Problem",
    "ProblemCode",
    "RecordArm",
    "RecordType",
    "RecordValue",
    "RefusalType",
    "ResultType",
    "ResultValue",
    "StringType",
    "SubjectType",
    "Truth",
    "VariantType",
    "as_predicate",
    "assignable",
    "cast_record",
    "cast_value",
    "check_key_value",
    "key_type_problem",
    "key_types",
    "check_record",
    "check_value",
    "coerce_field_type",
    "contract_digest",
    "contract_identity",
    "contract_path",
    "contract_path_for_identity",
    "contract_path_parts",
    "contract_ref_for_identity",
    "contract_type_refusal",
    "edge_refusal",
    "evaluate_contract_law",
    "evaluate_predicate",
    "predicate_context_problem",
    "predicate_refs",
    "map_type_refs",
    "parse_contract",
    "parse_contract_ref",
    "parse_field_spelling",
    "parse_type",
    "pin_contract_refs",
    "records",
    "render_contract",
    "render_type",
    "type_refs",
    "validate_contract",
]
