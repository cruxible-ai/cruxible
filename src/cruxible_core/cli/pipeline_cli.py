"""Implementation of the four-verb ``cruxible pipeline`` CLI.

Exactly four verbs:
1. ``cruxible pipeline plan <target>`` (with optional ``--write-types``)
2. ``cruxible pipeline test <target>`` (default, ``--isolated --inputs ...``, or ``--from-run``)
3. ``cruxible pipeline stage <target>`` (creation AND revision; ``--expect-new`` /
   ``--expect-existing``; keeps review, approval, activation, and Line enablement separate)
4. ``cruxible pipeline replay <RUN-ID>`` (daemon pinned original replay)

Target syntax: ``<module_or_path.py>:<attr>``. Delegates directly to the Cruxible SDK
with zero second authoring language or driver script.
"""

from __future__ import annotations

import dataclasses
import importlib
import importlib.util
import json
import sys
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

import click

from cruxible_core.cli.commands import _common
from cruxible_core.errors import ConfigError

if TYPE_CHECKING:
    from cruxible_client import Cruxible, Pipeline


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat().replace("+00:00", "Z")
    if hasattr(value, "model_dump") and callable(value.model_dump):
        return _json_safe(value.model_dump(mode="json"))
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: _json_safe(getattr(value, f.name)) for f in dataclasses.fields(value)}
    if isinstance(value, Mapping):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_json_safe(v) for v in value]
    return str(value)


def _parse_kv_pairs(items: Sequence[str], *, flag: str) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for raw in items:
        if "=" not in raw:
            raise ConfigError(f"{flag} expects KEY=VALUE, got {raw!r}.")
        k, v = raw.split("=", 1)
        k = k.strip()
        if not k:
            raise ConfigError(f"{flag} key cannot be empty in {raw!r}.")
        parsed[k] = v
    return parsed


def load_pipeline_target(target: str) -> tuple[Pipeline, Path | None]:
    """Load a ``Pipeline`` object from ``<module_or_path.py>:<attr>``."""
    from cruxible_client.authoring.pipeline import Pipeline as _PipelineCls

    if ":" not in target:
        raise ConfigError(
            f"Pipeline target {target!r} must use '<module_or_path.py>:<attr>' syntax "
            "(for example, 'release_gate.py:gate')."
        )
    mod_or_path, attr = target.rsplit(":", 1)
    mod_or_path = mod_or_path.strip()
    attr = attr.strip()
    if not mod_or_path or not attr:
        raise ConfigError(
            f"Pipeline target {target!r} must name both a module/file path and attribute."
        )

    source_file: Path | None = None
    candidate = Path(mod_or_path).expanduser()
    if not candidate.is_file() and not candidate.is_absolute():
        ws = _common._root_ctx_obj().get("workspace")  # noqa: SLF001
        if ws is not None:
            ws_cand = Path(str(ws)) / mod_or_path
            if ws_cand.is_file():
                candidate = ws_cand

    if mod_or_path.endswith(".py") or candidate.is_file():
        if not candidate.is_file():
            raise ConfigError(f"Pipeline file {mod_or_path!r} does not exist.")
        resolved = candidate.resolve()
        source_file = resolved
        mod_name = f"_cruxible_pipeline_target_{resolved.stem}_{abs(hash(str(resolved))) % 100000}"
        spec = importlib.util.spec_from_file_location(mod_name, resolved)
        if spec is None or spec.loader is None:
            raise ConfigError(f"Could not load Python module from {resolved}.")
        mod = importlib.util.module_from_spec(spec)
        parent_str = str(resolved.parent)
        added_path = parent_str not in sys.path
        if added_path:
            sys.path.insert(0, parent_str)
        sys.modules[mod_name] = mod
        try:
            spec.loader.exec_module(mod)
        except Exception as exc:
            sys.modules.pop(mod_name, None)
            raise ConfigError(f"Failed importing pipeline target {target!r}: {exc}") from exc
        finally:
            if added_path and parent_str in sys.path:
                sys.path.remove(parent_str)
    else:
        try:
            mod = importlib.import_module(mod_or_path)
        except Exception as exc:
            raise ConfigError(f"Failed importing pipeline module {mod_or_path!r}: {exc}") from exc
        mod_file = getattr(mod, "__file__", None)
        if isinstance(mod_file, str) and mod_file.endswith(".py"):
            source_file = Path(mod_file).resolve()

    if not hasattr(mod, attr):
        raise ConfigError(
            f"Pipeline target {target!r}: attribute {attr!r} not found in {mod_or_path!r}."
        )
    obj = getattr(mod, attr)
    if not isinstance(obj, _PipelineCls):
        raise ConfigError(
            f"Pipeline target {target!r} resolved to {type(obj).__name__}, expected a Pipeline."
        )
    return obj, source_file


