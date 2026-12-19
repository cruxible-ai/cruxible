"""Deterministic module naming and source rendering for CAS Python providers."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from cruxible_client.contracts._file_model_schema import (
    FILE_INPUT_VALIDATION_REFUSAL_CODE,
    FILE_MODEL_VALIDATOR_RUNTIME_SOURCE,
)
from cruxible_client.contracts._provider_shared import PipelineCasBindingMeta


def cas_python_module_name(source_digest: str) -> str:
    """Deterministic Python module identifier for one CAS Python source digest."""

    return f"cruxible_cas_{source_digest.removeprefix('sha256:')[:24]}"


def _render_cas_step_operation_block(
    *,
    entry_symbol: str,
    op_symbol: str,
    function_name: str,
    operation_name: str,
    serves: tuple[str, ...],
    input_contract: str,
    output_contract: str,
    out_capture_field: str | None,
    record_sets: tuple[str, ...],
    capture_inputs: tuple[str, ...],
    step_capture_inputs: tuple[tuple[str, str | None], ...],
    optional_files: tuple[str, ...],
    observed_at_field: str | None,
    item_holds: bool,
    is_intermediate: bool,
    refusals: Mapping[str, str],
    description: str,
    file_input_schemas: Mapping[str, Any] | None = None,
) -> str:
    refusals_literal = repr(dict(refusals)) if refusals else "None"
    safe_op = re.sub(r"[^a-zA-Z0-9_]", "_", operation_name)
    op_cls_name = f"__CruxibleDeriveOpCls_{safe_op}__"
    schema_check_code = ""
    if file_input_schemas:
        schema_dict = dict(file_input_schemas)
        schema_check_code = (
            f"    for _f_name, _f_sch in {schema_dict!r}.items():\n"
            "        _f_val = _user_kwargs.get(_f_name)\n"
            "        if _f_val is None:\n"
            "            continue\n"
            "        _f_views = _f_val if isinstance(_f_val, (list, tuple)) else [_f_val]\n"
            "        for _f_view in _f_views:\n"
            "            if _f_view is None:\n"
            "                continue\n"
            "            _f_err = __cruxible_validate_file_view__(_f_view, _f_sch, _f_name)\n"
            "            if _f_err is not None:\n"
            f"                raise _cruxible_decline(\n"
            f"                    {FILE_INPUT_VALIDATION_REFUSAL_CODE!r},\n"
            "                    _f_err[:1024],\n"
            "                    repair=(\n"
            "                        'Fix the input file to match the declared '\n"
            "                        'Read.file(..., model=...) schema.'\n"
            "                    ),\n"
            "                )\n"
        )
    return (
        f"def {entry_symbol}(**kwargs):\n"
        f"    _fn = {function_name}\n"
        f"    _obs_field = {observed_at_field!r}\n"
        "    _user_kwargs = (\n"
        "        {_k: _v for _k, _v in kwargs.items() if _k != _obs_field}\n"
        "        if _obs_field is not None\n"
        "        else kwargs\n"
        "    )\n"
        "    _user_kwargs = dict(_user_kwargs)\n"
        f"    for _name in {optional_files!r}:\n"
        "        _files = _user_kwargs[_name]\n"
        "        if len(_files) > 1:\n"
        "            raise ValueError(f'optional file {_name!r} has multiple matches')\n"
        "        _user_kwargs[_name] = _files[0] if _files else None\n"
        f"{schema_check_code}"
        f"    for _sname, _unwrap_key in {step_capture_inputs!r}:\n"
        "        if _sname in _user_kwargs and _user_kwargs[_sname] is not None:\n"
        "            _sdoc = _user_kwargs[_sname].json()\n"
        "            if (\n"
        "                _unwrap_key is not None\n"
        "                and isinstance(_sdoc, _cruxible_Mapping)\n"
        "                and set(_sdoc.keys()) == {_unwrap_key}\n"
        "            ):\n"
        "                _user_kwargs[_sname] = _sdoc[_unwrap_key]\n"
        "            else:\n"
        "                _user_kwargs[_sname] = _sdoc\n"
        "    _sig = _cruxible_inspect.signature(_fn)\n"
        "    _has_var_kw = any(\n"
        "        _p.kind is _cruxible_inspect.Parameter.VAR_KEYWORD\n"
        "        for _p in _sig.parameters.values()\n"
        "    )\n"
        "    _call_args = (\n"
        "        _user_kwargs\n"
        "        if _has_var_kw\n"
        "        else {_k: _v for _k, _v in _user_kwargs.items() if _k in _sig.parameters}\n"
        "    )\n"
        "    _returned = _fn(**_call_args)\n"
        "    if isinstance(_returned, _cruxible_ProviderResult):\n"
        "        return _returned\n"
        f"    _out_field = {out_capture_field!r}\n"
        f"    _record_sets = {record_sets!r}\n"
        f"    _is_intermediate = {is_intermediate!r}\n"
        "    if (\n"
        "        _out_field is not None\n"
        "        and isinstance(_returned, _cruxible_Mapping)\n"
        "        and _out_field in _returned\n"
        "        and isinstance(_returned[_out_field], _cruxible_Mapping)\n"
        "        and 'body_base64' in _returned[_out_field]\n"
        "    ):\n"
        "        return dict(_returned)\n"
        "    if _out_field is None:\n"
        "        return _returned\n"
        "    if _is_intermediate:\n"
        "        _doc = {'value': _returned}\n"
        "        _extra = {}\n"
        "    else:\n"
        "        if isinstance(_returned, list) and len(_record_sets) == 1:\n"
        "            _doc = {_record_sets[0]: _returned}\n"
        "        elif isinstance(_returned, _cruxible_Mapping):\n"
        "            _doc = dict(_returned)\n"
        "        else:\n"
        "            raise TypeError(\n"
        "                f'pipeline reducer {_fn.__name__!r} must return a mapping '\n"
        "                f'(or list of rows for a single-target pipeline), not '\n"
        "                f'{type(_returned).__name__}'\n"
        "            )\n"
        f"        _extra = {{'holds': _doc.get('holds', [])}} if {item_holds!r} else {{}}\n"
        "    _sources = []\n"
        f"    for _cap_name in {capture_inputs!r}:\n"
        "        if _cap_name in kwargs:\n"
        "            _sources.extend(__cruxible_pipeline_collect_captures__(kwargs[_cap_name]))\n"
        "    if _sources:\n"
        "        _capture = _cruxible_derived_capture(_doc, derived_from=_sources)\n"
        "        return {**_extra, _out_field: _capture}\n"
        "    _obs_raw = kwargs.get(_obs_field) if _obs_field is not None else None\n"
        "    if not isinstance(_obs_raw, str) or not _obs_raw:\n"
        "        raise ValueError(\n"
        "            'state-only pipeline reducer requires a canonical observation timestamp'\n"
        "        )\n"
        "    _obs_dt = _cruxible_datetime.fromisoformat(_obs_raw.replace('Z', '+00:00'))\n"
        "    if _obs_dt.tzinfo is None or _obs_dt.utcoffset() is None:\n"
        "        raise ValueError(\n"
        "            'state-only pipeline observation timestamp must be timezone-aware'\n"
        "        )\n"
        "    _obs_dt = _obs_dt.astimezone(_cruxible_timezone.utc)\n"
        "    _capture = _cruxible_derived_capture(_doc, observed_at=_obs_dt)\n"
        "    return {**_extra, _out_field: _capture}\n\n"
        f"class {op_cls_name}(_cruxible_DeriveOperation):\n"
        "    def __call__(self, context):\n"
        "        _payload = dict(context.input)\n"
        f"        _obs_field = {observed_at_field!r}\n"
        "        if _obs_field is not None and not _payload.get(_obs_field):\n"
        "            _coords = getattr(context, 'coordinates', None)\n"
        "            _eval_time = (\n"
        "                _coords.get('evaluation_time')\n"
        "                if isinstance(_coords, _cruxible_Mapping)\n"
        "                else None\n"
        "            )\n"
        "            if isinstance(_eval_time, str) and _eval_time:\n"
        "                _payload[_obs_field] = _eval_time\n"
        "        return self.run(_payload)\n\n"
        f"{op_symbol} = {op_cls_name}(\n"
        f"    {entry_symbol},\n"
        f"    name={operation_name!r},\n"
        f"    serves={serves!r},\n"
        f"    input_contract={input_contract!r},\n"
        f"    output_contract={output_contract!r},\n"
        f"    description={(description.strip() or function_name)!r},\n"
        f"    refusals={refusals_literal},\n"
        f"    capture_inputs={capture_inputs!r},\n"
        ")\n"
    )


def render_cas_python_shim(
    authored_source: bytes,
    *,
    binding: PipelineCasBindingMeta,
) -> bytes:
    """Append the deterministic ``__CruxiblePipelineDeriveOperation__`` wrapper(s)."""

    base_bytes = authored_source if authored_source.endswith(b"\n") else authored_source + b"\n"
    has_file_schemas = bool(binding.file_input_schemas) or any(
        bool(step_b.file_input_schemas) for step_b in binding.step_bindings
    )
    decline_import = "    decline as _cruxible_decline,\n" if has_file_schemas else ""
    validator_block = f"{FILE_MODEL_VALIDATOR_RUNTIME_SOURCE}\n" if has_file_schemas else ""
    header = (
        "\n\n# --- cruxible cas-python pipeline binding (generated) ---\n"
        "import inspect as _cruxible_inspect\n"
        "from collections.abc import Mapping as _cruxible_Mapping\n"
        "from datetime import datetime as _cruxible_datetime, timezone as _cruxible_timezone\n"
        "from cruxible_provider_runtime import (\n"
        "    CaptureView as _cruxible_CaptureView,\n"
        "    DeriveOperation as _cruxible_DeriveOperation,\n"
        "    ProviderResult as _cruxible_ProviderResult,\n"
        f"{decline_import}"
        "    derived_capture as _cruxible_derived_capture,\n"
        ")\n\n"
        f"{validator_block}"
        "def __cruxible_pipeline_collect_captures__(_value):\n"
        "    if isinstance(_value, _cruxible_CaptureView):\n"
        "        return [_value]\n"
        "    if isinstance(_value, (list, tuple)):\n"
        "        _out = []\n"
        "        for _item in _value:\n"
        "            _out.extend(__cruxible_pipeline_collect_captures__(_item))\n"
        "        return _out\n"
        "    return []\n\n"
    )
    if binding.step_bindings:
        blocks = [
            _render_cas_step_operation_block(
                entry_symbol=f"__cruxible_step_entry_{step_b.operation_name}__",
                op_symbol=f"__cruxible_step_op_{step_b.operation_name}__",
                function_name=step_b.function_name,
                operation_name=step_b.operation_name,
                serves=step_b.serves,
                input_contract=step_b.input_contract,
                output_contract=step_b.output_contract,
                out_capture_field=step_b.out_capture_field,
                record_sets=step_b.record_sets,
                capture_inputs=step_b.capture_inputs,
                step_capture_inputs=step_b.step_capture_inputs,
                optional_files=step_b.optional_files,
                observed_at_field=step_b.observed_at_field,
                item_holds=step_b.item_holds,
                is_intermediate=step_b.is_intermediate,
                refusals=step_b.refusals,
                description=step_b.description,
                file_input_schemas=step_b.file_input_schemas,
            )
            for step_b in binding.step_bindings
        ]
        return base_bytes + (header + "\n".join(blocks)).encode("utf-8")

    body = _render_cas_step_operation_block(
        entry_symbol="__cruxible_pipeline_entry__",
        op_symbol="__cruxible_pipeline_op__",
        function_name=binding.function_name,
        operation_name=binding.operation_name,
        serves=binding.serves,
        input_contract=binding.input_contract,
        output_contract=binding.output_contract,
        out_capture_field=binding.out_capture_field,
        record_sets=binding.record_sets,
        capture_inputs=binding.capture_inputs,
        step_capture_inputs=(),
        optional_files=binding.optional_files,
        observed_at_field=binding.observed_at_field,
        item_holds=binding.item_holds,
        is_intermediate=False,
        refusals=binding.refusals,
        description=binding.description,
        file_input_schemas=binding.file_input_schemas,
    )
    return base_bytes + (header + body).encode("utf-8")
