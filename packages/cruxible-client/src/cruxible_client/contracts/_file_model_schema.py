"""Pure-stdlib file-input model schema compilation and validation for pipelines.

Enforces ``Read.file(..., model=...)`` identically both locally in ``pipe.test(...)``
and inside live daemon-pinned ``cas_python`` provider execution with zero third-party
runtime dependencies inside the child process.
"""

from __future__ import annotations

import importlib.resources
import json
import math
import re
import sys
import types
from collections.abc import Mapping
from copy import deepcopy
from decimal import Decimal
from typing import (
    Annotated,
    Any,
    TypeVar,
    Union,
    get_args,
    get_origin,
    get_type_hints,
    is_typeddict,
)

from pydantic import TypeAdapter

from cruxible_client.contracts._file_model_validator_runtime import (
    _CRUXIBLE_FLOAT_LITERAL_TAG as _FLOAT_LITERAL_TAG,
)
from cruxible_client.contracts._file_model_validator_runtime import (
    __cruxible_as_fraction__ as _as_fraction,
)
from cruxible_client.contracts._file_model_validator_runtime import (
    __cruxible_validate_file_payload__,
    __cruxible_validate_json_schema__,
)

FILE_INPUT_VALIDATION_REFUSAL_CODE = "file_input_validation_failed"
_EMBEDDED_RUNTIME_MARKER = "# --- BEGIN EMBEDDED RUNTIME ---\n"


def _inline_json_schema_refs(
    node: Any,
    defs: Mapping[str, Any],
    *,
    seen: frozenset[str],
    label: str,
) -> Any:
    if isinstance(node, list):
        return [_inline_json_schema_refs(item, defs, seen=seen, label=label) for item in node]
    if not isinstance(node, Mapping):
        return node
    ref = node.get("$ref")
    if isinstance(ref, str):
        prefix = "#/$defs/"
        if not ref.startswith(prefix):
            raise ValueError(
                f"{label}: unsupported JSON schema $ref {ref!r}; use a self-contained model or "
                "schema."
            )
        def_name = ref[len(prefix) :]
        if def_name in seen:
            raise ValueError(
                f"{label}: recursive file-input model reference {def_name!r} is not supported."
            )
        target = defs.get(def_name)
        if target is None:
            raise ValueError(f"{label}: unresolved JSON schema $ref {ref!r}.")
        merged = {k: v for k, v in node.items() if k not in ("$ref", "$defs")}
        inlined = _inline_json_schema_refs(
            deepcopy(target), defs, seen=seen | {def_name}, label=label
        )
        if merged:
            extra = {
                str(k): _inline_json_schema_refs(v, defs, seen=seen, label=label)
                for k, v in merged.items()
            }
            inlined_has_union = isinstance(inlined, Mapping) and (
                "oneOf" in inlined or "anyOf" in inlined
            )
            extra_constraints = {
                k: v
                for k, v in extra.items()
                if k not in _IGNORED_SCHEMA_METADATA_KEYS
                and not (k == "discriminator" and inlined_has_union)
            }
            if extra_constraints:
                return {"allOf": [inlined, extra_constraints]}
        return inlined
    out: dict[str, Any] = {}
    for key, val in node.items():
        if key == "$defs":
            continue
        out[str(key)] = _inline_json_schema_refs(val, defs, seen=seen, label=label)
    return out


_NUMERIC_CONSTRAINT_KEYS = frozenset(
    {"minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf"}
)
_IGNORED_SCHEMA_METADATA_KEYS = frozenset(
    {"$schema", "$comment", "default", "title", "description", "examples"}
)
_SCHEMA_MAP_KEYS = frozenset(
    {"properties", "patternProperties", "$defs", "definitions", "dependentSchemas"}
)
_SCHEMA_LIST_KEYS = frozenset({"anyOf", "oneOf", "allOf", "prefixItems"})
_SCHEMA_OBJ_KEYS = frozenset(
    {
        "items",
        "additionalProperties",
        "additionalItems",
        "contains",
        "not",
        "if",
        "then",
        "else",
        "propertyNames",
    }
)
_SUPPORTED_SCHEMA_KEYWORDS = frozenset(
    {
        "allOf",
        "anyOf",
        "oneOf",
        "const",
        "enum",
        "type",
        "minLength",
        "maxLength",
        "pattern",
        "format",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "multipleOf",
        "minItems",
        "maxItems",
        "prefixItems",
        "items",
        "required",
        "properties",
        "additionalProperties",
    }
)
_SUPPORTED_SCHEMA_TYPES = frozenset(
    {"null", "boolean", "integer", "number", "string", "array", "object"}
)
_SUPPORTED_STRING_FORMATS = frozenset({"date", "date-time"})


