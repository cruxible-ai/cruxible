"""Runtime facade shared by HTTP routes and MCP handlers.

This module is intentionally independent of the legacy graph/config runtime.
Public surfaces translate transport contracts here, then delegate to the
typed Cruxible services.
"""

from __future__ import annotations

import base64
import json
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar, cast

from pydantic import TypeAdapter, ValidationError

from cruxible_client import contracts
from cruxible_client.contracts.attestation_evidence import (
    ClaimAttestationEvidenceRequest,
    ClaimAttestationEvidenceResult,
)
from cruxible_client.contracts.attestations import AnyApprovalAttestation
from cruxible_client.contracts.authoring_landing import AuthoringAccept
from cruxible_client.contracts.backlinks import BacklinksRequest, BacklinksResult
from cruxible_client.contracts.candidates import canonical_candidate_timestamp
from cruxible_client.contracts.capture_erasure import CaptureEraseRequest, CaptureEraseResult
from cruxible_client.contracts.capture_reads import CaptureRead, CaptureReadRequest
from cruxible_client.contracts.claim_attestations import (
    ClaimAttestationAppendRequest,
    ClaimAttestationAppendResult,
)
from cruxible_client.contracts.claim_reads import (
    ClaimBackingsRequest,
    ClaimBackingsResult,
    ClaimReadBatchRequest,
    ClaimReadBatchResult,
)
from cruxible_client.contracts.codes import normalize_code
from cruxible_client.contracts.declared_blocks import ProjectionBlockStampAny
from cruxible_client.contracts.documents import DocumentShell
from cruxible_client.contracts.duplicates import DuplicatesAuditRequest, DuplicatesAuditResult
from cruxible_client.contracts.errors import (
    BootstrapError,
)
from cruxible_client.contracts.file_catalog import FileCompilationBundle
from cruxible_client.contracts.floor import FloorDelta
from cruxible_client.contracts.get_reads import (
    GetBatchRequest,
    GetBatchResult,
    GetRequest,
    GetResult,
)
from cruxible_client.contracts.kits import (
    KitAddRequest,
    KitBuildRequest,
    KitBuildResult,
    KitChangeResult,
    KitRemoveRequest,
    KitStatus,
)
from cruxible_client.contracts.ledger_mirror import LedgerMirrorUnset
from cruxible_client.contracts.orient import (
    ORIENT_DEFAULT_LIMIT,
    OrientResult,
    OrientSection,
    OrientSurface,
)
from cruxible_client.contracts.predictions import (
    PredictRequest,
    PredictResult,
    SettleRequest,
    SettleResult,
)
from cruxible_client.contracts.primitives import new_id
from cruxible_client.contracts.principals import AuthoringRefusal
from cruxible_client.contracts.procedures.artifacts import procedure_path
from cruxible_client.contracts.provider_installation import (
    ProviderCatalog,
    ProviderInstallRequest,
    ProviderInstallResult,
    ProviderMoveRequest,
    ProviderMoveResult,
    ProviderRetireRequest,
    ProviderRetireResult,
)
from cruxible_client.contracts.query.definitions import query_definition_path
from cruxible_client.contracts.repairs import RepairOperation
from cruxible_client.contracts.repin import RepinOutcome, RepinRequest
from cruxible_client.contracts.runbooks import RunbookPreview, RunbookRunRequest, RunbookRunResult
from cruxible_client.contracts.sources import (
    SourceCaptureAdmissionRequest,
    SourceCaptureAdmissionResult,
    SourceClass,
    SourceListResponse,
)
from cruxible_client.contracts.temporal import format_datetime, utc_now
from cruxible_client.contracts.types import (
    CompilerCoordinate,
    GitObjectFormat,
    OperatingProfile,
    PrincipalRecord,
)
from cruxible_client.contracts.uploads import (
    CaptureUploadCompleteRequest,
    CaptureUploadCompleteResult,
    CaptureUploadOpenRequest,
    CaptureUploadSession,
)
from cruxible_client.contracts.validation_messages import validation_lines
from cruxible_client.contracts.write import (
    WriteOutcome,
    WriteRequest,
)
from cruxible_core.claims.claim_type_migrations import (
    ClaimTypeMigrationRequest,
    ClaimTypeMigrationResult,
    service_migrate_claim_type,
)
from cruxible_core.coverage.adapter import WorkingSourceObservation
from cruxible_core.coverage.contracts import CoverageCardBudget
from cruxible_core.coverage.indexes import CoverageScanBudget
from cruxible_core.documents.workspace_file import WorkspaceFileReader, WorkspaceFileReadRefused
from cruxible_core.errors import (
    AuthenticationError,
    ConfigError,
    DataValidationError,
    PrincipalRefusedError,
)
from cruxible_core.exhaust.consumption import (
    ConsumptionContextV1,
    ConsumptionOperation,
    consumption_artifacts_for_dependency_closure,
    consumption_artifacts_for_paths,
    consumption_receipts_enabled,
    note_consumption_unobserved,
    record_consumption,
)
from cruxible_core.exhaust.events import InstanceEventRing, emit_event
from cruxible_core.governance.actor_context import GovernedActorContext
from cruxible_core.indexes.projection import AcceptedCoordinate, AcceptedProjectionCoordinate
from cruxible_core.ledger.ledger_mirror import LedgerMirrorStateV1, mirror_destination
from cruxible_core.proposals.proposals import AuthenticatedActor
from cruxible_core.providers.provider_process_leases import ProviderLocalRuntimeRefused
from cruxible_core.runtime.execution_policy import (
    effective_allowed_provider_builds,
    enforce_customer_code_execution_supported,
)
from cruxible_core.runtime.host_api import attach_workspace, attachable_workspace
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.runtime.permissions import (
    PERMISSION_REQUIREMENTS,
    PermissionMode,
    check_permission,
    current_request_instance_scope,
    get_capability_ceiling,
    get_current_mode,
)
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from cruxible_core.server.actor_identity import local_operator_actor_context
from cruxible_core.server.auth import (
    ResolvedAuthContext,
    get_current_auth_context,
    set_current_operation_id,
)
from cruxible_core.server.config import is_server_auth_enabled
from cruxible_core.server.registry import get_registry
from cruxible_core.service.authoring.documents import (
    ActivationReceipt as ServiceActivationReceipt,
)
from cruxible_core.service.authoring.documents import (
    ProposalInspection as ServiceProposalInspection,
)
from cruxible_core.service.authoring.documents import (
    service_activate_playbill_proposal,
    service_propose_daemon_key_rotation,
    service_propose_playbill_document,
    service_propose_playbill_principal_change,
    service_store_playbill_body,
    service_submit_playbill_approval,
)
from cruxible_core.service.authoring.landing import (
    land_direct_proposal,
)
from cruxible_core.service.authoring.projection_sync import (
    service_read_playbill_block_sync_backing,
)
from cruxible_core.service.authoring.repin import service_playbill_repin
from cruxible_core.service.authoring.write_verbs import WriteCaller, service_playbill_write
from cruxible_core.service.change_preview import (
    change_entry,
    change_scope,
    full_coordinate,
    state_change_scope,
)
from cruxible_core.service.claims.claim_reads import (
    service_read_claim_backings,
    service_read_claim_batch,
)
from cruxible_core.service.discovery.audit import (
    PlaybillAuditRequestV1,
    service_playbill_audit,
    validate_playbill_audit_request,
)
from cruxible_core.service.discovery.block_observations import (
    PlaybillBlockObserveRequestV1,
    service_observe_playbill_blocks,
    validate_playbill_block_observe_request,
)
from cruxible_core.service.discovery.compact_query import service_playbill_query
from cruxible_core.service.discovery.coverage import (
    coverage_access_profile,
    coverage_claim_lines,
    service_resolve_playbill_coverage,
)
from cruxible_core.service.discovery.next import (
    NextRequest,
    service_playbill_next,
    validate_playbill_next_request,
)
from cruxible_core.service.discovery.orient import OrientCaller, service_playbill_orient
from cruxible_core.service.discovery.since import (
    service_playbill_since,
    validate_playbill_since_request,
)
from cruxible_core.service.discovery.sql_read import service_playbill_sql
from cruxible_core.service.discovery.work_leases import service_work_lease
from cruxible_core.service.evidence.capture_erasure import service_erase_capture
from cruxible_core.service.evidence.capture_reads import service_read_playbill_capture
from cruxible_core.service.evidence.claim_attestations import (
    service_append_claim_attestation,
    service_prepare_claim_attestation_evidence,
)
from cruxible_core.service.evidence.file_catalog import (
    service_check_playbill_file_bundle,
    service_playbill_file_context,
    service_propose_playbill_file_bundle,
)
from cruxible_core.service.floor.floor import MANIFEST_PATH, service_export_playbill_floor
from cruxible_core.service.floor.floor_delta import service_playbill_floor_delta
from cruxible_core.service.identity import credential_unbound_refusal, principal_refusal
from cruxible_core.service.kits import (
    service_add_kit,
    service_build_kit,
    service_kit_status,
    service_remove_kit,
)
from cruxible_core.service.procedures.measurements import (
    service_list_playbill_procedure_readings,
    service_measure_playbill_procedure,
)
from cruxible_core.service.procedures.predictions import (
    service_predict_playbill,
    service_settle_playbill_prediction,
)
from cruxible_core.service.procedures.procedure_runs import (
    LineRunNotAccepted,
    LineRunRequest,
    ProcedureNotFound,
    ProcedureReadinessRequestV1,
    ProcedureRetired,
    ProcedureRunRequest,
    line_run_target_rung,
    procedure_run_target_rung,
    run_permission_rung,
    service_playbill_procedure_readiness,
    service_run_playbill_line,
    service_run_playbill_procedure,
)
from cruxible_core.service.procedures.provider_builds import (
    service_move_provider,
    service_retire_provider,
)
from cruxible_core.service.procedures.provider_installation import (
    ExpectedProviderBuild,
    service_install_provider,
    service_provider_catalog,
)
from cruxible_core.service.proposals.proposals import (
    ProposalInventoryStatus,
    WhoAmIActorIdSource,
    service_list_playbill_proposals,
    service_playbill_whoami,
    service_readmit_playbill_proposal,
    service_reject_playbill_proposal,
    service_resolve_playbill_proposal_selector,
    service_withdraw_playbill_proposal,
)
from cruxible_core.service.proposals.publications import (
    service_declare_playbill_block,
    service_depublish_playbill_block,
)
from cruxible_core.service.proposals.review import (
    service_prepare_playbill_approval,
    service_review_playbill_proposal,
)
from cruxible_core.service.uploads import CaptureUploadRefused, check_upload_procedure
from cruxible_core.storage.cas import BodyAccessContext

if TYPE_CHECKING:  # pragma: no cover - typing only
    from cruxible_client.contracts.triggers import InternalActionSpec
    from cruxible_core.runtime.playbill_manager import PlaybillInstanceManager
    from cruxible_core.service.discovery.operational_viewer import OperationalViewer

_ProposalResultT = TypeVar("_ProposalResultT")


def _proposal_validation_boundary(
    family: str,
    operation: Callable[[], _ProposalResultT],
) -> _ProposalResultT:
    """Map any residual Pydantic proposal-ref failure to the typed HTTP 400 family."""

    try:
        return operation()
    except ValidationError as exc:
        raise DataValidationError(
            f"Cruxible {family} proposal reference is invalid",
            errors=validation_lines(exc),
        ) from exc


_CLAIM_TYPE_MIGRATION_RESPONSE: TypeAdapter[contracts.ClaimTypeMigrationResponse] = TypeAdapter(
    contracts.ClaimTypeMigrationResponse
)


def _credential_actor_context() -> GovernedActorContext | None:
    """The request's principal: a credential's, or an auth-off daemon's claim."""

    auth_context = get_current_auth_context()
    if auth_context is None or auth_context.principal_id is None:
        return None
    try:
        return GovernedActorContext(
            actor_type="service_account",
            actor_id=auth_context.principal_id,
            org_id=auth_context.instance_scope or "local",
            operation_id=new_id("op", length=16, separator="_"),
            timestamp=utc_now(),
        )
    except ValidationError as exc:
        raise ConfigError("hosted governed actor context is required") from exc


def _actor_context() -> GovernedActorContext | None:
    actor = _credential_actor_context()
    if actor is None and not is_server_auth_enabled():
        actor = local_operator_actor_context()
    if actor is not None:
        set_current_operation_id(actor.operation_id)
    return actor


def _unbound_credential() -> ResolvedAuthContext | None:
    """The request's credential when it acts as no principal, else None."""

    auth_context = get_current_auth_context()
    if (
        auth_context is not None
        and auth_context.credential_type == "runtime_credential"
        and auth_context.principal_id is None
    ):
        return auth_context
    return None


def _write_actor_context(instance_id: str) -> GovernedActorContext | None:
    """The request's actor at a write boundary, refused if its claim cannot write here.

    A configured principal ID (an auth-off daemon's claim) must name a registered,
    active principal before it writes; reads stay open, so an agent can read
    while its registration awaits activation. A bearer credential's principal is
    checked when the credential authenticates. A bearer credential bound to no
    principal is refused here with ``credential_unbound`` and its mint repair, so
    every write door gives the same typed refusal rather than a generic
    authentication error.
    """

    actor = _actor_context()
    if actor is None:
        unbound = _unbound_credential()
        if unbound is not None:
            raise credential_unbound_refusal(
                credential_id=unbound.credential_id, credential_label=unbound.credential_label
            )
    auth_context = get_current_auth_context()
    if (
        actor is not None
        and auth_context is not None
        and auth_context.credential_type == "principal_claim"
    ):
        try:
            instance = get_playbill_manager().get(instance_id)
        except BootstrapError:
            # No registry exists before init; init checks the owner it names.
            return actor
        refusal = principal_refusal(instance, actor.actor_id, configured=True)
        if refusal is not None:
            raise refusal
    return actor


def _actor_id(instance_id: str) -> str:
    """Use credential-derived request identity at every Cruxible write boundary."""

    actor = _write_actor_context(instance_id)
    if actor is None:
        raise AuthenticationError("Cruxible writes require an authenticated actor identity")
    return actor.actor_id


def _attributed_actor(instance_id: str, act: str = "Cruxible writes") -> GovernedActorContext:
    """The actor of a write whose record names who did it: a registered principal.

    Proposal acts (approve, activate, reject, withdraw, readmit), Capture
    erasure, attestations, predictions and their settlement, instance
    decommission and next rebuild, provider and kit operations, compiler and
    principal proposals, measurements and dispositions, inbox dispositions,
    projection block declarations and observations, and every run a caller
    starts (Procedure, Line, Runbook, internal action) record who did it. An
    auth-off request that names no principal acts as the implicit local
    operator (``operator``), which is not a principal: it is refused with the
    same ``cruxible.identity.principal_unconfigured`` refusal and repair
    authoring and ``whoami`` give it, so no record names a non-principal. A
    principal registered under the name ``operator`` is an ordinary principal
    and passes. ``init``, Line enable and disable, and Capture uploads stay
    open to the local operator; writes that record no actor use
    ``_require_writer``.
    """

    actor = _write_actor_context(instance_id)
    if actor is None:
        raise AuthenticationError(f"{act} requires an authenticated actor identity")
    if _credential_actor_context() is None:
        # Only the implicit local operator reaches here: a claimed principal and
        # a bearer credential's principal were checked on the way in.
        refusal = principal_refusal(
            get_playbill_manager().get(instance_id), actor.actor_id, configured=False
        )
        if refusal is not None:
            raise refusal
    return actor


def _attributed_actor_id(instance_id: str) -> str:
    return _attributed_actor(instance_id).actor_id


def _governed_actor_id(instance_id: str) -> str:
    """The actor of a governed act on a proposal; see ``_attributed_actor``."""

    return _attributed_actor_id(instance_id)


def _require_writer(instance_id: str) -> None:
    """The write boundary for an instance mutation that records no actor.

    Every instance mutation passes the same principal refusal as an attributed
    write -- an unbound credential or an unregistered claim is refused -- before
    it has any side effect. The architecture guardrail
    ``test_every_instance_write_passes_the_principal_boundary`` holds new writes
    to it.
    """

    _actor_id(instance_id)


