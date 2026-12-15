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
from cruxible_client.contracts.claim_type_inputs import (
    ClaimTypeEvidenceRulesRequired,
    default_evidence_policy,
    default_resolution_policy,
    format_human_iso_duration,
    identity_evidence_policy,
)
from cruxible_client.contracts.claim_type_structure import active_claim_roles
from cruxible_client.contracts.claim_types import ClaimPrecedence, ClaimType
from cruxible_client.contracts.errors import FormatError
from cruxible_client.contracts.policies import (
    ClaimEvidenceAdmissionPolicy,
    ClaimResolutionPolicy,
)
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
        "ClaimPolicy",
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
    include_list_value: bool = True,
) -> tuple[str, str, list[str]]:
    """Return ``(subject_type_expr, patch_type_expr, field_kwargs)`` for one ``FieldType``."""
    kwargs: list[str] = []
    if isinstance(field_type, StringType):
        if field_type.min_len is not None:
            kwargs.append(f"min_len={field_type.min_len}")
        if field_type.max_len is not None:
            kwargs.append(f"max_len={field_type.max_len}")
        if field_type.pattern is not None:
            kwargs.append(f"pattern={json.dumps(field_type.pattern)}")
        return "str", "str", kwargs
    if isinstance(field_type, BoolType):
        return "bool", "bool", kwargs
    if isinstance(field_type, IntType):
        if field_type.min is not None:
            kwargs.append(f"min={field_type.min}")
        if field_type.max is not None:
            kwargs.append(f"max={field_type.max}")
        return "int", "int", kwargs
    if isinstance(field_type, NumberType):
        if field_type.min is not None:
            kwargs.append(f"min={field_type.min!r}")
        if field_type.max is not None:
            kwargs.append(f"max={field_type.max!r}")
        return "float", "float", kwargs
    if isinstance(field_type, DateTimeType):
        imports.add("datetime")
        return "datetime", "datetime", kwargs
    if isinstance(field_type, DateType):
        imports.add("date")
        return "date", "date", kwargs
    if isinstance(field_type, EnumType):
        if field_type.ordered:
            kwargs.append("ordered=True")
        alias = enum_aliases.get(field_type.members)
        if alias is not None:
            return alias, alias, kwargs
        imports.add("Literal")
        members = ", ".join(json.dumps(member) for member in field_type.members)
        expr = f"Literal[{members}]"
        return expr, expr, kwargs
    if isinstance(field_type, SubjectType):
        imports.add("Ref")
        targets = " | ".join(
            class_names[target]
            for target in sorted(field_type.subject_kinds)
            if target in class_names
        )
        expr = f"Ref[{targets}]" if targets else "Ref[Subject]"
        return expr, expr, kwargs
    if isinstance(field_type, ListType):
        inner_subject_expr, inner_patch_expr, inner_kwargs = _render_type_expr(
            field_type.item,
            class_names=class_names,
            enum_aliases=enum_aliases,
            imports=imports,
            include_list_value=False,
        )
        if inner_kwargs:
            imports.add("Annotated")
            imports.add("Field")
            inner_field = f"Field({', '.join(inner_kwargs)})"
            inner_subject_expr = f"Annotated[{inner_subject_expr}, {inner_field}]"
        if include_list_value:
            kwargs.append("list_value=True")
        kwargs.append(f"max_items={field_type.max_items}")
        return f"list[{inner_subject_expr}]", f"list[{inner_patch_expr}]", kwargs
    imports.add("Any")
    return "Any", "Any", kwargs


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


def _py_literal(value: object) -> str:
    """Format a canonical JSON-like Python value deterministically with double-quoted strings."""
    if value is None or isinstance(value, bool | int):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, tuple):
        if not value:
            return "()"
        if len(value) == 1:
            return f"({_py_literal(value[0])},)"
        return "(" + ", ".join(_py_literal(item) for item in value) + ")"
    if isinstance(value, list):
        return "[" + ", ".join(_py_literal(item) for item in value) + "]"
    if isinstance(value, Mapping):
        parts = [f"{json.dumps(str(k))}: {_py_literal(v)}" for k, v in value.items()]
        return "{" + ", ".join(parts) + "}"
    return repr(value)