def _canonicalize_literal_value(value: Any) -> Any:
    """Make a literal JSON value (enum/const) Canonical-JSON safe while preserving types."""
    if isinstance(value, bool) or value is None or isinstance(value, (int, str)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"non-finite float {value!r} is not allowed in file-input schema")
        return {_FLOAT_LITERAL_TAG: str(Decimal(str(value)))}
    if isinstance(value, list):
        return [_canonicalize_literal_value(item) for item in value]
    if isinstance(value, Mapping):
        return {str(k): _canonicalize_literal_value(v) for k, v in value.items()}
    return value


def _canonicalize_compiled_schema(node: Any) -> Any:
    """Make a JSON Schema object strictly Canonical-JSON safe (no raw IEEE floats).

    Strips descriptive metadata keys (``title``, ``description``, ``default``,
    ``examples``) ONLY at schema-object level — NEVER inside property-name maps
    such as ``properties``, ``patternProperties``, or ``$defs``.
    """
    if isinstance(node, list):
        return [_canonicalize_compiled_schema(item) for item in node]
    if not isinstance(node, Mapping):
        return _canonicalize_literal_value(node)
    has_union = "oneOf" in node or "anyOf" in node
    out: dict[str, Any] = {}
    for k, v in node.items():
        key = str(k)
        if key in _IGNORED_SCHEMA_METADATA_KEYS:
            continue
        if key == "discriminator" and has_union:
            # OpenAPI/Pydantic discriminator hint is redundant with oneOf/anyOf const checks.
            continue
        if key in _SCHEMA_MAP_KEYS and isinstance(v, Mapping):
            # Preserve EVERY member key (including fields literally named 'title'/'description')!
            out[key] = {
                str(prop_name): (
                    _canonicalize_compiled_schema(prop_schema)
                    if isinstance(prop_schema, Mapping)
                    else _canonicalize_literal_value(prop_schema)
                )
                for prop_name, prop_schema in v.items()
            }
        elif key in _SCHEMA_LIST_KEYS and isinstance(v, list):
            out[key] = [
                _canonicalize_compiled_schema(sub)
                if isinstance(sub, Mapping)
                else _canonicalize_literal_value(sub)
                for sub in v
            ]
        elif key in _SCHEMA_OBJ_KEYS:
            out[key] = (
                _canonicalize_compiled_schema(v)
                if isinstance(v, Mapping)
                else _canonicalize_literal_value(v)
            )
        elif key in _NUMERIC_CONSTRAINT_KEYS:
            if isinstance(v, float) and not isinstance(v, bool):
                if not math.isfinite(v):
                    raise ValueError(f"non-finite numeric constraint {key}={v!r}")
                out[key] = str(Decimal(str(v)))
            else:
                out[key] = v
        elif key == "const":
            out[key] = _canonicalize_literal_value(v)
        elif key == "enum" and isinstance(v, list):
            out[key] = [_canonicalize_literal_value(item) for item in v]
        else:
            out[key] = _canonicalize_literal_value(v)
    return out


def _subst_type_expr(expr: Any, subst: Mapping[Any, Any]) -> Any:
    """Apply one level of TypeVar substitution without hashing arbitrary metadata."""
    if not subst:
        return expr
    if isinstance(expr, TypeVar):
        return subst.get(expr, expr)
    origin = get_origin(expr)
    if origin is None:
        return expr
    args = get_args(expr)
    if not args:
        return expr
    if origin is Annotated:
        new_base = _subst_type_expr(args[0], subst)
        if new_base is args[0]:
            return expr
        return Annotated[(new_base, *args[1:])]
    new_args = tuple(_subst_type_expr(a, subst) for a in args)
    if all(new is old for new, old in zip(new_args, args, strict=True)):
        return expr
    if origin is types.UnionType or origin is Union:
        return Union[new_args]
    try:
        return origin[new_args[0] if len(new_args) == 1 else new_args]
    except TypeError:
        return expr