def _access(instance_id: str, *, include_body: bool) -> BodyAccessContext:
    """The caller's body access: bodies at the read tier, restricted kinds by key (C14).

    ``can_read_restricted`` is decided here, from the caller's tier and scope,
    and re-checked by every service per Capture once that Capture's kind
    resolves: a restricted kind's bytes need ``cruxible_body_read_restricted``.
    """

    actor = _actor_context()
    principal_id = "anonymous" if actor is None else actor.actor_id
    if include_body:
        check_permission("cruxible_body_read", instance_id=instance_id)
    return BodyAccessContext(
        principal_id=principal_id,
        can_read_body=include_body,
        can_read_restricted=include_body
        and _permits("cruxible_body_read_restricted", instance_id=instance_id),
    )


def _consumption_context() -> ConsumptionContextV1 | None:
    actor = _actor_context()
    if actor is None:
        return None
    return ConsumptionContextV1(
        actor_context=actor,
        access_profile_id=coverage_access_profile().profile_id,
    )


def _record_consumed_paths(
    instance_id: str,
    *,
    operation: ConsumptionOperation,
    coordinate: AcceptedCoordinate,
    paths: tuple[str, ...],
) -> None:
    if not consumption_receipts_enabled():
        # Nothing is recorded, so the served paths are not read again; an
        # instance that was observing is marked unobserved, once per process.
        note_consumption_unobserved(
            get_playbill_manager().get(instance_id),
            context=_consumption_context(),
            coordinate=coordinate,
        )
        return
    instance = get_playbill_manager().get(instance_id)
    record_consumption(
        instance,
        context=_consumption_context(),
        operation=operation,
        coordinate=coordinate,
        # One receipt names exactly the paths it served: read those, not the
        # whole generation.
        artifacts=consumption_artifacts_for_paths(
            instance.blobs_at(coordinate.git_oid, paths),
            paths,
        ),
    )


def playbill_init(
    instance_id: str,
    *,
    principals: tuple[PrincipalRecord, ...],
    operating_profile: OperatingProfile = "local",
    require_independent_approval: bool = False,
    workspace_root: str | None = None,
    workspace_attachment_authorized: bool = False,
    git_object_format: GitObjectFormat | None = None,
    mirror_url: str | None = None,
) -> contracts.InitResult:
    check_permission("cruxible_init", instance_id=instance_id)
    if mirror_url is not None:
        # Validated before any state exists. A malformed remote is the operator's
        # typo, and finding it after bootstrap would leave a live instance whose
        # only repair is a verb they have not been told about yet.
        mirror_destination(mirror_url, state_root=get_registry().state_root)
    # An unbound operator credential (the bootstrap claim) designates the owner:
    # it is the operator, and it acts as no principal. Every other caller must
    # itself be one of the owners it names.
    operator_designates = _unbound_credential() is not None
    actor_id = None if operator_designates else _actor_id(instance_id)
    if not principals:
        raise BootstrapError("bootstrap requires at least one client principal")
    ordinary = {
        item.principal_id
        for item in principals
        if item.status == "active" and item.kind == "ordinary"
    }
    if actor_id is not None and actor_id not in ordinary:
        owners = ", ".join(sorted(ordinary)) or "none"
        raise PrincipalRefusedError(
            "cruxible.identity.init_owner_mismatch",
            f"init makes the process that runs it an owner, but this process acts as "
            f"{actor_id!r} and the owner principals named are: {owners}; repair: "
            "`cruxible init --principal-id ID --key-dir DIR` makes you the owner "
            "under ID (with daemon auth off no bootstrap secret is needed)",
            repair=RepairOperation(
                operation="cruxible.init",
                arguments={"principal_id": actor_id},
            ),
        )
    registry = get_registry()
    attached_for_init = False
    if workspace_root is not None:
        if not workspace_attachment_authorized:
            raise ConfigError(
                "Workspace attachment requires a caller connected directly through the local "
                "Unix socket"
            )
        attachable_workspace(workspace_root, state_root=registry.state_root)
        record = registry.get(instance_id)
        if record is None:
            raise ConfigError(f"Instance '{instance_id}' is not a governed daemon host")
        # One attach path for a host before or after its init (Q16): an already
        # initialized host is attached in place, never rebuilt.
        attached_for_init = attach_workspace(instance_id, workspace_root) and not (
            Path(record.location).exists()
        )
    try:
        instance = get_playbill_manager().initialize(
            instance_id,
            client_principals=principals,
            operating_profile=operating_profile,
            require_independent_approval=require_independent_approval,
            git_object_format=git_object_format,
        )
    except BaseException:
        if attached_for_init and workspace_root is not None:
            registry.detach_governed_workspace(
                instance_id,
                expected_workspace_root=workspace_root,
            )
        raise
    if mirror_url is not None:
        # Bind the mirror before subsequent governed proposals.
        instance.set_ledger_mirror(mirror_url)
    return contracts.InitResult(
        instance_id=instance_id,
        coordinate=contracts.AcceptedCoordinate.model_validate(
            AcceptedCoordinate.from_internal(instance.accepted_coordinate()).model_dump(mode="json")
        ),
        trust_root=instance.trust_root.model_dump(mode="json"),
        recovery_posture=instance.descriptor.recovery_posture,
        approval_policy_mode=instance.inspect().approval_policy_mode,
        workspace_advertisement=instance.settled_workspace_advertisement(),
        base_kit=_init_base_kit(instance.base_kit_install),
    )


def _init_base_kit(result: KitChangeResult | None) -> contracts.InitBaseKit | None:
    """What creation's base kit add did, for the init result."""

    if result is None or result.status not in {"accepted", "proposed"}:
        return None
    return contracts.InitBaseKit(
        kit_id=result.kit_id,
        version=result.version or "",
        status="accepted" if result.status == "accepted" else "proposed",
        proposal_id=None if result.status == "accepted" else result.proposal_id,
    )


def playbill_instance_decommission(
    instance_id: str,
    *,
    reason: str,
    dry_run: bool | None = None,
    at: str | None = None,
) -> contracts.InstanceDecommissionResult:
    """Stamp the terminal lifecycle state on one instance, deleting nothing.

    Reads keep serving at the accepted coordinate forever; every further
    governed write refuses typed. Archiving or erasing the directory afterwards
    is the operator's own step and no verb performs it. It cannot be undone, so
    it previews by default and commits only with ``at`` (R12).
    """

    check_permission("cruxible_instance_decommission", instance_id=instance_id)
    with change_entry(dry_run, "irreversible"):
        instance = get_playbill_manager().get(instance_id)
        with change_scope(
            instance,
            dry_run=dry_run,
            at=at,
            kind="irreversible",
            operation="cruxible.instance.decommission",
            describe=f"decommissioning instance {instance_id}",
        ) as mode:
            record = instance.decommission(
                reason=reason,
                decommissioned_by=_attributed_actor_id(instance_id),
                confirm_head=mode.confirm_head,
            )
            return contracts.InstanceDecommissionResult(
                status="would_decommission" if mode.previewing else "decommissioned",
                instance_id=instance_id,
                reason=record.reason,
                decommissioned_at=record.decommissioned_at,
                decommissioned_by=record.decommissioned_by,
                coordinate=full_coordinate(instance),
            )


def playbill_instance_rebuild_next(instance_id: str) -> contracts.NextRebuildResult:
    """Drop the next worker's facts and rows and derive them again from nothing.

    The repair for state the worker cannot follow forward (R6). It changes no
    accepted state and no evidence: the tables are derived from the accepted
    tree and the change logs, as on a first start.
    """

    from cruxible_core.consumers.next.facts import FORMAT, rebuild

    check_permission("cruxible_instance_rebuild_next", instance_id=instance_id)
    # Only a registered principal repairs an instance, and the local operator is none.
    _attributed_actor(instance_id, "Rebuilding next")
    instance = get_playbill_manager().get(instance_id)
    rebuilt = rebuild(instance, now=utc_now())
    return contracts.NextRebuildResult(
        instance_id=instance_id,
        coordinate=full_coordinate(instance),
        format=FORMAT,
        claims=rebuilt.claims,
        keys=rebuilt.keys,
        rows=rebuilt.rows,
    )


def _mirror_receipt(
    instance_id: str,
    *,
    url: str,
    state: LedgerMirrorStateV1 | None,
) -> contracts.LedgerMirror:
    """Render the mirror as a reader sees it, with no attempt read as behind."""

    if state is None or state.url != url:
        return contracts.LedgerMirror(
            instance_id=instance_id,
            mirror_url=url,
            status="behind",
            detail="nothing has been published to this remote yet",
        )
    return contracts.LedgerMirror(
        instance_id=instance_id,
        mirror_url=url,
        status=state.status,
        attempted_at=state.attempted_at,
        published_main_oid=state.published_main_oid,
        requested_sequence=state.requested_sequence,
        attempted_sequence=state.attempted_sequence,
        published_sequence=state.published_sequence,
        published_refs=dict(state.published_refs),
        wait_sequence=state.wait_sequence,
        detail=state.detail,
    )


def _would_publish(
    instance: PlaybillInstance, instance_id: str, *, url: str, detail: str
) -> contracts.LedgerMirror:
    return contracts.LedgerMirror(
        instance_id=instance_id,
        mirror_url=url,
        status="would_publish",
        detail=detail,
        coordinate=full_coordinate(instance),
    )


def playbill_ledger_set_mirror(
    instance_id: str,
    *,
    url: str,
    dry_run: bool | None = None,
    at: str | None = None,
) -> contracts.LedgerMirror:
    """Bind the remote and wait boundedly for its initial publication attempt.

    Operational configuration rather than a governed change: it proposes
    nothing, accepts nothing, and moves no coordinate. It is an ADMIN lever all
    the same, because it names where a copy of every accepted byte is sent --
    which cannot be called back, so it previews by default and commits only
    with ``at`` (R12).
    """

    check_permission("cruxible_ledger_set_mirror", instance_id=instance_id)
    mirror_destination(url, state_root=get_registry().state_root)
    with change_entry(dry_run, "irreversible"):
        _require_writer(instance_id)
        instance = get_playbill_manager().get(instance_id)
        with change_scope(
            instance,
            dry_run=dry_run,
            at=at,
            kind="irreversible",
            operation="cruxible.ledger.set-mirror",
            describe=f"binding ledger mirror {url}",
        ) as mode:
            state = instance.set_ledger_mirror(url, confirm_head=mode.confirm_head)
            if mode.previewing:
                return _would_publish(
                    instance,
                    instance_id,
                    url=url,
                    detail="would bind this remote and publish every accepted ref to it now",
                )
        return _mirror_receipt(instance_id, url=instance.ledger_mirror_url() or url, state=state)


def playbill_ledger_clear_mirror(
    instance_id: str,
    *,
    dry_run: bool | None = None,
    at: str | None = None,
) -> contracts.LedgerMirrorCleared:
    """Unbind the mirror so nothing more is published; what was sent stays sent."""

    check_permission("cruxible_ledger_set_mirror", instance_id=instance_id)
    with change_entry(dry_run, "direct"):
        _require_writer(instance_id)
        instance = get_playbill_manager().get(instance_id)
        with change_scope(
            instance,
            dry_run=dry_run,
            at=at,
            kind="direct",
            operation="cruxible.ledger.set-mirror",
            describe="clearing the ledger mirror",
        ) as mode:
            previous = instance.clear_ledger_mirror(confirm_head=mode.confirm_head)
            if previous is None:
                return contracts.LedgerMirrorCleared(
                    instance_id=instance_id, status="already_clear"
                )
            if mode.previewing:
                return contracts.LedgerMirrorCleared(
                    instance_id=instance_id,
                    status="would_clear",
                    previous_mirror_url=previous,
                    coordinate=full_coordinate(instance),
                )
        return contracts.LedgerMirrorCleared(
            instance_id=instance_id, status="cleared", previous_mirror_url=previous
        )


def playbill_ledger_publish(
    instance_id: str,
    *,
    timeout: float = 60.0,
    dry_run: bool | None = None,
    at: str | None = None,
) -> contracts.LedgerMirror:
    """Request publication to the configured mirror and wait for its acknowledgment."""

    check_permission("cruxible_ledger_publish", instance_id=instance_id)
    with change_entry(dry_run, "direct"):
        _require_writer(instance_id)
        if isinstance(timeout, bool) or not 0 <= timeout <= 60:
            raise ValueError("timeout must be between 0 and 60 seconds")
        instance = get_playbill_manager().get(instance_id)
        url = instance.ledger_mirror_url()
        if url is None:
            raise LedgerMirrorUnset()
        with change_scope(
            instance,
            dry_run=dry_run,
            at=at,
            kind="direct",
            operation="cruxible.ledger.publish",
            describe="publishing the ledger",
        ) as mode:
            if mode.previewing:
                current = _mirror_receipt(
                    instance_id, url=url, state=instance.ledger_mirror_state()
                )
                return current.model_copy(
                    update={
                        "status": "would_publish",
                        "detail": "would request publication of the accepted and review refs "
                        f"(the mirror reads {current.status})",
                        "coordinate": full_coordinate(instance),
                    }
                )
            state = instance.publish_ledger_mirror(timeout=timeout)
        return _mirror_receipt(instance_id, url=url, state=state)


def playbill_provider_catalog(instance_id: str) -> ProviderCatalog:
    check_permission("cruxible_provider_list", instance_id=instance_id)
    manager = get_playbill_manager()
    instance = manager.get(instance_id)
    return _proposal_validation_boundary(
        "provider catalog",
        lambda: service_provider_catalog(manager.provider_runtime_operator(), instance),
    )


def playbill_provider_install(
    instance_id: str,
    request: ProviderInstallRequest,
) -> ProviderInstallResult:
    check_permission("cruxible_provider_install", instance_id=instance_id)
    enforce_customer_code_execution_supported()
    with change_entry(request.dry_run, "direct"):
        manager = get_playbill_manager()
        return _proposal_validation_boundary(
            "provider installation",
            lambda: service_install_provider(
                manager.get(instance_id),
                operator=manager.provider_runtime_operator(),
                request=request,
                actor_id=_attributed_actor_id(instance_id),
                timestamp=canonical_candidate_timestamp(utc_now()),
            ),
        )


def playbill_provider_retire(
    instance_id: str, request: ProviderRetireRequest
) -> ProviderRetireResult:
    check_permission("cruxible_provider_retire", instance_id=instance_id)
    with change_entry(request.dry_run, "derived"):
        return _proposal_validation_boundary(
            "provider retirement",
            lambda: service_retire_provider(
                get_playbill_manager().get(instance_id),
                request,
                actor_id=_attributed_actor_id(instance_id),
                timestamp=canonical_candidate_timestamp(utc_now()),
            ),
        )


def playbill_provider_move(instance_id: str, request: ProviderMoveRequest) -> ProviderMoveResult:
    check_permission("cruxible_provider_move", instance_id=instance_id)
    with change_entry(request.dry_run, "derived"):
        return _proposal_validation_boundary(
            "provider move",
            lambda: service_move_provider(
                get_playbill_manager().get(instance_id),
                request,
                actor_id=_attributed_actor_id(instance_id),
                timestamp=canonical_candidate_timestamp(utc_now()),
                may_activate=_permits("cruxible_proposal_activate", instance_id=instance_id),
            ),
        )


def playbill_kit_build(instance_id: str, request: KitBuildRequest) -> KitBuildResult:
    check_permission("cruxible_kit_build", instance_id=instance_id)
    checks_change_sets = request.automation_template is not None or bool(request.recipes)
    if checks_change_sets:
        # Checking the template and recipes is their authoring preview: its own gate.
        check_permission("cruxible_write", instance_id=instance_id)
    # The manifest records the building principal, so the builder must be one.
    actor_id = _attributed_actor(instance_id, "Kit build").actor_id
    return _proposal_validation_boundary(
        "kit build",
        lambda: service_build_kit(
            get_playbill_manager().get(instance_id),
            request,
            principal_id=actor_id,
            template_actor_id=actor_id if checks_change_sets else None,
        ),
    )


