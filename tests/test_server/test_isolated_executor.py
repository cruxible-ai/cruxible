"""Zero-network executor contract and hosted execution conformance."""

from __future__ import annotations

import base64
import hashlib
import json
import subprocess
import sys
from contextvars import Context, copy_context
from pathlib import Path
from typing import Any

import pytest

from cruxible_client.contracts import (
    ExecutionAttempt,
    ExecutionBinding,
    ExecutionPlanRequest,
    ExecutionRequest,
    ExecutionResult,
    ExecutionStatus,
    IsolatedExecutorCapabilities,
    IsolatedExecutorRegistrationV2,
    IsolatedResourceProfile,
    cas_python_module_name,
    read_isolated_cas_input,
    render_cas_python_shim,
)
from cruxible_client.contracts.provider_execution import ProviderEgressObservation
from cruxible_core.errors import CustomerCodeExecutionUnsupportedError
from cruxible_core.runtime import execution_policy as policy

DIGEST = "sha256:" + "a" * 64
PROFILE = IsolatedResourceProfile(
    vcpus=1,
    memory_mb=512,
    disk_mb=1024,
    timeout_seconds=30,
    max_output_bytes=1048576,
    max_transfer_bytes=67108864,
)


class FakeExecutor:
    def __init__(self) -> None:
        self.record_set = "ticket"
        self.calls: list[str] = []
        self.requests: list[ExecutionRequest] = []
        self.record = IsolatedExecutorRegistrationV2(
            backend_id="fake",
            implementation_digest=DIGEST,
            capabilities=IsolatedExecutorCapabilities(
                artifact_kinds=("cas_python", "cas_wheel"),
                supports_remote_fencing=True,
                supports_gpu=False,
                supports_offline_only=True,
                supports_brokered_http=False,
                max_resources=PROFILE,
                evidence_grades=("conformance",),
                max_envelope_bytes=1048576,
            ),
        )

    def registration(self) -> IsolatedExecutorRegistrationV2:
        return self.record

    def prepare(self, request: ExecutionPlanRequest) -> ExecutionBinding:
        self.calls.append("prepare")
        return ExecutionBinding(
            plan=request,
            backend_id="fake",
            executor_digest=DIGEST,
            materialization_digest=DIGEST,
            runtime_shim_digest=DIGEST,
            interpreter_abi_digest=DIGEST,
            image_digest=DIGEST,
            resource_profile_digest=request.resource_profile.commitment(),
        )

    def execute(self, request: ExecutionRequest) -> ExecutionResult:
        self.calls.append("execute")
        self.requests.append(request)
        dist = request.binding.plan.distribution
        key = dist.binding.record_sets[0] if hasattr(dist, "binding") else self.record_set
        body = json.dumps({key: [{"id": "t-1", "status": "closed"}]}).encode()
        capture = {
            "source_identity": "derived",
            "coordinate_type": "derived-v1",
            "coordinate": {},
            "selector_type": "whole-document-v1",
            "selector": {},
            "replayability": "exact",
            "content_base64": base64.b64encode(body).decode(),
            "byte_length": len(body),
            "bytes_digest": "sha256:" + hashlib.sha256(body).hexdigest(),
            "observed_at": "2026-12-14T00:00:00Z",
        }
        raw = json.dumps(
            {
                "protocol_version": "2.0",
                "status": "ok",
                "run_id": request.run_id,
                "output": {"reduced": capture},
            }
        ).encode()
        return ExecutionResult(
            attempt=request.attempt,
            envelope=raw,
            envelope_digest="sha256:" + hashlib.sha256(raw).hexdigest(),
            cpu_microseconds=2 if request.purpose == "run" else 101,
            peak_memory_bytes=32,
            started_at_us=1,
            finished_at_us=3 if request.purpose == "run" else 120,
            egress=ProviderEgressObservation(observer_backend="fake", observer_grade="conformance"),
            termination_evidence=DIGEST,
        )

    def reconcile(self, attempt: ExecutionAttempt) -> ExecutionStatus:
        self.calls.append("reconcile")
        return ExecutionStatus(attempt=attempt, state="running")

    def cancel(self, attempt: ExecutionAttempt) -> ExecutionStatus:
        self.calls.append("cancel")
        return ExecutionStatus(attempt=attempt, state="terminated", termination_evidence=DIGEST)


@pytest.fixture
def hosted(monkeypatch: pytest.MonkeyPatch) -> FakeExecutor:
    monkeypatch.setenv("CRUXIBLE_HOSTED_SERVER_PROFILE", "shared")
    monkeypatch.setenv("CRUXIBLE_HOSTED_ISOLATED_EXECUTION_BACKEND", "fake")
    monkeypatch.setattr(policy, "_REGISTERED_ISOLATED_EXECUTORS", {})
    executor = FakeExecutor()
    policy.register_isolated_executor(executor, trusted_plugins={"fake": DIGEST})
    return executor


def test_cas_python_shim_exports_match_local_rendering() -> None:
    from cruxible_client.contracts._provider_shared import PipelineCasBindingMeta
    from cruxible_core.providers import cas_code

    source = b"def reduce_tickets(feed): return []"
    digest = "sha256:" + hashlib.sha256(source).hexdigest()
    binding = PipelineCasBindingMeta(
        function_name="reduce_tickets",
        operation_name="reduce",
        serves=("tickets",),
        input_contract="tickets.input",
        output_contract="tickets.output",
    )
    assert cas_python_module_name(digest) == cas_code.cas_python_module_name(digest)
    assert render_cas_python_shim(source, binding=binding) == cas_code.render_cas_python_shim(
        source, binding=binding
    )


