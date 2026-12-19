"""Transport permission ceilings for the Cruxible daemon and MCP surface.

The process fixes a ceiling from ``CRUXIBLE_MODE`` at startup. Request
credentials may narrow it but can never raise it. These tiers control endpoint
reachability only; Cruxible principals and acceptance laws determine semantic
authority.

The names remain ``READ_ONLY``, ``GOVERNED_WRITE``, ``GRAPH_WRITE``, and
``ADMIN`` during the destructive pivot so existing daemon credential records
remain intelligible. The local CLI is still an operator process, not a sandbox
against the shell user. Audit logging goes to stderr so MCP stdio stays clean.
"""

from __future__ import annotations

import contextvars
import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from enum import IntEnum
from typing import TYPE_CHECKING

import structlog

from cruxible_core.errors import (
    ConfigError,
    DaemonOperationScopeError,
    InstanceScopeError,
    PermissionDeniedError,
)

if TYPE_CHECKING:
    from cruxible_client.contracts.candidates import CandidateRecord

# ---------------------------------------------------------------------------
# Safe stderr default for structlog — never write to stdout (MCP stdio)
# ---------------------------------------------------------------------------
if not structlog.is_configured():
    structlog.configure(
        processors=[
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.add_log_level,
            structlog.dev.ConsoleRenderer(),
        ],
        logger_factory=structlog.PrintLoggerFactory(file=sys.stderr),
        cache_logger_on_first_use=False,
    )

_log = structlog.get_logger("cruxible.permissions")


# ---------------------------------------------------------------------------
# Permission mode enum
# ---------------------------------------------------------------------------


class PermissionMode(IntEnum):
    """Cumulative permission tiers: ADMIN ⊃ GRAPH_WRITE ⊃ GOVERNED_WRITE ⊃ READ_ONLY."""

    READ_ONLY = 1
    GOVERNED_WRITE = 2
    GRAPH_WRITE = 3
    ADMIN = 4


_MODE_NAMES: dict[str, PermissionMode] = {
    "read_only": PermissionMode.READ_ONLY,
    "governed_write": PermissionMode.GOVERNED_WRITE,
    "graph_write": PermissionMode.GRAPH_WRITE,
    "admin": PermissionMode.ADMIN,
}

PERMISSION_MODE_NAMES: tuple[str, ...] = tuple(_MODE_NAMES)

# ---------------------------------------------------------------------------
# Tool → minimum permission tier
# ---------------------------------------------------------------------------

TOOL_PERMISSIONS: dict[str, PermissionMode] = {
    "cruxible_orient": PermissionMode.READ_ONLY,
    "cruxible_query": PermissionMode.READ_ONLY,
    "cruxible_sql": PermissionMode.READ_ONLY,
    "cruxible_get": PermissionMode.READ_ONLY,
    "cruxible_backlinks": PermissionMode.READ_ONLY,
    "cruxible_next_claim": PermissionMode.GOVERNED_WRITE,
    "cruxible_next_renew": PermissionMode.GOVERNED_WRITE,
    "cruxible_next_release": PermissionMode.GOVERNED_WRITE,
    "cruxible_source_capture_landings": PermissionMode.READ_ONLY,
    "cruxible_next": PermissionMode.READ_ONLY,
    # The write verb proposes at GOVERNED_WRITE; it activates in the same call
    # only when the caller's tier also admits cruxible_proposal_activate.
    "cruxible_write": PermissionMode.GOVERNED_WRITE,
    "cruxible_proposal_list": PermissionMode.READ_ONLY,
    "cruxible_proposal_review": PermissionMode.READ_ONLY,
    "cruxible_proposal_approve": PermissionMode.GRAPH_WRITE,
    "cruxible_proposal_withdraw": PermissionMode.GOVERNED_WRITE,
    "cruxible_proposal_activate": PermissionMode.GRAPH_WRITE,
    # Line inbox dispositions are governed writes.
    "cruxible_inbox_ack": PermissionMode.GOVERNED_WRITE,
    "cruxible_inbox_dismiss": PermissionMode.GOVERNED_WRITE,
    "cruxible_whoami": PermissionMode.READ_ONLY,
    "cruxible_server_info": PermissionMode.READ_ONLY,
}