def playbill_kit_status(instance_id: str, kit_id: str | None = None) -> KitStatus:
    check_permission("cruxible_kit_status", instance_id=instance_id)
    if kit_id is not None:
        from cruxible_client.contracts.kits import kit_id_problem

        problem = kit_id_problem(kit_id)
        if problem is not None:
            # A typed 400 before any receipt path is built from the id.
            raise DataValidationError(
                f"Cruxible kit status: kit_id {kit_id!r} is not a kit id",
                errors=[f"kit_id: {problem}"],
            )
    return _proposal_validation_boundary(
        "kit status",
        lambda: service_kit_status(get_playbill_manager().get(instance_id), kit_id),
    )


def playbill_kit_add(instance_id: str, request: KitAddRequest) -> KitChangeResult:
    check_permission("cruxible_kit_add", instance_id=instance_id)
    manager = get_playbill_manager()
    operator = manager.provider_runtime_operator()
    try:
        allowed_provider_builds = effective_allowed_provider_builds(
            operator.require_operational_config()
        )
    except ProviderLocalRuntimeRefused:
        from cruxible_core.service.procedures.provider_installation import _refuse_unavailable_lane

        _refuse_unavailable_lane(operator)
        raise

    def install(
        request: ProviderInstallRequest, *, expected_build: ExpectedProviderBuild | None = None
    ) -> ProviderInstallResult:
        # A kit's provider installs like any other: the same permission and
        # hosted-execution gate as provider install.
        check_permission("cruxible_provider_install", instance_id=instance_id)
        enforce_customer_code_execution_supported()
        return service_install_provider(
            manager.get(instance_id),
            operator=operator,
            request=request,
            actor_id=_attributed_actor_id(instance_id),
            timestamp=canonical_candidate_timestamp(utc_now()),
            expected_build=expected_build,
        )

    with change_entry(request.dry_run, "derived"):
        return _proposal_validation_boundary(
            "kit add",
            lambda: service_add_kit(
                manager.get(instance_id),
                request,
                actor_id=_attributed_actor_id(instance_id),
                timestamp=canonical_candidate_timestamp(utc_now()),
                install_provider=install,
                may_activate=_permits("cruxible_proposal_activate", instance_id=instance_id),
                allowed_provider_builds=allowed_provider_builds,
            ),
        )


def playbill_kit_remove(instance_id: str, request: KitRemoveRequest) -> KitChangeResult:
    check_permission("cruxible_kit_remove", instance_id=instance_id)
    with change_entry(request.dry_run, "derived"):
        return _proposal_validation_boundary(
            "kit removal",
            lambda: service_remove_kit(
                get_playbill_manager().get(instance_id),
                request,
                actor_id=_attributed_actor_id(instance_id),
                timestamp=canonical_candidate_timestamp(utc_now()),
                may_activate=_permits("cruxible_proposal_activate", instance_id=instance_id),
            ),
        )


