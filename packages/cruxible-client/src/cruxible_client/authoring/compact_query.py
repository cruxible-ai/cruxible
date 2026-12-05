"""Client-side helpers for the ``query`` read verb.

- ``QueryResult`` wraps one answer page: ``.rows`` (dicts), ``.columns``,
  ``.truncated``, ``.next_page()``, ``.table()`` and iteration over the rows.
- ``CompactQuery`` is the typed sugar a World kind hands back:
  ``w.dev.roadmap_item.where(adoption_state="adopted").select("task_title")``.
  Keyword filters take operator suffixes (``__ne``, ``__lt``, ``__lte``,
  ``__gt``, ``__gte``, ``__in``, ``__exists``, ``__contains``); every name and
  enum value is checked against the World's vocabulary before the wire. A
  field leaf that is ``self``, a Python keyword, contains ``__`` or ends in
  ``_`` is spelled with one trailing underscore (``self_``, ``class_``,
  ``status__ne_``), before any operator suffix (``self___ne``).
- ``parse_where`` reads the CLI's ``f=v`` / ``f!=v`` / ``f<v`` / ``f in a,b`` /
  ``f exists`` / ``f~text`` expressions, and ``render_query_table`` prints a page
  as an aligned table of values and flags.
"""

from __future__ import annotations

import difflib
import json
import keyword
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel

from cruxible_client.authoring.sdk_types import LiteralValue, SdkError, SubjectRef
from cruxible_client.contracts._read_limits import WHERE_SYNTAX as WHERE_SYNTAX
from cruxible_client.contracts.compact_query import (
    QUERY_FILTER_OPERATORS,
    QueryColumn,
    QueryFilter,
    QueryRequest,
    QueryResultRecord,
    query_filter,
)
from cruxible_client.contracts.public_names import public_name
from cruxible_client.contracts.read_values import ShownObject, TruncatedText
from cruxible_client.contracts.shapes import (
    claim_value_kind,
    ordered_enum,
    subject_value_kinds,
    value_type_name,
)
from cruxible_client.contracts.temporal import temporal_value_text
from cruxible_client.contracts.write import subject_reference

if TYPE_CHECKING:  # pragma: no cover - typing only
    from cruxible_client.authoring.world import World


class QueryNameError(SdkError):
    """A query names a field, operator or value the World's vocabulary does not hold."""

    code = "cruxible.sdk.query_name_refused"

    def __init__(self, message: str, *, nearest: Sequence[str] = ()) -> None:
        self.nearest = tuple(nearest)
        hint = f"; nearest: {', '.join(self.nearest)}" if self.nearest else ""
        super().__init__(f"{message}{hint}")


# -- the answer page --------------------------------------------------------------


class QueryResult:
    """One page of a ``query`` answer, values first.

    Iterate it for row dicts. Next: ``result.next_page()`` while ``truncated``; ``cx.get(ref)``
    on a row's ref or Claim ID for evidence and history.
    """

    def __init__(
        self,
        page: QueryResultRecord,
        *,
        fetch: Callable[[str], QueryResult] | None = None,
    ) -> None:
        self.page = page
        self._fetch = fetch

    @property
    def rows(self) -> list[dict[str, Any]]:
        """The page's rows as plain dicts, one per Subject or artifact. Next:
        ``result.table()``.
        """

        return [dict(row) for row in self.page.rows]

    @property
    def columns(self) -> tuple[QueryColumn, ...]:
        """What each column holds: field, predicate and value shape. Next: ``result.rows``."""

        return self.page.columns

    @property
    def truncated(self) -> bool:
        """Whether more rows follow this page. Next: ``result.next_page()``."""

        return self.page.truncated

    @property
    def next_cursor(self) -> str | None:
        """The cursor that continues this answer, when truncated. Next: ``result.next_page()``."""

        return self.page.next_cursor

    @property
    def notes(self) -> tuple[str, ...]:
        """What the daemon noted about the answer: dropped fields, cuts, hints.

        Next: act on a note, or ``result.rows``.
        """

        return self.page.notes

    @property
    def receipt(self) -> Any:
        """The replay receipt: the request, coordinate and result digest.

        Next: ``cx.at(...)`` with its coordinate to read the same state again.
        """

        return self.page.receipt

    def next_page(self) -> QueryResult | None:
        """The page after this one, or None when this page is the last.

        Next: ``page.rows``, or ``result.pages()`` to walk them all.
        """

        if self.page.next_cursor is None or self._fetch is None:
            return None
        return self._fetch(self.page.next_cursor)

    def pages(self) -> Iterator[QueryResult]:
        """This page and every page after it.

        Next: ``row`` dicts from each page's ``rows``.
        """

        current: QueryResult | None = self
        while current is not None:
            yield current
            current = current.next_page()

    def table(self) -> str:
        """The page as an aligned text table of values and flags, then its notes.

        Next: ``print(result.table())``.
        """

        return render_query_table(self.page)

    def __iter__(self) -> Iterator[dict[str, Any]]:
        return iter(self.rows)

    def __len__(self) -> int:
        return len(self.page.rows)

    def __repr__(self) -> str:
        return (
            f"<QueryResult rows={len(self.page.rows)} truncated={self.page.truncated} "
            f"mode={self.page.receipt.mode}>"
        )

    def __str__(self) -> str:
        """The table ``cruxible query`` prints for this page; ``repr()`` stays short."""

        return render_query_table(self.page)