# HTTP/CLI operations that share the same runtime boundary without being MCP tools.
RUNTIME_OPERATION_PERMISSIONS: dict[str, PermissionMode] = {
    # Capture and Document bodies are read at the instance's read tier (C14); a
    # restricted CaptureKind's bytes additionally need cruxible_body_read_restricted,
    # re-checked per Capture in the service once its kind resolves.
    "cruxible_next_force_release": PermissionMode.ADMIN,
    "cruxible_work_lease_policy": PermissionMode.ADMIN,
    "cruxible_capture_read": PermissionMode.READ_ONLY,
    # Erasing a retained body cannot be undone: the reviewing tier, never a
    # propose-only agent (the contract's own erasure rule is the authority).
    "cruxible_capture_erase": PermissionMode.GRAPH_WRITE,
    "cruxible_provider_list": PermissionMode.READ_ONLY,
    "cruxible_provider_install": PermissionMode.ADMIN,
    "cruxible_provider_retire": PermissionMode.ADMIN,
    "cruxible_provider_move": PermissionMode.GOVERNED_WRITE,
    # Kit builds can preview an automation template as an authoring principal.
    "cruxible_kit_build": PermissionMode.GOVERNED_WRITE,
    "cruxible_kit_status": PermissionMode.READ_ONLY,
    "cruxible_kit_add": PermissionMode.GOVERNED_WRITE,
    "cruxible_kit_remove": PermissionMode.GOVERNED_WRITE,
    "cruxible_proposal_approve_prepare": PermissionMode.READ_ONLY,
    "cruxible_files_check": PermissionMode.READ_ONLY,
    "cruxible_query_spec": PermissionMode.READ_ONLY,
    "cruxible_procedure_run": PermissionMode.READ_ONLY,
    "cruxible_procedure_readings": PermissionMode.READ_ONLY,
    "cruxible_line_enable": PermissionMode.GOVERNED_WRITE,
    "cruxible_line_disable": PermissionMode.GOVERNED_WRITE,
    # Its tier is a read (dry run); enqueueing re-checks governed write.
    "cruxible_line_evaluate": PermissionMode.READ_ONLY,
    # Runs that can propose or settle additionally require GOVERNED_WRITE,
    # decided per target at the served boundary and in the service.
    "cruxible_line_dispatch": PermissionMode.READ_ONLY,
    "cruxible_line_run": PermissionMode.READ_ONLY,
    # A Runbook run gates each step as its own Line run or action fire does.
    "cruxible_runbook_run": PermissionMode.READ_ONLY,
    "cruxible_runbook_preview": PermissionMode.READ_ONLY,
    "cruxible_events": PermissionMode.READ_ONLY,
    "cruxible_inbox_list": PermissionMode.READ_ONLY,
    "cruxible_inbox_get": PermissionMode.READ_ONLY,
    "cruxible_inbox_link": PermissionMode.GOVERNED_WRITE,
    "cruxible_since": PermissionMode.READ_ONLY,
    "cruxible_duplicates": PermissionMode.READ_ONLY,
    "cruxible_audit": PermissionMode.READ_ONLY,
    "cruxible_floor_export": PermissionMode.READ_ONLY,
    # The vocabulary file: export writes the workspace file (no state) and plan
    # previews write-free; apply submits an ordinary change set.
    "cruxible_vocabulary_export": PermissionMode.READ_ONLY,
    "cruxible_vocabulary_plan": PermissionMode.READ_ONLY,
    "cruxible_vocabulary_apply": PermissionMode.GOVERNED_WRITE,
    "cruxible_coverage_resolve": PermissionMode.READ_ONLY,
    "cruxible_files_compile": PermissionMode.READ_ONLY,
    # Serves only the console's read routes, forwarded to the daemon.
    "cruxible_console": PermissionMode.READ_ONLY,
    "cruxible_body_store": PermissionMode.GOVERNED_WRITE,
    "cruxible_document_propose": PermissionMode.GOVERNED_WRITE,
    "cruxible_files_propose": PermissionMode.GOVERNED_WRITE,
    "cruxible_init": PermissionMode.ADMIN,
    "cruxible_set": PermissionMode.GOVERNED_WRITE,
    "cruxible_retire": PermissionMode.GOVERNED_WRITE,
    "cruxible_link": PermissionMode.GOVERNED_WRITE,
    "cruxible_prediction_list": PermissionMode.READ_ONLY,
    "cruxible_prediction_propose": PermissionMode.GOVERNED_WRITE,
    "cruxible_prediction_settle": PermissionMode.GOVERNED_WRITE,
    "cruxible_procedure_dispose": PermissionMode.GOVERNED_WRITE,
    "cruxible_procedure_measure": PermissionMode.GOVERNED_WRITE,
    "cruxible_block_repin": PermissionMode.GOVERNED_WRITE,
    "cruxible_block_sync": PermissionMode.READ_ONLY,
    "cruxible_block_detach": PermissionMode.GOVERNED_WRITE,
    "cruxible_block_depublish": PermissionMode.GOVERNED_WRITE,
    "cruxible_claim_type_migrate": PermissionMode.GOVERNED_WRITE,
    "cruxible_claim_attest": PermissionMode.GOVERNED_WRITE,
    "cruxible_proposal_readmit": PermissionMode.GOVERNED_WRITE,
    "cruxible_proposal_reject": PermissionMode.GRAPH_WRITE,
    "cruxible_proposal_approve_submit": PermissionMode.GRAPH_WRITE,
    "cruxible_compiler_upgrade": PermissionMode.ADMIN,
    "cruxible_principal_propose": PermissionMode.ADMIN,
    # Reading a restricted CaptureKind's bytes and body-derived metadata (C14).
    # Not a tool: every body-reading surface consults it per Capture.
    "cruxible_body_read_restricted": PermissionMode.GOVERNED_WRITE,
    "cruxible_action_run": PermissionMode.GOVERNED_WRITE,
    "cruxible_host_create": PermissionMode.ADMIN,
    "cruxible_host_workspace_detach": PermissionMode.ADMIN,
    "cruxible_host_workspace_attach": PermissionMode.ADMIN,
    "cruxible_block_declare": PermissionMode.GOVERNED_WRITE,
    "cruxible_block_observe": PermissionMode.GOVERNED_WRITE,
    "cruxible_workspace_floor_delivery": PermissionMode.ADMIN,
    "cruxible_floor_deliver_now": PermissionMode.READ_ONLY,
    "cruxible_instance_decommission": PermissionMode.ADMIN,
    "cruxible_instance_rebuild_next": PermissionMode.ADMIN,
    "cruxible_host_workspace_registration": PermissionMode.READ_ONLY,
    "cruxible_host_show": PermissionMode.READ_ONLY,
    "cruxible_read": PermissionMode.READ_ONLY,
    "cruxible_repin": PermissionMode.GOVERNED_WRITE,
    "cruxible_propose": PermissionMode.GOVERNED_WRITE,
    "cruxible_body_read": PermissionMode.READ_ONLY,
    "cruxible_ledger_set_mirror": PermissionMode.ADMIN,
    "cruxible_ledger_publish": PermissionMode.GOVERNED_WRITE,
    "cruxible_principal_change": PermissionMode.ADMIN,
    "cruxible_runtime_credentials": PermissionMode.ADMIN,
    "cruxible_server_restart": PermissionMode.ADMIN,
    "cruxible_server_stop": PermissionMode.ADMIN,
}

