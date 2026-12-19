"""Hosted execution admission and process-local trusted executor registry."""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from importlib.metadata import entry_points
from threading import RLock
from typing import Protocol, cast, runtime_checkable

from cruxible_client.contracts import IsolatedExecutorRegistration
from cruxible_client.contracts.isolated_execution import (
    ExecutionAttempt,
    ExecutionBinding,
    ExecutionClass,
    ExecutionPlanRequest,
    ExecutionRequest,
    ExecutionResult,
    ExecutionStatus,
    IsolatedExecutorRegistrationV2,
    IsolatedResourceProfile,
)
from cruxible_core.errors import (
    CustomerCodeExecutionUnsupportedError,
    HostedProfileUnknownError,
    IsolatedExecutorDiscoveryError,
)

SHARED_HOSTED_SERVER_PROFILE = "shared"
KNOWN_HOSTED_SERVER_PROFILES = frozenset({SHARED_HOSTED_SERVER_PROFILE})
ISOLATION_BACKEND_NOT_IMPLEMENTED = "isolation backend not implemented"
ISOLATED_EXECUTOR_ENTRY_POINT_GROUP = "cruxible.isolated_executors"
Registration = IsolatedExecutorRegistration | IsolatedExecutorRegistrationV2


@dataclass
class _IsolatedCasScope:
    # Context copies share this cell so closing it also revokes late workers.
    reader: Callable[[str], bytes] | None


_CAS_SCOPE: ContextVar[_IsolatedCasScope | None] = ContextVar("isolated_cas_scope", default=None)


def _revoke_isolated_cas_inputs() -> None:
    scope = _CAS_SCOPE.get()
    if scope is not None:
        scope.reader = None


@contextmanager
def _isolated_cas_input_scope(reader: Callable[[str], bytes]) -> Iterator[None]:
    token = _CAS_SCOPE.set(_IsolatedCasScope(reader))
    try:
        yield
    finally:
        _revoke_isolated_cas_inputs()
        _CAS_SCOPE.reset(token)


def read_isolated_cas_input(digest: str) -> bytes:
    """Read one verified CAS input bound to the active isolated prepare or execute call.

    Raise PermissionError outside that call or for an unadmitted digest.
    Raise ValueError if the admitted body is missing or fails verification.
    """
    scope = _CAS_SCOPE.get()
    reader = scope.reader if scope is not None else None
    if reader is None:
        raise PermissionError("No active isolated CAS input scope")
    content = reader(digest)
    if scope is None or scope.reader is None:
        raise PermissionError("Isolated CAS input scope expired")
    return content


@runtime_checkable
class IsolatedExecutor(Protocol):
    def registration(self) -> IsolatedExecutorRegistrationV2: ...
    def prepare(self, request: ExecutionPlanRequest) -> ExecutionBinding: ...
    def execute(self, request: ExecutionRequest) -> ExecutionResult: ...
    def cancel(self, attempt: ExecutionAttempt) -> ExecutionStatus: ...
    def reconcile(self, attempt: ExecutionAttempt) -> ExecutionStatus: ...


@dataclass(frozen=True)
class _Entry:
    record: Registration
    executor: IsolatedExecutor | None


_REGISTERED_ISOLATED_EXECUTORS: dict[str, _Entry] = {}
_lock = RLock()


def _entry(executor: object, *, pins: Mapping[str, str] | None = None) -> _Entry:
    read = getattr(executor, "registration", None)
    if not callable(read):
        raise TypeError("missing IsolatedExecutor protocol")
    record = read()
    if type(record) not in (IsolatedExecutorRegistration, IsolatedExecutorRegistrationV2):
        raise TypeError("invalid registration")
    record = type(record).model_validate_json(record.model_dump_json())
    if pins is not None and pins.get(record.backend_id) != record.implementation_digest:
        raise CustomerCodeExecutionUnsupportedError("untrusted executor registration")
    if isinstance(record, IsolatedExecutorRegistration):
        return _Entry(record, None)
    if not all(
        callable(getattr(executor, name, None))
        for name in ("prepare", "execute", "cancel", "reconcile")
    ):
        raise TypeError("missing IsolatedExecutor protocol")
    return _Entry(record, cast(IsolatedExecutor, executor))


class DuplicateBackendError(CustomerCodeExecutionUnsupportedError, ValueError):
    """A second owner for one backend is always ambiguous."""


def _configured_pins(
    pins: Mapping[str, str] | None, *, environ: Mapping[str, str] | None = None
) -> Mapping[str, str] | None:
    """Optional daemon configuration maps advertised backend names to SHA-256 pins."""
    raw = (os.environ if environ is None else environ).get("CRUXIBLE_HOSTED_TRUSTED_EXECUTORS")
    if raw is None:
        return pins
    try:
        configured = json.loads(raw)
        if not isinstance(configured, dict) or any(
            not isinstance(value, str) for value in configured.values()
        ):
            raise ValueError
    except ValueError:
        raise CustomerCodeExecutionUnsupportedError(
            "invalid trusted executor configuration"
        ) from None
    return {
        name: value for name, value in configured.items() if pins is None or pins.get(name) == value
    }


