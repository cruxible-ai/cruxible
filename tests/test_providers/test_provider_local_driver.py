"""Local Provider binding and invocation enforce the ruled B2 boundary."""

from __future__ import annotations

import base64
import contextlib
import gc
import hashlib
import inspect
import json
import os
import shutil
import signal
import socket
import stat
import subprocess
import tempfile
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

import cruxible_core.providers.provider_local_runtime as local_runtime_module
import cruxible_core.providers.provider_process_leases as process_lease_module
from cruxible_client.contracts._legacy.providers import (
    ProviderRuntimeArtifactPayloadV1,
    ProviderV2,
)
from cruxible_client.contracts.canonical import canonical_bytes
from cruxible_client.contracts.captures import CanonicalDuration
from cruxible_client.contracts.procedure_runtime_policy import ProcedureRuntimePolicy
from cruxible_client.contracts.procedures.models import ProcedureBudget, ProcedureHardCaps
from cruxible_client.contracts.provider_execution import (
    ProviderSecretBindingIdentity,
    ProviderSecretReference,
    ProviderSecretResolutionPlan,
    VerifiedProviderBinding,
    provider_secret_binding_identity_digest,
)
from cruxible_client.contracts.provider_operations import operation_signature_digest
from cruxible_client.contracts.providers import (
    AcceptedProvider,
    provider_digest,
    provider_expected_implementation_records,
    provider_path,
)
from cruxible_core.providers.provider_local_runtime import (
    BoundLocalProviderV1,
    EnvironmentProviderSecretResolver,
    FileProviderSecretStore,
    LocalProviderDeploymentV1,
    LocalProviderExecutionDriver,
    ProviderLocalRuntimeInvoker,
    ProviderLocalRuntimeRefused,
    ProviderSecretResolverRegistry,
    ProviderSpawnDeadline,
    _assert_no_secret,
    _open_secret_channel,
    _run_child,
    provider_environment_secret_key,
    translate_provider_budget,
)
from cruxible_core.providers.provider_process_leases import (
    ProviderProcessLeaseStore,
    ProviderProcessLeaseV1,
)
from cruxible_core.providers.provider_runtime_contract import (
    ProviderRuntimeBudgets,
    ProviderRuntimeRunContext,
)
from tests.core_support._p2b1_support import provider_v2
from tests.core_support._provider_seal_support import write_test_provider_seal_v2
from tests.support.invocation_ids import unique_invocation_id
from tests.support.procedures import procedure_budget, procedure_hard_caps
from tests.support.short_temporary_root import short_temporary_directory


def _digest(label: str) -> str:
    return "sha256:" + hashlib.sha256(label.encode()).hexdigest()


@pytest.fixture
def _lease_store(
    request: pytest.FixtureRequest,
) -> Callable[[Path], ProviderProcessLeaseStore]:
    """Own short socket namespaces for the test, including failure teardown."""

    def create(root: Path) -> ProviderProcessLeaseStore:
        # macOS's default temporary root can exceed the AF_UNIX path budget.
        control = short_temporary_directory("provider-control-")
        request.addfinalizer(lambda: shutil.rmtree(control, ignore_errors=True))
        return ProviderProcessLeaseStore(root, control_root=control)

    return create


def _budget(*, capture_bytes: int = 2_000_000) -> ProcedureBudget:
    return procedure_budget(
        wall_clock=CanonicalDuration(microseconds=5_900_000),
        max_provider_calls=2,
        max_capture_bytes=capture_bytes,
        max_items=20,
    )


def _caps() -> ProcedureHardCaps:
    return procedure_hard_caps(
        preset="provider",
        max_wall_clock=CanonicalDuration(microseconds=4_100_000),
        max_provider_calls=5,
        max_capture_bytes=3_000_000,
        max_items=30,
    )


def _secret_plan(
    *, epoch: str = "7", resolver: str = "environment"
) -> ProviderSecretResolutionPlan:
    reference = ProviderSecretReference(
        realm="billing",
        name="api",
        epoch=epoch,
        purpose="provider test",
        resolver_kind=resolver,
    )
    digest = provider_secret_binding_identity_digest(
        ProviderSecretBindingIdentity(realm=reference.realm, name=reference.name)
    )
    return ProviderSecretResolutionPlan(references=(reference,), binding_identity_digests=(digest,))


def test_capture_free_budget_comes_from_governed_policy_and_rounds_down() -> None:
    first = translate_provider_budget(
        budget=_budget(),
        hard_caps=_caps(),
        runtime_policy=ProcedureRuntimePolicy(provider_output_bytes_cap=1_048_576),
        remaining_wall_clock_microseconds=3_900_000,
        result_bytes_cap=900_000,
        produces_capture=False,
    )
    second = translate_provider_budget(
        budget=_budget(),
        hard_caps=_caps(),
        runtime_policy=ProcedureRuntimePolicy(provider_output_bytes_cap=700_000),
        remaining_wall_clock_microseconds=3_900_000,
        result_bytes_cap=900_000,
        produces_capture=False,
    )

    assert first.runtime_wall_clock_seconds == 3
    assert first.procedure_output_bytes_cap is None
    assert first.runtime_output_bytes_cap == 1_048_576
    assert second.runtime_output_bytes_cap == 700_000


def test_provider_budget_refuses_before_spawn_when_whole_second_or_call_is_absent() -> None:
    with pytest.raises(ProviderLocalRuntimeRefused) as wall:
        translate_provider_budget(
            budget=_budget(),
            hard_caps=_caps(),
            runtime_policy=ProcedureRuntimePolicy(provider_output_bytes_cap=1_048_576),
            remaining_wall_clock_microseconds=999_999,
            result_bytes_cap=100,
            produces_capture=False,
        )
    assert wall.value.code == "budget_wall_clock"

    with pytest.raises(ProviderLocalRuntimeRefused) as calls:
        translate_provider_budget(
            budget=_budget().model_copy(update={"max_provider_calls": 0}),
            hard_caps=_caps(),
            runtime_policy=ProcedureRuntimePolicy(provider_output_bytes_cap=1_048_576),
            remaining_wall_clock_microseconds=2_000_000,
            result_bytes_cap=100,
            produces_capture=False,
        )
    assert calls.value.code == "budget_max_provider_calls_exceeded"


def test_secret_identity_is_epoch_and_resolver_independent_and_file_store_is_private(
    tmp_path: Path,
) -> None:
    first = _secret_plan(epoch="1", resolver="file")
    rotated = _secret_plan(epoch="2", resolver="environment")
    assert first.binding_identity_digests == rotated.binding_identity_digests

    store = FileProviderSecretStore(tmp_path / "custody")
    reference = first.references[0]
    store.put(reference, "not-in-any-receipt")
    assert store.resolve(reference) == "not-in-any-receipt"
    assert stat.S_IMODE(store.root.stat().st_mode) == 0o700
    assert stat.S_IMODE(store.material_path(reference).stat().st_mode) == 0o600


