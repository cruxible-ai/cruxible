"""W3C-1 pipeline code staging, safe ``code=`` inference, schema drift checks, and grant preview.

Owns:
- Active-``Tx`` staged definition overlay (``ContextVar``) so ``Subject.emit(cx)`` and
  ``tx.stage(pipe)`` resolve targets/inputs against accepted base + staged ``tx.schema(...)``.
- Client-free ``Emit(...)`` and ``Read(...)`` pipeline declaration helpers.
- Strict model-vs-effective-schema drift checking (keys, minted rule, types, enums,
  cardinality, roles, evidence policy).
- Safe ``code=`` resolution and default inference from ``fn=`` (single-file stdlib +
  ``TYPE_CHECKING`` AST gate, post-``pipe.test()`` edit detection, mutual exclusion with
  ``provider=`` / ``bindings=``, and ``.whl`` staging with lock/dependency wheels).
- Non-mutating Line grant preview (effective mandate, authority, scope, targets, expiry,
  attribution, overlapping accepted mandates, and grant deltas).
"""

from __future__ import annotations

import ast
import base64
import builtins
import enum
import hashlib
import inspect
import json
import re
import struct
import sys
import types
import zipfile
from collections.abc import Callable, Mapping, Sequence
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypedDict, is_typeddict

from cruxible_client.contracts._cas_python_ast import (
    ALLOWED_CAS_PYTHON_ROOT_MODULES,
    CAS_PYTHON_MAX_BYTES,
    CAS_WHEEL_MAX_BYTES,
    inspect_cas_python_dependencies,
    inspect_cas_python_top_level_functions,
    wheel_staging_repair_hint,
)
from cruxible_client.contracts._provider_shared import (
    PipelineCasBindingMeta,
    PipelineCasStepBindingMeta,
    ProviderCasWheelDependencyPin,
)
from cruxible_client.contracts.authoring.inputs import ProviderCodeInput
from cruxible_client.contracts.claim_types import ClaimType
from cruxible_client.contracts.orient import OrientSubjectKind
from cruxible_client.contracts.shapes import (
    DecimalType,
    EnumType,
    FieldType,
    IntType,
    ListType,
    NumberType,
    StringType,
    SubjectType,
    parse_type,
    render_type,
)
from cruxible_client.contracts.temporal import (
    parse_validity_span,
    resolve_mandate_validity_window,
)

if TYPE_CHECKING:
    from cruxible_client.authoring.pipeline import (
        FilePipelineInput,
        Pipeline,
        SourcePipelineInput,
        StatePipelineInput,
    )
    from cruxible_client.authoring.schema import Ref, Subject, _KindSelector, _PredicateSelector
    from cruxible_client.authoring.sdk import Cruxible
    from cruxible_client.contracts.write import WriteDefinitionInput

# -- active-Tx staged schema overlay ---------------------------------------------------------

_ACTIVE_TX_DEFS_PROVIDER: ContextVar[Callable[[], tuple[WriteDefinitionInput, ...]] | None] = (
    ContextVar("_CRUXIBLE_ACTIVE_TX_DEFS_PROVIDER", default=None)
)


def push_active_tx_definitions(
    provider: Callable[[], tuple[WriteDefinitionInput, ...]],
) -> Token[Callable[[], tuple[WriteDefinitionInput, ...]] | None]:
    """Bind the active ``Tx``'s staged definitions for nested ``Subject.emit`` / ``tx.stage``."""
    return _ACTIVE_TX_DEFS_PROVIDER.set(provider)


def reset_active_tx_definitions(
    token: Token[Callable[[], tuple[WriteDefinitionInput, ...]] | None],
) -> None:
    """Restore the previous active-``Tx`` definition provider on transaction exit."""
    _ACTIVE_TX_DEFS_PROVIDER.reset(token)


def current_tx_pending_definitions() -> tuple[WriteDefinitionInput, ...]:
    """Return the active ``Tx``'s currently staged definitions, or ``()`` outside a tx."""
    provider = _ACTIVE_TX_DEFS_PROVIDER.get()
    return () if provider is None else tuple(provider())


# -- client-free Emit(...) and Read(...) helpers ---------------------------------------------


@dataclass(frozen=True)
class DeriveSpec:
    """One pure Python reducer step inside a composable ``Pipeline(..., steps={...})``."""

    fn: Callable[..., Any]
    inputs: tuple[tuple[str, str], ...] | None = None
    description: str | None = None


def Derive(  # noqa: N802
    fn: Callable[..., Any],
    *,
    inputs: Sequence[str] | Mapping[str, str] | None = None,
    description: str | None = None,
) -> DeriveSpec:
    """Declare one composable pure Python reducer step for ``Pipeline(..., steps={...})``.

    ``inputs`` accepts either a sequence of matching names (``["feed", "parse"]`` ->
    ``{"feed": "feed", "parse": "parse"}``) or a ``{param_name: upstream_name}`` mapping
    referencing declared pipeline inputs or earlier ``Derive`` steps. When ``inputs`` is
    omitted, parameter names of ``fn`` bind directly to matching declared inputs or steps.

    Next: pass ``steps={"step_name": Derive(fn, inputs=...)}`` to ``Pipeline(...)``
    with explicit ``output=Emit(...)`` or ``outputs={...}``.
    """
    from cruxible_client.authoring.pipeline import PipelineError

    if not callable(fn):
        raise PipelineError(f"Derive() expects a callable function, got {type(fn).__name__}")
    normalized_inputs: tuple[tuple[str, str], ...] | None
    if inputs is None:
        normalized_inputs = None
    elif isinstance(inputs, Mapping):
        pairs: list[tuple[str, str]] = []
        for param_name, upstream_name in inputs.items():
            if not isinstance(param_name, str) or not isinstance(upstream_name, str):
                raise PipelineError("Derive(inputs={...}) keys and values must be strings.")
            pairs.append((param_name, upstream_name))
        normalized_inputs = tuple(pairs)
    elif isinstance(inputs, (str, bytes, bytearray)):
        raise PipelineError(
            "Derive(inputs=...) expects a sequence of input/step names or a {param: upstream} "
            f"mapping, got {type(inputs).__name__}"
        )
    else:
        pairs = []
        seen_names: set[str] = set()
        for name in inputs:
            if not isinstance(name, str):
                raise PipelineError(
                    f"Derive(inputs=[...]) entries must be strings, got {type(name).__name__}"
                )
            if name in seen_names:
                raise PipelineError(f"Derive(inputs=[...]) lists duplicate name {name!r}.")
            seen_names.add(name)
            pairs.append((name, name))
        normalized_inputs = tuple(pairs)
    return DeriveSpec(fn=fn, inputs=normalized_inputs, description=description)


@dataclass(frozen=True)
class EmitSpec:
    """Client-free pipeline target specification resolved against accepted + staged schema."""

    model_or_kind: type[Subject] | str
    fields: Sequence[str] | Mapping[str, str] | None = None
    create: Literal["never", "if_absent"] = "if_absent"
    role: Any = None
    replaces: Sequence[Any] | None = None
    key: Mapping[str, str] | None = None
    records: str | None = None
    from_step: str | None = None


def Emit(  # noqa: N802
    model_or_kind: type[Subject] | str,
    *,
    fields: Sequence[str] | Mapping[str, str] | None = None,
    create: Literal["never", "if_absent"] = "if_absent",
    role: Any = None,
    replaces: Sequence[Any] | None = None,
    key: Mapping[str, str] | None = None,
    records: str | None = None,
    from_step: str | None = None,
) -> EmitSpec:
    """Declare an explicit pipeline target without requiring a daemon connection.

    Resolved atomically against accepted base + staged ``tx.schema(...)`` at
    ``tx.stage(pipe, ...)`` or ``pipe.plan(cx, ...)``. Pass ``from_step=`` when a
    multi-step ``steps=`` pipeline has more than one terminal step.

    Next: pass ``output=Emit(...)`` or ``outputs={...}`` to ``Pipeline(...)``.
    """
    return EmitSpec(
        model_or_kind=model_or_kind,
        fields=fields,
        create=create,
        role=role,
        replaces=replaces,
        key=key,
        records=records,
        from_step=from_step,
    )


def _model_scope(scope: Sequence[Any]) -> tuple[Any, ...]:
    """Normalize explicit authoring mappings before Mandate contract validation."""
    from cruxible_client.authoring.schema import Ref, _predicate_name, _ref_predicate

    if isinstance(scope, (str, bytes)):
        raise TypeError(f"scope must be a sequence of scope entries, got {type(scope).__name__}")
    items = []
    for item in scope:
        if isinstance(item, Mapping) and isinstance(selector := item.get("claim_type"), tuple):
            predicate = (
                _ref_predicate(*selector)
                if len(selector) == 2 and isinstance(selector[0], Ref)
                else _predicate_name(selector)
            )
            item = {**item, "claim_type": predicate}
        items.append(item)
    return tuple(items)


class _ReadFactory:
    """Client-free input declaration helpers: ``Read(Model)``, ``Read.file(...)``, etc."""

    def __call__(
        self,
        model_or_claim_type: type[Subject] | _PredicateSelector,
        *,
        name: str | None = None,
        fields: Sequence[str] | None = None,
        subject: str | Ref[Any] | None = None,
        subject_param: str | None = None,
        subject_kind: _KindSelector | None = None,
        all: int | None = None,  # noqa: A002
        description: str | None = None,
    ) -> StatePipelineInput:
        from cruxible_client.authoring.pipeline import PipelineError, StatePipelineInput
        from cruxible_client.authoring.schema import Ref, Subject, _kind_name, _predicate_name

        if isinstance(model_or_claim_type, tuple):
            model_or_claim_type = _predicate_name(model_or_claim_type)

        resolved_subject: str | None
        ref_kind: str | None = None
        if isinstance(subject, Ref):
            if subject.pending or subject._target is not None:
                raise PipelineError(
                    "Read(subject=...) requires an accepted Ref, not a pending transaction Ref"
                )
            resolved_subject = subject.id
            ref_kind = subject.kind
        else:
            resolved_subject = subject

        if (
            isinstance(model_or_claim_type, type)
            and issubclass(model_or_claim_type, Subject)
            and model_or_claim_type is not Subject
        ):
            model_cls: type[Subject] = model_or_claim_type
            model_kind = model_cls.subject_kind()
            if ref_kind is not None and ref_kind != model_kind:
                raise PipelineError(
                    f"Read({model_cls.__name__}): subject {subject!r} kind {ref_kind!r} "
                    f"conflicts with {model_cls.__name__}.subject_kind() ({model_kind!r})"
                )
            derived_name = name or model_kind.rsplit(".", 1)[-1]
            return StatePipelineInput(
                name=derived_name,
                model=model_cls,
                fields=None if fields is None else tuple(fields),
                subject=resolved_subject,
                subject_param=subject_param,
                all=all,
                description=description,
                _name_inferred=name is None,
            )
        if isinstance(model_or_claim_type, str):
            resolved_kind = None if subject_kind is None else _kind_name(subject_kind)
            if ref_kind is not None:
                if resolved_kind is not None and resolved_kind != ref_kind:
                    raise PipelineError(
                        f"Read({model_or_claim_type!r}): subject {subject!r} kind {ref_kind!r} "
                        f"conflicts with subject_kind {resolved_kind!r}"
                    )
                if resolved_kind is None:
                    resolved_kind = ref_kind
            derived_name = name or model_or_claim_type.rsplit(".", 1)[-1]
            return StatePipelineInput(
                name=derived_name,
                claim_type=model_or_claim_type,
                subject=resolved_subject,
                subject_param=subject_param,
                subject_kind=resolved_kind,
                all=all,
                description=description,
                _name_inferred=name is None,
            )
        raise TypeError(
            f"Read() expects a Subject subclass or ClaimType name, got {model_or_claim_type!r}"
        )

    @staticmethod
    def file(
        path_or_name: str | None = None,
        *,
        name: str | None = None,
        path: str | None = None,
        glob: str | None = None,
        max_files: int = 100,
        optional: bool = False,
        model: Any = None,
        capture_contract: str | None = None,
        logical_source: str | None = None,
        path_param: str | None = None,
        workspace: str | None = None,
    ) -> FilePipelineInput:
        from cruxible_client.authoring.pipeline import FilePipelineInput, PipelineError

        inferred_name = False
        if path is None and glob is None:
            if path_or_name is None:
                raise PipelineError("Read.file() requires a workspace file path or glob=.")
            eff_path: str | None = path_or_name
            stem = Path(path_or_name).stem or "file"
            clean_stem = re.sub(r"[^a-zA-Z0-9_]", "_", stem).strip("_").lower() or "file"
            if not clean_stem[0].isalpha():
                clean_stem = f"file_{clean_stem}"
            eff_name = name or clean_stem
            inferred_name = name is None
        elif path_or_name is not None:
            eff_name = name or path_or_name
            eff_path = path
        else:
            src_hint = path or glob or "files"
            first_seg = next(
                (seg for seg in Path(src_hint).parts if seg and "*" not in seg and "?" not in seg),
                "files",
            )
            clean_seg = re.sub(r"[^a-zA-Z0-9_]", "_", Path(first_seg).stem).strip("_").lower()
            if not clean_seg or not clean_seg[0].isalpha():
                clean_seg = "files"
            eff_name = name or clean_seg
            eff_path = path
            inferred_name = name is None
        eff_cc = capture_contract or f"{eff_name}.raw"
        eff_logical = logical_source or eff_cc
        return FilePipelineInput(
            name=eff_name,
            capture_contract=eff_cc,
            logical_source=eff_logical,
            path=eff_path,
            glob=glob,
            max_files=max_files,
            optional=optional,
            model=model,
            path_param=path_param or f"{eff_name}_path",
            workspace=workspace,
            _name_inferred=inferred_name,
            _cc_inferred=capture_contract is None,
        )

    @staticmethod
    def source(
        name: str,
        *,
        capture_contract: str,
        source_id: str | None = None,
        logical_source: str | None = None,
        param: str | None = None,
        workspace: str | None = None,
        max_age: str | None = None,
        on_stale: Literal["refuse", "omit"] | None = None,
        on_unavailable: Literal["refuse", "omit"] | None = None,
        on_oversized: Literal["refuse", "omit"] | None = None,
        origins: Sequence[str] | None = None,
    ) -> SourcePipelineInput:
        from cruxible_client.authoring.pipeline import SourcePipelineInput

        return SourcePipelineInput(
            name=name,
            capture_contract=capture_contract,
            source_id=source_id,
            logical_source=logical_source,
            param=param,
            workspace=workspace,
            max_age=max_age,
            on_stale=on_stale,
            on_unavailable=on_unavailable,
            on_oversized=on_oversized,
            origins=None if origins is None else tuple(origins),
        )

    @staticmethod
    def query(
        query_name: str,
        *,
        name: str | None = None,
        params: Mapping[str, Any] | None = None,
        all: int | None = None,  # noqa: A002
    ) -> StatePipelineInput:
        from cruxible_client.authoring.pipeline import StatePipelineInput

        eff_name = name or query_name.rsplit(".", 1)[-1]
        params_tuple = (
            tuple((str(k), str(v)) for k, v in sorted(params.items())) if params is not None else ()
        )
        return StatePipelineInput(
            name=eff_name,
            query=query_name,
            params=params_tuple,
            all=all,
            _name_inferred=name is None,
        )