def _strip_wire_tags(value: object) -> object:
    """Drop redundant wire ``tag`` fields and map reserved contract names to public spelling."""
    if isinstance(value, Mapping):
        kind, name = value.get("kind"), value.get("name")
        if kind in ("CaptureContract", "Contract") and isinstance(name, str):
            return {**value, "name": public_name(f"{kind}:{name}").partition(":")[2]}
        return {k: _strip_wire_tags(v) for k, v in value.items() if k != "tag"}
    if isinstance(value, list):
        return [_strip_wire_tags(item) for item in value]
    return value


def _render_policy_kwargs(ct: ClaimType) -> tuple[list[str], bool]:
    """Return ``(kwargs_list, needs_claim_policy)`` for one accepted ClaimType.

    When a ClaimType uses only basic ``Field(...)`` metadata (roles, evidence,
    contracts, canonical_form, referent_sensitivity), ``needs_claim_policy`` is
    False so default and simple schemas stay maximally compact. When any richer
    ClaimPolicy setting differs from canonical defaults (freshness, resolution
    policy, precedence, admission policy, attestation consequence policy,
    unsure_hold_for, completeness, inverse, or custom evidence admission rules),
    all policy settings are rendered together inside ``ClaimPolicy(...)`` so
    re-importing the stub round-trips cleanly through ``tx.schema(...)``.
    """
    basic_role = (
        ct.default_role
        if ct.default_role is not None and ct.default_role != "environment_binding"
        else None
    )
    has_retired_permitted = "environment_binding" in ct.permitted_roles
    implicit_permitted = (ct.default_role or "normative",)
    nondefault_permitted = (
        tuple(ct.permitted_roles)
        if not has_retired_permitted and tuple(ct.permitted_roles) != implicit_permitted
        else None
    )
    implicit_evidence = "captured" if set(ct.permitted_roles) == {"observation"} else "self"
    nondefault_evidence = (
        ct.evidence_requirement if ct.evidence_requirement != implicit_evidence else None
    )
    nondefault_rev_evidence = ct.revision_evidence if ct.revision_evidence != "replace" else None
    shaped_contracts = tuple(
        sorted(
            {
                public_name(item.target.name)
                for rule in ct.evidence_admission_policy.rules
                if rule.rule_id == "evidence"
                for item in rule.capture_contracts
            },
            key=lambda item: item.encode("utf-8"),
        )
    )
    default_cf = ("nfc", "trim") if isinstance(ct.value, (StringType, EnumType)) else ()
    nondefault_cf = tuple(ct.canonical_form) if tuple(ct.canonical_form) != default_cf else None
    nondefault_sens = ct.referent_sensitivity if ct.referent_sensitivity != "identity" else None

    # Check whether evidence_admission_policy matches default_evidence_policy(...)
    custom_evidence_policy: dict[str, Any] | None = None
    has_retired_ev_rule = any(
        "environment_binding" in rule.claim_roles for rule in ct.evidence_admission_policy.rules
    )
    if not has_retired_ev_rule:
        active_roles = active_claim_roles(ct.permitted_roles)
        matches_default = False
        # Field / ClaimPolicy forbids combining evidence_requirement="none" with contracts=;
        # fall back to explicit evidence_admission_policy whenever a "none" type has shaped rules.
        if not (ct.evidence_requirement == "none" and shaped_contracts):
            try:
                default_raw = default_evidence_policy(
                    active_roles, ct.evidence_requirement, shaped_contracts
                )
                expected_ev = ClaimEvidenceAdmissionPolicy.model_validate(
                    identity_evidence_policy(default_raw, identities={})
                )
                matches_default = expected_ev == ct.evidence_admission_policy
            except (ClaimTypeEvidenceRulesRequired, FormatError, ValueError):
                matches_default = False
        if not matches_default:
            rules_out: list[dict[str, Any]] = []
            for rule in ct.evidence_admission_policy.rules:
                rule_dict: dict[str, Any] = {
                    "rule_id": rule.rule_id,
                    "claim_roles": list(rule.claim_roles),
                    "admission": rule.admission,
                    "subject_binding": rule.subject_binding,
                }
                if rule.capture_contracts:
                    contracts_out: list[Any] = []
                    for cc in rule.capture_contracts:
                        pub = public_name(cc.target.name)
                        if cc.logical_sources:
                            contracts_out.append(
                                {"contract": pub, "logical_sources": list(cc.logical_sources)}
                            )
                        else:
                            contracts_out.append(pub)
                    rule_dict["capture_contracts"] = contracts_out
                if rule.capture_contract_families:
                    rule_dict["capture_contract_families"] = list(rule.capture_contract_families)
                if rule.attestation_requirement != "none":
                    rule_dict["attestation_requirement"] = rule.attestation_requirement
                rules_out.append(rule_dict)
            custom_evidence_policy = {"rules": rules_out}

    # Check richer ClaimPolicy settings
    policy_only: list[str] = []
    if ct.evidence_freshness is not None:
        stale = format_human_iso_duration(ct.evidence_freshness.stale_after.microseconds)
        policy_only.append(f"evidence_stale_after={json.dumps(stale)}")
    if ct.unsure_hold_for is not None:
        hold = format_human_iso_duration(ct.unsure_hold_for.microseconds)
        policy_only.append(f"unsure_hold_for={json.dumps(hold)}")

    default_res = ClaimResolutionPolicy.model_validate(default_resolution_policy(ct.cardinality))
    res = ct.resolution_policy
    if res.conflict_result != default_res.conflict_result:
        policy_only.append(f"conflict_result={json.dumps(res.conflict_result)}")
    if res.eligible_verdicts != default_res.eligible_verdicts:
        policy_only.append(f"eligible_verdicts={_py_literal(res.eligible_verdicts)}")
    if res.required_basis_kinds != default_res.required_basis_kinds:
        policy_only.append(f"required_basis_kinds={_py_literal(res.required_basis_kinds)}")
    if res.require_current != default_res.require_current:
        policy_only.append(f"require_current={_py_literal(res.require_current)}")
    if res.selector != default_res.selector:
        policy_only.append(f"selector={json.dumps(res.selector)}")

    default_prec = ClaimPrecedence()
    has_retired_prec = (
        "environment_binding" in ct.precedence.roles
        or "environment_binding" in ct.precedence.revisable_by_procedures
    )
    if not has_retired_prec and ct.precedence != default_prec:
        prec_dict: dict[str, Any] = {}
        if ct.precedence.roles != default_prec.roles:
            prec_dict["roles"] = list(ct.precedence.roles)
        if ct.precedence.revisable_by_procedures != default_prec.revisable_by_procedures:
            prec_dict["revisable_by_procedures"] = list(ct.precedence.revisable_by_procedures)
        if prec_dict:
            policy_only.append(f"precedence={_py_literal(prec_dict)}")

    if ct.admission_policy.corroboration_requirements:
        corrobs = tuple(
            _strip_wire_tags(req.model_dump(mode="json"))
            for req in ct.admission_policy.corroboration_requirements
        )
        policy_only.append(f"corroboration_requirements={_py_literal(corrobs)}")
    if ct.admission_policy.freeze_requirements:
        freezes = tuple(
            _strip_wire_tags(req.model_dump(mode="json"))
            for req in ct.admission_policy.freeze_requirements
        )
        policy_only.append(f"freeze_requirements={_py_literal(freezes)}")

    if ct.attestation_consequence_policy is not None:
        acp_dict = _strip_wire_tags(ct.attestation_consequence_policy.model_dump(mode="json"))
        policy_only.append(f"attestation_consequence_policy={_py_literal(acp_dict)}")

    if ct.requires_complete_input:
        policy_only.append(f"requires_complete_input={_py_literal(ct.requires_complete_input)}")
    if ct.incomplete_fallback is not None:
        policy_only.append(f"incomplete_fallback={_py_literal(ct.incomplete_fallback)}")

    if ct.inverse is not None:
        inv_dict: dict[str, Any] = {
            "key": ct.inverse.key.model_dump(mode="json"),
            "evidence_rules": list(ct.inverse.evidence_rules),
        }
        if ct.inverse.stale_after is not None:
            inv_dict["stale_after"] = format_human_iso_duration(ct.inverse.stale_after.microseconds)
        if ct.inverse.description is not None:
            inv_dict["description"] = ct.inverse.description
        policy_only.append(f"inverse={_py_literal(inv_dict)}")

    if custom_evidence_policy is not None:
        policy_only.append(f"evidence_admission_policy={_py_literal(custom_evidence_policy)}")

    if not policy_only:
        flat: list[str] = []
        if basic_role is not None:
            flat.append(f"role={json.dumps(basic_role)}")
        if nondefault_permitted is not None:
            flat.append(f"permitted_roles={_py_literal(nondefault_permitted)}")
        if nondefault_evidence is not None:
            flat.append(f"evidence={json.dumps(nondefault_evidence)}")
        if nondefault_rev_evidence is not None:
            flat.append(f"revision_evidence={json.dumps(nondefault_rev_evidence)}")
        if shaped_contracts:
            flat.append(f"contracts={_py_literal(shaped_contracts)}")
        if nondefault_cf is not None:
            flat.append(f"canonical_form={_py_literal(nondefault_cf)}")
        if nondefault_sens is not None:
            flat.append(f"referent_sensitivity={json.dumps(nondefault_sens)}")
        return flat, False

    cp_kwargs: list[str] = []
    if basic_role is not None:
        cp_kwargs.append(f"default_role={json.dumps(basic_role)}")
    if nondefault_permitted is not None:
        cp_kwargs.append(f"permitted_roles={_py_literal(nondefault_permitted)}")
    if nondefault_evidence is not None:
        cp_kwargs.append(f"evidence_requirement={json.dumps(nondefault_evidence)}")
    if nondefault_rev_evidence is not None:
        cp_kwargs.append(f"revision_evidence={json.dumps(nondefault_rev_evidence)}")
    if shaped_contracts and custom_evidence_policy is None:
        cp_kwargs.append(f"contracts={_py_literal(shaped_contracts)}")
    cp_kwargs.extend(policy_only)
    if nondefault_cf is not None:
        cp_kwargs.append(f"canonical_form={_py_literal(nondefault_cf)}")
    if nondefault_sens is not None:
        cp_kwargs.append(f"referent_sensitivity={json.dumps(nondefault_sens)}")
    return [f"policy=ClaimPolicy({', '.join(cp_kwargs)})"], True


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
    module_name: str = "schema",
    package_relative: bool = False,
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
        ft = ct.value
        while isinstance(ft, ListType):
            ft = ft.item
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
            base_expr, patch_base_expr, field_kwargs = _render_type_expr(
                ct.value,
                class_names=class_names,
                enum_aliases=enum_aliases,
                imports=imports,
                include_list_value=ct.cardinality != "many",
            )
            wire_expr = _render_wire_type_expr(
                ct.value,
                enum_aliases=enum_aliases,
                imports=imports,
            )
            if ct.predicate in key_preds:
                key_field_names.append(attr)
                field_kwargs.insert(0, "key=True")
            policy_kwargs, uses_claim_policy = _render_policy_kwargs(ct)
            if uses_claim_policy:
                imports.add("ClaimPolicy")
            field_kwargs.extend(policy_kwargs)
            if ct.predicate != f"{kind}.{attr}":
                field_kwargs.append(f"predicate={json.dumps(ct.predicate)}")

            if ct.cardinality == "many":
                plain_expr = f"list[{base_expr}]"
                patch_expr = f"list[{patch_base_expr}]"
                row_value_lines.append(f"    {attr}: list[{wire_expr}]")
                default_suffix = " = []"
                has_default = True
            elif ct.predicate in key_preds:
                plain_expr = base_expr
                patch_expr = patch_base_expr
                row_key_lines.append(f"    {attr}: {wire_expr}")
                default_suffix = ""
                has_default = False
            else:
                plain_expr = f"{base_expr} | None"
                patch_expr = f"{patch_base_expr} | None"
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
            bound_patch_lines = [f"    __cruxible_subject__: {cls_name}", *patch_lines]
            patch_block = f"class {patch_name}(TypedDict, total=False):\n" + "\n".join(
                bound_patch_lines
            )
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
    cx_names = sorted(
        {"Subject", *(name for name in ("ClaimPolicy", "Field", "Ref") if name in imports)}
    )
    if dt_names or typing_names:
        import_lines.append("")
    import_lines.append(f"from cruxible_client import {', '.join(cx_names)}")

    companion_module = f"{module_name}_types"
    import_prefix = "." if package_relative else ""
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
            type_checking_lines.append(
                f"    from {import_prefix}{module_name} import {', '.join(schema_symbols)}"
            )
        if type_checking_lines:
            t_imports.extend(["", "if TYPE_CHECKING:", *type_checking_lines])
        all_list = ", ".join(json.dumps(name) for name in exported_typed_dicts)
        types_body = (
            "\n".join(t_imports)
            + "\n\n\n"
            + "\n\n\n".join(types_blocks)
            + f"\n\n\n__all__ = [{all_list}]\n"
        )
        source_label = SCHEMA_PATH if module_name == "schema" else f"{module_name}.py"
        types_text = (
            f"# {SCHEMA_HEADER_TAG}: companion TypedDicts (*Patch, *Row) for {source_label}.\n"
            + types_body
        )

    body = "\n".join(import_lines)
    if body_blocks:
        body += "\n\n\n" + "\n\n\n".join(body_blocks)
    if types_text is not None:
        body += (
            "\n\n\ntry:\n"
            f"    from {import_prefix}{companion_module} import *  # noqa: F403\n"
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
            f"(*Patch/*Row in {companion_module}.py).",
            f"{_DIGEST_PREFIX}{digest}",
            '"""Quickstart: `with Cruxible.connect() as cx:` / `with cx.tx(because="...") as tx:`.',
            "Verbs: `tx.put(rec, cite=...)`, `tx.update(Ref(Model, id), **fields)`, "
            "`tx.rebind(...)`,",
            '`tx.repin(all_stale=True)`, `tx.retire(Model, id, reason="superseded")`.',
            'Reads: `cx.get(Model, id)`, `cx.list(Model)`; `Ref(Model, id)`, `cite("path:1-5")`.',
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
    *,
    at: AcceptedCoordinate | None = None,
) -> tuple[list[dict[str, Any]], list[OrientSubjectKind]]:
    from cruxible_client.contracts import ORIENT_MAX_LIMIT

    head = at if at is not None else client.head(instance_id).coordinate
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
                at=head,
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
    at: AcceptedCoordinate | None = None,
) -> RenderedSchemaStub:
    """Render ``schema.py`` (and companion ``schema_types.py``) over an open client."""
    del workspace
    envelopes, subject_kinds = _fetch_vocabulary(client, instance_id, at=at)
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