PERMISSION_REQUIREMENTS: dict[str, PermissionMode] = {
    **TOOL_PERMISSIONS,
    **RUNTIME_OPERATION_PERMISSIONS,
}


# ---------------------------------------------------------------------------
# Cached state
# ---------------------------------------------------------------------------

_cached_mode: PermissionMode | None = None

# Per-request narrowing (for authenticated/cloud multi-tenant use)
_request_mode: contextvars.ContextVar[PermissionMode | None] = contextvars.ContextVar(
    "cruxible_permission_mode", default=None
)
_request_instance_scope: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "cruxible_instance_scope", default=None
)
_requested_ceiling: contextvars.ContextVar[PermissionMode | None] = contextvars.ContextVar(
    "cruxible_requested_ceiling", default=None
)


# ---------------------------------------------------------------------------
# Initialization and caching
# ---------------------------------------------------------------------------


def _default_read_only_opt_in() -> bool:
    """Return whether the unauth default should be READ_ONLY instead of ADMIN.

    Opt-in via ``CRUXIBLE_DEFAULT_READ_ONLY`` (off by default to preserve the
    local-UX ADMIN default). Only consulted when ``CRUXIBLE_MODE`` is unset; an
    explicit ``CRUXIBLE_MODE`` always wins.
    """
    raw = os.environ.get("CRUXIBLE_DEFAULT_READ_ONLY")
    return (raw or "").strip().lower() in {"1", "true", "yes", "on"}