def register_isolated_executor(
    executor: object, *, trusted_plugins: Mapping[str, str] | None = None
) -> Registration:
    try:
        entry = _entry(executor, pins=_configured_pins(trusted_plugins))
    except Exception:
        raise CustomerCodeExecutionUnsupportedError(
            "invalid or untrusted isolated executor"
        ) from None
    with _lock:
        key = entry.record.backend_id
        if key in _REGISTERED_ISOLATED_EXECUTORS:
            raise DuplicateBackendError("executor backend already registered")
        _REGISTERED_ISOLATED_EXECUTORS[key] = entry
    return entry.record


def registered_isolated_executors() -> Mapping[str, Registration]:
    with _lock:
        return {key: value.record for key, value in _REGISTERED_ISOLATED_EXECUTORS.items()}


def discover_isolated_executors(
    *,
    group: str = ISOLATED_EXECUTOR_ENTRY_POINT_GROUP,
    trusted_plugins: Mapping[str, str] | None = None,
) -> tuple[Registration, ...]:
    """Stage atomically. Pins constrain advertised names before importing plugins.

    Installation remains trusted. A digest supplied by the plugin identifies
    the implementation and cannot authenticate arbitrary installed code.
    """
    trusted_plugins = _configured_pins(trusted_plugins)
    candidates = []
    points = sorted(entry_points(group=group), key=lambda p: p.name)
    try:
        for point in points:
            if trusted_plugins is not None and point.name not in trusted_plugins:
                raise ValueError
            loaded = point.load()
            entry = _entry(loaded() if isinstance(loaded, type) else loaded, pins=trusted_plugins)
            if trusted_plugins is not None and entry.record.backend_id != point.name:
                raise ValueError
            candidates.append((point, entry))
        staged: dict[str, _Entry] = {}
        with _lock:
            for point, entry in candidates:
                key = entry.record.backend_id
                if key in staged or key in _REGISTERED_ISOLATED_EXECUTORS:
                    raise ValueError
                staged[key] = entry
            _REGISTERED_ISOLATED_EXECUTORS.update(staged)
    except Exception as exc:
        raise IsolatedExecutorDiscoveryError(
            name=point.name,
            entry_point=point.value,
            distribution=None if point.dist is None else point.dist.name,
            group=group,
            detail=f"IsolatedExecutor protocol failed ({type(exc).__name__})",
        ) from None
    return tuple(entry.record for entry in staged.values())


def _ready_entry(environ: Mapping[str, str] | None) -> _Entry:
    backend = isolated_execution_backend(environ)
    with _lock:
        entry = _REGISTERED_ISOLATED_EXECUTORS.get(backend or "")
    if entry is None:
        raise CustomerCodeExecutionUnsupportedError(_unsupported_detail(environ))
    record = entry.record
    pins = _configured_pins(None, environ=environ)
    if pins is not None and pins.get(record.backend_id) != record.implementation_digest:
        raise CustomerCodeExecutionUnsupportedError("untrusted isolated executor")
    if isinstance(record, IsolatedExecutorRegistration):
        return entry
    try:
        ready = (
            entry.executor is not None
            and record.healthy
            and record.protocol_min <= 1 <= record.protocol_max
            and record.capabilities.supports_remote_fencing
            and entry.executor.registration() == record
        )
    except Exception:
        ready = False
    if not ready:
        raise CustomerCodeExecutionUnsupportedError("executor unavailable or incompatible")
    return entry


def selected_executor(
    environ: Mapping[str, str] | None = None,
) -> tuple[IsolatedExecutor, IsolatedExecutorRegistrationV2]:
    profile = hosted_server_profile(environ)
    if profile and profile not in KNOWN_HOSTED_SERVER_PROFILES:
        raise HostedProfileUnknownError(profile)
    entry = _ready_entry(environ)
    if entry.executor is None or not isinstance(entry.record, IsolatedExecutorRegistrationV2):
        raise CustomerCodeExecutionUnsupportedError("no callable isolated executor")
    return entry.executor, entry.record


def check_resources(
    record: IsolatedExecutorRegistrationV2,
    kind: str,
    profile: IsolatedResourceProfile,
    *,
    network: str = "offline",
) -> None:
    caps = record.capabilities
    limit = caps.max_resources
    if (
        kind not in caps.artifact_kinds
        or network not in ("offline", "brokered_http")
        or (network == "offline" and not caps.supports_offline_only)
        or (network == "brokered_http" and not caps.supports_brokered_http)
        or (profile.accelerator_type and not caps.supports_gpu)
        or any(
            getattr(profile, k) not in (None, getattr(limit, k))
            for k in ("accelerator_type", "architecture", "region")
        )
        or any(
            (getattr(profile, k) or 0) > (getattr(limit, k) or 0)
            for k in (
                "accelerator_count",
                "accelerator_memory_mb",
                "vcpus",
                "memory_mb",
                "disk_mb",
                "timeout_seconds",
                "max_output_bytes",
                "max_transfer_bytes",
            )
        )
        or not set(profile.required_capabilities).issubset(caps.capabilities)
        or profile.max_output_bytes > caps.max_envelope_bytes
    ):
        raise CustomerCodeExecutionUnsupportedError("unsupported isolated execution requirements")


