"""Single-source pure-stdlib JSON Schema subset validator for pipeline file inputs.

Imported directly by ``cruxible_client.contracts._file_model_schema`` for local
``pipe.test(...)`` validation AND embedded verbatim (everything after the
``_EMBEDDED_RUNTIME_MARKER`` line) into generated ``cas_python`` shims by
``cruxible_core.providers.cas_code``.

IMPORTANT: Keep everything below the embedded runtime marker 100% pure Python
3.11+ stdlib with ``_cruxible_*`` / ``__cruxible_*__`` prefixed identifiers and
NO ``from __future__ import annotations`` so it can be embedded mid-file inside
generated provider shims without colliding with user reducer symbols.
"""

# --- BEGIN EMBEDDED RUNTIME ---
import json as _cruxible_json
import math as _cruxible_math
import re as _cruxible_re
from collections.abc import Mapping as _cruxible_Mapping
from datetime import date as _cruxible_date
from datetime import datetime as _cruxible_datetime
from fractions import Fraction as _cruxible_Fraction
from typing import Any as _cruxible_Any

_CRUXIBLE_FLOAT_LITERAL_TAG = "__cruxible_float__"


def __cruxible_as_fraction__(_raw: _cruxible_Any) -> _cruxible_Fraction | None:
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


def __cruxible_matches_literal__(_val: _cruxible_Any, _exp: _cruxible_Any) -> bool:
    if (
        isinstance(_exp, _cruxible_Mapping)
        and len(_exp) == 1
        and _CRUXIBLE_FLOAT_LITERAL_TAG in _exp
    ):
        if isinstance(_val, bool) or not isinstance(_val, (int, float)):
            return False
        _vf = __cruxible_as_fraction__(_val)
        _ef = __cruxible_as_fraction__(_exp[_CRUXIBLE_FLOAT_LITERAL_TAG])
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
            and all(__cruxible_matches_literal__(_a, _b) for _a, _b in zip(_val, _exp, strict=True))
        )
    if isinstance(_exp, _cruxible_Mapping):
        return (
            isinstance(_val, _cruxible_Mapping)
            and set(_val.keys()) == set(_exp.keys())
            and all(__cruxible_matches_literal__(_val[_k], _exp[_k]) for _k in _exp)
        )
    return bool(_val == _exp)


def __cruxible_check_type__(_val: _cruxible_Any, _exp: str) -> bool:
    if _exp == "null":
        return _val is None
    if _exp == "boolean":
        return isinstance(_val, bool)
    if _exp == "integer":
        return isinstance(_val, int) and not isinstance(_val, bool)
    if _exp == "number":
        return isinstance(_val, (int, float)) and not isinstance(_val, bool)
    if _exp == "string":
        return isinstance(_val, str)
    if _exp == "array":
        return isinstance(_val, list)
    if _exp == "object":
        return isinstance(_val, dict)
    return False