def _rewrite_stub_module_names(
    rendered: str,
    types_text: str,
    *,
    module_stem: str,
    companion_stem: str,
    target_name: str,
    package_relative: bool = False,
) -> tuple[str, str]:
    """Adapt default ``schema``/``schema_types`` stub imports to a target filename and layout."""
    prefix = "." if package_relative else ""
    new_main = (
        rendered.replace(
            "    from .schema_types import *  # noqa: F403",
            f"    from {prefix}{companion_stem} import *  # noqa: F403",
        )
        .replace(
            "    from schema_types import *  # noqa: F403",
            f"    from {prefix}{companion_stem} import *  # noqa: F403",
        )
        .replace(
            "(*Patch/*Row in schema_types.py).",
            f"(*Patch/*Row in {companion_stem}.py).",
        )
    )
    new_types = (
        types_text.replace("    from .schema import ", f"    from {prefix}{module_stem} import ")
        .replace("    from schema import ", f"    from {prefix}{module_stem} import ")
        .replace(f"for {SCHEMA_PATH}.", f"for {target_name}.")
    )
    marker = "from __future__ import annotations"
    idx = new_main.find(marker)
    if idx != -1:
        header_part = new_main[:idx]
        body_part = new_main[idx:]
        hasher = hashlib.sha256(body_part.encode("utf-8"))
        hasher.update(b"\0")
        hasher.update(new_types.encode("utf-8"))
        new_digest = "sha256:" + hasher.hexdigest()
        rebuilt_lines = [
            f"{_DIGEST_PREFIX}{new_digest}" if line.startswith(_DIGEST_PREFIX) else line
            for line in header_part.splitlines()
        ]
        new_main = "\n".join(rebuilt_lines) + "\n" + body_part
    return new_main, new_types