# -- the table ----------------------------------------------------------------------

_CELL_WIDTH = 60

#: Columns that name a row's identity: never cut, so an id can be copied whole.
_WHOLE_COLUMNS = frozenset({"subject", "subject_id"})


def _cut(text: str, width: int | None) -> str:
    return text if width is None or len(text) <= width else text[: width - 1] + "…"


def _cell(value: object, width: int | None = _CELL_WIDTH) -> str:
    if value is None:
        return "-"
    if isinstance(value, TruncatedText):
        # A preview always reads as cut, however short the shown part is.
        text = " ".join(value.preview.split())
        return (text if width is None or len(text) < width else text[: width - 1]) + "…"
    if isinstance(value, ShownObject):
        value = json.dumps(value.object, ensure_ascii=False, sort_keys=True)
    if isinstance(value, BaseModel):
        value = value.model_dump(mode="json")
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list | tuple):
        text = ", ".join(_cell(item, width) for item in value) if value else "-"
    else:
        text = str(value)
    return _cut(" ".join(text.split()), width)


def _none_text(none: object, width: int | None = _CELL_WIDTH) -> str:
    """A none (an inverse Claim) as ``get`` names it: ``none``, or ``none of <unit>``."""

    of = none.get("of") if isinstance(none, Mapping) else getattr(none, "of", None)
    return "none" if of is None else f"none of {_cell(of, width)}"


def _cell_with_nones(row: Mapping[str, Any], name: str, width: int | None = _CELL_WIDTH) -> str:
    """A cell's value, then each live none behind it: a held none is never ``-``.

    ``-`` stays the cell of a field with no value and no none (unknown).
    """

    value = row.get(name)
    nones = row.get("nones")
    held = nones.get(name) if isinstance(nones, Mapping) else None
    if not held:
        return _cell(value, width)
    shown = [] if value is None or value == [] or value == () else [_cell(value, width)]
    return _cell(", ".join([*shown, *(_none_text(none, width) for none in held)]), width)


#: Columns whose cells name stored identities, by row kind: a table shows each
#: by its public name (``cruxible.``), while the typed rows keep the stored one.
_IDENTITY_COLUMNS: dict[str, frozenset[str]] = {
    "ClaimType": frozenset({"evidence"}),
    "CaptureContract": frozenset({"name", "sources"}),
}


def _public_cell(value: object) -> object:
    if isinstance(value, str):
        return public_name(value)
    if isinstance(value, list | tuple):
        return [_public_cell(item) for item in value]
    return value