def __cruxible_validate_json_schema__(
    _val: _cruxible_Any,
    _sch: _cruxible_Mapping[str, _cruxible_Any],
    _path: str = "$",
) -> list[str]:
    _errs: list[str] = []

    if "allOf" in _sch and isinstance(_sch["allOf"], list):
        for _sub in _sch["allOf"]:
            if isinstance(_sub, _cruxible_Mapping):
                _errs.extend(__cruxible_validate_json_schema__(_val, _sub, _path))
            elif _sub is False:
                _errs.append(f"{_path}: value rejected by false schema")

    if "anyOf" in _sch and isinstance(_sch["anyOf"], list):
        _berrs: list[list[str]] = []
        _matched_any = False
        for _sub in _sch["anyOf"]:
            if isinstance(_sub, _cruxible_Mapping):
                _se = __cruxible_validate_json_schema__(_val, _sub, _path)
                if not _se:
                    _matched_any = True
                    break
                _berrs.append(_se)
            elif _sub is True:
                _matched_any = True
                break
            elif _sub is False:
                _berrs.append([f"{_path}: value rejected by false schema"])
        if not _matched_any:
            _detail = _berrs[0][0] if _berrs else "no variants"
            _errs.append(f"{_path}: value did not match any allowed schema variant ({_detail})")

    if "oneOf" in _sch and isinstance(_sch["oneOf"], list):
        _matched = 0
        _first: str | None = None
        for _sub in _sch["oneOf"]:
            if isinstance(_sub, _cruxible_Mapping):
                _se = __cruxible_validate_json_schema__(_val, _sub, _path)
                if not _se:
                    _matched += 1
                elif _first is None:
                    _first = _se[0]
            elif _sub is True:
                _matched += 1
            elif _sub is False and _first is None:
                _first = f"{_path}: value rejected by false schema"
        if _matched != 1:
            _m_msg = _first or "ambiguous"
            _errs.append(f"{_path}: value must match exactly one schema variant ({_m_msg})")

    if "const" in _sch and not __cruxible_matches_literal__(_val, _sch["const"]):
        _errs.append(f"{_path}: expected constant {_sch['const']!r}, got {_val!r}")

    if "enum" in _sch and isinstance(_sch["enum"], list):
        if not any(__cruxible_matches_literal__(_val, _item) for _item in _sch["enum"]):
            _errs.append(f"{_path}: value {_val!r} not in allowed enum {_sch['enum']!r}")

    _et = _sch.get("type")
    if isinstance(_et, str):
        if not __cruxible_check_type__(_val, _et):
            _errs.append(f"{_path}: expected {_et}, got {type(_val).__name__}")
            return _errs
    elif isinstance(_et, list):
        if not any(__cruxible_check_type__(_val, str(_t)) for _t in _et):
            _errs.append(f"{_path}: expected one of {_et!r}, got {type(_val).__name__}")
            return _errs

    if isinstance(_val, str):
        _ml = _sch.get("minLength")
        if isinstance(_ml, int) and not isinstance(_ml, bool) and len(_val) < _ml:
            _errs.append(f"{_path}: string length {len(_val)} < minLength {_ml}")
        _xl = _sch.get("maxLength")
        if isinstance(_xl, int) and not isinstance(_xl, bool) and len(_val) > _xl:
            _errs.append(f"{_path}: string length {len(_val)} > maxLength {_xl}")
        _pat = _sch.get("pattern")
        if isinstance(_pat, str) and _cruxible_re.search(_pat, _val) is None:
            _errs.append(f"{_path}: string {_val!r} does not match pattern {_pat!r}")
        _fmt = _sch.get("format")
        if _fmt == "date":
            try:
                _cruxible_date.fromisoformat(_val)
            except ValueError:
                _errs.append(f"{_path}: invalid ISO date {_val!r}")
        elif _fmt == "date-time":
            try:
                _cruxible_datetime.fromisoformat(_val.replace("Z", "+00:00"))
            except ValueError:
                _errs.append(f"{_path}: invalid ISO date-time {_val!r}")

    if isinstance(_val, (int, float)) and not isinstance(_val, bool):
        _vfrac = __cruxible_as_fraction__(_val)
        _mn = __cruxible_as_fraction__(_sch.get("minimum"))
        if _vfrac is not None and _mn is not None and _vfrac < _mn:
            _errs.append(f"{_path}: value {_val} < minimum {_sch['minimum']}")
        _mx = __cruxible_as_fraction__(_sch.get("maximum"))
        if _vfrac is not None and _mx is not None and _vfrac > _mx:
            _errs.append(f"{_path}: value {_val} > maximum {_sch['maximum']}")
        _emn = __cruxible_as_fraction__(_sch.get("exclusiveMinimum"))
        if _vfrac is not None and _emn is not None and _vfrac <= _emn:
            _errs.append(f"{_path}: value {_val} <= exclusiveMinimum {_sch['exclusiveMinimum']}")
        _emx = __cruxible_as_fraction__(_sch.get("exclusiveMaximum"))
        if _vfrac is not None and _emx is not None and _vfrac >= _emx:
            _errs.append(f"{_path}: value {_val} >= exclusiveMaximum {_sch['exclusiveMaximum']}")
        if "multipleOf" in _sch and _sch["multipleOf"] is not None:
            _mof = __cruxible_as_fraction__(_sch.get("multipleOf"))
            if _vfrac is None or _mof is None or _mof == 0 or (_vfrac % _mof) != 0:
                _errs.append(f"{_path}: value {_val} is not a multiple of {_sch['multipleOf']}")

    if isinstance(_val, list):
        _mi = _sch.get("minItems")
        if isinstance(_mi, int) and not isinstance(_mi, bool) and len(_val) < _mi:
            _errs.append(f"{_path}: array length {len(_val)} < minItems {_mi}")
        _xi = _sch.get("maxItems")
        if isinstance(_xi, int) and not isinstance(_xi, bool) and len(_val) > _xi:
            _errs.append(f"{_path}: array length {len(_val)} > maxItems {_xi}")
        _pi = _sch.get("prefixItems")
        if isinstance(_pi, list):
            for _idx, _isch in enumerate(_pi):
                if _idx < len(_val) and isinstance(_isch, _cruxible_Mapping):
                    _errs.extend(
                        __cruxible_validate_json_schema__(_val[_idx], _isch, f"{_path}[{_idx}]")
                    )
        _isch = _sch.get("items")
        _start = len(_pi) if isinstance(_pi, list) else 0
        if _isch is False:
            if len(_val) > _start:
                _errs.append(f"{_path}: unexpected extra array item at index {_start}")
        elif isinstance(_isch, _cruxible_Mapping):
            for _idx in range(_start, len(_val)):
                _errs.extend(
                    __cruxible_validate_json_schema__(_val[_idx], _isch, f"{_path}[{_idx}]")
                )

    if isinstance(_val, dict):
        _req = _sch.get("required")
        if isinstance(_req, list):
            for _rk in _req:
                if _rk not in _val:
                    _errs.append(f"{_path}: missing required field {_rk!r}")
        _props = _sch.get("properties")
        _pmap = _props if isinstance(_props, _cruxible_Mapping) else {}
        for _k, _v in _val.items():
            if _k in _pmap and isinstance(_pmap[_k], _cruxible_Mapping):
                _errs.extend(__cruxible_validate_json_schema__(_v, _pmap[_k], f"{_path}.{_k}"))
            else:
                _ap = _sch.get("additionalProperties", True)
                if _ap is False:
                    _errs.append(f"{_path}: unexpected field {_k!r}")
                elif isinstance(_ap, _cruxible_Mapping):
                    _errs.extend(__cruxible_validate_json_schema__(_v, _ap, f"{_path}.{_k}"))

    return _errs