def _open_sdk(command_name: str) -> Cruxible:
    from cruxible_client import Cruxible as _CruxibleCls

    client = _common._get_client()  # noqa: SLF001
    if client is None:
        raise ConfigError(_common.no_daemon_message(command_name))
    instance_id = _common._require_instance_id()  # noqa: SLF001
    obj = _common._root_ctx_obj()  # noqa: SLF001
    ws_raw = obj.get("workspace")
    workspace = Path(str(ws_raw)).expanduser().resolve() if ws_raw else Path.cwd()
    return _CruxibleCls._from_client(  # noqa: SLF001
        client,
        instance_id=instance_id,
        workspace=workspace,
    )


def _emit_cli_refusal(
    *,
    code: str,
    message: str,
    as_json: bool,
    payload: Mapping[str, Any] | None = None,
) -> None:
    if as_json:
        body: dict[str, Any] = {
            "status": "refused",
            "error_code": code,
            "message": message,
        }
        if payload:
            body.update(_json_safe(payload))
        _common._emit_json(body)  # noqa: SLF001
    else:
        click.secho(f"Error ({code}): {message}", fg="red", err=True)
    sys.exit(1)


def run_pipeline_plan(
    *,
    target: str,
    write_types: bool,
    types_out: Path | None,
    line_name: str | None,
    mandate: str | None,
    expires: str | None,
    code: Path | None,
    bindings: Sequence[str],
    as_json: bool,
) -> None:
    """Execute ``cruxible pipeline plan <target>``."""
    from cruxible_client.authoring.pipeline import PipelineError

    pipe, _src = load_pipeline_target(target)
    cx = _open_sdk("cruxible pipeline plan")
    parsed_bindings = _parse_kv_pairs(bindings, flag="--binding") if bindings else None

    types_result = None
    try:
        if write_types:
            types_result = pipe.write_types(
                cx,
                out=types_out,
                code=code,
                cli_target=target,
            )
        plan = pipe.plan(
            cx,
            line_name=line_name,
            mandate=cast(Literal["propose", "settle", "none"] | None, mandate),
            expires=expires,
            code=code,
            bindings=parsed_bindings,
            cli_target=target,
        )
    except PipelineError as exc:
        _emit_cli_refusal(code="cruxible.pipeline.plan_refused", message=str(exc), as_json=as_json)
        return

    out: dict[str, Any] = {
        "pipeline": plan.name,
        "operation": plan.operation_kind,
        "procedure": plan.procedure_name,
        "capability": plan.capability_ref,
        "coordinate": _json_safe(plan.coordinate),
        "created_artifacts": list(plan.created_artifacts),
        "revised_artifacts": list(plan.revised_artifacts),
        "reused_artifacts": list(plan.reused_artifacts),
        "digest": plan.digest,
        "grant": _json_safe(plan.grant),
        "type_drift": _json_safe(plan.type_drift),
    }
    if types_result is not None:
        out["types_written"] = {
            "path": str(types_result.path),
            "written": types_result.written,
            "bindings_digest": types_result.bindings_digest,
            "symbols": list(types_result.symbols),
        }

    if as_json:
        _common._emit_json(out)  # noqa: SLF001
        return

    click.echo(f"Pipeline:  {plan.name} ({plan.operation_kind or 'plan'})")
    click.echo(f"Procedure: {plan.procedure_name}  Capability: {plan.capability_ref}")
    if plan.created_artifacts:
        click.echo(f"Create:    {', '.join(plan.created_artifacts)}")
    if plan.revised_artifacts:
        click.echo(f"Revise:    {', '.join(plan.revised_artifacts)}")
    if plan.grant is not None:
        click.echo(f"Grant:     line={plan.grant.line_name} mandate={plan.grant.mandate}")
    if types_result is not None:
        verb = "Wrote" if types_result.written else "Unchanged"
        click.echo(f"Types:     {verb} {types_result.path} ({', '.join(types_result.symbols)})")
    if plan.type_drift is not None:
        click.echo(f"TypeDrift: {plan.type_drift.status}")
        for diff in plan.type_drift.diffs:
            click.echo(f"  - {diff.detail}")
        if plan.type_drift.repair:
            click.echo(f"  Repair: {plan.type_drift.repair}")


