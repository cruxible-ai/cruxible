"""Error hierarchy for Cruxible Core.

Every exception inherits from CoreError. Cruxible refusals carry their own
typed errors in ``cruxible_client.contracts.errors``; these are the runtime and
credential errors shared by the daemon, CLI and MCP boundaries.

    CoreError
    ├── FloorAdmissionMisuse (internal floor admission programming error)
    ├── ConfigError (invalid configuration or request shape)
    ├── DataValidationError (payload does not match its declared contract)
    │   └── RequestRefusedError (a coded refusal of caller input, with its repair)
    │       └── ChangeRefusedError (a commit refused by its preview pin, R12)
    ├── CustomerCodeExecutionUnsupportedError (hosted profile refuses customer code)
    ├── HostedProfileUnknownError (unknown hosted server profile)
    ├── IsolatedExecutorDiscoveryError (advertised isolated executor failed to load)
    ├── ProviderSecretResolverDiscoveryError (advertised secret resolver failed to load)
    ├── InstanceNotFoundError (instance registry lookup)
    ├── InstanceLocationRefusedError (registry row outside the daemon's state root)
    ├── RuntimeCredentialNotFoundError (server credential store lookup)
    ├── AuthenticationError (HTTP/API credential failure)
    │   └── BootstrapClaimRefusedError (one refused runtime bootstrap claim)
    ├── InstanceScopeError (HTTP/API credential scope mismatch)
    │   └── DaemonOperationScopeError (instance-scoped credential on a daemon operation)
    └── PermissionDeniedError (permission mode)
"""

from __future__ import annotations

from typing import Literal

from cruxible_client._error_base import CoreError as CoreError
from cruxible_client.contracts.codes import normalize_code
from cruxible_client.contracts.repairs import HandEditRepair, RepairOperation
from cruxible_client.errors import permission_denied_message

_MAX_DISPLAY_ERRORS = 10


def _format_capped_errors(errors: list[str]) -> str:
    shown = errors[:_MAX_DISPLAY_ERRORS]
    detail = "; ".join(shown)
    if len(errors) > _MAX_DISPLAY_ERRORS:
        detail += f" ... and {len(errors) - _MAX_DISPLAY_ERRORS} more error(s)"
    return detail


class FloorAdmissionMisuse(CoreError):
    """An internal admission misuse, surfaced through the typed error boundaries."""

    error_code = "internal.floor_admission_misuse"

    def __init__(self, message: str) -> None:
        super().__init__(f"{self.error_code}: {message}")


class ConfigError(CoreError):
    """Invalid configuration YAML.

    Raised when config fails schema validation or cross-reference checks.
    """

    def __init__(
        self,
        message: str,
        errors: list[str] | None = None,
    ):
        self.summary = message
        self.errors = errors or []
        super().__init__(message)

    def __str__(self) -> str:
        if not self.errors:
            return self.summary
        detail = _format_capped_errors(self.errors)
        return f"{self.summary}: {detail}"


class DataValidationError(CoreError):
    """Ingested data doesn't match config schema.

    Raised when CSV/JSON data doesn't conform to the entity/relationship
    property definitions in the config (wrong columns, bad types, etc.).
    """

    def __init__(
        self,
        message: str,
        errors: list[str] | None = None,
    ):
        self.summary = message
        self.errors = errors or []
        super().__init__(message)

    def __str__(self) -> str:
        if not self.errors:
            return self.summary
        detail = _format_capped_errors(self.errors)
        return f"{self.summary}: {detail}"


class RequestRefusedError(DataValidationError):
    """A coded refusal of caller input that names the repair.

    ``repair`` is a served repair (a runnable operation or a hand edit); the
    HTTP boundary renders it as the envelope's repair and answers 400.
    """

    def __init__(self, error_code: str, message: str, *, repair: object) -> None:
        self.error_code = error_code
        self.repair = repair
        super().__init__(f"{error_code}: {message}")


