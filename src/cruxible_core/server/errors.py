"""Serialize server-side CoreError instances across the HTTP boundary."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from cruxible_client.contracts.capture_erasure import CaptureEraseRefusedError
from cruxible_client.contracts.codes import normalize_code
from cruxible_client.contracts.errors import (
    ApprovalIntegrityError,
    BootstrapError,
    CanonicalEncodingError,
    ClaimNotFoundError,
    DocumentFormatError,
    DocumentNotFoundError,
    FormatError,
    InstanceDecommissioned,
    ObjectFormatConflict,
    PrincipalIntegrityError,
    ProjectionCoordinateError,
    ProposalAdmissionError,
    ProposalEvaluationIntegrityError,
    ProposalIntegrityError,
    ProposalNotFoundError,
    ProposalReadmitAlreadyAccepted,
    ProposalReadmitNotStale,
    ProposalSelectorAmbiguousError,
    ProposalStale,
    SettlementIntegrityError,
    SinceRequestInvalid,
    SubjectNotFoundError,
)
from cruxible_client.contracts.repairs import (
    HandEditRepair,
    RepairOperation,
    ServedRepair,
    hand_edit_repair,
)
from cruxible_client.errors import ErrorResponse, response_to_error
from cruxible_core.authoring.store import AuthoringIntentRefused
from cruxible_core.derived.derived_runtime import BuildCapacityError
from cruxible_core.errors import (
    AuthenticationError,
    BootstrapClaimRefusedError,
    ChangeRefusedError,
    ConfigError,
    CoreError,
    CustomerCodeExecutionUnsupportedError,
    DaemonOperationScopeError,
    DataValidationError,
    FloorAdmissionMisuse,
    HostedProfileUnknownError,
    InstanceLocationRefusedError,
    InstanceNotFoundError,
    InstanceScopeError,
    PermissionDeniedError,
    PrincipalRefusedError,
    ProviderLaneRefusedError,
    RuntimeCredentialNotFoundError,
)
from cruxible_core.evidence.claim_attestation_store import ClaimAttestationStoreError
from cruxible_core.exhaust.review_operational import (
    ReviewOperationalConcurrentChangeError,
    ReviewOperationalStoreError,
)
from cruxible_core.service.claims.claim_types import ClaimTypeNotFoundError
from cruxible_core.service.discovery.audit import AuditError
from cruxible_core.service.discovery.block_observations import BlockObservationInvalid
from cruxible_core.service.discovery.next import NextError
from cruxible_core.service.discovery.since import SinceError
from cruxible_core.service.discovery.work_leases import WorkLeaseConflict
from cruxible_core.service.procedures.predictions import PredictionRefused
from cruxible_core.service.procedures.procedure_runs import ProcedureNotFound, ProcedureSurfaceError
from cruxible_core.service.read_refusals import ReadRefusalError
from cruxible_core.service.refusals import (
    ALL_SERVED_REFUSAL_CODES,
    repair_for_refusal,
)

STANDARD_ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {"model": ErrorResponse, "description": "Bad request error envelope"},
    401: {"model": ErrorResponse, "description": "Authentication error envelope"},
    403: {"model": ErrorResponse, "description": "Permission error envelope"},
    404: {"model": ErrorResponse, "description": "Not found error envelope"},
    409: {"model": ErrorResponse, "description": "Conflict error envelope"},
    422: {"model": ErrorResponse, "description": "Validation error envelope"},
    500: {"model": ErrorResponse, "description": "Internal server error envelope"},
}

__all__ = [
    "ErrorResponse",
    "STANDARD_ERROR_RESPONSES",
    "error_to_response",
    "request_fault_code",
    "response_to_error",
]

_DAEMON_OPERATION_LABELS = {
    "cruxible_host_create": "cruxible host create",
    "cruxible_server_info": "server status",
    "cruxible_server_restart": "server restart",
    "cruxible_server_stop": "server stop",
}


CREDENTIAL_REPAIR_OPERATION = "credential.mint"

# A refused bootstrap claim is repaired either by claiming again with the right
# secret (or after a race) or by recovering ADMIN from local state, because the
# instance is already bootstrapped.
_BOOTSTRAP_REPAIR_OPERATIONS = {
    "runtime_bootstrap.secret_invalid": "credential.claim-bootstrap",
    "runtime_bootstrap.secret_already_claimed": "credential.recover-admin",
    "runtime_bootstrap.admin_exists": "credential.recover-admin",
    "runtime_bootstrap.claim_conflict": "credential.claim-bootstrap",
}


def _message_for_error(exc: CoreError) -> str:
    if isinstance(exc, DaemonOperationScopeError):
        operation = _DAEMON_OPERATION_LABELS.get(exc.operation, exc.operation)
        return (
            f"The bearer token is instance-scoped; `{operation}` is a daemon-scope "
            "operation. Use the operator credential (the bootstrap secret or a "
            "daemon-scope token) in CRUXIBLE_SERVER_BEARER_TOKEN. The daemon's "
            "runtime bootstrap secret keeps authorizing daemon-scope operations "
            "after `credential claim-bootstrap` has consumed its one-time claim."
        )
    if exc.args:
        return str(exc.args[0])
    return exc.__class__.__name__


def _repair_for_error(exc: CoreError) -> ServedRepair:
    carried = getattr(exc, "repair", None)
    if isinstance(carried, RepairOperation | HandEditRepair):
        return carried
    # Both credential refusals are repaired by minting the credential the
    # operation requires, which is one served CLI leaf; the refused operation
    # and the accepted credential kinds travel as its arguments.
    if isinstance(exc, DaemonOperationScopeError):
        return RepairOperation(
            operation=CREDENTIAL_REPAIR_OPERATION,
            arguments={
                "refused_operation": exc.operation,
                "credential_env": "CRUXIBLE_SERVER_BEARER_TOKEN",
                "accepted_credentials": ["bootstrap secret", "daemon-scope token"],
            },
        )
    if isinstance(exc, ProposalNotFoundError):
        return RepairOperation(operation="cruxible.proposal.list")
    if isinstance(exc, BootstrapClaimRefusedError):
        return RepairOperation(
            operation=_BOOTSTRAP_REPAIR_OPERATIONS[exc.error_code],
            arguments={"instance_id": exc.instance_id},
        )
    if isinstance(exc, AuthenticationError):
        return RepairOperation(
            operation=CREDENTIAL_REPAIR_OPERATION,
            arguments={
                "credential_options": [
                    "CRUXIBLE_SERVER_BEARER_TOKEN",
                    "bootstrap-secret file",
                ]
            },
        )
    # A refusal whose code is a registered member of a closed served vocabulary
    # renders the repair the catalog declares for it, so the wire carries the
    # same runnable operation the refusal detail would have carried.
    error_code = getattr(exc, "error_code", None)
    if isinstance(error_code, str) and normalize_code(error_code) in ALL_SERVED_REFUSAL_CODES:
        return repair_for_refusal(error_code)
    code = error_code or getattr(exc, "code", None)
    return hand_edit_repair(str(code or exc.__class__.__name__))


def _status_for_error(exc: CoreError) -> int:
    if isinstance(exc, BuildCapacityError):
        return 503
    if isinstance(exc, ReadRefusalError):
        # A read refusal is a request fault with its own coded status: an
        # unknown name is 404, an ambiguous one 409, anything else 400.
        return exc.http_status
    if isinstance(exc, CaptureEraseRefusedError):
        # The Capture's state refuses the erase (a conflict, not a malformed
        # request); nothing was destroyed or recorded.
        return exc.http_status
    if isinstance(exc, ProcedureSurfaceError):
        # A served Procedure/Line surface refusal is a request fault the caller
        # can repair, never a daemon fault: the class declares its own 4xx so
        # the code and the repair the envelope carries are actionable.
        return exc.http_status
    if isinstance(exc, PrincipalRefusedError):
        return exc.http_status
    if isinstance(exc, ProviderLaneRefusedError):
        # The daemon's environment cannot serve Provider work; the repair is
        # the operator's, not the caller's request.
        return exc.http_status
    if isinstance(exc, ChangeRefusedError | AuthoringIntentRefused):
        return exc.http_status
    if isinstance(exc, AuthenticationError):
        return 401
    if isinstance(exc, (CustomerCodeExecutionUnsupportedError, HostedProfileUnknownError)):
        # A misconfigured profile is still a refusal to execute, not a request
        # fault and not a crash: the caller must see the same 403 shape.
        return 403
    if isinstance(exc, ClaimAttestationStoreError):
        if exc.error_code in {
            "cruxible.claim_attestation.attestation_head_unknown",
            "cruxible.claim_attestation.idempotency_payload_mismatch",
        }:
            return 400
        return 500
    if isinstance(exc, ProposalEvaluationIntegrityError | FloorAdmissionMisuse):
        return 500
    # ProposalStale (and ProposalReadmitRefused) subclass ProposalAdmissionError;
    # check them before the 400 ProposalAdmissionError branch so stale conflicts return 409.
    if isinstance(exc, ProposalStale | WorkLeaseConflict):
        return 409
    if isinstance(
        exc,
        (
            ConfigError,
            DataValidationError,
            CanonicalEncodingError,
            DocumentFormatError,
            FormatError,
            AuditError,
            BlockObservationInvalid,
            NextError,
            SinceError,
            ReviewOperationalStoreError,
            ProposalAdmissionError,
        ),
    ):
        return 400
    if isinstance(exc, (PermissionDeniedError, InstanceScopeError)):
        return 403
    if isinstance(
        exc,
        (
            InstanceNotFoundError,
            RuntimeCredentialNotFoundError,
            DocumentNotFoundError,
            ProposalNotFoundError,
            ClaimNotFoundError,
            SubjectNotFoundError,
        ),
    ):
        return 404
    if isinstance(
        exc,
        (
            ApprovalIntegrityError,
            InstanceLocationRefusedError,
            BootstrapError,
            PrincipalIntegrityError,
            ProjectionCoordinateError,
            SettlementIntegrityError,
            ProposalIntegrityError,
            ReviewOperationalConcurrentChangeError,
            ProposalSelectorAmbiguousError,
        ),
    ):
        return 409
    return 500


def _wire_error_code(exc: CoreError, status: int) -> str | None:
    """Qualify HTTP request faults without rewriting stored codes or repair keys."""
    raw = getattr(exc, "error_code", None)
    if not 400 <= status < 500:
        return raw if isinstance(raw, str) else None
    if not raw:
        raw = getattr(exc, "code", None)
    if isinstance(raw, str) and raw:
        code = normalize_code(raw)
        if code.startswith("cruxible."):
            return code
        if "." in code:
            return f"cruxible.{code}"
        if isinstance(exc, ProcedureSurfaceError):
            return f"cruxible.procedure.{code}"
        if isinstance(exc, CustomerCodeExecutionUnsupportedError | HostedProfileUnknownError):
            return f"cruxible.host.{code}"
        return f"cruxible.request.{code}"
    return request_fault_code(status)


def request_fault_code(status: int) -> str:
    """Fallback for request faults with no more specific domain code."""
    return {
        400: "cruxible.request.invalid",
        401: "cruxible.auth.unauthenticated",
        403: "cruxible.permission.denied",
        404: "cruxible.request.not_found",
        405: "cruxible.request.method_not_allowed",
        409: "cruxible.request.conflict",
        413: "cruxible.request.body_too_large",
        422: "cruxible.request.invalid",
    }.get(status, "cruxible.request.refused")


def error_to_response(exc: CoreError) -> tuple[int, ErrorResponse]:
    """Convert a CoreError into an HTTP status code and structured payload."""
    context: dict[str, Any] = {}
    if isinstance(exc, WorkLeaseConflict) and exc.lease is not None:
        context.update(exc.lease.model_dump(mode="json"))
    if isinstance(exc, BuildCapacityError):
        context["retryable"] = True
    errors: list[str] = []
    status = _status_for_error(exc)

    if isinstance(exc, ConfigError | DataValidationError):
        errors = list(exc.errors)
    if isinstance(exc, PermissionDeniedError):
        context["tool_name"] = exc.tool_name
        context["current_mode"] = exc.current_mode
        context["required_mode"] = exc.required_mode
        if exc.ceiling_mode is not None:
            context["ceiling_mode"] = exc.ceiling_mode
    if isinstance(exc, HostedProfileUnknownError):
        context["profile"] = exc.profile
    if isinstance(exc, CustomerCodeExecutionUnsupportedError) and exc.detail is not None:
        context["detail"] = exc.detail
    if isinstance(exc, ObjectFormatConflict):
        if exc.workspace_format is not None:
            context["workspace_format"] = exc.workspace_format
    if isinstance(exc, InstanceDecommissioned):
        context["instance_id"] = exc.instance_id
        context["reason"] = exc.reason
        context["decommissioned_at"] = exc.decommissioned_at
    if isinstance(exc, InstanceNotFoundError):
        context["instance_id"] = exc.instance_id
    if isinstance(exc, InstanceLocationRefusedError):
        context["instance_id"] = exc.instance_id
        context["location"] = exc.location
        context["state_root"] = exc.state_root
    if isinstance(exc, DaemonOperationScopeError):
        context["operation"] = exc.operation
        context["credential_scope"] = exc.credential_scope
    elif isinstance(exc, InstanceScopeError):
        context["instance_id"] = exc.instance_id
        context["credential_scope"] = exc.credential_scope
    if isinstance(exc, SinceRequestInvalid):
        context["field_path"] = exc.field_path
    if isinstance(exc, RuntimeCredentialNotFoundError):
        context["credential_id"] = exc.credential_id
    if isinstance(exc, ProposalNotFoundError):
        context["selector"] = exc.selector
        context["accepted_forms"] = list(exc.accepted_forms)
        context["repair_commands"] = list(exc.repair_commands)
    if isinstance(exc, ReadRefusalError | CaptureEraseRefusedError):
        context.update(exc.context)
    if isinstance(exc, PredictionRefused):
        context.update(exc.details)
    if isinstance(exc, ClaimTypeNotFoundError):
        context["predicate"] = exc.predicate
        context["nearest"] = list(exc.nearest)
    if isinstance(exc, ProcedureNotFound):
        context["procedure"] = exc.name
        context["nearest"] = list(exc.nearest)
    if isinstance(exc, ProposalSelectorAmbiguousError):
        context["selector"] = exc.selector
        context["candidates"] = list(exc.candidates)
        context["repair_commands"] = list(exc.repair_commands)
    if isinstance(exc, ProposalReadmitAlreadyAccepted):
        context["proposal_id"] = exc.proposal_id
        context["accepted_as"] = exc.accepted_as
    if isinstance(exc, ProposalStale):
        context["proposal_id"] = exc.proposal_id
        if exc.reason is not None:
            context["recompile_reason"] = exc.reason
        if exc.detail is not None:
            context["detail"] = exc.detail
        required_sources = getattr(exc, "required_workspace_sources", ())
        if required_sources:
            context["required_workspace_sources"] = list(required_sources)
    if isinstance(exc, FormatError):
        carried_context = getattr(exc, "context", None)
        if isinstance(carried_context, Mapping):
            context.update(carried_context)
    if isinstance(exc, ProposalReadmitNotStale):
        context["proposal_id"] = exc.proposal_id
        context["status"] = exc.status

    body = ErrorResponse(
        error_type=exc.__class__.__name__,
        message=_message_for_error(exc),
        error_code=_wire_error_code(exc, status),
        errors=errors,
        context=context,
        # Admission misuse is an internal programming fault, not caller input
        # with a client-side repair.
        repair=(
            None
            if isinstance(exc, BuildCapacityError | FloorAdmissionMisuse)
            else _repair_for_error(exc)
        ),
    )
    return status, body