Read = _ReadFactory()


# -- friendly expires shorthand & computation ------------------------------------------------

_SHORTHAND_DURATION_RE = re.compile(r"^(?P<num>[1-9][0-9]{0,8})(?P<unit>[hdwyHDWY])$")


def normalize_expires_shorthand(raw: str) -> str:
    """Validate via ``parse_validity_span`` and normalize short spans (``'7d'`` -> ``'P7D'``)."""
    from cruxible_client.authoring.pipeline import PipelineError

    stripped = raw.strip()
    try:
        parse_validity_span(stripped)
    except ValueError as exc:
        raise PipelineError(f"mandate expires {raw!r} is invalid: {exc}") from exc
    match = _SHORTHAND_DURATION_RE.fullmatch(stripped)
    if match is not None:
        num = match.group("num")
        unit = match.group("unit").upper()
        if unit == "D":
            return f"P{num}D"
        if unit == "H":
            return f"PT{num}H"
        if unit == "W":
            return f"P{num}W"
        # '1y' is valid in parse_validity_span (365d), while ISO 'P1Y' is disallowed.
        return f"{num}y"
    return stripped


def compute_expires_at(
    *,
    now: datetime,
    valid_from: datetime | None = None,
    expires: str | None = None,
    expires_at: datetime | None = None,
) -> datetime | None:
    """Resolve a Mandate validity span or instant anchored to ``valid_from`` (default ``now``)."""
    from cruxible_client.authoring.pipeline import PipelineError

    if expires is None and expires_at is None:
        return None
    try:
        eff_valid_from, eff_expires_at = resolve_mandate_validity_window(
            intent_time=now,
            valid_from=valid_from,
            expires=expires,
            expires_at=expires_at,
        )
    except ValueError as exc:
        raise PipelineError(f"mandate validity window is invalid: {exc}") from exc
    if eff_expires_at <= eff_valid_from:
        raise PipelineError(
            f"mandate expires_at {eff_expires_at.isoformat()} must be later than "
            f"valid_from {eff_valid_from.isoformat()}."
        )
    return eff_expires_at


# -- strict model-vs-effective-schema drift validation ---------------------------------------


def _parse_field_type(raw_type: Any) -> FieldType:
    text = raw_type if isinstance(raw_type, str) else render_type(raw_type)
    return parse_type(text)


def _field_type_drifts(model_ft: FieldType, eff_ft: FieldType) -> bool:
    """Return True when a Python model's declared field type drifts from effective schema.

    Plain Python base annotations (e.g. ``str`` without explicit ``max_len``/``pattern``
    or ``int`` without explicit bounds) stay compatible with bounded accepted ClaimTypes
    of the same base family (e.g. ``string{max_len: 32}``), while any different type
    family, enum member mismatch, subject-ref target mismatch, or disagreeing explicit
    bound is refused as schema drift.
    """
    if model_ft == eff_ft:
        return False
    if type(model_ft) is not type(eff_ft):
        return True
    if isinstance(model_ft, StringType) and isinstance(eff_ft, StringType):
        return (
            (model_ft.pattern is not None and model_ft.pattern != eff_ft.pattern)
            or (model_ft.min_len is not None and model_ft.min_len != eff_ft.min_len)
            or (model_ft.max_len is not None and model_ft.max_len != eff_ft.max_len)
        )
    if (
        (isinstance(model_ft, IntType) and isinstance(eff_ft, IntType))
        or (isinstance(model_ft, DecimalType) and isinstance(eff_ft, DecimalType))
        or (isinstance(model_ft, NumberType) and isinstance(eff_ft, NumberType))
    ):
        return (model_ft.min is not None and model_ft.min != eff_ft.min) or (
            model_ft.max is not None and model_ft.max != eff_ft.max
        )
    if isinstance(model_ft, EnumType) and isinstance(eff_ft, EnumType):
        if model_ft.ordered or eff_ft.ordered:
            return model_ft.members != eff_ft.members or model_ft.ordered != eff_ft.ordered
        return set(model_ft.members) != set(eff_ft.members)
    if isinstance(model_ft, ListType) and isinstance(eff_ft, ListType):
        return _field_type_drifts(model_ft.item, eff_ft.item)
    if isinstance(model_ft, SubjectType) and isinstance(eff_ft, SubjectType):
        return model_ft.subject_kinds != eff_ft.subject_kinds
    return render_type(model_ft) != render_type(eff_ft)


def validate_model_vs_effective_schema_drift(
    model: type[Subject],
    *,
    sk_info: OrientSubjectKind | None,
    claim_types: Mapping[str, ClaimType],
    target_predicates: Sequence[str] | None = None,
    label: str = "pipeline",
) -> None:
    """Refuse drift between a Python ``Subject`` class and effective (accepted + staged) schema.

    Checks:
    - SubjectKind presence & minted-vs-keyed identity rule & exact key predicates;
    - For each targeted ClaimType (plus key ClaimTypes): value type / enum members,
      cardinality, explicitly declared ``permitted_roles``, ``role`` (``default_role``),
      and ``evidence`` policy.
    """
    from cruxible_client.authoring.pipeline import PipelineError

    kind = model.subject_kind()
    schema_fields = model.subject_fields()
    if sk_info is None:
        raise PipelineError(
            f"{label}: SubjectKind {kind!r} (model {model.__name__}) is neither accepted nor "
            f"staged in this transaction; call tx.schema({model.__name__}) in the same transaction "
            "before tx.stage(...)."
        )

    model_minted = bool(model.minted)
    eff_minted = sk_info.rule == "minted"
    if model_minted != eff_minted:
        raise PipelineError(
            f"{label}: schema drift on SubjectKind {kind!r}: model {model.__name__} declares "
            f"{'minted' if model_minted else 'keyed'} identity, but effective schema has "
            f"{sk_info.rule!r}; include tx.schema({model.__name__}) or reconcile the model."
        )

    if not model_minted:
        key_infos = model.key_fields()
        model_keys = tuple(kf.predicate for kf in key_infos) if key_infos else (f"{kind}.id",)
        eff_keys = tuple(sk_info.keys)
        if model_keys != eff_keys:
            raise PipelineError(
                f"{label}: schema drift on SubjectKind {kind!r}: model {model.__name__} declares "
                f"key(s) {list(model_keys)}, but effective schema has key(s) {list(eff_keys)}; "
                f"include tx.schema({model.__name__}) or reconcile the model keys."
            )

    checked_predicates = (
        set(target_predicates)
        if target_predicates is not None
        else {info.predicate for info in schema_fields.values()}
    )
    for info in schema_fields.values():
        if info.predicate not in checked_predicates:
            continue
        ct = claim_types.get(info.predicate)
        if ct is None:
            raise PipelineError(
                f"{label}: schema drift on ClaimType {info.predicate!r}: declared on model "
                f"{model.__name__} but absent from accepted and staged schema; include "
                f"tx.schema({model.__name__}) in the same transaction."
            )
        model_ft = _parse_field_type(info.field_type)
        eff_ft = _parse_field_type(ct.value)
        if _field_type_drifts(model_ft, eff_ft):
            raise PipelineError(
                f"{label}: schema drift on ClaimType {info.predicate!r}: model {model.__name__} "
                f"declares value type {render_type(model_ft)!r}, but effective schema has "
                f"{render_type(eff_ft)!r}; include tx.schema({model.__name__}) in the same "
                "transaction or update the model."
            )
        if info.cardinality != ct.cardinality:
            raise PipelineError(
                f"{label}: schema drift on ClaimType {info.predicate!r}: model {model.__name__} "
                f"declares cardinality {info.cardinality!r}, but effective schema has "
                f"{ct.cardinality!r}; include tx.schema({model.__name__}) or update the model."
            )
        if info.spec.permitted_roles is not None:
            model_roles = tuple(sorted(str(r) for r in info.spec.permitted_roles))
            eff_roles = tuple(sorted(str(r) for r in ct.permitted_roles))
            if model_roles != eff_roles:
                raise PipelineError(
                    f"{label}: schema drift on ClaimType {info.predicate!r}: model "
                    f"{model.__name__} declares permitted_roles={list(model_roles)}, but effective "
                    f"schema has {list(eff_roles)}; include tx.schema({model.__name__}) or "
                    "reconcile the model."
                )
        if info.spec.role is not None:
            model_role = str(info.spec.role)
            if model_role not in tuple(str(r) for r in ct.permitted_roles) or (
                model_role != str(ct.default_role)
            ):
                raise PipelineError(
                    f"{label}: schema drift on ClaimType {info.predicate!r}: model "
                    f"{model.__name__} declares role={model_role!r}, but effective schema has "
                    f"default_role={ct.default_role!r} (permitted={list(ct.permitted_roles)}); "
                    f"include tx.schema({model.__name__}) or reconcile the model."
                )
        if info.spec.evidence is not None and info.spec.evidence != ct.evidence_requirement:
            raise PipelineError(
                f"{label}: schema drift on ClaimType {info.predicate!r}: model {model.__name__} "
                f"declares evidence={info.spec.evidence!r}, but effective schema has "
                f"{ct.evidence_requirement!r}; include tx.schema({model.__name__}) or reconcile "
                "the model."
            )


# -- safe code= inference & client-side stdlib AST gate --------------------------------------

_WHEEL_FILENAME_RE = re.compile(
    r"^(?P<dist>[A-Za-z0-9](?:[A-Za-z0-9._]*[A-Za-z0-9])?)"
    r"-(?P<ver>[A-Za-z0-9_.!+]+)"
    r"(?:-(?P<build>[0-9][A-Za-z0-9_.]*))?"
    r"-(?P<py>[^-]+)-(?P<abi>[^-]+)-(?P<plat>[^-]+)\.whl$"
)