class ChangeRefusedError(RequestRefusedError):
    """A change refused by its preview pin (rule R12), with the preview as repair.

    ``cruxible.preview.state_moved`` (409): the commit carried the coordinate of
    a preview and that state has moved since. ``cruxible.preview.
    confirmation_required`` (400): a change that cannot be undone commits only
    with the coordinate of its preview. ``cruxible.preview.recovery_pending``
    (409): previewing would first have to open the instance and repair derived
    files on disk, which a preview may not write; an ordinary read repairs them,
    and the preview then runs.
    """

    def __init__(
        self,
        error_code: Literal[
            "cruxible.preview.state_moved",
            "cruxible.preview.confirmation_required",
            "cruxible.preview.recovery_pending",
        ],
        message: str,
        *,
        operation: str,
        repair: RepairOperation | None = None,
    ) -> None:
        self.http_status = 400 if error_code == "cruxible.preview.confirmation_required" else 409
        super().__init__(
            error_code,
            message,
            repair=repair or RepairOperation(operation=operation, arguments={"dry_run": True}),
        )


class CustomerCodeExecutionUnsupportedError(CoreError):
    """Customer code execution is unavailable in the current hosted runtime."""

    error_code = "customer_code_execution_unsupported"

    def __init__(self, detail: str | None = None) -> None:
        self.detail = detail
        message = "Customer code execution is not supported in this hosted runtime profile."
        super().__init__(message if detail is None else f"{message} ({detail})")


class HostedProfileUnknownError(CoreError):
    """The configured hosted server profile is not one this build understands."""

    error_code = "hosted_profile_unknown"

    def __init__(self, profile: str) -> None:
        self.profile = profile
        super().__init__(
            f"Hosted server profile {profile!r} is unknown to this build, so its execution "
            "policy cannot be established; repair: unset CRUXIBLE_HOSTED_SERVER_PROFILE, or "
            "set it to a profile this build declares."
        )


class ProviderLaneRefusedError(CoreError):
    """A Provider-backed operation refused because the daemon's Provider lane is down.

    An operator-environment refusal, not a request fault and not an internal
    one: the HTTP boundary answers 503. ``error_code`` is the lane refusal's own
    code (``provider_runtime_directory_unavailable`` for the lane precondition,
    else ``provider_unavailable``), the message carries the lane's cause, and
    ``repair`` is the served repair the catalog declares for that code.
    """

    http_status = 503

    def __init__(self, code: str, message: str, *, repair: HandEditRepair | RepairOperation):
        self.error_code = code
        self.repair = repair
        super().__init__(f"{code}: {message}")


class IsolatedExecutorDiscoveryError(CoreError):
    """An advertised isolated executor could not be loaded or registered.

    Fails CLOSED at daemon start rather than at the first Provider run: an
    operator who installed an executor package that this build cannot load has
    a daemon whose execution policy it cannot establish, and starting anyway
    would leave the shared profile refusing for a reason nobody can see. The
    broken backend stays unregistered either way.
    """

    error_code = "isolated_executor_discovery_failed"

    def __init__(
        self,
        *,
        name: str,
        entry_point: str,
        distribution: str | None,
        group: str,
        detail: str,
    ) -> None:
        self.name = name
        self.entry_point = entry_point
        self.distribution = distribution
        self.group = group
        self.detail = detail
        # The repair is "remove or repair the distribution", so the message has
        # to name the distribution. A module name is not a package name, and
        # `importlib.metadata` hands the package over on the same object, so an
        # operator reading this knows what to uninstall without going looking.
        advertised = (
            f"distribution {distribution!r}"
            if distribution is not None
            else "an unknown distribution"
        )
        repair = (
            f"remove or repair {distribution!r}"
            if distribution is not None
            else "remove or repair the distribution that advertises it"
        )
        super().__init__(
            f"Isolated executor entry point {name!r} = {entry_point!r} in group {group!r}, "
            f"advertised by {advertised}, could not be registered: {detail}; "
            f"repair: {repair}, then start the daemon again."
        )


