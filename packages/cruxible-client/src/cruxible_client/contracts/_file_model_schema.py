"""Pure-stdlib file-input model schema compilation and validation for pipelines.

Enforces ``Read.file(..., model=...)`` identically both locally in ``pipe.test(...)``
and inside live daemon-pinned ``cas_python`` provider execution with zero third-party
runtime dependencies inside the child process.
"""

from __future__ import annotations

import json
import math
import re
import sys
import types
from collections.abc import Mapping
from copy import deepcopy
from datetime import date, datetime
from decimal import Decimal
from fractions import Fraction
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

FILE_INPUT_VALIDATION_REFUSAL_CODE = "file_input_validation_failed"
_FLOAT_LITERAL_TAG = "__cruxible_float__"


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
        merged = {k: v for k, v in node.items() if k != "$ref"}
        inlined = _inline_json_schema_refs(
            deepcopy(target), defs, seen=seen | {def_name}, label=label
        )
        if isinstance(inlined, dict) and merged:
            extra = {
                k: _inline_json_schema_refs(v, defs, seen=seen, label=label)
                for k, v in merged.items()
            }
            inlined.update(extra)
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
_IGNORED_SCHEMA_METADATA_KEYS = frozenset({"default", "title", "description", "examples"})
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
    out: dict[str, Any] = {}
    for k, v in node.items():
        key = str(k)
        if key in _IGNORED_SCHEMA_METADATA_KEYS:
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
    return canonical


def _as_fraction(raw: Any) -> Fraction | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return Fraction(raw)
    if isinstance(raw, float):
        if not math.isfinite(raw):
            return None
        return Fraction(str(raw))
    if isinstance(raw, str):
        try:
            return Fraction(raw)
        except (ValueError, ZeroDivisionError):
            return None
    return None


def _matches_schema_literal(value: Any, expected: Any) -> bool:
    """Compare JSON runtime value against a canonicalized schema literal (enum/const)."""
    if isinstance(expected, Mapping) and len(expected) == 1 and _FLOAT_LITERAL_TAG in expected:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return False
        v_frac = _as_fraction(value)
        e_frac = _as_fraction(expected[_FLOAT_LITERAL_TAG])
        return v_frac is not None and e_frac is not None and v_frac == e_frac
    if isinstance(expected, bool):
        return isinstance(value, bool) and value is expected
    if expected is None:
        return value is None
    if isinstance(expected, (int, float)):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return False
        v_frac = _as_fraction(value)
        e_frac = _as_fraction(expected)
        return v_frac is not None and e_frac is not None and v_frac == e_frac
    if isinstance(expected, str):
        return isinstance(value, str) and value == expected
    if isinstance(expected, list):
        return (
            isinstance(value, list)
            and len(value) == len(expected)
            and all(_matches_schema_literal(a, b) for a, b in zip(value, expected, strict=True))
        )
    if isinstance(expected, Mapping):
        return (
            isinstance(value, Mapping)
            and set(value.keys()) == set(expected.keys())
            and all(_matches_schema_literal(value[k], expected[k]) for k in expected)
        )
    return bool(value == expected)


def _check_type_tag(value: Any, expected: str) -> bool:
    if expected == "null":
        return value is None
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "string":
        return isinstance(value, str)
    if expected == "array":
        return isinstance(value, list)
    if expected == "object":
        return isinstance(value, dict)
    return True