def init_permissions(mode: PermissionMode | None = None) -> PermissionMode:
    """Read ``CRUXIBLE_MODE`` once and cache the process capability ceiling.

    The first call fixes the ceiling for the process lifetime. Repeating the
    call with the same resolved mode is harmless; attempting to change it
    fails closed. ``reset_permissions`` exists only for isolated tests that
    model fresh processes.

    Args:
        mode: Override for testing. If provided, skips env var lookup.

    Returns:
        The resolved :class:`PermissionMode`.

    Raises:
        ConfigError: If the env var contains an invalid value.
    """
    global _cached_mode

    if mode is not None:
        resolved_mode = mode
    else:
        raw = os.environ.get("CRUXIBLE_MODE")
        if raw is None:
            # Default when CRUXIBLE_MODE is unset.
            #
            # The unauthenticated default deliberately stays ADMIN (audit #4):
            # every local `cruxible` write, dogfooding session, and demo runs
            # auth-off and relies on ADMIN by default. Flipping the default to
            # READ_ONLY would break local writes out of the box — an adoption
            # regression the project is explicitly optimizing against.
            #
            # The real browser-originated threat (a malicious webpage / DNS
            # rebinding hitting the loopback daemon) is closed at the HTTP edge by
            # the Origin allowlist in server.auth, NOT by lowering this default;
            # programmatic CLI/SDK clients are unaffected by that gate.
            #
            # Operators who want a least-privilege default WITHOUT setting
            # CRUXIBLE_MODE explicitly can opt in via CRUXIBLE_DEFAULT_READ_ONLY;
            # it defaults off so the local-UX default remains ADMIN.
            if _default_read_only_opt_in():
                resolved_mode = PermissionMode.READ_ONLY
            else:
                resolved_mode = PermissionMode.ADMIN
        else:
            resolved = _MODE_NAMES.get(raw.lower())
            if resolved is None:
                valid = ", ".join(sorted(_MODE_NAMES))
                raise ConfigError(f"Invalid CRUXIBLE_MODE='{raw}'. Valid values: {valid}")
            resolved_mode = resolved

    if _cached_mode is not None:
        if resolved_mode != _cached_mode:
            raise ConfigError(
                "CRUXIBLE_MODE is immutable after permission initialization "
                f"(initialized={_cached_mode.name.lower()}, "
                f"requested={resolved_mode.name.lower()})"
            )
        return _cached_mode

    _cached_mode = resolved_mode
    return _cached_mode


def get_capability_ceiling() -> PermissionMode:
    """Return the immutable process capability ceiling."""
    global _cached_mode
    if _cached_mode is None:
        init_permissions()
    assert _cached_mode is not None
    return _cached_mode


def clamp_to_capability_ceiling(mode: PermissionMode) -> PermissionMode:
    """Intersect a requested permission tier with the process ceiling."""
    return min(mode, get_capability_ceiling())