class ProviderSecretResolverDiscoveryError(CoreError):
    """An advertised provider secret resolver could not be loaded or registered.

    Fails CLOSED at daemon start and all-or-nothing so a broken resolver package
    never leaves the daemon partially configured or silently falling back.
    """

    error_code = "provider_secret_resolver_discovery_failed"

    def __init__(
        self,
        *,
        name: str,
        entry_point: str,
        distribution: str | None,
        group: str,
        detail: str,
    ) -> None:
        self.name = name
        self.entry_point = entry_point
        self.distribution = distribution
        self.group = group
        self.detail = detail
        advertised = (
            f"distribution {distribution!r}"
            if distribution is not None
            else "an unknown distribution"
        )
        repair = (
            f"remove or repair {distribution!r}"
            if distribution is not None
            else "remove or repair the distribution that advertises it"
        )
        super().__init__(
            f"Provider secret resolver entry point {name!r} = {entry_point!r} in group {group!r}, "
            f"advertised by {advertised}, could not be registered: {detail}; "
            f"repair: {repair}, then start the daemon again."
        )


class InstanceNotFoundError(CoreError):
    """Cruxible instance not found."""

    error_code = "cruxible.instance.not_found"

    def __init__(self, instance_id: str):
        self.instance_id = instance_id
        super().__init__(f"Instance '{instance_id}' not found")


class InstanceLocationRefusedError(CoreError):
    """A registry row places an instance outside the daemon's own state root.

    A state root copied for a dry run still carries the original's registry. A
    daemon serving such a row would write the original instance, so it refuses
    the instance instead: only an instance under this state root is served.
    """

    error_code = "cruxible.host.location_outside_state_root"

    def __init__(self, *, instance_id: str, location: str, state_root: str) -> None:
        self.instance_id = instance_id
        self.location = location
        self.state_root = state_root
        super().__init__(
            f"{self.error_code}: instance {instance_id!r} is registered at {location}, "
            f"outside this daemon's state root {state_root}; a daemon serves only "
            "instances under its own state root, so it will not write there. Repair: if "
            "this state root is a copy, copy the instance into "
            f"{state_root}/instances/{instance_id} and register it from that state root's "
            "own daemon; otherwise start the daemon on the state root that holds it"
        )


class RuntimeCredentialNotFoundError(CoreError):
    """Runtime credential ID not found in the server credential store."""

    error_code = "cruxible.runtime_credential.not_found"

    def __init__(self, credential_id: str):
        self.credential_id = credential_id
        super().__init__(f"Runtime credential '{credential_id}' not found")


class AuthenticationError(CoreError):
    """HTTP/API request is unauthenticated or uses an invalid credential."""

    error_code = "cruxible.auth.unauthenticated"


BootstrapClaimRefusalCode = Literal[
    "runtime_bootstrap.secret_invalid",
    "runtime_bootstrap.secret_already_claimed",
    "runtime_bootstrap.admin_exists",
    "runtime_bootstrap.claim_conflict",
]

# One line each: what was refused, then the repair. None of them names or
# hints at the expected secret.
_BOOTSTRAP_CLAIM_REFUSALS: dict[str, tuple[str, str]] = {
    "runtime_bootstrap.secret_invalid": (
        "The bootstrap secret does not match this daemon's runtime bootstrap secret.",
        "pass the exact CRUXIBLE_RUNTIME_BOOTSTRAP_SECRET the daemon was started with "
        "(--secret-file or the env var).",
    ),
    "runtime_bootstrap.secret_already_claimed": (
        "This bootstrap secret has already been claimed for instance {instance_id}; it "
        "mints one ADMIN credential once per host.",
        "use the ADMIN token that claim printed, or run `cruxible credential recover-admin` "
        "with the daemon stopped.",
    ),
    "runtime_bootstrap.admin_exists": (
        "Instance {instance_id} already has an ADMIN credential.",
        "this instance is already bootstrapped; use an existing ADMIN credential or run "
        "`cruxible credential recover-admin` with the daemon stopped.",
    ),
    "runtime_bootstrap.claim_conflict": (
        "The bootstrap claim collided with a concurrent claim or failed an integrity check.",
        "retry `cruxible credential claim-bootstrap`.",
    ),
}