def test_isolated_input_reader_is_client_only() -> None:
    from cruxible_client.contracts import isolated_execution

    assert read_isolated_cas_input is isolated_execution.read_isolated_cas_input
    assert read_isolated_cas_input is policy.read_isolated_cas_input
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            """
import sys
from cruxible_client.contracts import read_isolated_cas_input
from cruxible_client.contracts.isolated_execution import read_isolated_cas_input as direct

assert direct is read_isolated_cas_input
assert not any(name.split(".")[0] == "cruxible_core" for name in sys.modules)
""",
        ],
        check=True,
    )


def test_isolated_input_revoked_during_read() -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    started = Event()
    resume = Event()

    def reader(digest: str) -> bytes:
        assert digest == DIGEST
        started.set()
        assert resume.wait(timeout=5)
        return b"expired"

    with ThreadPoolExecutor(max_workers=1) as pool, policy._isolated_cas_input_scope(reader):
        result = pool.submit(copy_context().run, read_isolated_cas_input, DIGEST)
        try:
            assert started.wait(timeout=5)
            policy._revoke_isolated_cas_input_scope()
        finally:
            resume.set()
        with pytest.raises(PermissionError, match="scope expired"):
            result.result(timeout=5)


def test_nested_isolated_input_scope_unwinds_on_exception() -> None:
    with policy._isolated_cas_input_scope(lambda _: b"outer"):
        with pytest.raises(RuntimeError, match="inner failed"):
            with policy._isolated_cas_input_scope(lambda _: b"inner"):
                inner = copy_context()
                assert read_isolated_cas_input(DIGEST) == b"inner"
                raise RuntimeError("inner failed")
        with pytest.raises(PermissionError, match="No active"):
            inner.run(read_isolated_cas_input, DIGEST)
        assert read_isolated_cas_input(DIGEST) == b"outer"
    with pytest.raises(PermissionError, match="No active"):
        read_isolated_cas_input(DIGEST)


def test_isolated_input_verification_is_readonly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cruxible_client.contracts import ExecutionInput
    from cruxible_core.providers.cas_code import hosted_cas_input_reader
    from cruxible_core.storage.cas import ContentAddressedBodyStore
    from cruxible_core.storage.preview_fence import previewing

    bodies = ContentAddressedBodyStore(tmp_path)
    digest = bodies.store(b"source").digest
    inputs = (ExecutionInput(digest=digest, byte_length=6),)
    path = bodies._path(digest)
    path.unlink()
    path.write_bytes(b"broken")
    monkeypatch.setattr(bodies.landings, "note", lambda *a, **kw: pytest.fail("landing changed"))
    with previewing(), policy._isolated_cas_input_scope(hosted_cas_input_reader(bodies, inputs)):
        with pytest.raises(ValueError, match="verification failed"):
            policy.read_isolated_cas_input(digest)
        assert path.read_bytes() == b"broken"
    path.unlink()
    with policy._isolated_cas_input_scope(hosted_cas_input_reader(bodies, inputs)):
        with pytest.raises(ValueError, match="Missing or resized"):
            policy.read_isolated_cas_input(digest)


def test_registry(hosted: FakeExecutor, monkeypatch: pytest.MonkeyPatch) -> None:
    assert policy.selected_executor() == (hosted, hosted.record)
    with pytest.raises(CustomerCodeExecutionUnsupportedError):
        policy.register_isolated_executor(hosted)
    hosted.record = hosted.record.model_copy(update={"healthy": False})
    with pytest.raises(CustomerCodeExecutionUnsupportedError):
        policy.selected_executor()
    monkeypatch.setattr(policy, "_REGISTERED_ISOLATED_EXECUTORS", {})
    with pytest.raises(CustomerCodeExecutionUnsupportedError):
        policy.register_isolated_executor(hosted, trusted_plugins={"fake": "sha256:" + "b" * 64})
    with pytest.raises(CustomerCodeExecutionUnsupportedError):
        policy.selected_executor()


@pytest.mark.parametrize(
    "change",
    [
        {"accelerator_type": "gpu"},
        {"vcpus": 2},
        {"memory_mb": 513},
        {"disk_mb": 1025},
        {"timeout_seconds": 31},
        {"region": "elsewhere"},
        {"required_capabilities": ("unknown",)},
    ],
)
def test_no_downgrade(hosted: FakeExecutor, change: dict[str, Any]) -> None:
    with pytest.raises(CustomerCodeExecutionUnsupportedError):
        policy.check_resources(hosted.record, "cas_python", PROFILE.model_copy(update=change))
    assert not hosted.calls