def render_query_table(page: QueryResultRecord, *, truncate: bool = True) -> str:
    """An aligned table of the page's values and flags, then its notes.

    A cell longer than 60 characters is cut with an ellipsis, except the
    ``subject`` and ``subject_id`` columns; ``truncate=False`` cuts none.
    """

    names = [column.name for column in page.columns]
    rows: list[dict[str, Any]] = [dict(row) for row in page.rows]
    identity_columns = _IDENTITY_COLUMNS.get(page.kind or "", frozenset())
    for row in rows:
        for name in identity_columns & row.keys():
            row[name] = _public_cell(row[name])
    header: list[str] = []
    if rows and "subject" in rows[0]:
        header.append("subject")
    header.extend(name for name in names if name not in header)
    if rows and "flags" in rows[0]:
        header.append("flags")
    if not rows:
        header = header or names

    def width(name: str) -> int | None:
        return None if not truncate or name in _WHOLE_COLUMNS else _CELL_WIDTH

    cells = [[_cell_with_nones(row, name, width(name)) for name in header] for row in rows]
    widths = [
        max([len(name), *(len(line[index]) for line in cells)]) for index, name in enumerate(header)
    ]
    lines = ["  ".join(name.ljust(widths[i]) for i, name in enumerate(header)).rstrip()]
    lines.extend(
        "  ".join(value.ljust(widths[i]) for i, value in enumerate(line)).rstrip() for line in cells
    )
    if not rows:
        lines.append("(no rows)")
    lines.extend(f"note: {note}" for note in page.notes)
    return "\n".join(lines)


# -- CLI where expressions --------------------------------------------------------

_IN_RE = re.compile(r"^\s*([A-Za-z0-9_.]+)\s+in\s+(.+?)\s*$")
_EXISTS_RE = re.compile(r"^\s*([A-Za-z0-9_.]+)\s+(!?)exists\s*$")
_OPERATOR_RE = re.compile(r"^\s*([A-Za-z0-9_.]+)\s*(==|!=|<=|>=|=|<|>|~)\s*(.*?)\s*$")
_SYMBOLS = {
    "==": "eq",
    "=": "eq",
    "!=": "ne",
    "<": "lt",
    "<=": "lte",
    ">": "gt",
    ">=": "gte",
    "~": "contains",
}


def parse_where(expression: str) -> QueryFilter:
    """The authored filter grammar's single-comparison case, with CLI spellings."""
    from cruxible_client.contracts.query.authored import QuerySpecError, parse_filter

    membership = _IN_RE.fullmatch(expression)
    comparison = _OPERATOR_RE.fullmatch(expression)
    grammar_case = (
        expression.lstrip().startswith(("exists ", "not exists "))
        or (membership is not None and membership.group(2).startswith("("))
        or (comparison is not None and comparison.group(3).startswith(('"', "'")))
    )
    if grammar_case:
        try:
            parsed = parse_filter(expression)
            if parsed.kind == "presence":
                return query_filter(str(parsed.operands[0].value), "exists", True)
            if parsed.kind == "not" and parsed.children[0].kind == "presence":
                return query_filter(str(parsed.children[0].operands[0].value), "exists", False)
            if parsed.kind in {"comparison", "membership"} and all(
                item.kind in {"literal", "name", "decimal"} for item in parsed.operands[1:]
            ):
                field = str(parsed.operands[0].value)
                if parsed.kind == "membership":
                    return query_filter(field, "in", [item.value for item in parsed.operands[1:]])
                return query_filter(field, parsed.operator, parsed.operands[1].value)
        except QuerySpecError as exc:
            raise ValueError(str(exc)) from exc
        raise ValueError("--where takes one comparison, membership, or presence test")

    try:
        match = _EXISTS_RE.fullmatch(expression)
        if match is not None:
            parsed = parse_filter(("not " if match.group(2) else "") + "exists " + match.group(1))
            return query_filter(match.group(1), "exists", parsed.kind != "not")
        match = _IN_RE.fullmatch(expression)
        if match is not None:
            raw = match.group(2)
            if raw.startswith("(") and raw.endswith(")"):
                raw = raw[1:-1]
            values = [item.strip() for item in raw.split(",") if item.strip()]
            if values:
                parse_filter(
                    match.group(1)
                    + " in ("
                    + ", ".join(json.dumps(value) for value in values)
                    + ")"
                )
                return query_filter(match.group(1), "in", values)
        match = _OPERATOR_RE.fullmatch(expression)
        if match is not None and match.group(3):
            operator = _SYMBOLS[match.group(2)]
            parsed = parse_filter(
                match.group(1) + " " + match.group(2) + " " + json.dumps(match.group(3))
            )
            return query_filter(match.group(1), operator, parsed.operands[1].value)
    except QuerySpecError as exc:
        raise ValueError(
            f"cannot read the filter {expression!r}; write one of {WHERE_SYNTAX}"
        ) from exc
    raise ValueError(
        f"cannot read the filter {expression!r}; write one of {WHERE_SYNTAX}, "
        "for example 'adoption_state=adopted'"
    )