class BootstrapClaimRefusedError(AuthenticationError):
    """The one-time runtime bootstrap claim was refused, with its specific reason."""

    def __init__(self, error_code: BootstrapClaimRefusalCode, *, instance_id: str) -> None:
        summary, repair = _BOOTSTRAP_CLAIM_REFUSALS[error_code]
        self.error_code = error_code
        self.instance_id = instance_id
        super().__init__(
            f"{error_code}: {summary.format(instance_id=instance_id)} Repair: {repair}"
        )


PrincipalRefusalCode = Literal[
    "cruxible.identity.principal_claim_invalid",
    "cruxible.identity.principal_claim_mismatch",
    "cruxible.identity.principal_absent",
    "cruxible.identity.principal_revoked",
    "cruxible.identity.principal_unconfigured",
    "cruxible.identity.init_owner_mismatch",
    "cruxible.identity.credential_unbound",
    "cruxible.identity.permission_insufficient",
    "runtime_credential.auth_off",
    "runtime_bootstrap.operator_mac_invalid",
    "runtime_bootstrap.operator_mac_stale",
    "runtime_bootstrap.operator_mac_replayed",
    "runtime_credential.principal_not_ordinary",
    "runtime_credential.principal_authority_required",
    "runtime_credential.principal_proof_invalid",
    "runtime_credential.principal_proof_replayed",
]

#: HTTP status per identity refusal: a malformed claim is a bad request, a claim
#: contradicting its credential is unauthenticated, and a well-formed identity
#: that may not act here is forbidden.
_PRINCIPAL_REFUSAL_STATUS: dict[str, int] = {
    "cruxible.identity.principal_claim_invalid": 400,
    "cruxible.identity.principal_claim_mismatch": 401,
    "runtime_credential.principal_proof_replayed": 409,
    "runtime_credential.auth_off": 409,
    "runtime_bootstrap.operator_mac_invalid": 401,
    "runtime_bootstrap.operator_mac_stale": 401,
    "runtime_bootstrap.operator_mac_replayed": 401,
    "runtime_bootstrap.operator_mac_boot_changed": 401,
}


class PrincipalRefusedError(CoreError):
    """The principal a request acts as cannot act here; names the code and repair.

    The message already carries the runnable CLI command; ``repair`` carries the
    same next step as a served operation so every surface renders it typed.
    """

    def __init__(
        self,
        error_code: PrincipalRefusalCode,
        message: str,
        *,
        repair: RepairOperation | HandEditRepair | None = None,
    ) -> None:
        self.error_code = error_code
        self.repair = repair
        self.http_status = _PRINCIPAL_REFUSAL_STATUS.get(normalize_code(error_code), 403)
        super().__init__(f"{error_code}: {message}")


class InstanceScopeError(CoreError):
    """Runtime credential scope does not match the requested instance."""

    error_code = "cruxible.auth.instance_scope_mismatch"

    def __init__(self, instance_id: str, credential_scope: str):
        self.instance_id = instance_id
        self.credential_scope = credential_scope
        super().__init__(
            f"Credential scoped to instance '{credential_scope}' cannot access "
            f"instance '{instance_id}'"
        )


class DaemonOperationScopeError(InstanceScopeError):
    """An instance-scoped credential attempted one daemon-wide operation."""

    error_code = "cruxible.auth.daemon_scope_required"

    def __init__(self, operation: str, credential_scope: str):
        self.operation = operation
        self.credential_scope = credential_scope
        CoreError.__init__(
            self,
            f"Credential scoped to instance {credential_scope!r} cannot perform daemon-wide "
            f"operation {operation!r}; use an unscoped operator credential",
        )


class PermissionDeniedError(CoreError):
    """Operation denied due to insufficient effective permission mode."""

    error_code = "cruxible.permission.denied"

    def __init__(
        self,
        tool_name: str,
        current_mode: str,
        required_mode: str,
        *,
        ceiling_mode: str | None = None,
    ):
        self.tool_name = tool_name
        self.current_mode = current_mode
        self.required_mode = required_mode
        self.ceiling_mode = ceiling_mode
        super().__init__(
            permission_denied_message(tool_name, current_mode, required_mode, ceiling_mode)
        )
