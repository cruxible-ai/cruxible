"""B6: derived output CaptureContract grade enforcement and split runtime diagnostics."""

from __future__ import annotations

import base64
import hashlib
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from cruxible_client.contracts.artifacts import ArtifactIdentity, ArtifactLifecycle, ArtifactPin
from cruxible_client.contracts.authoring.inputs import LineInput
from cruxible_client.contracts.capture_contract_inputs import (
    CaptureContractInputRecord,
    lower_capture_contract_input,
)
from cruxible_client.contracts.captures import (
    capture_contract_path,
    render_capture_contract,
)
from cruxible_client.contracts.procedures.authored import (
    CallStep,
    InvokeStep,
    ProcedureSpec,
    ProjectStep,
)
from cruxible_client.contracts.procedures.line_specs import (
    LINE_DERIVE_OUTPUT_GRADE_MISMATCH,
    LineBinding,
    LineSpec,
    caps_line_budgets,
    line_spec_path,
    render_line_spec,
)
from cruxible_client.contracts.provider_operations import binding_pin
from cruxible_client.contracts.providers import provider_digest
from cruxible_client.contracts.repairs import HandEditRepair
from cruxible_client.contracts.shapes import Contract
from cruxible_core.authoring.coordinator import AuthoringIntentCoordinator
from cruxible_core.errors import RequestRefusedError
from cruxible_core.proposals.proposals import AuthenticatedActor, ProposalAdmissionRequest
from cruxible_core.service.procedures.procedure_runs import (
    LineRunRequest,
    ProcedureRunRequest,
    service_run_playbill_line,
    service_run_playbill_procedure,
)
from tests.core_support._identity_support import accept_tree
from tests.core_support._support import initialize_local
from tests.support.capabilities import (
    capability,
    capability_files,
    ensure_workspace_file_capability,
    slot,
)
from tests.support.operation_world import (
    NOW,
    Invoker,
    Operator,
    actor,
    author_line,
    author_procedure,
    build_files,
    contract_files,
    operation,
    operation_build,
    slotted_spec,
)
from tests.support.procedures import procedure_limits, procedure_spec

pytestmark = pytest.mark.executor_only

TIMESTAMP = "2026-10-29T11:00:00.000000Z"


@dataclass(frozen=True)
class _Clock:
    at: datetime

    def now(self) -> datetime:
        return self.at

    def monotonic_ns(self) -> int:
        return time.monotonic_ns()


def _contract(name: str, fields: Mapping[str, object]) -> Contract:
    raw_fields: dict[str, object] = {}
    for field_name, spec in fields.items():
        raw_fields[field_name] = {"type": spec} if isinstance(spec, str) else dict(spec)
    return Contract.model_validate({"name": name, "version": 1, "fields": raw_fields})


def _capture_contract(
    name: str,
    *,
    grade: str = "observed",
    shape: str = "http_response",
    predecessor: Any | None = None,
) -> Any:
    record = CaptureContractInputRecord.model_validate(
        {
            "name": name,
            "shape": shape,
            "grade": grade,
            "replay": "attested",
            "decoding": {
                "format": "json",
                "limits": {"decoded_bytes": 1_048_576, "depth": 16, "records": 1000},
            },
        }
    )
    return lower_capture_contract_input(record, predecessor=predecessor, named=True)