def validate_json_against_schema(
    value: Any,
    schema: Mapping[str, Any],
    *,
    path: str = "$",
) -> list[str]:
    """Pure-stdlib JSON Schema subset validator shared by local tests and live shims."""
    errors: list[str] = []

    if "anyOf" in schema and isinstance(schema["anyOf"], list):
        branch_errors: list[list[str]] = []
        for sub in schema["anyOf"]:
            if isinstance(sub, Mapping):
                sub_err = validate_json_against_schema(value, sub, path=path)
                if not sub_err:
                    return []
                branch_errors.append(sub_err)
        if branch_errors:
            return [
                f"{path}: value did not match any allowed schema variant ({branch_errors[0][0]})"
            ]

    if "oneOf" in schema and isinstance(schema["oneOf"], list):
        matched = 0
        first_err: str | None = None
        for sub in schema["oneOf"]:
            if isinstance(sub, Mapping):
                sub_err = validate_json_against_schema(value, sub, path=path)
                if not sub_err:
                    matched += 1
                elif first_err is None:
                    first_err = sub_err[0]
        if matched != 1:
            return [
                f"{path}: value must match exactly one schema variant ({first_err or 'ambiguous'})"
            ]
        return []

    if "const" in schema and not _matches_schema_literal(value, schema["const"]):
        return [f"{path}: expected constant {schema['const']!r}, got {value!r}"]

    if "enum" in schema and isinstance(schema["enum"], list):
        if not any(_matches_schema_literal(value, item) for item in schema["enum"]):
            return [f"{path}: value {value!r} not in allowed enum {schema['enum']!r}"]

    expected_type = schema.get("type")
    if isinstance(expected_type, str):
        if not _check_type_tag(value, expected_type):
            return [f"{path}: expected {expected_type}, got {type(value).__name__}"]
    elif isinstance(expected_type, list):
        if not any(_check_type_tag(value, str(t)) for t in expected_type):
            return [f"{path}: expected one of {expected_type!r}, got {type(value).__name__}"]

    if isinstance(value, str):
        min_len = schema.get("minLength")
        if isinstance(min_len, int) and len(value) < min_len:
            errors.append(f"{path}: string length {len(value)} < minLength {min_len}")
        max_len = schema.get("maxLength")
        if isinstance(max_len, int) and len(value) > max_len:
            errors.append(f"{path}: string length {len(value)} > maxLength {max_len}")
        pattern = schema.get("pattern")
        if isinstance(pattern, str) and re.search(pattern, value) is None:
            errors.append(f"{path}: string {value!r} does not match pattern {pattern!r}")
        fmt = schema.get("format")
        if fmt == "date":
            try:
                date.fromisoformat(value)
            except ValueError:
                errors.append(f"{path}: invalid ISO date {value!r}")
        elif fmt == "date-time":
            try:
                datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                errors.append(f"{path}: invalid ISO date-time {value!r}")

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        val_frac = _as_fraction(value)
        minimum = _as_fraction(schema.get("minimum"))
        if val_frac is not None and minimum is not None and val_frac < minimum:
            errors.append(f"{path}: value {value} < minimum {schema['minimum']}")
        maximum = _as_fraction(schema.get("maximum"))
        if val_frac is not None and maximum is not None and val_frac > maximum:
            errors.append(f"{path}: value {value} > maximum {schema['maximum']}")
        exc_min = _as_fraction(schema.get("exclusiveMinimum"))
        if val_frac is not None and exc_min is not None and val_frac <= exc_min:
            errors.append(f"{path}: value {value} <= exclusiveMinimum {schema['exclusiveMinimum']}")
        exc_max = _as_fraction(schema.get("exclusiveMaximum"))
        if val_frac is not None and exc_max is not None and val_frac >= exc_max:
            errors.append(f"{path}: value {value} >= exclusiveMaximum {schema['exclusiveMaximum']}")
        if "multipleOf" in schema and schema["multipleOf"] is not None:
            multiple_of = _as_fraction(schema.get("multipleOf"))
            if val_frac is None or multiple_of is None or multiple_of == 0:
                errors.append(f"{path}: value {value} is not a multiple of {schema['multipleOf']}")
            elif (val_frac % multiple_of) != 0:
                errors.append(f"{path}: value {value} is not a multiple of {schema['multipleOf']}")

    if isinstance(value, list):
        min_items = schema.get("minItems")
        if isinstance(min_items, int) and len(value) < min_items:
            errors.append(f"{path}: array length {len(value)} < minItems {min_items}")
        max_items = schema.get("maxItems")
        if isinstance(max_items, int) and len(value) > max_items:
            errors.append(f"{path}: array length {len(value)} > maxItems {max_items}")
        prefix_items = schema.get("prefixItems")
        if isinstance(prefix_items, list):
            for idx, item_schema in enumerate(prefix_items):
                if idx < len(value) and isinstance(item_schema, Mapping):
                    errors.extend(
                        validate_json_against_schema(value[idx], item_schema, path=f"{path}[{idx}]")
                    )
        items_schema = schema.get("items")
        if isinstance(items_schema, Mapping):
            start_idx = len(prefix_items) if isinstance(prefix_items, list) else 0
            for idx in range(start_idx, len(value)):
                errors.extend(
                    validate_json_against_schema(value[idx], items_schema, path=f"{path}[{idx}]")
                )

    if isinstance(value, dict):
        required = schema.get("required")
        if isinstance(required, list):
            for req_key in required:
                if req_key not in value:
                    errors.append(f"{path}: missing required field {req_key!r}")
        props = schema.get("properties")
        prop_map = props if isinstance(props, Mapping) else {}
        for k, v in value.items():
            if k in prop_map and isinstance(prop_map[k], Mapping):
                errors.extend(validate_json_against_schema(v, prop_map[k], path=f"{path}.{k}"))
            else:
                add_props = schema.get("additionalProperties", True)
                if add_props is False:
                    errors.append(f"{path}: unexpected field {k!r}")
                elif isinstance(add_props, Mapping):
                    errors.extend(validate_json_against_schema(v, add_props, path=f"{path}.{k}"))

    return errors