def write_schema_stub_to(target: Path, rendered: str) -> tuple[Path, Path | None]:
    """Write ``rendered`` to ``target`` and its companion ``*_types.py`` beside it.

    Matches :func:`write_schema_stub` so ``cruxible stub --out <path>`` writes
    both the ``Subject`` classes and companion ``*Patch`` / ``*Row`` TypedDicts
    with matching static-check-clean imports (package-relative when ``target``
    lives inside a package containing ``__init__.py``, and sibling absolute
    imports for standalone directories, never self-importing on ``schema_types.py``).
    """
    resolved = Path(target).expanduser()
    if resolved.parent != Path("."):
        resolved.parent.mkdir(parents=True, exist_ok=True)
    types_text = getattr(rendered, "types_text", None)
    if not isinstance(types_text, str):
        _write_atomic(resolved, rendered)
        return resolved, None
    module_stem = resolved.stem
    if not module_stem.isidentifier() or keyword.iskeyword(module_stem):
        raise ValueError(
            f"cannot write companion TypedDicts module for non-identifier filename "
            f"{resolved.name!r}; use a valid Python module name such as 'schema.py' or 'models.py'"
        )
    companion_stem = f"{module_stem}_types"
    companion = resolved.parent / f"{companion_stem}.py"
    is_package = (resolved.parent / "__init__.py").is_file()
    main_text = str(rendered)
    comp_text = types_text
    if module_stem != "schema" or is_package:
        main_text, comp_text = _rewrite_stub_module_names(
            main_text,
            comp_text,
            module_stem=module_stem,
            companion_stem=companion_stem,
            target_name=resolved.name,
            package_relative=is_package,
        )
    _write_atomic(resolved, main_text)
    _write_atomic(companion, comp_text)
    return resolved, companion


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
    types_ok = True
    if state is not None and digest is not None:
        recorded_has_types = state.get("has_types")
        recorded_types_digest = state.get("types_digest")
        if recorded_has_types is True:
            if not types_path.is_file() or not isinstance(recorded_types_digest, str):
                types_ok = False
            else:
                try:
                    actual_types_digest = (
                        "sha256:" + hashlib.sha256(types_path.read_bytes()).hexdigest()
                    )
                except OSError:
                    types_ok = False
                else:
                    types_ok = actual_types_digest == recorded_types_digest
        elif recorded_has_types is None and stub_path.is_file():
            # Legacy state.json without has_types/types_digest: if schema.py references
            # schema_types, require one fresh render so types_digest is recorded and verified.
            try:
                stub_text = stub_path.read_text(encoding="utf-8")
            except OSError:
                types_ok = False
            else:
                if f"{SCHEMA_STUB_MODULE}_types" in stub_text:
                    types_ok = False
    usable = (
        state is not None
        and state.get("instance") == instance_id
        and state.get("transport") == transport
        and state.get("renderer") == renderer
        and digest is not None
        and state.get("vocabulary_digest") == digest
        and types_ok
    )
    if usable and state is not None and state.get("git_oid") == git_oid:
        return CachedSchemaStub(instance_id, stub_path, "reused", digest)
    fingerprint = vocabulary_fingerprint(client, instance_id, at=head.coordinate)
    status: StubCacheStatus
    has_types: bool
    types_digest: str | None
    if usable and state is not None and state.get("fingerprint") == fingerprint:
        status = "revalidated"
        has_types = bool(state.get("has_types")) if "has_types" in state else False
        raw_td = state.get("types_digest")
        types_digest = raw_td if has_types and isinstance(raw_td, str) else None
    else:
        rendered = (
            render(client, instance_id)
            if render is not None
            else render_schema_stub_for(
                client, instance_id, workspace=Path.cwd(), at=head.coordinate
            )
        )
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        _write_atomic(stub_path, rendered)
        types_text = getattr(rendered, "types_text", None)
        if isinstance(types_text, str):
            _write_atomic(types_path, types_text)
            has_types = True
            types_digest = "sha256:" + hashlib.sha256(types_text.encode("utf-8")).hexdigest()
        else:
            if types_path.exists():
                types_path.unlink()
            has_types = False
            types_digest = None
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
                "has_types": has_types,
                "types_digest": types_digest,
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
    "write_schema_stub_to",
]