def _collect_orig_base_info(
    cls: type[Any],
    current_subst: Mapping[Any, Any],
    class_subst: dict[type[Any], dict[Any, Any]],
    field_owner: dict[str, type[Any]],
    *,
    root_cls: type[Any],
) -> None:
    """Collect per-class TypeVar substitutions and field owners from ``__orig_bases__``.

    Python ``TypedDict`` subclasses copy base annotations onto the subclass and do
    not include base ``TypedDict`` classes in ``__mro__``. Walking ``__orig_bases__``
    preserves both the generic bindings and which base declared each inherited field.
    """
    cls_anns = getattr(cls, "__annotations__", {})
    for base in getattr(cls, "__orig_bases__", ()):
        origin = get_origin(base)
        base_cls: type[Any] | None = (
            origin if isinstance(origin, type) else (base if isinstance(base, type) else None)
        )
        if base_cls is None or base_cls in (object, dict) or not is_typeddict(base_cls):
            continue
        args = get_args(base)
        base_subst: dict[Any, Any] = {}
        if origin is not None and args:
            params = getattr(base_cls, "__parameters__", ())
            for param, arg in zip(params, args, strict=False):
                base_subst[param] = _subst_type_expr(arg, current_subst)
        if base_cls not in class_subst:
            class_subst[base_cls] = base_subst
        else:
            for param, resolved in base_subst.items():
                class_subst[base_cls].setdefault(param, resolved)
        base_anns = getattr(base_cls, "__annotations__", {})
        for fname, base_raw in base_anns.items():
            if fname in cls_anns and cls_anns[fname] == base_raw:
                if cls is root_cls or field_owner.get(fname) is cls:
                    field_owner[fname] = base_cls
        _collect_orig_base_info(base_cls, base_subst, class_subst, field_owner, root_cls=root_cls)