def get_current_mode() -> PermissionMode:
    """Return the active permission mode clamped to the process ceiling.

    Anonymous/local calls receive exactly the initialized process mode. A
    request-scoped credential or relayed mode can only narrow that mode.
    """
    ceiling = get_capability_ceiling()
    request = _request_mode.get()
    if request is not None:
        return clamp_to_capability_ceiling(request)
    return ceiling


def reset_permissions() -> None:
    """Clear cached mode and request scope. Used for test isolation."""
    global _cached_mode
    _cached_mode = None
    _request_mode.set(None)
    _request_instance_scope.set(None)


@contextmanager
def request_permission_scope(mode: PermissionMode) -> Iterator[None]:
    """Temporarily narrow the permission mode for the current context.

    ``get_current_mode`` clamps this value to the process ceiling. Uses
    token-based reset so nested scopes restore correctly.
    """
    token = _request_mode.set(mode)
    try:
        yield
    finally:
        _request_mode.reset(token)


@contextmanager
def request_ceiling_scope(mode: PermissionMode | None) -> Iterator[None]:
    """Record the ceiling the client explicitly asked for, for the current request.

    Distinct from the effective mode: a ceiling at or above the request's own
    tier changes nothing now, but what it asked for is kept by whatever outlives
    the request (a Line's enablement), so it still binds once the daemon or
    credential tier rises.
    """
    token = _requested_ceiling.set(mode)
    try:
        yield
    finally:
        _requested_ceiling.reset(token)


def get_requested_ceiling() -> PermissionMode | None:
    """The ceiling this request's client explicitly asked for, if any."""

    return _requested_ceiling.get()


@contextmanager
def request_instance_scope(instance_id: str | None) -> Iterator[None]:
    """Temporarily bind an instance scope for the current request."""
    token = _request_instance_scope.set(instance_id)
    try:
        yield
    finally:
        _request_instance_scope.reset(token)


def current_request_instance_scope() -> str | None:
    """Return the active credential's instance boundary, if it has one."""

    return _request_instance_scope.get()


# ---------------------------------------------------------------------------
# Permission check
# ---------------------------------------------------------------------------


def check_permission(
    tool_name: str,
    *,
    instance_id: str | None = None,
    enforce_instance_scope: bool = True,
    required_override: PermissionMode | None = None,
    audit_success: bool = True,
) -> None:
    """Check whether the current mode permits calling *tool_name*.

    Args:
        tool_name: The operation or tool being called.
        instance_id: Optional instance ID for audit logging and scope enforcement.
        enforce_instance_scope: Whether to reject when request credentials are scoped
            to a different instance.
        required_override: Replace the static tool->tier requirement for this call.
            Temporarily retained for unserved donor transitions whose reviewed
            adjudication act has a stricter tier than their recording path. The
            operation must still exist in the static permission map.
        audit_success: Emit the ``mutation_allowed`` audit record on success. Set
            False ONLY for a pre-gate whose caller immediately re-checks (and
            audits) the same tool at its final computed requirement, so each
            mutation yields exactly one authoritative success record. Denials
            and scope violations are always logged regardless.

    Raises:
        PermissionDeniedError: If the current mode is insufficient.
    """
    current = get_current_mode()
    ceiling = get_capability_ceiling()
    if tool_name not in PERMISSION_REQUIREMENTS:
        raise ConfigError(f"Tool '{tool_name}' has no entry in permission requirements")
    effective = (
        required_override if required_override is not None else PERMISSION_REQUIREMENTS[tool_name]
    )

    if current < effective:
        ceiling_mode = ceiling.name if ceiling < effective else None
        _log.warning(
            "permission_denied",
            tool=tool_name,
            mode=current.name,
            required=effective.name,
            capability_ceiling=ceiling.name,
            instance_id=instance_id,
        )
        raise PermissionDeniedError(
            tool_name,
            current.name,
            effective.name,
            ceiling_mode=ceiling_mode,
        )

    credential_scope = _request_instance_scope.get()
    if (
        enforce_instance_scope
        and credential_scope is not None
        and instance_id is not None
        and instance_id != credential_scope
    ):
        _log.warning(
            "instance_scope_denied",
            tool=tool_name,
            instance_id=instance_id,
            credential_scope=credential_scope,
        )
        raise InstanceScopeError(instance_id, credential_scope)

    # Audit log for mutations
    if audit_success and effective >= PermissionMode.GOVERNED_WRITE:
        _log.info(
            "mutation_allowed",
            tool=tool_name,
            mode=current.name,
            instance_id=instance_id,
        )