def __cruxible_validate_file_payload__(
    _raw_bytes: bytes,
    _sch: _cruxible_Mapping[str, _cruxible_Any],
    _input_name: str,
    _path_label: str | None = None,
) -> tuple[bool, str | None]:
    _where = f"{_input_name!r} ({_path_label})" if _path_label else repr(_input_name)
    try:
        _text = _raw_bytes.decode("utf-8")
    except UnicodeDecodeError as _exc:
        return False, f"file input {_where} is not valid UTF-8: {_exc}"
    try:
        _doc = _cruxible_json.loads(_text)
    except ValueError as _exc:
        return False, f"file input {_where} is not valid JSON: {_exc}"
    _errs = __cruxible_validate_json_schema__(_doc, _sch)
    if _errs:
        return False, f"file input {_where} failed model validation: " + "; ".join(_errs[:5])
    return True, None


def __cruxible_validate_file_view__(
    _view: _cruxible_Any,
    _sch: _cruxible_Mapping[str, _cruxible_Any],
    _input_name: str,
) -> str | None:
    _coord = getattr(_view, "coordinate", None)
    _pl = _coord.get("relative_path") if isinstance(_coord, _cruxible_Mapping) else None
    _ok, _err = __cruxible_validate_file_payload__(
        _view.raw_bytes,
        _sch,
        _input_name,
        _pl if isinstance(_pl, str) else None,
    )
    return None if _ok else _err