def _fake_interpreter(path: Path) -> Path:
    path.write_text(
        """#!/usr/bin/python3
import json, os, socket, sys, threading
if len(sys.argv) > 1 and sys.argv[1].endswith("provider_child_fence.py"):
    invocation_id, control_path = sys.argv[2:4]
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(control_path)
    os.chmod(control_path, 0o600)
    server.listen(2)
    def echo():
        while True:
            try:
                connection, _ = server.accept()
            except OSError:
                return
            with connection:
                received = connection.recv(4096).decode("utf-8")
                answer = invocation_id.encode("utf-8") if received == invocation_id else b""
                connection.sendall(answer)
    threading.Thread(target=echo, daemon=True).start()
document = json.loads(sys.stdin.buffer.read())
json.dump({
    "protocol_version": "2.0",
    "run_id": document["run_id"],
    "status": "ok",
    "output": {"echo": document["input"]["value"]},
    "refusal": None,
    "error": None,
    "trace": {"endpoints_contacted": ["https://example.test"], "events": [], "metrics": {}}
}, sys.stdout, sort_keys=True, separators=(",", ":"))
""",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


def _sha256_file(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def test_local_bind_reproduces_distribution_lock_materialization_and_runtime_membership(
    tmp_path: Path,
) -> None:
    distribution = tmp_path / "provider.whl"
    distribution.write_bytes(b"provider-wheel")
    lock = tmp_path / "uv.lock"
    lock.write_bytes(b"exact-lock")
    materialization_digest = _digest("materialization")
    environment_manifest = tmp_path / "environment.json"
    interpreter = _fake_interpreter(tmp_path / "fake-python")
    covered = write_test_provider_seal_v2(
        environment_root=tmp_path,
        seal_path=environment_manifest,
        interpreter_path=interpreter,
        lock_digest=_sha256_file(lock),
        materialization_digest=materialization_digest,
    )
    from cruxible_client.contracts.providers import provider_manifest_digest

    base = provider_v2()
    assert base.runtime_artifact.local_env is not None
    manifest = base.runtime_artifact.manifest.model_copy(
        update={
            "implementations": tuple(
                impl.model_copy(update={"requires_extras": ("engine",)})
                for impl in base.runtime_artifact.manifest.implementations
            )
        }
    )
    payload = ProviderRuntimeArtifactPayloadV1(
        provider_id=base.runtime_artifact.provider_id,
        status=base.runtime_artifact.status,
        manifest=manifest,
        manifest_digest=provider_manifest_digest(manifest),
        distribution=base.runtime_artifact.distribution.model_copy(
            update={"sha256": _sha256_file(distribution)}
        ),
        local_env=base.runtime_artifact.local_env.model_copy(
            update={
                "lock_sha256": _sha256_file(lock),
                "materialization_digests": {"linux-cp311+engine": materialization_digest},
            }
        ),
        container=base.runtime_artifact.container,
    )
    from cruxible_client.contracts.artifacts import ArtifactIdentity

    # A bare ProviderV2 (not a ProviderBuild), as this probe needs: it isolates
    # distribution/lock/materialization recomputation from the separate
    # installation-verification path (covered by test_provider_installation_verification.py).
    provider = ProviderV2(
        identity=ArtifactIdentity(kind="Provider", name="demo-provider"),
        control_domain=base.control_domain,
        signing_keys=base.signing_keys,
        capture_contract_digests=base.capture_contract_digests,
        runtime_artifact=payload,
        implementations=provider_expected_implementation_records(payload),
        operations=base.operations,
        declares=base.declares,
    )
    accepted = AcceptedProvider(
        path=provider_path(provider.identity.name),
        provider=provider,
        artifact_digest=provider_digest(provider).tagged,
    )
    implementation = provider.implementations[0]
    deployment = LocalProviderDeploymentV1(
        deployment_digest=_digest("deployment"),
        distribution_path=distribution,
        lock_path=lock,
        environment_path=tmp_path,
        environment_manifest_path=environment_manifest,
        environment_pin_key="linux-cp311+engine",
        interpreter_path=interpreter,
        provider_runtime_version="1.0.0",
    )

    bound = LocalProviderExecutionDriver().bind(
        accepted, provider.operations[0], implementation.implementation_digest, deployment
    )
    assert bound.binding.materialization_digest == materialization_digest
    assert bound.binding.environment_manifest_digest == _sha256_file(environment_manifest)

    runtime_file = next(
        path for path in covered if "cruxible_provider_runtime/__init__" in str(path)
    )
    original_runtime = runtime_file.read_bytes()
    runtime_file.write_bytes(b"tampered")
    with pytest.raises(ProviderLocalRuntimeRefused) as tampered_runtime:
        LocalProviderExecutionDriver().bind(
            accepted, provider.operations[0], implementation.implementation_digest, deployment
        )
    assert tampered_runtime.value.code == "environment_divergence"
    runtime_file.write_bytes(original_runtime)

    hardlink = tmp_path / "runtime-hardlink"
    os.link(runtime_file, hardlink)
    with pytest.raises(ProviderLocalRuntimeRefused) as multiply_linked:
        LocalProviderExecutionDriver().bind(
            accepted, provider.operations[0], implementation.implementation_digest, deployment
        )
    assert multiply_linked.value.code == "environment_divergence"
    hardlink.unlink()

    runtime_backup = tmp_path.parent / f"{tmp_path.name}-runtime-backup"
    runtime_backup.write_bytes(original_runtime)
    runtime_file.unlink()
    runtime_file.symlink_to(runtime_backup)
    with pytest.raises(ProviderLocalRuntimeRefused) as symlinked:
        LocalProviderExecutionDriver().bind(
            accepted, provider.operations[0], implementation.implementation_digest, deployment
        )
    assert symlinked.value.code == "environment_divergence"
    runtime_file.unlink()
    runtime_file.write_bytes(original_runtime)
    runtime_backup.unlink()

    seal_bytes = environment_manifest.read_bytes()
    manifest_payload = json.loads(seal_bytes)
    manifest_payload["files"] = manifest_payload["files"][:-1]
    environment_manifest.write_bytes(canonical_bytes(manifest_payload))
    with pytest.raises(ProviderLocalRuntimeRefused) as incomplete_manifest:
        LocalProviderExecutionDriver().bind(
            accepted, provider.operations[0], implementation.implementation_digest, deployment
        )
    assert incomplete_manifest.value.code == "environment_divergence"
    environment_manifest.write_bytes(seal_bytes)

    manifest_payload = json.loads(seal_bytes)
    manifest_payload["files"][0]["path"] = "../escaped"
    environment_manifest.write_bytes(canonical_bytes(manifest_payload))
    with pytest.raises(ProviderLocalRuntimeRefused) as escaping_manifest:
        LocalProviderExecutionDriver().bind(
            accepted, provider.operations[0], implementation.implementation_digest, deployment
        )
    # A seal declaring a path outside the environment is not a divergence
    # between the seal and the running code: it is an unusable cached seal, so
    # it refuses at the cache boundary before any comparison happens.
    assert escaping_manifest.value.code == "cache_integrity"
    environment_manifest.write_bytes(seal_bytes)

    verified_environment = tmp_path / "verified-environment"
    verified_environment.mkdir()
    with pytest.raises(ProviderLocalRuntimeRefused) as escaped_environment:
        LocalProviderExecutionDriver().bind(
            accepted,
            provider.operations[0],
            implementation.implementation_digest,
            replace(deployment, environment_path=verified_environment),
        )
    assert escaped_environment.value.code == "environment_divergence"

    manifest_payload = json.loads(environment_manifest.read_bytes())
    manifest_payload["installed_distributions"] = {"demo-provider": "1.0.0"}
    environment_manifest.write_bytes(canonical_bytes(manifest_payload))
    with pytest.raises(ProviderLocalRuntimeRefused) as missing_runtime:
        LocalProviderExecutionDriver().bind(
            accepted, provider.operations[0], implementation.implementation_digest, deployment
        )
    assert missing_runtime.value.code == "provider_runtime_not_in_materialization"

    # The cached seal itself is the cache boundary: absent, unreadable and
    # non-canonical bytes are cache facts, not a divergence between the seal and
    # the code that would run.
    environment_manifest.write_bytes(b"{not json")
    with pytest.raises(ProviderLocalRuntimeRefused) as malformed_seal:
        LocalProviderExecutionDriver().bind(
            accepted, provider.operations[0], implementation.implementation_digest, deployment
        )
    assert malformed_seal.value.code == "cache_integrity"

    environment_manifest.write_bytes(b'{"b": 1, "a": 2}')
    with pytest.raises(ProviderLocalRuntimeRefused) as noncanonical_seal:
        LocalProviderExecutionDriver().bind(
            accepted, provider.operations[0], implementation.implementation_digest, deployment
        )
    assert noncanonical_seal.value.code == "cache_integrity"

    environment_manifest.unlink()
    with pytest.raises(ProviderLocalRuntimeRefused) as absent_seal:
        LocalProviderExecutionDriver().bind(
            accepted, provider.operations[0], implementation.implementation_digest, deployment
        )
    assert absent_seal.value.code == "cache_integrity"
    environment_manifest.write_bytes(seal_bytes)

    # A RECORD entry that really does leave the environment names itself in the
    # refusal instead of dissolving into an unexplained closure mismatch.
    record = next(tmp_path.rglob("RECORD"))
    original_record = record.read_text(encoding="utf-8")
    record.write_text(f"{original_record}../../../../escaped-payload,,\n", encoding="utf-8")
    with pytest.raises(ProviderLocalRuntimeRefused) as escaping_record:
        LocalProviderExecutionDriver().bind(
            accepted, provider.operations[0], implementation.implementation_digest, deployment
        )
    assert escaping_record.value.code == "environment_divergence"
    assert "../../../../escaped-payload" in str(escaping_record.value)
    record.write_text(original_record, encoding="utf-8")


def test_local_driver_runs_in_isolated_directory_with_fd_secret_and_attribution_egress(
    _lease_store: Callable[[Path], ProviderProcessLeaseStore],
    tmp_path: Path,
) -> None:
    interpreter = _fake_interpreter(tmp_path / "fake-python")
    binding = BoundLocalProviderV1(
        binding=VerifiedProviderBinding(
            provider_artifact_digest=_digest("provider"),
            operation="demo.interface",
            operation_signature_digest=_digest("interface"),
            implementation_digest=_digest("implementation"),
            deployment_digest=_digest("deployment"),
            materialization_digest=_digest("materialization"),
            environment_manifest_digest=_digest("environment"),
            entrypoint="demo.runtime:Provider",
            declared_endpoints=("https://example.test",),
        ),
        interpreter_path=interpreter,
    )
    plan = _secret_plan()
    registry = ProviderSecretResolverRegistry(
        (
            EnvironmentProviderSecretResolver(
                {provider_environment_secret_key(plan.references[0]): "credential-value"}
            ),
        )
    )
    context = ProviderRuntimeRunContext(
        protocol_version="2.0",
        run_id="RUN-local",
        operation="demo.interface",
        operation_signature_digest=_digest("interface"),
        build_digest=_digest("provider"),
        implementation_digest=_digest("implementation"),
        entrypoint="demo.runtime:Provider",
        coordinates={"accepted_generation": 4},
        input={"value": "hello"},
        budgets=ProviderRuntimeBudgets(wall_clock_seconds=2, output_bytes=16_384),
    )

    leases = _lease_store(tmp_path / "process-leases")
    outcome = LocalProviderExecutionDriver().invoke(
        binding,
        context,
        secret_plan=plan,
        secret_resolvers=registry,
        invocation_id=unique_invocation_id(),
        process_leases=leases,
    )

    assert outcome.envelope.output == {"echo": "hello"}
    assert outcome.egress.observer_grade == "attribution"
    assert outcome.egress.observed_endpoints == ("https://example.test",)
    assert "credential-value" not in repr(outcome)
    assert tuple(leases.root.glob("*.json")) == ()


def test_local_driver_detects_raw_secret_leak_before_parsing(
    _lease_store: Callable[[Path], ProviderProcessLeaseStore], tmp_path: Path
) -> None:
    interpreter = _fake_interpreter(tmp_path / "fake-python")
    # Put the secret in the ordinary payload so the pre-spawn byte check is decisive.
    context = ProviderRuntimeRunContext(
        protocol_version="2.0",
        run_id="RUN-leak",
        operation="demo.interface",
        operation_signature_digest=_digest("interface"),
        build_digest=_digest("provider"),
        implementation_digest=_digest("implementation"),
        entrypoint="demo.runtime:Provider",
        input={"value": "credential-value"},
        budgets=ProviderRuntimeBudgets(wall_clock_seconds=2, output_bytes=16_384),
    )
    bound = BoundLocalProviderV1(
        binding=VerifiedProviderBinding(
            provider_artifact_digest=_digest("provider"),
            operation="demo.interface",
            operation_signature_digest=_digest("interface"),
            implementation_digest=_digest("implementation"),
            deployment_digest=_digest("deployment"),
            materialization_digest=_digest("materialization"),
            environment_manifest_digest=_digest("environment"),
            entrypoint="demo.runtime:Provider",
        ),
        interpreter_path=interpreter,
    )
    registry = ProviderSecretResolverRegistry(
        (
            EnvironmentProviderSecretResolver(
                {
                    provider_environment_secret_key(_secret_plan().references[0]): (
                        "credential-value"
                    )
                }
            ),
        )
    )

    with pytest.raises(ProviderLocalRuntimeRefused) as caught:
        LocalProviderExecutionDriver().invoke(
            bound,
            context,
            secret_plan=_secret_plan(),
            secret_resolvers=registry,
            invocation_id=unique_invocation_id(),
            process_leases=_lease_store(tmp_path / "leak-leases"),
        )
    assert caught.value.code == "secret_leak"


def test_secret_channel_read_descriptor_has_exactly_one_parent_owner(
    _lease_store: Callable[[Path], ProviderProcessLeaseStore], tmp_path: Path
) -> None:
    leases = _lease_store(tmp_path / "secret-owner-leases")
    with _open_secret_channel({"ref": "secret"}, join_timeout_seconds=2) as secret_fd:
        assert secret_fd is not None
        outcome = _run_child(
            _fake_interpreter(tmp_path / "secret-owner-python"),
            entrypoint="demo.runtime:Provider",
            context=b'{"run_id":"RUN-secret-owner","input":{"value":"ok"}}',
            budgets=ProviderRuntimeBudgets(wall_clock_seconds=2, output_bytes=65_536),
            secret_fd=secret_fd,
            invocation_id=unique_invocation_id(),
            process_leases=leases,
        )
        assert json.loads(outcome.stdout)["status"] == "ok"
        os.fstat(secret_fd)
    with pytest.raises(OSError):
        os.fstat(secret_fd)


def test_successful_invocation_kills_only_inside_the_unreaped_zombie_window(
    _lease_store: Callable[[Path], ProviderProcessLeaseStore],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    signals: list[tuple[int, int]] = []
    termination_entry: list[tuple[int | None, bool]] = []
    real_killpg = os.killpg
    real_terminate = local_runtime_module._terminate_process_group

    def observe(process_group_id: int, sent_signal: int) -> None:
        signals.append((process_group_id, sent_signal))
        real_killpg(process_group_id, sent_signal)

    def terminate(process, timeout_seconds, **kwargs):  # type: ignore[no-untyped-def]
        group_exists = True
        try:
            real_killpg(process.pid, 0)
        except ProcessLookupError:
            group_exists = False
        except PermissionError:
            pass
        termination_entry.append((process.returncode, group_exists))
        return real_terminate(process, timeout_seconds, **kwargs)

    monkeypatch.setattr(os, "killpg", observe)
    monkeypatch.setattr(local_runtime_module, "_terminate_process_group", terminate)
    outcome = _run_child(
        _fake_interpreter(tmp_path / "success-python"),
        entrypoint="demo.runtime:Provider",
        context=b'{"run_id":"RUN-success","input":{"value":"ok"}}',
        budgets=ProviderRuntimeBudgets(wall_clock_seconds=2, output_bytes=65_536),
        secret_fd=None,
        invocation_id=unique_invocation_id(),
        process_leases=_lease_store(tmp_path / "success-leases"),
    )
    assert json.loads(outcome.stdout)["status"] == "ok"
    assert termination_entry == [(None, True)]
    assert len([item for item in signals if item[1] == signal.SIGKILL]) == 1


def test_process_recovery_kills_an_echo_verified_invocation_group(
    _lease_store: Callable[[Path], ProviderProcessLeaseStore], tmp_path: Path
) -> None:
    interpreter = _fake_interpreter(tmp_path / "fake-python")
    leases = _lease_store(tmp_path / "process-leases")
    invocation_id = unique_invocation_id()
    record_path, control_path = leases.paths(invocation_id)
    wrapper = tmp_path / "provider_child_fence.py"
    wrapper.write_text("# marker", encoding="utf-8")
    process = subprocess.Popen(
        [
            str(interpreter),
            str(wrapper),
            invocation_id,
            str(control_path),
            "demo.runtime:Provider",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    leases.publish(invocation_id, pid=process.pid, process_group_id=process.pid)
    lease = leases.require(invocation_id)
    assert lease.pid == process.pid

    result = leases.recover_all()
    assert result.recovered == (invocation_id,)
    assert result.removed == ()
    assert result.could_not_clean == ()
    process.wait(timeout=1)
    assert tuple(leases.root.glob("*.json")) == ()


def test_process_recovery_waits_through_a_transient_permission_probe(
    _lease_store: Callable[[Path], ProviderProcessLeaseStore], tmp_path: Path, monkeypatch
) -> None:
    leases = _lease_store(tmp_path / "process-leases")
    invocation_id = _digest("permission-probe")
    record_path, control_path = leases.paths(invocation_id)
    record_path.write_bytes(
        canonical_bytes(
            {
                "invocation_id": invocation_id,
                "pid": 101,
                "process_group_id": 202,
                "session_id": 303,
                "boot_id": "boot",
                "process_start_time": "start",
            }
        )
    )
    lease = ProviderProcessLeaseV1(
        invocation_id=invocation_id,
        pid=101,
        process_group_id=202,
        session_id=303,
        boot_id="boot",
        process_start_time="start",
        control_path=control_path,
        record_path=record_path,
    )
    monkeypatch.setattr(leases, "require_echo", lambda value: value.pid)
    monkeypatch.setattr(process_lease_module, "descendant_processes", lambda _pid: ())
    monkeypatch.setattr(process_lease_module, "_current_boot_id", lambda: "boot")
    monkeypatch.setattr("os.waitpid", lambda pid, flags: (0, 0))
    probes = iter((PermissionError(), ProcessLookupError()))

    def killpg(process_group_id: int, sent_signal: int) -> None:
        assert process_group_id == lease.process_group_id
        if sent_signal == 0:
            raise next(probes)
        assert sent_signal == signal.SIGKILL

    monkeypatch.setattr("os.killpg", killpg)

    result = leases.recover_all()
    assert result.recovered == (invocation_id,)
    assert not record_path.exists()


def test_spawned_child_is_killed_when_its_owned_lease_cannot_be_verified(
    _lease_store: Callable[[Path], ProviderProcessLeaseStore], tmp_path: Path, monkeypatch
) -> None:
    leases = _lease_store(tmp_path / "process-leases")
    invocation_id = _digest("unverified-child")
    killed: list[tuple[int, int]] = []

    class _Process:
        pid = 707
        returncode = None

        @staticmethod
        def wait(*, timeout: float):
            assert timeout > 0
            return -signal.SIGKILL

    monkeypatch.setattr("subprocess.Popen", lambda *args, **kwargs: _Process())
    monkeypatch.setattr("os.getsid", lambda _pid: 707)
    monkeypatch.setattr("os.getpgid", lambda _pid: 707)
    monkeypatch.setattr(process_lease_module, "_current_boot_id", lambda: "boot")
    monkeypatch.setattr(process_lease_module, "_process_start_time", lambda _pid: "start")
    monkeypatch.setattr(
        local_runtime_module,
        "snapshot_provider_descendants",
        lambda _pid, **_kwargs: (),
    )
    monkeypatch.setattr(
        leases,
        "require",
        lambda value: (_ for _ in ()).throw(
            ProviderLocalRuntimeRefused("provider_process_lease_invalid", "lease invalid")
        ),
    )

    def killpg(pid: int, sent_signal: int) -> None:
        if sent_signal == 0:
            raise ProcessLookupError
        killed.append((pid, sent_signal))

    monkeypatch.setattr("os.killpg", killpg)

    with pytest.raises(ProviderLocalRuntimeRefused, match="lease invalid"):
        _run_child(
            tmp_path / "python",
            entrypoint="demo.runtime:Provider",
            context=b"{}",
            budgets=ProviderRuntimeBudgets(wall_clock_seconds=1, output_bytes=1024),
            secret_fd=None,
            invocation_id=invocation_id,
            process_leases=leases,
        )
    assert killed == [(_Process.pid, signal.SIGKILL)]
    record_path, control_path = leases.paths(invocation_id)
    assert not record_path.exists()
    assert not control_path.exists()


def test_wall_clock_escape_is_typed_killed_and_unfenced_only_after_death(
    _lease_store: Callable[[Path], ProviderProcessLeaseStore],
    tmp_path: Path,
) -> None:
    marker = tmp_path / "alive.txt"
    interpreter = tmp_path / "escaping-python"
    interpreter.write_text(
        f"""#!/usr/bin/env python3
import os, socket, sys, threading, time
invocation_id, control_path = sys.argv[2:4]
server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
server.bind(control_path)
server.listen(2)
def echo():
    while True:
        try:
            connection, _ = server.accept()
        except OSError:
            return
        with connection:
            data = connection.recv(4096).decode()
            connection.sendall(invocation_id.encode() if data == invocation_id else b"")
threading.Thread(target=echo, daemon=True).start()
sys.stdout.write('{{"protocol_version":"2.0","run_id":"RUN-x","status":"ok",'
                 '"output":{{"a":1}},"trace":{{"endpoints_contacted":[],"events":[],"metrics":{{}}}}}}')
sys.stdout.flush()
os.close(1)
os.close(2)
with open({str(marker)!r}, "a") as handle:
    for _ in range(400):
        time.sleep(0.05)
        handle.write("alive\\n")
        handle.flush()
""",
        encoding="utf-8",
    )
    interpreter.chmod(0o755)
    leases = _lease_store(tmp_path / "escape-leases")
    invocation_id = unique_invocation_id()

    with pytest.raises(ProviderLocalRuntimeRefused) as caught:
        _run_child(
            interpreter,
            entrypoint="demo.runtime:Provider",
            context=b'{"run_id":"RUN-x"}',
            budgets=ProviderRuntimeBudgets(wall_clock_seconds=0.25, output_bytes=65_536),
            secret_fd=None,
            invocation_id=invocation_id,
            process_leases=leases,
        )
    assert caught.value.code == "budget_wall_clock"
    assert tuple(leases.root.glob("*.json")) == ()
    first = marker.read_text().count("alive") if marker.exists() else 0
    time.sleep(0.2)
    second = marker.read_text().count("alive") if marker.exists() else 0
    assert second == first


def test_a_detached_grandchild_does_not_strand_a_successful_runs_lease(
    _lease_store: Callable[[Path], ProviderProcessLeaseStore],
    tmp_path: Path,
) -> None:
    """A child that forks a ``setsid`` grandchild still succeeds and releases its lease.

    The grandchild is outside the child's session and is not promised to be
    killed (maintainer ruling, 2026-10-12), so the test kills it.
    """

    interpreter = tmp_path / "setsid-grandchild-python"
    marker = tmp_path / "setsid-grandchild.txt"
    interpreter.write_text(
        """#!/usr/bin/env python3
import json, os, socket, sys, threading, time
invocation_id, control_path, marker = sys.argv[2:5]
server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
server.bind(control_path)
os.chmod(control_path, 0o600)
server.listen(2)
def echo():
    while True:
        try:
            connection, _ = server.accept()
        except OSError:
            return
        with connection:
            data = connection.recv(4096).decode("utf-8")
            connection.sendall(invocation_id.encode() if data == invocation_id else b"")
threading.Thread(target=echo, daemon=True).start()
document = json.loads(sys.stdin.buffer.read())
pid = os.fork()
if pid == 0:
    os.setsid()
    null = os.open(os.devnull, os.O_RDWR)
    for fd in (0, 1, 2):
        os.dup2(null, fd)
    with open(marker, "a") as handle:
        for _ in range(400):
            time.sleep(0.05)
            handle.write("alive\\n")
            handle.flush()
    os._exit(0)
json.dump({"protocol_version":"2.0","run_id":document["run_id"],"status":"ok",
           "output":{"echo":"ok"},"refusal":None,"error":None,
           "trace":{"endpoints_contacted":[],"events":[],"metrics":{}}},
          sys.stdout, sort_keys=True, separators=(",", ":"))
sys.stdout.flush()
""",
        encoding="utf-8",
    )
    interpreter.chmod(0o755)
    leases = _lease_store(tmp_path / "setsid-leases")
    try:
        outcome = _run_child(
            interpreter,
            entrypoint=str(marker),
            context=b'{"run_id":"RUN-setsid","input":{"value":"ok"}}',
            budgets=ProviderRuntimeBudgets(wall_clock_seconds=3, output_bytes=65_536),
            secret_fd=None,
            invocation_id=unique_invocation_id(),
            process_leases=leases,
        )
        assert json.loads(outcome.stdout)["status"] == "ok"
        assert tuple(leases.root.glob("*.json")) == ()
    finally:
        for line in subprocess.run(
            ["ps", "-Ao", "pid=,command="],
            capture_output=True,
            text=True,
            check=False,
        ).stdout.splitlines():
            if "setsid-grandchild-python" in line:
                with contextlib.suppress(OSError, ValueError):
                    os.kill(int(line.split()[0]), signal.SIGKILL)


def test_fence_survivor_never_masks_the_original_typed_refusal(
    _lease_store: Callable[[Path], ProviderProcessLeaseStore],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    interpreter = _fake_interpreter(tmp_path / "original-refusal-python")
    leases = _lease_store(tmp_path / "original-refusal-leases")
    real_terminate = local_runtime_module._terminate_process_group

    def terminate(*args: object, **kwargs: object) -> None:
        real_terminate(*args, **kwargs)  # type: ignore[arg-type]
        raise ProviderLocalRuntimeRefused(
            "provider_process_group_survived_recovery",
            "synthetic survivor after cleanup",
        )

    monkeypatch.setattr(local_runtime_module, "_terminate_process_group", terminate)
    with pytest.raises(ProviderLocalRuntimeRefused) as caught:
        _run_child(
            interpreter,
            entrypoint="demo.runtime:Provider",
            context=b'{"run_id":"RUN-original","input":{"value":"ok"}}',
            budgets=ProviderRuntimeBudgets(wall_clock_seconds=2, output_bytes=1),
            secret_fd=None,
            invocation_id=unique_invocation_id(),
            process_leases=leases,
        )
    assert caught.value.code == "budget_output_size"
    assert caught.value.details["process_fence_failure"] == {
        "code": "provider_process_group_survived_recovery",
        "message": ("provider_process_group_survived_recovery: synthetic survivor after cleanup"),
    }
    record_path, _control_path = leases.paths(unique_invocation_id())
    assert record_path.exists()


def test_every_provider_process_timeout_reads_the_operational_config_source() -> None:
    lease_source = inspect.getsource(ProviderProcessLeaseStore)
    channel_source = inspect.getsource(_open_secret_channel)
    collect_source = inspect.getsource(local_runtime_module._collect_child_output)
    assert "settimeout(self.acquisition_timeout_seconds)" in lease_source
    assert "writer.join(timeout=join_timeout_seconds)" in channel_source
    assert "writer.join(timeout=writer_join_timeout_seconds)" in collect_source
    assert "time.monotonic() + 5" not in lease_source


def test_recovery_removes_dead_records_without_starving_later_records(
    _lease_store: Callable[[Path], ProviderProcessLeaseStore], tmp_path: Path
) -> None:
    leases = _lease_store(tmp_path / "recovery-leases")
    invocation_ids = tuple(_digest(f"dead-{index}") for index in range(4))
    for invocation_id in invocation_ids:
        record_path, control_path = leases.paths(invocation_id)
        record_path.write_bytes(
            canonical_bytes(
                {
                    "invocation_id": invocation_id,
                    "pid": 999_999,
                    "process_group_id": 999_999,
                }
            )
        )
        assert not control_path.exists()

    result = leases.recover_all()
    assert {item.invocation_id for item in result.removed} == set(invocation_ids)
    assert {item.reason for item in result.removed} == {"dead_orphan"}
    assert result.recovered == ()
    assert tuple(leases.root.glob("*.json")) == ()


def test_recovery_never_signals_a_reused_pid_without_exact_os_identity(
    _lease_store: Callable[[Path], ProviderProcessLeaseStore],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    leases = _lease_store(tmp_path / "reused-pid-leases")
    invocation_id = _digest("reused-pid")
    record_path, _control_path = leases.paths(invocation_id)
    record_path.write_bytes(
        canonical_bytes(
            {
                "invocation_id": invocation_id,
                "pid": 707,
                "process_group_id": 707,
                "boot_id": "prior-boot",
                "process_start_time": "prior-start",
            }
        )
    )
    signals: list[tuple[int, int]] = []
    monkeypatch.setattr(process_lease_module, "_current_boot_id", lambda: "current-boot")
    monkeypatch.setattr(os, "killpg", lambda pgid, sent: signals.append((pgid, sent)))

    result = leases.recover_all()

    assert signals == []
    assert result.recovered == ()
    assert tuple(item.invocation_id for item in result.removed) == (invocation_id,)
    assert tuple(item.reason for item in result.removed) == ("dead_orphan",)
    assert not record_path.exists()


def test_recovery_isolates_a_survivor_and_continues_to_later_records(
    _lease_store: Callable[[Path], ProviderProcessLeaseStore],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    leases = _lease_store(tmp_path / "isolated-recovery-leases")
    invocation_ids = (_digest("blocked"), _digest("later"))
    for ordinal, invocation_id in enumerate(invocation_ids, start=1):
        record_path, _control_path = leases.paths(invocation_id)
        record_path.write_bytes(
            canonical_bytes(
                {
                    "invocation_id": invocation_id,
                    "pid": 800 + ordinal,
                    "process_group_id": 800 + ordinal,
                    "boot_id": "boot",
                    "process_start_time": f"start-{ordinal}",
                }
            )
        )
    monkeypatch.setattr(leases, "require_echo", lambda lease: lease.pid)

    def recover(lease: ProviderProcessLeaseV1) -> None:
        if lease.invocation_id == invocation_ids[0]:
            raise ProviderLocalRuntimeRefused(
                "provider_process_group_survived_recovery",
                "blocked by probe",
            )

    monkeypatch.setattr(leases, "_kill_and_verify", recover)

    result = leases.recover_all()

    assert result.recovered == (invocation_ids[1],)
    assert tuple(item.invocation_id for item in result.could_not_clean) == (invocation_ids[0],)
    first_record, _ = leases.paths(invocation_ids[0])
    second_record, _ = leases.paths(invocation_ids[1])
    assert first_record.exists()
    assert not second_record.exists()


def test_malformed_recovery_record_is_removed_without_inventing_an_invocation_id(
    _lease_store: Callable[[Path], ProviderProcessLeaseStore],
    tmp_path: Path,
) -> None:
    leases = _lease_store(tmp_path / "malformed-recovery-leases")
    record_path = leases.root / "not-an-invocation.json"
    record_path.write_text("{}", encoding="utf-8")

    result = leases.recover_all()

    assert result.recovered == ()
    assert len(result.removed) == 1
    assert result.removed[0].invocation_id is None
    assert result.removed[0].reason == "malformed"
    assert not record_path.exists()


def test_control_namespace_is_private_and_stale_socket_is_retryable(
    _lease_store: Callable[[Path], ProviderProcessLeaseStore], tmp_path: Path
) -> None:
    leases = _lease_store(tmp_path / "private-leases")
    invocation_id = unique_invocation_id()
    _record_path, control_path = leases.paths(invocation_id)
    stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stale.bind(str(control_path))
    stale.close()
    assert control_path.exists()

    outcome = _run_child(
        _fake_interpreter(tmp_path / "retry-python"),
        entrypoint="demo.runtime:Provider",
        context=b'{"run_id":"RUN-retry","input":{"value":"ok"}}',
        budgets=ProviderRuntimeBudgets(wall_clock_seconds=2, output_bytes=65_536),
        secret_fd=None,
        invocation_id=invocation_id,
        process_leases=leases,
    )
    assert json.loads(outcome.stdout)["output"] == {"echo": "ok"}


def test_control_namespaces_are_state_local_and_finalize_without_orphans(
    request: pytest.FixtureRequest,
    tmp_path: Path,
) -> None:
    # The oracle is in-place locality, so the sample socket path has to stay inside
    # the 103-byte AF_UNIX budget or the store takes the ruled per-user fallback and
    # the assertion tests fallback instead of locality. Use a short system temporary
    # root; the budget in provider_process_leases is unchanged.
    short_root = short_temporary_directory(".b2-")
    request.addfinalizer(lambda: shutil.rmtree(short_root, ignore_errors=True))
    roots = tuple(tmp_path / f"leases-{index}" for index in range(5))
    stores = [
        ProviderProcessLeaseStore(root, control_root=short_root / f"c{index}")
        for index, root in enumerate(roots)
    ]
    assert all(
        len(os.fsencode(store.control_root / ("0" * 16 + ".sock"))) <= 103 for store in stores
    )
    controls = tuple(store.control_root for store in stores)
    assert all(path.is_relative_to(short_root) for path in controls)
    assert all(path.is_dir() for path in controls)
    del stores
    gc.collect()
    assert all(not path.exists() for path in controls)


@pytest.mark.parametrize(
    ("system", "variable"),
    (("Linux", "XDG_RUNTIME_DIR"), ("Darwin", "TMPDIR")),
)
def test_overlong_control_socket_path_falls_back_to_the_private_runtime_namespace(
    request: pytest.FixtureRequest,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    system: str,
    variable: str,
) -> None:
    """Succeeds the retracted P2-B2 refusal oracle (U8, manager 2026-09-02).

    The retracted law said an overlong control path refuses and names the
    shorter-root repair. U8 replaced it: the store falls back to a verified
    per-user private runtime namespace and refuses typed only when neither
    namespace fits. This oracle asserts the replacement law, and its name says
    so rather than keeping the retracted one.
    """

    runtime_root = Path(tempfile.mkdtemp(prefix=".u8-runtime-"))
    request.addfinalizer(lambda: shutil.rmtree(runtime_root, ignore_errors=True))
    runtime_root.chmod(0o755)
    monkeypatch.setattr(process_lease_module.platform, "system", lambda: system)
    monkeypatch.setenv(variable, str(runtime_root))
    root = tmp_path / ("long-state-root-" + "x" * 110)
    real_fsencode = os.fsencode
    monkeypatch.setattr(
        process_lease_module.os,
        "fsencode",
        lambda value: (
            b"f" * 80 if str(value).startswith(str(runtime_root)) else real_fsencode(value)
        ),
    )
    leases = ProviderProcessLeaseStore(root, control_root=root / "c")
    expected_key = hashlib.sha256(str(root.resolve()).encode()).hexdigest()[:12]
    assert leases.control_root == runtime_root / "cruxible" / expected_key / "c"
    assert stat.S_IMODE(runtime_root.stat().st_mode) == 0o700
    first = leases.paths(_digest("long-control-path"))
    second = leases.paths(_digest("another-control-path"))
    assert first[1].parent == second[1].parent == leases.control_root
    assert len(os.fsencode(first[1])) <= 103
    # The measurement above runs against a temporary fixture runtime root, so it is
    # taken with a fixed-width stand-in. This one is unpatched and real: the
    # namespace the fallback constructs fits the AF_UNIX budget under the
    # canonical per-user runtime directory the law names.
    canonical = Path("/run/user/1000") / first[1].relative_to(runtime_root)
    assert len(real_fsencode(canonical)) <= 103


def test_overlong_control_fallback_refuses_symlinked_namespace_component(
    request: pytest.FixtureRequest,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime_root = Path(tempfile.mkdtemp(prefix=".u8-runtime-"))
    request.addfinalizer(lambda: shutil.rmtree(runtime_root, ignore_errors=True))
    target = runtime_root / "target"
    target.mkdir()
    (runtime_root / "cruxible").symlink_to(target, target_is_directory=True)
    monkeypatch.setattr(process_lease_module.platform, "system", lambda: "Linux")
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime_root))
    root = tmp_path / ("long-state-root-" + "x" * 110)
    real_fsencode = os.fsencode
    monkeypatch.setattr(
        process_lease_module.os,
        "fsencode",
        lambda value: (
            b"f" * 80 if str(value).startswith(str(runtime_root)) else real_fsencode(value)
        ),
    )

    with pytest.raises(ProviderLocalRuntimeRefused) as caught:
        ProviderProcessLeaseStore(root, control_root=root / "c")

    assert caught.value.code == "provider_process_lease_invalid"


@pytest.mark.parametrize("planted_kind", ["file", "symlink"])
def test_process_lease_root_refuses_non_directory_or_symlink(
    tmp_path: Path, planted_kind: str
) -> None:
    root = tmp_path / "planted"
    if planted_kind == "file":
        root.write_text("not a directory", encoding="utf-8")
    else:
        target = tmp_path / "target"
        target.mkdir()
        root.symlink_to(target, target_is_directory=True)
    with pytest.raises(ProviderLocalRuntimeRefused) as caught:
        ProviderProcessLeaseStore(root, control_root=tmp_path / "c")
    assert caught.value.code == "provider_process_lease_invalid"


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (("billing", "api_key", "v1"), ("billing", "api", "key_v1")),
        (("prod_billing", "api", "v1"), ("prod", "billing_api", "v1")),
    ],
)
def test_environment_secret_keys_are_injective_across_separator_collisions(
    first: tuple[str, str, str], second: tuple[str, str, str]
) -> None:
    references = tuple(
        ProviderSecretReference(
            realm=realm,
            name=name,
            epoch=epoch,
            resolver_kind="environment",
        )
        for realm, name, epoch in (first, second)
    )
    keys = tuple(provider_environment_secret_key(reference) for reference in references)
    assert keys[0] != keys[1]
    resolver = EnvironmentProviderSecretResolver({keys[0]: "first", keys[1]: "second"})
    assert resolver.resolve(references[0]) == "first"
    assert resolver.resolve(references[1]) == "second"


@pytest.mark.parametrize(
    "code",
    [
        "unaccepted_provider",
        "acceptance_divergence",
        "ambiguous_implementation",
        "no_compatible_artifact",
        "artifact_hash_mismatch",
        "unsupported_backend",
        "lock_bytes_mismatch",
        "cache_integrity",
        "environment_divergence",
        "provider_runtime_not_in_materialization",
        "undeclared_interface",
    ],
)
def test_invoker_rebinds_before_spawn_and_surfaces_every_bind_refusal(
    _lease_store: Callable[[Path], ProviderProcessLeaseStore], tmp_path: Path, code: str
) -> None:
    op = provider_v2().operations[0]
    binding = VerifiedProviderBinding(
        provider_artifact_digest=_digest("provider"),
        operation=op.name,
        operation_signature_digest=operation_signature_digest(op.signature()),
        implementation_digest=_digest("implementation"),
        deployment_digest=_digest("deployment"),
        materialization_digest=_digest("materialization"),
        environment_manifest_digest=_digest("environment"),
        entrypoint="demo.runtime:Provider",
    )
    deployment = LocalProviderDeploymentV1(
        deployment_digest=binding.deployment_digest,
        distribution_path=tmp_path / "distribution",
        lock_path=tmp_path / "lock",
        environment_path=tmp_path / "environment",
        environment_manifest_path=tmp_path / "environment" / "seal.json",
        environment_pin_key="pin",
        interpreter_path=tmp_path / "environment" / "python",
        provider_runtime_version="1.0.0",
    )

    class _RefusingDriver(LocalProviderExecutionDriver):
        def bind(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            raise ProviderLocalRuntimeRefused(code, "probe")

        def invoke(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            raise AssertionError("spawn reached after bind refusal")

    invoker = ProviderLocalRuntimeInvoker(
        deployments_by_digest={binding.deployment_digest: deployment},
        accepted_providers_by_digest={binding.provider_artifact_digest: object()},  # type: ignore[dict-item]
        secret_resolvers=ProviderSecretResolverRegistry(()),
        process_leases=_lease_store(tmp_path / "bind-leases"),
        driver=_RefusingDriver(),
    )
    occurrence = SimpleNamespace(
        local_execution=binding,
        provider_artifact_digest=binding.provider_artifact_digest,
        operation=op,
        operation_signature_digest=binding.operation_signature_digest,
        implementation_digest=binding.implementation_digest,
        secret_plan=ProviderSecretResolutionPlan(),
    )
    context = ProviderRuntimeRunContext(
        protocol_version="2.0",
        run_id="RUN-bind",
        operation=binding.operation,
        operation_signature_digest=binding.operation_signature_digest,
        build_digest=binding.provider_artifact_digest,
        implementation_digest=binding.implementation_digest,
        entrypoint=binding.entrypoint,
        input={},
        budgets=ProviderRuntimeBudgets(wall_clock_seconds=1, output_bytes=1024),
    )

    with pytest.raises(ProviderLocalRuntimeRefused) as caught:
        invoker.invoke_provider(
            occurrence=occurrence,  # type: ignore[arg-type]
            context=context,
            invocation_id=_digest("bind-invocation"),
            bound=BoundLocalProviderV1(binding=binding, interpreter_path=tmp_path / "unused"),
            deadline=ProviderSpawnDeadline(
                deadline_ns=time.monotonic_ns() + 60_000_000_000, monotonic_ns=time.monotonic_ns
            ),
        )
    assert caught.value.code == code


def test_output_cap_refuses_before_buffering_more_than_one_extra_byte(
    _lease_store: Callable[[Path], ProviderProcessLeaseStore], tmp_path: Path
) -> None:
    interpreter = tmp_path / "flooding-python"
    interpreter.write_text(
        """#!/usr/bin/env python3
import os, socket, sys, threading, time
invocation_id, control_path = sys.argv[2:4]
server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
server.bind(control_path)
server.listen(2)
def echo():
    while True:
        try:
            connection, _ = server.accept()
        except OSError:
            return
        with connection:
            data = connection.recv(4096).decode()
            connection.sendall(invocation_id.encode() if data == invocation_id else b"")
threading.Thread(target=echo, daemon=True).start()
sys.stdout.buffer.write(b"x" * 65536)
sys.stdout.buffer.flush()
time.sleep(5)
""",
        encoding="utf-8",
    )
    interpreter.chmod(0o755)
    leases = _lease_store(tmp_path / "cap-leases")
    with pytest.raises(ProviderLocalRuntimeRefused) as caught:
        _run_child(
            interpreter,
            entrypoint="demo.runtime:Provider",
            context=b"{}",
            budgets=ProviderRuntimeBudgets(wall_clock_seconds=5, output_bytes=4096),
            secret_fd=None,
            invocation_id=unique_invocation_id(),
            process_leases=leases,
        )
    assert caught.value.code == "budget_output_size"
    assert tuple(leases.root.glob("*.json")) == ()


@pytest.mark.parametrize("transform", [lambda value: value[::-1], base64.b64encode])
def test_secret_scan_refuses_cheap_encoded_variants(transform) -> None:  # type: ignore[no-untyped-def]
    secret = "not-visible-material"
    with pytest.raises(ProviderLocalRuntimeRefused, match="secret_leak"):
        _assert_no_secret(
            transform(secret.encode("utf-8")),
            {"private/key": secret},
            where="provider stderr",
        )


def test_unknown_dynamic_endpoint_form_is_typed_before_spawn(
    _lease_store: Callable[[Path], ProviderProcessLeaseStore], tmp_path: Path
) -> None:
    interpreter = _fake_interpreter(tmp_path / "never-spawned")
    binding = BoundLocalProviderV1(
        binding=VerifiedProviderBinding(
            provider_artifact_digest=_digest("provider"),
            operation="demo.interface",
            operation_signature_digest=_digest("interface"),
            implementation_digest=_digest("implementation"),
            deployment_digest=_digest("deployment"),
            materialization_digest=_digest("materialization"),
            environment_manifest_digest=_digest("environment"),
            entrypoint="demo.runtime:Provider",
            declared_endpoints=("dynamic:future-form",),
        ),
        interpreter_path=interpreter,
    )
    context = ProviderRuntimeRunContext(
        protocol_version="2.0",
        run_id="RUN-dynamic",
        operation="demo.interface",
        operation_signature_digest=_digest("interface"),
        build_digest=_digest("provider"),
        implementation_digest=_digest("implementation"),
        entrypoint="demo.runtime:Provider",
        input={},
        budgets=ProviderRuntimeBudgets(wall_clock_seconds=1, output_bytes=1024),
    )
    with pytest.raises(ProviderLocalRuntimeRefused) as caught:
        LocalProviderExecutionDriver().invoke(
            binding,
            context,
            secret_plan=ProviderSecretResolutionPlan(),
            secret_resolvers=ProviderSecretResolverRegistry(()),
            invocation_id=_digest("dynamic"),
            process_leases=_lease_store(tmp_path / "dynamic-leases"),
        )
    assert caught.value.code == "undeclared_egress"


class _NeverResolved:
    resolver_kind = "environment"

    def resolve(self, reference: object) -> str:
        raise AssertionError("no secret is resolved for a run context the binding refuses")


@pytest.mark.parametrize(
    ("update", "code", "field"),
    [
        ({"operation": "demo.other"}, "acceptance_divergence", "operation"),
        (
            {"operation_signature_digest": _digest("other-signature")},
            "acceptance_divergence",
            "operation signature",
        ),
        ({"build_digest": _digest("other-build")}, "acceptance_divergence", "build"),
        ({"entrypoint": "demo.runtime:Other"}, "acceptance_divergence", "entrypoint"),
        (
            {"implementation_digest": _digest("other-implementation")},
            "acceptance_divergence",
            "implementation",
        ),
        ({"protocol_version": "1.0"}, "unsupported_protocol", None),
    ],
)
def test_the_driver_runs_only_the_exact_admitted_binding_before_secrets_or_spawn(
    _lease_store: Callable[[Path], ProviderProcessLeaseStore],
    tmp_path: Path,
    update: dict[str, object],
    code: str,
    field: str | None,
) -> None:
    interpreter = tmp_path / "never-spawned"
    binding = BoundLocalProviderV1(
        binding=VerifiedProviderBinding(
            provider_artifact_digest=_digest("provider"),
            operation="demo.interface",
            operation_signature_digest=_digest("interface"),
            implementation_digest=_digest("implementation"),
            deployment_digest=_digest("deployment"),
            materialization_digest=_digest("materialization"),
            environment_manifest_digest=_digest("environment"),
            entrypoint="demo.runtime:Provider",
        ),
        interpreter_path=interpreter,
    )
    context = ProviderRuntimeRunContext(
        protocol_version="2.0",
        run_id="RUN-exact",
        operation="demo.interface",
        operation_signature_digest=_digest("interface"),
        build_digest=_digest("provider"),
        implementation_digest=_digest("implementation"),
        entrypoint="demo.runtime:Provider",
        input={},
        budgets=ProviderRuntimeBudgets(wall_clock_seconds=1, output_bytes=1024),
    )
    with pytest.raises(ProviderLocalRuntimeRefused) as caught:
        LocalProviderExecutionDriver().invoke(
            binding,
            context.model_copy(update=update),
            secret_plan=_secret_plan(),
            secret_resolvers=ProviderSecretResolverRegistry((_NeverResolved(),)),
            invocation_id=_digest("exact"),
            process_leases=_lease_store(tmp_path / "exact-leases"),
        )
    assert caught.value.code == code
    if field is not None:
        assert caught.value.details == {"field": field}
    assert not interpreter.exists()
