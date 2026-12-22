"""Typed host/executor protocol. Only the binding contributes to build identity."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Lock
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from cruxible_client.contracts._provider_shared import ProviderCasSourcePin, ProviderCasWheelPin
from cruxible_client.contracts.canonical import canonical_digest
from cruxible_client.contracts.projection import AcceptedCoordinate
from cruxible_client.contracts.provider_execution import ProviderEgressObservation

Digest = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
Name = Annotated[str, Field(min_length=1, max_length=256)]
Limit = Annotated[int, Field(gt=0, le=2**53 - 1)]
ArtifactKind = Literal["cas_python", "cas_wheel"]
ExecutionClass = Literal["core_builtin", "first_party_local", "customer_cas_isolated", "refused"]
AttemptState = Literal[
    "reserved",
    "creating",
    "running",
    "stopping",
    "terminated",
    "reconciled",
    "outcome_unknown",
    "recovery_required",
]


class _Contract(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        hide_input_in_errors=True,
        ser_json_bytes="base64",
        val_json_bytes="base64",
    )

    def commitment(self) -> str:
        data = self.model_dump(mode="json")
        return "sha256:" + canonical_digest(data.pop("tag"), data)


class IsolatedResourceProfile(_Contract):
    tag: Literal["isolated-resource-profile-v1"] = "isolated-resource-profile-v1"
    vcpus: Limit
    memory_mb: Limit
    disk_mb: Limit
    timeout_seconds: Limit
    max_output_bytes: Limit
    max_transfer_bytes: Limit
    accelerator_type: Name | None = None
    accelerator_count: Limit | None = None
    accelerator_memory_mb: Limit | None = None
    architecture: Name | None = None
    region: Name | None = None
    required_capabilities: tuple[Name, ...] = ()

    @model_validator(mode="after")
    def _canonical(self) -> Self:
        if self.required_capabilities != tuple(sorted(set(self.required_capabilities))):
            raise ValueError("required capabilities must be sorted and unique")
        if self.accelerator_type is None and (self.accelerator_count or self.accelerator_memory_mb):
            raise ValueError("accelerator bounds require an accelerator type")
        return self


class IsolatedExecutorCapabilities(_Contract):
    tag: Literal["isolated-executor-capabilities-v1"] = "isolated-executor-capabilities-v1"
    artifact_kinds: tuple[ArtifactKind, ...] = Field(min_length=1)
    supports_remote_fencing: bool
    supports_gpu: bool
    supports_offline_only: bool
    supports_brokered_http: bool
    max_resources: IsolatedResourceProfile
    evidence_grades: tuple[Literal["attribution", "conformance"], ...] = Field(min_length=1)
    max_envelope_bytes: Limit
    max_stderr_bytes: int = Field(default=0, ge=0)
    capabilities: tuple[Name, ...] = ()


class IsolatedExecutorRegistrationV2(_Contract):
    tag: Literal["isolated-executor-registration-v2"] = "isolated-executor-registration-v2"
    backend_id: str = Field(max_length=64, pattern=r"^[a-z0-9][a-z0-9._-]*$")
    implementation_digest: Digest
    protocol_min: Limit = 1
    protocol_max: Limit = 1
    capabilities: IsolatedExecutorCapabilities
    healthy: bool = True

    @model_validator(mode="after")
    def _range(self) -> Self:
        if self.protocol_min > self.protocol_max:
            raise ValueError("invalid protocol range")
        return self


class ExecutionInput(_Contract):
    tag: Literal["execution-input-v1"] = "execution-input-v1"
    digest: Digest
    byte_length: Limit


class ExecutionPlanRequest(_Contract):
    tag: Literal["execution-plan-request-v1"] = "execution-plan-request-v1"
    instance_id: Name
    tenant_id: Name
    distribution: ProviderCasSourcePin | ProviderCasWheelPin
    artifact_kind: ArtifactKind
    provider_artifact_digest: Digest
    implementation_digest: Digest
    operation_signature_digest: Digest
    entrypoint: Name
    distribution_digest: Digest
    dependency_closure_digest: Digest
    effective_policy_digest: Digest
    resource_profile: IsolatedResourceProfile
    network: Literal["offline", "brokered_http"]
    declared_endpoints: tuple[Name, ...] = ()
    cas_digests: tuple[Digest, ...] = Field(min_length=1, max_length=128)

    @model_validator(mode="after")
    def _pins(self) -> Self:
        if (self.artifact_kind, self.distribution_digest) != (
            self.distribution.materialization_source,
            self.distribution.sha256,
        ):
            raise ValueError("distribution differs from artifact pins")
        if self.distribution_digest not in self.cas_digests or self.cas_digests != tuple(
            sorted(set(self.cas_digests))
        ):
            raise ValueError("CAS closure must be sorted, unique and include the distribution")
        if (
            isinstance(self.distribution, ProviderCasWheelPin)
            and self.distribution.offline is not True
        ):
            raise ValueError("isolated wheel resolution must be offline")
        if self.network == "brokered_http" and not self.declared_endpoints:
            raise ValueError("brokered HTTP requires declared endpoints")
        if self.network == "offline" and self.declared_endpoints:
            raise ValueError("offline plan cannot request egress")
        return self


class ExecutionBinding(_Contract):
    tag: Literal["execution-binding-v1"] = "execution-binding-v1"
    execution_class: Literal["customer_cas_isolated"] = "customer_cas_isolated"
    fence_scope: Literal["remote"] = "remote"
    plan: ExecutionPlanRequest
    backend_id: Name
    executor_digest: Digest
    materialization_digest: Digest
    runtime_shim_digest: Digest
    interpreter_abi_digest: Digest
    image_digest: Digest
    resource_profile_digest: Digest

    @model_validator(mode="after")
    def _profile(self) -> Self:
        if self.resource_profile_digest != self.plan.resource_profile.commitment():
            raise ValueError("resource profile differs from the plan")
        return self


class ExecutionAttempt(_Contract):
    tag: Literal["execution-attempt-v1"] = "execution-attempt-v1"
    tenant_id: Name
    instance_id: Name
    backend_id: Name
    executor_digest: Digest
    invocation_id: Digest
    attempt_id: Digest
    binding_digest: Digest
    idempotency_key: Digest


class ExecutionRequest(_Contract):
    tag: Literal["execution-request-v1"] = "execution-request-v1"
    attempt: ExecutionAttempt
    binding: ExecutionBinding
    run_id: Name
    admission_digest: Digest
    accepted_coordinate: AcceptedCoordinate
    occurrence_path: Name
    call_ordinal: Limit
    purpose: Literal["run", "replay"]
    effect_class: Literal["pure", "external_read", "external_mutation"]
    authorization_ref: Digest
    inputs: tuple[ExecutionInput, ...] = Field(min_length=1, max_length=128)
    context_bytes: bytes = Field(max_length=16777216)
    secret_slots: tuple[tuple[Name, Digest], ...] = Field(default=(), max_length=128)
    remaining_microseconds: Limit

    @model_validator(mode="after")
    def _matches(self) -> Self:
        a, b = self.attempt, self.binding
        if (a.instance_id, a.tenant_id) != (b.plan.instance_id, b.plan.tenant_id):
            raise ValueError("attempt scope differs from prepared scope")
        if self.remaining_microseconds > b.plan.resource_profile.timeout_seconds * 1_000_000:
            raise ValueError("attempt exceeds timeout")
        slots = tuple(slot for slot, _ in self.secret_slots)
        if slots != tuple(sorted(set(slots))):
            raise ValueError("logical slots must be sorted and unique")
        if (a.binding_digest, a.backend_id, a.executor_digest) != (
            b.commitment(),
            b.backend_id,
            b.executor_digest,
        ):
            raise ValueError("attempt does not name the prepared binding")
        if self.purpose == "replay" and (
            self.effect_class != "pure" or self.secret_slots or b.plan.network != "offline"
        ):
            raise ValueError("replay requires pure offline computation without secrets")
        if (
            tuple(i.digest for i in self.inputs) != b.plan.cas_digests
            or sum(i.byte_length for i in self.inputs) + len(self.context_bytes)
            > b.plan.resource_profile.max_transfer_bytes
        ):
            raise ValueError("input closure exceeds or differs from admitted transfer")
        return self


class ExecutionStatus(_Contract):
    tag: Literal["execution-status-v1"] = "execution-status-v1"
    attempt: ExecutionAttempt
    state: AttemptState
    termination_evidence: Digest | None = None

    @model_validator(mode="after")
    def _terminal(self) -> Self:
        if (self.state in ("terminated", "reconciled")) != (self.termination_evidence is not None):
            raise ValueError("terminal status requires positive termination evidence")
        return self


class ExecutionResult(_Contract):
    tag: Literal["execution-result-v1"] = "execution-result-v1"
    attempt: ExecutionAttempt
    envelope: bytes = Field(max_length=16777216)
    envelope_digest: Digest
    encoding: Literal["identity", "gzip"] = "identity"
    stderr: bytes = Field(default=b"", max_length=65536)
    failure_code: (
        Literal[
            "budget_wall_clock",
            "budget_output_size",
            "provider_unavailable",
            "provider_protocol_violation",
        ]
        | None
    ) = None
    cpu_microseconds: int = Field(ge=0)
    peak_memory_bytes: int = Field(ge=0)
    started_at_us: int = Field(ge=0)
    finished_at_us: int = Field(ge=0)
    egress: ProviderEgressObservation
    termination_evidence: Digest
    retry: Literal["never", "safe", "reconcile"] = "never"

    @model_validator(mode="after")
    def _observations(self) -> Self:
        if self.finished_at_us < self.started_at_us:
            raise ValueError("invalid execution interval")
        if (
            self.egress.observer_backend == "child-self-report"
            and self.egress.observer_grade != "attribution"
        ):
            raise ValueError("child self reports provide attribution only")
        return self


class _IsolatedCasScope:
    # Context copies share this cell so closing it also revokes late workers.
    def __init__(self, reader: Callable[[str], bytes]) -> None:
        self.reader: Callable[[str], bytes] | None = reader
        self.lock = Lock()

    def revoke(self) -> None:
        with self.lock:
            self.reader = None


_CAS_SCOPE: ContextVar[_IsolatedCasScope | None] = ContextVar("isolated_cas_scope", default=None)


def _revoke_isolated_cas_input_scope() -> None:
    scope = _CAS_SCOPE.get()
    if scope is not None:
        scope.revoke()


@contextmanager
def _isolated_cas_input_scope(reader: Callable[[str], bytes]) -> Iterator[None]:
    scope = _IsolatedCasScope(reader)
    token = _CAS_SCOPE.set(scope)
    try:
        yield
    finally:
        scope.revoke()
        _CAS_SCOPE.reset(token)


def read_isolated_cas_input(digest: str) -> bytes:
    """Read one verified CAS input bound to the active isolated prepare or execute call.

    Raise PermissionError outside that call or for an unadmitted digest.
    Raise ValueError if the admitted body is missing or fails verification.
    """
    scope = _CAS_SCOPE.get()
    if scope is None:
        raise PermissionError("No active isolated CAS input scope")
    with scope.lock:
        reader = scope.reader
    if reader is None:
        raise PermissionError("No active isolated CAS input scope")
    # Revocation must be able to proceed while the reader is blocked on I/O.
    content = reader(digest)
    with scope.lock:
        if scope.reader is None:
            raise PermissionError("Isolated CAS input scope expired")
    return content