def _capture_wire(body: bytes, *, source_identity: str = "test.source") -> dict[str, object]:
    digest = "sha256:" + hashlib.sha256(body).hexdigest()
    return {
        "tag": "playbill-provider-result-to-external-capture-v1",
        "source_identity": source_identity,
        "coordinate_type": "http-response-v1",
        "coordinate": {
            "url": "https://example.test/data",
            "final_url": "https://example.test/data",
            "content_type": "application/json",
            "request_digest": digest,
            "source": "packaged-recording",
            "status": 200,
        },
        "selector_type": "whole-response-v1",
        "selector": {},
        "replayability": "attested_only",
        "content_base64": base64.b64encode(body).decode("ascii"),
        "content_encoding": "base64",
        "byte_length": len(body),
        "bytes_digest": digest,
        "observed_at": NOW.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def _seed_contracts_and_capabilities(
    tmp_path: Path,
    *,
    contracts: tuple[Contract, ...],
    capabilities: tuple[tuple[str, Contract, Contract, str], ...],
    capture_contracts: tuple[Any, ...],
    builds: tuple[Any, ...],
) -> Any:
    from cruxible_client.contracts.shapes import contract_path, render_contract

    instance, _owner = initialize_local(tmp_path)
    files: dict[str, bytes] = dict(contract_files())
    for item in contracts:
        files[contract_path(item.name, item.version)] = render_contract(item)
    for cap_name, in_c, out_c, effect in capabilities:
        files.update(capability_files(capability(cap_name, in_=in_c, out=out_c, effect=effect)))
    for cc in capture_contracts:
        files[capture_contract_path(cc.identity.name)] = render_capture_contract(cc)
    for build in builds:
        files.update(build_files(build))
    accept_tree(instance, files, name="derive-grade-seed")
    ensure_workspace_file_capability(instance)
    return instance


def _accept_legacy_procedure(
    monkeypatch: pytest.MonkeyPatch,
    instance: Any,
    spec: ProcedureSpec,
) -> None:
    """Accept a Procedure with the F5.2 grade check disabled, simulating pre-F5.2 state."""

    import cruxible_client.contracts.procedures.line_specs as line_specs

    with monkeypatch.context() as scoped:
        scoped.setattr(
            line_specs,
            "procedure_derive_output_grade_problem",
            lambda *_a, **_kw: None,
        )
        author_procedure(instance, spec)


def _accept_legacy_line(
    monkeypatch: pytest.MonkeyPatch,
    instance: Any,
    *,
    name: str,
    procedure: str,
) -> None:
    """Accept a Line with the new B6 binding check disabled, simulating a pre-B6 definition."""

    import cruxible_client.contracts.procedures.line_specs as line_specs

    with monkeypatch.context() as scoped:
        scoped.setattr(line_specs, "line_derive_output_grade_problem", lambda *_a, **_kw: None)
        scoped.setattr(
            line_specs,
            "procedure_derive_output_grade_problem",
            lambda *_a, **_kw: None,
        )
        author_line(instance, name=name, procedure=procedure, parameters={})


def _make_build(
    provider_id: str,
    *,
    op_name: str,
    serves: str,
    in_contract: Contract,
    out_contract: Contract,
    effect: str = "pure",
) -> Any:
    return operation_build(
        provider_id=provider_id,
        operations=(
            operation(
                op_name,
                signature=(in_contract.ref.spelling, out_contract.ref.spelling),
                effect=effect,
                serves=(serves,),
            ),
        ),
        contracts=(in_contract, out_contract),
    )


def _fetch_contracts() -> tuple[Contract, Contract, Any]:
    fetch_in = _contract("test.fetch.in", {"url": "string"})
    fetch_out = _contract("test.fetch.out", {"raw": "capture<*>"})
    fetch_build = _make_build(
        "fetch-provider",
        op_name="fetch",
        serves="test.fetch",
        in_contract=fetch_in,
        out_contract=fetch_out,
        effect="external_read",
    )
    return fetch_in, fetch_out, fetch_build


def _fetch_list_contracts() -> tuple[Contract, Contract, Any]:
    fetch_in = _contract("test.fetch-list.in", {"url": "string"})
    fetch_out = _contract("test.fetch-list.out", {"pages": "list<capture<*>>{max_items: 8}"})
    fetch_build = _make_build(
        "fetch-list-provider",
        op_name="fetch_pages",
        serves="test.fetch-list",
        in_contract=fetch_in,
        out_contract=fetch_out,
        effect="external_read",
    )
    return fetch_in, fetch_out, fetch_build


def _derive_procedure(
    name: str,
    *,
    derive_cap: str,
    derive_captures: Mapping[str, str],
    fetch_cap: str = "test.fetch",
    fetch_field: str = "raw",
    fetch_cc: str = "test.raw-source",
    input_field: str = "source",
) -> ProcedureSpec:
    steps: list[Any] = [
        CallStep(
            call="fetched",
            slot="fetch",
            captures={fetch_field: fetch_cc},
            input={"url": "https://example.test/data"},
        ),
        CallStep(
            call="derived",
            slot="derive",
            captures=dict(derive_captures),
            input={input_field: f"$steps.fetched.{fetch_field}"},
        ),
        ProjectStep(project="done", fields={}),
    ]
    return procedure_spec(
        procedure=name,
        reference_text=True,
        params={},
        output={},
        slots={
            "fetch": slot(f"{fetch_cap}@1"),
            "derive": slot(f"{derive_cap}@1"),
        },
        steps=steps,
        returns="done",
        hard_caps=procedure_limits(wall_clock="PT30S", provider_calls=4, capture_bytes=1_048_576),
    )


def _line_input_obj(
    name: str,
    procedure: str,
    *,
    parameters: Mapping[str, object] | None = None,
) -> LineInput:
    return LineInput.model_validate(
        {
            "kind": "line",
            "name": name,
            "procedure_name": procedure,
            "bindings": {},
            "acquisition": {},
            "findings": {},
            "parameters": dict(parameters or {}),
            "max_authority": "observe",
            "occurrence_epoch": 1,
        }
    )


# --- 1. Ordinary pure scalar and non-Capture-input operations must still pass ---


def test_ordinary_pure_scalar_and_non_capture_input_operations_still_pass(tmp_path: Path) -> None:
    """Pure operations without Capture inputs (scalar results or observed outputs) still pass."""

    compute_in = _contract("test.compute-obs.in", {"value": "int"})
    compute_out = _contract("test.compute-obs.out", {"doc": "capture<*>"})
    scalar_build = operation_build(provider_id="scalar-provider")
    obs_compute_build = _make_build(
        "compute-obs-provider",
        op_name="compute_obs",
        serves="test.compute-obs",
        in_contract=compute_in,
        out_contract=compute_out,
        effect="pure",
    )
    obs_cc = _capture_contract("test.computed-obs", grade="observed", shape="procedure_output")
    instance = _seed_contracts_and_capabilities(
        tmp_path,
        contracts=(compute_in, compute_out),
        capabilities=(("test.compute-obs", compute_in, compute_out, "pure"),),
        capture_contracts=(obs_cc,),
        builds=(scalar_build, obs_compute_build),
    )

    # 1a. Ordinary pure scalar op (test.value@1 -> test.value@1, no captures): binds and runs.
    author_procedure(instance, slotted_spec())
    author_line(instance, name="test.scalar-line")
    scalar_run = service_run_playbill_procedure(
        instance,
        name="test.slotted",
        request=ProcedureRunRequest(input={}, parameters={"value": 3}, evaluation_time=NOW),
        actor_context=actor(),
        provider_runtime_operator=Operator(Invoker()),  # type: ignore[arg-type]
    )
    assert scalar_run.status == "succeeded", scalar_run.terminal

    # 1b. Pure op with scalar input and observed Capture output (no Capture inputs): binds and runs.
    obs_proc = procedure_spec(
        procedure="test.pure-obs-output",
        params={"value": "int"},
        output={},
        slots={"compute": slot("test.compute-obs@1")},
        steps=[
            CallStep(
                call="out",
                slot="compute",
                captures={"doc": "test.computed-obs"},
                input={"value": {"$ref": "param", "path": ["value"]}},
            ),
            ProjectStep(project="done", fields={}),
        ],
        returns="done",
        hard_caps=procedure_limits(wall_clock="PT30S", provider_calls=2, capture_bytes=1_048_576),
    )
    author_procedure(instance, obs_proc)
    author_line(
        instance,
        name="test.pure-obs-line",
        procedure="test.pure-obs-output",
        parameters={"value": 7},
    )
    obs_run = service_run_playbill_procedure(
        instance,
        name="test.pure-obs-output",
        request=ProcedureRunRequest(input={}, parameters={"value": 7}, evaluation_time=NOW),
        actor_context=actor(),
        provider_runtime_operator=Operator(
            Invoker(output=lambda _ctx: {"doc": _capture_wire(b'{"ok":true}')})
        ),  # type: ignore[arg-type]
    )
    assert obs_run.status == "succeeded", obs_run.terminal


# --- 2. Binding-time refusal (authoring lowering, preflight, raw Line law) + rebase ---


def test_derive_binding_refuses_observed_output_and_passes_after_grade_upgrade(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Line authoring, preflight, and raw Line acceptance law all refuse observed derive outputs."""

    fetch_in, fetch_out, fetch_build = _fetch_contracts()
    derive_in = _contract("test.derive.in", {"source": "capture<*>"})
    derive_out = _contract("test.derive.out", {"summary": "capture<*>"})
    derive_build = _make_build(
        "triage-provider",
        op_name="triage",
        serves="test.triage",
        in_contract=derive_in,
        out_contract=derive_out,
        effect="pure",
    )
    raw_cc = _capture_contract("test.raw-source", grade="observed")
    summary_cc = _capture_contract("test.summary", grade="observed")
    instance = _seed_contracts_and_capabilities(
        tmp_path,
        contracts=(fetch_in, fetch_out, derive_in, derive_out),
        capabilities=(
            ("test.fetch", fetch_in, fetch_out, "external_read"),
            ("test.triage", derive_in, derive_out, "pure"),
        ),
        capture_contracts=(raw_cc, summary_cc),
        builds=(fetch_build, derive_build),
    )
    proc = _derive_procedure(
        "test.triage-proc",
        derive_cap="test.triage",
        derive_captures={"summary": "test.summary"},
    )
    _accept_legacy_procedure(monkeypatch, instance, proc)

    # 2a. Direct lowering (author_line) refuses with exact code, field, contract, actual/expected.
    with pytest.raises(RequestRefusedError) as refused:
        author_line(instance, name="test.triage-line", procedure="test.triage-proc", parameters={})
    assert refused.value.error_code == LINE_DERIVE_OUTPUT_GRADE_MISMATCH
    assert isinstance(refused.value.repair, HandEditRepair)
    message = str(refused.value)
    assert "'summary'" in message
    assert "'test.summary'" in message
    assert "'observed'" in message
    assert "'derived'" in message
    assert "effect: pure" not in message

    # 2b. Authoring preflight / submit captures it cleanly as preflight_refused (B5 + B6).
    coordinator = AuthoringIntentCoordinator.for_instance(instance)
    owner = AuthenticatedActor(actor_id="owner")
    line_input = _line_input_obj("test.triage-line", "test.triage-proc")
    first = coordinator.submit_input(actor=owner, input=line_input, canonical_timestamp=TIMESTAMP)
    assert first.status.state == "preflight_refused"
    assert first.intent.last_preflight is not None
    (diag,) = first.intent.last_preflight.frontier.diagnostics
    assert diag.code == LINE_DERIVE_OUTPUT_GRADE_MISMATCH
    assert diag.offending_element == "bindings"
    assert "'summary'" in diag.message and "'test.summary'" in diag.message
    assert "'observed'" in diag.message and "'derived'" in diag.message
    assert diag.repairs and "grade: derived" in diag.repairs[0].description

    # 2c. Direct raw Line proposal bypassing authoring also hits evaluate_line_spec_law.
    tree = instance.tree_at(instance.accepted_coordinate().git_oid)
    proc_path = "procedures/test.triage-proc.json"
    from cruxible_client.contracts.procedures.artifacts import (
        parse_procedure,
        procedure_artifact_digest,
    )

    accepted_proc = parse_procedure(tree[proc_path], path=proc_path)
    raw_line = LineSpec.model_validate(
        {
            "identity": ArtifactIdentity(kind="Line", name="test.triage-raw"),
            "occurrence_epoch": 1,
            "procedure": ArtifactPin(
                role="procedure",
                target=accepted_proc.identity,
                artifact_digest=procedure_artifact_digest(accepted_proc).tagged,
            ),
            "parameters": {},
            "bindings": {
                "fetch": LineBinding(
                    build=binding_pin(fetch_build.identity, provider_digest(fetch_build).tagged),
                    operation="fetch",
                ),
                "derive": LineBinding(
                    build=binding_pin(derive_build.identity, provider_digest(derive_build).tagged),
                    operation="triage",
                ),
            },
            "acquisition": {},
            "findings": {},
            "max_authority": "observe",
            "budgets": caps_line_budgets(accepted_proc.definition.hard_caps),
            "epsilon": {"$decimal": "0"},
            "lifecycle": ArtifactLifecycle(state="live"),
        }
    )
    raw_path = line_spec_path("test.triage-raw")
    raw_submit = instance.proposal_service().submit(
        actor=owner,
        request=ProposalAdmissionRequest(
            target_ref="refs/proposals/owner/raw-derive-grade",
            proposed_base_oid=instance.accepted_coordinate().git_oid,
        ),
        candidate_tree={**tree, raw_path: render_line_spec(raw_line)},
        timestamp=TIMESTAMP,
    )
    assert raw_submit.candidate is None
    assert any(
        item.code == LINE_DERIVE_OUTPUT_GRADE_MISMATCH for item in raw_submit.evaluation.diagnostics
    )

    # 2d. Authoring a derived CaptureContract and updating the Procedure to pin it makes
    # resubmitting the byte-identical Line intent rebase cleanly and pass!
    derived_cc = _capture_contract("test.summary-derived", grade="derived")
    accept_tree(
        instance,
        {capture_contract_path(derived_cc.identity.name): render_capture_contract(derived_cc)},
        name="add-derived-summary-cc",
    )
    author_procedure(
        instance,
        _derive_procedure(
            "test.triage-proc",
            derive_cap="test.triage",
            derive_captures={"summary": "test.summary-derived"},
        ),
        name="update-triage-proc",
    )
    resubmitted = coordinator.submit_input(
        actor=owner, input=line_input, canonical_timestamp=TIMESTAMP
    )
    assert resubmitted.intent.intent_id == first.intent.intent_id
    assert resubmitted.status.state == "ready_to_activate"
    assert resubmitted.status.proposal_id is not None


# --- 3. Mixed outputs (capture + scalar, and mixed derived + observed captures) ---


def test_derive_mixed_outputs_scalar_and_multiple_captures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mixed capture+scalar passes when derived; mixed derived+observed refuses the observed one."""

    fetch_in, fetch_out, fetch_build = _fetch_contracts()
    mixed_scalar_in = _contract("test.mix-scalar.in", {"source": "capture<*>"})
    mixed_scalar_out = _contract("test.mix-scalar.out", {"summary": "capture<*>", "count": "int"})
    mixed_scalar_build = _make_build(
        "mix-scalar-provider",
        op_name="summarize",
        serves="test.mix-scalar",
        in_contract=mixed_scalar_in,
        out_contract=mixed_scalar_out,
        effect="pure",
    )

    two_cap_in = _contract("test.two-cap.in", {"source": "capture<*>"})
    two_cap_out = _contract(
        "test.two-cap.out", {"primary": "capture<*>", "secondary": "capture<*>", "note": "string"}
    )
    two_cap_build = _make_build(
        "two-cap-provider",
        op_name="split",
        serves="test.two-cap",
        in_contract=two_cap_in,
        out_contract=two_cap_out,
        effect="pure",
    )

    raw_cc = _capture_contract("test.raw-source", grade="observed")
    good_cc = _capture_contract("test.derived-ok", grade="derived")
    bad_cc = _capture_contract("test.observed-bad", grade="observed")

    instance = _seed_contracts_and_capabilities(
        tmp_path,
        contracts=(fetch_in, fetch_out, mixed_scalar_in, mixed_scalar_out, two_cap_in, two_cap_out),
        capabilities=(
            ("test.fetch", fetch_in, fetch_out, "external_read"),
            ("test.mix-scalar", mixed_scalar_in, mixed_scalar_out, "pure"),
            ("test.two-cap", two_cap_in, two_cap_out, "pure"),
        ),
        capture_contracts=(raw_cc, good_cc, bad_cc),
        builds=(fetch_build, mixed_scalar_build, two_cap_build),
    )

    # 3a. Mixed capture + scalar with derived CaptureContract: PASSES binding and direct run.
    ok_mixed = _derive_procedure(
        "test.mixed-scalar-ok",
        derive_cap="test.mix-scalar",
        derive_captures={"summary": "test.derived-ok"},
    )
    author_procedure(instance, ok_mixed)
    author_line(
        instance, name="test.mixed-scalar-ok-line", procedure="test.mixed-scalar-ok", parameters={}
    )

    # 3b. Mixed capture + scalar with observed CaptureContract: REFUSES binding and direct run.
    bad_mixed = _derive_procedure(
        "test.mixed-scalar-bad",
        derive_cap="test.mix-scalar",
        derive_captures={"summary": "test.observed-bad"},
    )
    _accept_legacy_procedure(monkeypatch, instance, bad_mixed)
    with pytest.raises(RequestRefusedError) as refused_scalar:
        author_line(
            instance,
            name="test.mixed-scalar-bad-line",
            procedure="test.mixed-scalar-bad",
            parameters={},
        )
    assert refused_scalar.value.error_code == LINE_DERIVE_OUTPUT_GRADE_MISMATCH
    assert "'summary'" in str(refused_scalar.value)
    assert "'test.observed-bad'" in str(refused_scalar.value)

    # 3c. Mixed derived + observed Capture outputs on one derive call: REFUSES naming 'secondary'.
    half_derived = _derive_procedure(
        "test.two-cap-half",
        derive_cap="test.two-cap",
        derive_captures={"primary": "test.derived-ok", "secondary": "test.observed-bad"},
    )
    _accept_legacy_procedure(monkeypatch, instance, half_derived)
    with pytest.raises(RequestRefusedError) as refused_half:
        author_line(
            instance, name="test.two-cap-half-line", procedure="test.two-cap-half", parameters={}
        )
    assert refused_half.value.error_code == LINE_DERIVE_OUTPUT_GRADE_MISMATCH
    assert "'secondary'" in str(refused_half.value)
    assert "'test.observed-bad'" in str(refused_half.value)
    assert "'observed'" in str(refused_half.value)
    assert "'derived'" in str(refused_half.value)

    with pytest.raises(RequestRefusedError) as refused_direct_half:
        service_run_playbill_procedure(
            instance,
            name="test.two-cap-half",
            request=ProcedureRunRequest(input={}, parameters={}, evaluation_time=NOW),
            actor_context=actor(),
        )
    assert refused_direct_half.value.error_code == LINE_DERIVE_OUTPUT_GRADE_MISMATCH
    assert "'secondary'" in str(refused_direct_half.value)

    # 3d. Both capture outputs derived (+ scalar field): PASSES binding.
    all_derived = _derive_procedure(
        "test.two-cap-all",
        derive_cap="test.two-cap",
        derive_captures={"primary": "test.derived-ok", "secondary": "test.derived-ok"},
    )
    author_procedure(instance, all_derived)
    author_line(instance, name="test.two-cap-all-line", procedure="test.two-cap-all", parameters={})


# --- 4. Capture lists on inputs and outputs ---


def test_derive_capture_lists_enforced_on_inputs_and_outputs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """list<capture<*>> inputs and outputs enforce derived grade while fetches still pass."""

    fetch_in, fetch_out, fetch_build = _fetch_contracts()
    fetch_list_in, fetch_list_out, fetch_list_build = _fetch_list_contracts()

    list_in_single_out_in = _contract(
        "test.list-in.in", {"sources": "list<capture<*>>{max_items: 8}"}
    )
    list_in_single_out_out = _contract("test.list-in.out", {"summary": "capture<*>"})
    list_in_build = _make_build(
        "list-in-provider",
        op_name="reduce_pages",
        serves="test.list-in",
        in_contract=list_in_single_out_in,
        out_contract=list_in_single_out_out,
        effect="pure",
    )

    single_in_list_out_in = _contract("test.list-out.in", {"source": "capture<*>"})
    single_in_list_out_out = _contract(
        "test.list-out.out", {"shards": "list<capture<*>>{max_items: 8}"}
    )
    list_out_build = _make_build(
        "list-out-provider",
        op_name="shard",
        serves="test.list-out",
        in_contract=single_in_list_out_in,
        out_contract=single_in_list_out_out,
        effect="pure",
    )

    raw_cc = _capture_contract("test.raw-source", grade="observed")
    obs_out_cc = _capture_contract("test.list-observed", grade="observed")
    der_out_cc = _capture_contract("test.list-derived", grade="derived")

    instance = _seed_contracts_and_capabilities(
        tmp_path,
        contracts=(
            fetch_in,
            fetch_out,
            fetch_list_in,
            fetch_list_out,
            list_in_single_out_in,
            list_in_single_out_out,
            single_in_list_out_in,
            single_in_list_out_out,
        ),
        capabilities=(
            ("test.fetch", fetch_in, fetch_out, "external_read"),
            ("test.fetch-list", fetch_list_in, fetch_list_out, "external_read"),
            ("test.list-in", list_in_single_out_in, list_in_single_out_out, "pure"),
            ("test.list-out", single_in_list_out_in, single_in_list_out_out, "pure"),
        ),
        capture_contracts=(raw_cc, obs_out_cc, der_out_cc),
        builds=(fetch_build, fetch_list_build, list_in_build, list_out_build),
    )

    # 4a. Ordinary fetch returning list<capture<*>> with observed grade: PASSES.
    fetch_list_proc = procedure_spec(
        procedure="test.fetch-list-proc",
        params={},
        output={},
        slots={"fetch": slot("test.fetch-list@1")},
        steps=[
            CallStep(
                call="fetched",
                slot="fetch",
                captures={"pages": "test.raw-source"},
                input={"url": "https://example.test/pages"},
            ),
            ProjectStep(project="done", fields={}),
        ],
        returns="done",
        hard_caps=procedure_limits(wall_clock="PT30S", provider_calls=2, capture_bytes=1_048_576),
    )
    author_procedure(instance, fetch_list_proc)
    author_line(
        instance, name="test.fetch-list-line", procedure="test.fetch-list-proc", parameters={}
    )

    # 4b. list<capture<*>> input -> single capture<*> observed output: REFUSES.
    list_in_bad = _derive_procedure(
        "test.list-in-bad",
        derive_cap="test.list-in",
        derive_captures={"summary": "test.list-observed"},
        fetch_cap="test.fetch-list",
        fetch_field="pages",
        input_field="sources",
    )
    _accept_legacy_procedure(monkeypatch, instance, list_in_bad)
    with pytest.raises(RequestRefusedError) as refused_list_in:
        author_line(
            instance, name="test.list-in-bad-line", procedure="test.list-in-bad", parameters={}
        )
    assert refused_list_in.value.error_code == LINE_DERIVE_OUTPUT_GRADE_MISMATCH
    assert "'summary'" in str(refused_list_in.value)
    assert "'test.list-observed'" in str(refused_list_in.value)

    # 4c. list<capture<*>> input -> single capture<*> derived output: PASSES.
    list_in_ok = _derive_procedure(
        "test.list-in-ok",
        derive_cap="test.list-in",
        derive_captures={"summary": "test.list-derived"},
        fetch_cap="test.fetch-list",
        fetch_field="pages",
        input_field="sources",
    )
    author_procedure(instance, list_in_ok)
    author_line(instance, name="test.list-in-ok-line", procedure="test.list-in-ok", parameters={})

    # 4d. single capture<*> input -> list<capture<*>> observed output: REFUSES.
    list_out_bad = _derive_procedure(
        "test.list-out-bad",
        derive_cap="test.list-out",
        derive_captures={"shards": "test.list-observed"},
    )
    _accept_legacy_procedure(monkeypatch, instance, list_out_bad)
    with pytest.raises(RequestRefusedError) as refused_list_out:
        author_line(
            instance, name="test.list-out-bad-line", procedure="test.list-out-bad", parameters={}
        )
    assert refused_list_out.value.error_code == LINE_DERIVE_OUTPUT_GRADE_MISMATCH
    assert "'shards'" in str(refused_list_out.value)
    assert "'test.list-observed'" in str(refused_list_out.value)

    with pytest.raises(RequestRefusedError) as refused_list_out_direct:
        service_run_playbill_procedure(
            instance,
            name="test.list-out-bad",
            request=ProcedureRunRequest(input={}, parameters={}, evaluation_time=NOW),
            actor_context=actor(),
        )
    assert refused_list_out_direct.value.error_code == LINE_DERIVE_OUTPUT_GRADE_MISMATCH
    assert "'shards'" in str(refused_list_out_direct.value)

    # 4e. single capture<*> input -> list<capture<*>> derived output: PASSES.
    list_out_ok = _derive_procedure(
        "test.list-out-ok",
        derive_cap="test.list-out",
        derive_captures={"shards": "test.list-derived"},
    )
    author_procedure(instance, list_out_ok)
    author_line(instance, name="test.list-out-ok-line", procedure="test.list-out-ok", parameters={})


# --- 5. Capture input with scalar-only output (no capture outputs) refused ---


def test_capture_input_with_no_capture_outputs_refused_at_binding_and_direct_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An operation receiving Capture inputs with no capture outputs refuses cleanly."""

    fetch_in, fetch_out, fetch_build = _fetch_contracts()
    scalar_out_in = _contract("test.cap-to-scalar.in", {"source": "capture<*>"})
    scalar_out_out = _contract("test.cap-to-scalar.out", {"count": "int"})
    scalar_out_build = _make_build(
        "cap-to-scalar-provider",
        op_name="count_only",
        serves="test.cap-to-scalar",
        in_contract=scalar_out_in,
        out_contract=scalar_out_out,
        effect="pure",
    )
    raw_cc = _capture_contract("test.raw-source", grade="observed")
    instance = _seed_contracts_and_capabilities(
        tmp_path,
        contracts=(fetch_in, fetch_out, scalar_out_in, scalar_out_out),
        capabilities=(
            ("test.fetch", fetch_in, fetch_out, "external_read"),
            ("test.cap-to-scalar", scalar_out_in, scalar_out_out, "pure"),
        ),
        capture_contracts=(raw_cc,),
        builds=(fetch_build, scalar_out_build),
    )
    proc = _derive_procedure(
        "test.cap-to-scalar-proc",
        derive_cap="test.cap-to-scalar",
        derive_captures={},
    )
    _accept_legacy_procedure(monkeypatch, instance, proc)

    with pytest.raises(RequestRefusedError) as refused_line:
        author_line(
            instance,
            name="test.cap-to-scalar-line",
            procedure="test.cap-to-scalar-proc",
            parameters={},
        )
    assert refused_line.value.error_code == LINE_DERIVE_OUTPUT_GRADE_MISMATCH
    assert "no capture outputs" in str(refused_line.value)
    assert "'derived'" in str(refused_line.value)

    with pytest.raises(RequestRefusedError) as refused_direct:
        service_run_playbill_procedure(
            instance,
            name="test.cap-to-scalar-proc",
            request=ProcedureRunRequest(input={}, parameters={}, evaluation_time=NOW),
            actor_context=actor(),
        )
    assert refused_direct.value.error_code == LINE_DERIVE_OUTPUT_GRADE_MISMATCH
    assert "no capture outputs" in str(refused_direct.value)


# --- 6. Direct-run admission refusal (including invoked child Procedure) ---


def test_direct_run_admission_refuses_observed_derive_output_including_child(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Direct run refuses before spawning any provider, for root and invoked child Procedures."""

    fetch_in, fetch_out, fetch_build = _fetch_contracts()
    derive_in = _contract("test.child-derive.in", {"source": "capture<*>"})
    derive_out = _contract("test.child-derive.out", {"summary": "capture<*>"})
    derive_build = _make_build(
        "child-derive-provider",
        op_name="child_derive",
        serves="test.child-derive",
        in_contract=derive_in,
        out_contract=derive_out,
        effect="pure",
    )
    raw_cc = _capture_contract("test.raw-source", grade="observed")
    obs_cc = _capture_contract("test.child-summary", grade="observed")
    instance = _seed_contracts_and_capabilities(
        tmp_path,
        contracts=(fetch_in, fetch_out, derive_in, derive_out),
        capabilities=(
            ("test.fetch", fetch_in, fetch_out, "external_read"),
            ("test.child-derive", derive_in, derive_out, "pure"),
        ),
        capture_contracts=(raw_cc, obs_cc),
        builds=(fetch_build, derive_build),
    )
    child_proc = _derive_procedure(
        "test.child-proc",
        derive_cap="test.child-derive",
        derive_captures={"summary": "test.child-summary"},
    )
    _accept_legacy_procedure(monkeypatch, instance, child_proc)

    invoker = Invoker()
    with pytest.raises(RequestRefusedError) as root_refused:
        service_run_playbill_procedure(
            instance,
            name="test.child-proc",
            request=ProcedureRunRequest(input={}, parameters={}, evaluation_time=NOW),
            actor_context=actor(),
            provider_runtime_operator=Operator(invoker),  # type: ignore[arg-type]
        )
    assert root_refused.value.error_code == LINE_DERIVE_OUTPUT_GRADE_MISMATCH
    assert "'summary'" in str(root_refused.value)
    assert "'test.child-summary'" in str(root_refused.value)
    assert "'observed'" in str(root_refused.value)
    assert "'derived'" in str(root_refused.value)
    assert invoker.contexts == []

    # Parent Procedure invoking child_proc also refuses at direct-run admission.
    parent_proc = procedure_spec(
        procedure="test.parent-proc",
        params={},
        output={},
        slots={},
        steps=[InvokeStep.model_validate({"invoke": "test.child-proc", "as": "sub", "input": {}})],
        returns="sub",
        hard_caps=procedure_limits(wall_clock="PT30S", provider_calls=4, capture_bytes=1_048_576),
    )
    author_procedure(instance, parent_proc)
    with pytest.raises(RequestRefusedError) as child_refused:
        service_run_playbill_procedure(
            instance,
            name="test.parent-proc",
            request=ProcedureRunRequest(input={}, parameters={}, evaluation_time=NOW),
            actor_context=actor(),
            provider_runtime_operator=Operator(invoker),  # type: ignore[arg-type]
        )
    assert child_refused.value.error_code == LINE_DERIVE_OUTPUT_GRADE_MISMATCH
    assert "sub.derive" in str(child_refused.value)
    assert "'summary'" in str(child_refused.value)
    assert "'test.child-summary'" in str(child_refused.value)
    assert invoker.contexts == []


# --- 7. Execution-time guard for previously accepted definitions (split diagnostics) ---


def test_execution_guard_refuses_previously_accepted_line_with_split_grade_diagnostic(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A previously accepted Line whose derive output is observed refuses with split diagnostics."""

    fetch_in, fetch_out, fetch_build = _fetch_contracts()
    two_cap_in = _contract("test.legacy-derive.in", {"source": "capture<*>"})
    two_cap_out = _contract(
        "test.legacy-derive.out", {"primary": "capture<*>", "secondary": "capture<*>"}
    )
    derive_build = _make_build(
        "legacy-derive-provider",
        op_name="legacy_derive",
        serves="test.legacy-derive",
        in_contract=two_cap_in,
        out_contract=two_cap_out,
        effect="pure",
    )
    scalar_out_in = _contract("test.legacy-scalar.in", {"source": "capture<*>"})
    scalar_out_out = _contract("test.legacy-scalar.out", {"count": "int"})
    scalar_out_build = _make_build(
        "legacy-scalar-provider",
        op_name="legacy_scalar",
        serves="test.legacy-scalar",
        in_contract=scalar_out_in,
        out_contract=scalar_out_out,
        effect="pure",
    )
    raw_cc = _capture_contract("test.raw-source", grade="observed")
    primary_cc = _capture_contract("test.legacy-primary", grade="derived")
    secondary_cc = _capture_contract("test.legacy-secondary", grade="observed")

    instance = _seed_contracts_and_capabilities(
        tmp_path,
        contracts=(fetch_in, fetch_out, two_cap_in, two_cap_out, scalar_out_in, scalar_out_out),
        capabilities=(
            ("test.fetch", fetch_in, fetch_out, "external_read"),
            ("test.legacy-derive", two_cap_in, two_cap_out, "pure"),
            ("test.legacy-scalar", scalar_out_in, scalar_out_out, "pure"),
        ),
        capture_contracts=(raw_cc, primary_cc, secondary_cc),
        builds=(fetch_build, derive_build, scalar_out_build),
    )

    # 7a. Previously accepted Line with mixed derived + observed capture outputs.
    proc = _derive_procedure(
        "test.legacy-proc",
        derive_cap="test.legacy-derive",
        derive_captures={
            "primary": "test.legacy-primary",
            "secondary": "test.legacy-secondary",
        },
    )
    _accept_legacy_procedure(monkeypatch, instance, proc)
    _accept_legacy_line(
        monkeypatch, instance, name="test.legacy-line", procedure="test.legacy-proc"
    )

    calls: list[str] = []

    def output(ctx: Any) -> dict[str, Any]:
        calls.append(ctx.operation)
        if ctx.operation == "fetch":
            return {"raw": _capture_wire(b'{"items":[1]}')}
        return {
            "primary": _capture_wire(b'{"a":1}'),
            "secondary": _capture_wire(b'{"b":2}'),
        }

    state = service_run_playbill_line(
        instance,
        path_identity_digest="test.legacy-line",
        request=LineRunRequest(line="test.legacy-line"),
        actor_context=actor(),
        caller_rung=2,
        daemon_clock=_Clock(NOW),
        provider_runtime_operator=Operator(Invoker(output=output)),  # type: ignore[arg-type]
    )
    assert state.status == "node_refused", state.terminal
    assert state.terminal is not None
    assert state.terminal.code == "provider_effect_declaration_mismatch"
    assert "'secondary'" in state.terminal.message
    assert "'test.legacy-secondary'" in state.terminal.message
    assert "'observed'" in state.terminal.message
    assert "'derived'" in state.terminal.message
    # Must NOT mislead the caller into thinking the pure operation lacked effect: pure.
    assert "must declare effect: pure" not in state.terminal.message
    assert state.terminal.details["field"] == "secondary"
    assert state.terminal.details["capture_contract"] == "test.legacy-secondary"
    assert state.terminal.details["actual_grade"] == "observed"
    assert state.terminal.details["expected_grade"] == "derived"
    # Fetch ran, but the derive provider was refused BEFORE invocation.
    assert calls == ["fetch"]

    # 7b. Previously accepted Line whose Capture-input call declares no capture outputs.
    scalar_proc = _derive_procedure(
        "test.legacy-scalar-proc",
        derive_cap="test.legacy-scalar",
        derive_captures={},
    )
    _accept_legacy_procedure(monkeypatch, instance, scalar_proc)
    _accept_legacy_line(
        monkeypatch, instance, name="test.legacy-scalar-line", procedure="test.legacy-scalar-proc"
    )
    calls.clear()
    scalar_state = service_run_playbill_line(
        instance,
        path_identity_digest="test.legacy-scalar-line",
        request=LineRunRequest(line="test.legacy-scalar-line"),
        actor_context=actor(),
        caller_rung=2,
        daemon_clock=_Clock(NOW),
        provider_runtime_operator=Operator(Invoker(output=output)),  # type: ignore[arg-type]
    )
    assert scalar_state.status == "node_refused", scalar_state.terminal
    assert scalar_state.terminal is not None
    assert scalar_state.terminal.code == "provider_effect_declaration_mismatch"
    assert "no capture outputs" in scalar_state.terminal.message
    assert "'derived'" in scalar_state.terminal.message
    assert "must declare effect: pure" not in scalar_state.terminal.message
    assert calls == ["fetch"]


def test_execution_guard_separates_effect_mismatch_from_grade_mismatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An impure operation receiving Capture inputs reports the effect mismatch distinctly."""

    fetch_in, fetch_out, fetch_build = _fetch_contracts()
    impure_in = _contract("test.impure-derive.in", {"source": "capture<*>"})
    impure_out = _contract("test.impure-derive.out", {"summary": "capture<*>"})
    impure_build = _make_build(
        "impure-derive-provider",
        op_name="impure_derive",
        serves="test.impure-derive",
        in_contract=impure_in,
        out_contract=impure_out,
        effect="external_read",
    )
    raw_cc = _capture_contract("test.raw-source", grade="observed")
    derived_cc = _capture_contract("test.impure-summary-derived", grade="derived")
    observed_cc = _capture_contract("test.impure-summary-observed", grade="observed")

    instance = _seed_contracts_and_capabilities(
        tmp_path,
        contracts=(fetch_in, fetch_out, impure_in, impure_out),
        capabilities=(
            ("test.fetch", fetch_in, fetch_out, "external_read"),
            ("test.impure-derive", impure_in, impure_out, "external_read"),
        ),
        capture_contracts=(raw_cc, derived_cc, observed_cc),
        builds=(fetch_build, impure_build),
    )

    calls: list[str] = []

    def output(ctx: Any) -> dict[str, Any]:
        calls.append(ctx.operation)
        return {"raw": _capture_wire(b'{"items":[1]}')}

    # 1. With derived output contract: execution.py:4782 fires effect mismatch.
    proc_derived = _derive_procedure(
        "test.impure-proc-derived",
        derive_cap="test.impure-derive",
        derive_captures={"summary": "test.impure-summary-derived"},
    )
    author_procedure(instance, proc_derived)
    author_line(
        instance,
        name="test.impure-line-derived",
        procedure="test.impure-proc-derived",
        parameters={},
    )
    state_derived = service_run_playbill_line(
        instance,
        path_identity_digest="test.impure-line-derived",
        request=LineRunRequest(line="test.impure-line-derived"),
        actor_context=actor(),
        caller_rung=2,
        daemon_clock=_Clock(NOW),
        provider_runtime_operator=Operator(Invoker(output=output)),  # type: ignore[arg-type]
    )
    assert state_derived.status == "node_refused", state_derived.terminal
    assert state_derived.terminal is not None
    assert state_derived.terminal.code == "provider_effect_declaration_mismatch"
    assert "'impure_derive'" in state_derived.terminal.message
    assert "must declare effect: pure" in state_derived.terminal.message
    assert "external_read" in state_derived.terminal.message
    assert calls == ["fetch"]

    # 2. Previously accepted Line with impure op AND observed output contract: execution.py:7585
    # reports the operation effect mismatch distinctly from a CaptureContract grade mismatch.
    proc_observed = _derive_procedure(
        "test.impure-proc-observed",
        derive_cap="test.impure-derive",
        derive_captures={"summary": "test.impure-summary-observed"},
    )
    _accept_legacy_procedure(monkeypatch, instance, proc_observed)
    _accept_legacy_line(
        monkeypatch,
        instance,
        name="test.impure-line-observed",
        procedure="test.impure-proc-observed",
    )
    calls.clear()
    state_observed = service_run_playbill_line(
        instance,
        path_identity_digest="test.impure-line-observed",
        request=LineRunRequest(line="test.impure-line-observed"),
        actor_context=actor(),
        caller_rung=2,
        daemon_clock=_Clock(NOW),
        provider_runtime_operator=Operator(Invoker(output=output)),  # type: ignore[arg-type]
    )
    assert state_observed.status == "node_refused", state_observed.terminal
    assert state_observed.terminal is not None
    assert state_observed.terminal.code == "provider_effect_declaration_mismatch"
    assert "'impure_derive'" in state_observed.terminal.message
    assert "must declare effect: pure" in state_observed.terminal.message
    assert "external_read" in state_observed.terminal.message
    assert calls == ["fetch"]


def test_settlement_refuses_pending_bad_grade_line_while_recovery_replays_accepted_history(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Settlement enforces B6 grade validation on pending Lines; recovery replays accepted ones."""

    import cruxible_client.contracts.procedures.line_specs as line_specs
    from cruxible_core.proposals.settlement import SettlementIntegrityError
    from cruxible_core.service.authoring.documents import service_activate_playbill_proposal

    fetch_in, fetch_out, fetch_build = _fetch_contracts()
    derive_in = _contract("test.derive.in", {"source": "capture<*>"})
    derive_out = _contract("test.derive.out", {"summary": "capture<*>"})
    derive_build = _make_build(
        "derive-provider",
        op_name="derive",
        serves="test.derive",
        in_contract=derive_in,
        out_contract=derive_out,
        effect="pure",
    )
    raw_cc = _capture_contract("test.raw-source", grade="observed")
    bad_cc = _capture_contract("test.summary-observed", grade="observed")

    instance = _seed_contracts_and_capabilities(
        tmp_path,
        contracts=(fetch_in, fetch_out, derive_in, derive_out),
        capabilities=(
            ("test.fetch", fetch_in, fetch_out, "external_read"),
            ("test.derive", derive_in, derive_out, "pure"),
        ),
        capture_contracts=(raw_cc, bad_cc),
        builds=(fetch_build, derive_build),
    )
    proc = _derive_procedure(
        "test.settlement-derive-proc",
        derive_cap="test.derive",
        derive_captures={"summary": bad_cc.identity.name},
    )
    _accept_legacy_procedure(monkeypatch, instance, proc)

    # 1. Stage a pending Line proposal under the pre-B6 check (simulating an already-admitted
    #    proposal awaiting settlement when B6 lands), then settle with B6 active: must refuse!
    from cruxible_client.contracts.procedures.artifacts import (
        parse_procedure,
        procedure_artifact_digest,
    )

    tree = instance.tree_at(instance.accepted_coordinate().git_oid)
    proc_path = "procedures/test.settlement-derive-proc.json"
    accepted_proc = parse_procedure(tree[proc_path], path=proc_path)
    pending_line = LineSpec.model_validate(
        {
            "identity": ArtifactIdentity(kind="Line", name="test.pending-bad-grade-line"),
            "occurrence_epoch": 1,
            "procedure": ArtifactPin(
                role="procedure",
                target=accepted_proc.identity,
                artifact_digest=procedure_artifact_digest(accepted_proc).tagged,
            ),
            "parameters": {},
            "bindings": {
                "fetch": LineBinding(
                    build=binding_pin(fetch_build.identity, provider_digest(fetch_build).tagged),
                    operation="fetch",
                ),
                "derive": LineBinding(
                    build=binding_pin(derive_build.identity, provider_digest(derive_build).tagged),
                    operation="derive",
                ),
            },
            "acquisition": {},
            "findings": {},
            "max_authority": "observe",
            "budgets": caps_line_budgets(accepted_proc.definition.hard_caps),
            "epsilon": {"$decimal": "0"},
            "lifecycle": ArtifactLifecycle(state="live"),
        }
    )
    pending_path = line_spec_path("test.pending-bad-grade-line")
    owner = AuthenticatedActor(actor_id="owner")
    with monkeypatch.context() as scoped:
        scoped.setattr(line_specs, "line_derive_output_grade_problem", lambda *_a, **_kw: None)
        admitted = instance.proposal_service().submit(
            actor=owner,
            request=ProposalAdmissionRequest(
                target_ref="refs/proposals/owner/pending-bad-grade-line",
                proposed_base_oid=instance.accepted_coordinate().git_oid,
            ),
            candidate_tree={**tree, pending_path: render_line_spec(pending_line)},
            timestamp=TIMESTAMP,
        )
    assert admitted.candidate is not None

    with pytest.raises(SettlementIntegrityError, match="no longer passes its accepted laws"):
        service_activate_playbill_proposal(
            instance,
            proposal_id=admitted.admission.proposal_id,
            activated_by="owner",
        )

    # 2. A historically accepted pre-B6 Line still recovers cleanly via replaying_accepted=True.
    _accept_legacy_line(
        monkeypatch,
        instance,
        name="test.accepted-legacy-bad-grade-line",
        procedure="test.settlement-derive-proc",
    )
    expected_oid = instance.accepted_coordinate().git_oid
    recovered = instance.refresh()
    assert recovered.git_oid == expected_oid
