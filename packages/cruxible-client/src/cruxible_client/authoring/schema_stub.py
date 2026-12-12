"""Render an instance's accepted vocabulary as a compact, runnable ``schema.py`` module.

Generates plain typed ``Subject`` subclasses plus companion ``*Patch``
``TypedDict`` definitions for static partial-update checks under pyright and
mypy. The output depends only on the accepted ``SubjectKind`` and ``ClaimType``
definitions, is byte-identical for the same vocabulary, and stamps a header
digest so callers and floor delivery skip unchanged renders.
"""

from __future__ import annotations

import hashlib
import json
import keyword
import os
import re
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING, Any, Literal

from cruxible_client.authoring.floor_apply import write_workspace_file
from cruxible_client.authoring.schema import kind_to_class_name, safe_python_field_name
from cruxible_client.contracts.claim_types import ClaimType
from cruxible_client.contracts.public_names import public_name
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
from cruxible_client.contracts.workspace_layout import (
    SCHEMA_PATH,
    SCHEMA_TYPES_PATH,
    ensure_workspace_directory,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from cruxible_client.contracts import OrientSection
    from cruxible_client.contracts.orient import OrientSubjectKind
    from cruxible_client.contracts.projection import AcceptedCoordinate
    from cruxible_client.transport.http import CruxibleClient

SCHEMA_HEADER_TAG = "cruxible-schema-v1"
_DIGEST_PREFIX = "# Vocabulary digest: "


class RenderedSchemaStub(str):
    """``schema.py`` text carrying optional companion ``schema_types.py`` text."""

    types_text: str | None

    def __new__(cls, text: str, *, types_text: str | None = None) -> RenderedSchemaStub:
        obj = super().__new__(cls, text)
        obj.types_text = types_text
        return obj


def _leaf_class_name(kind: str) -> str:
    leaf = kind.rpartition(".")[2]
    parts = [segment for segment in leaf.split("_") if segment]
    name = "".join(part[0].upper() + part[1:] for part in parts) or "Item"
    if name[0].isdigit() or keyword.iskeyword(name):
        name = f"Kind{name}"
    return name


_RESERVED_STUB_NAMES = frozenset(
    {
        "Annotated",
        "Any",
        "ClassVar",
        "Field",
        "Literal",
        "Ref",
        "Required",
        "Subject",
        "TypedDict",
        "date",
        "datetime",
    }
)


def _assign_class_names(
    kinds: Iterable[str],
    *,
    patch_kinds: Collection[str] = (),
    row_kinds: Collection[str] = (),
) -> dict[str, str]:
    """Allocate collision-free Subject, ``*Patch``, and ``*Row`` class names together."""
    ordered = sorted(set(kinds), key=lambda k: k.encode("utf-8"))
    patch_set = set(patch_kinds)
    row_set = set(row_kinds)
    leaf_counts: dict[str, int] = {}
    for kind in ordered:
        leaf = _leaf_class_name(kind)
        leaf_counts[leaf] = leaf_counts.get(leaf, 0) + 1

    def _companion_names(kind: str, base_name: str) -> tuple[str, ...]:
        names = [base_name]
        if kind in patch_set:
            names.append(f"{base_name}Patch")
        if kind in row_set:
            names.append(f"{base_name}Row")
        return tuple(names)

    assigned: dict[str, str] = {}
    used: set[str] = set(_RESERVED_STUB_NAMES)
    for kind in ordered:
        leaf = _leaf_class_name(kind)
        candidate = leaf if leaf_counts[leaf] == 1 else kind_to_class_name(kind)
        if any(name in used for name in _companion_names(kind, candidate)):
            candidate = kind_to_class_name(kind)
        suffix = 2
        base = candidate
        while any(name in used for name in _companion_names(kind, candidate)):
            candidate = f"{base}{suffix}"
            suffix += 1
        assigned[kind] = candidate
        used.update(_companion_names(kind, candidate))
    return assigned


def _default_kind_for_class(class_name: str) -> str:
    step = re.sub(r"(.)([A-Z][a-z]+)", r"\1_\2", class_name)
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", step).lower()


def _render_type_expr(
    field_type: FieldType,
    *,
    class_names: Mapping[str, str],
    enum_aliases: Mapping[tuple[str, ...], str],
    imports: set[str],
) -> tuple[str, list[str]]:
    """Return ``(python_type_expr, field_kwargs)`` for one Cruxible ``FieldType``."""
    kwargs: list[str] = []
    if isinstance(field_type, StringType):
        if field_type.min_len is not None:
            kwargs.append(f"min_len={field_type.min_len}")
        if field_type.max_len is not None:
            kwargs.append(f"max_len={field_type.max_len}")
        if field_type.pattern is not None:
            kwargs.append(f"pattern={json.dumps(field_type.pattern)}")
        return "str", kwargs
    if isinstance(field_type, BoolType):
        return "bool", kwargs
    if isinstance(field_type, IntType):
        if field_type.min is not None:
            kwargs.append(f"min={field_type.min}")
        if field_type.max is not None:
            kwargs.append(f"max={field_type.max}")
        return "int", kwargs
    if isinstance(field_type, NumberType):
        if field_type.min is not None:
            kwargs.append(f"min={field_type.min!r}")
        if field_type.max is not None:
            kwargs.append(f"max={field_type.max!r}")
        return "float", kwargs
    if isinstance(field_type, DateTimeType):
        imports.add("datetime")
        return "datetime", kwargs
    if isinstance(field_type, DateType):
        imports.add("date")
        return "date", kwargs
    if isinstance(field_type, EnumType):
        if field_type.ordered:
            kwargs.append("ordered=True")
        alias = enum_aliases.get(field_type.members)
        if alias is not None:
            return alias, kwargs
        imports.add("Literal")
        members = ", ".join(json.dumps(member) for member in field_type.members)
        return f"Literal[{members}]", kwargs
    if isinstance(field_type, SubjectType):
        imports.add("Ref")
        targets = " | ".join(
            class_names[target]
            for target in sorted(field_type.subject_kinds)
            if target in class_names
        )
        return (f"Ref[{targets}]" if targets else "Ref[Subject]"), kwargs
    if isinstance(field_type, ListType):
        inner_expr, _inner_kwargs = _render_type_expr(
            field_type.item,
            class_names=class_names,
            enum_aliases=enum_aliases,
            imports=imports,
        )
        kwargs.append("list_value=True")
        kwargs.append(f"max_items={field_type.max_items}")
        return f"list[{inner_expr}]", kwargs
    imports.add("Any")
    return "Any", kwargs


def _render_wire_type_expr(
    field_type: FieldType,
    *,
    enum_aliases: Mapping[tuple[str, ...], str],
    imports: set[str],
) -> str:
    """Return the JSON-wire Python type expression for ``*Row`` pipeline ``TypedDict``s."""
    if isinstance(field_type, (StringType, DateType, DateTimeType, SubjectType)):
        return "str"
    if isinstance(field_type, BoolType):
        return "bool"
    if isinstance(field_type, IntType):
        return "int"
    if isinstance(field_type, NumberType):
        return "float"
    if isinstance(field_type, EnumType):
        alias = enum_aliases.get(field_type.members)
        if alias is not None:
            return alias
        imports.add("Literal")
        members = ", ".join(json.dumps(member) for member in field_type.members)
        return f"Literal[{members}]"
    if isinstance(field_type, ListType):
        inner = _render_wire_type_expr(
            field_type.item,
            enum_aliases=enum_aliases,
            imports=imports,
        )
        return f"list[{inner}]"
    imports.add("Any")
    return "Any"


def _collect_ref_kinds(field_type: FieldType, out: set[str]) -> None:
    if isinstance(field_type, SubjectType):
        out.update(field_type.subject_kinds)
    elif isinstance(field_type, ListType):
        _collect_ref_kinds(field_type.item, out)


def _field_name_for_kind(kind: str, predicate: str, taken: set[str]) -> str:
    prefix = f"{kind}."
    raw = predicate[len(prefix) :] if predicate.startswith(prefix) else predicate.rpartition(".")[2]
    if "." in raw:
        raw = raw.replace(".", "_")
    name = safe_python_field_name(raw)
    if name not in taken:
        return name
    full = safe_python_field_name(predicate.replace(".", "_"))
    candidate = full
    suffix = 2
    while candidate in taken:
        candidate = f"{full}_{suffix}"
        suffix += 1
    return candidate


def render_schema_stub(
    claim_type_envelopes: Iterable[Mapping[str, object]],
    *,
    subject_kinds: Iterable[OrientSubjectKind] = (),
    coordinate: AcceptedCoordinate | None = None,
    split_typed_dicts: bool = True,
) -> RenderedSchemaStub:
    """Render accepted ClaimTypes and SubjectKinds as a compact ``schema.py`` module.

    When ``split_typed_dicts=True`` (default), companion ``*Patch`` and ``*Row``
    TypedDicts are placed in ``types_text`` (written to ``.cruxible/schema_types.py``)
    and re-exported by ``schema.py``, cutting ``schema.py`` by ~65% while preserving
    ``from schema import ModelPatch, ModelRow`` under runtime and pyright.
    """
    del coordinate  # Vocabulary stub depends strictly on vocabulary, not head OID.

    parsed_types: list[ClaimType] = []
    for envelope in claim_type_envelopes:
        ct = envelope if isinstance(envelope, ClaimType) else ClaimType.model_validate(envelope)
        if ct.lifecycle.state != "live":
            continue
        parsed_types.append(ct)
    parsed_types.sort(key=lambda item: item.predicate.encode("utf-8"))

    kind_meta: dict[str, tuple[str, ...]] = {}
    kind_rules: dict[str, str] = {}
    all_kinds: set[str] = set()
    for sk in subject_kinds:
        all_kinds.add(sk.kind)
        kind_meta[sk.kind] = tuple(sk.keys)
        kind_rules[sk.kind] = sk.rule

    fields_by_kind: dict[str, list[ClaimType]] = {}
    for ct in parsed_types:
        _collect_ref_kinds(ct.value, all_kinds)
        for kind in ct.allowed_subject_kinds:
            if kind == "semantic.subject":
                continue
            all_kinds.add(kind)
            fields_by_kind.setdefault(kind, []).append(ct)

    patch_kinds: set[str] = set()
    row_kinds: set[str] = set()
    for kind in all_kinds:
        cts_for_kind = fields_by_kind.get(kind, [])
        implicit_id = kind_meta.get(kind) == (f"{kind}.id",)
        non_implicit_cts = [
            ct for ct in cts_for_kind if not (implicit_id and ct.predicate == f"{kind}.id")
        ]
        if non_implicit_cts:
            patch_kinds.add(kind)
        key_preds_for_kind = set(kind_meta.get(kind, ()))
        has_row_values = any(
            ct.cardinality == "many" or ct.predicate not in key_preds_for_kind
            for ct in non_implicit_cts
        )
        if kind_rules.get(kind) != "minted" and has_row_values:
            row_kinds.add(kind)

    class_names = _assign_class_names(all_kinds, patch_kinds=patch_kinds, row_kinds=row_kinds)
    # Hoist long enum literals (each appears on Subject, Patch, and Row).
    enum_counts: dict[tuple[str, ...], int] = {}
    enum_hint_name: dict[tuple[str, ...], str] = {}
    for ct in parsed_types:
        ft = ct.value.item if isinstance(ct.value, ListType) else ct.value
        if isinstance(ft, EnumType):
            enum_counts[ft.members] = enum_counts.get(ft.members, 0) + len(
                [k for k in ct.allowed_subject_kinds if k != "semantic.subject"]
            )
            enum_hint_name.setdefault(ft.members, _leaf_class_name(ct.predicate))
    enum_aliases: dict[tuple[str, ...], str] = {}
    enum_alias_lines: list[str] = []
    used_aliases = set(_RESERVED_STUB_NAMES)
    for kind, cls_name in class_names.items():
        used_aliases.add(cls_name)
        if kind in patch_kinds:
            used_aliases.add(f"{cls_name}Patch")
        if kind in row_kinds:
            used_aliases.add(f"{cls_name}Row")
    imports: set[str] = set()
    for members, count in sorted(enum_counts.items(), key=lambda item: item[0]):
        literal_text = ", ".join(json.dumps(m) for m in members)
        if count >= 2 or len(literal_text) >= 24:
            base = f"{enum_hint_name[members]}Enum"
            alias = base
            suffix = 2
            while alias in used_aliases:
                alias = f"{base}{suffix}"
                suffix += 1
            used_aliases.add(alias)
            enum_aliases[members] = alias
            imports.add("Literal")
            enum_alias_lines.append(f"{alias} = Literal[{literal_text}]")

    body_blocks: list[str] = []
    types_blocks: list[str] = []
    exported_typed_dicts: list[str] = []
    if enum_alias_lines:
        body_blocks.append("\n".join(enum_alias_lines))

    for kind in sorted(all_kinds, key=lambda k: class_names[k].encode("utf-8")):
        cls_name = class_names[kind]
        key_preds = set(kind_meta.get(kind, ()))
        cls_lines = [f"class {cls_name}(Subject):"]
        if _default_kind_for_class(cls_name) != kind:
            imports.add("ClassVar")
            cls_lines.append(f"    kind: ClassVar[str] = {json.dumps(kind)}")
        if kind_rules.get(kind) == "minted":
            cls_lines.append("    minted = True")

        patch_lines: list[str] = []
        row_key_lines: list[str] = []
        row_value_lines: list[str] = []
        taken: set[str] = set()
        key_field_names: list[str] = []
        cts = fields_by_kind.get(kind, [])
        # Emit required (non-default) fields before defaulted list[T] fields.
        rendered_rows: list[tuple[bool, str, str]] = []
        implicit_id_key = kind_meta.get(kind) == (f"{kind}.id",)
        implicit_id_wire_type = "str"
        for ct in cts:
            if implicit_id_key and ct.predicate == f"{kind}.id":
                implicit_id_wire_type = _render_wire_type_expr(
                    ct.value,
                    enum_aliases=enum_aliases,
                    imports=imports,
                )
                continue
            attr = _field_name_for_kind(kind, ct.predicate, taken)
            taken.add(attr)
            base_expr, field_kwargs = _render_type_expr(
                ct.value,
                class_names=class_names,
                enum_aliases=enum_aliases,
                imports=imports,
            )
            wire_expr = _render_wire_type_expr(
                ct.value,
                enum_aliases=enum_aliases,
                imports=imports,
            )
            if ct.predicate in key_preds:
                key_field_names.append(attr)
                field_kwargs.insert(0, "key=True")
            if ct.default_role is not None:
                field_kwargs.append(f"role={json.dumps(ct.default_role)}")
            implicit_permitted = (ct.default_role or "normative",)
            if tuple(ct.permitted_roles) != implicit_permitted:
                roles_tuple = ", ".join(json.dumps(r) for r in ct.permitted_roles)
                if len(ct.permitted_roles) == 1:
                    roles_tuple += ","
                field_kwargs.append(f"permitted_roles=({roles_tuple})")
            implicit_evidence = "captured" if set(ct.permitted_roles) == {"observation"} else "self"
            if ct.evidence_requirement != implicit_evidence:
                field_kwargs.append(f"evidence={json.dumps(ct.evidence_requirement)}")
            if ct.revision_evidence != "replace":
                field_kwargs.append(f"revision_evidence={json.dumps(ct.revision_evidence)}")
            shaped_contracts = sorted(
                {
                    public_name(item.target.name)
                    for rule in ct.evidence_admission_policy.rules
                    if rule.rule_id == "evidence"
                    for item in rule.capture_contracts
                },
                key=lambda item: item.encode("utf-8"),
            )
            if shaped_contracts:
                contracts_tuple = ", ".join(json.dumps(c) for c in shaped_contracts)
                if len(shaped_contracts) == 1:
                    contracts_tuple += ","
                field_kwargs.append(f"contracts=({contracts_tuple})")
            default_cf = ("nfc", "trim") if isinstance(ct.value, (StringType, EnumType)) else ()
            if tuple(ct.canonical_form) != default_cf:
                cf_tuple = ", ".join(json.dumps(c) for c in ct.canonical_form)
                if len(ct.canonical_form) == 1:
                    cf_tuple += ","
                field_kwargs.append(f"canonical_form=({cf_tuple})")
            if ct.referent_sensitivity != "identity":
                field_kwargs.append(f"referent_sensitivity={json.dumps(ct.referent_sensitivity)}")
            if ct.predicate != f"{kind}.{attr}":
                field_kwargs.append(f"predicate={json.dumps(ct.predicate)}")

            if ct.cardinality == "many":
                plain_expr = f"list[{base_expr}]"
                patch_expr = plain_expr
                row_value_lines.append(f"    {attr}: list[{wire_expr}]")
                default_suffix = " = []"
                has_default = True
            elif ct.predicate in key_preds:
                plain_expr = base_expr
                patch_expr = base_expr
                row_key_lines.append(f"    {attr}: {wire_expr}")
                default_suffix = ""
                has_default = False
            else:
                plain_expr = f"{base_expr} | None"
                patch_expr = f"{base_expr} | None"
                row_value_lines.append(f"    {attr}: {wire_expr}")
                default_suffix = " = None"
                has_default = True

            if field_kwargs:
                imports.add("Annotated")
                imports.add("Field")
                ann_expr = f"Annotated[{plain_expr}, Field({', '.join(field_kwargs)})]"
            else:
                ann_expr = plain_expr

            rendered_rows.append(
                (
                    has_default,
                    f"    {attr}: {ann_expr}{default_suffix}",
                    f"    {attr}: {patch_expr}",
                )
            )

        if len(key_field_names) > 1:
            ordered_keys = []
            pred_to_attr = {
                ct.predicate: _field_name_for_kind(kind, ct.predicate, set()) for ct in cts
            }
            for pred in kind_meta.get(kind, ()):
                if pred in pred_to_attr:
                    ordered_keys.append(pred_to_attr[pred])
            if ordered_keys:
                imports.add("ClassVar")
                cls_lines.append(f"    key: ClassVar[tuple[str, ...]] = {tuple(ordered_keys)!r}")

        for _has_default, cls_row, patch_row in sorted(rendered_rows, key=lambda r: r[0]):
            cls_lines.append(cls_row)
            patch_lines.append(patch_row)

        if len(cls_lines) == 1:
            cls_lines.append("    pass")

        body_blocks.append("\n".join(cls_lines))
        if patch_lines:
            patch_name = f"{cls_name}Patch"
            patch_block = f"class {patch_name}(TypedDict, total=False):\n" + "\n".join(patch_lines)
            if split_typed_dicts:
                types_blocks.append(patch_block)
                exported_typed_dicts.append(patch_name)
            else:
                imports.add("TypedDict")
                body_blocks[-1] += "\n\n" + patch_block
        if kind_rules.get(kind) != "minted" and row_value_lines:
            if implicit_id_key:
                row_key_lines = [f"    id: {implicit_id_wire_type}", *row_key_lines]
            elif not row_key_lines and not kind_meta.get(kind):
                row_key_lines = ["    id: str"]
            row_lines = [*row_key_lines, *row_value_lines]
            row_name = f"{cls_name}Row"
            row_block = f"class {row_name}(TypedDict):\n" + "\n".join(row_lines)
            if split_typed_dicts:
                types_blocks.append(row_block)
                exported_typed_dicts.append(row_name)
            else:
                imports.add("TypedDict")
                body_blocks[-1] += "\n\n" + row_block

    import_lines = ["from __future__ import annotations", ""]
    dt_names = sorted(name for name in ("date", "datetime") if name in imports)
    if dt_names:
        import_lines.append(f"from datetime import {', '.join(dt_names)}")
    schema_typing_candidates = (
        ("Annotated", "Any", "ClassVar", "Literal")
        if split_typed_dicts
        else ("Annotated", "Any", "ClassVar", "Literal", "Required", "TypedDict")
    )
    typing_names = sorted(name for name in schema_typing_candidates if name in imports)
    if typing_names:
        import_lines.append(f"from typing import {', '.join(typing_names)}")
    cx_names = sorted({"Subject", *(name for name in ("Field", "Ref") if name in imports)})
    if dt_names or typing_names:
        import_lines.append("")
    import_lines.append(f"from cruxible_client import {', '.join(cx_names)}")

    types_text: str | None = None
    if split_typed_dicts and types_blocks:
        t_imports: list[str] = ["from __future__ import annotations", ""]
        t_typing = sorted(
            {
                "TYPE_CHECKING",
                "TypedDict",
                *(name for name in ("Any", "Literal", "Required") if name in imports),
            }
        )
        t_imports.append(f"from typing import {', '.join(t_typing)}")
        schema_symbols = sorted(
            {*class_names.values(), *enum_aliases.values()},
            key=lambda s: s.encode("utf-8"),
        )
        type_checking_lines: list[str] = []
        if dt_names:
            type_checking_lines.append(f"    from datetime import {', '.join(dt_names)}")
        if "Ref" in imports:
            type_checking_lines.append("    from cruxible_client import Ref")
        if schema_symbols:
            type_checking_lines.append(f"    from schema import {', '.join(schema_symbols)}")
        if type_checking_lines:
            t_imports.extend(["", "if TYPE_CHECKING:", *type_checking_lines])
        all_list = ", ".join(json.dumps(name) for name in exported_typed_dicts)
        types_body = (
            "\n".join(t_imports)
            + "\n\n\n"
            + "\n\n\n".join(types_blocks)
            + f"\n\n\n__all__ = [{all_list}]\n"
        )
        types_text = (
            f"# {SCHEMA_HEADER_TAG}: companion TypedDicts (*Patch, *Row) for {SCHEMA_PATH}.\n"
            + types_body
        )

    body = "\n".join(import_lines)
    if body_blocks:
        body += "\n\n\n" + "\n\n\n".join(body_blocks)
    if types_text is not None:
        body += (
            "\n\n\ntry:\n"
            "    from schema_types import *  # noqa: F403\n"
            "except ImportError:\n"
            "    pass"
        )
    body += "\n"

    hasher = hashlib.sha256(body.encode("utf-8"))
    if types_text is not None:
        hasher.update(b"\0")
        hasher.update(types_text.encode("utf-8"))
    digest = "sha256:" + hasher.hexdigest()
    header = "\n".join(
        (
            f"# {SCHEMA_HEADER_TAG}: generated by `cruxible stub` "
            f"(floor keeps {SCHEMA_PATH} current).",
            f"{_DIGEST_PREFIX}{digest}",
            "# Plain typed Subject classes (*Patch/*Row TypedDicts in schema_types.py).",
            '"""Quickstart: `with Cruxible.connect() as cx:` / `with cx.tx(because="...") as tx:`.',
            "Verbs: `tx.put(rec, cite=...)`, `tx.update(Model, id, **fields)`, `tx.rebind(...)`,",
            '`tx.repin(all_stale=True)`, `tx.retire(Model, id, reason="superseded")`.',
            'Reads: `cx.get(Model, id)`, `cx.list(Model)`; `Ref(kind, id)`, `cite("path:1-5")`.',
            '"""',
        )
    )
    return RenderedSchemaStub(header + "\n" + body, types_text=types_text)


def schema_vocabulary_digest(rendered: str) -> str | None:
    """Return the vocabulary digest stamped in a rendered ``schema.py`` header."""
    for line in rendered.splitlines()[:4]:
        if line.startswith(_DIGEST_PREFIX):
            return line[len(_DIGEST_PREFIX) :].strip()
    return None


def _fetch_vocabulary(
    client: CruxibleClient,
    instance_id: str,
) -> tuple[list[dict[str, Any]], list[OrientSubjectKind]]:
    from cruxible_client.contracts import ORIENT_MAX_LIMIT

    head = client.head(instance_id).coordinate
    predicates: list[str] = []
    cursor: str | None = None
    while True:
        page = client.orient(
            instance_id,
            section="claim_types",
            limit=ORIENT_MAX_LIMIT,
            cursor=cursor,
            at=head,
            surface="sdk",
        )
        for row in page.claim_types or ():
            predicates.append(row.predicate)
        if not page.truncated or page.next_cursor is None:
            break
        cursor = page.next_cursor

    subject_kinds: list[OrientSubjectKind] = []
    cursor = None
    while True:
        page = client.orient(
            instance_id,
            section="subject_kinds",
            limit=ORIENT_MAX_LIMIT,
            cursor=cursor,
            at=head,
            surface="sdk",
        )
        for sk in page.subject_kinds or ():
            subject_kinds.append(sk)
        if not page.truncated or page.next_cursor is None:
            break
        cursor = page.next_cursor

    from cruxible_client.contracts.get_reads import GetRequest

    envelopes: list[dict[str, Any]] = []
    for predicate in sorted(set(predicates)):
        got = client.get(
            instance_id,
            request=GetRequest(
                ref=f"ClaimType:{predicate}",
                detail="proof",
                at=head.git_oid,
                surface="sdk",
            ),
        )
        proof = got.proof
        if isinstance(proof, Mapping) and isinstance(proof.get("envelope"), Mapping):
            envelopes.append(dict(proof["envelope"]))
    return envelopes, subject_kinds


def render_schema_stub_for(
    client: CruxibleClient,
    instance_id: str,
    *,
    workspace: str | Path | None = None,
) -> RenderedSchemaStub:
    """Render ``schema.py`` (and companion ``schema_types.py``) over an open client."""
    del workspace
    envelopes, subject_kinds = _fetch_vocabulary(client, instance_id)
    return render_schema_stub(envelopes, subject_kinds=subject_kinds)


def write_schema_stub(workspace: Path, rendered: str) -> bool:
    """Write ``rendered`` atomically to ``.cruxible/schema.py`` (and ``schema_types.py``)."""
    root = ensure_workspace_directory(Path(workspace).expanduser().resolve())
    changed = write_workspace_file(root, SCHEMA_PATH, rendered.encode("utf-8"))
    types_text = getattr(rendered, "types_text", None)
    if isinstance(types_text, str):
        changed = (
            write_workspace_file(root, SCHEMA_TYPES_PATH, types_text.encode("utf-8")) or changed
        )
    return changed


#: The module name the generated schema is imported as (``from schema import ...``).
SCHEMA_STUB_MODULE = "schema"
#: v4 writes runnable ``schema.py`` + companion ``schema_types.py`` (*Patch/*Row).
STUB_CACHE_FORMAT = "cruxible-schema-stub-cache-v4"

_SAFE_COMPONENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
#: Per-Claim counters the claim_types section carries; they move with every
#: Claim write and say nothing about the vocabulary.
_COUNTER_FIELDS = frozenset({"live_claims", "subjects_with_value", "evidence_counts"})

StubCacheStatus = Literal["reused", "revalidated", "rendered"]


@dataclass(frozen=True)
class CachedSchemaStub:
    """Where an instance's cached schema stub is, and what kept it current."""

    instance_id: str
    path: Path
    status: StubCacheStatus
    vocabulary_digest: str | None

    @property
    def directory(self) -> Path:
        """The directory to put on a type checker's path for ``from schema import ...``."""

        return self.path.parent


def user_cruxible_directory(environ: Mapping[str, str] | None = None) -> Path:
    """The per-user Cruxible directory: the CLI context file's own directory."""

    env = os.environ if environ is None else environ
    raw = env.get("CRUXIBLE_CLI_CONTEXT_PATH")
    context = Path(raw).expanduser() if raw else Path.home() / ".cruxible" / "client-context.json"
    return context.resolve().parent


def schema_stub_cache_directory(instance_id: str, environ: Mapping[str, str] | None = None) -> Path:
    """``<user dir>/stubs/<instance>``; an id unsafe as a path component is hashed."""

    component = (
        instance_id
        if _SAFE_COMPONENT.fullmatch(instance_id) and instance_id not in {".", ".."}
        else "sha256-" + hashlib.sha256(instance_id.encode("utf-8")).hexdigest()[:32]
    )
    return user_cruxible_directory(environ) / "stubs" / component


@cache
def schema_stub_renderer_key() -> str:
    """sha256 over the client version and this stub renderer's source bytes."""

    import sys

    from cruxible_client import __version__

    source = b""
    module = sys.modules.get(__name__)
    get_source = getattr(getattr(module, "__loader__", None), "get_source", None)
    try:
        text = get_source(__name__) if callable(get_source) else None
    except (ImportError, OSError):
        text = None
    if isinstance(text, str):
        source = text.encode("utf-8")
    hasher = hashlib.sha256(__version__.encode("utf-8") + b"\0")
    hasher.update(source)
    return "sha256:" + hasher.hexdigest()


def vocabulary_fingerprint(client: CruxibleClient, instance_id: str, *, at: Any) -> str:
    """sha256 over the live ClaimType and SubjectKind listing at ``at``, counters left out."""

    from cruxible_client.contracts import ORIENT_MAX_LIMIT

    listing: dict[str, list[Any]] = {"claim_types": [], "subject_kinds": []}
    sections: tuple[OrientSection, ...] = ("claim_types", "subject_kinds")
    for section in sections:
        cursor: str | None = None
        while True:
            page = client.orient(
                instance_id,
                section=section,
                limit=ORIENT_MAX_LIMIT,
                cursor=cursor,
                at=at,
                surface="sdk",
            )
            for row in getattr(page, section) or ():
                listing[section].append(row.model_dump(mode="json", exclude=_COUNTER_FIELDS))
            if not page.truncated or page.next_cursor is None:
                break
            cursor = page.next_cursor
    encoded = json.dumps(listing, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _read_cache_state(path: Path) -> dict[str, Any] | None:
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(loaded, dict) or loaded.get("format") != STUB_CACHE_FORMAT:
        return None
    return loaded


def _stub_digest(path: Path) -> str | None:
    try:
        with path.open(encoding="utf-8") as handle:
            head = "".join(handle.readline() for _ in range(4))
    except OSError:
        return None
    return schema_vocabulary_digest(head)


def _write_atomic(path: Path, text: str) -> None:
    with NamedTemporaryFile(
        "w", encoding="utf-8", dir=str(path.parent), delete=False, prefix=f".{path.name}.tmp."
    ) as handle:
        handle.write(text)
        staged = Path(handle.name)
    staged.replace(path)


def cached_schema_stub(
    client: CruxibleClient,
    instance_id: str,
    *,
    transport: str | None,
    environ: Mapping[str, str] | None = None,
    render: Callable[[CruxibleClient, str], str] | None = None,
    renderer_key: str | None = None,
) -> CachedSchemaStub:
    """The instance's cached schema stub, re-rendered only when its vocabulary moved."""

    renderer = schema_stub_renderer_key() if renderer_key is None else renderer_key

    directory = schema_stub_cache_directory(instance_id, environ)
    stub_path = directory / f"{SCHEMA_STUB_MODULE}.py"
    types_path = directory / f"{SCHEMA_STUB_MODULE}_types.py"
    state_path = directory / "state.json"
    head = client.head(instance_id)
    git_oid = head.coordinate.git_oid
    state = _read_cache_state(state_path)
    digest = _stub_digest(stub_path) if state is not None else None
    usable = (
        state is not None
        and state.get("instance") == instance_id
        and state.get("transport") == transport
        and state.get("renderer") == renderer
        and digest is not None
        and state.get("vocabulary_digest") == digest
    )
    if usable and state is not None and state.get("git_oid") == git_oid:
        return CachedSchemaStub(instance_id, stub_path, "reused", digest)
    fingerprint = vocabulary_fingerprint(client, instance_id, at=head.coordinate)
    status: StubCacheStatus
    if usable and state is not None and state.get("fingerprint") == fingerprint:
        status = "revalidated"
    else:
        rendered = (
            render(client, instance_id)
            if render is not None
            else render_schema_stub_for(client, instance_id, workspace=Path.cwd())
        )
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        _write_atomic(stub_path, rendered)
        types_text = getattr(rendered, "types_text", None)
        if isinstance(types_text, str):
            _write_atomic(types_path, types_text)
        elif types_path.exists():
            types_path.unlink()
        digest = schema_vocabulary_digest(rendered)
        status = "rendered"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    _write_atomic(
        state_path,
        json.dumps(
            {
                "format": STUB_CACHE_FORMAT,
                "instance": instance_id,
                "renderer": renderer,
                "transport": transport,
                "git_oid": git_oid,
                "fingerprint": fingerprint,
                "vocabulary_digest": digest,
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
    )
    return CachedSchemaStub(instance_id, stub_path, status, digest)


__all__ = [
    "SCHEMA_HEADER_TAG",
    "SCHEMA_STUB_MODULE",
    "STUB_CACHE_FORMAT",
    "CachedSchemaStub",
    "RenderedSchemaStub",
    "StubCacheStatus",
    "cached_schema_stub",
    "render_schema_stub",
    "render_schema_stub_for",
    "schema_stub_cache_directory",
    "schema_stub_renderer_key",
    "schema_vocabulary_digest",
    "user_cruxible_directory",
    "vocabulary_fingerprint",
    "write_schema_stub",
]