def test_registered_backend_never_opens_local_doors(
    hosted: FakeExecutor, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from cruxible_core.providers import cas_code, package_probe
    from cruxible_core.providers import provider_local_runtime as local

    def forbidden(*args: Any, **kwargs: Any) -> None:
        pytest.fail("hosted CAS entered a local execution path")

    monkeypatch.setattr(local, "_open_secret_channel", forbidden)
    monkeypatch.setattr(local.subprocess, "Popen", forbidden)
    monkeypatch.setattr(package_probe, "_run_child", forbidden)
    absent: Any = None
    with pytest.raises(CustomerCodeExecutionUnsupportedError):
        local._run_child(
            tmp_path,
            entrypoint="demo",
            context=b"",
            budgets=absent,
            secret_fd=None,
            invocation_id="test",
            process_leases=absent,
        )
    with pytest.raises(CustomerCodeExecutionUnsupportedError):
        local.LocalProviderExecutionDriver().invoke(
            local.BoundLocalProviderV1(absent, tmp_path),
            absent,
            secret_plan=absent,
            secret_resolvers=absent,
            invocation_id="test",
            process_leases=absent,
        )
    with pytest.raises(CustomerCodeExecutionUnsupportedError):
        package_probe.run_package_probe(
            absent, absent, build_digest=DIGEST, implementation_digest=DIGEST, value={}
        )
    with pytest.raises(CustomerCodeExecutionUnsupportedError):
        cas_code.prepare_cas_wheel_deployment(
            absent, operator=absent, provider=absent, env_pins=absent
        )


def _wheel_input(instance: Any, definitions: list[Any]) -> tuple[Any, bytes]:
    """Build only the metadata needed by the inert in-memory wheel inspector."""
    from io import BytesIO
    from zipfile import ZipFile

    from cruxible_client.contracts.authoring.inputs import ProviderCodeInput, lower_authoring_input
    from cruxible_client.contracts.capture_contract_inputs import lower_capture_contract_input
    from cruxible_client.contracts.captures import render_capture_contract
    from cruxible_core.authoring.lowering import _render_contract_member
    from cruxible_core.providers.cas_code import build_cas_python_provider

    tree = instance.tree_at(instance.accepted_coordinate().git_oid)
    for item in definitions:
        if item.kind == "contract":
            path, content, _ = _render_contract_member(lower_authoring_input(item), tree=tree)
            tree[path] = content
        elif item.kind == "capture_contract":
            cc = item.capture_contract
            tree[f"capture-contracts/{cc.name}.json"] = render_capture_contract(
                lower_capture_contract_input(cc)
            )
    provider = build_cas_python_provider(
        lower_authoring_input(definitions[-1]), bodies=instance.body_store(), tree=tree
    )
    manifest = provider.runtime_artifact.manifest.model_dump_json().encode()
    registration = {
        "schema_version": 3,
        "manifest": {
            "path": "manifest.json",
            "digest": "sha256:" + hashlib.sha256(manifest).hexdigest(),
        },
        "operations": [op.model_dump(mode="json", by_alias=True) for op in provider.operations],
        "declares": provider.declares.model_dump(mode="json", by_alias=True),
    }
    buf = BytesIO()
    with ZipFile(buf, "w") as z:
        z.writestr("remote_ticket/registration.json", json.dumps(registration))
        z.writestr("remote_ticket/manifest.json", manifest)
        z.writestr("remote_ticket/__init__.py", "raise RuntimeError('local')")
        info = "remote_ticket-0.1.0.dist-info"
        z.writestr(f"{info}/METADATA", "Name: remote-ticket\nVersion: 0.1.0\n")
        z.writestr(
            f"{info}/entry_points.txt",
            f"[cruxible.providers]\nreduce = {provider.operations[0].entrypoint}\n",
        )
    digest = instance.body_store().store(buf.getvalue())
    return ProviderCodeInput(
        provider_name="remote_ticket",
        artifact_kind="cas_wheel",
        source_digest=digest.digest,
        filename="remote_ticket-0.1.0-py3-none-any.whl",
        offline=True,
    ), buf.getvalue()


@pytest.mark.parametrize("wheel", [False, True])
def test_hosted_activation_line_and_replay(
    wheel: bool, hosted: FakeExecutor, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime, timedelta
    from threading import current_thread

    from cruxible_client.contracts.authoring.inputs import (
        CaptureContractInput,
        CaptureContractInputRecord,
        TriggerInput,
    )
    from cruxible_client.contracts.triggers import CadenceSchedule
    from cruxible_client.contracts.write import WriteRequest
    from cruxible_core.errors import PermissionDeniedError
    from cruxible_core.providers import cas_code, package_probe, provider_local_runtime
    from cruxible_core.runtime import host_api, playbill_api
    from cruxible_core.runtime.line_arms import dispatch_armed_line
    from cruxible_core.runtime.permissions import PermissionMode, request_permission_scope
    from cruxible_core.runtime.playbill_manager import get_playbill_manager
    from cruxible_core.service.procedures.line_dispatch import armed_work
    from cruxible_core.storage.preview_fence import is_previewing
    from tests.test_procedures.test_line_arming import _match
    from tests.test_providers.test_single_proposal_pipeline_code import (
        W3CTicket,
        _build_cas_python_bundle,
    )
    from tests.test_server.conftest import _fresh_playbill_http
    from tests.test_server.test_w3c2_replay_and_from_run import _make_sdk

    server = _fresh_playbill_http(tmp_path / "server", monkeypatch)
    client, instance_id, _ = next(server)
    try:
        workspace = tmp_path / "ws"
        workspace.mkdir()
        (workspace / "feed.json").write_text("{}")
        host_api.attach_workspace(instance_id, str(workspace))
        get_playbill_manager().consumer_runner.close()
        operator = get_playbill_manager().provider_runtime_operator()
        monkeypatch.setattr(
            operator,
            "config",
            operator.config.model_copy(
                update={"workspace_allowed_roots": (str(workspace.resolve()),)}
            ),
        )
        cx = _make_sdk(client, instance_id, workspace)
        with cx.tx(because="Seed pipeline schema") as seed:
            seed.add_definitions(
                CaptureContractInput(
                    kind="capture_contract",
                    capture_contract=CaptureContractInputRecord(
                        name="w3c.feed_raw", shape="http_response", grade="observed"
                    ),
                )
            )
            seed.schema(W3CTicket)
        source = b"raise RuntimeError('local')\ndef reduce_tickets(feed):\n    return []\n"
        cx._client.store_body(instance_id, source)
        defs = _build_cas_python_bundle(
            cx,
            provider_name="remote_ticket",
            proc_name="w3c.remote",
            line_name="w3c.line",
            source_bytes=source,
        )

        hosted.record_set = defs[-1].pipeline_binding.record_sets[0]
        instance = get_playbill_manager().get(instance_id)
        expected = source
        if wheel:
            defs[-1], expected = _wheel_input(instance, defs)
        unrelated = instance.body_store().store(b"other provider").digest
        scopes: list[Context] = []
        reads: set[tuple[str, bool]] = set()
        prepare = hosted.prepare
        run = hosted.execute

        def check_input(stage: str, plan: ExecutionPlanRequest) -> None:
            assert unrelated not in plan.cas_digests
            with pytest.raises(PermissionError, match="Unadmitted"):
                policy.read_isolated_cas_input(unrelated)
            assert policy.read_isolated_cas_input(plan.distribution.sha256) == expected
            scopes.append(copy_context())
            reads.add((stage, is_previewing()))

        def prepare_with_input(plan: ExecutionPlanRequest) -> ExecutionBinding:
            check_input("prepare", plan)
            return prepare(plan)

        def execute_with_input(request: ExecutionRequest) -> ExecutionResult:
            assert current_thread().daemon
            assert is_previewing() == (request.purpose == "replay")
            check_input("execute", request.binding.plan)
            return run(request)

        monkeypatch.setattr(hosted, "prepare", prepare_with_input)
        monkeypatch.setattr(hosted, "execute", execute_with_input)
        defs.append(
            TriggerInput(
                kind="trigger",
                name="w3c.ticker",
                schedule=CadenceSchedule(interval_seconds=60),
                line_name="w3c.line",
            )
        )

        def forbidden(*args: Any, **kwargs: Any) -> None:
            pytest.fail("customer code reached local execution")

        for module, method in [
            (cas_code, "resolve_shared_cas_runtime_interpreter"),
            (cas_code, "prepare_cas_wheel_deployment"),
            (cas_code, "_generate_cas_wheel_lock"),
            (package_probe, "_run_child"),
            (provider_local_runtime, "_run_child"),
            (provider_local_runtime, "_open_secret_channel"),
        ]:
            monkeypatch.setattr(module, method, forbidden)
        with request_permission_scope(PermissionMode.GOVERNED_WRITE):
            proposed = playbill_api.playbill_write(
                instance_id,
                request=WriteRequest(definitions=defs, because="Stage isolated pipeline"),
            )
        assert proposed.proposal is not None, proposed
        assert (
            playbill_api.playbill_activate(instance_id, proposed.proposal.proposal_id).status
            == "accepted"
        )
        assert not hosted.calls
        cx.line("w3c.line").enable()
        result = cx.line("w3c.line").run()
        assert result.succeeded, (hosted.calls, result.outcome.terminal)
        assert hosted.requests[-1].purpose == "run"
        calls = len(hosted.calls)
        with (
            request_permission_scope(PermissionMode.READ_ONLY),
            pytest.raises(PermissionDeniedError),
        ):
            playbill_api.playbill_procedure_run_replay(instance_id, result.run_id)
        assert len(hosted.calls) == calls
        assert cx.replay(result.run_id).matched
        original, replay = hosted.requests
        assert reads == {
            (stage, preview) for stage in ("prepare", "execute") for preview in (False, True)
        }
        digest = original.binding.plan.distribution.sha256
        with pytest.raises(PermissionError, match="No active"):
            policy.read_isolated_cas_input(digest)
        for scope in scopes:
            with pytest.raises(PermissionError, match="No active"):
                scope.run(policy.read_isolated_cas_input, digest)
        assert replay.purpose == "replay" and not replay.secret_slots
        assert original.binding == replay.binding and original.attempt != replay.attempt
        assert ExecutionRequest.model_validate_json(original.model_dump_json()) == original
        manager = get_playbill_manager()
        instance = manager.get(instance_id)
        now = datetime.now(UTC) + timedelta(seconds=61)
        _match(instance, now - timedelta(seconds=61), manager.consumer_runner.daemon_id)
        _match(instance, now, manager.consumer_runner.daemon_id)
        arm = armed_work(instance, now=now)[0]
        dispatched = dispatch_armed_line(manager, instance_id, arm, now=now)
        assert dispatched and dispatched.items[0].status == "admitted", dispatched
        assert len(hosted.requests) > 2 and hosted.requests[-1].purpose == "run"
        count = len(hosted.requests)
        direct = cx.accepted_procedure("w3c.remote").run(
            bindings={"reduce": "remote_ticket#reduce"}
        )
        assert direct.succeeded, direct.outcome.terminal
        assert len(hosted.requests) == count + 1
        assert hosted.requests[-1].run_id == direct.run_id
        execute = hosted.execute

        with monkeypatch.context() as patch:
            patch.setattr(
                provider_local_runtime.ProviderSpawnDeadline, "require_remaining", lambda _: 0.5e-6
            )
            exhausted = cx.accepted_procedure("w3c.remote").run(
                bindings={"reduce": "remote_ticket#reduce"}
            )
            assert exhausted.outcome.terminal.code == "budget_wall_clock"
            assert len(hosted.requests) == count + 1

        def changed_egress(request: ExecutionRequest) -> ExecutionResult:
            result = execute(request)
            return result.model_copy(
                update={
                    "egress": result.egress.model_copy(
                        update={"declared_endpoints": ("unexpected",)}
                    )
                }
            )

        def failed_egress(request: ExecutionRequest) -> ExecutionResult:
            return changed_egress(request).model_copy(update={"failure_code": "budget_wall_clock"})

        def failed_stderr(request: ExecutionRequest) -> ExecutionResult:
            return execute(request).model_copy(
                update={"failure_code": "budget_wall_clock", "stderr": b"x"}
            )

        for reply, code in (
            (changed_egress, "undeclared_egress"),
            (failed_egress, "undeclared_egress"),
            (failed_stderr, "budget_output_size"),
        ):
            with monkeypatch.context() as patch:
                patch.setattr(hosted, "execute", reply)
                rejected = cx.accepted_procedure("w3c.remote").run(
                    bindings={"reduce": "remote_ticket#reduce"}
                )
                assert not rejected.succeeded
                assert rejected.outcome.terminal.code == code
        from cruxible_core.service.procedures.procedure_runs import (
            ProcedureRunRecoveryRequired,
            ProcedureRunRequest,
            service_get_playbill_procedure_run,
        )

        def lost(request: ExecutionRequest) -> ExecutionResult:
            hosted.requests.append(request)
            raise TimeoutError("private executor detail")

        with monkeypatch.context() as patch:
            patch.setattr(hosted, "execute", lost)
            patch.setattr(
                hosted, "cancel", lambda a: ExecutionStatus(attempt=a, state="outcome_unknown")
            )
            with pytest.raises(ProcedureRunRecoveryRequired) as failure:
                playbill_api.playbill_procedure_run(
                    instance_id,
                    "w3c.remote",
                    request=ProcedureRunRequest(
                        input={}, bindings={"reduce": "remote_ticket#reduce"}
                    ),
                )
            assert "private executor detail" not in str(failure.value)
            interrupted = hosted.requests[-1]
            assert manager.recover_in_process_provider_invocations() == {}
        assert manager.recover_in_process_provider_invocations() == {
            instance_id: (interrupted.attempt.invocation_id,)
        }
        assert (
            service_get_playbill_procedure_run(instance, run_id=interrupted.run_id).status
            == "operational_failed"
        )
        assert manager.recover_in_process_provider_invocations() == {}
    finally:
        server.close()


def attempt() -> ExecutionAttempt:
    return ExecutionAttempt(
        tenant_id="tenant",
        instance_id="instance",
        backend_id="fake",
        executor_digest=DIGEST,
        invocation_id=DIGEST,
        attempt_id=DIGEST,
        binding_digest=DIGEST,
        idempotency_key=DIGEST,
    )


@pytest.mark.parametrize(
    "state", ["creating", "running", "stopping", "outcome_unknown", "recovery_required"]
)
def test_restart_fences_duplicate_and_late_results(
    state: Any, hosted: FakeExecutor, tmp_path: Path
) -> None:
    from cruxible_core.providers.remote_fence import RemoteFence, RemoteRecoveryRequired

    start = RemoteFence(tmp_path)
    ticket = attempt()
    start.reserve(ticket)
    start.transition(ticket, "reserved", state)
    restarted = RemoteFence(tmp_path)
    assert not restarted.recover_pending()
    assert hosted.calls == ["reconcile", "cancel"]
    with pytest.raises(RemoteRecoveryRequired):
        start.transition(ticket, "running", "terminated", DIGEST)
    with pytest.raises(RemoteRecoveryRequired):
        restarted.reserve(ticket)
    assert not restarted.recover_pending()
    assert hosted.calls == ["reconcile", "cancel"]


def test_unconfirmed_termination_remains_pending(
    hosted: FakeExecutor, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cruxible_core.providers.remote_fence import RemoteFence

    fence = RemoteFence(tmp_path)
    ticket = attempt()
    fence.reserve(ticket)
    with monkeypatch.context() as patch:
        patch.setattr(
            hosted, "cancel", lambda a: ExecutionStatus(attempt=a, state="outcome_unknown")
        )
        assert fence.recover_pending() == {("instance", DIGEST)}
    assert not RemoteFence(tmp_path).recover_pending()
    assert hosted.calls == ["reconcile", "reconcile", "cancel"]


@pytest.mark.parametrize(
    "case",
    [
        "depth",
        "collection",
        "bytes",
        "invalid",
        "duplicate",
        "nonfinite",
        "gzip",
        "stderr",
        "digest",
        "trailing",
        "trace",
    ],
)
def test_guest_limits_before_persistence(case: str) -> None:
    import gzip

    from cruxible_core.providers.guest_output import guest_envelope
    from cruxible_core.providers.provider_process_leases import ProviderLocalRuntimeRefused

    raw = b'{"protocol_version":"2.0","status":"ok","run_id":"run","output":{"a":'
    raw += {
        "depth": b"[" * 49 + b"]" * 49,
        "collection": b"[" + b"0," * 16400 + b"0]",
        "invalid": b"!",
        "duplicate": b'1,"a":2',
        "nonfinite": b"NaN",
    }.get(case, b"0") + b"}}"
    if case == "trace":
        raw = raw[:-1] + b',"trace":{"events":[' + b"{ }," * 16400 + b"{}]}}"
    if case in ("gzip", "bytes"):
        raw += b" " * 100000
    if case in ("gzip", "trailing"):
        raw = gzip.compress(raw) + (b"more" if case == "trailing" else b"")
    result = ExecutionResult(
        attempt=attempt(),
        envelope=raw,
        envelope_digest=DIGEST if case == "digest" else "sha256:" + hashlib.sha256(raw).hexdigest(),
        encoding="gzip" if case in ("gzip", "trailing") else "identity",
        stderr=b"discard" if case == "stderr" else b"",
        cpu_microseconds=0,
        peak_memory_bytes=0,
        started_at_us=0,
        finished_at_us=1,
        egress=ProviderEgressObservation(
            observer_backend="child-self-report", observer_grade="attribution"
        ),
        termination_evidence=DIGEST,
    )
    with pytest.raises(ProviderLocalRuntimeRefused) as refused:
        guest_envelope(result, run_id="run", limit=85000, stderr_limit=0)
    if case in ("gzip", "bytes", "stderr"):
        assert refused.value.code == "budget_output_size"
    with pytest.raises(ValueError):
        ExecutionResult.model_validate(
            {
                **result.model_dump(),
                "egress": ProviderEgressObservation(
                    observer_backend="child-self-report", observer_grade="conformance"
                ),
            }
        )


def test_discovery_checks_configured_names_before_import_and_sanitizes_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from cruxible_core.errors import IsolatedExecutorDiscoveryError

    calls = []

    def broken() -> None:
        calls.append(True)
        raise RuntimeError("private diagnostic")

    entry = SimpleNamespace(name="fake", value="example:executor", dist=None, load=broken)
    monkeypatch.setattr(policy, "entry_points", lambda **kw: [entry])
    monkeypatch.setattr(policy, "_REGISTERED_ISOLATED_EXECUTORS", {})
    monkeypatch.setenv("CRUXIBLE_HOSTED_TRUSTED_EXECUTORS", "{}")
    with pytest.raises(IsolatedExecutorDiscoveryError):
        policy.discover_isolated_executors()
    assert not calls
    monkeypatch.setenv("CRUXIBLE_HOSTED_TRUSTED_EXECUTORS", json.dumps({"fake": DIGEST}))
    with pytest.raises(IsolatedExecutorDiscoveryError) as error:
        policy.discover_isolated_executors()
    assert calls and "private diagnostic" not in str(error.value)
    assert not policy.registered_isolated_executors()


def _assert_unavailable(environ: dict[str, str] | None = None) -> None:
    assert not policy.isolated_execution_available(environ)
    assert not policy.customer_code_execution_supported(environ)
    assert not policy.provider_lane_applicable(environ)
    with pytest.raises(CustomerCodeExecutionUnsupportedError):
        policy.enforce_customer_code_execution_supported(environ)
    with pytest.raises(CustomerCodeExecutionUnsupportedError):
        policy.selected_executor(environ)


def test_executor_trust_and_live_registration(
    hosted: FakeExecutor, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = {
        "CRUXIBLE_HOSTED_SERVER_PROFILE": "shared",
        "CRUXIBLE_HOSTED_ISOLATED_EXECUTION_BACKEND": "fake",
        "CRUXIBLE_HOSTED_TRUSTED_EXECUTORS": json.dumps({"fake": "sha256:" + "b" * 64}),
    }
    _assert_unavailable(env)
    assert policy.isolated_execution_available()
    hosted.record = hosted.record.model_copy(update={"protocol_max": 2})
    _assert_unavailable()

    def unavailable() -> None:
        raise RuntimeError("offline")

    monkeypatch.setattr(hosted, "registration", unavailable)
    _assert_unavailable()


def test_incompatible_or_unhealthy_executor_refuses_before_prepare(
    monkeypatch: pytest.MonkeyPatch, hosted: FakeExecutor
) -> None:
    for update in (
        {"healthy": False},
        {"protocol_min": 2, "protocol_max": 3},
        {
            "capabilities": hosted.record.capabilities.model_copy(
                update={"supports_remote_fencing": False}
            )
        },
    ):
        executor = FakeExecutor()
        executor.record = executor.record.model_copy(update=update)
        monkeypatch.setattr(policy, "_REGISTERED_ISOLATED_EXECUTORS", {})
        policy.register_isolated_executor(executor)
        _assert_unavailable()
        assert not executor.calls


def _execution_request(hosted: FakeExecutor) -> ExecutionRequest:
    from cruxible_client.contracts import ExecutionInput
    from cruxible_client.contracts._provider_shared import ProviderCasWheelPin
    from cruxible_client.contracts.projection import AcceptedCoordinate
    from cruxible_core.providers import remote_fence

    plan = ExecutionPlanRequest(
        instance_id="instance",
        tenant_id="tenant",
        artifact_kind="cas_wheel",
        provider_artifact_digest=DIGEST,
        implementation_digest=DIGEST,
        operation_signature_digest=DIGEST,
        entrypoint="pkg:run",
        distribution_digest=DIGEST,
        dependency_closure_digest=DIGEST,
        effective_policy_digest=DIGEST,
        network="offline",
        resource_profile=PROFILE,
        cas_digests=(DIGEST,),
        distribution=ProviderCasWheelPin(
            name="demo",
            version="1",
            filename="demo-1-py3-none-any.whl",
            sha256=DIGEST,
            offline=True,
        ),
    )
    bound = hosted.prepare(plan)
    key = remote_fence.remote_key("instance", DIGEST)
    ticket = attempt().model_copy(
        update={"idempotency_key": key, "binding_digest": bound.commitment()}
    )
    return ExecutionRequest(
        attempt=ticket,
        binding=bound,
        run_id="run",
        admission_digest=DIGEST,
        accepted_coordinate=AcceptedCoordinate(
            git_oid="a" * 40, semantic_root=DIGEST, generation_root=DIGEST, compiler_digest=DIGEST
        ),
        occurrence_path="call/test",
        call_ordinal=1,
        purpose="run",
        effect_class="pure",
        authorization_ref=DIGEST,
        inputs=(ExecutionInput(digest=DIGEST, byte_length=1),),
        context_bytes=b"{}",
        remaining_microseconds=20_000_000,
    )


def test_isolated_plan_requires_offline_wheels_and_declared_egress(hosted: FakeExecutor) -> None:
    from tests.support.operation_world import operation_build

    plan = _execution_request(hosted).binding.plan
    with pytest.raises(ValueError, match="requires declared endpoints"):
        ExecutionPlanRequest.model_validate({**plan.model_dump(), "network": "brokered_http"})
    online = plan.distribution.model_copy(update={"offline": False})
    with pytest.raises(ValueError, match="must be offline"):
        ExecutionPlanRequest.model_validate({**plan.model_dump(), "distribution": online})

    build = operation_build()

    def classify(distribution: object) -> str:
        artifact = build.runtime_artifact.model_copy(
            update={"distribution": distribution, "local_env": None}
        )
        wheel = build.model_copy(
            update={"runtime_artifact": artifact, "artifact_format": "cruxible-provider-v8"}
        )
        return policy.hosted_build_class(wheel, None)

    assert classify(plan.distribution) == "customer_cas_isolated"
    assert classify(online) == "refused"


def test_concurrent_remote_executions(hosted: FakeExecutor, tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from cruxible_core.providers.remote_fence import RemoteFence, remote_key

    request = _execution_request(hosted)
    start = Barrier(12, timeout=10)

    def run(index: int) -> None:
        fence = RemoteFence(tmp_path)
        invocation = f"sha256:{index:064x}"
        ticket = request.attempt.model_copy(
            update={
                "invocation_id": invocation,
                "attempt_id": invocation,
                "idempotency_key": remote_key("instance", invocation),
            }
        )
        start.wait()
        result = fence.execute(hosted, request.model_copy(update={"attempt": ticket}))
        assert result.attempt == ticket
        assert fence.confirmed("instance", invocation, ticket.binding_digest)

    with ThreadPoolExecutor(max_workers=12) as pool:
        list(pool.map(run, range(12)))
    assert len(hosted.requests) == 12
    assert not RemoteFence(tmp_path).recover_pending()


@pytest.mark.parametrize("in_worker", [False, True])
def test_sub_microsecond_launch_budget(
    hosted: FakeExecutor, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, in_worker: bool
) -> None:
    from threading import current_thread, main_thread

    from cruxible_core.providers import remote_fence
    from cruxible_core.providers.provider_process_leases import ProviderLocalRuntimeRefused

    request = _execution_request(hosted)
    expired = 20 - 0.5e-6
    ticks = iter([0.0, 0.0 if in_worker else expired])

    def clock() -> float:
        return next(ticks, 0.0) if current_thread() is main_thread() else expired

    monkeypatch.setattr(remote_fence, "monotonic", clock)
    with pytest.raises(ProviderLocalRuntimeRefused, match="budget_wall_clock"):
        remote_fence.RemoteFence(tmp_path).execute(hosted, request)
    assert hosted.calls == ["prepare", "reconcile", "cancel"]


def test_worker_exit_signals_owner(
    hosted: FakeExecutor, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cruxible_core.providers import remote_fence
    from cruxible_core.providers.provider_process_leases import ProviderLocalRuntimeRefused

    def exit_worker(request: ExecutionRequest) -> None:
        raise SystemExit

    monkeypatch.setattr(hosted, "execute", exit_worker)
    with pytest.raises(ProviderLocalRuntimeRefused, match="provider_unavailable"):
        remote_fence.RemoteFence(tmp_path).execute(hosted, _execution_request(hosted))
    assert hosted.calls == ["prepare", "reconcile", "cancel"]


def test_timeout_does_not_accept_a_late_reply(
    hosted: FakeExecutor, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from queue import Empty
    from threading import Event

    from cruxible_core.providers import remote_fence
    from cruxible_core.providers.provider_process_leases import ProviderLocalRuntimeRefused

    request = _execution_request(hosted)
    bound = request.binding
    store = remote_fence.RemoteFence(tmp_path)
    entered = Event()
    release = Event()
    finished = Event()
    execute = hosted.execute

    def delayed(request: ExecutionRequest) -> ExecutionResult:
        assert policy.read_isolated_cas_input(DIGEST) == b"x"
        entered.set()
        assert release.wait(5)
        try:
            with pytest.raises(PermissionError):
                policy.read_isolated_cas_input(DIGEST)
            return execute(request)
        finally:
            finished.set()

    def timeout(*args: Any, **kwargs: Any) -> None:
        assert entered.wait(5)
        assert not store.confirmed("instance", DIGEST, bound.commitment())
        raise Empty

    reconcile = hosted.reconcile

    def check_recovery(ticket: ExecutionAttempt) -> ExecutionStatus:
        with pytest.raises(PermissionError):
            policy.read_isolated_cas_input(DIGEST)
        return reconcile(ticket)

    monkeypatch.setattr(hosted, "execute", delayed)
    monkeypatch.setattr(hosted, "reconcile", check_recovery)
    monkeypatch.setattr(remote_fence.Queue, "get", timeout)
    try:
        with (
            policy._isolated_cas_input_scope(lambda _: b"x"),
            pytest.raises(ProviderLocalRuntimeRefused, match="budget_wall_clock"),
        ):
            store.execute(hosted, request)
        assert hosted.calls == ["prepare", "reconcile", "cancel"]
    finally:
        release.set()
    assert finished.wait(5)
    assert hosted.calls[-1] == "execute"
    assert store.confirmed("instance", DIGEST, bound.commitment())
    assert not store.confirmed("instance", DIGEST, DIGEST)
    with pytest.raises(remote_fence.RemoteRecoveryRequired):
        store.execute(hosted, request)


def test_hosted_activation_caps_metadata_before_decoding(
    hosted: FakeExecutor, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cruxible_core.providers import cas_code
    from cruxible_core.providers.provider_process_leases import ProviderLocalRuntimeRefused

    path = "providers/demo.json"
    monkeypatch.setattr(cas_code, "parse_provider", lambda *a, **k: pytest.fail("parsed"))
    with pytest.raises(ProviderLocalRuntimeRefused, match="metadata"):
        cas_code.candidate_executable_provider_changes(
            {path: b" " * (cas_code.CAS_LOCK_MAX_BYTES + 1)}, None, member_paths=[path]
        )
    assert not hosted.calls


def test_recovery_only_reads_unfinished_attempts(
    hosted: FakeExecutor, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3

    from cruxible_core.providers.remote_fence import RemoteFence

    # Count SQLite VM instructions, including the search for the pending row.
    # Counting executor calls alone would miss a scan of all finished history.
    connect = sqlite3.connect
    work = 0

    def tick() -> int:
        nonlocal work
        work += 1
        return 0

    def counted(path: Path, **kwargs: Any) -> sqlite3.Connection:
        db = connect(path, **kwargs)
        db.set_progress_handler(tick, 1)
        return db

    totals = []
    for size in (10, 100):
        folder = tmp_path / str(size)
        folder.mkdir()
        fence = RemoteFence(folder)
        for index in range(size):
            ticket = attempt().model_copy(update={"idempotency_key": f"sha256:{index:064x}"})
            fence.reserve(ticket)
            fence.transition(ticket, "reserved", "terminated", DIGEST)
        fence.reserve(attempt())
        work = 0
        with monkeypatch.context() as patch:
            patch.setattr(sqlite3, "connect", counted)
            assert not fence.recover_pending()
        totals.append(work)
    assert hosted.calls == ["reconcile", "cancel"] * 2
    assert 0 < totals[1] <= totals[0] * 1.1


def test_reviewed_local_package_requires_all_four_pins(hosted: FakeExecutor) -> None:
    from tests.test_providers.test_allowed_provider_builds import (
        SHA_A,
        SHA_B,
        SHA_C,
        _accepted_provider_with_pins,
    )

    provider = _accepted_provider_with_pins().provider
    exact = ("cruxible-provider-demo", "0.7.0", SHA_A, SHA_B)
    assert policy.hosted_build_class(provider, frozenset({exact})) == "first_party_local"
    assert policy.hosted_build_class(provider, None) == "refused"
    for index in range(4):
        changed = (*exact[:index], SHA_C, *exact[index + 1 :])
        assert policy.hosted_build_class(provider, frozenset({changed})) == "refused"
    assert not hosted.calls


def test_hosted_activation_requires_review_for_local_build(hosted: FakeExecutor) -> None:
    from types import SimpleNamespace

    from cruxible_core.providers.cas_code import staged_provider_activation
    from cruxible_core.providers.provider_process_leases import ProviderLocalRuntimeRefused
    from cruxible_core.runtime.provider_runtime import (
        AllowedProviderBuildV1,
        ProviderRuntimeOperationalConfigV1,
    )
    from tests.support.operation_world import build_files, operation_build

    build = operation_build()
    tree = build_files(build)

    def stage(operator: Any) -> Any:
        return staged_provider_activation(
            SimpleNamespace(),
            operator=operator,
            candidate_tree=tree,
            parent_tree=None,
            member_paths=tuple(tree),
        )

    runtime = SimpleNamespace(require_operational_config=ProviderRuntimeOperationalConfigV1)
    for source in (None, runtime, lambda: runtime):
        with (
            pytest.raises(ProviderLocalRuntimeRefused, match="provider_build_not_allowed"),
            stage(source),
        ):
            pytest.fail("unreviewed local build reached settlement")

    dist = build.runtime_artifact.distribution
    local = build.runtime_artifact.local_env
    assert local is not None
    reviewed = AllowedProviderBuildV1(
        package=dist.name,
        version=dist.version,
        wheel_sha256=dist.sha256,
        lock_sha256=local.lock_sha256,
    )
    runtime.require_operational_config = lambda: ProviderRuntimeOperationalConfigV1(
        allowed_provider_builds=(reviewed,)
    )
    with stage(lambda: runtime) as staged:
        assert not staged.registered_digests
    assert not hosted.calls