def validate_file_input_payload(
    raw_bytes: bytes,
    schema: Mapping[str, Any],
    *,
    input_name: str,
    path_label: str | None = None,
) -> tuple[bool, str | None]:
    """Validate raw file input bytes against its compiled JSON schema."""
    where = f"{input_name!r} ({path_label})" if path_label else repr(input_name)
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        return False, f"file input {where} is not valid UTF-8: {exc}"
    try:
        doc = json.loads(text)
    except ValueError as exc:
        return False, f"file input {where} is not valid JSON: {exc}"
    errs = validate_json_against_schema(doc, schema)
    if errs:
        preview = "; ".join(errs[:5])
        return False, f"file input {where} failed model validation: {preview}"
    return True, None


# Pure-stdlib runtime source embedded into cas_python shims only when file_input_schemas is set.
FILE_MODEL_VALIDATOR_RUNTIME_SOURCE = """
import json as _cruxible_json
import math as _cruxible_math
import re as _cruxible_re
from datetime import date as _cruxible_date
from fractions import Fraction as _cruxible_Fraction

def __cruxible_as_fraction__(_raw):
    if isinstance(_raw, bool):
        return None
    if isinstance(_raw, int):
        return _cruxible_Fraction(_raw)
    if isinstance(_raw, float):
        if not _cruxible_math.isfinite(_raw):
            return None
        return _cruxible_Fraction(str(_raw))
    if isinstance(_raw, str):
        try:
            return _cruxible_Fraction(_raw)
        except (ValueError, ZeroDivisionError):
            return None
    return None

def __cruxible_matches_literal__(_val, _exp):
    if isinstance(_exp, _cruxible_Mapping) and len(_exp) == 1 and '__cruxible_float__' in _exp:
        if isinstance(_val, bool) or not isinstance(_val, (int, float)):
            return False
        _vf = __cruxible_as_fraction__(_val)
        _ef = __cruxible_as_fraction__(_exp['__cruxible_float__'])
        return _vf is not None and _ef is not None and _vf == _ef
    if isinstance(_exp, bool):
        return isinstance(_val, bool) and _val is _exp
    if _exp is None:
        return _val is None
    if isinstance(_exp, (int, float)):
        if isinstance(_val, bool) or not isinstance(_val, (int, float)):
            return False
        _vf = __cruxible_as_fraction__(_val)
        _ef = __cruxible_as_fraction__(_exp)
        return _vf is not None and _ef is not None and _vf == _ef
    if isinstance(_exp, str):
        return isinstance(_val, str) and _val == _exp
    if isinstance(_exp, list):
        return (
            isinstance(_val, list)
            and len(_val) == len(_exp)
            and all(__cruxible_matches_literal__(_a, _b) for _a, _b in zip(_val, _exp))
        )
    if isinstance(_exp, _cruxible_Mapping):
        return (
            isinstance(_val, _cruxible_Mapping)
            and set(_val.keys()) == set(_exp.keys())
            and all(__cruxible_matches_literal__(_val[_k], _exp[_k]) for _k in _exp)
        )
    return bool(_val == _exp)

def __cruxible_check_type__(_val, _exp):
    if _exp == 'null':
        return _val is None
    if _exp == 'boolean':
        return isinstance(_val, bool)
    if _exp == 'integer':
        return isinstance(_val, int) and not isinstance(_val, bool)
    if _exp == 'number':
        return isinstance(_val, (int, float)) and not isinstance(_val, bool)
    if _exp == 'string':
        return isinstance(_val, str)
    if _exp == 'array':
        return isinstance(_val, list)
    if _exp == 'object':
        return isinstance(_val, dict)
    return True

def __cruxible_validate_json_schema__(_val, _sch, _path='$'):
    _errs = []
    if 'anyOf' in _sch and isinstance(_sch['anyOf'], list):
        _berrs = []
        for _sub in _sch['anyOf']:
            if isinstance(_sub, _cruxible_Mapping):
                _se = __cruxible_validate_json_schema__(_val, _sub, _path)
                if not _se:
                    return []
                _berrs.append(_se)
        if _berrs:
            return [f'{_path}: value did not match any allowed schema variant ({_berrs[0][0]})']
    if 'oneOf' in _sch and isinstance(_sch['oneOf'], list):
        _matched = 0
        _first = None
        for _sub in _sch['oneOf']:
            if isinstance(_sub, _cruxible_Mapping):
                _se = __cruxible_validate_json_schema__(_val, _sub, _path)
                if not _se:
                    _matched += 1
                elif _first is None:
                    _first = _se[0]
        if _matched != 1:
            _m_msg = _first or 'ambiguous'
            return [f'{_path}: value must match exactly one schema variant ({_m_msg})']
        return []
    if 'const' in _sch and not __cruxible_matches_literal__(_val, _sch['const']):
        return [f'{_path}: expected constant {_sch["const"]!r}, got {_val!r}']
    if 'enum' in _sch and isinstance(_sch['enum'], list):
        if not any(__cruxible_matches_literal__(_val, _item) for _item in _sch['enum']):
            return [f'{_path}: value {_val!r} not in allowed enum {_sch["enum"]!r}']
    _et = _sch.get('type')
    if isinstance(_et, str):
        if not __cruxible_check_type__(_val, _et):
            return [f'{_path}: expected {_et}, got {type(_val).__name__}']
    elif isinstance(_et, list):
        if not any(__cruxible_check_type__(_val, str(_t)) for _t in _et):
            return [f'{_path}: expected one of {_et!r}, got {type(_val).__name__}']
    if isinstance(_val, str):
        _ml = _sch.get('minLength')
        if isinstance(_ml, int) and len(_val) < _ml:
            _errs.append(f'{_path}: string length {len(_val)} < minLength {_ml}')
        _xl = _sch.get('maxLength')
        if isinstance(_xl, int) and len(_val) > _xl:
            _errs.append(f'{_path}: string length {len(_val)} > maxLength {_xl}')
        _pat = _sch.get('pattern')
        if isinstance(_pat, str) and _cruxible_re.search(_pat, _val) is None:
            _errs.append(f'{_path}: string {_val!r} does not match pattern {_pat!r}')
        _fmt = _sch.get('format')
        if _fmt == 'date':
            try:
                _cruxible_date.fromisoformat(_val)
            except ValueError:
                _errs.append(f'{_path}: invalid ISO date {_val!r}')
        elif _fmt == 'date-time':
            try:
                _cruxible_datetime.fromisoformat(_val.replace('Z', '+00:00'))
            except ValueError:
                _errs.append(f'{_path}: invalid ISO date-time {_val!r}')
    if isinstance(_val, (int, float)) and not isinstance(_val, bool):
        _vfrac = __cruxible_as_fraction__(_val)
        _mn = __cruxible_as_fraction__(_sch.get('minimum'))
        if _vfrac is not None and _mn is not None and _vfrac < _mn:
            _errs.append(f'{_path}: value {_val} < minimum {_sch["minimum"]}')
        _mx = __cruxible_as_fraction__(_sch.get('maximum'))
        if _vfrac is not None and _mx is not None and _vfrac > _mx:
            _errs.append(f'{_path}: value {_val} > maximum {_sch["maximum"]}')
        _emn = __cruxible_as_fraction__(_sch.get('exclusiveMinimum'))
        if _vfrac is not None and _emn is not None and _vfrac <= _emn:
            _errs.append(f'{_path}: value {_val} <= exclusiveMinimum {_sch["exclusiveMinimum"]}')
        _emx = __cruxible_as_fraction__(_sch.get('exclusiveMaximum'))
        if _vfrac is not None and _emx is not None and _vfrac >= _emx:
            _errs.append(f'{_path}: value {_val} >= exclusiveMaximum {_sch["exclusiveMaximum"]}')
        if 'multipleOf' in _sch and _sch['multipleOf'] is not None:
            _mof = __cruxible_as_fraction__(_sch.get('multipleOf'))
            if _vfrac is None or _mof is None or _mof == 0 or (_vfrac % _mof) != 0:
                _errs.append(f'{_path}: value {_val} is not a multiple of {_sch["multipleOf"]}')
    if isinstance(_val, list):
        _mi = _sch.get('minItems')
        if isinstance(_mi, int) and len(_val) < _mi:
            _errs.append(f'{_path}: array length {len(_val)} < minItems {_mi}')
        _xi = _sch.get('maxItems')
        if isinstance(_xi, int) and len(_val) > _xi:
            _errs.append(f'{_path}: array length {len(_val)} > maxItems {_xi}')
        _pi = _sch.get('prefixItems')
        if isinstance(_pi, list):
            for _idx, _isch in enumerate(_pi):
                if _idx < len(_val) and isinstance(_isch, _cruxible_Mapping):
                    _errs.extend(
                        __cruxible_validate_json_schema__(_val[_idx], _isch, f'{_path}[{_idx}]')
                    )
        _isch = _sch.get('items')
        if isinstance(_isch, _cruxible_Mapping):
            _start = len(_pi) if isinstance(_pi, list) else 0
            for _idx in range(_start, len(_val)):
                _errs.extend(
                    __cruxible_validate_json_schema__(_val[_idx], _isch, f'{_path}[{_idx}]')
                )
    if isinstance(_val, dict):
        _req = _sch.get('required')
        if isinstance(_req, list):
            for _rk in _req:
                if _rk not in _val:
                    _errs.append(f'{_path}: missing required field {_rk!r}')
        _props = _sch.get('properties')
        _pmap = _props if isinstance(_props, _cruxible_Mapping) else {}
        for _k, _v in _val.items():
            if _k in _pmap and isinstance(_pmap[_k], _cruxible_Mapping):
                _errs.extend(__cruxible_validate_json_schema__(_v, _pmap[_k], f'{_path}.{_k}'))
            else:
                _ap = _sch.get('additionalProperties', True)
                if _ap is False:
                    _errs.append(f'{_path}: unexpected field {_k!r}')
                elif isinstance(_ap, _cruxible_Mapping):
                    _errs.extend(__cruxible_validate_json_schema__(_v, _ap, f'{_path}.{_k}'))
    return _errs

def __cruxible_validate_file_view__(_view, _sch, _input_name):
    _coord = getattr(_view, 'coordinate', None)
    _pl = _coord.get('relative_path') if isinstance(_coord, _cruxible_Mapping) else None
    _where = f'{_input_name!r} ({_pl})' if _pl else repr(_input_name)
    try:
        _text = _view.raw_bytes.decode('utf-8')
    except UnicodeDecodeError as _exc:
        return f'file input {_where} is not valid UTF-8: {_exc}'
    try:
        _doc = _cruxible_json.loads(_text)
    except ValueError as _exc:
        return f'file input {_where} is not valid JSON: {_exc}'
    _errs = __cruxible_validate_json_schema__(_doc, _sch)
    if _errs:
        return f'file input {_where} failed model validation: ' + '; '.join(_errs[:5])
    return None
""".lstrip()


__all__ = [
    "FILE_INPUT_VALIDATION_REFUSAL_CODE",
    "FILE_MODEL_VALIDATOR_RUNTIME_SOURCE",
    "compile_file_input_model_schema",
    "validate_file_input_payload",
    "validate_json_against_schema",
]