def sha256_bytes(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def validate_client_cas_python_source(
    source_bytes: bytes,
    *,
    filename: str,
    function_name: str | None = None,
    step_functions: Sequence[str] = (),
) -> str:
    """Validate a single-file pure-Python stdlib reducer on the client before upload/submit.

    Allows ``if TYPE_CHECKING:``-only imports (e.g. optional generated type stubs).
    Refuses non-stdlib runtime imports, relative imports, lambdas/closures/generators,
    and missing target functions with clear repair instructions pointing to ``code=Path('...whl')``.

    Returns the resolved top-level function name.
    """
    from cruxible_client.authoring.pipeline import PipelineError

    if not source_bytes:
        raise PipelineError(f"{filename!r}: reducer source file is empty.")
    if len(source_bytes) > CAS_PYTHON_MAX_BYTES:
        raise PipelineError(
            f"{filename!r}: reducer source is {len(source_bytes)} bytes, exceeding the "
            f"{CAS_PYTHON_MAX_BYTES}-byte limit for single-file CAS Python; package it as a "
            "wheel and pass code=Path('...whl')."
        )
    try:
        text = source_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PipelineError(f"{filename!r}: reducer source must be valid UTF-8: {exc}.") from exc
    try:
        tree = ast.parse(text, filename=filename)
    except SyntaxError as exc:
        raise PipelineError(f"{filename!r}: Python syntax error: {exc}.") from exc

    dep_check = inspect_cas_python_dependencies(tree)
    if dep_check.relative_imports:
        listed = ", ".join(
            f"{issue.symbol!r} (line {issue.lineno})" for issue in dep_check.relative_imports[:5]
        )
        raise PipelineError(
            f"{filename!r}: relative import(s) disallowed on single-file CAS Python ({listed}). "
            f"{wheel_staging_repair_hint()}"
        )
    if dep_check.non_stdlib_imports:
        listed = ", ".join(
            f"{issue.symbol!r} (line {issue.lineno})" for issue in dep_check.non_stdlib_imports[:5]
        )
        raise PipelineError(
            f"{filename!r}: single-file CAS Python staging allows only Python stdlib and "
            f"cruxible_provider_runtime at runtime (disallowed runtime import(s): {listed}). "
            f"{wheel_staging_repair_hint()}"
        )
    if dep_check.dynamic_loading:
        listed = ", ".join(
            f"{issue.symbol!r} (line {issue.lineno})" for issue in dep_check.dynamic_loading[:5]
        )
        raise PipelineError(
            f"{filename!r}: unsupported dynamic loading or runtime code execution ({listed}) "
            f"in single-file CAS Python. {wheel_staging_repair_hint()}"
        )

    top_funcs = inspect_cas_python_top_level_functions(tree)
    sync_names = [name for name, info in top_funcs.items() if not info.is_async]

    chosen_fn = function_name
    if chosen_fn is None:
        public_sync = [name for name in sync_names if not name.startswith("_")]
        if len(public_sync) == 1:
            chosen_fn = public_sync[0]
        elif len(sync_names) == 1:
            chosen_fn = sync_names[0]
        else:
            raise PipelineError(
                f"{filename!r}: could not unambiguously choose a reducer function "
                f"(found: {', '.join(sorted(sync_names)) or 'none'}); bind fn= on the Pipeline "
                "or pass fn='<function_name>' to tx.stage(...)."
            )

    required = [chosen_fn, *step_functions]
    for fn_name in dict.fromkeys(required):
        fn_info = top_funcs.get(fn_name)
        if fn_info is None:
            raise PipelineError(f"{filename!r}: top-level function {fn_name!r} was not found.")
        if fn_info.is_async:
            raise PipelineError(
                f"{filename!r}: reducer {fn_name!r} must be a synchronous `def`, not `async def`."
            )
        if fn_info.has_derive_decorator:
            raise PipelineError(
                f"{filename!r}: function {fn_name!r} carries `@derive`; remove `@derive` for "
                "single-file CAS Python staging or build a wheel and pass code=Path('...whl')."
            )
        if fn_info.contains_direct_yield:
            raise PipelineError(
                f"{filename!r}: reducer {fn_name!r} must return rows directly, not yield."
            )
    return chosen_fn


@dataclass(frozen=True)
class CallableSourceSnapshot:
    """Binding between a loaded top-level Python callable and its verified on-disk source."""

    path: Path
    sha256: str
    fn_name: str
    code_fingerprint: str
    matches_disk: bool = True
    mismatch_reason: str | None = None


def _const_fingerprint(value: Any) -> Any:
    """Build a JSON-serializable, type-preserving fingerprint for a Python code constant."""
    if isinstance(value, types.CodeType):
        return ("code", _code_fingerprint(value))
    if isinstance(value, tuple):
        return ("tuple", [_const_fingerprint(item) for item in value])
    if isinstance(value, frozenset):
        return (
            "frozenset",
            sorted(
                json.dumps(_const_fingerprint(item), sort_keys=True, separators=(",", ":"))
                for item in value
            ),
        )
    if isinstance(value, (bytes, bytearray)):
        return ("bytes", bytes(value).hex())
    if isinstance(value, float):
        return ("float", struct.pack("!d", value).hex())
    if isinstance(value, complex):
        return (
            "complex",
            struct.pack("!d", value.real).hex(),
            struct.pack("!d", value.imag).hex(),
        )
    if isinstance(value, bool):
        return ("bool", value)
    if value is None or isinstance(value, (int, str)):
        return (type(value).__qualname__, value)
    return (type(value).__qualname__, repr(value))


def _code_fingerprint(code: types.CodeType) -> str:
    """Deterministic digest of a compiled Python ``CodeType`` (including nested code objects)."""
    payload = {
        "name": code.co_name,
        "qualname": getattr(code, "co_qualname", code.co_name),
        "firstlineno": code.co_firstlineno,
        "argcount": code.co_argcount,
        "posonlyargcount": code.co_posonlyargcount,
        "kwonlyargcount": code.co_kwonlyargcount,
        "nlocals": code.co_nlocals,
        "flags": code.co_flags,
        "code": code.co_code.hex(),
        "linetable": code.co_linetable.hex(),
        "names": list(code.co_names),
        "varnames": list(code.co_varnames),
        "freevars": list(code.co_freevars),
        "cellvars": list(code.co_cellvars),
        "consts": [_const_fingerprint(c) for c in code.co_consts],
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return sha256_bytes(encoded)


def _is_pytest_rewritten(code: types.CodeType) -> bool:
    if "@pytest_ar" in code.co_names or "@py_builtins" in code.co_names:
        return True
    for const in code.co_consts:
        if isinstance(const, types.CodeType) and _is_pytest_rewritten(const):
            return True
    return False


def _same_typed_value(a: Any, b: Any) -> bool:
    if type(a) is not type(b):
        return False
    if isinstance(a, float):
        return struct.pack("!d", a) == struct.pack("!d", b)
    if isinstance(a, re.Pattern):
        return bool(a.pattern == b.pattern and a.flags == b.flags)
    if isinstance(a, (list, tuple)):
        return len(a) == len(b) and all(_same_typed_value(x, y) for x, y in zip(a, b, strict=True))
    if isinstance(a, (set, frozenset)):
        if len(a) != len(b):
            return False
        return all(any(_same_typed_value(x, y) for y in b) for x in a)
    if isinstance(a, dict):
        return len(a) == len(b) and all(k in b and _same_typed_value(v, b[k]) for k, v in a.items())
    return bool(a == b)


_PURE_BUILTIN_CALLS: dict[str, Callable[..., Any]] = {
    "abs": abs,
    "bool": bool,
    "bytearray": bytearray,
    "bytes": bytes,
    "chr": chr,
    "complex": complex,
    "dict": dict,
    "float": float,
    "frozenset": frozenset,
    "int": int,
    "len": len,
    "list": list,
    "max": max,
    "min": min,
    "ord": ord,
    "range": range,
    "round": round,
    "set": set,
    "slice": slice,
    "sorted": sorted,
    "str": str,
    "sum": sum,
    "tuple": tuple,
}


def _eval_pure_expr(
    node: ast.AST,
    static_assigns: Mapping[str, tuple[bool, Any]],
) -> tuple[bool, Any]:
    """Evaluate a literal or pure static constant expression without executing module code."""
    try:
        return True, ast.literal_eval(node)
    except Exception:
        pass
    if isinstance(node, ast.Name):
        known = static_assigns.get(node.id)
        if known is not None and known[0]:
            return True, known[1]
        return False, None
    if isinstance(node, ast.Tuple):
        vals = []
        for elt in node.elts:
            ok, v = _eval_pure_expr(elt, static_assigns)
            if not ok:
                return False, None
            vals.append(v)
        return True, tuple(vals)
    if isinstance(node, ast.List):
        vals = []
        for elt in node.elts:
            ok, v = _eval_pure_expr(elt, static_assigns)
            if not ok:
                return False, None
            vals.append(v)
        return True, vals
    if isinstance(node, ast.Set):
        vals = []
        for elt in node.elts:
            ok, v = _eval_pure_expr(elt, static_assigns)
            if not ok:
                return False, None
            vals.append(v)
        try:
            return True, set(vals)
        except TypeError:
            return False, None
    if isinstance(node, ast.Dict):
        out_dict: dict[Any, Any] = {}
        for k_node, v_node in zip(node.keys, node.values, strict=True):
            if k_node is None:
                ok_v, v_map = _eval_pure_expr(v_node, static_assigns)
                if not ok_v or not isinstance(v_map, Mapping):
                    return False, None
                out_dict.update(v_map)
            else:
                ok_k, k_val = _eval_pure_expr(k_node, static_assigns)
                ok_v, v_val = _eval_pure_expr(v_node, static_assigns)
                if not ok_k or not ok_v:
                    return False, None
                try:
                    out_dict[k_val] = v_val
                except TypeError:
                    return False, None
        return True, out_dict
    if isinstance(node, ast.UnaryOp):
        ok, operand = _eval_pure_expr(node.operand, static_assigns)
        if not ok:
            return False, None
        try:
            if isinstance(node.op, ast.UAdd):
                return True, +operand
            if isinstance(node.op, ast.USub):
                return True, -operand
            if isinstance(node.op, ast.Invert):
                return True, ~operand
            if isinstance(node.op, ast.Not):
                return True, not operand
        except Exception:
            return False, None
    if isinstance(node, ast.BinOp):
        ok_l, left = _eval_pure_expr(node.left, static_assigns)
        ok_r, right = _eval_pure_expr(node.right, static_assigns)
        if not ok_l or not ok_r:
            return False, None
        try:
            if isinstance(node.op, ast.Add):
                return True, left + right
            if isinstance(node.op, ast.Sub):
                return True, left - right
            if isinstance(node.op, ast.Mult):
                return True, left * right
            if isinstance(node.op, ast.Div):
                return True, left / right
            if isinstance(node.op, ast.FloorDiv):
                return True, left // right
            if isinstance(node.op, ast.Mod):
                return True, left % right
            if isinstance(node.op, ast.Pow):
                if isinstance(right, (int, float)) and abs(right) > 100:
                    return False, None
                return True, left**right
            if isinstance(node.op, ast.BitOr):
                return True, left | right
            if isinstance(node.op, ast.BitAnd):
                return True, left & right
            if isinstance(node.op, ast.BitXor):
                return True, left ^ right
            if isinstance(node.op, ast.LShift):
                return True, left << right
            if isinstance(node.op, ast.RShift):
                return True, left >> right
        except Exception:
            return False, None
    if isinstance(node, ast.IfExp):
        ok_t, test_val = _eval_pure_expr(node.test, static_assigns)
        if not ok_t:
            return False, None
        return _eval_pure_expr(node.body if test_val else node.orelse, static_assigns)
    if isinstance(node, ast.Call):
        if any(isinstance(a, ast.Starred) for a in node.args) or any(
            kw.arg is None for kw in node.keywords
        ):
            return False, None
        eval_args: list[Any] = []
        for arg in node.args:
            ok_a, val_a = _eval_pure_expr(arg, static_assigns)
            if not ok_a:
                return False, None
            eval_args.append(val_a)
        eval_kwargs: dict[str, Any] = {}
        for kw in node.keywords:
            assert kw.arg is not None
            ok_kw, val_kw = _eval_pure_expr(kw.value, static_assigns)
            if not ok_kw:
                return False, None
            eval_kwargs[kw.arg] = val_kw
        if isinstance(node.func, ast.Name) and node.func.id in _PURE_BUILTIN_CALLS:
            try:
                return True, _PURE_BUILTIN_CALLS[node.func.id](*eval_args, **eval_kwargs)
            except Exception:
                return False, None
        if (
            isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "re"
            and node.func.attr == "compile"
        ):
            try:
                return True, re.compile(*eval_args, **eval_kwargs)
            except Exception:
                return False, None
        if (isinstance(node.func, ast.Name) and node.func.id == "Decimal") or (
            isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "decimal"
            and node.func.attr == "Decimal"
        ):
            from decimal import Decimal

            try:
                return True, Decimal(*eval_args, **eval_kwargs)
            except Exception:
                return False, None
        if (isinstance(node.func, ast.Name) and node.func.id == "timedelta") or (
            isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "datetime"
            and node.func.attr == "timedelta"
        ):
            from datetime import timedelta

            try:
                return True, timedelta(*eval_args, **eval_kwargs)
            except Exception:
                return False, None
    return False, None


def _eval_static_expr(
    node: ast.AST,
    literal_assigns: Mapping[str, tuple[bool, Any]],
) -> tuple[bool, Any]:
    """Evaluate a literal or pure static constant expression without executing module code."""
    return _eval_pure_expr(node, literal_assigns)


_MISSING_SENTINEL = object()

_SYNTHESIZED_CLASS_ATTRS: frozenset[str] = frozenset(
    {
        "__module__",
        "__doc__",
        "__dict__",
        "__weakref__",
        "__annotations__",
        "__firstlineno__",
        "__static_attributes__",
        "__qualname__",
        "__orig_bases__",
        "__parameters__",
        "__type_params__",
        "__abstractmethods__",
        "_abc_impl",
        "__dataclass_fields__",
        "__dataclass_params__",
        "__match_args__",
        "__replace__",
        "__mutable_keys__",
        "__optional_keys__",
        "__readonly_keys__",
        "__required_keys__",
        "__total__",
        "__class_vars__",
        "__private_attributes__",
        "__signature__",
        "model_config",
        "_generate_next_value_",
        "_hashable_values_",
        "_member_map_",
        "_member_names_",
        "_member_type_",
        "_new_member_",
        "_unhashable_values_",
        "_unhashable_values_map_",
        "_use_args_",
        "_value2member_map_",
        "_value_repr_",
    }
)


def _resolve_ast_base_object(
    node: ast.AST,
    ns: Mapping[str, Any],
) -> tuple[bool, Any]:
    """Resolve a class base AST node against loaded module globals/builtins without executing."""
    if isinstance(node, ast.Name):
        if node.id in ns:
            return True, ns[node.id]
        bval = getattr(builtins, node.id, _MISSING_SENTINEL)
        if bval is not _MISSING_SENTINEL:
            return True, bval
        return False, None
    if isinstance(node, ast.Attribute):
        ok, parent = _resolve_ast_base_object(node.value, ns)
        if not ok:
            return False, None
        val = getattr(parent, node.attr, _MISSING_SENTINEL)
        if val is _MISSING_SENTINEL:
            return False, None
        return True, val
    if isinstance(node, ast.Subscript):
        return _resolve_ast_base_object(node.value, ns)
    return False, None


def _collect_ast_base_root_names(bases: Sequence[ast.AST]) -> list[str]:
    names: list[str] = []
    for base in bases:
        cur: ast.AST = base
        while isinstance(cur, (ast.Subscript, ast.Attribute)):
            cur = cur.value
        if isinstance(cur, ast.Name):
            names.append(cur.id)
    return names


def _verify_function_defaults_match_ast(
    func: Callable[..., Any],
    func_node: ast.FunctionDef | ast.AsyncFunctionDef,
    *,
    label: str,
    literal_assigns: Mapping[str, tuple[bool, Any]],
) -> tuple[bool, str | None]:
    """Verify positional ``__defaults__`` and keyword-only ``__kwdefaults__`` against AST."""
    runtime_defaults = func.__defaults__ or ()
    if len(func_node.args.defaults) != len(runtime_defaults):
        return False, f"default parameter list of {label} changed on disk"
    for default_node, runtime_val in zip(func_node.args.defaults, runtime_defaults, strict=True):
        ok, disk_val = _eval_static_expr(default_node, literal_assigns)
        if not ok:
            return (
                False,
                f"default argument of {label} uses a non-static expression that cannot be "
                "certified against current source on disk; use a static expression or pass "
                "code=Path(...) explicitly",
            )
        if not _same_typed_value(disk_val, runtime_val):
            return False, f"default argument value of {label} changed on disk"

    runtime_kwdefaults = func.__kwdefaults__ or {}
    disk_kw_default_names = {
        arg.arg
        for arg, dflt in zip(func_node.args.kwonlyargs, func_node.args.kw_defaults, strict=True)
        if dflt is not None
    }
    if disk_kw_default_names != set(runtime_kwdefaults):
        return False, f"keyword-only default parameters of {label} changed on disk"
    for arg, dflt in zip(func_node.args.kwonlyargs, func_node.args.kw_defaults, strict=True):
        if dflt is None:
            continue
        ok, disk_val = _eval_static_expr(dflt, literal_assigns)
        if not ok:
            return (
                False,
                f"keyword-only default {arg.arg!r} of {label} uses a non-static expression "
                "that cannot be certified against current source on disk; use a static "
                "expression or pass code=Path(...) explicitly",
            )
        if not _same_typed_value(disk_val, runtime_kwdefaults[arg.arg]):
            return False, f"keyword-only default {arg.arg!r} of {label} changed on disk"
    return True, None


def _collect_all_nested_codes(code: types.CodeType) -> dict[str, list[types.CodeType]]:
    """Map ``co_qualname`` (and ``co_name``) -> code objects across a compiled module."""
    out: dict[str, list[types.CodeType]] = {}

    def _walk(co: types.CodeType) -> None:
        qname = getattr(co, "co_qualname", co.co_name)
        out.setdefault(qname, []).append(co)
        for const in co.co_consts:
            if isinstance(const, types.CodeType):
                _walk(const)

    _walk(code)
    return out


def _verify_closure_helper_matches_ast(
    helper_name: str,
    helper_obj: Callable[..., Any],
    *,
    compiled: types.CodeType,
    top_defs: Mapping[str, ast.FunctionDef | ast.AsyncFunctionDef],
    call_assigns: Mapping[str, ast.Call],
    literal_assigns: Mapping[str, tuple[bool, Any]],
) -> tuple[bool, str | None]:
    """Verify a same-file closure helper's bytecode, defaults, and captured literal cell values."""
    nested_codes = _collect_all_nested_codes(compiled)
    helper_code = helper_obj.__code__
    qname = getattr(helper_code, "co_qualname", helper_code.co_name)
    candidates = nested_codes.get(qname) or ()
    if not _is_pytest_rewritten(helper_code):
        actual_fp = _code_fingerprint(helper_code)
        if not any(_code_fingerprint(cand) == actual_fp for cand in candidates):
            return (
                False,
                f"closure helper {helper_name!r} in memory differs from current source on disk",
            )

    closure = helper_obj.__closure__ or ()
    freevars = helper_code.co_freevars
    cell_values: dict[str, Any] = {}
    for fv_name, cell in zip(freevars, closure, strict=True):
        try:
            cell_values[fv_name] = cell.cell_contents
        except ValueError:
            continue

    call_node = call_assigns.get(helper_name)
    if call_node is not None and isinstance(call_node.func, ast.Name):
        factory_node = top_defs.get(call_node.func.id)
        if factory_node is not None:
            pos_params = [a.arg for a in (*factory_node.args.posonlyargs, *factory_node.args.args)]
            bound_ast: dict[str, ast.AST] = {}
            # Start with factory defaults
            if factory_node.args.defaults:
                offset = len(pos_params) - len(factory_node.args.defaults)
                for p_name, d_node in zip(
                    pos_params[offset:], factory_node.args.defaults, strict=True
                ):
                    bound_ast[p_name] = d_node
            for kw_arg, kw_dflt in zip(
                factory_node.args.kwonlyargs, factory_node.args.kw_defaults, strict=True
            ):
                if kw_dflt is not None:
                    bound_ast[kw_arg.arg] = kw_dflt
            # Override with positional and keyword call arguments
            for p_name, arg_node in zip(pos_params, call_node.args, strict=False):
                bound_ast[p_name] = arg_node
            for kw in call_node.keywords:
                if kw.arg is not None:
                    bound_ast[kw.arg] = kw.value
            for fv_name, cell_val in cell_values.items():
                if fv_name not in bound_ast:
                    continue
                ok, disk_val = _eval_static_expr(bound_ast[fv_name], literal_assigns)
                if not ok:
                    return (
                        False,
                        f"closure cell {fv_name!r} of helper {helper_name!r} uses a non-static "
                        "expression that cannot be certified against current source on disk",
                    )
                if not _same_typed_value(disk_val, cell_val):
                    return (
                        False,
                        f"closure cell {fv_name!r} of helper {helper_name!r} changed on disk",
                    )
            # Also check literal defaults on the inner def inside the factory body.
            inner_defs = [
                n
                for n in ast.walk(factory_node)
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                and n is not factory_node
                and n.name == helper_code.co_name
            ]
            if len(inner_defs) == 1:
                ok_d, reason_d = _verify_function_defaults_match_ast(
                    helper_obj,
                    inner_defs[0],
                    label=f"closure helper {helper_name!r}",
                    literal_assigns=literal_assigns,
                )
                if not ok_d:
                    return False, reason_d
    return True, None


def _collect_all_code_names(code: types.CodeType) -> set[str]:
    names = set(code.co_names)
    for const in code.co_consts:
        if isinstance(const, types.CodeType):
            names.update(_collect_all_code_names(const))
    return names


def _verify_callable_matches_disk_bytes(
    fn: Callable[..., Any],
    resolved_path: Path,
    raw_bytes: bytes,
) -> tuple[bool, str | None]:
    """Statically verify that loaded ``fn`` matches ``raw_bytes`` on disk (zero execution)."""
    try:
        source_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return False, "source file is not valid UTF-8"

    fn_code = fn.__code__
    try:
        compiled = compile(
            source_text,
            fn_code.co_filename,
            "exec",
            dont_inherit=True,
            optimize=sys.flags.optimize,
        )
    except SyntaxError as exc:
        return False, f"source file has a syntax error on disk: {exc.msg}"

    disk_top_codes: dict[str, types.CodeType] = {}
    for const in compiled.co_consts:
        if isinstance(const, types.CodeType):
            disk_top_codes[const.co_name] = const

    disk_fn_code = disk_top_codes.get(fn_code.co_name)
    if disk_fn_code is None:
        return False, f"top-level function {fn_code.co_name!r} no longer exists on disk"

    if not _is_pytest_rewritten(fn_code):
        if _code_fingerprint(fn_code) != _code_fingerprint(disk_fn_code):
            return (
                False,
                f"loaded function {fn.__name__!r} in memory differs from current source on disk",
            )

    try:
        tree = ast.parse(source_text, filename=resolved_path.name)
    except SyntaxError as exc:
        return False, f"source file has a syntax error on disk: {exc.msg}"

    top_defs: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    top_classes: dict[str, ast.ClassDef] = {}
    literal_assigns: dict[str, tuple[bool, Any]] = {}
    call_assigns: dict[str, ast.Call] = {}
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            top_defs[stmt.name] = stmt
        elif isinstance(stmt, ast.ClassDef):
            top_classes[stmt.name] = stmt
        elif isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if isinstance(target, ast.Name):
                    if isinstance(stmt.value, ast.Call):
                        call_assigns[target.id] = stmt.value
                    if target.id in literal_assigns:
                        literal_assigns[target.id] = (False, None)
                    else:
                        literal_assigns[target.id] = _eval_pure_expr(stmt.value, literal_assigns)
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            if isinstance(stmt.value, ast.Call):
                call_assigns[stmt.target.id] = stmt.value
            if stmt.target.id in literal_assigns or stmt.value is None:
                literal_assigns[stmt.target.id] = (False, None)
            else:
                literal_assigns[stmt.target.id] = _eval_pure_expr(stmt.value, literal_assigns)
        elif isinstance(stmt, ast.AugAssign) and isinstance(stmt.target, ast.Name):
            literal_assigns[stmt.target.id] = (False, None)

    fn_node = top_defs.get(fn_code.co_name)
    if fn_node is None:
        return False, f"top-level def {fn_code.co_name!r} no longer exists on disk"

    # Check positional and keyword-only default values of primary reducer against disk AST.
    ok_defaults, default_reason = _verify_function_defaults_match_ast(
        fn,
        fn_node,
        label=repr(fn.__name__),
        literal_assigns=literal_assigns,
    )
    if not ok_defaults:
        return False, default_reason

    fn_globals = fn.__globals__
    # Collect transitively referenced module names across fn, same-file function helpers,
    # AND same-file class/staticmethod/classmethod/method helpers.
    same_file_helpers: dict[str, Callable[..., Any]] = {}
    same_file_classes: dict[str, type[Any]] = {}
    for sym_name, sym_obj in fn_globals.items():
        if sym_name == fn_code.co_name:
            continue
        if inspect.isfunction(sym_obj):
            try:
                helper_file = inspect.getsourcefile(sym_obj)
            except (TypeError, OSError):
                continue
            if not helper_file:
                continue
            try:
                if Path(helper_file).resolve() != resolved_path:
                    continue
            except OSError:
                continue
            same_file_helpers[sym_name] = sym_obj
        elif isinstance(sym_obj, type) and getattr(sym_obj, "__module__", None) == fn.__module__:
            try:
                cls_file = inspect.getsourcefile(sym_obj)
            except (TypeError, OSError):
                continue
            if not cls_file:
                continue
            try:
                if Path(cls_file).resolve() != resolved_path:
                    continue
            except OSError:
                continue
            same_file_classes[sym_name] = sym_obj

    def _class_member_functions(cls_obj: type[Any]) -> list[tuple[str, Callable[..., Any], str]]:
        members: list[tuple[str, Callable[..., Any], str]] = []
        for attr_name, raw_attr in cls_obj.__dict__.items():
            if isinstance(raw_attr, staticmethod) and inspect.isfunction(raw_attr.__func__):
                members.append((attr_name, raw_attr.__func__, "staticmethod"))
            elif isinstance(raw_attr, classmethod) and inspect.isfunction(raw_attr.__func__):
                members.append((attr_name, raw_attr.__func__, "classmethod"))
            elif inspect.isfunction(raw_attr):
                members.append((attr_name, raw_attr, "method"))
            elif isinstance(raw_attr, property):
                for slot_name, slot_fn in (
                    ("fget", raw_attr.fget),
                    ("fset", raw_attr.fset),
                    ("fdel", raw_attr.fdel),
                ):
                    if inspect.isfunction(slot_fn):
                        members.append((f"{attr_name}.{slot_name}", slot_fn, "property"))
        return members

    referenced_names = _collect_all_code_names(fn_code)
    queue = list(referenced_names)
    visited_syms: set[str] = set()
    while queue:
        sym = queue.pop()
        if sym in visited_syms:
            continue
        visited_syms.add(sym)
        h_obj = same_file_helpers.get(sym)
        if h_obj is not None:
            for nested_sym in _collect_all_code_names(h_obj.__code__):
                if nested_sym not in referenced_names:
                    referenced_names.add(nested_sym)
                    queue.append(nested_sym)
            continue
        cls_obj = same_file_classes.get(sym)
        if cls_obj is not None:
            for base_cls in cls_obj.__mro__:
                if base_cls is not cls_obj and base_cls.__name__ in same_file_classes:
                    if base_cls.__name__ not in referenced_names:
                        referenced_names.add(base_cls.__name__)
                        queue.append(base_cls.__name__)
            cls_ast_for_walk = top_classes.get(sym)
            if cls_ast_for_walk is not None:
                for base_name in _collect_ast_base_root_names(cls_ast_for_walk.bases):
                    if base_name not in referenced_names:
                        referenced_names.add(base_name)
                        queue.append(base_name)
            for _m_name, m_fn, _m_kind in _class_member_functions(cls_obj):
                for nested_sym in _collect_all_code_names(m_fn.__code__):
                    if nested_sym not in referenced_names:
                        referenced_names.add(nested_sym)
                        queue.append(nested_sym)

    nested_codes = _collect_all_nested_codes(compiled)

    # Check every same-file helper function in fn.__globals__ (bytecode, defaults, closures).
    for helper_name, helper_obj in same_file_helpers.items():
        if helper_obj.__closure__ or helper_obj.__qualname__ != helper_obj.__name__:
            if helper_name in referenced_names:
                ok_cl, cl_reason = _verify_closure_helper_matches_ast(
                    helper_name,
                    helper_obj,
                    compiled=compiled,
                    top_defs=top_defs,
                    call_assigns=call_assigns,
                    literal_assigns=literal_assigns,
                )
                if not ok_cl:
                    return False, cl_reason
            continue
        disk_helper_code = disk_top_codes.get(helper_obj.__code__.co_name)
        if disk_helper_code is None:
            if helper_name in referenced_names:
                return (
                    False,
                    f"referenced helper function {helper_name!r} was removed from disk",
                )
            continue
        if not _is_pytest_rewritten(helper_obj.__code__):
            if _code_fingerprint(helper_obj.__code__) != _code_fingerprint(disk_helper_code):
                return (
                    False,
                    f"helper function {helper_name!r} in memory differs from source on disk",
                )
            referenced_names.update(_collect_all_code_names(helper_obj.__code__))
        helper_node = top_defs.get(helper_obj.__code__.co_name)
        if helper_node is None:
            if helper_name in referenced_names:
                return (
                    False,
                    f"referenced helper def {helper_name!r} no longer exists on disk",
                )
            continue
        ok_hd, hd_reason = _verify_function_defaults_match_ast(
            helper_obj,
            helper_node,
            label=f"helper function {helper_name!r}",
            literal_assigns=literal_assigns,
        )
        if not ok_hd:
            return False, hd_reason

    # Check every same-file class helper (bases/MRO, methods, @staticmethod/@classmethod, attrs).
    for cls_name, cls_obj in same_file_classes.items():
        cls_node = top_classes.get(cls_name)
        if cls_node is None:
            if cls_name in referenced_names:
                return (
                    False,
                    f"referenced helper class {cls_name!r} was removed from disk",
                )
            continue

        # Verify declared AST base classes (names and exact order) against cls_obj.__bases__.
        if cls_name in referenced_names:
            if cls_node.bases:
                resolved_bases: list[Any] = []
                for base_node in cls_node.bases:
                    ok_base, base_obj = _resolve_ast_base_object(base_node, fn_globals)
                    if not ok_base:
                        return (
                            False,
                            f"base class of helper class {cls_name!r} cannot be certified "
                            "against current source on disk",
                        )
                    resolved_bases.append(base_obj)
                is_td_bases = any(
                    b is TypedDict or (isinstance(b, type) and is_typeddict(b))
                    for b in resolved_bases
                )
                if is_td_bases:
                    if not is_typeddict(cls_obj):
                        return (
                            False,
                            f"base classes of helper class {cls_name!r} changed on disk",
                        )
                elif tuple(resolved_bases) != cls_obj.__bases__:
                    return (
                        False,
                        f"base class list or MRO order of helper class {cls_name!r} "
                        "changed on disk",
                    )
            elif not cls_node.decorator_list and cls_obj.__bases__ != (object,):
                return (
                    False,
                    f"base classes of helper class {cls_name!r} changed on disk",
                )
            for kw in cls_node.keywords:
                if kw.arg == "metaclass":
                    ok_meta, meta_obj = _resolve_ast_base_object(kw.value, fn_globals)
                    if not ok_meta or meta_obj is not type(cls_obj):
                        return (
                            False,
                            f"metaclass of helper class {cls_name!r} changed on disk",
                        )

        disk_methods: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
        disk_method_counts: dict[str, int] = {}
        disk_nested_classes: set[str] = set()
        cls_assigns: dict[str, tuple[bool, Any]] = {}
        cls_env = dict(literal_assigns)
        has_dynamic_body_stmt = False
        for c_stmt in cls_node.body:
            if isinstance(c_stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                disk_methods[c_stmt.name] = c_stmt
                disk_method_counts[c_stmt.name] = disk_method_counts.get(c_stmt.name, 0) + 1
            elif isinstance(c_stmt, ast.ClassDef):
                disk_nested_classes.add(c_stmt.name)
            elif isinstance(c_stmt, ast.Assign):
                for tgt in c_stmt.targets:
                    if isinstance(tgt, ast.Name):
                        res = (
                            (False, None)
                            if tgt.id in cls_assigns
                            else _eval_pure_expr(c_stmt.value, cls_env)
                        )
                        cls_assigns[tgt.id] = res
                        cls_env[tgt.id] = res
                    else:
                        has_dynamic_body_stmt = True
            elif isinstance(c_stmt, ast.AnnAssign) and isinstance(c_stmt.target, ast.Name):
                if c_stmt.value is not None:
                    res = (
                        (False, None)
                        if c_stmt.target.id in cls_assigns
                        else _eval_pure_expr(c_stmt.value, cls_env)
                    )
                    cls_assigns[c_stmt.target.id] = res
                    cls_env[c_stmt.target.id] = res
            elif isinstance(c_stmt, ast.Pass):
                continue
            elif (
                isinstance(c_stmt, ast.Expr)
                and isinstance(c_stmt.value, ast.Constant)
                and (isinstance(c_stmt.value.value, str) or c_stmt.value.value is Ellipsis)
            ):
                continue
            else:
                has_dynamic_body_stmt = True

        for m_label, m_fn, m_kind in _class_member_functions(cls_obj):
            try:
                m_file = inspect.getsourcefile(m_fn)
            except (TypeError, OSError):
                continue
            if not m_file:
                continue
            try:
                if Path(m_file).resolve() != resolved_path:
                    continue
            except OSError:
                continue
            m_code = m_fn.__code__
            m_qname = getattr(m_code, "co_qualname", f"{cls_name}.{m_code.co_name}")
            candidates = (
                nested_codes.get(m_qname) or nested_codes.get(f"{cls_name}.{m_code.co_name}") or ()
            )
            if not _is_pytest_rewritten(m_code):
                actual_fp = _code_fingerprint(m_code)
                if not any(_code_fingerprint(cand) == actual_fp for cand in candidates):
                    return (
                        False,
                        f"class helper {cls_name}.{m_label} in memory differs from source on disk",
                    )
            m_node = disk_methods.get(m_code.co_name)
            if m_node is None:
                if cls_name in referenced_names:
                    return (
                        False,
                        f"referenced class method {cls_name}.{m_label} was removed from disk",
                    )
                continue
            if m_kind in ("staticmethod", "classmethod"):
                dec_names = {
                    (
                        d.id
                        if isinstance(d, ast.Name)
                        else d.attr
                        if isinstance(d, ast.Attribute)
                        else ""
                    )
                    for d in m_node.decorator_list
                }
                if m_kind not in dec_names:
                    return (
                        False,
                        f"decorator @{m_kind} on {cls_name}.{m_label} changed on disk",
                    )
            ok_md, md_reason = _verify_function_defaults_match_ast(
                m_fn,
                m_node,
                label=f"class helper {cls_name}.{m_label}",
                literal_assigns=cls_env,
            )
            if not ok_md:
                return False, md_reason

        if cls_name in referenced_names and "@py_builtins" not in fn_globals:
            if has_dynamic_body_stmt:
                return (
                    False,
                    f"helper class {cls_name!r} contains dynamic body statements that cannot "
                    "be certified against current source on disk",
                )
            pydantic_fields = getattr(cls_obj, "__pydantic_fields__", None)
            is_enum_cls = isinstance(cls_obj, type) and issubclass(cls_obj, enum.Enum)

            # Check for newly added methods/properties on disk (not in loaded cls_obj.__dict__).
            for m_name, m_count in disk_method_counts.items():
                if m_name not in cls_obj.__dict__:
                    return (
                        False,
                        f"class method {cls_name}.{m_name} was added on disk since module "
                        "was loaded",
                    )
                loaded_member = cls_obj.__dict__[m_name]
                if isinstance(loaded_member, property):
                    loaded_slots = sum(
                        1
                        for slot_fn in (loaded_member.fget, loaded_member.fset, loaded_member.fdel)
                        if slot_fn is not None
                    )
                    if loaded_slots != m_count:
                        return (
                            False,
                            f"property accessors on {cls_name}.{m_name} changed on disk",
                        )

            # Check all AST-assigned class attributes (catches added AND modified attributes!).
            for attr_name, (is_static, disk_val) in cls_assigns.items():
                if isinstance(pydantic_fields, Mapping) and attr_name in pydantic_fields:
                    continue
                if attr_name not in cls_obj.__dict__:
                    return (
                        False,
                        f"class attribute {cls_name}.{attr_name} was added on disk since "
                        "module was loaded",
                    )
                runtime_attr = cls_obj.__dict__[attr_name]
                if is_enum_cls and isinstance(runtime_attr, cls_obj):
                    runtime_val = runtime_attr.value
                elif inspect.isfunction(runtime_attr) or isinstance(
                    runtime_attr, (staticmethod, classmethod, property, type)
                ):
                    return (
                        False,
                        f"class member {cls_name}.{attr_name} kind changed on disk",
                    )
                else:
                    runtime_val = runtime_attr
                if is_static:
                    if not _same_typed_value(runtime_val, disk_val):
                        return (
                            False,
                            f"class attribute {cls_name}.{attr_name} in memory differs from "
                            "current source on disk",
                        )
                else:
                    return (
                        False,
                        f"class attribute {cls_name}.{attr_name} uses a non-static expression "
                        "that cannot be certified against current source on disk",
                    )

            # Check for removed class attributes (present in cls_obj.__dict__, absent from AST).
            for attr_name, runtime_attr in cls_obj.__dict__.items():
                if attr_name in _SYNTHESIZED_CLASS_ATTRS or attr_name.startswith("__pydantic_"):
                    continue
                # EnumType installs str's descriptors on a StrEnum even when
                # the declaration contains only literal refusal codes.
                if (
                    issubclass(cls_obj, enum.StrEnum)
                    and attr_name in {"__str__", "__format__"}
                    and runtime_attr is getattr(str, attr_name)
                ):
                    continue
                if inspect.isfunction(runtime_attr) or isinstance(
                    runtime_attr, (staticmethod, classmethod, property)
                ):
                    continue
                if isinstance(runtime_attr, type):
                    if attr_name not in disk_nested_classes:
                        return (
                            False,
                            f"nested class {cls_name}.{attr_name} was removed from disk "
                            "since module was loaded",
                        )
                    continue
                if isinstance(pydantic_fields, Mapping) and attr_name in pydantic_fields:
                    continue
                if attr_name not in cls_assigns:
                    return (
                        False,
                        f"class attribute {cls_name}.{attr_name} was removed from disk "
                        "since module was loaded",
                    )

    # Check referenced top-level assignments (both literal AND non-literal) on non-pytest modules.
    if "@py_builtins" not in fn_globals:
        for const_name, (is_static, disk_val) in literal_assigns.items():
            if const_name not in referenced_names or const_name not in fn_globals:
                continue
            if const_name in same_file_helpers or const_name in same_file_classes:
                continue
            runtime_val = fn_globals[const_name]
            if inspect.ismodule(runtime_val) or isinstance(runtime_val, type):
                continue
            if is_static:
                if not _same_typed_value(runtime_val, disk_val):
                    return (
                        False,
                        f"module constant {const_name!r} in memory differs from current source "
                        "on disk",
                    )
            else:
                return (
                    False,
                    f"module binding {const_name!r} uses a non-static expression that cannot "
                    "be certified against current source on disk; use a static expression, "
                    "reload the module, or pass code=Path(...) explicitly",
                )

    return True, None


def _top_level_callable_file(fn: Callable[..., Any]) -> Path | None:
    """Return resolved source ``Path`` for a clean top-level file-backed function, else ``None``."""
    if not inspect.isfunction(fn):
        return None
    if fn.__name__ == "<lambda>" or fn.__closure__ or fn.__qualname__ != fn.__name__:
        return None
    try:
        src_file = inspect.getsourcefile(fn)
    except (TypeError, OSError):
        return None
    if not src_file:
        return None
    path = Path(src_file)
    if not path.is_file():
        return None
    try:
        return path.resolve()
    except OSError:
        return None


def snapshot_callable_source(fn: Callable[..., Any]) -> CallableSourceSnapshot | None:
    """Bind a clean top-level file-backed callable to its verified on-disk source snapshot."""
    resolved = _top_level_callable_file(fn)
    if resolved is None:
        return None
    try:
        raw = resolved.read_bytes()
    except OSError:
        return None
    matches, reason = _verify_callable_matches_disk_bytes(fn, resolved, raw)
    return CallableSourceSnapshot(
        path=resolved,
        sha256=sha256_bytes(raw) if matches else "",
        fn_name=fn.__name__,
        code_fingerprint=_code_fingerprint(fn.__code__),
        matches_disk=matches,
        mismatch_reason=reason,
    )


def verify_callable_source_for_test(
    fn: Callable[..., Any],
    *,
    bound_snapshot: CallableSourceSnapshot | None = None,
) -> CallableSourceSnapshot | None:
    """Verify a top-level file-backed callable matches disk before ``pipe.test()`` certifies it."""
    from cruxible_client.authoring.pipeline import PipelineError

    resolved = _top_level_callable_file(fn)
    if resolved is None:
        return None
    try:
        raw = resolved.read_bytes()
    except OSError as exc:
        raise PipelineError(
            f"Could not read reducer source file {resolved.name!r} for pipe.test(): {exc}"
        ) from exc
    digest = sha256_bytes(raw)
    matches, reason = _verify_callable_matches_disk_bytes(fn, resolved, raw)
    if not matches:
        raise PipelineError(
            f"Reducer {fn.__name__!r} in {resolved.name!r} no longer matches the file on disk "
            f"({reason}); reload the module, rebind fn=, and re-run pipe.test() so the tested "
            "callable matches the staged source."
        )
    if bound_snapshot is not None and bound_snapshot.path == resolved:
        if not bound_snapshot.matches_disk or bound_snapshot.sha256 != digest:
            raise PipelineError(
                f"Reducer file {resolved.name!r} was modified on disk after fn= was bound "
                "(bound bytes differ from current file bytes); reload the module, rebind fn=, "
                "and re-run pipe.test()."
            )
    return CallableSourceSnapshot(
        path=resolved,
        sha256=digest,
        fn_name=fn.__name__,
        code_fingerprint=_code_fingerprint(fn.__code__),
        matches_disk=True,
    )


def default_pipeline_provider_name(pipeline_name: str) -> str:
    """Derive a deterministic canonical Provider name from a Pipeline name."""
    cleaned = re.sub(r"[^a-z0-9_.-]+", "-", pipeline_name.lower()).strip(".-_")
    if not cleaned or not cleaned[0].isalpha():
        cleaned = f"p-{cleaned}" if cleaned else "pipeline-provider"
    return f"{cleaned}.provider"[:128]


@dataclass(frozen=True)
class ResolvedPipelineCode:
    """Validated local code artifact ready to become a ``ProviderCodeInput``."""

    artifact_kind: Literal["cas_python", "cas_wheel"]
    provider_name: str
    path: Path
    filename: str
    content_bytes: bytes
    source_digest: str
    function_name: str | None = None
    inferred_from_fn: bool = False
    version: str = "0.1.0"
    lock_path: Path | None = None
    lock_bytes: bytes | None = None
    lock_digest: str | None = None
    dependency_wheels: tuple[tuple[ProviderCasWheelDependencyPin, bytes], ...] = ()
    offline: bool = False
    extras: tuple[str, ...] = ()
    source_sha256: str | None = None
    wheel_source_bytes: bytes | None = None
    operation_name: str = "reduce"
    step_functions: tuple[tuple[str, str], ...] = ()


def _parse_wheel_name_version(filename: str) -> tuple[str, str]:
    from cruxible_client.authoring.pipeline import PipelineError

    match = _WHEEL_FILENAME_RE.fullmatch(filename)
    if match is None:
        raise PipelineError(f"{filename!r} is not a valid PEP 427 wheel filename.")
    dist = re.sub(r"[-_.]+", "-", match.group("dist")).lower()
    ver = match.group("ver")
    return dist, ver


def _inspect_wheel_manifest_provider(wheel_path: Path) -> tuple[str, str]:
    """Read ``(provider_id, operation_name)`` from a schema-3 wheel via bounded in-memory ZIP."""
    from pathlib import PurePosixPath

    from cruxible_client.authoring.pipeline import PipelineError
    from cruxible_client.contracts._wheel_zip import (
        index_bounded_wheel_zip,
        read_bounded_zip_member,
    )

    try:
        size = wheel_path.stat().st_size
        if size > CAS_WHEEL_MAX_BYTES:
            raise PipelineError(
                f"Wheel {wheel_path.name!r} exceeds maximum wheel size "
                f"({CAS_WHEEL_MAX_BYTES} bytes)."
            )
        with zipfile.ZipFile(wheel_path, "r") as zf:
            info_by_path = index_bounded_wheel_zip(zf)
            manifest_paths = [
                p
                for p, info in info_by_path.items()
                if not info.is_dir() and PurePosixPath(p).name == "manifest.json"
            ]
            reg_paths = [
                p
                for p, info in info_by_path.items()
                if not info.is_dir() and PurePosixPath(p).name == "registration.json"
            ]
            op_name = "reduce"
            manifest_path: str | None = None
            if reg_paths:
                reg_raw = read_bounded_zip_member(
                    zf, info_by_path[reg_paths[0]], label="registration.json"
                )
                reg = json.loads(reg_raw.decode("utf-8"))
                ops = reg.get("operations") or []
                if isinstance(ops, list) and len(ops) == 1 and isinstance(ops[0], Mapping):
                    raw_op = ops[0].get("name")
                    if isinstance(raw_op, str) and raw_op:
                        op_name = raw_op
                reg_manifest = reg.get("manifest")
                if isinstance(reg_manifest, Mapping) and isinstance(reg_manifest.get("path"), str):
                    rel = PurePosixPath(reg_manifest["path"])
                    if rel.is_absolute() or ".." in rel.parts or "\\" in reg_manifest["path"]:
                        raise ValueError(f"resource escapes package: {reg_manifest['path']}")
                    candidate = (PurePosixPath(reg_paths[0]).parent / rel).as_posix()
                    if candidate in info_by_path and not info_by_path[candidate].is_dir():
                        manifest_path = candidate
            if manifest_path is None:
                if not manifest_paths:
                    raise PipelineError(
                        f"Wheel {wheel_path.name!r} does not contain a provider manifest.json."
                    )
                manifest_path = manifest_paths[0]
            manifest_raw = read_bounded_zip_member(
                zf, info_by_path[manifest_path], label=manifest_path
            )
            manifest = json.loads(manifest_raw.decode("utf-8"))
            provider_id = str(manifest.get("provider_id") or "").strip()
            if not provider_id:
                raise PipelineError(
                    f"Wheel {wheel_path.name!r} manifest.json is missing provider_id."
                )
            return provider_id, op_name
    except PipelineError:
        raise
    except Exception as exc:
        raise PipelineError(
            f"Wheel {wheel_path.name!r} could not be inspected as a valid provider wheel: {exc}."
        ) from exc


def resolve_pipeline_code(
    pipe: Pipeline,
    *,
    code: str | Path | None = None,
    fn_name: str | None = None,
    provider_name: str | None = None,
    lock: str | Path | None = None,
    dependency_wheels: Sequence[str | Path] = (),
    wheelhouse: str | Path | None = None,
    offline: bool = False,
    extras: Sequence[str] = (),
    wheel_source: str | Path | None = None,
) -> ResolvedPipelineCode:
    """Resolve and statically validate ``code=`` (or safely infer single ``.py`` from ``fn=``)."""
    from cruxible_client.authoring.pipeline import PipelineError

    bound_snapshot: CallableSourceSnapshot | None = getattr(pipe, "_bound_fn_source", None)
    tested_snapshot: CallableSourceSnapshot | None = getattr(pipe, "_last_tested_source", None)
    pipe_steps: Mapping[str, DeriveSpec] | None = getattr(pipe, "_steps", None)
    bound_step_snapshots: Mapping[str, CallableSourceSnapshot | None] = (
        getattr(pipe, "_bound_step_sources", None) or {}
    )
    tested_step_snapshots: Mapping[str, CallableSourceSnapshot | None] = (
        getattr(pipe, "_last_tested_step_sources", None) or {}
    )

    if code is not None:
        code_path = Path(code)
        if not code_path.is_file():
            raise PipelineError(f"code={code!r} does not exist or is not a file.")
        resolved_path = code_path.resolve()
        suffix = resolved_path.suffix.lower()
        if suffix == ".py":
            raw = resolved_path.read_bytes()
            digest = sha256_bytes(raw)
            if pipe_steps:
                step_fn_pairs: list[tuple[str, str]] = []
                for step_name, step_spec in pipe_steps.items():
                    sfn = step_spec.fn
                    s_tested = tested_step_snapshots.get(step_name)
                    if s_tested is not None and s_tested.path == resolved_path:
                        if not s_tested.matches_disk or s_tested.sha256 != digest:
                            raise PipelineError(
                                f"Reducer file {resolved_path.name!r} was modified on disk after "
                                f"pipe.test() ran (step {step_name!r} tested digest differs from "
                                "current file bytes); reload the module, rebind steps=, and re-run "
                                "pipe.test() before staging so tested bytes match staged bytes."
                            )
                    s_bound = bound_step_snapshots.get(step_name)
                    if s_bound is not None and s_bound.path == resolved_path:
                        if not s_bound.matches_disk or s_bound.sha256 != digest:
                            raise PipelineError(
                                f"Reducer file {resolved_path.name!r} was modified on disk after "
                                f"step {step_name!r} was bound; reload the module, rebind steps=, "
                                "and re-run pipe.test() before staging."
                            )
                        if inspect.isfunction(sfn):
                            matches, reason = _verify_callable_matches_disk_bytes(
                                sfn, resolved_path, raw
                            )
                            if not matches:
                                raise PipelineError(
                                    f"Step {step_name!r} reducer {sfn.__name__!r} in "
                                    f"{resolved_path.name!r} no longer matches the file on disk "
                                    f"({reason}); reload the module, rebind steps=, and re-run "
                                    "pipe.test() before staging."
                                )
                    if not inspect.isfunction(sfn) or sfn.__name__ == "<lambda>":
                        raise PipelineError(
                            f"Step {step_name!r} of pipeline {pipe.name!r} must bind a named "
                            "top-level function to stage single-file '.py' code."
                        )
                    step_fn_pairs.append((step_name, sfn.__name__))
                first_fn = step_fn_pairs[0][1]
                validate_client_cas_python_source(
                    raw,
                    filename=resolved_path.name,
                    function_name=first_fn,
                    step_functions=tuple(fn_n for _s, fn_n in step_fn_pairs),
                )
                eff_provider = provider_name or default_pipeline_provider_name(pipe.name)
                return ResolvedPipelineCode(
                    artifact_kind="cas_python",
                    provider_name=eff_provider,
                    path=resolved_path,
                    filename=resolved_path.name,
                    content_bytes=raw,
                    source_digest=digest,
                    function_name=first_fn,
                    inferred_from_fn=False,
                    operation_name=step_fn_pairs[0][0],
                    step_functions=tuple(step_fn_pairs),
                )
            if tested_snapshot is not None and tested_snapshot.path == resolved_path:
                if not tested_snapshot.matches_disk or tested_snapshot.sha256 != digest:
                    raise PipelineError(
                        f"Reducer file {resolved_path.name!r} was modified on disk after "
                        "pipe.test() ran (tested digest differs from current file bytes); "
                        "reload the module, rebind fn=, and re-run pipe.test() before staging "
                        "so tested bytes match staged bytes."
                    )
            if bound_snapshot is not None and bound_snapshot.path == resolved_path:
                if not bound_snapshot.matches_disk or bound_snapshot.sha256 != digest:
                    raise PipelineError(
                        f"Reducer file {resolved_path.name!r} was modified on disk after fn= "
                        "was bound; reload the module, rebind fn=, and re-run pipe.test() "
                        "before staging."
                    )
                if pipe._fn is not None and inspect.isfunction(pipe._fn):  # noqa: SLF001
                    matches, reason = _verify_callable_matches_disk_bytes(
                        pipe._fn,  # noqa: SLF001
                        resolved_path,
                        raw,
                    )
                    if not matches:
                        raise PipelineError(
                            f"Reducer {pipe._fn.__name__!r} in {resolved_path.name!r} no longer "  # noqa: SLF001
                            f"matches the file on disk ({reason}); reload the module, rebind fn=, "
                            "and re-run pipe.test() before staging."
                        )
            default_fn = fn_name
            if default_fn is None and pipe._fn is not None and inspect.isfunction(pipe._fn):  # noqa: SLF001
                if pipe._fn.__name__ != "<lambda>":  # noqa: SLF001
                    default_fn = pipe._fn.__name__  # noqa: SLF001
            resolved_fn = validate_client_cas_python_source(
                raw,
                filename=resolved_path.name,
                function_name=default_fn,
            )
            eff_provider = provider_name or default_pipeline_provider_name(pipe.name)
            return ResolvedPipelineCode(
                artifact_kind="cas_python",
                provider_name=eff_provider,
                path=resolved_path,
                filename=resolved_path.name,
                content_bytes=raw,
                source_digest=digest,
                function_name=resolved_fn,
                inferred_from_fn=False,
                operation_name="reduce",
            )
        if suffix == ".whl":
            raw = resolved_path.read_bytes()
            if not raw or len(raw) > CAS_WHEEL_MAX_BYTES:
                raise PipelineError(
                    f"Wheel {resolved_path.name!r} has invalid size ({len(raw)} bytes)."
                )
            _dist_name, dist_ver = _parse_wheel_name_version(resolved_path.name)
            wheel_provider_id, wheel_op_name = _inspect_wheel_manifest_provider(resolved_path)
            eff_provider = provider_name or wheel_provider_id
            if eff_provider != wheel_provider_id:
                raise PipelineError(
                    f"Wheel {resolved_path.name!r} declares provider_id={wheel_provider_id!r}, "
                    f"which disagrees with provider_name={eff_provider!r}."
                )
            lock_path_obj: Path | None = None
            lock_bytes: bytes | None = None
            lock_digest: str | None = None
            if lock is not None:
                lock_path_obj = Path(lock).resolve()
                if not lock_path_obj.is_file():
                    raise PipelineError(f"lock={lock!r} does not exist or is not a file.")
                lock_bytes = lock_path_obj.read_bytes()
                lock_digest = sha256_bytes(lock_bytes)

            dep_paths: list[Path] = [Path(p).resolve() for p in dependency_wheels]
            if wheelhouse is not None:
                wh_dir = Path(wheelhouse).resolve()
                if not wh_dir.is_dir():
                    raise PipelineError(f"wheelhouse={wheelhouse!r} is not a directory.")
                for whl in sorted(wh_dir.glob("*.whl")):
                    if whl.resolve() != resolved_path and whl.resolve() not in dep_paths:
                        dep_paths.append(whl.resolve())
            dep_pins: list[tuple[ProviderCasWheelDependencyPin, bytes]] = []
            seen_dep_names: set[str] = set()
            for dp in dep_paths:
                if not dp.is_file():
                    raise PipelineError(f"dependency wheel {str(dp)!r} does not exist.")
                if dp.name in seen_dep_names:
                    continue
                seen_dep_names.add(dp.name)
                dep_dist, dep_ver = _parse_wheel_name_version(dp.name)
                dep_raw = dp.read_bytes()
                dep_pins.append(
                    (
                        ProviderCasWheelDependencyPin(
                            name=dep_dist,
                            version=dep_ver,
                            filename=dp.name,
                            sha256=sha256_bytes(dep_raw),
                        ),
                        dep_raw,
                    )
                )
            src_sha: str | None = None
            src_bytes: bytes | None = None
            if wheel_source is not None:
                ws_path = Path(wheel_source).resolve()
                if not ws_path.is_file():
                    raise PipelineError(f"wheel_source={wheel_source!r} does not exist.")
                src_bytes = ws_path.read_bytes()
                src_sha = sha256_bytes(src_bytes)

            return ResolvedPipelineCode(
                artifact_kind="cas_wheel",
                provider_name=eff_provider,
                path=resolved_path,
                filename=resolved_path.name,
                content_bytes=raw,
                source_digest=sha256_bytes(raw),
                function_name=None,
                inferred_from_fn=False,
                version=dist_ver,
                lock_path=lock_path_obj,
                lock_bytes=lock_bytes,
                lock_digest=lock_digest,
                dependency_wheels=tuple(dep_pins),
                offline=offline,
                extras=tuple(extras),
                source_sha256=src_sha,
                wheel_source_bytes=src_bytes,
                operation_name=wheel_op_name,
            )
        raise PipelineError(
            f"Unsupported code artifact extension {suffix!r} on {resolved_path.name!r}; "
            "expected a single '.py' file or a '.whl' package."
        )

    # Default safe inference from pipe._steps (multi-step composable reducers in one .py file).
    if pipe_steps:
        step_paths: dict[str, Path] = {}
        step_fn_pairs = []
        for step_name, step_spec in pipe_steps.items():
            sfn = step_spec.fn
            if not inspect.isfunction(sfn):
                raise PipelineError(
                    f"Cannot infer code= for pipeline {pipe.name!r} step {step_name!r} from "
                    f"non-function callable {type(sfn).__name__!r}; pass explicit code=Path(...)."
                )
            if sfn.__name__ == "<lambda>":
                raise PipelineError(
                    f"Cannot infer code= for pipeline {pipe.name!r} step {step_name!r} from a "
                    "lambda function; define named top-level reducer functions in a single '.py' "
                    "file or pass explicit code=Path(...)."
                )
            if sfn.__closure__:
                raise PipelineError(
                    f"Cannot infer code= for pipeline {pipe.name!r} step {step_name!r} from "
                    f"closure {sfn.__qualname__!r} (captures enclosing variables); define "
                    "top-level functions in a single '.py' file or pass explicit code=Path(...)."
                )
            if "<locals>" in (sfn.__qualname__ or "") or sfn.__qualname__ != sfn.__name__:
                raise PipelineError(
                    f"Cannot infer code= for pipeline {pipe.name!r} step {step_name!r} from "
                    f"non-top-level callable {sfn.__qualname__!r}; move it to module top level "
                    "or pass explicit code=Path(...)."
                )
            try:
                s_file = inspect.getsourcefile(sfn)
            except (TypeError, OSError) as exc:
                raise PipelineError(
                    f"Cannot infer source file for step {step_name!r} reducer "
                    f"{sfn.__qualname__!r}: {exc}; pass explicit code=Path(...)."
                ) from exc
            if not s_file or not Path(s_file).is_file():
                raise PipelineError(
                    f"Cannot infer source file on disk for step {step_name!r} reducer "
                    f"{sfn.__qualname__!r}; save all step functions in one '.py' file or pass "
                    "explicit code=Path(...)."
                )
            step_paths[step_name] = Path(s_file).resolve()
            step_fn_pairs.append((step_name, sfn.__name__))
        unique_paths = sorted(set(step_paths.values()), key=lambda p: str(p))
        if len(unique_paths) != 1:
            shown = ", ".join(p.name for p in unique_paths)
            raise PipelineError(
                f"Cannot infer single-file code= for pipeline {pipe.name!r} because step "
                f"functions span multiple files ({shown}); move all step functions into one "
                "'.py' file or package them as a wheel and pass code=Path('...whl')."
            )
        resolved_path = unique_paths[0]
        raw = resolved_path.read_bytes()
        digest = sha256_bytes(raw)
        for step_name, step_spec in pipe_steps.items():
            sfn = step_spec.fn
            sfn_fp = _code_fingerprint(sfn.__code__)
            s_tested = tested_step_snapshots.get(step_name)
            if s_tested is not None:
                if (
                    not s_tested.matches_disk
                    or s_tested.path != resolved_path
                    or s_tested.sha256 != digest
                    or s_tested.code_fingerprint != sfn_fp
                ):
                    raise PipelineError(
                        f"Reducer file {resolved_path.name!r} was modified on disk after "
                        f"pipe.test() ran (step {step_name!r} tested bytes differ from current "
                        "file bytes); reload the module, rebind steps=, and re-run pipe.test() "
                        "before staging so tested bytes match staged bytes."
                    )
            s_bound = bound_step_snapshots.get(step_name)
            if s_bound is not None:
                if (
                    not s_bound.matches_disk
                    or s_bound.path != resolved_path
                    or s_bound.sha256 != digest
                ):
                    raise PipelineError(
                        f"Reducer file {resolved_path.name!r} was modified on disk after step "
                        f"{step_name!r} was bound; reload the module, rebind steps=, and re-run "
                        "pipe.test() before staging."
                    )
            matches, reason = _verify_callable_matches_disk_bytes(sfn, resolved_path, raw)
            if not matches:
                raise PipelineError(
                    f"Step {step_name!r} reducer {sfn.__name__!r} in {resolved_path.name!r} no "
                    f"longer matches the file on disk ({reason}); reload the module, rebind "
                    "steps=, and re-run pipe.test() before staging."
                )
        first_fn = step_fn_pairs[0][1]
        validate_client_cas_python_source(
            raw,
            filename=resolved_path.name,
            function_name=first_fn,
            step_functions=tuple(fn_n for _s, fn_n in step_fn_pairs),
        )
        eff_provider = provider_name or default_pipeline_provider_name(pipe.name)
        return ResolvedPipelineCode(
            artifact_kind="cas_python",
            provider_name=eff_provider,
            path=resolved_path,
            filename=resolved_path.name,
            content_bytes=raw,
            source_digest=digest,
            function_name=first_fn,
            inferred_from_fn=True,
            operation_name=step_fn_pairs[0][0],
            step_functions=tuple(step_fn_pairs),
        )

    # Default safe inference from pipe._fn (gen 566 polish).
    fn = pipe._fn  # noqa: SLF001
    if fn is None:
        raise PipelineError(
            f"Pipeline {pipe.name!r} has no bound fn= or steps=; pass code=Path(...) or "
            "provider= / bindings= when staging a bound Line."
        )
    if not inspect.isfunction(fn):
        raise PipelineError(
            f"Cannot infer code= for pipeline {pipe.name!r} from non-function callable "
            f"{type(fn).__name__!r}; pass explicit code=Path(...)."
        )
    if fn.__name__ == "<lambda>":
        raise PipelineError(
            f"Cannot infer code= for pipeline {pipe.name!r} from a lambda function; define a "
            "named top-level reducer function in a single '.py' file or pass explicit "
            "code=Path(...)."
        )
    if fn.__closure__:
        raise PipelineError(
            f"Cannot infer code= for pipeline {pipe.name!r} from closure {fn.__qualname__!r} "
            "(captures enclosing variables); define a top-level function in a single '.py' file "
            "or pass explicit code=Path(...)."
        )
    if "<locals>" in (fn.__qualname__ or ""):
        raise PipelineError(
            f"Cannot infer code= for pipeline {pipe.name!r} from nested local function "
            f"{fn.__qualname__!r}; move it to module top level or pass explicit code=Path(...)."
        )
    if fn.__qualname__ != fn.__name__:
        raise PipelineError(
            f"Cannot infer code= for pipeline {pipe.name!r} from non-top-level callable "
            f"{fn.__qualname__!r}; move it to module top level or pass explicit code=Path(...)."
        )
    try:
        src_file = inspect.getsourcefile(fn)
    except (TypeError, OSError) as exc:
        raise PipelineError(
            f"Cannot infer source file for reducer {fn.__qualname__!r}: {exc}; pass explicit "
            "code=Path(...)."
        ) from exc
    if not src_file or not Path(src_file).is_file():
        raise PipelineError(
            f"Cannot infer source file on disk for reducer {fn.__qualname__!r} "
            "(interactive/dynamic code has no backing '.py' file); save it to a '.py' file or "
            "pass explicit code=Path(...)."
        )
    resolved_path = Path(src_file).resolve()
    raw = resolved_path.read_bytes()
    digest = sha256_bytes(raw)
    fn_fp = _code_fingerprint(fn.__code__)
    if tested_snapshot is not None:
        if (
            not tested_snapshot.matches_disk
            or tested_snapshot.path != resolved_path
            or tested_snapshot.sha256 != digest
            or tested_snapshot.code_fingerprint != fn_fp
        ):
            raise PipelineError(
                f"Reducer file {resolved_path.name!r} was modified on disk after pipe.test() ran "
                "(tested bytes differ from current file bytes); reload the module, rebind fn=, "
                "and re-run pipe.test() before staging so tested bytes match staged bytes."
            )
    if bound_snapshot is not None:
        if (
            not bound_snapshot.matches_disk
            or bound_snapshot.path != resolved_path
            or bound_snapshot.sha256 != digest
        ):
            raise PipelineError(
                f"Reducer file {resolved_path.name!r} was modified on disk after fn= was bound "
                "(bound bytes differ from current file bytes); reload the module, rebind fn=, "
                "and re-run pipe.test() before staging."
            )
    matches, reason = _verify_callable_matches_disk_bytes(fn, resolved_path, raw)
    if not matches:
        raise PipelineError(
            f"Reducer {fn.__name__!r} in {resolved_path.name!r} no longer matches the file on "
            f"disk ({reason}); reload the module, rebind fn=, and re-run pipe.test() before "
            "staging."
        )
    resolved_fn = validate_client_cas_python_source(
        raw,
        filename=resolved_path.name,
        function_name=fn_name or fn.__name__,
    )
    eff_provider = provider_name or default_pipeline_provider_name(pipe.name)
    return ResolvedPipelineCode(
        artifact_kind="cas_python",
        provider_name=eff_provider,
        path=resolved_path,
        filename=resolved_path.name,
        content_bytes=raw,
        source_digest=digest,
        function_name=resolved_fn,
        inferred_from_fn=True,
        operation_name="reduce",
    )


def build_provider_code_input(
    cx: Cruxible,
    resolved: ResolvedPipelineCode,
    *,
    compiled_defs: Sequence[WriteDefinitionInput],
    pipe: Pipeline,
    dry_run: bool,
) -> ProviderCodeInput:
    """Build a ``ProviderCodeInput`` (uploading to CAS only when ``dry_run=False``)."""
    from cruxible_client.contracts.authoring.inputs import (
        CapabilityInput,
        CaptureContractInput,
    )

    if resolved.artifact_kind == "cas_python":
        from cruxible_client.authoring.pipeline import (
            FilePipelineInput,
            SourcePipelineInput,
        )

        file_schemas_by_input: dict[str, dict[str, Any]] = {
            inp.name: dict(inp.file_input_schema)
            for inp in pipe.inputs
            if isinstance(inp, FilePipelineInput) and inp.file_input_schema is not None
        }
        synth = pipe._last_synth or pipe._cached_synth  # noqa: SLF001
        if resolved.step_functions and synth is not None and synth.step_specs:
            step_fn_map = dict(resolved.step_functions)
            refusal_map_all: dict[str, str] = {}
            absorbable_all: tuple[str, ...] = ()
            if synth.plan.refusal_contract is not None:
                for r in pipe.refusals:
                    refusal_map_all[r.code] = synth.plan.refusal_contract
                absorbable_all = tuple(
                    sorted(
                        {
                            r.code
                            for r in pipe.refusals
                            if r.absorbable and r.code in refusal_map_all
                        },
                        key=str.encode,
                    )
                )
            step_bindings: list[PipelineCasStepBindingMeta] = []
            for sinfo in synth.step_specs:
                fn_n = step_fn_map[sinfo.step_name]
                step_file_schemas: dict[str, dict[str, Any]] = {}
                for p_name, up_name in pipe._step_wirings.get(sinfo.step_name, ()):  # noqa: SLF001
                    if up_name in file_schemas_by_input:
                        step_file_schemas[p_name] = file_schemas_by_input[up_name]
                step_bindings.append(
                    PipelineCasStepBindingMeta(
                        step_name=sinfo.step_name,
                        function_name=fn_n,
                        operation_name=sinfo.step_name,
                        serves=(sinfo.capability_name,),
                        input_contract=sinfo.input_contract,
                        output_contract=sinfo.output_contract,
                        out_capture_field="reduced",
                        record_sets=sinfo.record_sets,
                        capture_inputs=sinfo.capture_inputs,
                        step_capture_inputs=sinfo.step_capture_inputs,
                        optional_files=sinfo.optional_files,
                        observed_at_field=sinfo.observed_at_field,
                        item_holds=sinfo.item_holds,
                        is_intermediate=sinfo.is_intermediate,
                        refusals=refusal_map_all,
                        absorbable_refusals=absorbable_all,
                        description=sinfo.description,
                        file_input_schemas=step_file_schemas,
                    )
                )
            first_step = step_bindings[0]
            inline_b64: str | None = None
            if dry_run:
                inline_b64 = base64.b64encode(resolved.content_bytes).decode("ascii")
            else:
                cx._client.store_body(cx._instance_id, resolved.content_bytes)  # noqa: SLF001
            return ProviderCodeInput(
                kind="provider_code",
                provider_name=resolved.provider_name,
                artifact_kind="cas_python",
                source_digest=resolved.source_digest,
                filename=resolved.filename,
                version=resolved.version,
                pipeline_binding=PipelineCasBindingMeta(
                    function_name=first_step.function_name,
                    operation_name=first_step.operation_name,
                    serves=first_step.serves,
                    input_contract=first_step.input_contract,
                    output_contract=first_step.output_contract,
                    out_capture_field=first_step.out_capture_field,
                    record_sets=first_step.record_sets,
                    capture_inputs=first_step.capture_inputs,
                    optional_files=first_step.optional_files,
                    observed_at_field=first_step.observed_at_field,
                    item_holds=first_step.item_holds,
                    refusals=refusal_map_all,
                    absorbable_refusals=absorbable_all,
                    description=pipe.description,
                    steps=resolved.step_functions,
                    step_bindings=tuple(step_bindings),
                ),
                inline_content_base64=inline_b64,
            )

        cap_name = f"{pipe.name}.reduce"
        in_contract = f"{pipe.name}.in@1"
        out_contract = f"{pipe.name}.out@1"
        record_sets: tuple[str, ...] = tuple(rs_name for rs_name, _ in pipe.outputs)
        for defn in compiled_defs:
            if isinstance(defn, CapabilityInput):
                cap_name = defn.name
                in_contract = defn.in_
                out_contract = defn.out
            elif isinstance(defn, CaptureContractInput):
                cc = defn.capture_contract
                if getattr(cc, "layout", None) is not None and cc.layout and cc.layout.records:
                    record_sets = tuple(cc.layout.records.keys())

        capture_inputs = tuple(
            sorted(
                inp.name
                for inp in pipe.inputs
                if isinstance(inp, (FilePipelineInput, SourcePipelineInput))
            )
        )
        optional_files = tuple(
            sorted(
                inp.name
                for inp in pipe.inputs
                if isinstance(inp, FilePipelineInput) and inp.optional
            )
        )
        if synth is not None:
            cap_name = synth.plan.capability_name
            in_contract = synth.plan.input_contract
            out_contract = synth.plan.output_contract
        obs_field = (
            synth.reducer_metadata.get("observed_at_field")
            if synth is not None and isinstance(synth.reducer_metadata, Mapping)
            else None
        )
        item_holds = bool(
            synth is not None
            and isinstance(synth.reducer_metadata, Mapping)
            and synth.reducer_metadata.get("item_holds") is True
        )
        refusal_map: dict[str, str] = {}
        absorbable_refusals: tuple[str, ...] = ()
        if synth is not None and synth.plan.refusal_contract is not None:
            for r in pipe.refusals:
                refusal_map[r.code] = synth.plan.refusal_contract
            absorbable_refusals = tuple(
                sorted(
                    {r.code for r in pipe.refusals if r.absorbable and r.code in refusal_map},
                    key=str.encode,
                )
            )

        inline_b64 = None
        if dry_run:
            inline_b64 = base64.b64encode(resolved.content_bytes).decode("ascii")
        else:
            cx._client.store_body(cx._instance_id, resolved.content_bytes)  # noqa: SLF001

        assert resolved.function_name is not None
        return ProviderCodeInput(
            kind="provider_code",
            provider_name=resolved.provider_name,
            artifact_kind="cas_python",
            source_digest=resolved.source_digest,
            filename=resolved.filename,
            version=resolved.version,
            pipeline_binding=PipelineCasBindingMeta(
                function_name=resolved.function_name,
                operation_name=resolved.operation_name,
                serves=(cap_name,),
                input_contract=in_contract,
                output_contract=out_contract,
                out_capture_field="reduced",
                record_sets=record_sets,
                capture_inputs=capture_inputs,
                optional_files=optional_files,
                observed_at_field=str(obs_field) if isinstance(obs_field, str) else None,
                item_holds=item_holds,
                refusals=refusal_map,
                absorbable_refusals=absorbable_refusals,
                description=pipe.description,
                file_input_schemas=file_schemas_by_input,
            ),
            inline_content_base64=inline_b64,
        )

    # cas_wheel path
    inline_wheel: str | None = None
    inline_lock: str | None = None
    inline_deps: dict[str, str] = {}
    if dry_run:
        inline_wheel = base64.b64encode(resolved.content_bytes).decode("ascii")
        if resolved.lock_bytes is not None:
            inline_lock = base64.b64encode(resolved.lock_bytes).decode("ascii")
        for dep_pin, dep_raw in resolved.dependency_wheels:
            inline_deps[dep_pin.sha256] = base64.b64encode(dep_raw).decode("ascii")
    else:
        cx._client.store_body(cx._instance_id, resolved.content_bytes)  # noqa: SLF001
        if resolved.lock_bytes is not None:
            cx._client.store_body(cx._instance_id, resolved.lock_bytes)  # noqa: SLF001
        for _dep_pin, dep_raw in resolved.dependency_wheels:
            cx._client.store_body(cx._instance_id, dep_raw)  # noqa: SLF001
        if resolved.wheel_source_bytes is not None:
            cx._client.store_body(cx._instance_id, resolved.wheel_source_bytes)  # noqa: SLF001

    return ProviderCodeInput(
        kind="provider_code",
        provider_name=resolved.provider_name,
        artifact_kind="cas_wheel",
        source_digest=resolved.source_digest,
        filename=resolved.filename,
        version=resolved.version,
        lock_digest=resolved.lock_digest,
        dependency_wheels=tuple(pin for pin, _ in resolved.dependency_wheels),
        offline=resolved.offline,
        extras=resolved.extras,
        source_sha256=resolved.source_sha256,
        inline_content_base64=inline_wheel,
        inline_lock_base64=inline_lock,
        inline_dependency_base64=inline_deps,
    )


# -- non-mutating Line grant preview & overlapping mandate detection -------------------------


@dataclass(frozen=True)
class OverlappingMandateInfo:
    """An existing accepted Mandate overlapping a previewed Line grant."""

    mandate_name: str
    line_name: str
    grants: Literal["propose", "settle"]
    state: str
    expires_at: datetime | None
    overlapping_predicates: tuple[str, ...]
    same_line: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "mandate_name": self.mandate_name,
            "line_name": self.line_name,
            "grants": self.grants,
            "state": self.state,
            "expires_at": None if self.expires_at is None else self.expires_at.isoformat(),
            "overlapping_predicates": list(self.overlapping_predicates),
            "same_line": self.same_line,
        }


@dataclass(frozen=True)
class LineGrantDelta:
    """One authority, expiry, scope, or creation delta relative to a prior Mandate."""

    field: str
    before: Any
    after: Any

    def to_dict(self) -> dict[str, Any]:
        return {
            "field": self.field,
            "before": self.before,
            "after": self.after,
        }


@dataclass(frozen=True)
class LineGrantPreview:
    """Non-mutating preview of a staged Line's effective grant, targets, expiry, and overlaps."""

    line_name: str
    mandate_name: str | None
    action: Literal["created", "revised", "retired", "none"]
    mandate: Literal["propose", "settle", "none"]
    max_authority: Literal["observe", "propose", "settle"]
    targets: tuple[str, ...]
    predicates: tuple[str, ...]
    namespace: tuple[str, ...]
    scope: tuple[dict[str, Any], ...]
    subject_creation: tuple[str, ...]
    expires: str | None
    expires_at: datetime | None
    valid_from: datetime | None
    requires_admin: bool
    code_source: str | None = None
    source_digest: str | None = None
    wheel_digest: str | None = None
    attribution: dict[str, Literal["explicit", "defaulted", "inferred", "inherited"]] = field(
        default_factory=dict
    )
    overlapping_mandates: tuple[OverlappingMandateInfo, ...] = ()
    deltas: tuple[LineGrantDelta, ...] = ()
    # The bound Provider artifact pin, distinct from its source, wheel and build key.
    provider_digest: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "line_name": self.line_name,
            "mandate_name": self.mandate_name,
            "action": self.action,
            "mandate": self.mandate,
            "max_authority": self.max_authority,
            "targets": list(self.targets),
            "predicates": list(self.predicates),
            "namespace": list(self.namespace),
            "scope": list(self.scope),
            "subject_creation": list(self.subject_creation),
            "expires": self.expires,
            "expires_at": None if self.expires_at is None else self.expires_at.isoformat(),
            "valid_from": None if self.valid_from is None else self.valid_from.isoformat(),
            "requires_admin": self.requires_admin,
            "code_source": self.code_source,
            "source_digest": self.source_digest,
            "wheel_digest": self.wheel_digest,
            "provider_digest": self.provider_digest,
            "attribution": dict(self.attribution),
            "overlapping_mandates": [item.to_dict() for item in self.overlapping_mandates],
            "deltas": [item.to_dict() for item in self.deltas],
        }

    def __str__(self) -> str:
        parts = [
            f"Line:{self.line_name}",
            f"mandate={self.mandate}",
            f"max_authority={self.max_authority}",
        ]
        if self.expires:
            parts.append(f"expires={self.expires}")
        elif self.expires_at is not None:
            parts.append(f"expires_at={self.expires_at.isoformat()}")
        if self.requires_admin:
            parts.append("[ADMIN REQUIRED]")
        if self.overlapping_mandates:
            parts.append(f"overlaps={len(self.overlapping_mandates)}")
        if self.deltas:
            parts.append(f"deltas={len(self.deltas)}")
        return "LineGrantPreview(" + " ".join(parts) + ")"


def discover_overlapping_mandates(
    cx: Cruxible,
    *,
    line_name: str,
    target_predicates: Sequence[str],
    coordinate: Any,
) -> tuple[tuple[OverlappingMandateInfo, ...], Any | None]:
    """Inspect accepted Mandates overlapping ``line_name`` or ``target_predicates`` (read-only).

    Returns ``(overlapping_mandates, existing_mandate_for_line_or_none)``.
    """
    from cruxible_client.contracts import ORIENT_MAX_LIMIT
    from cruxible_client.contracts.get_reads import GetRequest
    from cruxible_client.contracts.procedure_mandates import ProcedureMandate

    pred_set = set(target_predicates)
    overlaps: list[OverlappingMandateInfo] = []
    same_line_mandate: ProcedureMandate | None = None
    same_line_name: str | None = None
    cursor: str | None = None
    while True:
        page = cx._client.orient(  # noqa: SLF001
            cx._instance_id,  # noqa: SLF001
            section="mandates",
            limit=ORIENT_MAX_LIMIT,
            cursor=cursor,
            at=coordinate,
            surface="sdk",
        )
        for row in page.mandates or ():
            if row.state == "retired":
                continue
            m_name = row.mandate.removeprefix("ProcedureMandate:")
            m_line = row.line.removeprefix("Line:")
            m_preds = tuple(
                sorted({item.claim_type.removeprefix("ClaimType:") for item in row.scope})
            )
            shared = tuple(sorted(pred_set & set(m_preds)))
            same_line = m_line == line_name
            if same_line and same_line_name is None:
                same_line_name = m_name
            if same_line or shared:
                overlaps.append(
                    OverlappingMandateInfo(
                        mandate_name=m_name,
                        line_name=m_line,
                        grants=row.grants,
                        state=row.state,
                        expires_at=row.expires_at,
                        overlapping_predicates=shared,
                        same_line=same_line,
                    )
                )
        if not page.truncated or page.next_cursor is None:
            break
        cursor = page.next_cursor

    if same_line_name is not None:
        try:
            got = cx._client.get(  # noqa: SLF001
                cx._instance_id,  # noqa: SLF001
                request=GetRequest(
                    ref=f"ProcedureMandate:{same_line_name}",
                    detail="proof",
                    at=coordinate.git_oid,
                    surface="sdk",
                ),
            )
            proof = got.proof
            env = proof.get("envelope") if isinstance(proof, Mapping) else None
            if isinstance(env, Mapping):
                same_line_mandate = ProcedureMandate.model_validate(env)
        except Exception:
            same_line_mandate = None
    return tuple(overlaps), same_line_mandate


def build_line_grant_preview(
    cx: Cruxible,
    *,
    pipe: Pipeline,
    compiled_defs: Sequence[WriteDefinitionInput],
    line_name: str,
    explicit_mandate: Literal["propose", "settle", "none"] | None,
    explicit_expires: Any,
    explicit_valid_from: Any = None,
    explicit_scope: Any,
    explicit_allow_create: Any,
    resolved_code: ResolvedPipelineCode | None,
    coordinate: Any,
    now: datetime | None = None,
) -> LineGrantPreview | None:
    """Compute a non-mutating ``LineGrantPreview`` from compiled pipeline definitions."""
    from cruxible_client.authoring.pipeline import PipelineError
    from cruxible_client.contracts.authoring.inputs import (
        LineInput,
        ProcedureMandateInput,
    )

    line_inp = next(
        (d for d in compiled_defs if isinstance(d, LineInput) and d.name == line_name),
        next((d for d in compiled_defs if isinstance(d, LineInput)), None),
    )
    if line_inp is None:
        return None
    eff_line = line_inp.name
    mandate_inps = [d for d in compiled_defs if isinstance(d, ProcedureMandateInput)]
    active_mandate = next(
        (m for m in mandate_inps if not m.retire and m.line_name == eff_line),
        None,
    )

    targets = tuple(sorted({target.subject_kind for _, target in pipe.outputs}))
    predicates = tuple(sorted({f.predicate for _, target in pipe.outputs for f in target.fields}))
    overlaps, prior_mandate = discover_overlapping_mandates(
        cx,
        line_name=eff_line,
        target_predicates=predicates,
        coordinate=coordinate,
    )
    same_line_mandate_names = {o.mandate_name for o in overlaps if o.same_line}
    if prior_mandate is not None:
        same_line_mandate_names.add(prior_mandate.identity.name)
    retired_mandate = next(
        (
            m
            for m in mandate_inps
            if m.retire
            and (
                m.line_name == eff_line
                or m.name in same_line_mandate_names
                or (
                    m.line_name is None
                    and not same_line_mandate_names
                    and m.name == f"{eff_line}.mandate"
                )
            )
        ),
        None,
    )

    eff_max_authority: Literal["observe", "propose", "settle"] = line_inp.max_authority or "propose"
    eff_now = cx._clock() if now is None else now  # noqa: SLF001
    code_wheel_digest = (
        resolved_code.source_digest
        if resolved_code is not None and resolved_code.artifact_kind == "cas_wheel"
        else None
    )
    code_source_digest = (
        None
        if resolved_code is None
        else (
            resolved_code.source_sha256
            if resolved_code.artifact_kind == "cas_wheel"
            else resolved_code.source_digest
        )
    )
    if active_mandate is None:
        action: Literal["created", "revised", "retired", "none"] = (
            "retired" if retired_mandate is not None else "none"
        )
        return LineGrantPreview(
            line_name=eff_line,
            mandate_name=None if retired_mandate is None else retired_mandate.name,
            action=action,
            mandate="none",
            max_authority=eff_max_authority,
            targets=targets,
            predicates=predicates,
            namespace=(),
            scope=(),
            subject_creation=(),
            expires=None,
            expires_at=None,
            valid_from=None,
            requires_admin=resolved_code is not None,
            code_source=None if resolved_code is None else resolved_code.filename,
            source_digest=code_source_digest,
            wheel_digest=code_wheel_digest,
            attribution={
                "mandate": "explicit" if explicit_mandate == "none" else "defaulted",
                "max_authority": "inferred",
            },
            overlapping_mandates=overlaps,
            deltas=(
                (LineGrantDelta(field="grants", before=prior_mandate.grants, after="none"),)
                if prior_mandate is not None
                else ()
            ),
        )

    eff_expires_str = (
        None
        if active_mandate.expires is None
        else normalize_expires_shorthand(active_mandate.expires)
    )
    try:
        eff_valid_from, eff_expires_at = resolve_mandate_validity_window(
            intent_time=eff_now,
            valid_from=active_mandate.valid_from,
            expires=eff_expires_str,
            expires_at=active_mandate.expires_at,
        )
    except ValueError as exc:
        raise PipelineError(f"mandate validity window is invalid: {exc}") from exc
    if eff_expires_at <= eff_valid_from:
        raise PipelineError(
            f"mandate expires_at {eff_expires_at.isoformat()} must be later than "
            f"valid_from {eff_valid_from.isoformat()}."
        )
    from cruxible_client.authoring.resolved_output import _mandate_deltas, _summarize_mandate_scope

    scope_dicts = _summarize_mandate_scope(active_mandate)
    ns = tuple(sorted(set(active_mandate.namespace or ()), key=str.encode))
    subj_create = tuple(sorted(set(active_mandate.subject_creation or ()), key=str.encode))
    eff_grants: Literal["propose", "settle"] = active_mandate.grants or "propose"

    is_revision = prior_mandate is not None and prior_mandate.identity.name == active_mandate.name
    prior_scope = (
        _summarize_mandate_scope(prior_mandate)
        if (is_revision and prior_mandate is not None)
        else None
    )
    grant_action: Literal["created", "revised"] = "revised" if is_revision else "created"

    attribution: dict[str, Literal["explicit", "defaulted", "inferred", "inherited"]] = {
        "grants": (
            "explicit"
            if explicit_mandate is not None
            else (
                "inherited"
                if (
                    is_revision and prior_mandate is not None and prior_mandate.grants == eff_grants
                )
                else "defaulted"
            )
        ),
        "max_authority": (
            "explicit"
            if explicit_mandate is not None
            else ("inherited" if is_revision else "defaulted")
        ),
        "valid_from": (
            "explicit"
            if explicit_valid_from is not None
            else (
                "inherited"
                if (
                    is_revision
                    and prior_mandate is not None
                    and prior_mandate.valid_from == eff_valid_from
                )
                else "defaulted"
            )
        ),
        "expires": (
            "explicit"
            if explicit_expires is not None
            else (
                "inherited"
                if (
                    is_revision
                    and prior_mandate is not None
                    and prior_mandate.expires_at == eff_expires_at
                )
                else "defaulted"
            )
        ),
        "scope": (
            "explicit"
            if explicit_scope is not None
            else ("inherited" if (is_revision and prior_scope == scope_dicts) else "inferred")
        ),
        "subject_creation": (
            "explicit"
            if explicit_allow_create is not None
            else (
                "inherited"
                if (
                    is_revision
                    and prior_mandate is not None
                    and prior_mandate.subject_creation == subj_create
                )
                else "inferred"
            )
        ),
        "namespace": (
            "explicit"
            if explicit_allow_create is not None
            else (
                "inherited"
                if (is_revision and prior_mandate is not None and prior_mandate.namespace == ns)
                else "inferred"
            )
        ),
    }
    if resolved_code is not None:
        attribution["code"] = "inferred" if resolved_code.inferred_from_fn else "explicit"

    deltas: list[LineGrantDelta] = []
    for change in _mandate_deltas(
        prior_mandate,
        active_mandate,
        valid_from=eff_valid_from,
        expires_at=eff_expires_at,
        scope=scope_dicts,
    ):
        deltas.append(LineGrantDelta(field=change.field, before=change.before, after=change.after))
        if change.field == "scope":
            # Preserve the short grant-view index as well as same-predicate policy edits.
            old_preds = tuple(sorted({item["claim_type"] for item in change.before}))
            new_preds = tuple(sorted({item["claim_type"] for item in change.after}))
            if old_preds != new_preds:
                deltas.append(
                    LineGrantDelta(field="scope_predicates", before=old_preds, after=new_preds)
                )

    return LineGrantPreview(
        line_name=eff_line,
        mandate_name=active_mandate.name,
        action=grant_action,
        mandate=eff_grants,
        max_authority=eff_max_authority,
        targets=targets,
        predicates=predicates,
        namespace=ns,
        scope=scope_dicts,
        subject_creation=subj_create,
        expires=eff_expires_str,
        expires_at=eff_expires_at,
        valid_from=eff_valid_from,
        requires_admin=resolved_code is not None,
        code_source=None if resolved_code is None else resolved_code.filename,
        source_digest=code_source_digest,
        wheel_digest=code_wheel_digest,
        attribution=attribution,
        overlapping_mandates=overlaps,
        deltas=tuple(deltas),
    )


__all__ = [
    "ALLOWED_CAS_PYTHON_ROOT_MODULES",
    "CAS_PYTHON_MAX_BYTES",
    "CAS_WHEEL_MAX_BYTES",
    "CallableSourceSnapshot",
    "Derive",
    "DeriveSpec",
    "Emit",
    "EmitSpec",
    "LineGrantDelta",
    "LineGrantPreview",
    "OverlappingMandateInfo",
    "Read",
    "ResolvedPipelineCode",
    "build_line_grant_preview",
    "build_provider_code_input",
    "compute_expires_at",
    "current_tx_pending_definitions",
    "default_pipeline_provider_name",
    "discover_overlapping_mandates",
    "normalize_expires_shorthand",
    "push_active_tx_definitions",
    "reset_active_tx_definitions",
    "resolve_pipeline_code",
    "sha256_bytes",
    "snapshot_callable_source",
    "validate_client_cas_python_source",
    "validate_model_vs_effective_schema_drift",
    "verify_callable_source_for_test",
]