def playbill_store_body(instance_id: str, *, content_base64: str) -> contracts.CasObjectResult:
    check_permission("cruxible_body_store", instance_id=instance_id)
    _require_writer(instance_id)
    manager = get_playbill_manager()
    max_bytes = manager.provider_runtime_operator().config.upload_max_bytes
    # Reject grossly oversized base64 strings before allocating the decoded bytes.
    if len(content_base64) > ((max_bytes + 2) // 3) * 4 + 4:
        raise DataValidationError(
            f"Cruxible body exceeds the configured {max_bytes}-byte upload limit"
        )
    try:
        content = base64.b64decode(content_base64, validate=True)
    except ValueError as exc:
        raise DataValidationError("Cruxible body is not canonical base64") from exc
    if len(content) > max_bytes:
        raise DataValidationError(
            f"Cruxible body holds {len(content)} bytes, exceeding the configured "
            f"{max_bytes}-byte upload limit"
        )
    result = service_store_playbill_body(manager.get(instance_id), content=content)
    return contracts.CasObjectResult.model_validate(result.model_dump(mode="json"))


#: Uploads have no MCP tool (a part base64-encoded costs ~350k tokens per MiB);
#: each request passes the gate of the body store it feeds: GOVERNED_WRITE plus
#: the writer check (``cruxible_body_store``).
def playbill_capture_upload_open(
    instance_id: str, request: CaptureUploadOpenRequest
) -> CaptureUploadSession:
    """Open an upload session for one file, owned by this caller."""

    check_permission("cruxible_body_store", instance_id=instance_id)
    principal_id = _actor_id(instance_id)
    manager = get_playbill_manager()
    if request.target == "cas":
        _require_writer(instance_id)
        store = manager.body_upload_store(instance_id)
    else:
        store = manager.upload_store(instance_id)
    return store.open(principal_id=principal_id, request=request, now=utc_now())


def playbill_capture_upload_status(instance_id: str, upload_id: str) -> CaptureUploadSession:
    """The caller's open upload and the parts the daemon holds (to resume one)."""

    check_permission("cruxible_body_store", instance_id=instance_id)
    principal_id = _actor_id(instance_id)
    return (
        get_playbill_manager()
        .upload_store_for_session(instance_id, upload_id)
        .session(principal_id=principal_id, upload=upload_id, now=utc_now())
    )


def playbill_capture_upload_part(
    instance_id: str, upload_id: str, part: int, *, content: bytes
) -> CaptureUploadSession:
    """Stage one part (raw bytes, at most UPLOAD_PART_SIZE) of the caller's upload."""

    check_permission("cruxible_body_store", instance_id=instance_id)
    principal_id = _actor_id(instance_id)
    return (
        get_playbill_manager()
        .upload_store_for_session(instance_id, upload_id)
        .put_part(
            principal_id=principal_id, upload=upload_id, part=part, content=content, now=utc_now()
        )
    )


def playbill_capture_upload_complete_cas(
    instance_id: str, upload_id: str
) -> contracts.CasObjectResult:
    """Assemble a CAS-targeted chunked upload, verify its sha256, and store in CAS."""

    check_permission("cruxible_body_store", instance_id=instance_id)
    _require_writer(instance_id)
    principal_id = _actor_id(instance_id)
    manager = get_playbill_manager()
    store = manager.body_upload_store(instance_id)
    with store.staged_bytes(principal_id=principal_id, upload=upload_id, now=utc_now()) as (
        content,
        _session,
    ):
        result = service_store_playbill_body(manager.get(instance_id), content=content)
    return contracts.CasObjectResult.model_validate(result.model_dump(mode="json"))


def playbill_source_capture_landings(
    instance_id: str, source_id: str, *, limit: int = 50, cursor: str | None = None
) -> contracts.SourceCaptureLandings:
    from cruxible_core.service.discovery.sources import source_capture_landings

    check_permission("cruxible_source_capture_landings", instance_id=instance_id)
    return source_capture_landings(
        get_playbill_manager().get(instance_id),
        source_id=source_id,
        limit=limit,
        cursor=cursor,
        access=_access(instance_id, include_body=True),
    )


def _authorized_page_citation_digests(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    *,
    instance_id: str,
    source_class: SourceClass | None,
    items: Sequence[Any],
    unregistered_cited_ids: Sequence[str] | None = None,
) -> dict[str, str] | None:
    """Build ``citation_source_digests`` for ONLY the authorized workspace sources on one page."""

    from cruxible_client.contracts.sources import WorkspaceSourceSpec
    from cruxible_core.consumers.next.facts import served_cited_source_digests
    from cruxible_core.service.evidence.body_access import CaptureAccessResolver

    if source_class is not None and source_class != "workspace":
        return {}
    page_workspace_ids: list[str] = [
        item.source.source_id
        for item in items
        if item.source.lifecycle.state == "live"
        and isinstance(item.source.spec, WorkspaceSourceSpec)
    ]
    if unregistered_cited_ids:
        page_workspace_ids.extend(unregistered_cited_ids)
    digests = served_cited_source_digests(
        instance, coordinate=coordinate, source_ids=page_workspace_ids
    )
    if digests is None or not digests:
        return digests
    if _permits("cruxible_body_read_restricted", instance_id=instance_id):
        return digests
    with instance.bind_accepted_projection(coordinate) as projection:
        conn = projection.typed.connection
        candidate_ids = tuple(digests.keys())
        captures_by_source: dict[str, set[str]] = {sid: set() for sid in candidate_ids}
        for start in range(0, len(candidate_ids), 500):
            chunk = candidate_ids[start : start + 500]
            marks = ",".join("?" for _ in chunk)
            for sid, capture_digest in conn.execute(
                "SELECT logical_source_id, capture_digest "
                f"FROM live_file_citations WHERE logical_source_id IN ({marks})",
                chunk,
            ).fetchall():
                captures_by_source[str(sid)].add(str(capture_digest))
        all_captures = sorted({cap for caps in captures_by_source.values() for cap in caps})
        resolver = CaptureAccessResolver(instance, coordinate, projection=projection)
        access_by_capture = resolver.captures(all_captures) if all_captures else {}
    return {
        sid: digest
        for sid, digest in digests.items()
        if captures_by_source.get(sid)
        and all(not access_by_capture[cap].restricted for cap in captures_by_source[sid])
    }


def playbill_list_sources(
    instance_id: str,
    *,
    source_class: SourceClass | None = None,
    include_retired: bool = False,
    cited_only: bool = False,
    include_unregistered_cited: bool = False,
    include_citation_digests: bool = False,
    ref: str | None = None,
    source_id: str | None = None,
    source_ids: Sequence[str] | None = None,
    root: str | None = None,
    path: str | None = None,
    after: str | None = None,
    limit: int = 200,
    at: str | None = None,
) -> SourceListResponse:
    """List governed SourceRegistrations (O(page) keyset or O(1) id/locator/ref seek)."""

    from cruxible_client.contracts.errors import ReadRefusalError
    from cruxible_client.contracts.sources import SourceListItem, SourceListResponse
    from cruxible_core.service.discovery.source_reads import (
        list_registered_sources,
        list_unregistered_cited_source_ids,
        source_by_id,
        sources_by_ids_with_digests,
        workspace_source_by_locator,
    )
    from cruxible_core.service.read_refusals import resolve_read_coordinate

    check_permission("cruxible_get", instance_id=instance_id)
    primary_selectors = [
        name
        for name, present in (
            ("ref", ref is not None),
            ("source_id", source_id is not None),
            ("source_ids", source_ids is not None),
            ("path", path is not None),
        )
        if present
    ]
    if len(primary_selectors) > 1:
        joined = ", ".join(primary_selectors)
        raise ReadRefusalError(
            "cruxible.sources.selector_conflict",
            f"Incompatible source selectors: {joined} cannot be combined.",
            http_status=400,
            repair_line=f"Pass only one of {joined}.",
        )
    if (ref is not None or source_id is not None or source_ids is not None) and (
        cited_only or root is not None
    ):
        primary = primary_selectors[0]
        conflict = "cited_only" if cited_only else "root"
        raise ReadRefusalError(
            "cruxible.sources.selector_conflict",
            f"Incompatible source selectors: {primary} cannot be combined with {conflict}.",
            http_status=400,
            repair_line=f"Omit {conflict} when querying by {primary}.",
        )
    if path is not None and cited_only:
        raise ReadRefusalError(
            "cruxible.sources.selector_conflict",
            "Incompatible source selectors: path cannot be combined with cited_only.",
            http_status=400,
            repair_line="Omit cited_only when querying by path.",
        )

    instance = get_playbill_manager().get(instance_id)
    coordinate = resolve_read_coordinate(instance, at=at)
    if ref is not None:
        from cruxible_core.service.discovery.next import (
            resolve_next_ref,
            target_workspace_source_ids,
        )

        target = resolve_next_ref(instance, coordinate, ref)
        cited_ids = target_workspace_source_ids(instance, coordinate, target)
        rows, next_cursor = (
            sources_by_ids_with_digests(
                instance,
                coordinate,
                cited_ids,
                source_class=source_class,
                include_retired=include_retired,
                after=after,
                limit=max(1, min(limit, 500)),
            )
            if cited_ids
            else ((), None)
        )
        page_items = tuple(
            SourceListItem(source=src, artifact_digest=digest) for src, digest in rows
        )
        unregistered_for_ref: tuple[str, ...] | None = None
        if (
            include_unregistered_cited
            and after is None
            and (source_class is None or source_class == "workspace")
        ):
            if cited_ids:
                with instance.bind_accepted_projection(coordinate) as projection:
                    conn = projection.typed.connection
                    registered_live: set[str] = set()
                    for start in range(0, len(cited_ids), 500):
                        chunk = cited_ids[start : start + 500]
                        identities = [f"Source:{sid}" for sid in chunk]
                        for (ident,) in conn.execute(
                            "SELECT identity FROM sources "
                            f"WHERE identity IN ({','.join('?' for _ in identities)}) "
                            "AND lifecycle='live'",
                            identities,
                        ).fetchall():
                            registered_live.add(str(ident).removeprefix("Source:"))
                unregistered_for_ref = tuple(sid for sid in cited_ids if sid not in registered_live)
            else:
                unregistered_for_ref = ()
        citation_digests_for_ref = (
            _authorized_page_citation_digests(
                instance,
                coordinate,
                instance_id=instance_id,
                source_class=source_class,
                items=page_items,
                unregistered_cited_ids=unregistered_for_ref,
            )
            if include_citation_digests
            else None
        )
        return SourceListResponse(
            git_oid=coordinate.git_oid,
            items=page_items,
            next_cursor=next_cursor,
            unregistered_cited_ids=unregistered_for_ref,
            citation_source_digests=citation_digests_for_ref,
        )
    if source_id is not None:
        found = source_by_id(
            instance,
            coordinate,
            source_id=source_id,
            source_class=source_class,
            include_retired=include_retired,
        )
        items = (
            (SourceListItem(source=found[0], artifact_digest=found[1]),)
            if found is not None
            else ()
        )
        digests = (
            _authorized_page_citation_digests(
                instance,
                coordinate,
                instance_id=instance_id,
                source_class=source_class,
                items=items,
            )
            if include_citation_digests
            else None
        )
        return SourceListResponse(
            git_oid=coordinate.git_oid,
            items=items,
            next_cursor=None,
            citation_source_digests=digests,
        )
    if source_ids is not None:
        batch = tuple(dict.fromkeys(sid for sid in source_ids if sid))[:500]
        rows, next_cursor = sources_by_ids_with_digests(
            instance,
            coordinate,
            batch,
            source_class=source_class,
            include_retired=include_retired,
            after=after,
            limit=max(1, min(limit, 500)),
        )
        page_items = tuple(
            SourceListItem(source=src, artifact_digest=digest) for src, digest in rows
        )
        digests = (
            _authorized_page_citation_digests(
                instance,
                coordinate,
                instance_id=instance_id,
                source_class=source_class,
                items=page_items,
            )
            if include_citation_digests
            else None
        )
        return SourceListResponse(
            git_oid=coordinate.git_oid,
            items=page_items,
            next_cursor=next_cursor,
            citation_source_digests=digests,
        )
    if path is not None:
        if source_class is not None and source_class != "workspace":
            return SourceListResponse(
                git_oid=coordinate.git_oid,
                items=(),
                next_cursor=None,
                citation_source_digests={} if include_citation_digests else None,
            )
        found = workspace_source_by_locator(instance, coordinate, root=root or "default", path=path)
        items = (
            (SourceListItem(source=found[0], artifact_digest=found[1]),)
            if found is not None
            else ()
        )
        digests = (
            _authorized_page_citation_digests(
                instance,
                coordinate,
                instance_id=instance_id,
                source_class=source_class,
                items=items,
            )
            if include_citation_digests
            else None
        )
        return SourceListResponse(
            git_oid=coordinate.git_oid,
            items=items,
            next_cursor=None,
            citation_source_digests=digests,
        )
    rows, next_cursor = list_registered_sources(
        instance,
        coordinate,
        source_class=source_class,
        include_retired=include_retired,
        cited_only=cited_only,
        root=root,
        limit=max(1, min(limit, 500)),
        after=after,
    )
    page_items = tuple(SourceListItem(source=src, artifact_digest=digest) for src, digest in rows)
    unregistered_cited_ids: tuple[str, ...] | None = None
    if (
        include_unregistered_cited
        and cited_only
        and after is None
        and root is None
        and (source_class is None or source_class == "workspace")
    ):
        unregistered_cited_ids = list_unregistered_cited_source_ids(instance, coordinate)
    citation_source_digests = (
        _authorized_page_citation_digests(
            instance,
            coordinate,
            instance_id=instance_id,
            source_class=source_class,
            items=page_items,
            unregistered_cited_ids=unregistered_cited_ids,
        )
        if include_citation_digests
        else None
    )
    return SourceListResponse(
        git_oid=coordinate.git_oid,
        items=page_items,
        next_cursor=next_cursor,
        unregistered_cited_ids=unregistered_cited_ids,
        citation_source_digests=citation_source_digests,
    )


def playbill_admit_source_capture(
    instance_id: str,
    source_id: str,
    request: SourceCaptureAdmissionRequest,
) -> SourceCaptureAdmissionResult:
    """Admit one verified external observation under a live governed SourceRegistration."""

    from cruxible_core.service.procedures.source_inputs import service_admit_source_capture

    check_permission("cruxible_body_store", instance_id=instance_id)
    _require_writer(instance_id)
    actor = _attributed_actor(instance_id, "Source capture admission")
    manager = get_playbill_manager()
    try:
        workspace_file_reader = manager.workspace_file_reader(instance_id)
    except WorkspaceFileReadRefused:
        workspace_file_reader = None
    return service_admit_source_capture(
        manager.get(instance_id),
        source_id,
        request,
        actor_context=actor,
        evaluation_time=utc_now(),
        workspace_file_reader=workspace_file_reader,
        can_read_restricted=_permits("cruxible_body_read_restricted", instance_id=instance_id),
    )


def playbill_capture_upload_complete(
    instance_id: str, upload_id: str, request: CaptureUploadCompleteRequest
) -> CaptureUploadCompleteResult:
    """Read the caller's upload as a Capture: run the acquire Procedure on it.

    The run passes the same gate as a direct Procedure run. Everything that can
    refuse without staging (the session, the gate, the Procedure's read) is
    checked first, so a refusal leaves the upload open for a corrected retry;
    once staged, the session is removed whatever the run does.
    """

    check_permission("cruxible_body_store", instance_id=instance_id)
    check_permission("cruxible_procedure_run", instance_id=instance_id, audit_success=False)
    enforce_customer_code_execution_supported()
    principal_id = _actor_id(instance_id)
    manager = get_playbill_manager()
    store = manager.upload_store(instance_id)
    store.session(principal_id=principal_id, upload=upload_id, now=utc_now())
    if request.input_path_field in request.input:
        raise CaptureUploadRefused(
            "input_path_conflict",
            f"input already sets {request.input_path_field!r}; the daemon sets it to the "
            "staged upload, so leave it out.",
        )
    actor = _procedure_run_admitted(instance_id, request.procedure, at=request.at)
    check_upload_procedure(manager.get(instance_id), request.procedure, request.at)
    with store.staged(principal_id=principal_id, upload=upload_id, now=utc_now()) as (
        staging_root,
        session,
    ):
        run = _run_procedure(
            instance_id,
            request.procedure,
            request=ProcedureRunRequest(
                at=request.at,
                input={**request.input, request.input_path_field: session.filename},
            ),
            actor=actor,
            workspace_file_reader=manager.upload_file_reader(instance_id, staging_root),
        )
    return CaptureUploadCompleteResult(
        upload_id=session.upload_id,
        filename=session.filename,
        sha256=session.sha256,
        byte_length=session.byte_length,
        run=run,
    )


def playbill_propose_document(
    instance_id: str,
    *,
    shell: DocumentShell,
    proposal_name: str,
    source_compilation_digest: str | None = None,
    base: AcceptedCoordinate | None = None,
    dry_run: bool | None = None,
    at: str | None = None,
    accept: AuthoringAccept = "if_allowed",
) -> contracts.ProposalInspection:
    check_permission("cruxible_propose", instance_id=instance_id)
    with change_entry(dry_run, "direct"):
        instance = get_playbill_manager().get(instance_id)
        result = _proposal_validation_boundary(
            "document",
            lambda: service_propose_playbill_document(
                instance,
                shell=shell,
                actor_id=_attributed_actor_id(instance_id),
                proposal_name=proposal_name,
                timestamp=canonical_candidate_timestamp(utc_now()),
                source_compilation_digest=source_compilation_digest,
                base=base,
                dry_run=dry_run,
                at=at,
            ),
        )
        result = _land_direct(instance_id, instance, result, accept=accept)
        return contracts.ProposalInspection.model_validate(result.model_dump(mode="json"))


def playbill_propose_compiler_upgrade(
    instance_id: str,
    *,
    target: CompilerCoordinate | None = None,
    base: AcceptedCoordinate | None = None,
    proposal_name: str | None = None,
    dry_run: bool | None = None,
    at: str | None = None,
) -> contracts.ProposalInspection:
    check_permission("cruxible_compiler_upgrade", instance_id=instance_id)
    from cruxible_core.service.authoring.documents import service_propose_compiler_upgrade

    with change_entry(dry_run, "direct"):
        result = _proposal_validation_boundary(
            "compiler_upgrade",
            lambda: service_propose_compiler_upgrade(
                get_playbill_manager().get(instance_id),
                target=target,
                base=base,
                actor_id=_attributed_actor_id(instance_id),
                proposal_name=proposal_name,
                timestamp=canonical_candidate_timestamp(utc_now()),
                dry_run=dry_run,
                preview_at=at,
            ),
        )
        return contracts.ProposalInspection.model_validate(result.model_dump(mode="json"))


def playbill_propose_principal_change(
    instance_id: str,
    *,
    principal: PrincipalRecord,
    proposal_name: str,
    base: AcceptedCoordinate | None = None,
    dry_run: bool | None = None,
    at: str | None = None,
) -> contracts.ProposalInspection:
    check_permission("cruxible_principal_change", instance_id=instance_id)
    with change_entry(dry_run, "direct"):
        result = _proposal_validation_boundary(
            "principal",
            lambda: service_propose_playbill_principal_change(
                get_playbill_manager().get(instance_id),
                principal=principal,
                actor_id=_attributed_actor_id(instance_id),
                proposal_name=proposal_name,
                timestamp=canonical_candidate_timestamp(utc_now()),
                base=base,
                dry_run=dry_run,
                at=at,
            ),
        )
        return contracts.ProposalInspection.model_validate(result.model_dump(mode="json"))


def playbill_propose_daemon_key_rotation(
    instance_id: str,
    *,
    proposal_name: str,
    base: AcceptedCoordinate | None = None,
    dry_run: bool | None = None,
    at: str | None = None,
) -> contracts.ProposalInspection:
    check_permission("cruxible_principal_change", instance_id=instance_id)
    with change_entry(dry_run, "direct"):
        result = _proposal_validation_boundary(
            "principal",
            lambda: service_propose_daemon_key_rotation(
                get_playbill_manager().get(instance_id),
                actor_id=_attributed_actor_id(instance_id),
                proposal_name=proposal_name,
                timestamp=canonical_candidate_timestamp(utc_now()),
                base=base,
                dry_run=dry_run,
                at=at,
            ),
        )
        return contracts.ProposalInspection.model_validate(result.model_dump(mode="json"))


def playbill_list_proposals(
    instance_id: str,
    *,
    status: ProposalInventoryStatus | None = None,
    limit: int = contracts.PROPOSAL_LIST_DEFAULT_LIMIT,
    cursor: str | None = None,
) -> contracts.ProposalList:
    check_permission("cruxible_read", instance_id=instance_id)
    result = service_list_playbill_proposals(
        get_playbill_manager().get(instance_id),
        status=status,
        limit=limit,
        cursor=cursor,
    )
    return contracts.ProposalList.model_validate(result.model_dump(mode="json"))


def playbill_resolve_proposal_selector(
    instance_id: str,
    selector: str,
) -> contracts.ProposalSelectorResult:
    check_permission("cruxible_read", instance_id=instance_id)
    result = service_resolve_playbill_proposal_selector(
        get_playbill_manager().get(instance_id),
        selector=selector,
    )
    return contracts.ProposalSelectorResult.model_validate(result.model_dump(mode="json"))


def playbill_readmit_proposal(
    instance_id: str,
    proposal_id: str,
    *,
    dry_run: bool | None = None,
    at: str | None = None,
) -> contracts.ProposalReadmitResult:
    check_permission("cruxible_propose", instance_id=instance_id)
    with change_entry(dry_run, "direct"):
        result = service_readmit_playbill_proposal(
            get_playbill_manager().get(instance_id),
            proposal_id=proposal_id,
            actor_id=_governed_actor_id(instance_id),
            dry_run=dry_run,
            at=at,
        )
    return contracts.ProposalReadmitResult.model_validate(result.model_dump(mode="json"))


def playbill_withdraw_proposal(
    instance_id: str,
    proposal_id: str,
    reason: str,
    *,
    reason_code: str | None = None,
    dry_run: bool | None = None,
    at: str | None = None,
) -> contracts.ProposalWithdrawResult:
    check_permission("cruxible_propose", instance_id=instance_id)
    with change_entry(dry_run, "direct"):
        instance = get_playbill_manager().get(instance_id)
        result = service_withdraw_playbill_proposal(
            instance,
            proposal_id=proposal_id,
            actor_id=_governed_actor_id(instance_id),
            reason=reason,
            reason_code=reason_code,
            withdrawn_at=canonical_candidate_timestamp(utc_now()),
            dry_run=dry_run,
            at=at,
        )
    if result.status == "withdrawn" and not result.already_withdrawn:
        emit_event(
            instance,
            "proposal_rejected",
            proposal_id=result.proposal_id,
            actor_principal_id=result.actor_id,
            detail={"kind": result.status, "reason": result.reason[:240]},
        )
    return contracts.ProposalWithdrawResult.model_validate(result.model_dump(mode="json"))


def playbill_reject_proposal(
    instance_id: str,
    proposal_id: str,
    reason: str,
    *,
    reason_code: str | None = None,
    dry_run: bool | None = None,
    at: str | None = None,
) -> contracts.ProposalRejectResult:
    check_permission("cruxible_proposal_reject", instance_id=instance_id)
    with change_entry(dry_run, "direct"):
        instance = get_playbill_manager().get(instance_id)
        result = service_reject_playbill_proposal(
            instance,
            proposal_id=proposal_id,
            actor_id=_governed_actor_id(instance_id),
            reason=reason,
            reason_code=reason_code,
            rejected_at=canonical_candidate_timestamp(utc_now()),
            dry_run=dry_run,
            at=at,
        )
    if result.status == "rejected" and not result.already_rejected:
        emit_event(
            instance,
            "proposal_rejected",
            proposal_id=result.proposal_id,
            actor_principal_id=result.actor_id,
            detail={"kind": result.status, "reason": result.reason[:240]},
        )
    return contracts.ProposalRejectResult.model_validate(result.model_dump(mode="json"))


def playbill_whoami(instance_id: str) -> contracts.WhoAmI:
    check_permission("cruxible_read", instance_id=instance_id)
    auth_context = get_current_auth_context()
    actor_id: str | None
    credential_label: str | None
    actor_id_source: WhoAmIActorIdSource
    if auth_context is not None and auth_context.credential_type == "runtime_credential":
        actor_id = auth_context.principal_id
        credential_label = auth_context.credential_label
        actor_id_source = "runtime_credential" if actor_id is not None else "unbound_credential"
    elif auth_context is not None and auth_context.credential_type == "principal_claim":
        assert auth_context.principal_id is not None
        actor_id = auth_context.principal_id
        credential_label = None
        actor_id_source = "principal_claim"
    else:
        actor = _actor_context()
        if actor is None:
            raise AuthenticationError("Cruxible identity requires an authenticated actor")
        actor_id = actor.actor_id
        credential_label = None
        actor_id_source = "local_operator"
    result = service_playbill_whoami(
        get_playbill_manager().get(instance_id),
        actor_id=actor_id,
        credential_label=credential_label,
        actor_id_source=actor_id_source,
        authenticated=auth_context is not None and auth_context.authenticated,
        permission_mode=get_current_mode(),
        credential_id=None if auth_context is None else auth_context.credential_id,
    )
    return contracts.WhoAmI.model_validate(result.model_dump(mode="json"))


def playbill_head(
    instance_id: str, *, at: AcceptedCoordinate | str | None = None
) -> contracts.Head:
    """The accepted head (or ``at``) and its generation: the cheapest coordinate read."""

    from cruxible_core.service.discovery.orient import service_playbill_head

    check_permission("cruxible_read", instance_id=instance_id)
    return service_playbill_head(get_playbill_manager().get(instance_id), at=at)


def playbill_orient(
    instance_id: str,
    *,
    kind: str | None = None,
    section: OrientSection | None = None,
    limit: int = ORIENT_DEFAULT_LIMIT,
    cursor: str | None = None,
    at: AcceptedCoordinate | str | None = None,
    evaluation_time: datetime | None = None,
    surface: OrientSurface = "cli",
    caller_tools: tuple[str, ...] | None = None,
    vocabulary_at: str | None = None,
    full_ids: bool = False,
) -> OrientResult:
    """The orient map; the caller is whoever ``whoami`` resolves the transport to."""

    check_permission("cruxible_orient", instance_id=instance_id)
    try:
        identity: contracts.WhoAmI | None = playbill_whoami(instance_id)
    except AuthenticationError:
        identity = None
    actor = _actor_context()
    access = BodyAccessContext(
        principal_id="anonymous" if actor is None else actor.actor_id,
        can_read_body=_permits("cruxible_body_read", instance_id=instance_id),
        can_read_restricted=_permits("cruxible_body_read_restricted", instance_id=instance_id),
    )
    lane_state, lane_code, lane_detail = (
        get_playbill_manager().provider_runtime_operator().lane_status()
    )
    return service_playbill_orient(
        get_playbill_manager().get(instance_id),
        kind=kind,
        section=section,
        limit=limit,
        cursor=cursor,
        at=at,
        evaluation_time=evaluation_time,
        surface=surface,
        caller_rung=get_current_mode().value - 1,
        caller_tools=caller_tools,
        caller=(
            None
            if identity is None
            else OrientCaller(
                actor_id=identity.actor_id,
                credential_permission_mode=identity.credential_permission_mode,
                configured=identity.actor_id_source != "local_operator",
                credential_label=identity.credential_label,
            )
        ),
        provider_lane=contracts.ProviderLaneStatus(
            state=lane_state, code=lane_code, detail=lane_detail
        ),
        consumers_running=get_playbill_manager().consumer_runner.running,
        vocabulary_at=vocabulary_at,
        full_ids=full_ids,
        access=access,
    )


def playbill_review_proposal(
    instance_id: str,
    proposal_id: str,
    *,
    include_body: bool | None = None,
    workspace_observation: Mapping[str, object] | None = None,
    item_reasons_after: str | None = None,
    item_reasons_limit: int | None = None,
    detail: bool = False,
    evidence_only: bool = False,
    summary_after: str | None = None,
    summary_group: str | None = None,
    rows_after: str | None = None,
    rows_limit: int = 5,
    groups_limit: int = 5,
    findings_after: str | None = None,
    changes_from: int = 0,
    changes_limit: int | None = None,
    definitions_from: int = 0,
    groups: bool = True,
    include_changes: bool = True,
    include_blast_radius: bool = True,
    full_ids: bool = False,
) -> contracts.ProposalReviewResponse:
    check_permission("cruxible_proposal_review", instance_id=instance_id)
    access = _access(instance_id, include_body=bool(include_body))
    if not detail:
        # The summary shows the text a proposed Claim cites to a caller who may
        # read Capture bodies; it never asks for include_body.
        access = access.model_copy(
            update={"can_read_body": _permits("cruxible_body_read", instance_id=instance_id)}
        )
    result = service_review_playbill_proposal(
        get_playbill_manager().get(instance_id),
        proposal_id=proposal_id,
        # C14: restricted-derived values follow the caller's key, not include_body.
        access=access.model_copy(
            update={
                "can_read_restricted": _permits(
                    "cruxible_body_read_restricted", instance_id=instance_id
                )
            }
        ),
        include_body=include_body,
        workspace_observation=workspace_observation,
        detail=detail,
        evidence_only=evidence_only,
        summary_after=summary_after,
        summary_group=summary_group,
        rows_after=rows_after,
        rows_limit=rows_limit,
        groups_limit=groups_limit,
        findings_after=findings_after,
        item_reasons_after=item_reasons_after,
        changes_from=changes_from,
        **({} if changes_limit is None else {"changes_limit": changes_limit}),
        definitions_from=definitions_from,
        groups=groups,
        include_changes=include_changes,
        include_blast_radius=include_blast_radius,
        full_ids=full_ids,
        **({} if item_reasons_limit is None else {"item_reasons_limit": item_reasons_limit}),
    )
    if isinstance(result, contracts.ProposalReviewSummary):
        return result
    from cruxible_core.service.proposals.review import withhold_review_values

    return contracts.ProposalReview.model_validate(
        withhold_review_values(
            get_playbill_manager().get(instance_id),
            result.model_dump(mode="json"),
            _access(instance_id, include_body=True),
        )
    )


def playbill_prepare_approval(
    instance_id: str,
    proposal_id: str,
    *,
    signer_id: str,
    include_body: bool = False,
    reviewed_candidate_digest: str | None = None,
    workspace_observation: dict[str, Any] | None = None,
) -> contracts.ApprovalChallenge:
    check_permission("cruxible_proposal_review", instance_id=instance_id)
    result = service_prepare_playbill_approval(
        get_playbill_manager().get(instance_id),
        proposal_id=proposal_id,
        signer_id=signer_id,
        access=_access(instance_id, include_body=include_body),
        # A signer registered after the proposal's base: a caller who may submit
        # approvals lands it at the head first, as approving a moved proposal
        # does, and the source's closing record names that caller.
        land=(
            (lambda: _governed_actor_id(instance_id))
            if _permits("cruxible_proposal_approve_submit", instance_id=instance_id)
            else None
        ),
        reviewed_candidate_digest=reviewed_candidate_digest,
        workspace_observation=workspace_observation,
    )
    from cruxible_core.service.proposals.review import withhold_review_values

    # C14: the challenge's review follows the caller's key; the statement the
    # signer signs (payload and root digests) is untouched.
    challenge = result.model_dump(mode="json")
    challenge["review"] = withhold_review_values(
        get_playbill_manager().get(instance_id),
        challenge["review"],
        _access(instance_id, include_body=True),
    )
    return contracts.ApprovalChallenge.model_validate(challenge)


def playbill_submit_approval(
    instance_id: str,
    proposal_id: str,
    *,
    attestation: AnyApprovalAttestation,
    hold: bool = False,
    reviewed_candidate_digest: str | None = None,
    workspace_observation: dict[str, Any] | None = None,
) -> contracts.ProposalApprovalResult:
    """Submit one approval; it activates the candidate when it completes it.

    ``hold`` signs only, leaving activation to someone else. Activation runs
    only when the caller's tier and scope also admit ``cruxible_proposal_activate``.
    ``reviewed_candidate_digest`` binds the approval to the candidate the signer
    reviewed: a proposal proposed again at the head is refused, naming its successor.
    """
    check_permission("cruxible_proposal_approve_submit", instance_id=instance_id)
    result = service_submit_playbill_approval(
        get_playbill_manager().get(instance_id),
        proposal_id=proposal_id,
        attestation=attestation,
        authenticated_submitter=_governed_actor_id(instance_id),
        activate_when_complete=not hold,
        may_activate=_permits("cruxible_proposal_activate", instance_id=instance_id),
        may_activate_compiler_upgrade=_permits(
            "cruxible_compiler_upgrade", instance_id=instance_id
        ),
        may_activate_provider_code=_permits("cruxible_provider_install", instance_id=instance_id),
        operator=get_playbill_manager().provider_runtime_operator,
        reviewed_candidate_digest=reviewed_candidate_digest,
        workspace_observation=workspace_observation,
    )
    return (
        contracts.ProposalRecompiled.model_validate(result.model_dump(mode="json"))
        if isinstance(result, contracts.ProposalRecompiled)
        else contracts.ActivationReceipt.model_validate(result.model_dump(mode="json"))
        if isinstance(result, ServiceActivationReceipt)
        else contracts.ApprovalReceipt.model_validate(result.model_dump(mode="json"))
    )


def playbill_activate(
    instance_id: str,
    proposal_id: str,
    *,
    workspace_observation: dict[str, Any] | None = None,
) -> contracts.ProposalActivationResult:
    check_permission("cruxible_proposal_activate", instance_id=instance_id)
    activated_by = _governed_actor_id(instance_id)
    result = service_activate_playbill_proposal(
        get_playbill_manager().get(instance_id),
        proposal_id=proposal_id,
        activated_by=activated_by,
        may_activate_provider_code=_permits("cruxible_provider_install", instance_id=instance_id),
        operator=get_playbill_manager().provider_runtime_operator,
        workspace_observation=workspace_observation,
    )
    return (
        contracts.ProposalRecompiled.model_validate(result.model_dump(mode="json"))
        if isinstance(result, contracts.ProposalRecompiled)
        else contracts.ActivationReceipt.model_validate(result.model_dump(mode="json"))
    )


def playbill_read_capture(instance_id: str, request: CaptureReadRequest) -> CaptureRead:
    check_permission("cruxible_body_read", instance_id=instance_id)
    return service_read_playbill_capture(
        get_playbill_manager().get(instance_id),
        request=request,
        access=_access(instance_id, include_body=True),
    )


def playbill_erase_capture(instance_id: str, request: CaptureEraseRequest) -> CaptureEraseResult:
    """Erase one Capture's retained body under the authority its contract grants.

    The bytes are destroyed; the envelope, its contract, the landing records and
    an erasure record (who, when, why) stay. It cannot be undone, so it previews
    unless ``dry_run`` is false, and then commits only with ``at``: the state
    coordinate its preview answered (R12).
    """

    check_permission("cruxible_capture_erase", instance_id=instance_id)
    with change_entry(request.dry_run, "irreversible"):
        actor_id = _attributed_actor_id(instance_id)
        instance = get_playbill_manager().get(instance_id)
        with state_change_scope(
            dry_run=request.dry_run,
            at=request.at,
            kind="irreversible",
            operation="cruxible.capture.erase",
            describe=f"erasing Capture {request.capture_digest}",
        ) as change:
            return service_erase_capture(
                instance,
                request=request,
                actor_id=actor_id,
                previewing=change.previewing,
                observe=change.observe,
            )


def playbill_file_context(
    instance_id: str, *, documents: Sequence[str] | None = None
) -> contracts.FileContext:
    check_permission("cruxible_read", instance_id=instance_id)
    result = service_playbill_file_context(
        get_playbill_manager().get(instance_id), documents=documents
    )
    return contracts.FileContext.model_validate(result.model_dump(mode="json"))


def playbill_check_file_bundle(
    instance_id: str,
    *,
    bundle: FileCompilationBundle,
) -> contracts.FileCheckResult:
    check_permission("cruxible_read", instance_id=instance_id)
    result = service_check_playbill_file_bundle(
        get_playbill_manager().get(instance_id), bundle=bundle
    )
    return contracts.FileCheckResult.model_validate(result.model_dump(mode="json"))


def playbill_propose_file_bundle(
    instance_id: str,
    *,
    bundle: FileCompilationBundle,
    file: str,
    proposal_name: str,
    dry_run: bool | None = None,
    at: str | None = None,
    accept: AuthoringAccept = "if_allowed",
) -> contracts.ProposalInspection:
    check_permission("cruxible_propose", instance_id=instance_id)
    with change_entry(dry_run, "direct"):
        instance = get_playbill_manager().get(instance_id)
        result = _proposal_validation_boundary(
            "file bundle",
            lambda: service_propose_playbill_file_bundle(
                instance,
                bundle=bundle,
                file=file,
                actor_id=_attributed_actor_id(instance_id),
                proposal_name=proposal_name,
                timestamp=canonical_candidate_timestamp(utc_now()),
                dry_run=dry_run,
                at=at,
            ),
        )
        result = _land_direct(instance_id, instance, result, accept=accept)
    return contracts.ProposalInspection.model_validate(result.model_dump(mode="json"))


def _land_direct(
    instance_id: str,
    instance: PlaybillInstance,
    inspection: ServiceProposalInspection,
    *,
    accept: AuthoringAccept,
) -> ServiceProposalInspection:
    """Land a directly proposed change when policy and this caller allow it."""

    return land_direct_proposal(
        instance,
        inspection,
        actor_id=_attributed_actor_id(instance_id),
        accept=accept,
        may_activate=_permits("cruxible_proposal_activate", instance_id=instance_id),
        may_activate_provider_code=_permits("cruxible_provider_install", instance_id=instance_id),
        operator=get_playbill_manager().provider_runtime_operator,
    )


def _evaluation_time(value: datetime | None) -> datetime:
    return utc_now() if value is None else value


def playbill_migrate_claim_type(
    instance_id: str,
    *,
    request: ClaimTypeMigrationRequest,
) -> contracts.ClaimTypeMigrationResponse:
    check_permission("cruxible_propose", instance_id=instance_id)
    # Raise preview guards before resolving the actor or opening a cold instance,
    # so `mode == "preflight"` (--dry-run) never runs startup repair or writes disk.
    with change_entry(request is not None and request.mode == "preflight", "direct"):
        actor = AuthenticatedActor(actor_id=_attributed_actor_id(instance_id))
        instance = get_playbill_manager().get(instance_id)
        result = service_migrate_claim_type(
            instance,
            request=request,
            actor=actor,
        )
        if isinstance(result, ClaimTypeMigrationResult):
            # Lands like a change set or a propose route when policy allows.
            result = result.model_copy(
                update={
                    "proposal": _land_direct(
                        instance_id, instance, result.proposal, accept=request.accept
                    )
                }
            )
    return _CLAIM_TYPE_MIGRATION_RESPONSE.validate_python(result.model_dump(mode="json"))


def _permits(tool_name: str, *, instance_id: str) -> bool:
    """Whether the caller's tier and credential scope admit ``tool_name``, without refusing."""

    if get_current_mode() < PERMISSION_REQUIREMENTS[tool_name]:
        return False
    scope = current_request_instance_scope()
    return scope is None or scope == instance_id


def _write_outcome(instance_id: str, request: WriteRequest) -> WriteOutcome:
    # The preview's guards go up before the actor is resolved: resolving a
    # principal claim opens the instance, and a cold open may repair on disk.
    with change_entry(request.dry_run, "direct"):
        caller = WriteCaller(
            actor=AuthenticatedActor(actor_id=_attributed_actor_id(instance_id)),
            may_activate=_permits("cruxible_proposal_activate", instance_id=instance_id),
            may_approve=_permits("cruxible_proposal_approve", instance_id=instance_id),
            may_activate_provider_code=_permits(
                "cruxible_provider_install", instance_id=instance_id
            ),
            operator=get_playbill_manager().provider_runtime_operator,
        )
        return service_playbill_write(
            get_playbill_manager().get(instance_id), request=request, caller=caller
        )


def playbill_write(instance_id: str, *, request: WriteRequest) -> WriteOutcome:
    """Apply definitions, document edits, and value changes as one atomic change set."""

    from cruxible_client.contracts.authoring.inputs import (
        ApprovalPolicyInput,
        ProcedureRuntimePolicyInput,
    )

    policy = any(
        isinstance(item, (ApprovalPolicyInput, ProcedureRuntimePolicyInput))
        for item in request.definitions
    )
    check_permission(
        "cruxible_write",
        instance_id=instance_id,
        required_override=PermissionMode.ADMIN if policy else None,
    )
    return _write_outcome(instance_id, request)


def playbill_repin(instance_id: str, *, request: RepinRequest) -> RepinOutcome:
    """Re-pin stale based-on Claims onto current upstream versions."""

    check_permission("cruxible_repin", instance_id=instance_id)
    with change_entry(request.dry_run, "direct"):
        caller = WriteCaller(
            actor=AuthenticatedActor(actor_id=_attributed_actor_id(instance_id)),
            may_activate=_permits("cruxible_proposal_activate", instance_id=instance_id),
            may_approve=_permits("cruxible_proposal_approve", instance_id=instance_id),
        )
        return service_playbill_repin(
            get_playbill_manager().get(instance_id), request=request, caller=caller
        )


def playbill_prepare_claim_attestation_evidence(
    instance_id: str,
    *,
    request: ClaimAttestationEvidenceRequest,
) -> ClaimAttestationEvidenceResult:
    """Make or resolve the Captures an attestation will cite (D-R42)."""

    check_permission("cruxible_claim_attest", instance_id=instance_id)
    return service_prepare_claim_attestation_evidence(
        get_playbill_manager().get(instance_id),
        request=request,
        actor_id=_attributed_actor_id(instance_id),
    )


def playbill_append_claim_attestation(
    instance_id: str,
    *,
    request: ClaimAttestationAppendRequest,
) -> ClaimAttestationAppendResult:
    check_permission("cruxible_claim_attest", instance_id=instance_id)
    return service_append_claim_attestation(
        get_playbill_manager().get(instance_id),
        request=request,
        actor_id=_attributed_actor_id(instance_id),
    )


def playbill_prediction_list(
    instance_id: str, *, request: contracts.ResolutionContractsRequest
) -> contracts.ResolutionContractsResult:
    from cruxible_core.service.procedures.resolution_contracts import service_resolution_contracts

    check_permission("cruxible_prediction_list", instance_id=instance_id)
    return service_resolution_contracts(get_playbill_manager().get(instance_id), request)


def playbill_predict(
    instance_id: str,
    *,
    request: PredictRequest,
) -> PredictResult:
    """Submit a governed test of an already accepted hypothesis."""

    check_permission("cruxible_prediction_propose", instance_id=instance_id)
    actor_context = _attributed_actor(instance_id, "Prediction authoring")
    return service_predict_playbill(
        get_playbill_manager().get(instance_id),
        request=request,
        actor=AuthenticatedActor(actor_id=actor_context.actor_id),
        evaluation_time=actor_context.timestamp,
    )


def playbill_settle_prediction(
    instance_id: str,
    prediction_id: str,
    *,
    request: SettleRequest,
) -> SettleResult:
    """Settle one prediction through admission or retained terminal authority."""

    check_permission("cruxible_prediction_settle", instance_id=instance_id)
    actor_context = _attributed_actor(instance_id, "Prediction settlement")
    return service_settle_playbill_prediction(
        get_playbill_manager().get(instance_id),
        prediction_id=prediction_id,
        request=request,
        actor_context=actor_context,
        recorded_at=actor_context.timestamp,
    )


def playbill_action_run(
    instance_id: str,
    *,
    request: contracts.ActionRunRequest,
) -> contracts.ActionRunResult:
    """Fire one registered internal action by hand, outside any Trigger's schedule.

    The fire is appended to the same trigger journal every Trigger-aimed and
    deadline fire shares, so the owning consumer's own ``due()`` -- which
    reads that journal by action name, never by whether a Trigger exists --
    picks it up exactly as it would a scheduled fire. ``request.wait`` never
    runs or admits that work itself: it only observes the owning part's own
    recorded progress until it shows this fire processed; see
    ``ActionRunOutcome`` for the statuses that can report.
    """

    from cruxible_client.contracts.triggers import (
        INTERNAL_ACTIONS,
        SERVED_INTERNAL_ACTIONS,
        UNSERVED_INTERNAL_ACTIONS,
    )
    from cruxible_core.triggers.journal import fire_manual

    check_permission("cruxible_action_run", instance_id=instance_id)
    spec = INTERNAL_ACTIONS.get(request.action)
    if spec is not None and spec.name in UNSERVED_INTERNAL_ACTIONS:
        raise ConfigError(
            f"Internal action {request.action!r} is not served: "
            f"{UNSERVED_INTERNAL_ACTIONS[spec.name]}; choose one of: "
            + ", ".join(SERVED_INTERNAL_ACTIONS)
            + "."
        )
    if spec is None:
        raise ConfigError(
            f"Internal action {request.action!r} is not registered; choose one of: "
            + ", ".join(SERVED_INTERNAL_ACTIONS)
            + "."
        )
    actor_context = _attributed_actor(instance_id, "Firing an internal action")
    manager = get_playbill_manager()
    instance = manager.get(instance_id)
    event = fire_manual(
        instance, action=spec.name, principal=actor_context.actor_id, now=actor_context.timestamp
    )
    outcome = (
        _wait_for_action_fire(
            manager,
            instance_id,
            spec,
            event_sequence=event.sequence,
            timeout_seconds=request.wait_timeout_seconds,
        )
        if request.wait
        else contracts.ActionRunOutcome(status="not_waited")
    )
    return contracts.ActionRunResult(
        action=spec.name, event_id=event.sequence, fired_at=event.fired_at, outcome=outcome
    )


def _action_fire_reader(spec: InternalActionSpec) -> Callable[..., int] | None:
    """``spec``'s owning part's own completion-cursor reader, or ``None`` if it has none.

    Every reader takes ``instance`` and an optional ``timeout`` keyword (seconds)
    that bounds its read -- the same indexed completion cursor that part's own
    ``due()`` or ``health()`` reads, one primary-key row lookup, never a scan --
    so a waiter costs the same as a health check, not the instance. This is a
    structural lookup only, with no I/O: ``None`` means this part exposes no
    such cursor; every part wired in today does.
    """

    if spec.consumer == "floor":
        from cruxible_core.consumers.floor import refresh_covered_sequence

        return refresh_covered_sequence
    if spec.consumer == "next":
        from cruxible_core.consumers.next import evidence, predictions

        readers: dict[str, Callable[..., int]] = {
            "evidence": evidence.sweep_covered_sequence,
            "prediction": predictions.retry_covered_sequence,
        }
        return readers.get(spec.part)
    return None


_WAIT_POLL_SECONDS = 0.05


def _wait_for_action_fire(
    manager: PlaybillInstanceManager,
    instance_id: str,
    spec: InternalActionSpec,
    *,
    event_sequence: int,
    timeout_seconds: float,
) -> contracts.ActionRunOutcome:
    """Observe this fire's owning part until its own progress covers it.

    Starts, admits and runs no work of its own: the fire was already appended
    to the trigger journal every scheduled fire shares, so the daemon's
    normal consumer runner picks it up exactly as it would a scheduled fire,
    under its own admission and worker limits. This only polls that part's
    indexed completion cursor on a bounded wait, sleeping between checks on
    the calling thread -- no executor, no drain, no pass cap -- and reports
    ``completed`` once the cursor covers ``event_sequence``, ``timed_out`` at
    ``timeout_seconds`` with the fire left queued for the next tick, or
    ``not_supported`` for a part that exposes no completion cursor.

    The deadline is set before the first cursor read, and every read --
    including the first -- is given only its remaining share of the budget:
    a worker transaction holding that part's state lock (prediction
    requeuing, a state rebuild) makes the read raise ``StateBusyError``
    rather than block past the deadline, which this treats as "not yet
    covered" and retries until the budget itself runs out. A wait never
    runs past ``wait_timeout_seconds``, regardless of contention.
    """

    from cruxible_core.consumers.state import StateBusyError
    from cruxible_core.server.config import get_disabled_consumers

    if spec.consumer in get_disabled_consumers():
        return contracts.ActionRunOutcome(
            status="not_supported",
            detail={"reason": f"the {spec.consumer!r} consumer is disabled on this daemon"},
        )
    reader = _action_fire_reader(spec)
    if reader is None:
        return contracts.ActionRunOutcome(status="not_supported")
    instance = manager.get(instance_id)
    deadline = time.monotonic() + timeout_seconds
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return contracts.ActionRunOutcome(status="timed_out")
        try:
            covered = reader(instance, timeout=remaining)
        except StateBusyError:
            covered = None
        if covered is not None and covered >= event_sequence:
            return contracts.ActionRunOutcome(
                status="completed", detail={"covered_through": covered}
            )
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return contracts.ActionRunOutcome(status="timed_out")
        time.sleep(min(_WAIT_POLL_SECONDS, remaining))


def playbill_block_declare(
    instance_id: str,
    stamp: ProjectionBlockStampAny,
) -> contracts.BlockDeclareResult:
    """Register one projection block a workspace just stamped into its page."""

    check_permission("cruxible_block_declare", instance_id=instance_id)
    instance = get_playbill_manager().get(instance_id)
    return service_declare_playbill_block(
        instance,
        actor_id=_attributed_actor_id(instance_id),
        stamp=stamp,
        declared_at=cast(str, format_datetime(utc_now())),
    )


def playbill_block_depublish(
    instance_id: str,
    file_id: str,
    block_id: str,
    *,
    dry_run: bool | None = None,
    at: str | None = None,
) -> contracts.BlockDepublishResult:
    """Release one declared block registration, addressed as the page names it."""

    check_permission("cruxible_block_depublish", instance_id=instance_id)
    with change_entry(dry_run, "direct"):
        _require_writer(instance_id)
        instance = get_playbill_manager().get(instance_id)
        return service_depublish_playbill_block(
            instance,
            source_id=file_id,
            block_id=block_id,
            dry_run=dry_run,
            at=at,
        )


def playbill_read_claim_batch(
    instance_id: str, *, request: ClaimReadBatchRequest
) -> ClaimReadBatchResult:
    check_permission("cruxible_read", instance_id=instance_id)
    result = service_read_claim_batch(
        get_playbill_manager().get(instance_id),
        request=request,
        access=_access(instance_id, include_body=True),
    )
    _record_consumed_paths(
        instance_id,
        operation="playbill.claim.get",
        coordinate=AcceptedCoordinate.model_validate(result.coordinate.model_dump()),
        paths=tuple(str(view.envelope["path"]) for view in result.claims),
    )
    return result


def playbill_backlinks(instance_id: str, *, request: BacklinksRequest) -> BacklinksResult:
    """Every pointer into one target: notes, section citations, guiding Documents."""

    from cruxible_core.service.discovery.backlinks import service_playbill_backlinks

    check_permission("cruxible_backlinks", instance_id=instance_id)
    return service_playbill_backlinks(
        get_playbill_manager().get(instance_id),
        request=request,
        access=_access(instance_id, include_body=True),
    )


def playbill_read_claim_backings(
    instance_id: str, *, request: ClaimBackingsRequest
) -> ClaimBackingsResult:
    check_permission("cruxible_read", instance_id=instance_id)
    return service_read_claim_backings(get_playbill_manager().get(instance_id), request=request)


def playbill_check_projection_blocks(
    instance_id: str,
    *,
    request: contracts.ProjectionCheckRequest,
) -> contracts.ProjectionCheckResult:
    from cruxible_core.service.authoring.projection_sync import service_check_projection_blocks

    check_permission("cruxible_read", instance_id=instance_id)
    return service_check_projection_blocks(get_playbill_manager().get(instance_id), request=request)


def playbill_read_block_sync_backing(
    instance_id: str,
    *,
    request: contracts.BlockSyncReadRequest,
) -> contracts.BlockSyncReadResult:
    check_permission("cruxible_read", instance_id=instance_id)
    return service_read_playbill_block_sync_backing(
        get_playbill_manager().get(instance_id),
        request=request,
    )


def playbill_sql(
    instance_id: str,
    *,
    request: contracts.SqlReadRequest,
) -> contracts.SqlReadResponse:
    """Run one bounded, CTE-safe read-only SQL query over logical projection views."""

    check_permission("cruxible_sql", instance_id=instance_id)
    return service_playbill_sql(
        get_playbill_manager().get(instance_id),
        request=request,
        can_read_restricted=_permits("cruxible_body_read_restricted", instance_id=instance_id),
    )


def playbill_query(
    instance_id: str,
    *,
    request: contracts.QueryRequest,
) -> contracts.QueryResultRecord:
    """Answer one ``query`` call (compact, spec or named) as one page of values."""

    check_permission("cruxible_read", instance_id=instance_id)
    served: set[str] = set()
    result = service_playbill_query(
        get_playbill_manager().get(instance_id),
        request=request,
        served_claims=served,
    )
    coordinate = AcceptedCoordinate.model_validate(
        result.receipt.coordinate.model_dump(mode="json")
    )
    if result.receipt.mode == "named" and request.name is not None:
        _record_consumed_paths(
            instance_id,
            operation="playbill.query.run",
            coordinate=coordinate,
            paths=(query_definition_path(request.name),),
        )
    if served:
        # Every Claim a row served is read at the answer's coordinate, as get
        # and the former claim_values read recorded it, named on the page or not.
        _record_consumed_paths(
            instance_id,
            operation="playbill.claim.get",
            coordinate=coordinate,
            paths=tuple(sorted(served)),
        )
    return result


def playbill_procedure_readiness(
    instance_id: str,
    name: str,
    *,
    request: ProcedureReadinessRequestV1,
) -> contracts.ProcedureReadiness:
    check_permission("cruxible_get", instance_id=instance_id)
    result = service_playbill_procedure_readiness(
        get_playbill_manager().get(instance_id),
        name=name,
        request=request,
    )
    return contracts.ProcedureReadiness.model_validate(result.model_dump(mode="json"))


def _check_run_target_permission(
    tool_name: str, instance_id: str, target_rung: Callable[[], int]
) -> None:
    """Gate a run by what its target can do, after the read-tier and hosted gates.

    The verb itself runs the static read-tier pre-gate and the hosted-execution
    gate first, so a shared hosted profile refuses before any instance is read.
    Running an observe-only Line or Procedure is a read. One whose terminals
    can propose or settle writes governed state, so it needs governed write.
    A target with no live accepted artifact has nothing to gate: the service
    refuses it after its own request checks, and re-checks the caller's tier
    for any target it finds. A read-only capability ceiling refuses every run.
    """

    if get_capability_ceiling() < PermissionMode.GOVERNED_WRITE:
        # Every run retains its journal and Captures, so a read-only daemon
        # refuses every run before reading any target.
        check_permission(
            tool_name, instance_id=instance_id, required_override=PermissionMode.GOVERNED_WRITE
        )
    try:
        rung = target_rung()
    except (ProcedureNotFound, ProcedureRetired, LineRunNotAccepted):
        check_permission(tool_name, instance_id=instance_id)
        return
    required = PermissionMode(run_permission_rung(rung) + 1)
    check_permission(tool_name, instance_id=instance_id, required_override=required)


def playbill_procedure_run(
    instance_id: str,
    name: str,
    *,
    request: ProcedureRunRequest,
) -> contracts.ProcedureRunState:
    check_permission("cruxible_procedure_run", instance_id=instance_id, audit_success=False)
    # A shared hosted profile with no isolated execution backend cannot run
    # customer code at all; refuse at the served boundary so the operator gets
    # the mapped error instead of a node refusal buried in a run journal.
    enforce_customer_code_execution_supported()
    actor = _procedure_run_admitted(instance_id, name, at=request.at)
    manager = get_playbill_manager()
    try:
        workspace_file_reader = manager.workspace_file_reader(instance_id)
    except WorkspaceFileReadRefused:
        # Reader construction is operational. Non-workspace runs remain usable;
        # the executor gives workspace occurrences their typed binding refusal.
        workspace_file_reader = None
    return _run_procedure(
        instance_id, name, request=request, actor=actor, workspace_file_reader=workspace_file_reader
    )


def _procedure_run_admitted(
    instance_id: str, name: str, *, at: contracts.AcceptedCoordinate | None
) -> GovernedActorContext:
    """The rest of the served gate a direct Procedure run passes, after the
    ``cruxible_procedure_run`` check and the customer-code gate: the caller's
    tier for what the Procedure can do, and an attributed actor."""

    _check_run_target_permission(
        "cruxible_procedure_run",
        instance_id,
        lambda: procedure_run_target_rung(get_playbill_manager().get(instance_id), name, at),
    )
    return _attributed_actor(instance_id, "Procedure run")


def _run_procedure(
    instance_id: str,
    name: str,
    *,
    request: ProcedureRunRequest,
    actor: GovernedActorContext,
    workspace_file_reader: WorkspaceFileReader | None,
) -> contracts.ProcedureRunState:
    manager = get_playbill_manager()
    result = service_run_playbill_procedure(
        manager.get(instance_id),
        name=name,
        request=request,
        actor_context=actor,
        provider_runtime_operator=manager.provider_runtime_operator(),
        workspace_file_reader=workspace_file_reader,
        caller_rung=get_current_mode().value - 1,
        can_read_restricted=_permits("cruxible_body_read_restricted", instance_id=instance_id),
    )
    instance = manager.get(instance_id)
    consumption_context = ConsumptionContextV1(
        actor_context=actor,
        access_profile_id=coverage_access_profile().profile_id,
    )
    if consumption_receipts_enabled():
        record_consumption(
            instance,
            context=consumption_context,
            operation="playbill.procedure.run.resolve",
            coordinate=result.coordinate,
            artifacts=consumption_artifacts_for_dependency_closure(
                instance,
                result.coordinate,
                procedure_path(name),
            ),
        )
    else:
        note_consumption_unobserved(
            instance, context=consumption_context, coordinate=result.coordinate
        )
    return _withhold_run_values(
        instance_id, contracts.ProcedureRunState.model_validate(result.model_dump(mode="json"))
    )


def _withhold_run_values(
    instance_id: str, state: contracts.ProcedureRunState
) -> contracts.ProcedureRunState:
    """C14: a run that read restricted Captures answers without their derived values."""

    from cruxible_core.service.discovery.runs import run_values_withheld, withhold_run_values

    return withhold_run_values(
        state,
        run_values_withheld(
            get_playbill_manager().get(instance_id),
            state.run_id,
            _access(instance_id, include_body=True),
            source_observations=state.source_observations,
        ),
    )


def playbill_procedure_run_status(
    instance_id: str,
    run_id: str,
) -> contracts.ProcedureRunState:
    """One run's state; another principal's enabling credential is withheld as on its card."""

    from cruxible_core.service.discovery.runs import procedure_run_status

    check_permission("cruxible_get", instance_id=instance_id)
    return procedure_run_status(
        get_playbill_manager().get(instance_id),
        run_id,
        viewer=_operational_viewer(instance_id),
        access=_access(instance_id, include_body=True),
    )


def playbill_procedure_run_replay(
    instance_id: str,
    run_id: str,
) -> contracts.ProcedureRunReplayResult:
    """Re-execute a recorded run's pinned original Provider code (read-only)."""

    from cruxible_core.service.procedures.procedure_replay import (
        service_replay_playbill_procedure_run,
    )

    check_permission("cruxible_get", instance_id=instance_id)
    manager = get_playbill_manager()
    return service_replay_playbill_procedure_run(
        manager.get(instance_id),
        run_id=run_id,
        access=_access(instance_id, include_body=True),
        operator=manager.provider_runtime_operator(),
    )


def playbill_procedure_run_replay_inputs(
    instance_id: str,
    run_id: str,
) -> contracts.ProcedureRunReplayInputs:
    """Return a recorded run's pinned historical inputs and recorded output (read-only)."""

    from cruxible_core.service.procedures.procedure_replay import (
        service_playbill_procedure_run_replay_inputs,
    )

    check_permission("cruxible_get", instance_id=instance_id)
    return service_playbill_procedure_run_replay_inputs(
        get_playbill_manager().get(instance_id),
        run_id=run_id,
        access=_access(instance_id, include_body=True),
    )


def playbill_procedure_measure(
    instance_id: str,
    name: str,
    *,
    request: contracts.ProcedureMeasureRequest,
) -> contracts.ProcedureMeasureResult:
    """Evaluate due measurements, persist their resolutions, and credit one run.

    The served due/pending/resume door: a retry replays the standing
    resolution and reading rather than minting a second one, and a crash
    between the two appends resumes at the reading.
    """

    check_permission("cruxible_procedure_measure", instance_id=instance_id)
    actor_context = _attributed_actor(instance_id, "Measurement evaluation")
    return service_measure_playbill_procedure(
        get_playbill_manager().get(instance_id),
        name=name,
        request=request,
        actor_context=actor_context,
        recorded_at=actor_context.timestamp,
    )


def playbill_procedure_dispose(
    instance_id: str,
    name: str,
    *,
    request: contracts.ProcedureResolutionDispositionRequest,
) -> contracts.ProcedureResolutionDispositionResult:
    """Record the reviewing principal's upheld/overturned judgment and reason."""
    from cruxible_core.service.procedures.resolution_dispositions import (
        service_dispose_procedure_resolution,
    )

    check_permission("cruxible_procedure_dispose", instance_id=instance_id)
    actor_context = _attributed_actor(instance_id, "Resolution review")
    return service_dispose_procedure_resolution(
        get_playbill_manager().get(instance_id),
        name=name,
        request=request,
        actor_context=actor_context,
        recorded_at=actor_context.timestamp,
    )


def playbill_procedure_readings(
    instance_id: str,
    name: str,
    *,
    request: contracts.ProcedureReadingsRequest,
) -> contracts.ProcedureReadingsResult:
    """Inspect measurement standing and retained readings. Never writes."""

    check_permission("cruxible_procedure_readings", instance_id=instance_id)
    return service_list_playbill_procedure_readings(
        get_playbill_manager().get(instance_id),
        name=name,
        request=request,
        evaluation_time=_evaluation_time(None),
    )


def playbill_line_enable(
    instance_id: str, line: str, *, dry_run: bool | None = None, at: str | None = None
) -> contracts.LineEnablement:
    """Enable a Line forward-only under the calling credential."""

    check_permission("cruxible_line_enable", instance_id=instance_id)
    from cruxible_core.runtime.line_arms import current_arm_principal
    from cruxible_core.service.procedures.line_dispatch import service_enable_line

    with change_entry(dry_run, "direct"):
        # Resolved behind the guards: a principal claim's check opens the instance.
        actor = _write_actor_context(instance_id)
        if actor is None:
            raise AuthenticationError("Enabling a Line requires an authenticated actor identity")
        manager = get_playbill_manager()
        return service_enable_line(
            manager.get(instance_id),
            line,
            principal=current_arm_principal(),
            actor=actor,
            now=_evaluation_time(None),
            daemon_id=manager.consumer_runner.daemon_id,
            dry_run=dry_run,
            at=at,
        )


def playbill_line_disable(
    instance_id: str, line: str, *, dry_run: bool | None = None, at: str | None = None
) -> contracts.LineEnablement:
    """Stop a Line admitting work on its own; admitted runs are not cancelled."""

    check_permission("cruxible_line_disable", instance_id=instance_id)
    from cruxible_core.service.procedures.line_dispatch import service_disable_line

    with change_entry(dry_run, "direct"):
        actor = _write_actor_context(instance_id)
        if actor is None:
            raise AuthenticationError("Disabling a Line requires an authenticated actor identity")
        return service_disable_line(
            get_playbill_manager().get(instance_id),
            line,
            actor=actor,
            now=_evaluation_time(None),
            dry_run=dry_run,
            at=at,
        )


def playbill_line_evaluate(
    instance_id: str, line: str, *, request: contracts.LineEvaluateRequest
) -> contracts.LineEvaluateResult:
    """Evaluate a Line's Triggers over a range: a dry run reads, otherwise it enqueues.

    A dry run is a read; enqueueing records dispatch state, so it needs governed write.
    """

    check_permission(
        "cruxible_line_evaluate",
        instance_id=instance_id,
        required_override=None if request.dry_run else PermissionMode.GOVERNED_WRITE,
    )
    actor = None if request.dry_run else _attributed_actor(instance_id, "Evaluation")
    from cruxible_core.service.procedures.line_dispatch import service_evaluate_line

    return service_evaluate_line(
        get_playbill_manager().get(instance_id),
        line,
        request,
        actor=actor,
        now=_evaluation_time(None),
    )


def playbill_read_events(
    instance_id: str,
    *,
    after: str | None = None,
    types: frozenset[str] | None = None,
    limit: int = 100,
) -> contracts.InstanceEventsResponseV1:
    check_permission("cruxible_events", instance_id=instance_id)
    ring = InstanceEventRing.for_instance(get_playbill_manager().get(instance_id))
    return ring.read_after(after, types=types, limit=limit)


def playbill_inbox_list(
    instance_id: str,
    *,
    line: str | None = None,
    status: contracts.InboxItemStatus | None = None,
    limit: int = contracts.INBOX_LIST_DEFAULT_LIMIT,
    cursor: str | None = None,
) -> contracts.InboxList:
    check_permission("cruxible_inbox_list", instance_id=instance_id)
    from cruxible_core.service.procedures.line_inbox import service_list_inbox

    return service_list_inbox(
        get_playbill_manager().get(instance_id),
        line=line,
        status=status,
        limit=limit,
        cursor=cursor,
        access=_access(instance_id, include_body=True),
    )


def playbill_inbox_get(instance_id: str, item_id: str) -> contracts.InboxItem:
    check_permission("cruxible_inbox_get", instance_id=instance_id)
    from cruxible_core.service.procedures.line_inbox import service_get_inbox_item

    return service_get_inbox_item(
        get_playbill_manager().get(instance_id),
        item=item_id,
        access=_access(instance_id, include_body=True),
    )


def _inbox_actor(instance_id: str) -> GovernedActorContext:
    return _attributed_actor(instance_id, "An inbox disposition")


def playbill_inbox_ack(
    instance_id: str, item_id: str, *, reason: str | None = None
) -> contracts.InboxDispositionResult:
    check_permission("cruxible_inbox_ack", instance_id=instance_id)
    from cruxible_core.service.procedures.line_inbox import service_acknowledge_inbox_item

    return service_acknowledge_inbox_item(
        get_playbill_manager().get(instance_id),
        item=item_id,
        reason=reason,
        actor_context=_inbox_actor(instance_id),
        decided_at=utc_now(),
    )


def playbill_inbox_dismiss(
    instance_id: str, item_id: str, *, reason: str
) -> contracts.InboxDispositionResult:
    check_permission("cruxible_inbox_dismiss", instance_id=instance_id)
    from cruxible_core.service.procedures.line_inbox import service_dismiss_inbox_item

    return service_dismiss_inbox_item(
        get_playbill_manager().get(instance_id),
        item=item_id,
        reason=reason,
        actor_context=_inbox_actor(instance_id),
        decided_at=utc_now(),
    )


def playbill_inbox_link(
    instance_id: str, item_id: str, *, target: contracts.InboxLinkTarget
) -> contracts.InboxDispositionResult:
    check_permission("cruxible_inbox_link", instance_id=instance_id)
    from cruxible_core.service.procedures.line_inbox import service_link_inbox_item

    return service_link_inbox_item(
        get_playbill_manager().get(instance_id),
        item=item_id,
        target=target,
        actor_context=_inbox_actor(instance_id),
        decided_at=utc_now(),
    )


def playbill_line_dispatch(
    instance_id: str, line: str, *, request: contracts.LineDispatchRequest
) -> contracts.LineDispatchResult:
    check_permission("cruxible_line_dispatch", instance_id=instance_id, audit_success=False)
    # A shared hosted profile with no isolated execution backend cannot run
    # customer code at all; refuse at the served boundary so the operator gets
    # the mapped error instead of a node refusal buried in a run journal.
    enforce_customer_code_execution_supported()
    _check_run_target_permission(
        "cruxible_line_dispatch",
        instance_id,
        lambda: line_run_target_rung(get_playbill_manager().get(instance_id), line),
    )
    actor = _attributed_actor(instance_id, "Dispatch")
    from cruxible_core.service.procedures.line_dispatch import service_dispatch_line

    manager = get_playbill_manager()
    try:
        workspace_file_reader = manager.workspace_file_reader(instance_id)
    except WorkspaceFileReadRefused:
        workspace_file_reader = None
    result = service_dispatch_line(
        manager.get(instance_id),
        line,
        request,
        actor=actor,
        now=_evaluation_time(None),
        caller_rung=get_current_mode().value - 1,
        provider_runtime_operator=manager.provider_runtime_operator(),
        workspace_file_reader=workspace_file_reader,
    )
    access = _access(instance_id, include_body=True)
    if not access.can_read_restricted and any(item.run_id is not None for item in result.items):
        from cruxible_core.service.discovery.runs import (
            procedure_run_status,
            run_values_withheld,
        )

        inst = manager.get(instance_id)
        redacted_items = []
        changed = False
        for item in result.items:
            if (
                item.run_id is not None
                and run_values_withheld(inst, item.run_id, access) is not None
            ):
                redacted_state = procedure_run_status(inst, item.run_id, viewer=None, access=access)
                redacted_items.append(
                    item.model_copy(
                        update={
                            "gate_outcome": redacted_state.gate_outcome,
                            "detail": (
                                "details withheld (body_restricted)"
                                if item.detail is not None
                                else None
                            ),
                        }
                    )
                )
                changed = True
            else:
                redacted_items.append(item)
        if changed:
            return result.model_copy(update={"items": tuple(redacted_items)})
    return result


def _compact_run_state(state: contracts.ProcedureRunState) -> contracts.ProcedureRunState:
    """Collapse raw outcomes, egress children, findings, and large results for compact runs."""

    from collections import Counter

    from cruxible_client.contracts.operational_reads import (
        summarize_terminal_egress,
        trim_run_result_preview,
    )

    outcome_counts = Counter(str(item.get("event_kind", "unknown")) for item in state.outcomes)
    preview, truncated = trim_run_result_preview(state.result)
    egress_summary = [summarize_terminal_egress(item) for item in state.terminal_egress]
    return state.model_copy(
        update={
            "outcomes": [],
            "outcomes_count": len(state.outcomes),
            "outcomes_by_kind": dict(sorted(outcome_counts.items())),
            "terminal_egress": [],
            "terminal_egress_summary": egress_summary,
            "result": preview,
            "result_truncated": truncated,
            "receipt": None,
            "findings": [],
        }
    )


def playbill_line_run(
    instance_id: str,
    line_identity_digest: str,
    *,
    request: LineRunRequest,
) -> contracts.ProcedureRunState:
    check_permission("cruxible_line_run", instance_id=instance_id, audit_success=False)
    # A shared hosted profile with no isolated execution backend cannot run
    # customer code at all; refuse at the served boundary so the operator gets
    # the mapped error instead of a node refusal buried in a run journal.
    enforce_customer_code_execution_supported()
    _check_run_target_permission(
        "cruxible_line_run",
        instance_id,
        lambda: line_run_target_rung(get_playbill_manager().get(instance_id), line_identity_digest),
    )
    actor = _attributed_actor(instance_id, "Line run")
    manager = get_playbill_manager()
    try:
        workspace_file_reader = manager.workspace_file_reader(instance_id)
    except WorkspaceFileReadRefused:
        # Reader construction is operational, exactly as on the direct lane:
        # a Line with no workspace occurrence still runs, and a workspace
        # occurrence gets its typed binding refusal inside the run journal.
        workspace_file_reader = None
    result = service_run_playbill_line(
        manager.get(instance_id),
        path_identity_digest=line_identity_digest,
        request=request,
        actor_context=actor,
        caller_rung=get_current_mode().value - 1,
        provider_runtime_operator=manager.provider_runtime_operator(),
        workspace_file_reader=workspace_file_reader,
        evaluation_instant_skew=manager.procedure_run_config().evaluation_instant_skew,
    )
    state = _withhold_run_values(
        instance_id, contracts.ProcedureRunState.model_validate(result.model_dump(mode="json"))
    )
    return _compact_run_state(state) if request.compact else state


def playbill_runbook_run(instance_id: str, name: str) -> RunbookRunResult:
    """Run one accepted Runbook now, step by step, under the caller's authority (D-R36).

    Each Line step is the caller's manual Line run, gated per step as ``line
    run`` gates it; the run stops on the first failure or review.
    """

    from cruxible_core.service.runbooks import service_run_runbook

    check_permission("cruxible_runbook_run", instance_id=instance_id, audit_success=False)
    enforce_customer_code_execution_supported()
    if get_capability_ceiling() < PermissionMode.GOVERNED_WRITE:
        # Every step is a run that retains its journal (or a journal fire), so a
        # read-only daemon refuses a Runbook run before reading any definition.
        check_permission(
            "cruxible_runbook_run",
            instance_id=instance_id,
            required_override=PermissionMode.GOVERNED_WRITE,
        )
    actor = _attributed_actor(instance_id, "Runbook run")
    manager = get_playbill_manager()
    try:
        workspace_file_reader = manager.workspace_file_reader(instance_id)
    except WorkspaceFileReadRefused:
        workspace_file_reader = None
    return service_run_runbook(
        manager.get(instance_id),
        name=RunbookRunRequest(runbook=name).runbook,
        actor_context=actor,
        caller_rung=get_current_mode().value - 1,
        provider_runtime_operator=manager.provider_runtime_operator(),
        workspace_file_reader=workspace_file_reader,
        evaluation_instant_skew=manager.procedure_run_config().evaluation_instant_skew,
        body_access=_access(instance_id, include_body=True),
    )


def playbill_runbook_preview(instance_id: str, name: str) -> RunbookPreview:
    """The Runbook's static preview: definitions only, nothing executed (D-R36).

    Beyond definitions it stats each workspace file a step reads, with the
    daemon's own reader: present, absent or refused, never a byte read.
    """

    from cruxible_core.service.runbook_preview import service_preview_runbook

    check_permission("cruxible_runbook_preview", instance_id=instance_id)
    manager = get_playbill_manager()
    try:
        workspace_file_reader = manager.workspace_file_reader(instance_id)
    except WorkspaceFileReadRefused:
        # No reader: each workspace-file input reports no_workspace.
        workspace_file_reader = None
    return service_preview_runbook(
        manager.get(instance_id),
        name=RunbookRunRequest(runbook=name).runbook,
        workspace_file_reader=workspace_file_reader,
    )


def _caller_authoring_refusal(instance_id: str) -> AuthoringRefusal | None:
    """Why this caller cannot author here, as whoami reports it, less the tier.

    ``next`` gates each repair's tier itself; this is the rest -- an unbound
    credential, an unconfigured, unregistered or inactive principal, or a
    decommissioned instance -- which refuses every repair that writes.
    """

    try:
        refusal = playbill_whoami(instance_id).authoring_refusal
    except AuthenticationError:
        return None
    if (
        refusal is None
        or normalize_code(refusal.code) == "cruxible.identity.permission_insufficient"
    ):
        return None
    return refusal


def playbill_next_claim(
    instance_id: str, item_id: str, *, ttl_seconds: int | None = None
) -> contracts.WorkLeaseResult:
    check_permission("cruxible_next_claim", instance_id=instance_id)
    return service_work_lease(
        get_playbill_manager().get(instance_id),
        action="claim",
        item_id=item_id,
        principal_id=_attributed_actor_id(instance_id),
        ttl_seconds=ttl_seconds,
    )


def playbill_next_renew(
    instance_id: str,
    item_id: str,
    *,
    ttl_seconds: int | None = None,
    lease_token: str | None = None,
) -> contracts.WorkLeaseResult:
    check_permission("cruxible_next_renew", instance_id=instance_id)
    return service_work_lease(
        get_playbill_manager().get(instance_id),
        action="renew",
        item_id=item_id,
        principal_id=_attributed_actor_id(instance_id),
        ttl_seconds=ttl_seconds,
        lease_token=lease_token,
    )


def playbill_next_release(
    instance_id: str, item_id: str, *, lease_token: str | None = None, force: bool = False
) -> contracts.WorkLeaseResult:
    check_permission("cruxible_next_release", instance_id=instance_id)

    # The Cloud surface records nested permission checks as conditional.
    def require_force_release() -> None:
        check_permission("cruxible_next_force_release", instance_id=instance_id)

    if force:
        require_force_release()
    return service_work_lease(
        get_playbill_manager().get(instance_id),
        action="release",
        item_id=item_id,
        principal_id=_attributed_actor_id(instance_id),
        lease_token=lease_token,
        force=force,
    )


def playbill_get_work_lease_policy(instance_id: str) -> contracts.WorkLeasePolicy:
    check_permission("cruxible_work_lease_policy", instance_id=instance_id)
    _require_writer(instance_id)
    return get_playbill_manager().get(instance_id).work_lease_policy()


def playbill_set_work_lease_policy(
    instance_id: str, policy: contracts.WorkLeasePolicy
) -> contracts.WorkLeasePolicy:
    check_permission("cruxible_work_lease_policy", instance_id=instance_id)
    _require_writer(instance_id)
    return get_playbill_manager().get(instance_id).set_work_lease_policy(policy)


def playbill_next(
    instance_id: str,
    *,
    request: NextRequest | Mapping[str, object],
) -> contracts.NextResult:
    check_permission("cruxible_next", instance_id=instance_id)
    lane_state, lane_code, lane_detail = (
        get_playbill_manager().provider_runtime_operator().lane_status()
    )
    # The caller's principal comes from the authenticated transport, as
    # `whoami` resolves it, so no request can ask for another signer's work.
    actor = _actor_context()
    try:
        workspace_file_reader = get_playbill_manager().workspace_file_reader(instance_id)
    except WorkspaceFileReadRefused:
        # No reader: no workspace-file row can be checked.
        workspace_file_reader = None
    result = service_playbill_next(
        get_playbill_manager().get(instance_id),
        request=validate_playbill_next_request(request),
        provider_lane=contracts.ProviderLaneStatus(
            state=lane_state,
            code=lane_code,
            detail=lane_detail,
        ),
        caller_principal_id=None if actor is None else actor.actor_id,
        consumers_running=get_playbill_manager().consumer_runner.running,
        caller_rung=get_current_mode().value - 1,
        caller_authoring_refusal=_caller_authoring_refusal(instance_id),
        workspace_file_reader=workspace_file_reader,
        body_access=_access(instance_id, include_body=True),
    )
    return contracts.NextResult.model_validate(result.model_dump(mode="json"))


def playbill_duplicates(
    instance_id: str,
    *,
    request: DuplicatesAuditRequest | Mapping[str, object],
) -> DuplicatesAuditResult:
    """One page of the post-hoc duplicates audit of one kind; a pure, bounded read."""

    check_permission("cruxible_duplicates", instance_id=instance_id)
    from cruxible_core.service.discovery.duplicates import service_duplicates_audit

    return service_duplicates_audit(get_playbill_manager().get(instance_id), request=request)


def playbill_block_observe(
    instance_id: str,
    *,
    request: PlaybillBlockObserveRequestV1 | Mapping[str, object],
) -> contracts.BlockObserveResult:
    """Record the declared blocks `block sync`/`block repin` read, for block churn."""

    check_permission("cruxible_block_observe", instance_id=instance_id)
    parsed = validate_playbill_block_observe_request(request)
    with change_entry(parsed.dry_run, "direct"):
        result = service_observe_playbill_blocks(
            get_playbill_manager().get(instance_id),
            request=parsed,
            actor_context=_attributed_actor(instance_id, "Recording block observations"),
        )
    return contracts.BlockObserveResult.model_validate(result.model_dump(mode="json"))


def playbill_audit(
    instance_id: str,
    *,
    request: PlaybillAuditRequestV1 | Mapping[str, object],
) -> contracts.AuditResult:
    check_permission("cruxible_audit", instance_id=instance_id)
    actor = _actor_context()
    if actor is None:
        raise AuthenticationError("Cruxible audit reads require an attributed actor")
    parsed = validate_playbill_audit_request(request)
    result = service_playbill_audit(
        get_playbill_manager().get(instance_id),
        request=parsed,
        actor_context=actor,
    )
    return contracts.AuditResult.model_validate(result.model_dump(mode="json"))


def playbill_since(
    instance_id: str,
    *,
    request: contracts.SinceRequest | Mapping[str, object],
) -> contracts.SinceResult:
    check_permission("cruxible_since", instance_id=instance_id)
    parsed = validate_playbill_since_request(request)
    return service_playbill_since(get_playbill_manager().get(instance_id), request=parsed)


def playbill_resolve_coverage(
    instance_id: str,
    *,
    observations: tuple[WorkingSourceObservation, ...],
    at: AcceptedCoordinate | None = None,
    budget: CoverageCardBudget | None = None,
    scan_budget: CoverageScanBudget | None = None,
    only_observed_sources: bool = True,
) -> contracts.CoverageResult:
    """Resolve one batch of working-set observations into the current coverage result.

    The one vendor-neutral coverage operation of §11.7. Every request form it
    has to serve -- a file read with a line/range selection, a grep result
    batch, a set of changed filesystem paths, an explicit source occurrence, and
    a working-set scope -- arrives here already reduced by the adapter to
    observations and the spans they carry, because an adapter contains no
    semantic logic and this operation reads no filesystem.

    A successful outer call appends local, idempotent per-artifact consumption
    receipts.  They add no authority and enter no accepted-state or answer
    digest; they only account for which accepted artifacts this service
    actually delivered.

    The access profile is derived from this surface's read authority and is
    never accepted from the caller, so a request cannot widen its own
    disclosure.
    """

    check_permission("cruxible_read", instance_id=instance_id)
    instance = get_playbill_manager().get(instance_id)
    result = service_resolve_playbill_coverage(
        instance,
        instance_id=instance_id,
        observations=observations,
        at=at,
        budget=budget,
        scan_budget=scan_budget,
        access=_access(instance_id, include_body=True),
        only_observed_sources=only_observed_sources,
    )
    claim_paths = tuple(
        address.artifact_path
        for span in result.spans
        for card in span.cards
        for address in card.claim_addresses
    )
    _record_consumed_paths(
        instance_id,
        operation="playbill.coverage.resolve",
        coordinate=result.at,
        paths=claim_paths,
    )
    obs_digests: dict[str, str] = {}
    obs_b64: dict[str, str] = {}
    for obs in observations:
        if obs.source.plane == "external":
            obs_digests[obs.source.identity] = obs.content_digest
            obs_b64[obs.source.identity] = obs.content_base64
    verified_sources: dict[str, tuple[str, frozenset[tuple[str, int]]]] = {}
    verified_bytes: dict[str, bytes] = {}
    ambiguous_source_ids: set[str] = set()
    for span in result.spans:
        if span.request.source.plane != "external":
            continue
        source_id = span.request.source.identity
        if source_id in ambiguous_source_ids:
            continue
        if source_id in verified_sources:
            verified_sources.pop(source_id, None)
            verified_bytes.pop(source_id, None)
            ambiguous_source_ids.add(source_id)
            continue
        source_digest = obs_digests.get(source_id)
        if source_digest is None:
            continue
        # When coverage is scoped to observed sources (the served default), a
        # partial span whose sole reason is ``evidence_index_truncated`` means
        # only foreign/unobserved exact-bytes Captures were omitted -- every
        # citation naming this observed source was loaded and scanned completely,
        # so its verified same-source anchors and source bytes are sound.
        scoped_foreign_only = (
            only_observed_sources
            and span.health == "partial"
            and span.coverage.reason_codes == ("evidence_index_truncated",)
        )
        if (span.health != "complete" and not scoped_foreign_only) or span.omitted_card_count != 0:
            continue
        proved = {
            (proof.commitment_digest, proof.byte_length)
            for proof in span.commitment_scan_proofs
            if proof.complete and proof.source == span.request.source
        }
        occurrences_by_key: dict[tuple[str, int], set[str]] = {}
        for card in span.cards:
            if (
                card.match_state in {"exact", "candidate"}
                and card.observed_source == span.request.source
                and card.observed_commitment_digest is not None
                and card.observed_commitment_digest == card.expected_commitment_digest
                and card.line_overlay is not None
                and card.occurrence_identity_digest is not None
            ):
                key = (
                    card.observed_commitment_digest,
                    card.line_overlay.end_byte - card.line_overlay.start_byte,
                )
                if key in proved:
                    occurrences_by_key.setdefault(key, set()).add(card.occurrence_identity_digest)
        unique_verified = frozenset(key for key, ids in occurrences_by_key.items() if len(ids) == 1)
        verified_sources[source_id] = (source_digest, unique_verified)
        raw_b64 = obs_b64.get(source_id)
        if raw_b64 is not None:
            verified_bytes[source_id] = base64.b64decode(raw_b64, validate=True)
    observation_receipt = (
        instance.record_coverage_observation(
            coordinate_oid=result.at.git_oid,
            verified_sources=verified_sources,
            source_bytes=verified_bytes,
        )
        if verified_sources
        else None
    )
    return contracts.CoverageResult(
        coordinate=contracts.AcceptedCoordinate.model_validate(result.at.model_dump(mode="json")),
        result=result.model_dump(mode="json"),
        claims=coverage_claim_lines(instance, result),
        observation_receipt=observation_receipt,
    )


def playbill_export_floor(
    instance_id: str,
    *,
    at: AcceptedCoordinate | None = None,
    include: tuple[contracts.FloorExportPart, ...] = (),
) -> contracts.FloorExport:
    """Return the deterministic floor as base64 bytes keyed by floor path.

    The service returns a path-to-bytes map and writes nothing; materializing a
    directory from this contract is the client's act, never the daemon's.
    """

    check_permission("cruxible_read", instance_id=instance_id)
    # Document bodies are read at the read tier (C14): the floor always carries them.
    files = service_export_playbill_floor(
        get_playbill_manager().get(instance_id),
        at=at,
        include=include,
        access=_access(instance_id, include_body=True),
    )
    manifest = json.loads(files[MANIFEST_PATH])
    return contracts.FloorExport(
        tag=manifest["format"],
        coordinate=contracts.AcceptedCoordinate.model_validate(manifest["coordinate"]),
        manifest=manifest,
        files=[
            contracts.FloorFile(
                path=path,
                content_base64=base64.b64encode(content).decode("ascii"),
            )
            for path, content in files.items()
        ],
    )


def playbill_floor_delta(
    instance_id: str,
    *,
    at: AcceptedCoordinate | None = None,
    base_generation: int | None = None,
    base_renderer: str | None = None,
) -> FloorDelta:
    """Return what brings a client's floor at ``base_generation`` to ``at`` (default: head).

    Deterministic for (head, base): the files whose ``changed_at`` is after the
    base, the paths dropped since, and both manifest digests; or, for a
    missing, unknown, newer or foreign-renderer base, the whole floor.
    """

    check_permission("cruxible_read", instance_id=instance_id)
    instance = get_playbill_manager().get(instance_id)
    head = AcceptedCoordinate.from_internal(instance.accepted_coordinate()) if at is None else at
    return service_playbill_floor_delta(
        instance, head=head, base_generation=base_generation, base_renderer=base_renderer
    )


def _credential_principal_resolver(instance_id: str) -> Callable[[str], str | None]:
    """Resolve a runtime credential of this instance to the principal it is bound to."""

    from cruxible_core.server.credentials import get_runtime_credential_store

    store = get_runtime_credential_store()

    def resolve(credential_id: str) -> str | None:
        # Revoked records still name their principal: a rotation revokes the
        # arming credential, and its principal keeps seeing its own arms.
        record = store.get(credential_id)
        if record is None or record.instance_id != instance_id:
            return None
        return record.principal_id

    return resolve


def _operational_viewer(instance_id: str) -> OperationalViewer:
    """Who reads operational state here, as the transport authenticated them.

    Arming credentials are shown only to an admin, themselves, or another
    credential bound to the same principal: only a bearer credential bound to
    a principal sees that principal's other credentials; an unbound
    credential or a claim never does.
    """

    from cruxible_core.service.discovery.operational_viewer import OperationalViewer

    auth = get_current_auth_context()
    bearer = auth if auth is not None and auth.credential_type == "runtime_credential" else None
    bound_to = None if bearer is None else bearer.principal_id
    return OperationalViewer(
        credential_id=None if bearer is None else bearer.credential_id,
        admin=get_current_mode() >= PermissionMode.ADMIN,
        principal_id=bound_to,
        credential_principal=(
            None if bound_to is None else _credential_principal_resolver(instance_id)
        ),
    )


def playbill_get(instance_id: str, *, request: GetRequest, extended: bool = True) -> GetResult:
    """One governed thing by reference; a Document body needs body-read permission."""

    return _playbill_get(instance_id, request=request, extended=extended)


def _playbill_get(
    instance_id: str,
    *,
    request: GetRequest,
    subject_suggestions: bool = True,
    extended: bool = True,
) -> GetResult:
    """Shared get execution; only the internal batch may suppress Subject suggestions."""

    from cruxible_core.service.discovery.get import service_playbill_get_with_path

    check_permission("cruxible_get", instance_id=instance_id)
    # Consumption is recorded at the full coordinate, which a summary answer
    # leaves out unless the caller asked for it.
    result, consumed_path = service_playbill_get_with_path(
        get_playbill_manager().get(instance_id),
        request=request.model_copy(update={"full_coordinate": True}),
        # Document bodies are read at the read tier (C14); a restricted
        # CaptureKind's bytes are withheld per Capture without the key.
        access=_access(instance_id, include_body=True),
        viewer=_operational_viewer(instance_id),
        subject_suggestions=subject_suggestions,
        extended=extended,
    )
    read_at = result.accepted_coordinate
    assert read_at is not None
    if not request.full_coordinate and request.detail != "proof":
        result = result.model_copy(update={"accepted_coordinate": None})
    consumed_ops: dict[str, ConsumptionOperation] = {
        "claim": "playbill.claim.get",
        "subject": "playbill.subject.get",
        "claim_type": "playbill.claim_type.get",
        "query": "playbill.query_definition.get",
    }
    if result.kind in consumed_ops and consumed_path and request.detail != "history":
        _record_consumed_paths(
            instance_id,
            operation=consumed_ops[result.kind],
            coordinate=AcceptedCoordinate.model_validate(read_at.model_dump()),
            paths=(consumed_path,),
        )
    return result


def playbill_get_batch(
    instance_id: str, *, request: GetBatchRequest, extended: bool = True
) -> GetBatchResult:
    """Several references at one coordinate: each is one ``get``, pinned to the first's."""

    from contextlib import nullcontext

    from cruxible_client.contracts.errors import ReadRefusalError
    from cruxible_core.service.read_refusals import resolve_read_coordinate

    check_permission("cruxible_get", instance_id=instance_id)
    instance = get_playbill_manager().get(instance_id)
    scope = getattr(instance, "projection_scope", None)
    results: list[GetResult] = []
    missing: list[str] = []
    with scope() if scope is not None else nullcontext():
        resolved_internal = resolve_read_coordinate(instance, at=request.at)
        pinned = contracts.AcceptedCoordinate.model_validate(
            AcceptedCoordinate.from_internal(resolved_internal).model_dump(mode="json")
        )
        for ref in request.refs:
            try:
                result = _playbill_get(
                    instance_id,
                    request=GetRequest(
                        ref=ref,
                        detail=request.detail,
                        at=pinned,
                        evaluation_time=request.evaluation_time,
                        surface=request.surface,
                        full_coordinate=True,
                    ),
                    subject_suggestions=request.subject_suggestions,
                    extended=extended,
                )
            except ReadRefusalError as exc:
                if request.allow_missing and exc.error_code == "cruxible.get.ref_not_found":
                    missing.append(ref)
                    continue
                raise
            if result.accepted_coordinate is not None:
                pinned = result.accepted_coordinate
            results.append(result)
    return GetBatchResult(coordinate=pinned, results=tuple(results), missing=tuple(missing))


__all__ = [name for name in globals() if name.startswith("playbill_")]