def run_pipeline_test(
    *,
    target: str,
    isolated: bool,
    inputs_file: str | Path | None,
    from_run: str | None,
    evaluation_time: str | None,
    as_json: bool,
) -> None:
    """Execute ``cruxible pipeline test <target>``."""
    from cruxible_client.authoring.pipeline import PipelineError
    from cruxible_core.cli.payloads import payload_label, read_payload_text

    if isolated and from_run is not None:
        _emit_cli_refusal(
            code="cruxible.pipeline.invalid_test_mode",
            message="--isolated cannot be combined with --from-run.",
            as_json=as_json,
        )
        return
    if from_run is not None and inputs_file is not None:
        _emit_cli_refusal(
            code="cruxible.pipeline.invalid_test_mode",
            message="--inputs cannot be combined with --from-run.",
            as_json=as_json,
        )
        return

    pipe, _src = load_pipeline_target(target)
    fixture_inputs: dict[str, Any] | None = None
    if inputs_file is not None:
        input_path = str(inputs_file)
        label = payload_label(input_path)
        try:
            loaded = json.loads(read_payload_text(input_path))
        except Exception as exc:
            _emit_cli_refusal(
                code="cruxible.pipeline.invalid_inputs_file",
                message=f"Could not parse JSON inputs file {label}: {exc}",
                as_json=as_json,
            )
            return
        if not isinstance(loaded, dict):
            _emit_cli_refusal(
                code="cruxible.pipeline.invalid_inputs_file",
                message=(f"Inputs file {label} must contain a JSON object mapping input names."),
                as_json=as_json,
            )
            return
        fixture_inputs = loaded

    try:
        if isolated:
            # Strictly ZERO daemon / SDK client / network calls in isolated mode!
            result = pipe.test(
                isolated=True,
                inputs=fixture_inputs,
                evaluation_time=evaluation_time,
            )
        elif from_run is not None:
            cx = _open_sdk("cruxible pipeline test")
            result = pipe.test(cx, from_run=from_run)
        else:
            cx = _open_sdk("cruxible pipeline test")
            result = pipe.test(
                cx,
                inputs=fixture_inputs,
                evaluation_time=evaluation_time,
            )
    except PipelineError as exc:
        _emit_cli_refusal(code="cruxible.pipeline.test_refused", message=str(exc), as_json=as_json)
        return

    payload: dict[str, Any] = {
        "pipeline": pipe.name,
        "status": result.status,
        "settled": result.settled,
        "isolated": result.isolated,
        "writes": _json_safe(result.writes),
        "holds": _json_safe(result.holds),
        "refusal": _json_safe(result.refusal),
        "step_outputs": _json_safe(result.step_outputs),
    }
    if result.from_run is not None:
        payload["from_run"] = result.from_run
        payload["recorded"] = _json_safe(result.recorded)
        payload["simulated"] = _json_safe(result.simulated)
        payload["matched"] = result.matched

    if as_json:
        _common._emit_json(payload)  # noqa: SLF001
    else:
        click.echo(f"Pipeline: {pipe.name}  Status: {result.status}  Settled: {result.settled}")
        if result.from_run is not None:
            click.echo(f"FromRun:  {result.from_run}  Matched: {result.matched}")
        if result.refusal is not None:
            click.secho(
                f"Refused ({result.refusal.code}): {result.refusal.message}",
                fg="red",
                err=True,
            )
        else:
            for rs, rows in result.writes.items():
                click.echo(f"  {rs}: {len(rows)} row(s)")
            if result.holds:
                click.echo(f"  holds: {len(result.holds)} hold(s)")

    if result.status == "refused":
        sys.exit(1)


