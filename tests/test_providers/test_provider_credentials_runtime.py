"""Slice 4 runtime secret custody, admission planning, and slot-keyed delivery tests."""

from __future__ import annotations

import hashlib
import shutil
import stat
import sys
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from cruxible_client.contracts.provider_execution import (
    ProviderSecretBindingIdentity,
    ProviderSecretReference,
    ProviderSecretResolutionPlan,
    provider_secret_binding_identity_digest,
)
from cruxible_client.contracts.provider_operations import LineSecretRef
from cruxible_core.providers.provider_local_runtime import (
    BoundLocalProviderV1,
    EnvironmentProviderSecretResolver,
    FileProviderSecretStore,
    LocalProviderExecutionDriver,
    ProviderSecretResolverRegistry,
    provider_environment_secret_key,
)
from cruxible_core.providers.provider_process_leases import (
    ProviderLocalRuntimeRefused,
    ProviderProcessLeaseStore,
)
from cruxible_core.providers.provider_runtime_contract import (
    ProviderRuntimeBudgets,
    ProviderRuntimeRunContext,
)
from cruxible_core.service.procedures.procedure_runs import (
    LineRunRequest,
    ProcedureRunRequest,
    service_run_playbill_line,
    service_run_playbill_procedure,
)
from tests.support.operation_world import (
    LINE,
    NOW,
    PROCEDURE,
    Invoker,
    Operator,
    actor,
    author_line,
    author_procedure,
    operation,
    operation_build,
    slotted_spec,
    world,
)
from tests.support.short_temporary_root import short_temporary_directory

pytestmark = pytest.mark.executor_only


class _Clock:
    def __init__(self, at: Any) -> None:
        self.at = at

    def now(self) -> Any:
        return self.at

    def monotonic_ns(self) -> int:
        import time

        return time.monotonic_ns()


