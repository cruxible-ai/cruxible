"""Zero-network executor contract and hosted execution conformance."""

from __future__ import annotations

import hashlib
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
        raw = (
            b'{"protocol_version":"2.0","status":"ok","run_id":"'
            + request.run_id.encode()
            + b'","output":{"rows":[]}}'
        )
        return ExecutionResult(
            attempt=request.attempt,
            envelope=raw,
            envelope_digest="sha256:" + hashlib.sha256(raw).hexdigest(),
            cpu_microseconds=2,
            peak_memory_bytes=32,
            started_at_us=1,
            finished_at_us=3,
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