def changes_instance_policy(candidate: CandidateRecord) -> bool:
    """Live transport authority for policies, independent of historical law evidence."""
    from cruxible_client.contracts.approval_policy import APPROVAL_POLICY_PATH
    from cruxible_client.contracts.procedure_runtime_policy import PROCEDURE_RUNTIME_POLICY_PATH

    return any(
        member.path in (APPROVAL_POLICY_PATH, PROCEDURE_RUNTIME_POLICY_PATH)
        for member in candidate.members
    )


def check_policy_change(
    operation: str, *, instance_id: str, candidate: CandidateRecord | None
) -> None:
    """Require ADMIN before readmitting or activating either singleton policy."""
    if candidate is not None and changes_instance_policy(candidate):
        check_permission(operation, instance_id=instance_id, required_override=PermissionMode.ADMIN)


def require_unscoped_operator(operation: str) -> None:
    """Require an unscoped operator credential for a daemon-wide operation.

    Some operations act on the whole shared daemon rather than a single instance
    (re-exec/restart and global server metadata). On a shared multi-tenant daemon,
    an *instance-scoped* ADMIN
    credential — one bound to a single tenant's instance — must not be able to
    perform these daemon-wide operations: that is a cross-tenant escalation
    (e.g. one tenant restarting the daemon hosting every tenant, a DoS).

    Authorization rule, expressed against the request-scoped credential binding:

    * No bound scope (``None``) → ALLOW. This covers two legitimate cases that
      are indistinguishable to the runtime and both safe here:
        - auth-off / single-tenant local daemon (no credential context at all);
        - an unscoped operator / bootstrap credential (the bootstrap secret
          presents with ``instance_scope=None``).
    * A bound instance scope (any non-``None`` value) → REJECT. Every persisted
      runtime credential is bound to exactly one instance, so a non-``None`` scope
      is always an instance-scoped credential reaching for a daemon-wide lever.

    This is intentionally *additive* to :func:`check_permission`: callers still run
    the ADMIN tier check; this adds the scope-boundary gate that the tier check
    cannot express because these operations carry no ``instance_id`` to compare.

    Args:
        operation: Operation label used for the audit log and the denial message.

    Raises:
        InstanceScopeError: If the request presents an instance-scoped credential.
    """
    credential_scope = _request_instance_scope.get()
    if credential_scope is not None:
        _log.warning(
            "daemon_operation_scope_denied",
            operation=operation,
            credential_scope=credential_scope,
        )
        raise DaemonOperationScopeError(operation, credential_scope)


# ---------------------------------------------------------------------------
# Startup validation
# ---------------------------------------------------------------------------


def validate_tool_permissions(registered_tools: list[str]) -> None:
    """Enforce exact set equality between registered tools and permission map.

    Args:
        registered_tools: Tool names registered on the FastMCP server.

    Raises:
        ConfigError: If there are ungated tools or stale permission entries.
    """
    registered = set(registered_tools)
    permitted = set(TOOL_PERMISSIONS.keys())

    ungated = registered - permitted
    stale = permitted - registered

    errors: list[str] = []
    if ungated:
        errors.append(f"Tools registered without permission entry: {sorted(ungated)}")
    if stale:
        errors.append(f"Permission entries without registered tool: {sorted(stale)}")

    if errors:
        raise ConfigError("Tool permission validation failed", errors=errors)
