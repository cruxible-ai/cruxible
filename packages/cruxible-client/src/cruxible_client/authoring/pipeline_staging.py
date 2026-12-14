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
import hashlib
import inspect
import json
import re
import sys
import zipfile
from collections.abc import Callable, Mapping, Sequence
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from cruxible_client.contracts._provider_shared import (
    PipelineCasBindingMeta,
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

if TYPE_CHECKING:
    from cruxible_client.authoring.pipeline import (
        FilePipelineInput,
        Pipeline,
        SourcePipelineInput,
        StatePipelineInput,
    )
    from cruxible_client.authoring.schema import Subject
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
class EmitSpec:
    """Client-free pipeline target specification resolved against accepted + staged schema."""

    model_or_kind: type[Subject] | str
    fields: Sequence[str] | Mapping[str, str] | None = None
    create: Literal["never", "if_absent"] = "if_absent"
    role: Any = None
    replaces: Sequence[Any] | None = None
    key: Mapping[str, str] | None = None
    records: str | None = None


def Emit(  # noqa: N802
    model_or_kind: type[Subject] | str,
    *,
    fields: Sequence[str] | Mapping[str, str] | None = None,
    create: Literal["never", "if_absent"] = "if_absent",
    role: Any = None,
    replaces: Sequence[Any] | None = None,
    key: Mapping[str, str] | None = None,
    records: str | None = None,
) -> EmitSpec:
    """Declare a pipeline target without requiring a daemon connection.

    Resolved atomically against accepted base + staged ``tx.schema(...)`` at
    ``tx.stage(pipe, ...)`` or ``pipe.plan(cx, ...)``.
    """
    return EmitSpec(
        model_or_kind=model_or_kind,
        fields=fields,
        create=create,
        role=role,
        replaces=replaces,
        key=key,
        records=records,
    )


class _ReadFactory:
    """Client-free input declaration helpers: ``Read(Model)``, ``Read.file(...)``, etc."""

    def __call__(
        self,
        model_or_claim_type: type[Subject] | str,
        *,
        name: str | None = None,
        fields: Sequence[str] | None = None,
        subject: str | None = None,
        subject_param: str | None = None,
        subject_kind: str | None = None,
        all: int | None = None,  # noqa: A002
        description: str | None = None,
    ) -> StatePipelineInput:
        from cruxible_client.authoring.pipeline import StatePipelineInput
        from cruxible_client.authoring.schema import Subject

        if (
            isinstance(model_or_claim_type, type)
            and issubclass(model_or_claim_type, Subject)
            and model_or_claim_type is not Subject
        ):
            model_cls: type[Subject] = model_or_claim_type
            derived_name = name or model_cls.subject_kind().rsplit(".", 1)[-1]
            return StatePipelineInput(
                name=derived_name,
                model=model_cls,
                fields=None if fields is None else tuple(fields),
                subject=subject,
                subject_param=subject_param,
                all=all,
                description=description,
                _name_inferred=name is None,
            )
        if isinstance(model_or_claim_type, str):
            derived_name = name or model_or_claim_type.rsplit(".", 1)[-1]
            return StatePipelineInput(
                name=derived_name,
                claim_type=model_or_claim_type,
                subject=subject,
                subject_param=subject_param,
                subject_kind=subject_kind,
                all=all,
                description=description,
                _name_inferred=name is None,
            )
        raise TypeError(
            f"Read() expects a Subject subclass or ClaimType name, got {model_or_claim_type!r}"
        )

    @staticmethod
    def file(
        path_or_name: str,
        *,
        name: str | None = None,
        path: str | None = None,
        glob: str | None = None,
        max_files: int = 100,
        optional: bool = False,
        capture_contract: str | None = None,
        logical_source: str | None = None,
        path_param: str | None = None,
        workspace: str | None = None,
    ) -> FilePipelineInput:
        from cruxible_client.authoring.pipeline import FilePipelineInput

        if path is None and glob is None:
            eff_path: str | None = path_or_name
            stem = Path(path_or_name).stem or "file"
            clean_stem = re.sub(r"[^a-zA-Z0-9_]", "_", stem).strip("_").lower() or "file"
            eff_name = name or clean_stem
        else:
            eff_name = name or path_or_name
            eff_path = path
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
            path_param=path_param or f"{eff_name}_path",
            workspace=workspace,
            _name_inferred=name is None and path is None and glob is None,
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

_SHORTHAND_DURATION_RE = re.compile(r"^(?P<num>[1-9][0-9]*)(?P<unit>[dhmsDHMS])$")
_ISO_DURATION_RE = re.compile(
    r"^P(?:(?P<days>\d+)D)?(?:T(?:(?P<hours>\d+)H)?(?:(?P<minutes>\d+)M)?(?:(?P<seconds>\d+)S)?)?$"
)


def normalize_expires_shorthand(raw: str) -> str:
    """Normalize shorthand durations like ``'7d'`` / ``'24h'`` to ISO-8601 (``'P7D'``)."""
    stripped = raw.strip()
    match = _SHORTHAND_DURATION_RE.fullmatch(stripped)
    if match is not None:
        num = match.group("num")
        unit = match.group("unit").upper()
        if unit == "D":
            return f"P{num}D"
        return f"PT{num}{unit}"
    return stripped


def compute_expires_at(
    *,
    now: datetime,
    expires: str | None,
    expires_at: datetime | None,
) -> datetime | None:
    """Resolve an ISO-8601 duration or explicit timestamp to an aware UTC ``datetime``."""
    if expires_at is not None:
        dt = expires_at if expires_at.tzinfo is not None else expires_at.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    if expires is None:
        return None
    normalized = normalize_expires_shorthand(expires)
    match = _ISO_DURATION_RE.fullmatch(normalized)
    if match is None or normalized in {"P", "PT"}:
        return None
    delta = timedelta(
        days=int(match.group("days") or 0),
        hours=int(match.group("hours") or 0),
        minutes=int(match.group("minutes") or 0),
        seconds=int(match.group("seconds") or 0),
    )
    if delta <= timedelta(0):
        return None
    base = now if now.tzinfo is not None else now.replace(tzinfo=UTC)
    return base.astimezone(UTC) + delta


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

CAS_PYTHON_MAX_BYTES = 1024 * 1024  # 1 MiB
CAS_WHEEL_MAX_BYTES = 64 * 1024 * 1024  # 64 MiB

ALLOWED_CAS_PYTHON_ROOT_MODULES: frozenset[str] = frozenset(
    set(sys.stdlib_module_names) | {"__future__", "cruxible_provider_runtime"}
)

_WHEEL_FILENAME_RE = re.compile(
    r"^(?P<dist>[A-Za-z0-9](?:[A-Za-z0-9._]*[A-Za-z0-9])?)"
    r"-(?P<ver>[A-Za-z0-9_.!+]+)"
    r"(?:-(?P<build>[0-9][A-Za-z0-9_.]*))?"
    r"-(?P<py>[^-]+)-(?P<abi>[^-]+)-(?P<plat>[^-]+)\.whl$"
)


def sha256_bytes(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _is_type_checking_guard(test: ast.expr) -> bool:
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    if isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING":
        return True
    return False


def _iter_runtime_import_nodes(tree: ast.Module) -> list[ast.Import | ast.ImportFrom]:
    found: list[ast.Import | ast.ImportFrom] = []

    def _visit(node: ast.AST) -> None:
        if isinstance(node, ast.If) and _is_type_checking_guard(node.test):
            for stmt in node.orelse:
                _visit(stmt)
            return
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            found.append(node)
            return
        for child in ast.iter_child_nodes(node):
            _visit(child)

    for stmt in tree.body:
        _visit(stmt)
    return found


def _contains_direct_yield(fn: ast.FunctionDef) -> bool:
    stack: list[ast.AST] = list(fn.body)
    while stack:
        current = stack.pop()
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        if isinstance(current, (ast.Yield, ast.YieldFrom)):
            return True
        stack.extend(ast.iter_child_nodes(current))
    return False


def _has_derive_decorator(fn: ast.FunctionDef) -> bool:
    for dec in fn.decorator_list:
        target = dec.func if isinstance(dec, ast.Call) else dec
        if isinstance(target, ast.Name) and target.id == "derive":
            return True
        if isinstance(target, ast.Attribute) and target.attr == "derive":
            return True
    return False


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

    disallowed: list[str] = []
    for node in _iter_runtime_import_nodes(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.partition(".")[0]
                if root not in ALLOWED_CAS_PYTHON_ROOT_MODULES:
                    disallowed.append(alias.name)
        else:
            if node.level and node.level > 0:
                disallowed.append("." * node.level + (node.module or ""))
                continue
            root = (node.module or "").partition(".")[0]
            if root not in ALLOWED_CAS_PYTHON_ROOT_MODULES:
                disallowed.append(node.module or root)
    if disallowed:
        listed = ", ".join(sorted(set(disallowed)))
        raise PipelineError(
            f"{filename!r}: single-file CAS Python staging allows only Python stdlib and "
            f"cruxible_provider_runtime at runtime (disallowed runtime import(s): {listed}). "
            "Move type-only imports under `if TYPE_CHECKING:`, inline single-file stdlib helpers, "
            "or package dependencies into a wheel and pass code=Path('...whl')."
        )

    top_sync: dict[str, ast.FunctionDef] = {}
    top_async: set[str] = set()
    for stmt in tree.body:
        if isinstance(stmt, ast.FunctionDef):
            top_sync[stmt.name] = stmt
        elif isinstance(stmt, ast.AsyncFunctionDef):
            top_async.add(stmt.name)

    chosen_fn = function_name
    if chosen_fn is None:
        public_sync = [name for name in top_sync if not name.startswith("_")]
        if len(public_sync) == 1:
            chosen_fn = public_sync[0]
        elif len(top_sync) == 1:
            chosen_fn = next(iter(top_sync))
        else:
            raise PipelineError(
                f"{filename!r}: could not unambiguously choose a reducer function "
                f"(found: {', '.join(sorted(top_sync)) or 'none'}); bind fn= on the Pipeline "
                "or pass fn='<function_name>' to tx.stage(...)."
            )

    required = [chosen_fn, *step_functions]
    for fn_name in dict.fromkeys(required):
        if fn_name in top_async:
            raise PipelineError(
                f"{filename!r}: reducer {fn_name!r} must be a synchronous `def`, not `async def`."
            )
        fn_node = top_sync.get(fn_name)
        if fn_node is None:
            raise PipelineError(f"{filename!r}: top-level function {fn_name!r} was not found.")
        if _has_derive_decorator(fn_node):
            raise PipelineError(
                f"{filename!r}: function {fn_name!r} carries `@derive`; remove `@derive` for "
                "single-file CAS Python staging or build a wheel and pass code=Path('...whl')."
            )
        if _contains_direct_yield(fn_node):
            raise PipelineError(
                f"{filename!r}: reducer {fn_name!r} must return rows directly, not yield."
            )
    return chosen_fn


def snapshot_callable_source(fn: Callable[..., Any]) -> tuple[Path, str] | None:
    """Record ``(resolved_path, sha256)`` for a clean top-level file-backed callable, or None."""
    if not inspect.isfunction(fn):
        return None
    if fn.__name__ == "<lambda>" or fn.__closure__ or "<locals>" in (fn.__qualname__ or ""):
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
        resolved = path.resolve()
        return resolved, sha256_bytes(resolved.read_bytes())
    except OSError:
        return None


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


def _parse_wheel_name_version(filename: str) -> tuple[str, str]:
    from cruxible_client.authoring.pipeline import PipelineError

    match = _WHEEL_FILENAME_RE.fullmatch(filename)
    if match is None:
        raise PipelineError(f"{filename!r} is not a valid PEP 427 wheel filename.")
    dist = re.sub(r"[-_.]+", "-", match.group("dist")).lower()
    ver = match.group("ver")
    return dist, ver


def _inspect_wheel_manifest_provider(wheel_path: Path) -> tuple[str, str]:
    """Read ``(provider_id, operation_name)`` from a schema-3 wheel's ZIP metadata only."""
    from cruxible_client.authoring.pipeline import PipelineError

    try:
        with zipfile.ZipFile(wheel_path, "r") as zf:
            manifest_names = [n for n in zf.namelist() if n.endswith("/manifest.json")]
            reg_names = [n for n in zf.namelist() if n.endswith("/registration.json")]
            if not manifest_names:
                raise PipelineError(
                    f"Wheel {wheel_path.name!r} does not contain a provider manifest.json."
                )
            manifest = json.loads(zf.read(manifest_names[0]).decode("utf-8"))
            provider_id = str(manifest.get("provider_id") or "").strip()
            if not provider_id:
                raise PipelineError(
                    f"Wheel {wheel_path.name!r} manifest.json is missing provider_id."
                )
            op_name = "reduce"
            if reg_names:
                reg = json.loads(zf.read(reg_names[0]).decode("utf-8"))
                ops = reg.get("operations") or []
                if isinstance(ops, list) and len(ops) == 1 and isinstance(ops[0], Mapping):
                    raw_op = ops[0].get("name")
                    if isinstance(raw_op, str) and raw_op:
                        op_name = raw_op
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

    tested_snapshot: tuple[Path, str] | None = getattr(pipe, "_last_tested_source", None)

    if code is not None:
        code_path = Path(code)
        if not code_path.is_file():
            raise PipelineError(f"code={code!r} does not exist or is not a file.")
        resolved_path = code_path.resolve()
        suffix = resolved_path.suffix.lower()
        if suffix == ".py":
            raw = resolved_path.read_bytes()
            digest = sha256_bytes(raw)
            if tested_snapshot is not None and tested_snapshot[0] == resolved_path:
                if tested_snapshot[1] != digest:
                    raise PipelineError(
                        f"Reducer file {resolved_path.name!r} was modified on disk after "
                        "pipe.test() ran (tested digest differs from current file bytes); "
                        "re-run pipe.test() before staging so tested bytes match staged bytes."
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

    # Default safe inference from pipe._fn (gen 566 polish).
    fn = pipe._fn  # noqa: SLF001
    if fn is None:
        raise PipelineError(
            f"Pipeline {pipe.name!r} has no bound fn=; pass code=Path(...) or provider= / "
            "bindings= when staging a bound Line."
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
    if tested_snapshot is not None:
        if tested_snapshot[0] != resolved_path or tested_snapshot[1] != digest:
            raise PipelineError(
                f"Reducer file {resolved_path.name!r} was modified on disk after pipe.test() ran "
                "(tested bytes differ from current file bytes); re-run pipe.test() before "
                "staging so tested bytes match staged bytes."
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
        from cruxible_client.authoring.pipeline import (
            FilePipelineInput,
            SourcePipelineInput,
        )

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
        synth = pipe._last_synth or pipe._cached_synth  # noqa: SLF001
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
        if synth is not None and synth.plan.refusal_contract is not None:
            for r in pipe.refusals:
                refusal_map[r.code] = synth.plan.refusal_contract

        inline_b64: str | None = None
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
                description=pipe.description,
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
    attribution: dict[str, Literal["explicit", "defaulted", "inferred", "inherited"]] = field(
        default_factory=dict
    )
    overlapping_mandates: tuple[OverlappingMandateInfo, ...] = ()
    deltas: tuple[LineGrantDelta, ...] = ()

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
    explicit_scope: Any,
    explicit_allow_create: Any,
    resolved_code: ResolvedPipelineCode | None,
    coordinate: Any,
) -> LineGrantPreview | None:
    """Compute a non-mutating ``LineGrantPreview`` from compiled pipeline definitions."""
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
        next((m for m in mandate_inps if not m.retire), None),
    )
    retired_mandate = next((m for m in mandate_inps if m.retire), None)

    targets = tuple(sorted({target.subject_kind for _, target in pipe.outputs}))
    predicates = tuple(sorted({f.predicate for _, target in pipe.outputs for f in target.fields}))
    overlaps, prior_mandate = discover_overlapping_mandates(
        cx,
        line_name=eff_line,
        target_predicates=predicates,
        coordinate=coordinate,
    )

    eff_max_authority: Literal["observe", "propose", "settle"] = line_inp.max_authority or "propose"
    now = cx._clock()  # noqa: SLF001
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
            source_digest=None if resolved_code is None else resolved_code.source_digest,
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
    eff_expires_at = compute_expires_at(
        now=now,
        expires=eff_expires_str,
        expires_at=active_mandate.expires_at,
    )
    scope_dicts = tuple(
        item.model_dump(mode="json")
        if hasattr(item, "model_dump")
        else ({"claim_type": item} if isinstance(item, str) else dict(item))
        for item in (active_mandate.scope or ())
    )
    ns = tuple(active_mandate.namespace or ())
    subj_create = tuple(active_mandate.subject_creation or ())

    is_revision = prior_mandate is not None and prior_mandate.identity.name == active_mandate.name
    grant_action: Literal["created", "revised"] = "revised" if is_revision else "created"

    attribution: dict[str, Literal["explicit", "defaulted", "inferred", "inherited"]] = {
        "grants": (
            "explicit"
            if explicit_mandate is not None
            else ("inherited" if is_revision else "defaulted")
        ),
        "max_authority": (
            "explicit"
            if explicit_mandate is not None
            else ("inherited" if is_revision else "defaulted")
        ),
        "expires": (
            "explicit"
            if explicit_expires is not None
            else ("inherited" if is_revision else "defaulted")
        ),
        "scope": (
            "explicit"
            if explicit_scope is not None
            else ("inherited" if is_revision else "inferred")
        ),
        "subject_creation": (
            "explicit"
            if explicit_allow_create is not None
            else ("inherited" if is_revision else "inferred")
        ),
        "namespace": (
            "explicit"
            if explicit_allow_create is not None
            else ("inherited" if is_revision else "inferred")
        ),
    }
    if resolved_code is not None:
        attribution["code"] = "inferred" if resolved_code.inferred_from_fn else "explicit"

    deltas: list[LineGrantDelta] = []
    if prior_mandate is not None:
        if prior_mandate.grants != active_mandate.grants:
            deltas.append(
                LineGrantDelta(
                    field="grants",
                    before=prior_mandate.grants,
                    after=active_mandate.grants,
                )
            )
        if eff_expires_at is not None and prior_mandate.expires_at != eff_expires_at:
            deltas.append(
                LineGrantDelta(
                    field="expires_at",
                    before=prior_mandate.expires_at.isoformat(),
                    after=eff_expires_at.isoformat(),
                )
            )
        prior_preds = tuple(sorted({s.claim_type.target.name for s in prior_mandate.scope}))
        new_preds = tuple(sorted({str(s.get("claim_type", "")) for s in scope_dicts if s}))
        if prior_preds != new_preds:
            deltas.append(
                LineGrantDelta(field="scope_predicates", before=prior_preds, after=new_preds)
            )
        if tuple(prior_mandate.subject_creation) != subj_create:
            deltas.append(
                LineGrantDelta(
                    field="subject_creation",
                    before=tuple(prior_mandate.subject_creation),
                    after=subj_create,
                )
            )

    eff_grants: Literal["propose", "settle"] = active_mandate.grants or "propose"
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
        valid_from=active_mandate.valid_from,
        requires_admin=resolved_code is not None,
        code_source=None if resolved_code is None else resolved_code.filename,
        source_digest=None if resolved_code is None else resolved_code.source_digest,
        attribution=attribution,
        overlapping_mandates=overlaps,
        deltas=tuple(deltas),
    )


__all__ = [
    "ALLOWED_CAS_PYTHON_ROOT_MODULES",
    "CAS_PYTHON_MAX_BYTES",
    "CAS_WHEEL_MAX_BYTES",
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
]