# -- the typed World sugar ----------------------------------------------------------

_SUFFIXES = tuple(operator for operator in QUERY_FILTER_OPERATORS if operator != "eq")
_ORDERED = frozenset({"integer", "number", "string"})
#: The generation a Subject (its shell or any Claim about it) last changed in:
#: a reserved field the daemon serves for where, select and order_by.
LAST_CHANGED_FIELD = "last_changed"
_LAST_CHANGED_OPERATORS = ("eq", "ne", "lt", "lte", "gt", "gte", "in")


def keyword_name(field: str) -> str | None:
    """The ``where()`` keyword a field leaf is spelled as, or None if none can be.

    A leaf that is ``self``, a Python keyword, carries the operator separator
    ``__``, or already ends in ``_`` takes one trailing underscore: ``self_``,
    ``class_``, ``status__ne_``. Every other identifier is its own keyword. The
    escaped names are exactly those ending in ``_``, so the rule is injective,
    and no keyword, bare or operator-suffixed, reads as another field's.
    """

    if not field.isidentifier():
        return None
    if field == "self" or keyword.iskeyword(field) or "__" in field or field.endswith("_"):
        return field + "_"
    return field


def keyword_field(key: str) -> tuple[str, str]:
    """Split one ``where()`` keyword into the field it names and its operator."""

    name, operator = key, "eq"
    head, _, suffix = key.rpartition("__")
    if head and suffix in _SUFFIXES:
        name, operator = head, suffix
    if name.endswith("_") and keyword_name(name[:-1]) == name:
        name = name[:-1]
    return name, operator


def _nearest(value: str, names: Sequence[str]) -> tuple[str, ...]:
    return tuple(difflib.get_close_matches(value, sorted(set(names)), n=5, cutoff=0.5))


def _wire_value(value: object) -> object:
    if isinstance(value, LiteralValue):
        return value.value
    if isinstance(value, SubjectRef):
        return value.address
    temporal = temporal_value_text(value)
    return value if temporal is None else temporal