def refuse_hosted_local_code() -> None:
    if hosted_server_profile() is not None:
        enforce_customer_code_execution_supported()
        raise CustomerCodeExecutionUnsupportedError(
            "hosted execution requires a reviewed local build"
        )


def hosted_server_profile(environ: Mapping[str, str] | None = None) -> str | None:
    """Return the configured hosted server profile, normalized, or None."""
    env = os.environ if environ is None else environ
    profile = env.get("CRUXIBLE_HOSTED_SERVER_PROFILE", "").strip().lower()
    return profile or None


def isolated_execution_backend(environ: Mapping[str, str] | None = None) -> str | None:
    """Return the configured isolated execution backend, normalized for comparison."""
    env = os.environ if environ is None else environ
    backend = env.get("CRUXIBLE_HOSTED_ISOLATED_EXECUTION_BACKEND", "").strip().lower()
    return backend or None


def isolated_execution_available(environ: Mapping[str, str] | None = None) -> bool:
    """Check configured trust and readiness, including the live V2 registration."""
    try:
        _ready_entry(environ)
    except CustomerCodeExecutionUnsupportedError:
        return False
    return True


def _unsupported_detail(environ: Mapping[str, str] | None = None) -> str:
    backend = isolated_execution_backend(environ)
    if backend is None:
        return ISOLATION_BACKEND_NOT_IMPLEMENTED
    return f"{ISOLATION_BACKEND_NOT_IMPLEMENTED}: backend {backend!r} is not registered"


def customer_code_execution_supported(environ: Mapping[str, str] | None = None) -> bool:
    """Return whether Provider execution is allowed in the current hosted profile.

    Fails CLOSED: an unknown profile answers False here and refuses typed in
    ``enforce_customer_code_execution_supported``.
    """
    profile = hosted_server_profile(environ)
    if profile is None:
        return True
    if profile not in KNOWN_HOSTED_SERVER_PROFILES:
        return False
    if profile == SHARED_HOSTED_SERVER_PROFILE:
        return isolated_execution_available(environ)
    return True


def provider_lane_applicable(environ: Mapping[str, str] | None = None) -> bool:
    """Whether the Provider lane is part of this deployment's surface at all.

    A shared hosted profile requires a trusted, ready executor before
    reporting that the Provider lane can run.

    A profile this build cannot read stays applicable: that is a
    misconfiguration to be refused typed at the spawn, not an absence to be
    reported as normal.
    """

    profile = hosted_server_profile(environ)
    if profile is None or profile not in KNOWN_HOSTED_SERVER_PROFILES:
        return True
    return customer_code_execution_supported(environ)


def enforce_customer_code_execution_supported(
    environ: Mapping[str, str] | None = None,
) -> None:
    """Raise a public-safe error when this runtime may not execute Provider code."""
    profile = hosted_server_profile(environ)
    if profile is None:
        return
    if profile not in KNOWN_HOSTED_SERVER_PROFILES:
        raise HostedProfileUnknownError(profile)
    if profile == SHARED_HOSTED_SERVER_PROFILE:
        _ready_entry(environ)


def effective_allowed_provider_builds(
    config: object | None,
) -> frozenset[tuple[str, str, str, str]] | None:
    """An omitted local build list is unrestricted only outside hosted profiles."""
    keys = getattr(config, "allowed_provider_build_keys", None)
    allowed: frozenset[tuple[str, str, str, str]] | None
    if callable(keys):
        allowed = keys()
    else:
        raw = getattr(config, "allowed_provider_builds", None)
        allowed = None if raw is None else frozenset(item.key() for item in raw)
    if allowed is None and hosted_server_profile():
        return frozenset()
    return allowed


def hosted_build_class(
    provider: object,
    allowed: frozenset[tuple[str, str, str, str]] | None,
    *,
    verified_builtin: bool = False,
) -> ExecutionClass:
    """Only the caller of builtin_provider_binding can attest the built-in case."""
    from cruxible_client.contracts._provider_shared import ProviderCasSourcePin, ProviderCasWheelPin
    from cruxible_client.contracts.providers import is_provider_build

    if verified_builtin:
        return "core_builtin"
    if not is_provider_build(provider):
        return "refused"
    artifact = provider.runtime_artifact
    dist = artifact.distribution
    if (
        artifact.status != "accepted"
        or artifact.container is not None
        or provider.lifecycle.state == "retired"
    ):
        return "refused"
    if isinstance(dist, ProviderCasWheelPin) and dist.offline is not True:
        return "refused"
    if isinstance(dist, (ProviderCasSourcePin, ProviderCasWheelPin)):
        if provider.artifact_format == "cruxible-provider-v8" and artifact.local_env is None:
            return "customer_cas_isolated"
        return "refused"
    if (
        artifact.local_env
        and allowed
        and (dist.name, dist.version, dist.sha256, artifact.local_env.lock_sha256) in allowed
    ):
        return "first_party_local"
    return "refused"