def _normalize_typeddicts_for_pydantic(
    tp: Any,
    *,
    label: str = "file_input",
    _memo: dict[Any, Any] | None = None,
    _in_progress: set[Any] | None = None,
    _unhashable_in_progress: list[tuple[type[Any], tuple[Any, ...]]] | None = None,
    _type_vars: Mapping[Any, Any] | None = None,
) -> Any:
    """Normalize ``TypedDict`` annotations uniformly across Python 3.11, 3.12, and 3.13.

    On Python < 3.12, Pydantic's ``TypeAdapter`` rejects stdlib ``typing.TypedDict``
    classes. Across Python 3.11-3.13, Pydantic also drops inherited generic
    ``TypedDict`` bindings on concrete subclasses (``class IntBox(Base[int]): pass``).
    Normalizing recursively preserves postponed ``Required``/``NotRequired``
    annotations, mixed-totality inheritance, generic specializations, and
    inherited generic constraints identically on every supported Python version.
    """
    from typing_extensions import (
        NotRequired as _ExtNotRequired,
    )
    from typing_extensions import (
        Required as _ExtRequired,
    )
    from typing_extensions import (
        TypedDict as _ExtTypedDict,
    )

    ext_not_required: Any = _ExtNotRequired
    ext_required: Any = _ExtRequired
    ext_typeddict: Any = _ExtTypedDict

    req_origins: set[Any] = {ext_required}
    not_req_origins: set[Any] = {ext_not_required}
    typing_mod = sys.modules.get("typing")
    if typing_mod is not None:
        std_req = getattr(typing_mod, "Required", None)
        std_not_req = getattr(typing_mod, "NotRequired", None)
        if std_req is not None:
            req_origins.add(std_req)
        if std_not_req is not None:
            not_req_origins.add(std_not_req)

    memo = _memo if _memo is not None else {}
    in_progress = _in_progress if _in_progress is not None else set()
    unhashable_in_progress = _unhashable_in_progress if _unhashable_in_progress is not None else []

    def _unwrap_requiredness(ann: Any) -> tuple[Any, bool | None]:
        """Peel explicit Required/NotRequired (including around/inside Annotated)."""
        orig = get_origin(ann)
        if orig in req_origins:
            inner_args = get_args(ann)
            if inner_args:
                inner, _nested = _unwrap_requiredness(inner_args[0])
                return inner, True
            return ann, True
        if orig in not_req_origins:
            inner_args = get_args(ann)
            if inner_args:
                inner, _nested = _unwrap_requiredness(inner_args[0])
                return inner, False
            return ann, False
        if orig is Annotated:
            ann_args = get_args(ann)
            if ann_args:
                inner, explicit = _unwrap_requiredness(ann_args[0])
                if explicit is not None:
                    return Annotated[(inner, *ann_args[1:])], explicit
        return ann, None

    def _rebuild_typeddict(td_cls: type[Any], type_args: tuple[Any, ...] = ()) -> type[Any]:
        raw_key: tuple[type[Any], tuple[Any, ...]] = (td_cls, type_args)
        hashable_key: tuple[type[Any], tuple[Any, ...]] | None = raw_key
        try:
            hash(raw_key)
        except TypeError:
            hashable_key = None
        if hashable_key is not None:
            if hashable_key in memo:
                cached: type[Any] = memo[hashable_key]
                return cached
            if hashable_key in in_progress:
                raise ValueError(
                    f"{label}: recursive file-input model reference {td_cls.__name__!r} "
                    "is not supported."
                )
            in_progress.add(hashable_key)
        else:
            if any(k[0] is td_cls and k[1] == type_args for k in unhashable_in_progress):
                raise ValueError(
                    f"{label}: recursive file-input model reference {td_cls.__name__!r} "
                    "is not supported."
                )
            unhashable_in_progress.append(raw_key)
        try:
            own_subst: dict[Any, Any] = dict(_type_vars) if _type_vars else {}
            if type_args:
                for param, arg in zip(
                    getattr(td_cls, "__parameters__", ()), type_args, strict=False
                ):
                    own_subst[param] = arg
            class_subst: dict[type[Any], dict[Any, Any]] = {td_cls: own_subst}
            field_owner: dict[str, type[Any]] = {}
            _collect_orig_base_info(td_cls, own_subst, class_subst, field_owner, root_cls=td_cls)

            total = bool(getattr(td_cls, "__total__", True))
            req_keys: frozenset[str] = frozenset(getattr(td_cls, "__required_keys__", ()))
            opt_keys: frozenset[str] = frozenset(getattr(td_cls, "__optional_keys__", ()))
            hints = get_type_hints(td_cls, include_extras=True)
            converted_fields: dict[str, Any] = {}
            any_field_changed = False
            for field_name, field_ann in hints.items():
                owner_cls = field_owner.get(field_name, td_cls)
                field_subst = class_subst.get(owner_cls, own_subst)
                inner_ann, explicit_req = _unwrap_requiredness(field_ann)
                norm_ann = _normalize_typeddicts_for_pydantic(
                    inner_ann,
                    label=label,
                    _memo=memo,
                    _in_progress=in_progress,
                    _unhashable_in_progress=unhashable_in_progress,
                    _type_vars=field_subst,
                )
                if norm_ann is not inner_ann:
                    any_field_changed = True
                if explicit_req is True:
                    final_ann = norm_ann if total else ext_required[norm_ann]
                elif explicit_req is False:
                    final_ann = ext_not_required[norm_ann] if total else norm_ann
                elif total and field_name in opt_keys:
                    final_ann = ext_not_required[norm_ann]
                elif not total and field_name in req_keys:
                    final_ann = ext_required[norm_ann]
                else:
                    final_ann = norm_ann
                converted_fields[field_name] = final_ann

            needs_stdlib_conversion = (
                sys.version_info < (3, 12) and type(td_cls).__module__ == "typing"
            )
            if not needs_stdlib_conversion and not type_args and not any_field_changed:
                if hashable_key is not None:
                    memo[hashable_key] = td_cls
                return td_cls

            rebuilt: type[Any] = ext_typeddict(td_cls.__name__, converted_fields, total=total)
            pydantic_cfg = getattr(td_cls, "__pydantic_config__", None)
            if pydantic_cfg is not None:
                setattr(rebuilt, "__pydantic_config__", pydantic_cfg)
            if hashable_key is not None:
                memo[hashable_key] = rebuilt
            return rebuilt
        finally:
            if hashable_key is not None:
                in_progress.discard(hashable_key)
            else:
                unhashable_in_progress.pop()

    if _type_vars and isinstance(tp, TypeVar) and tp in _type_vars and _type_vars[tp] is not tp:
        return _normalize_typeddicts_for_pydantic(
            _type_vars[tp],
            label=label,
            _memo=memo,
            _in_progress=in_progress,
            _unhashable_in_progress=unhashable_in_progress,
            _type_vars=None,
        )

    if isinstance(tp, type) and is_typeddict(tp):
        return _rebuild_typeddict(tp)

    origin = get_origin(tp)
    if origin is None:
        return tp
    args = get_args(tp)
    if not args:
        return tp
    if origin is Annotated:
        new_base = _normalize_typeddicts_for_pydantic(
            args[0],
            label=label,
            _memo=memo,
            _in_progress=in_progress,
            _unhashable_in_progress=unhashable_in_progress,
            _type_vars=_type_vars,
        )
        if new_base is args[0]:
            return tp
        return Annotated[(new_base, *args[1:])]
    new_args = tuple(
        _normalize_typeddicts_for_pydantic(
            a,
            label=label,
            _memo=memo,
            _in_progress=in_progress,
            _unhashable_in_progress=unhashable_in_progress,
            _type_vars=_type_vars,
        )
        for a in args
    )
    if isinstance(origin, type) and is_typeddict(origin):
        return _rebuild_typeddict(origin, new_args)
    if all(new is old for new, old in zip(new_args, args, strict=True)):
        return tp
    if origin is types.UnionType or origin is Union:
        return Union[new_args]
    try:
        return origin[new_args[0] if len(new_args) == 1 else new_args]
    except TypeError:
        return tp