def run_pipeline_stage(
    *,
    target: str,
    expect_new: bool,
    expect_existing: bool,
    because: str | None,
    line_name: str | None,
    mandate: str | None,
    expires: str | None,
    expires_at: str | None,
    valid_from: str | None,
    renew_mandate: bool,
    replace_mandate: str | None,
    mandate_name: str | None,
    code: Path | None,
    bindings: Sequence[str],
    dry_run: bool,
    as_json: bool,
) -> None:
    """Execute ``cruxible pipeline stage <target>`` (creation or revision; separate approval)."""
    from cruxible_client.authoring.pipeline import PipelineError
    from cruxible_client.authoring.tx import TxRefusalError

    if expect_new and expect_existing:
        _emit_cli_refusal(
            code="cruxible.pipeline.conflicting_expectations",
            message="Pass at most one of --expect-new or --expect-existing, not both.",
            as_json=as_json,
        )
        return

    pipe, _src = load_pipeline_target(target)
    cx = _open_sdk("cruxible pipeline stage")
    parsed_bindings = _parse_kv_pairs(bindings, flag="--binding") if bindings else None
    rationale = because or f"Stage pipeline {pipe.name}"

    try:
        # Compute non-mutating operation preview ('create' vs 'revise') before staging.
        plan = pipe.plan(
            cx,
            line_name=line_name,
            mandate=cast(Literal["propose", "settle", "none"] | None, mandate),
            expires=expires,
            expires_at=expires_at,
            valid_from=valid_from,
            renew_mandate=renew_mandate,
            replace_mandate=replace_mandate,
            mandate_name=mandate_name,
            code=code,
            bindings=parsed_bindings,
            cli_target=target,
        )
        # Keep review, approval, activation, and Line enablement strictly separate:
        # accept="never" submits a governed proposal (or dry-run preview) with enable=False.
        with cx.tx(because=rationale, accept="never", dry_run=dry_run) as tx:
            tx.stage(
                pipe,
                bindings=parsed_bindings,
                mandate=cast(Literal["propose", "settle", "none"] | None, mandate),
                expires=expires,
                expires_at=expires_at,
                valid_from=valid_from,
                renew_mandate=renew_mandate,
                replace_mandate=replace_mandate,
                mandate_name=mandate_name,
                line_name=line_name,
                code=code,
                enable=False,
                expect_new=expect_new,
                expect_existing=expect_existing,
                _cli_target=target,
            )
    except (PipelineError, TxRefusalError) as exc:
        code_str = getattr(exc, "error_code", None) or "cruxible.pipeline.stage_refused"
        _emit_cli_refusal(code=str(code_str), message=str(exc), as_json=as_json)
        return

    receipt = tx.receipt
    payload: dict[str, Any] = {
        "pipeline": pipe.name,
        "operation": plan.operation_kind,
        "dry_run": dry_run,
        "status": receipt.status if receipt is not None else None,
        "proposal_id": receipt.proposal_id if receipt is not None else None,
        "coordinate": _json_safe(receipt.coordinate) if receipt is not None else None,
        "grant": _json_safe(plan.grant),
        "created_artifacts": list(plan.created_artifacts),
        "revised_artifacts": list(plan.revised_artifacts),
        "reused_artifacts": list(plan.reused_artifacts),
        "next": (
            f"cruxible proposal review {receipt.proposal_id}"
            if receipt is not None and receipt.proposal_id
            else None
        ),
    }

    if as_json:
        _common._emit_json(payload)  # noqa: SLF001
        return

    click.echo(
        f"Pipeline:  {pipe.name} ({plan.operation_kind or 'stage'})  Status: {payload['status']}"
    )
    if payload["proposal_id"]:
        click.echo(f"Proposal:  {payload['proposal_id']}")
    if plan.grant is not None:
        click.echo(f"Grant:     line={plan.grant.line_name} mandate={plan.grant.mandate}")
    if payload["next"]:
        click.echo(f"Next:      {payload['next']}")


def run_pipeline_replay(
    *,
    run_id: str,
    as_json: bool,
) -> None:
    """Execute ``cruxible pipeline replay <RUN-ID>`` (daemon pinned original replay)."""
    cx = _open_sdk("cruxible pipeline replay")
    result = cx.replay(run_id)
    payload = _json_safe(result)

    if as_json:
        _common._emit_json(payload)  # noqa: SLF001
        return

    click.echo(f"Replay:    {result.run_id} ({result.procedure_name})  Matched: {result.matched}")
    click.echo(f"BoundAt:   {result.bound_coordinate.git_oid}")
    if result.replayed_refusal is not None:
        click.echo(f"Refusal:   {result.replayed_refusal.code}: {result.replayed_refusal.message}")
    elif isinstance(result.replayed, Mapping) and isinstance(
        result.replayed.get("writes"), Mapping
    ):
        for rs, rows in result.replayed["writes"].items():
            count = len(rows) if isinstance(rows, list) else 1
            click.echo(f"  {rs}: {count} row(s)")


__all__ = [
    "load_pipeline_target",
    "run_pipeline_plan",
    "run_pipeline_replay",
    "run_pipeline_stage",
    "run_pipeline_test",
]
