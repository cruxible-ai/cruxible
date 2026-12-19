"""Route admitted hosted CAS operations to a pinned remote executor."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from cruxible_client.contracts._provider_shared import ProviderCasSourcePin, ProviderCasWheelPin
from cruxible_client.contracts.canonical import canonical_digest
from cruxible_client.contracts.isolated_execution import (
    ExecutionAttempt,
    ExecutionBinding,
    ExecutionPlanRequest,
    ExecutionRequest,
    IsolatedResourceProfile,
)
from cruxible_client.contracts.projection import AcceptedCoordinate
from cruxible_client.contracts.provider_execution import (
    ProviderExternalOccurrencePlan,
    VerifiedProviderBinding,
)
from cruxible_client.contracts.provider_operations import operation_signature_digest
from cruxible_client.contracts.provider_registration import DeclaredOperation
from cruxible_client.contracts.providers import AcceptedProvider, NamedProviderBuild
from cruxible_core.providers.cas_code import hosted_cas_input_reader, hosted_cas_inputs
from cruxible_core.providers.guest_output import guest_envelope
from cruxible_core.providers.provider_local_runtime import (
    ProviderDriverOutcomeV1,
    ProviderLocalRuntimeInvoker,
    ProviderSpawnDeadline,
    require_exact_binding,
)
from cruxible_core.providers.provider_process_leases import ProviderLocalRuntimeRefused
from cruxible_core.providers.provider_runtime_contract import ProviderRuntimeRunContext
from cruxible_core.providers.remote_fence import RemoteFence, remote_key
from cruxible_core.runtime.execution_policy import (
    _isolated_cas_input_scope,
    check_resources,
    hosted_build_class,
    selected_executor,
)
from cruxible_core.storage.cas import ContentAddressedBodyStore
from cruxible_core.storage.preview_fence import is_previewing

DEFAULT_PROFILE = IsolatedResourceProfile(
    vcpus=1,
    memory_mb=512,
    disk_mb=1024,
    timeout_seconds=30,
    max_output_bytes=1048576,
    max_transfer_bytes=67108864,
)


def _digest(domain: str, value: object) -> str:
    return "sha256:" + canonical_digest(domain, {"value": value})


def prepare_remote(
    accepted: AcceptedProvider,
    operation: DeclaredOperation,
    implementation: str,
    profile: IsolatedResourceProfile,
    instance_id: str,
    bodies: ContentAddressedBodyStore,
) -> tuple[ExecutionBinding, VerifiedProviderBinding]:
    provider = accepted.provider
    if (
        not isinstance(provider, NamedProviderBuild)
        or hosted_build_class(provider, None) != "customer_cas_isolated"
        or operation not in provider.operations
        or not any(
            r.implementation_digest == implementation and r.entrypoint == operation.entrypoint
            for r in provider.implementations
        )
    ):
        raise ProviderLocalRuntimeRefused("acceptance_divergence", "Invalid isolated operation")
    artifact = provider.runtime_artifact
    dist = artifact.distribution
    assert isinstance(dist, (ProviderCasWheelPin, ProviderCasSourcePin))
    manifest = next(
        (m for m in artifact.manifest.implementations if m.entrypoint == operation.entrypoint), None
    )
    if manifest is None:
        raise ProviderLocalRuntimeRefused("manifest_divergence", "Missing isolated entrypoint")
    endpoints = tuple(sorted(set(manifest.declared_endpoints)))
    network: Literal["offline", "brokered_http"] = "brokered_http" if endpoints else "offline"
    executor, record = selected_executor()
    check_resources(record, dist.materialization_source, profile, network=network)
    inputs = hosted_cas_inputs(provider, bodies)

    plan = ExecutionPlanRequest(
        instance_id=instance_id,
        tenant_id=instance_id,
        artifact_kind=dist.materialization_source,
        provider_artifact_digest=accepted.artifact_digest,
        implementation_digest=implementation,
        operation_signature_digest=operation_signature_digest(operation.signature()),
        entrypoint=operation.entrypoint,
        distribution_digest=dist.sha256,
        distribution=dist,
        dependency_closure_digest=_digest("isolated-dependencies-v1", dist.model_dump(mode="json")),
        effective_policy_digest=_digest(
            "isolated-policy-v1",
            {"network": network, "endpoints": list(endpoints), "effect": operation.effect},
        ),
        resource_profile=profile,
        network=network,
        declared_endpoints=endpoints,
        cas_digests=tuple(item.digest for item in inputs),
    )
    try:
        with _isolated_cas_input_scope(hosted_cas_input_reader(bodies, inputs)):
            prepared = executor.prepare(plan)
        binding = ExecutionBinding.model_validate_json(prepared.model_dump_json())
        if (binding.plan, binding.backend_id, binding.executor_digest) != (
            plan,
            record.backend_id,
            record.implementation_digest,
        ):
            raise ValueError
    except Exception:
        raise ProviderLocalRuntimeRefused(
            "provider_unavailable", "Isolated preparation failed or changed the plan"
        ) from None
    verified = VerifiedProviderBinding(
        provider_artifact_digest=accepted.artifact_digest,
        operation=operation.name,
        operation_signature_digest=plan.operation_signature_digest,
        implementation_digest=implementation,
        deployment_digest=binding.commitment(),
        materialization_digest=binding.materialization_digest,
        environment_manifest_digest=plan.commitment(),
        entrypoint=operation.entrypoint,
        declared_endpoints=endpoints,
        fence_scope="remote",
    )
    return binding, verified


class IsolatedDispatch:
    """The built-in dispatcher runs first. Only a remote binding reaches this branch."""

    def __init__(
        self,
        local: ProviderLocalRuntimeInvoker,
        providers: Mapping[str, AcceptedProvider],
        instance: Any,
        state_root: Path,
        profile: IsolatedResourceProfile,
    ) -> None:
        self.local = local
        self.providers = providers
        self.instance = instance
        self.fence = RemoteFence(state_root)
        self.profile = profile

    def bind_provider(self, *, occurrence: ProviderExternalOccurrencePlan) -> Any:
        if occurrence.local_execution.fence_scope != "remote":
            return self.local.bind_provider(occurrence=occurrence)
        accepted = self.providers.get(occurrence.provider_artifact_digest)
        if accepted is None:
            raise ProviderLocalRuntimeRefused("unaccepted_provider", "Remote build unavailable")
        if is_previewing() and (
            occurrence.secret_plan.references
            or occurrence.effect_class != "pure"
            or occurrence.local_execution.declared_endpoints
        ):
            raise ProviderLocalRuntimeRefused(
                "unsupported_backend", "Replay requires pure offline computation without secrets"
            )
        binding, verified = prepare_remote(
            accepted,
            occurrence.operation,
            occurrence.implementation_digest,
            self.profile,
            self.instance.descriptor.instance_id,
            self.instance.body_store(),
        )
        if verified != occurrence.local_execution:
            raise ProviderLocalRuntimeRefused(
                "acceptance_divergence", "Remote binding changed after admission"
            )
        return binding

    def invoke_provider(
        self,
        *,
        occurrence: ProviderExternalOccurrencePlan,
        context: ProviderRuntimeRunContext,
        invocation_id: str,
        bound: Any,
        deadline: ProviderSpawnDeadline,
    ) -> ProviderDriverOutcomeV1:
        if occurrence.local_execution.fence_scope != "remote":
            return self.local.invoke_provider(
                occurrence=occurrence,
                context=context,
                invocation_id=invocation_id,
                bound=bound,
                deadline=deadline,
            )
        require_exact_binding(context, occurrence.local_execution)
        executor, record = selected_executor()
        if (
            not isinstance(bound, ExecutionBinding)
            or bound.commitment() != occurrence.local_execution.deployment_digest
            or (bound.backend_id, bound.executor_digest)
            != (record.backend_id, record.implementation_digest)
            or context.secret_channel is not None
        ):
            raise ProviderLocalRuntimeRefused("acceptance_divergence", "Unpinned remote invocation")
        check_resources(record, bound.plan.artifact_kind, self.profile, network=bound.plan.network)
        provider = self.providers[occurrence.provider_artifact_digest].provider
        assert isinstance(provider, NamedProviderBuild)
        bodies = self.instance.body_store()
        inputs = hosted_cas_inputs(provider, bodies)
        coords = context.coordinates
        instance_id = self.instance.descriptor.instance_id
        purpose: Literal["run", "replay"] = "replay" if is_previewing() else "run"
        attempt_key = remote_key(
            instance_id, invocation_id, uuid4().hex if purpose == "replay" else None
        )
        attempt = ExecutionAttempt(
            instance_id=instance_id,
            tenant_id=instance_id,
            backend_id=record.backend_id,
            executor_digest=record.implementation_digest,
            invocation_id=invocation_id,
            attempt_id=_digest("remote-attempt-id-v1", attempt_key),
            binding_digest=bound.commitment(),
            idempotency_key=attempt_key,
        )
        plan = occurrence.secret_plan
        versions = {
            ref.ref: _digest("isolated-secret-version-v1", ref.model_dump(mode="json"))
            for ref in plan.references
        }
        if set(versions) != set(plan.slot_bindings.values()) or (purpose == "replay" and versions):
            raise ProviderLocalRuntimeRefused(
                "secret_reference_invalid", "Expected committed logical slots"
            )
        output_limit = min(context.budgets.output_bytes, self.profile.max_output_bytes)
        window = min(
            deadline.require_remaining(),
            context.budgets.wall_clock_seconds,
            float(self.profile.timeout_seconds),
        )
        remaining_microseconds = int(window * 1_000_000)
        if remaining_microseconds <= 0:
            raise ProviderLocalRuntimeRefused(
                "budget_wall_clock", "No wall-clock budget remains for isolated execution"
            )
        budgets = context.budgets.model_copy(
            update={"output_bytes": output_limit, "wall_clock_seconds": window}
        )
        try:
            request = ExecutionRequest(
                attempt=attempt,
                binding=bound,
                run_id=context.run_id,
                admission_digest=coords["admission_digest"],
                accepted_coordinate=AcceptedCoordinate.model_validate(
                    coords["accepted_coordinate"]
                ),
                occurrence_path=occurrence.occurrence_path,
                call_ordinal=coords["call_ordinal"],
                purpose=purpose,
                effect_class=occurrence.effect_class,
                authorization_ref=coords["authorization_ref"],
                inputs=inputs,
                context_bytes=context.model_copy(
                    update={
                        "budgets": budgets,
                        "coordinates": {
                            k: v
                            for k, v in coords.items()
                            if k not in ("authorization_ref", "admission_digest", "call_ordinal")
                        },
                    }
                ).to_json(),
                secret_slots=tuple(
                    (slot, versions[ref]) for slot, ref in sorted(plan.slot_bindings.items())
                ),
                remaining_microseconds=remaining_microseconds,
            )
        except (KeyError, ValueError):
            raise ProviderLocalRuntimeRefused(
                "unsupported_backend", "Invalid isolated request or transfer budget"
            ) from None
        with _isolated_cas_input_scope(hosted_cas_input_reader(bodies, request.inputs)):
            result = self.fence.execute(executor, request)
        observation = result.egress
        endpoints = bound.plan.declared_endpoints
        declared = tuple(item for item in endpoints if not item.startswith("dynamic:"))
        dynamic = tuple(item for item in endpoints if item.startswith("dynamic:"))
        if (
            observation.observer_grade not in record.capabilities.evidence_grades
            or (
                observation.observer_grade == "conformance"
                and observation.observer_backend != record.backend_id
            )
            or observation.declared_endpoints != declared
            or observation.dynamic_endpoint_forms != dynamic
            or not set(observation.observed_endpoints).issubset(declared)
        ):
            raise ProviderLocalRuntimeRefused("undeclared_egress", "Unverified isolated egress")
        if len(result.stderr) > min(65536, record.capabilities.max_stderr_bytes):
            raise ProviderLocalRuntimeRefused(
                "budget_output_size", "Remote output exceeded its bound"
            )
        if result.failure_code:
            raise ProviderLocalRuntimeRefused(result.failure_code, "Isolated execution failed")
        envelope = guest_envelope(
            result,
            run_id=context.run_id,
            limit=output_limit,
            stderr_limit=record.capabilities.max_stderr_bytes,
        )
        return ProviderDriverOutcomeV1(
            envelope=envelope,
            stderr="",
            duration_seconds=(result.finished_at_us - result.started_at_us) / 1000000,
            egress=observation,
            verified_binding=occurrence.local_execution,
        )