def test_file_secret_store_lifecycle_permissions_and_epoch_rotation(tmp_path: Path) -> None:
    store = FileProviderSecretStore(tmp_path / "provider-secrets")
    assert stat.S_IMODE(store.root.stat().st_mode) == 0o700

    assert store.active_epoch("legal", "courtlistener") is None
    assert store.next_epoch("legal", "courtlistener") == "1"

    ref1 = ProviderSecretReference(
        realm="legal", name="courtlistener", epoch="1", resolver_kind="file"
    )
    store.put(ref1, "tok-secret-v1")
    assert store.exists(ref1)
    assert store.active_epoch("legal", "courtlistener") == "1"
    assert store.resolve(ref1) == "tok-secret-v1"
    secret_file = store.root / "legal" / "courtlistener" / "1"
    assert stat.S_IMODE(secret_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(secret_file.parent.stat().st_mode) == 0o700

    # Numeric epoch rotation: 2 -> 10 -> next_epoch is 11 (numeric order, not lexicographic).
    assert store.next_epoch("legal", "courtlistener") == "2"
    ref2 = ProviderSecretReference(
        realm="legal", name="courtlistener", epoch="2", resolver_kind="file"
    )
    store.put(ref2, "tok-secret-v2")
    assert store.active_epoch("legal", "courtlistener") == "2"

    ref10 = ProviderSecretReference(
        realm="legal", name="courtlistener", epoch="10", resolver_kind="file"
    )
    store.put(ref10, "tok-secret-v10")
    assert store.active_epoch("legal", "courtlistener") == "10"
    assert store.next_epoch("legal", "courtlistener") == "11"

    # List returns metadata only, with exact active marker.
    rows = store.list()
    assert [(r.ref, r.epoch, r.active) for r in rows] == [
        ("legal/courtlistener", "1", False),
        ("legal/courtlistener", "2", False),
        ("legal/courtlistener", "10", True),
    ]
    assert store.list(realm="other") == ()

    # Deleting active epoch promotes next highest remaining epoch ("2", NOT "1").
    removed = store.delete("legal", "courtlistener", epoch="10")
    assert removed == ("10",)
    assert store.active_epoch("legal", "courtlistener") == "2"

    # Deleting all epochs clears pointer and prunes empty directories.
    removed_all = store.delete("legal", "courtlistener")
    assert set(removed_all) == {"1", "2"}
    assert store.active_epoch("legal", "courtlistener") is None
    assert not (store.root / "legal").exists()

    # Path traversal in delete refuses.
    with pytest.raises(ValueError, match="plain nonempty names"):
        store.delete("legal", "courtlistener", epoch="../escape")


def test_resolver_registry_precedence_shared_ref_and_conflicts(tmp_path: Path) -> None:
    store = FileProviderSecretStore(tmp_path / "secrets")
    env_ref_1 = ProviderSecretReference(
        realm="legal", name="cl", epoch="1", resolver_kind="environment"
    )
    env_ref_10 = ProviderSecretReference(
        realm="legal", name="cl", epoch="10", resolver_kind="environment"
    )
    env_only = ProviderSecretReference(
        realm="legal", name="env-only", epoch="3", resolver_kind="environment"
    )
    env = EnvironmentProviderSecretResolver(
        {
            provider_environment_secret_key(env_ref_1): "env-v1",
            provider_environment_secret_key(env_ref_10): "env-v10",
            provider_environment_secret_key(env_only): "env-only-secret",
        }
    )
    store.put(
        ProviderSecretReference(realm="legal", name="cl", epoch="2", resolver_kind="file"),
        "file-v2",
    )
    registry = ProviderSecretResolverRegistry((env, store))

    # Default precedence prefers file over environment, falls back to environment.
    plan = registry.build_plan(
        {
            "primary_token": LineSecretRef(realm="legal", name="cl"),
            "backup_token": LineSecretRef(realm="legal", name="cl"),
            "fallback_key": LineSecretRef(realm="legal", name="env-only"),
        }
    )
    # Shared custody ref deduplicates to one ProviderSecretReference + one digest.
    assert [(r.ref, r.epoch, r.resolver_kind) for r in plan.references] == [
        ("legal/cl", "2", "file"),
        ("legal/env-only", "3", "environment"),
    ]
    assert len(plan.binding_identity_digests) == 2
    assert plan.slot_bindings == {
        "backup_token": "legal/cl",
        "fallback_key": "legal/env-only",
        "primary_token": "legal/cl",
    }

    # Explicit environment override selects numeric max env epoch "10" (not "1").
    env_plan = registry.build_plan(
        {"api_token": LineSecretRef(realm="legal", name="cl", resolver_kind="environment")}
    )
    assert env_plan.references[0].resolver_kind == "environment"
    assert env_plan.references[0].epoch == "10"

    # Conflicting resolver_kind pins for the same custody ref refuse.
    with pytest.raises(ProviderLocalRuntimeRefused) as conflict:
        registry.build_plan(
            {
                "a": LineSecretRef(realm="legal", name="cl", resolver_kind="file"),
                "b": LineSecretRef(realm="legal", name="cl", resolver_kind="environment"),
            }
        )
    assert conflict.value.code == "secret_reference_invalid"

    # Missing secret refuses with secret_epoch_unavailable.
    with pytest.raises(ProviderLocalRuntimeRefused) as missing:
        registry.build_plan({"api_token": LineSecretRef(realm="legal", name="missing")})
    assert missing.value.code == "secret_epoch_unavailable"


def test_local_driver_delivers_slot_keyed_secrets_to_child_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Build a tiny provider module on PYTHONPATH that hashes its received secrets.
    pkg_dir = tmp_path / "pkg"
    pkg_dir.mkdir()
    (pkg_dir / "slot_probe.py").write_text(
        """
import hashlib
from cruxible_provider_runtime import (
    ProviderResult,
    ProviderRunContext,
)

class ProbeProvider:
    operations = ("probe.check",)

    def __call__(self, context: ProviderRunContext) -> ProviderResult:
        if context.input.get("leak"):
            return ProviderResult.ok({"leaked": context.secrets["api_token"]})
        digests = {
            key: hashlib.sha256(val.encode("utf-8")).hexdigest()
            for key, val in sorted(context.secrets.items())
        }
        return ProviderResult.ok({"keys": sorted(context.secrets), "digests": digests})
""".lstrip(),
        encoding="utf-8",
    )
    # Use a short wrapper script as interpreter_path that sets PYTHONPATH so the clean
    # child environment finds our temporary probe module.
    wrapper = tmp_path / "py_wrapper.sh"
    wrapper.write_text(
        f'#!/bin/sh\nPYTHONPATH={str(pkg_dir)!r} exec {sys.executable!r} "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)

    store = FileProviderSecretStore(tmp_path / "secrets")
    secret_value = "super-secret-courtlistener-token-987654"
    store.put(
        ProviderSecretReference(realm="legal", name="cl-prod", epoch="4", resolver_kind="file"),
        secret_value,
    )
    registry = ProviderSecretResolverRegistry((store,))
    plan = registry.build_plan(
        {
            "api_token": LineSecretRef(realm="legal", name="cl-prod"),
            "secondary_token": LineSecretRef(realm="legal", name="cl-prod"),
        }
    )

    from cruxible_client.contracts.provider_execution import VerifiedProviderBinding

    verified = VerifiedProviderBinding(
        provider_artifact_digest="sha256:" + "1" * 64,
        operation="probe.check",
        operation_signature_digest="sha256:" + "2" * 64,
        implementation_digest="sha256:" + "3" * 64,
        deployment_digest="sha256:" + "4" * 64,
        materialization_digest="sha256:" + "5" * 64,
        environment_manifest_digest="sha256:" + "6" * 64,
        entrypoint="slot_probe:ProbeProvider",
    )
    bound = BoundLocalProviderV1(binding=verified, interpreter_path=wrapper)
    control = short_temporary_directory("provider-control-")
    try:
        leases = ProviderProcessLeaseStore(tmp_path / "leases", control_root=control)
        driver = LocalProviderExecutionDriver()
        context = ProviderRuntimeRunContext(
            protocol_version="2.0",
            run_id="run-slot-secret-1",
            operation="probe.check",
            operation_signature_digest=verified.operation_signature_digest,
            build_digest=verified.provider_artifact_digest,
            implementation_digest=verified.implementation_digest,
            entrypoint=verified.entrypoint,
            input={"leak": False},
            coordinates={"accepted_generation": 1},
            budgets=ProviderRuntimeBudgets(wall_clock_seconds=10.0, output_bytes=65536),
        )

        outcome = driver.invoke(
            bound,
            context,
            secret_plan=plan,
            secret_resolvers=registry,
            invocation_id="inv-slot-secret-1",
            process_leases=leases,
        )
        assert outcome.envelope.status == "ok", outcome.envelope
        expected_digest = hashlib.sha256(secret_value.encode("utf-8")).hexdigest()
        assert outcome.envelope.output == {
            "keys": ["api_token", "secondary_token"],
            "digests": {"api_token": expected_digest, "secondary_token": expected_digest},
        }
        # Custody path "legal/cl-prod" is NEVER passed as a key to the provider!
        assert "legal/cl-prod" not in str(outcome.envelope.output)
        assert secret_value not in str(outcome.envelope.output)

        # Child attempting to echo the secret is redacted by the child harness (never leaks!).
        leak_outcome = driver.invoke(
            bound,
            context.model_copy(update={"run_id": "run-slot-secret-2", "input": {"leak": True}}),
            secret_plan=plan,
            secret_resolvers=registry,
            invocation_id="inv-slot-secret-2",
            process_leases=leases,
        )
        assert secret_value not in str(leak_outcome.envelope.model_dump(mode="json"))
        assert leak_outcome.envelope.output == {"leaked": "[redacted]"}
    finally:
        shutil.rmtree(control, ignore_errors=True)


def test_line_and_direct_run_admission_resolve_and_rotate_secrets(tmp_path: Path) -> None:
    secret_op = operation(
        "compute",
        effect="external_read",
        secrets=({"name": "api_token", "description": "API token.", "required": True},),
    )
    build = operation_build(operations=(secret_op,))
    instance = world(tmp_path, build)
    author_procedure(instance, slotted_spec(effect="external_read"))
    author_line(instance, secrets={"compute": {"api_token": "legal/courtlistener"}})

    store = FileProviderSecretStore(tmp_path / "custody")
    registry = ProviderSecretResolverRegistry((store,))

    # 1. Missing secret refuses cleanly at admission with typed secret_epoch_unavailable.
    missing_state = service_run_playbill_line(
        instance,
        path_identity_digest=LINE,
        request=LineRunRequest(line=LINE),
        actor_context=actor(),
        caller_rung=2,
        daemon_clock=_Clock(NOW),
        provider_runtime_operator=Operator(Invoker(), secret_resolvers=registry),  # type: ignore[arg-type]
    )
    assert missing_state.status == "operational_failed"
    assert missing_state.terminal is not None
    assert missing_state.terminal.code == "secret_epoch_unavailable"
    assert missing_state.terminal.repair is not None

    # 2. Store epoch 1 -> Line run succeeds and records binding_identity_digest.
    store.put(
        ProviderSecretReference(
            realm="legal", name="courtlistener", epoch="1", resolver_kind="file"
        ),
        "cl-token-epoch-1",
    )
    expected_digest = provider_secret_binding_identity_digest(
        ProviderSecretBindingIdentity(realm="legal", name="courtlistener")
    )
    seen_plans: list[ProviderSecretResolutionPlan] = []

    class _CapturingInvoker(Invoker):
        def invoke_provider(  # type: ignore[no-untyped-def]
            self, *, occurrence, context, invocation_id, bound, deadline
        ):
            seen_plans.append(occurrence.secret_plan)
            return super().invoke_provider(
                occurrence=occurrence,
                context=context,
                invocation_id=invocation_id,
                bound=bound,
                deadline=deadline,
            )

    run1 = service_run_playbill_line(
        instance,
        path_identity_digest=LINE,
        request=LineRunRequest(line=LINE),
        actor_context=actor(),
        caller_rung=2,
        daemon_clock=_Clock(NOW),
        provider_runtime_operator=Operator(_CapturingInvoker(), secret_resolvers=registry),  # type: ignore[arg-type]
    )
    assert run1.status == "succeeded", run1
    assert len(seen_plans) == 1
    assert seen_plans[0].references[0].epoch == "1"
    assert seen_plans[0].binding_identity_digests == (expected_digest,)
    assert seen_plans[0].slot_bindings == {"api_token": "legal/courtlistener"}
    assert "cl-token-epoch-1" not in run1.model_dump_json()

    # 3. Rotate to epoch 2 in custody without touching the Line -> next run picks up epoch 2!
    store.put(
        ProviderSecretReference(
            realm="legal", name="courtlistener", epoch="2", resolver_kind="file"
        ),
        "cl-token-epoch-2",
    )
    run2 = service_run_playbill_line(
        instance,
        path_identity_digest=LINE,
        request=LineRunRequest(line=LINE),
        actor_context=actor(),
        caller_rung=2,
        daemon_clock=_Clock(NOW + timedelta(seconds=1)),
        provider_runtime_operator=Operator(_CapturingInvoker(), secret_resolvers=registry),  # type: ignore[arg-type]
    )
    assert run2.status == "succeeded", run2
    assert len(seen_plans) == 2
    assert seen_plans[1].references[0].epoch == "2"

    # 4. Direct procedure run also resolves secret plan and records active epoch 2.
    direct = service_run_playbill_procedure(
        instance,
        name=PROCEDURE,
        request=ProcedureRunRequest.model_validate(
            {
                "input": {},
                "parameters": {"value": 41},
                "secrets": {"compute": {"api_token": "legal/courtlistener"}},
            }
        ),
        actor_context=actor(),
        caller_rung=2,
        daemon_clock=_Clock(NOW),
        provider_runtime_operator=Operator(_CapturingInvoker(), secret_resolvers=registry),  # type: ignore[arg-type]
    )
    assert direct.status == "succeeded", direct
    assert len(seen_plans) == 3
    assert seen_plans[2].references[0].epoch == "2"
    assert seen_plans[2].slot_bindings == {"api_token": "legal/courtlistener"}