def compile_file_input_model_schema(model: Any, *, label: str = "file_input") -> dict[str, Any]:
    """Compile a Pydantic model, TypedDict, dataclass, type hint, or JSON schema dict."""
    if isinstance(model, Mapping):
        raw_schema: dict[str, Any] = dict(model)
    else:
        try:
            normalized = _normalize_typeddicts_for_pydantic(model, label=label)
            adapter: TypeAdapter[Any] = TypeAdapter(normalized)
            raw_schema = adapter.json_schema()
        except ValueError as exc:
            if f"{label}: recursive file-input model reference " in str(exc):
                raise
            raise ValueError(
                f"{label}: model={model!r} could not be compiled to a JSON schema: {exc}"
            ) from exc
        except Exception as exc:
            raise ValueError(
                f"{label}: model={model!r} could not be compiled to a JSON schema: {exc}"
            ) from exc
    raw_defs = raw_schema.get("$defs")
    defs: Mapping[str, Any] = raw_defs if isinstance(raw_defs, Mapping) else {}
    inlined = _inline_json_schema_refs(raw_schema, defs, seen=frozenset(), label=label)
    if not isinstance(inlined, dict):
        raise ValueError(f"{label}: compiled file-input schema must be a JSON object")
    canonical = _canonicalize_compiled_schema(json.loads(json.dumps(inlined, allow_nan=False)))
    assert isinstance(canonical, dict)
    _validate_compiled_schema(canonical, label=label)
    return canonical