class CompactQuery:
    """A compact query over one World kind, built one step at a time.

    Each step returns a new query, so a partial query can be reused. ``run()``
    answers one page; iterating the query walks every page.
    """

    def __init__(
        self,
        world: World,
        kind: str,
        *,
        where: tuple[QueryFilter, ...] = (),
        select: tuple[str, ...] = (),
        order_by: tuple[str, ...] = (),
        limit: int | None = None,
    ) -> None:
        self._world = world
        self._kind = kind
        self._where = where
        self._select = select
        self._order_by = order_by
        self._limit = limit

    def _with(self, **changes: Any) -> CompactQuery:
        fields: dict[str, Any] = {
            "where": self._where,
            "select": self._select,
            "order_by": self._order_by,
            "limit": self._limit,
        }
        fields.update(changes)
        return CompactQuery(self._world, self._kind, **fields)

    # -- vocabulary --------------------------------------------------------------

    def _fields(self) -> dict[str, str]:
        """Every name a field may be spelled as, mapped to its full predicate."""

        names: dict[str, str] = {}
        for leaf, predicates in self._world._leaf_map(self._kind).items():
            for predicate in predicates:
                names[predicate] = predicate
            if len(predicates) == 1:
                names[leaf] = predicates[0]
        return names

    def _recency(self, name: str) -> bool:
        """``last_changed`` keeps its reserved meaning unless a predicate's full name is it."""

        return name == LAST_CHANGED_FIELD and self._fields().get(name) != name

    def _predicate(self, name: str) -> str | None:
        if name == "subject_id" or self._recency(name):
            return None
        names = self._fields()
        if name not in names:
            raise QueryNameError(
                f"{self._kind} has no field {name!r}",
                nearest=_nearest(name, [*names, "subject_id", LAST_CHANGED_FIELD]),
            )
        return names[name]

    def _check(self, name: str, operator: str, value: object) -> object:
        if self._recency(name):
            if operator not in _LAST_CHANGED_OPERATORS:
                raise QueryNameError(
                    f"{operator!r} does not apply to {LAST_CHANGED_FIELD}; use "
                    + ", ".join(_LAST_CHANGED_OPERATORS)
                )
            values = list(value) if operator == "in" and isinstance(value, Sequence) else [value]
            if operator == "in" and (isinstance(value, str) or not values):
                raise QueryNameError(f"{LAST_CHANGED_FIELD}__in takes a nonempty list")
            if any(isinstance(item, bool) or not isinstance(item, int) for item in values):
                raise QueryNameError(f"{LAST_CHANGED_FIELD} compares with a generation number")
            return values if operator == "in" else values[0]
        predicate = self._predicate(name)
        if predicate is None:
            if operator == "exists":
                raise QueryNameError("subject_id always exists; use eq, ne, in or contains")
            from cruxible_client.authoring.world import WorldSubjectEdit

            if operator == "in" and isinstance(value, Sequence) and not isinstance(value, str):
                return [
                    self._world._resolve_kind_subject_id(self._kind, item, strict=True)
                    if isinstance(item, (str, SubjectRef, WorldSubjectEdit))
                    else item
                    for item in value
                ]
            if operator == "contains":
                if isinstance(value, (SubjectRef, WorldSubjectEdit)):
                    return self._world._resolve_kind_subject_id(self._kind, value, strict=True)
                return value
            if isinstance(value, (str, SubjectRef, WorldSubjectEdit)):
                return self._world._resolve_kind_subject_id(self._kind, value, strict=True)
            return value
        claim_type = self._world.claim_type(predicate)
        object_kind = claim_value_kind(claim_type.value_type)
        members = claim_type.members
        declared = (
            value_type_name(claim_type.value_type) if object_kind == "literal" else object_kind
        )
        if operator == "exists":
            if not isinstance(value, bool):
                raise QueryNameError(f"{name}__exists takes true or false")
            return value
        ranked = ordered_enum(claim_type.value_type)
        if (
            operator in {"lt", "lte", "gt", "gte"}
            and ranked is None
            and (members or declared not in _ORDERED)
        ):
            raise QueryNameError(
                f"{operator!r} does not apply to {name}; use eq, ne, in, exists"
                + (", contains" if members or declared == "string" else "")
                + (" (its enum is unordered)" if members else "")
            )
        if operator == "contains" and declared not in {"string", "subject"}:
            raise QueryNameError(f"'contains' does not apply to {name}, which is not text")
        values = list(value) if operator == "in" and isinstance(value, Sequence) else [value]
        if operator == "in" and (isinstance(value, str) or not values):
            raise QueryNameError(f"{name}__in takes a nonempty list of values")
        if object_kind == "subject":
            from cruxible_client.authoring.world import WorldStructureError, WorldSubjectEdit

            allowed = subject_value_kinds(claim_type.value_type)
            wired: list[object] = []
            for item in values:
                if isinstance(item, (SubjectRef, WorldSubjectEdit)):
                    address = self._world._check_subject_handle(item)
                    if operator != "contains" and allowed:
                        actual_kind = address.partition("/")[0]
                        if actual_kind not in allowed:
                            raise WorldStructureError(
                                f"{item!r} is a {actual_kind!r} Subject, not "
                                + " or ".join(allowed)
                            )
                    wired.append(address)
                elif isinstance(item, str) and operator != "contains":
                    canonical = subject_reference(item)
                    wired.append(canonical if isinstance(canonical, str) else item)
                else:
                    wired.append(_wire_value(item))
        else:
            wired = [_wire_value(item) for item in values]
        if members and operator != "contains":
            for item in wired:
                if item not in members:
                    raise QueryNameError(
                        f"{item!r} is not a member of {predicate}", nearest=tuple(members)
                    )
        return wired if operator == "in" else wired[0]

    # -- building ------------------------------------------------------------------

    def where(self, /, **filters: object) -> CompactQuery:
        """Add all-of filters: ``field=value`` or ``field__<op>=value``.

        A leaf that is ``self``, a Python keyword, contains ``__`` or ends in
        ``_`` is spelled with one trailing underscore (see ``keyword_name``).

        Next: ``.select(...)``, then ``.run()`` or iterate it.
        """

        added: list[QueryFilter] = []
        for key, value in filters.items():
            name, operator = keyword_field(key)
            head, _, suffix = key.rpartition("__")
            if (
                operator == "eq"
                and head
                and suffix
                and name not in {"subject_id", LAST_CHANGED_FIELD}
                and name not in self._fields()
            ):
                raise QueryNameError(
                    f"{key!r} names no operator {suffix!r}",
                    nearest=_nearest(suffix, _SUFFIXES),
                )
            checked = self._check(name, operator, value)
            added.append(query_filter(self._wire_field(name), operator, checked))
        return self._with(where=(*self._where, *added))

    def _wire_field(self, name: str) -> str:
        """The full predicate a World name sends, which the daemon resolves as itself."""

        if self._recency(name):
            return name
        return self._predicate(name) or "subject_id"

    def select(self, *fields: str) -> CompactQuery:
        """Choose the columns, by short or full predicate name.

        Next: ``.run()`` or iterate it.
        """

        wired = tuple(self._wire_field(name) for name in fields)
        return self._with(select=(*self._select, *wired))

    def order_by(self, *fields: str) -> CompactQuery:
        """Order rows by fields; prefix ``-`` for descending.

        ``-last_changed`` (first) lists the most recently changed Subjects first.

        Next: ``.run()``.
        """

        wired = tuple(
            ("-" if name.startswith("-") else "") + self._wire_field(name.removeprefix("-"))
            for name in fields
        )
        return self._with(order_by=(*self._order_by, *wired))

    def limit(self, count: int) -> CompactQuery:
        """Cap the page at ``count`` rows. Next: ``.run()``, then ``result.next_page()``."""

        return self._with(limit=count)

    def request(self) -> QueryRequest:
        """The ``cx.query`` request this builds, checked against the World.

        Next: ``.run()``, or pass it to ``cx.query(...)`` yourself.
        """

        fields: dict[str, Any] = {
            "kind": self._kind,
            "where": self._where,
            "select": self._select,
            "order_by": self._order_by,
        }
        if self._limit is not None:
            fields["limit"] = self._limit
        return QueryRequest(**fields)

    def run(self) -> QueryResult:
        """Answer one page at the World's coordinate.

        Next: ``result.rows`` or ``result.table()``; ``result.next_page()`` while truncated.
        """

        self._world._assert_current()
        return self._world._playbill._run_query_request(self.request())

    def __iter__(self) -> Iterator[dict[str, Any]]:
        for page in self.run().pages():
            yield from page

    def __repr__(self) -> str:
        return f"<CompactQuery {self._kind} where={len(self._where)} select={self._select}>"


def filters_from_mappings(where: Sequence[QueryFilter | Mapping[str, Any]]) -> tuple[Any, ...]:
    """Normalize SDK ``where`` items (typed filters or plain mappings) for a request."""

    return tuple(
        item.model_dump(mode="json", by_alias=True) if hasattr(item, "model_dump") else dict(item)
        for item in where
    )


__all__ = [
    "LAST_CHANGED_FIELD",
    "CompactQuery",
    "QueryNameError",
    "QueryResult",
    "WHERE_SYNTAX",
    "filters_from_mappings",
    "keyword_field",
    "keyword_name",
    "parse_where",
    "render_query_table",
]