def _validate_compiled_schema(
    node: Mapping[str, Any],
    *,
    label: str,
    path: str = "$",
) -> None:
    """Fail fast on any JSON Schema keyword or construct not enforced by the runtime validator."""
    for key, val in node.items():
        if key not in _SUPPORTED_SCHEMA_KEYWORDS:
            raise ValueError(
                f"{label}: unsupported JSON schema keyword {key!r} at {path}; "
                "use supported schema constraints or validate inside the reducer."
            )
        if key in {"allOf", "anyOf", "oneOf", "prefixItems"}:
            if not isinstance(val, list):
                raise ValueError(f"{label}: schema keyword {key!r} at {path} must be a list")
            if key in {"anyOf", "oneOf"} and not val:
                raise ValueError(f"{label}: schema keyword {key!r} at {path} must not be empty")
            for idx, sub in enumerate(val):
                if not isinstance(sub, Mapping):
                    raise ValueError(
                        f"{label}: schema entry {key}[{idx}] at {path} must be a JSON object"
                    )
                _validate_compiled_schema(sub, label=label, path=f"{path}.{key}[{idx}]")
        elif key == "properties":
            if not isinstance(val, Mapping):
                raise ValueError(
                    f"{label}: schema keyword 'properties' at {path} must be an object"
                )
            for prop_name, prop_schema in val.items():
                if not isinstance(prop_schema, Mapping):
                    raise ValueError(
                        f"{label}: property schema {prop_name!r} at {path} must be a JSON object"
                    )
                _validate_compiled_schema(
                    prop_schema, label=label, path=f"{path}.properties.{prop_name}"
                )
        elif key in {"items", "additionalProperties"}:
            if isinstance(val, Mapping):
                _validate_compiled_schema(val, label=label, path=f"{path}.{key}")
            elif not isinstance(val, bool):
                raise ValueError(
                    f"{label}: schema keyword {key!r} at {path} must be a JSON object or boolean"
                )
        elif key == "type":
            if isinstance(val, str):
                if val not in _SUPPORTED_SCHEMA_TYPES:
                    raise ValueError(f"{label}: unsupported JSON schema type {val!r} at {path}")
            elif isinstance(val, list) and val and all(isinstance(t, str) for t in val):
                bad = [t for t in val if t not in _SUPPORTED_SCHEMA_TYPES]
                if bad:
                    raise ValueError(f"{label}: unsupported JSON schema type(s) {bad!r} at {path}")
            else:
                raise ValueError(
                    f"{label}: schema keyword 'type' at {path} must be a type name or "
                    "non-empty list"
                )
        elif key == "format":
            if not isinstance(val, str) or val not in _SUPPORTED_STRING_FORMATS:
                raise ValueError(
                    f"{label}: unsupported JSON schema format {val!r} at {path}; "
                    f"supported formats are {sorted(_SUPPORTED_STRING_FORMATS)!r}."
                )
        elif key == "pattern":
            if not isinstance(val, str):
                raise ValueError(f"{label}: schema keyword 'pattern' at {path} must be a string")
            try:
                re.compile(val)
            except re.error as exc:
                raise ValueError(
                    f"{label}: invalid regex pattern {val!r} at {path}: {exc}"
                ) from exc
        elif key in {"minLength", "maxLength", "minItems", "maxItems"}:
            if not isinstance(val, int) or isinstance(val, bool) or val < 0:
                raise ValueError(
                    f"{label}: schema keyword {key!r} at {path} must be a non-negative integer"
                )
        elif key in _NUMERIC_CONSTRAINT_KEYS:
            parsed = _as_fraction(val)
            if parsed is None:
                raise ValueError(f"{label}: schema keyword {key!r} at {path} must be numeric")
            if key == "multipleOf" and parsed == 0:
                raise ValueError(
                    f"{label}: schema keyword 'multipleOf' at {path} must be non-zero, got {val!r}"
                )
        elif key == "required":
            if not isinstance(val, list) or not all(isinstance(k, str) for k in val):
                raise ValueError(
                    f"{label}: schema keyword 'required' at {path} must be a list of strings"
                )
        elif key == "enum":
            if not isinstance(val, list):
                raise ValueError(f"{label}: schema keyword 'enum' at {path} must be a list")


def validate_json_against_schema(
    value: Any,
    schema: Mapping[str, Any],
    *,
    path: str = "$",
) -> list[str]:
    """Pure-stdlib JSON Schema subset validator shared by local tests and live shims."""
    return __cruxible_validate_json_schema__(value, schema, path)


def validate_file_input_payload(
    raw_bytes: bytes,
    schema: Mapping[str, Any],
    *,
    input_name: str,
    path_label: str | None = None,
) -> tuple[bool, str | None]:
    """Validate raw file input bytes against its compiled JSON schema."""
    return __cruxible_validate_file_payload__(raw_bytes, schema, input_name, path_label)


def _load_embedded_validator_runtime_source() -> str:
    """Load the single-source pure-stdlib runtime validator embedded into cas_python shims."""
    raw = (
        importlib.resources.files("cruxible_client.contracts")
        .joinpath("_file_model_validator_runtime.py")
        .read_text(encoding="utf-8")
        .replace("\r\n", "\n")
    )
    marker_idx = raw.find(_EMBEDDED_RUNTIME_MARKER)
    if marker_idx < 0:
        raise RuntimeError(
            "_file_model_validator_runtime.py is missing embedded runtime marker "
            f"{_EMBEDDED_RUNTIME_MARKER!r}"
        )
    return raw[marker_idx + len(_EMBEDDED_RUNTIME_MARKER) :].lstrip()


# Pure-stdlib runtime source embedded into cas_python shims only when file_input_schemas is set.
FILE_MODEL_VALIDATOR_RUNTIME_SOURCE: str = _load_embedded_validator_runtime_source()


__all__ = [
    "FILE_INPUT_VALIDATION_REFUSAL_CODE",
    "FILE_MODEL_VALIDATOR_RUNTIME_SOURCE",
    "compile_file_input_model_schema",
    "validate_file_input_payload",
    "validate_json_against_schema",
]
