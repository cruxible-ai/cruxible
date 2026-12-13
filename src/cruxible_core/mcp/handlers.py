"""MCP handler implementations."""

from __future__ import annotations

import base64
import os
import threading
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, TypeVar, cast

from pydantic import BaseModel, TypeAdapter, ValidationError

from cruxible_client import CruxibleClient, contracts
from cruxible_client._safe_files import ContainmentError, HeldRoot
from cruxible_client.advanced import observe_next_workspace
from cruxible_client.artifacts import unpack_artifact
from cruxible_client.authoring.attestations import (
    local_attestation_signer_from_environment,
)
from cruxible_client.authoring.bind import bind_catalogued_selection_input
from cruxible_client.authoring.blocks import repin_projection_block, sync_projection_blocks
from cruxible_client.authoring.doc_writes import write_workspace
from cruxible_client.authoring.examples import (
    authoring_example,
    authoring_example_note,
    normalize_authoring_example_name,
)
from cruxible_client.authoring.files import (
    compile_client_file_context,
    load_file_catalog,
    mapped_root_aliases,
)
from cruxible_client.authoring.folder_identity import (
    VerifiedFolderIdentity,
)
from cruxible_client.authoring.links import (
    LINK_ONE_LANE,
    GuidanceLinkOutcome,
    about_link_request,
    link_guides,
)
from cruxible_client.authoring.principal_settings import principal_key, principal_key_missing
from cruxible_client.authoring.sdk_types import SourceSelectionError
from cruxible_client.authoring.selectors import WorkspaceFiles
from cruxible_client.authoring.signing import LocalEd25519ApprovalSigner
from cruxible_client.authoring.vocabulary_file import (
    vocabulary_apply_for,
    vocabulary_export_for,
    vocabulary_plan_for,
)
from cruxible_client.authoring.workspace import (
    daemon_floor_delivery,
    floor_export_parts,
    inspect_workspace_floor,
    observe_next_workspace_with_coverage,
    workspace_catalog_files,
    workspace_floor_freshness,
    workspace_vocabulary_at,
    workspace_vocabulary_freshness,
    write_workspace_floor,
    write_workspace_floor_delta,
)
from cruxible_client.compatibility import check_daemon_compatibility
from cruxible_client.contracts.artifacts import parse_artifact_identity
from cruxible_client.contracts.attestations import (
    ApprovalStatement,
    parse_approval_attestation,
)
from cruxible_client.contracts.authoring.inputs import AuthoringInput, ClaimInput
from cruxible_client.contracts.authoring.models import BlockDetachResult, BlockSyncResult
from cruxible_client.contracts.authoring_landing import (
    AuthoringAccept,
    AuthoringProposed,
    AuthoringRefused,
    landing_for_surface,
)
from cruxible_client.contracts.backlinks import BacklinksResult
from cruxible_client.contracts.builtin_claim_types import BuiltinClaimTypeName
from cruxible_client.contracts.capture_contract_inputs import CaptureContractInputRecord
from cruxible_client.contracts.capture_erasure import CaptureEraseRequest, CaptureEraseResult
from cruxible_client.contracts.capture_reads import CaptureRead, CaptureReadRequest
from cruxible_client.contracts.claim_attestations import (
    ClaimAttestationAppendResult,
    ClaimStance,
)
from cruxible_client.contracts.declared_blocks import (
    BlockRepinResult,
)
from cruxible_client.contracts.documents import DocumentShell
from cruxible_client.contracts.duplicates import (
    DUPLICATES_AUDIT_DEFAULT_LIMIT,
    DuplicatesAuditResult,
)
from cruxible_client.contracts.errors import ReviewedCandidateChanged, WriteRefusalError
from cruxible_client.contracts.file_catalog import FileCatalog, FileCompilationBundle
from cruxible_client.contracts.get_reads import (
    ByteRange,
    GetRequest,
    GetResult,
)
from cruxible_client.contracts.governance import governance_identifier
from cruxible_client.contracts.kits import (
    KIT_AUTOMATION_TEMPLATE_MAX_BYTES,
    KitAddRequest,
    KitBuildRequest,
    KitBuildResult,
    KitBundle,
    KitChangeResult,
    KitRemoveRequest,
    KitStatus,
)
from cruxible_client.contracts.principals import (
    PRINCIPAL_ID_ENV,
    PRINCIPAL_KEY_ENV,
    AuthoringRefusal,
)
from cruxible_client.contracts.provider_installation import (
    ProviderCatalog,
    ProviderInstallRequest,
    ProviderInstallResult,
    ProviderMoveRequest,
    ProviderMoveResult,
    ProviderRetireRequest,
    ProviderRetireResult,
)
from cruxible_client.contracts.query.definitions import QueryDefinitionSpec
from cruxible_client.contracts.repairs import RepairOperation, hand_edit_repair
from cruxible_client.contracts.runbooks import RunbookPreview, RunbookRunResult
from cruxible_client.contracts.temporal import parse_datetime
from cruxible_client.contracts.types import PrincipalRecord
from cruxible_client.contracts.validation_messages import validation_lines
from cruxible_client.contracts.vocabulary_file import (
    VocabularyApplyResult,
    VocabularyExportResult,
    VocabularyPlan,
)
from cruxible_client.contracts.write import (
    AboutChange,
    FileEvidence,
    RetireRequest,
    SectionEvidence,
    SetRequest,
    SnapshotEvidence,
    WriteAccept,
    WriteOutcome,
    WriteRequest,
    as_write_request,
)
from cruxible_client.errors import DaemonOperationScopeError as ClientDaemonOperationScopeError
from cruxible_client.errors import ServerUnreachableError
from cruxible_client.kits import (
    KIT_ARTIFACT,
    check_kit_updates,
    kit_automation_template,
    resolve_kit_image,
    stage_kit_providers,
    with_automation_template,
)
from cruxible_client.transport.http import configured_principal_id
from cruxible_core import __version__
from cruxible_core.adapters.block_detach import detach_projection_pages
from cruxible_core.claims.claim_type_inputs import (
    ClaimTypeInputRecord,
)
from cruxible_core.claims.claim_type_migrations import ClaimTypeMigrationRequest
from cruxible_core.coverage.adapter import WorkingSourceObservation
from cruxible_core.coverage.contracts import CoverageAccessProfile, CoverageCardBudget
from cruxible_core.coverage.indexes import CoverageScanBudget
from cruxible_core.coverage.workspace import (
    bindings_from_mapping,
    observe_workspace,
)
from cruxible_core.errors import ConfigError, DaemonOperationScopeError, DataValidationError
from cruxible_core.kits.base_kit import bundled_kit_reference
from cruxible_core.mcp.daemon import (
    DaemonUnavailableError,
    configured_daemon_target,
    forget_local_daemon,
    resolve_daemon_target,
)
from cruxible_core.mcp.identity import (
    McpIdentity,
    environment_names_identity,
    folder_candidate,
    forget_verified_identities,
    local_identity,
    verified_folder_identity,
)
from cruxible_core.mcp.init import run_mcp_init
from cruxible_core.mcp.permissions import (
    PermissionMode,
    check_permission,
    get_capability_ceiling,
)
from cruxible_core.mcp.results import (
    McpConsoleResult,
    McpInitResult,
    McpServerInfoResult,
    McpWhoAmIResult,
)
from cruxible_core.mcp.target import configured_instance_id
from cruxible_core.mcp.workspace import (
    MCP_KEY_DIR_ENV,
    mcp_approval_key_dir,
    mcp_custody_forbidden_roots,
    mcp_floor_workspace_root,
    mcp_workspace_root,
    optional_mcp_workspace_root,
    resolve_workspace_path,
)
from cruxible_core.server.config import get_runtime_bearer_token
from cruxible_core.server.playbill_request_models import (
    CompilerUpgradeRequest,
)
from cruxible_core.service.discovery.since import validate_playbill_since_request
from cruxible_core.service.procedures.procedure_runs import (
    LineRunRequest,
    ProcedureRunRequest,
)

_client_cache: CruxibleClient | None = None
_client_cache_key: tuple[str | None, ...] | None = None
_client_cache_lock = threading.RLock()
ResultT = TypeVar("ResultT")
_AUTHORING_INPUT: TypeAdapter[AuthoringInput] = TypeAdapter(AuthoringInput)
_CLAIM_TYPE_MIGRATION: TypeAdapter[ClaimTypeMigrationRequest] = TypeAdapter(
    ClaimTypeMigrationRequest
)


def reset_client_cache() -> None:
    global _client_cache, _client_cache_key
    with _client_cache_lock:
        if _client_cache is not None:
            _client_cache.close()
        _client_cache = None
        _client_cache_key = None
        forget_local_daemon()
        forget_verified_identities()


def _identity_and_client() -> tuple[McpIdentity, CruxibleClient]:
    """The daemon client and who it acts as (`cruxible_core.mcp.identity`).

    The daemon is configured, found, or started (`cruxible_core.mcp.daemon`).
    The principal is the environment's, else the bound folder's record, checked
    against the daemon's principal registry before any call acts as it.
    """

    global _client_cache, _client_cache_key
    target = resolve_daemon_target()
    token = get_runtime_bearer_token()
    source, principal_id, candidate = local_identity(target=target, token=token)
    ceiling = _permission_ceiling()
    cache_key = (target.server_url, target.server_socket, token, principal_id, ceiling)
    with _client_cache_lock:
        if _client_cache is None or _client_cache_key != cache_key:
            if _client_cache is not None:
                _client_cache.close()
            fresh = CruxibleClient(
                base_url=target.server_url,
                socket_path=target.server_socket,
                token=token,
                principal_id=principal_id,
                permission_ceiling=ceiling,
            )
            try:
                # One /version request per client: a daemon on another contract
                # refuses before the first real request.
                check_daemon_compatibility(fresh)
            except BaseException:
                fresh.close()
                _client_cache = None
                _client_cache_key = None
                raise
            _client_cache = fresh
            _client_cache_key = cache_key
        client = _client_cache
    if candidate is None:
        return McpIdentity(source=source, principal_id=principal_id), client
    verified = verified_folder_identity(candidate, target=target, client=client)
    return McpIdentity(source="folder", principal_id=principal_id, folder=verified), client


def _permission_ceiling() -> Literal["read_only", "governed_write", "graph_write"] | None:
    """This server's ``CRUXIBLE_MODE`` cap, sent with every daemon request when below admin.

    The daemon then serves each request at the lower of the cap and the
    request's own authority, so a tool this server serves can have no effect a
    hidden tool would (a write's activation, a run's effects): the cap is
    authority, not only which tools are listed.
    """

    cap = get_capability_ceiling()
    return None if cap >= PermissionMode.ADMIN else cast(Any, cap.name.lower())


def _get_client() -> CruxibleClient:
    """The daemon client: configured, found, or started (`cruxible_core.mcp.daemon`)."""

    return _identity_and_client()[1]


def _mcp_identity() -> McpIdentity:
    """Who this adapter acts as; a folder record is checked against its daemon first."""

    return _identity_and_client()[0]


def _mcp_landing(result: ResultT) -> ResultT:
    """A result whose landing outcome names its next step: spelled as this tool's call.

    The daemon spells a submit's or propose's ``outcome.next`` for the CLI; the
    structured ``next_repair`` beside it is what this server respells.
    """

    outcome = getattr(result, "outcome", None)
    if not isinstance(outcome, AuthoringProposed | AuthoringRefused) or not isinstance(
        result, BaseModel
    ):
        return result
    return result.model_copy(update={"outcome": landing_for_surface(outcome, "mcp")})


def _daemon_call(
    remote_call: Callable[[CruxibleClient], ResultT],
    *,
    operation_name: str,
) -> ResultT:
    """Run one operation on the daemon; every MCP tool takes this one path."""

    try:
        try:
            client = _get_client()
        except DaemonUnavailableError:
            raise
        except ConfigError as exc:
            raise ConfigError(f"{exc} Required by {operation_name}.") from exc
        return _mcp_landing(remote_call(client))
    except ServerUnreachableError as exc:
        configured = configured_daemon_target()
        if configured is not None:
            detail = (
                f"{exc.reason} (needed by {operation_name}; the daemon is configured by "
                f"{configured.source}, so none is started in its place)"
            )
        else:
            # The found or started daemon went away: the next call finds or starts one.
            reset_client_cache()
            detail = f"{exc.reason} (needed by {operation_name}; the next call looks again)"
        raise ServerUnreachableError(exc.target, detail) from exc


def _daemon_version() -> str:
    """The daemon's public version probe."""

    return _daemon_call(
        lambda client: client.version(), operation_name="daemon version probe (GET /version)"
    )


def handle_server_info() -> McpServerInfoResult:
    """Answer a daemon-scope caller with daemon metadata, a scoped one with its instance."""

    try:
        daemon = _daemon_call(
            lambda client: client.server_info(), operation_name="cruxible_server_info"
        )
    except (ClientDaemonOperationScopeError, DaemonOperationScopeError) as exc:
        scope = exc.credential_scope
        return McpServerInfoResult(
            scope="instance",
            instance_id=scope,
            adapter_version=__version__,
            daemon_version=_daemon_version(),
            host=_daemon_call(
                lambda client: client.show_host(scope), operation_name="cruxible_server_info"
            ),
            identity=_playbill_whoami(scope),
        )
    return McpServerInfoResult(
        scope="daemon",
        instance_id=configured_instance_id(),
        adapter_version=__version__,
        daemon_version=daemon.version,
        daemon=daemon,
    )


def handle_playbill_store_body(instance_id: str, content_base64: str) -> contracts.CasObjectResult:
    try:
        content = base64.b64decode(content_base64, validate=True)
    except ValueError as exc:
        raise DataValidationError("Cruxible body is not canonical base64") from exc
    return _daemon_call(
        lambda client: client.store_body(instance_id, content), operation_name="cruxible_body_store"
    )


def handle_playbill_provider_catalog(instance_id: str) -> ProviderCatalog:
    return _daemon_call(
        lambda client: client.list_provider_packages(instance_id),
        operation_name="cruxible_provider_list",
    )


def handle_playbill_provider_install(
    instance_id: str,
    request: ProviderInstallRequest,
) -> ProviderInstallResult:
    return _daemon_call(
        lambda client: client.install_provider(instance_id, request),
        operation_name="cruxible_provider_install",
    )


def handle_playbill_provider_retire(
    instance_id: str, request: ProviderRetireRequest
) -> ProviderRetireResult:
    return _daemon_call(
        lambda client: client.retire_provider(instance_id, request),
        operation_name="cruxible_provider_retire",
    )


def handle_playbill_provider_move(
    instance_id: str, request: ProviderMoveRequest
) -> ProviderMoveResult:
    return _daemon_call(
        lambda client: client.move_provider(instance_id, request),
        operation_name="cruxible_provider_move",
    )


def handle_playbill_kit_build(
    instance_id: str, request: KitBuildRequest, *, files: Sequence[str] = ()
) -> KitBuildResult:
    """Build the release; ``files`` (paths in this adapter's workspace) are carried
    as inert kit files, read here before the build so a bad path refuses first."""

    from cruxible_client.kits import add_kit_files, read_kit_build_files

    carried = read_kit_build_files(files, workspace=mcp_workspace_root()) if files else ()
    built = _daemon_call(
        lambda client: client.build_kit(instance_id, request), operation_name="cruxible_kit_build"
    )
    return built.model_copy(update={"bundle": add_kit_files(built.bundle, carried)})


def handle_playbill_kit_status(instance_id: str, *, offline: bool = False) -> KitStatus:
    """Installed kits; this adapter looks up newer releases of registry-sourced ones."""

    status = _daemon_call(
        lambda client: client.kit_status(instance_id), operation_name="cruxible_kit_status"
    )
    return check_kit_updates(status, offline=offline)


def handle_playbill_kit_add(
    instance_id: str,
    request: KitAddRequest | None = None,
    *,
    reference: str | None = None,
    bundle: KitBundle | None = None,
    keep: Sequence[str] = (),
    keep_local_edits: bool = False,
    retire_dependents: Sequence[str] = (),
    keep_build: Sequence[str] = (),
    allow_downgrade: bool = False,
    dry_run: bool | None = None,
    at: str | None = None,
) -> KitChangeResult:
    """Install a kit by reference or bundle. This adapter reads the reference as
    ``kit add`` does: ``base`` (the base kit this core bundles), a local kit
    directory or OCI layout, else a registry reference it pulls and verifies.

    A commit stages the kit's bundled provider files in the daemon's body store
    first, so the daemon can install them; a preview sends none. The result
    carries the automation template's text; a bundle that declares a template
    without its bytes refuses before the daemon is called.
    """

    if request is not None:
        added = request
        return _daemon_call(
            lambda client: client.add_kit(instance_id, added), operation_name="cruxible_kit_add"
        )
    if (reference is None) == (bundle is None):
        raise DataValidationError("kit add takes exactly one of reference or bundle")
    source = None
    if reference is not None:
        # ``base`` is the base kit this core bundles, read before any directory or registry.
        bundled = bundled_kit_reference(reference)
        if bundled is not None:
            bundle, source = bundled
        else:
            image, source = resolve_kit_image(reference)
            bundle = unpack_artifact(KIT_ARTIFACT, image)
    assert bundle is not None
    resolved = bundle
    # Checked before the daemon, so a bad template refuses before anything is proposed.
    template = kit_automation_template(resolved)

    def add(client: CruxibleClient) -> KitChangeResult:
        staged = (
            stage_kit_providers(client, instance_id, resolved)
            if dry_run is False
            else resolved.model_copy(update={"provider_files": ()})
        )
        return client.add_kit(
            instance_id,
            KitAddRequest(
                bundle=staged,
                source=source,
                keep=tuple(sorted(set(keep))),
                keep_local_edits=keep_local_edits,
                retire_dependents=tuple(sorted(set(retire_dependents))),
                keep_build=tuple(sorted(set(keep_build))),
                allow_downgrade=allow_downgrade,
                dry_run=dry_run,
                at=at,
            ),
        )

    return with_automation_template(_daemon_call(add, operation_name="cruxible_kit_add"), template)


def handle_playbill_kit_remove(instance_id: str, request: KitRemoveRequest) -> KitChangeResult:
    return _daemon_call(
        lambda client: client.remove_kit(instance_id, request), operation_name="cruxible_kit_remove"
    )


def handle_playbill_propose_document(
    instance_id: str,
    shell: dict[str, Any],
    proposal_name: str,
    source_compilation_digest: str | None,
    *,
    dry_run: bool | None = None,
    at: str | None = None,
    accept: AuthoringAccept = "if_allowed",
) -> contracts.ProposalInspection:
    document = DocumentShell.model_validate(shell)
    return _daemon_call(
        lambda client: client.propose_document(
            instance_id,
            shell=document.model_dump(mode="json"),
            proposal_name=proposal_name,
            source_compilation_digest=source_compilation_digest,
            dry_run=dry_run,
            at=at,
            accept=accept,
        ),
        operation_name="cruxible_document_propose",
    )


def handle_playbill_review(
    instance_id: str,
    proposal_id: str,
    *,
    include_body: bool | None,
    item_reasons_after: str | None = None,
    item_reasons_limit: int | None = None,
    detail: bool = False,
    summary_after: str | None = None,
    summary_group: str | None = None,
    rows_after: str | None = None,
    rows_limit: int = 5,
    groups_limit: int = 5,
    findings_after: str | None = None,
    changes_from: int = 0,
    changes_limit: int | None = None,
    definitions_from: int = 0,
    groups: bool = False,
    include_changes: bool = True,
    include_blast_radius: bool = True,
) -> contracts.ProposalReviewResponse:
    def _review(client: CruxibleClient) -> contracts.ProposalReviewResponse:
        extra_limit: dict[str, Any] = (
            {} if changes_limit is None else {"changes_limit": changes_limit}
        )
        if include_changes and include_blast_radius:
            return client.review_proposal(
                instance_id,
                proposal_id,
                include_body=include_body,
                detail=detail,
                changes_from=changes_from,
                definitions_from=definitions_from,
                groups=groups,
                summary_after=summary_after,
                summary_group=summary_group,
                rows_after=rows_after,
                rows_limit=rows_limit,
                groups_limit=groups_limit,
                findings_after=findings_after,
                item_reasons_after=item_reasons_after,
                item_reasons_limit=item_reasons_limit,
                **extra_limit,
            )
        return client.review_proposal(
            instance_id,
            proposal_id,
            include_body=include_body,
            detail=detail,
            changes_from=changes_from,
            definitions_from=definitions_from,
            groups=groups,
            include_changes=include_changes,
            include_blast_radius=include_blast_radius,
            summary_after=summary_after,
            summary_group=summary_group,
            rows_after=rows_after,
            rows_limit=rows_limit,
            groups_limit=groups_limit,
            findings_after=findings_after,
            item_reasons_after=item_reasons_after,
            item_reasons_limit=item_reasons_limit,
            **extra_limit,
        )

    return _daemon_call(
        _review,
        operation_name="cruxible_proposal_review",
    )


def handle_playbill_prepare_approval(
    instance_id: str,
    proposal_id: str,
    *,
    signer_id: str,
    include_body: bool,
    reviewed_candidate_digest: str | None = None,
) -> contracts.ApprovalChallenge:
    from cruxible_client.contracts.errors import ProposalStale

    def _prepare(client: CruxibleClient) -> contracts.ApprovalChallenge:
        try:
            return client.prepare_approval(
                instance_id,
                proposal_id,
                signer_id=signer_id,
                include_body=include_body,
                reviewed_candidate_digest=reviewed_candidate_digest,
            )
        except ProposalStale as exc:
            workspace = optional_mcp_workspace_root()
            if (
                workspace is None
                or exc.reason != "cruxible.repin.workspace_observation_required"
                or not exc.required_workspace_sources
            ):
                raise
            observed, _scanned = observe_next_workspace_with_coverage(
                client,
                instance_id,
                workspace,
                only_source_ids=frozenset(exc.required_workspace_sources),
            )
            return client.prepare_approval(
                instance_id,
                proposal_id,
                signer_id=signer_id,
                include_body=include_body,
                reviewed_candidate_digest=reviewed_candidate_digest,
                workspace_observation=observed,
            )

    return _daemon_call(
        _prepare,
        operation_name="cruxible_proposal_approve_prepare",
    )


def handle_playbill_submit_approval(
    instance_id: str,
    proposal_id: str,
    attestation: dict[str, Any],
    *,
    hold: bool = False,
    reviewed_candidate_digest: str | None = None,
    required_workspace_sources: tuple[str, ...] = (),
) -> contracts.ProposalApprovalResult:
    from cruxible_client.contracts.errors import ProposalStale

    public_attestation = parse_approval_attestation(attestation)
    attestation_payload = public_attestation.model_dump(mode="json")

    def _submit(client: CruxibleClient) -> contracts.ProposalApprovalResult:
        submit_kwargs: dict[str, Any] = {}
        workspace = optional_mcp_workspace_root() if required_workspace_sources else None
        if workspace is not None and required_workspace_sources:
            observed_upfront, _scanned = observe_next_workspace_with_coverage(
                client,
                instance_id,
                workspace,
                only_source_ids=frozenset(required_workspace_sources),
            )
            submit_kwargs["workspace_observation"] = observed_upfront
        try:
            return client.submit_approval(
                instance_id,
                proposal_id,
                attestation=attestation_payload,
                hold=hold,
                reviewed_candidate_digest=reviewed_candidate_digest,
                **submit_kwargs,
            )
        except ProposalStale as exc:
            workspace = optional_mcp_workspace_root()
            if (
                workspace is None
                or exc.reason != "cruxible.repin.workspace_observation_required"
                or not exc.required_workspace_sources
            ):
                raise
            observed, _scanned = observe_next_workspace_with_coverage(
                client,
                instance_id,
                workspace,
                only_source_ids=frozenset(exc.required_workspace_sources),
            )
            return client.submit_approval(
                instance_id,
                proposal_id,
                attestation=attestation_payload,
                hold=hold,
                reviewed_candidate_digest=reviewed_candidate_digest,
                workspace_observation=observed,
            )

    return _daemon_call(
        _submit,
        operation_name="cruxible_proposal_approve_submit",
    )


def handle_playbill_approve(
    instance_id: str,
    proposal_id: str,
    *,
    signer_id: str | None,
    candidate_digest: str | None,
    hold: bool = False,
) -> contracts.ProposalApprovalResult:
    """Challenge, sign with the configured local key, and submit, as `proposal approve` does.

    Only the public attestation leaves this process; the key's bytes and path
    never enter a result or a log line.

    ``candidate_digest`` is the candidate the caller reviewed: the daemon then
    settles that candidate or refuses, naming the proposal that took its place
    at the head and whether its members are identical. Without it, a proposal
    the daemon proposed again at the head with identical members is signed here.
    """

    signer, private_key_path = _approval_signer_key(instance_id, signer_id)
    challenge = handle_playbill_prepare_approval(
        instance_id,
        proposal_id,
        signer_id=signer,
        include_body=False,
        reviewed_candidate_digest=candidate_digest,
    )
    statement = ApprovalStatement.model_validate(challenge.statement)
    if candidate_digest is not None and statement.payload_digest != candidate_digest:
        # The daemon refuses this itself; the key never signs past a challenge
        # that is not for the reviewed candidate, whatever served it.
        raise ReviewedCandidateChanged(
            proposal_id,
            reviewed_candidate_digest=candidate_digest,
            current_proposal_id=challenge.proposal_id,
            current_candidate_digest=statement.payload_digest,
        )
    principal = PrincipalRecord.model_validate(challenge.signer_principal)
    key_signer = LocalEd25519ApprovalSigner.open(
        signer_id=signer,
        private_key_path=private_key_path,
        expected_public_key=principal.public_key,
        forbidden_roots=mcp_custody_forbidden_roots(),
    )
    attestation = key_signer.sign(statement)
    # A signer registered after the proposal's base: the challenge landed it at
    # the head, and the landed proposal is the one this signature is for.
    req_sources = tuple(getattr(challenge, "required_workspace_sources", ()))
    submit_extra: dict[str, Any] = (
        {"required_workspace_sources": req_sources} if req_sources else {}
    )
    result = handle_playbill_submit_approval(
        instance_id,
        challenge.proposal_id,
        attestation.model_dump(mode="json"),
        hold=hold,
        reviewed_candidate_digest=candidate_digest,
        **submit_extra,
    )
    if (
        candidate_digest is None
        and isinstance(result, contracts.ProposalRecompiled)
        and result.status == "pending_review"
        and result.members_identical
        and result.proposal_id is not None
    ):
        # Nothing it touches changed since its base: the same change set landed
        # at the head under its author, and that candidate is the one to sign.
        landed = handle_playbill_prepare_approval(
            instance_id, result.proposal_id, signer_id=signer, include_body=False
        )
        landed_sources = tuple(getattr(landed, "required_workspace_sources", ()))
        landed_extra: dict[str, Any] = (
            {"required_workspace_sources": landed_sources} if landed_sources else {}
        )
        result = handle_playbill_submit_approval(
            instance_id,
            result.proposal_id,
            key_signer.sign(ApprovalStatement.model_validate(landed.statement)).model_dump(
                mode="json"
            ),
            hold=hold,
            **landed_extra,
        )
    return result


def _approval_signer_key(instance_id: str, signer_id: str | None) -> tuple[str, Path]:
    """Who signs and with which local key, by the lookup the CLI and the SDK share.

    The signer is ``signer_id``, else the principal this server acts as on the
    instance the call targets (the folder's when the folder is bound to that
    instance, or ``CRUXIBLE_PRINCIPAL_ID``), else the one key in
    ``CRUXIBLE_MCP_KEY_DIR``. Its key is ``<signer>.ed25519`` in
    ``CRUXIBLE_MCP_KEY_DIR``, the operator's explicit directory; otherwise the
    shared lookup decides, for the targeted instance: ``CRUXIBLE_PRINCIPAL_KEY``
    (never when the environment names another principal), the signer's
    remembered settings for that instance, then the folder record when it is
    that instance's and names the signer. A folder bound to another instance
    is no source: its same-named principal has another key.
    """

    folder = _folder_identity()
    key_dir = mcp_approval_key_dir() if os.environ.get(MCP_KEY_DIR_ENV) else None
    if folder is not None and folder.identity.instance_id != instance_id:
        folder = None
    signer = signer_id
    if signer is None and folder is not None:
        signer = folder.principal_id
    if signer is None:
        signer = configured_principal_id()
    if signer is None:
        if key_dir is None:
            raise ConfigError(
                "cruxible_proposal_approve: this MCP server acts as no principal; pass "
                "signer_id, or run `cruxible init` in this folder (an MCP server started "
                f"there signs as its owner), or set {PRINCIPAL_ID_ENV} and "
                f"{PRINCIPAL_KEY_ENV} in this server's environment (the env block of the "
                "MCP client config), as a principal's cruxible.env sets them"
            )
        signer = _sole_approval_signer(key_dir)
    try:
        governance_identifier(signer, label="signer_id")
    except ValueError as exc:
        raise DataValidationError(f"cruxible_proposal_approve: {exc}") from exc
    if key_dir is not None and (key_dir / f"{signer}.ed25519").is_file():
        return signer, key_dir / f"{signer}.ed25519"
    client = _get_client()
    found = principal_key(
        signer,
        instance_id=instance_id,
        server_url=client.base_url,
        server_socket=client.socket_path,
        # The bound folder's root (its record is .cruxible/identity.json).
        folder=None if folder is None else folder.record_path.parent.parent,
    )
    if found is None:
        raise ConfigError(
            "cruxible_proposal_approve: " + principal_key_missing(signer, client="mcp")
        )
    return signer, found.private_key_path


def _folder_identity() -> VerifiedFolderIdentity | None:
    """The bound folder's checked identity, when the environment names none.

    Only a configured daemon (the environment's or the binding's) can carry a
    folder record, so this never starts one to find out there is none.
    """

    if environment_names_identity(os.environ, token=get_runtime_bearer_token()):
        return None
    target = configured_daemon_target()
    if target is None or folder_candidate(os.environ, target=target) is None:
        return None
    return _mcp_identity().folder


def _sole_approval_signer(key_dir: Path) -> str:
    signers = sorted(path.name.removesuffix(".ed25519") for path in key_dir.glob("*.ed25519"))
    if len(signers) != 1:
        found = ", ".join(signers) if signers else "none"
        raise DataValidationError(
            "cruxible_proposal_approve: pass signer_id; the configured key directory holds "
            f"{len(signers)} approval keys (signers: {found})"
        )
    return signers[0]


def handle_playbill_activate(
    instance_id: str, proposal_id: str
) -> contracts.ProposalActivationResult:
    """Activation is a daemon act; the daemon's trigger delivers the floor."""

    from cruxible_client.contracts.errors import ProposalStale

    def _activate(client: CruxibleClient) -> contracts.ProposalActivationResult:
        try:
            return client.activate_proposal(instance_id, proposal_id)
        except ProposalStale as exc:
            workspace = optional_mcp_workspace_root()
            if (
                workspace is None
                or exc.reason != "cruxible.repin.workspace_observation_required"
                or not exc.required_workspace_sources
            ):
                raise
            observed, _scanned = observe_next_workspace_with_coverage(
                client,
                instance_id,
                workspace,
                only_source_ids=frozenset(exc.required_workspace_sources),
            )
            return client.activate_proposal(
                instance_id,
                proposal_id,
                workspace_observation=observed,
            )

    return _daemon_call(
        _activate,
        operation_name="cruxible_proposal_activate",
    )


def _playbill_whoami(instance_id: str) -> contracts.WhoAmI:
    return _daemon_call(lambda client: client.whoami(instance_id), operation_name="cruxible_whoami")


def handle_playbill_whoami(instance_id: str) -> McpWhoAmIResult:
    if environment_names_identity(os.environ, token=get_runtime_bearer_token()):
        source: Literal["environment", "folder", "none"] = "environment"
    else:
        # A folder record that cannot be used refuses here, before whoami answers.
        source = "folder" if _folder_identity() is not None else "none"
    identity = _playbill_whoami(instance_id)
    cap = get_capability_ceiling()
    # The daemon answers at this server's cap already (`_permission_ceiling`).
    effective = min(PermissionMode[identity.credential_permission_mode.upper()], cap)
    refusal = identity.authoring_refusal
    if cap < PermissionMode.GOVERNED_WRITE and (
        identity.can_author
        or (refusal is not None and refusal.code == "cruxible.identity.permission_insufficient")
    ):
        # It is this server's cap that stops authoring, so the repair is the
        # cap's, not a new credential.
        identity = identity.model_copy(
            update={"can_author": False, "authoring_refusal": _mode_cap_refusal(cap)}
        )
    return McpWhoAmIResult(
        instance_id=instance_id,
        adapter_version=__version__,
        daemon_version=_daemon_version(),
        identity=identity,
        identity_source=source,
        mode_cap=cast(Any, cap.name.lower()),
        effective_permission_mode=cast(Any, effective.name.lower()),
    )


def _mode_cap_refusal(cap: PermissionMode) -> AuthoringRefusal:
    """Why a server capped below governed_write cannot author, and how to lift the cap."""

    code: Literal["cruxible.identity.permission_insufficient"] = (
        "cruxible.identity.permission_insufficient"
    )
    change = (
        "set CRUXIBLE_MODE=governed_write (or higher) in this MCP server's environment "
        "(the env block of the MCP client config) and restart it"
    )
    return AuthoringRefusal(
        code=code,
        detail=(
            f"this MCP server runs at {cap.name.lower()} (CRUXIBLE_MODE), and authoring "
            f"needs governed_write; repair: {change}"
        ),
        repair=hand_edit_repair(code, required_change=change),
    )


def handle_playbill_orient(
    instance_id: str,
    *,
    kind: str | None = None,
    section: contracts.OrientSection | None = None,
    limit: int = contracts.ORIENT_DEFAULT_LIMIT,
    cursor: str | None = None,
    at: str | contracts.AcceptedCoordinate | None = None,
    evaluation_time: str | None = None,
) -> contracts.OrientResult:
    """The orient map, with its follow-up calls rendered as MCP tool calls."""

    from cruxible_core.mcp.curation import session_tool_names

    tools = tuple(sorted(session_tool_names()))
    try:
        workspace = optional_mcp_workspace_root()
    except ConfigError:
        workspace = None
    vocabulary_at = None if workspace is None else workspace_vocabulary_at(workspace)
    result = _daemon_call(
        lambda client: client.orient(
            instance_id,
            kind=kind,
            section=section,
            limit=limit,
            cursor=cursor,
            at=at,
            evaluation_time=evaluation_time,
            surface="mcp",
            caller_tools=tools,
            vocabulary_at=vocabulary_at,
        ),
        operation_name="cruxible_orient",
    )
    if workspace is None:
        return result
    return workspace_catalog_files(
        workspace,
        workspace_vocabulary_freshness(workspace, workspace_floor_freshness(workspace, result)),
    )


def handle_playbill_list_proposals(
    instance_id: str,
    status: str | None,
    *,
    limit: int = contracts.PROPOSAL_LIST_DEFAULT_LIMIT,
    cursor: str | None = None,
) -> contracts.ProposalList:
    normalized = cast(Any, status)
    return _daemon_call(
        lambda client: client.list_proposals(
            instance_id, status=normalized, limit=limit, cursor=cursor
        ),
        operation_name="cruxible_proposal_list",
    )


def handle_playbill_readmit_proposal(
    instance_id: str,
    proposal_id: str,
    *,
    dry_run: bool | None = None,
    at: str | None = None,
) -> contracts.ProposalReadmitResult:
    return _daemon_call(
        lambda client: client.readmit_proposal(instance_id, proposal_id, dry_run=dry_run, at=at),
        operation_name="cruxible_proposal_readmit",
    )


def handle_playbill_withdraw_proposal(
    instance_id: str,
    proposal_id: str,
    reason: str,
    *,
    reason_code: str | None = None,
    dry_run: bool | None = None,
    at: str | None = None,
) -> contracts.ProposalWithdrawResult:
    return _daemon_call(
        lambda client: client.withdraw_proposal(
            instance_id, proposal_id, reason=reason, reason_code=reason_code, dry_run=dry_run, at=at
        ),
        operation_name="cruxible_proposal_withdraw",
    )


def handle_playbill_reject_proposal(
    instance_id: str,
    proposal_id: str,
    reason: str,
    *,
    reason_code: str | None = None,
    dry_run: bool | None = None,
    at: str | None = None,
) -> contracts.ProposalRejectResult:
    return _daemon_call(
        lambda client: client.reject_proposal(
            instance_id, proposal_id, reason=reason, reason_code=reason_code, dry_run=dry_run, at=at
        ),
        operation_name="cruxible_proposal_reject",
    )


def handle_playbill_read_capture(instance_id: str, request: CaptureReadRequest) -> CaptureRead:
    return _daemon_call(
        lambda client: client.read_capture(instance_id, request),
        operation_name="cruxible_capture_read",
    )


def handle_playbill_erase_capture(
    instance_id: str, request: CaptureEraseRequest
) -> CaptureEraseResult:
    return _daemon_call(
        lambda client: client.erase_capture(instance_id, request),
        operation_name="cruxible_capture_erase",
    )


def handle_playbill_files_check(
    instance_id: str,
    *,
    bundle: dict[str, Any] | None = None,
    catalog_path: str | None = None,
    repository_root: str = ".",
    local_catalog_path: str | None = None,
    root_aliases: Mapping[str, str] | None = None,
) -> contracts.FileCheckResult:
    """Check a compiled bundle, or compile the workspace's catalogued files first."""

    if bundle is not None and (
        catalog_path is not None
        or repository_root != "."
        or local_catalog_path is not None
        or root_aliases
    ):
        raise DataValidationError(
            "a bundle is checked as given; catalog_path, repository_root, local_catalog_path "
            "and root_aliases apply only when compiling the workspace catalog"
        )
    frozen = (
        FileCompilationBundle.model_validate(bundle)
        if bundle is not None
        else handle_playbill_files_compile(
            instance_id,
            catalog_path=catalog_path,
            repository_root=repository_root,
            local_catalog_path=local_catalog_path,
            root_aliases=root_aliases or {},
        )
    )
    return _daemon_call(
        lambda client: client.check_file_bundle(instance_id, bundle=frozen.model_dump(mode="json")),
        operation_name="cruxible_files_check",
    )


def handle_playbill_files_propose(
    instance_id: str,
    *,
    file: str,
    proposal_name: str,
    catalog_path: str | None = None,
    repository_root: str = ".",
    local_catalog_path: str | None = None,
    root_aliases: Mapping[str, str] | None = None,
    dry_run: bool | None = None,
    at: str | None = None,
    accept: AuthoringAccept = "if_allowed",
) -> contracts.ProposalInspection:
    """Compile the workspace catalog here and propose one file as its Document.

    The adapter reads the files, so no file bytes travel through the caller.
    """

    from cruxible_client.authoring.files import FileProposeResolutionError, resolve_propose_file

    catalog, repository, aliases = _load_mcp_file_catalog_inputs(
        catalog_path=catalog_path,
        repository_root=repository_root,
        local_catalog_path=local_catalog_path,
        root_aliases=root_aliases,
    )
    frozen = _compile_mcp_file_catalog(
        instance_id,
        catalog=catalog,
        repository=repository,
        aliases=aliases,
    )

    def _propose(client: CruxibleClient) -> contracts.ProposalInspection:
        try:
            target = resolve_propose_file(
                file,
                bundle=frozen,
                catalog=catalog,
                repository_root=repository,
                aliases=aliases,
                client=client,
                instance_id=instance_id,
            )
        except FileProposeResolutionError as exc:
            raise DataValidationError(str(exc)) from exc
        return client.propose_file_bundle(
            instance_id,
            bundle=frozen.model_dump(mode="json"),
            file=target,
            proposal_name=proposal_name,
            dry_run=dry_run,
            at=at,
            accept=accept,
        )

    return _daemon_call(_propose, operation_name="cruxible_files_propose")


def handle_playbill_compiler_upgrade(
    instance_id: str,
    target_compiler_digest: str | None = None,
    base: dict[str, Any] | None = None,
    proposal_name: str | None = None,
    *,
    dry_run: bool | None = None,
    at: str | None = None,
) -> contracts.ProposalInspection:
    request = CompilerUpgradeRequest.model_validate(
        {
            "target": (
                None if target_compiler_digest is None else {"rule_digest": target_compiler_digest}
            ),
            "base": base,
            "proposal_name": proposal_name,
            "dry_run": dry_run,
            "at": at,
        }
    )
    return _daemon_call(
        lambda client: client.propose_compiler_upgrade(
            instance_id,
            target=request.target,
            base=request.base,
            proposal_name=proposal_name,
            dry_run=dry_run,
            at=at,
        ),
        operation_name="cruxible_compiler_upgrade",
    )


def handle_playbill_propose_principal_change(
    instance_id: str,
    principal: dict[str, Any],
    proposal_name: str,
    *,
    dry_run: bool | None = None,
    at: str | None = None,
) -> contracts.ProposalInspection:
    record = PrincipalRecord.model_validate(principal)
    return _daemon_call(
        lambda client: client.propose_principal_change(
            instance_id,
            principal=record.model_dump(mode="json"),
            proposal_name=proposal_name,
            dry_run=dry_run,
            at=at,
        ),
        operation_name="cruxible_principal_propose",
    )


def handle_playbill_propose_capture_contract(
    instance_id: str,
    input: dict[str, Any],
    proposal_name: str,
    *,
    dry_run: bool | None = None,
    at: str | None = None,
    accept: AuthoringAccept = "if_allowed",
) -> contracts.ProposalInspection:
    request = CaptureContractInputRecord.model_validate(input)
    return _daemon_call(
        lambda client: client.propose_capture_contract_input(
            instance_id,
            input=request.model_dump(mode="json", exclude_unset=True),
            proposal_name=proposal_name,
            dry_run=dry_run,
            at=at,
            accept=accept,
        ),
        operation_name="cruxible_capture_contract_propose",
    )


def handle_playbill_propose_claim_type(
    instance_id: str,
    input: dict[str, Any],
    proposal_name: str,
    *,
    dry_run: bool | None = None,
    at: str | None = None,
    accept: AuthoringAccept = "if_allowed",
) -> contracts.ClaimTypeInputProposalResult:
    request = ClaimTypeInputRecord.model_validate(input)
    return _daemon_call(
        lambda client: client.propose_claim_type_input(
            instance_id,
            input=request.model_dump(mode="json"),
            proposal_name=proposal_name,
            dry_run=dry_run,
            at=at,
            accept=accept,
        ),
        operation_name="cruxible_claim_type_propose",
    )


def handle_playbill_adopt_builtin_claim_type(
    instance_id: str,
    builtin: BuiltinClaimTypeName,
    proposal_name: str,
    *,
    dry_run: bool | None = None,
    at: str | None = None,
    accept: AuthoringAccept = "if_allowed",
) -> contracts.ClaimTypeInputProposalResult:
    """Propose a builtin ClaimType's exact envelope on an instance that lacks it."""

    return _daemon_call(
        lambda client: client.propose_builtin_claim_type(
            instance_id,
            builtin=builtin,
            proposal_name=proposal_name,
            dry_run=dry_run,
            at=at,
            accept=accept,
        ),
        operation_name="cruxible_claim_type_propose",
    )


def handle_playbill_migrate_claim_type(
    instance_id: str,
    request: dict[str, Any],
) -> contracts.ClaimTypeMigrationResponse:
    migration = _CLAIM_TYPE_MIGRATION.validate_python(request)
    return _daemon_call(
        lambda client: client.migrate_claim_type(
            instance_id,
            request=migration.model_dump(mode="json"),
        ),
        operation_name="cruxible_claim_type_migrate",
    )


def handle_playbill_claim_attest(
    instance_id: str,
    claim_id: str,
    stance: ClaimStance,
    *,
    because: str | None = None,
    evidence: Mapping[str, Any] | None = None,
    valid_until: datetime | None = None,
) -> ClaimAttestationAppendResult:
    """Attest the Claim on write's evidence options (D-R42), or on its own evidence."""

    from pydantic import TypeAdapter

    from cruxible_client.authoring.attestations import attest_claim
    from cruxible_client.contracts.write import Evidence

    try:
        parsed = None if evidence is None else TypeAdapter(Evidence).validate_python(evidence)
    except ValidationError as exc:
        raise DataValidationError(
            "cruxible_claim_attest: invalid evidence", errors=validation_lines(exc)
        ) from exc

    def call(client: Any) -> ClaimAttestationAppendResult:
        folder = _folder_identity()
        signer = local_attestation_signer_from_environment(
            client,
            instance_id,
            # A forbidden root for key custody; nothing under it is read.
            workspace_root=mcp_workspace_root(guard=False),
            private_key_path=None if folder is None else folder.private_key_path,
        )
        return attest_claim(
            client,
            instance_id,
            claim_id=claim_id,
            stance=stance,
            signer=signer,
            attested_at=datetime.now(UTC),
            because=because,
            evidence=parsed,
            # File and section evidence are read here, beside the workspace.
            workspace=mcp_workspace_root() if parsed is not None else None,
            valid_until=valid_until,
        )

    return _daemon_call(call, operation_name="cruxible_claim_attest")


def handle_playbill_authoring_example(
    name: contracts.AuthoringExampleName,
    *,
    claim_id: str | None = None,
    capture_digest: str | None = None,
) -> contracts.AuthoringExampleResult:
    normalized = cast(contracts.AuthoringExampleName, normalize_authoring_example_name(name))
    payload = authoring_example(
        normalized,
        claim_id=claim_id,
        capture_digest=capture_digest,
    )
    return contracts.AuthoringExampleResult(
        name=normalized, payload=payload, note=authoring_example_note(normalized)
    )


def handle_playbill_authoring_get(
    instance_id: str,
    intent_id: str,
) -> contracts.AuthoringIntentViewRecord:
    return _daemon_call(
        lambda client: client.get_authoring_intent(instance_id, intent_id),
        operation_name="cruxible_authoring_get",
    )


def handle_playbill_authoring_list(
    instance_id: str,
) -> contracts.AuthoringIntentListRecord:
    return _daemon_call(
        lambda client: client.list_pending_authoring_intents(instance_id),
        operation_name="cruxible_authoring_list",
    )


def handle_playbill_authoring_compile(
    instance_id: str,
    payload: dict[str, Any],
    *,
    intent_id: str | None,
) -> contracts.AuthoringPreflightResult:
    request = _AUTHORING_INPUT.validate_python(payload)
    return _daemon_call(
        lambda client: client.compile_authoring_input(
            instance_id,
            input=request.model_dump(mode="json"),
            intent_id=intent_id,
        ),
        operation_name="cruxible_authoring_compile",
    )


def handle_playbill_authoring_bind(
    instance_id: str,
    *,
    source_path: str,
    anchor: str,
    payload: ClaimInput,
    window_lines: int | None,
    occurrence: int | None = None,
) -> contracts.AuthoringPreflightResult:
    root = mcp_workspace_root()
    path = resolve_workspace_path(source_path, root=root, kind="file")
    bound = bind_catalogued_selection_input(
        payload,
        workspace=root,
        path=path,
        anchor=anchor,
        window_lines=window_lines,
        occurrence=occurrence,
    )
    return _daemon_call(
        lambda client: client.compile_authoring(
            instance_id,
            payload=bound.model_dump(mode="json"),
            intent_id=None,
        ),
        operation_name="cruxible_authoring_bind",
    )


def handle_playbill_authoring_preflight(
    instance_id: str,
    intent_id: str,
) -> contracts.AuthoringPreflightResult:
    return _daemon_call(
        lambda client: client.preflight_authoring_intent(instance_id, intent_id),
        operation_name="cruxible_authoring_preflight",
    )


def handle_playbill_authoring_submit(
    instance_id: str,
    *,
    payload: dict[str, Any] | None = None,
    intent_id: str | None = None,
    accept: AuthoringAccept = "if_allowed",
) -> contracts.AuthoringSubmitResultRecord:
    """Submit a payload directly, a staged intent, or a payload onto a staged intent."""

    if payload is None:
        if intent_id is None:
            raise ConfigError("cruxible_authoring_submit takes a payload, an intent_id, or both")
        staged = intent_id
        return _daemon_call(
            lambda client: client.submit_authoring_intent(instance_id, staged, accept=accept),
            operation_name="cruxible_authoring_submit",
        )
    request = _AUTHORING_INPUT.validate_python(payload)
    return _daemon_call(
        lambda client: client.submit_authoring_input(
            instance_id,
            input=request.model_dump(mode="json"),
            intent_id=intent_id,
            accept=accept,
        ),
        operation_name="cruxible_authoring_submit",
    )


#: The largest authoring file `cruxible_authoring_submit_file` reads: a kit's
#: automation template's own cap.
AUTHORING_FILE_MAX_BYTES = KIT_AUTOMATION_TEMPLATE_MAX_BYTES


def handle_playbill_authoring_submit_file(
    instance_id: str,
    path: str,
    *,
    accept: AuthoringAccept = "if_allowed",
) -> contracts.AuthoringSubmitResultRecord:
    """Submit the authoring input file at ``path`` in the workspace, as `authoring submit FILE`.

    The file (YAML or JSON, one tagless authoring input) is read beneath the
    workspace root through held descriptors: a normalized relative path, no
    symbolic link anywhere on it, at most ``AUTHORING_FILE_MAX_BYTES``.
    """

    import yaml

    name = "cruxible_authoring_submit_file"
    root = mcp_workspace_root()
    try:
        with HeldRoot(root) as held:
            raw = held.read(path, max_bytes=AUTHORING_FILE_MAX_BYTES + 1)
    except ContainmentError as exc:
        raise DataValidationError(f"{name}: {exc}") from exc
    except OSError as exc:
        raise DataValidationError(
            f"{name}: {path} is not a readable regular file in the workspace {root}: "
            f"{exc.strerror or exc}"
        ) from exc
    if len(raw) > AUTHORING_FILE_MAX_BYTES:
        raise DataValidationError(f"{name}: {path} is larger than {AUTHORING_FILE_MAX_BYTES} bytes")
    try:
        document = yaml.safe_load(raw.decode("utf-8"))
    except (UnicodeDecodeError, yaml.YAMLError) as exc:
        raise DataValidationError(f"{name}: {path} is not UTF-8 YAML or JSON: {exc}") from exc
    if not isinstance(document, dict):
        raise DataValidationError(f"{name}: {path} must contain one mapping")
    try:
        _AUTHORING_INPUT.validate_python(document)
    except ValidationError as exc:
        raise DataValidationError(
            f"{name}: {path} is not an authoring input (`cruxible_authoring_example` shows "
            "each shape)",
            errors=validation_lines(exc),
        ) from exc
    return handle_playbill_authoring_submit(instance_id, payload=document, accept=accept)


def handle_console(
    instance_id: str, *, stop: bool = False, no_open: bool = False
) -> McpConsoleResult:
    """`cruxible_console`: start, reuse or stop this process's listener (`mcp.console`)."""

    from cruxible_core.mcp.console import open_console, stop_console

    if stop:
        return stop_console(instance_id)
    identity = _mcp_identity()
    # Fail here, in the tool result, when the instance cannot be read at all.
    _daemon_call(lambda reader: reader.head(instance_id), operation_name="cruxible_console")
    return open_console(
        instance_id,
        target=resolve_daemon_target(),
        token=get_runtime_bearer_token(),
        principal_id=identity.principal_id,
        no_open=no_open,
    )


def handle_init(
    principal_id: str | None = None,
    *,
    reviewer_id: str | None = None,
    require_independent_approval: bool = False,
) -> McpInitResult:
    """`cruxible_init`: initialize the MCP workspace folder (`cruxible_core.mcp.init`)."""

    check_permission("cruxible_init")
    target = resolve_daemon_target()

    def call(fn: Callable[[CruxibleClient], Any], operation: str) -> Any:
        return _daemon_call(fn, operation_name=operation)

    return run_mcp_init(
        principal_id=principal_id,
        reviewer_id=reviewer_id,
        require_independent_approval=require_independent_approval,
        target=target,
        call=call,
    )


def handle_playbill_authoring_status(
    instance_id: str,
    intent_id: str,
) -> contracts.CandidateStatusRecord:
    return _daemon_call(
        lambda client: client.authoring_intent_status(instance_id, intent_id),
        operation_name="cruxible_authoring_status",
    )


def handle_playbill_block_repin(
    instance_id: str,
    *,
    block: str,
    file: str,
    claims: Sequence[str] | None = None,
    queries: Sequence[tuple[str, Mapping[str, object]]] | None = None,
    artifacts: Sequence[str] | None = None,
    currency_policy: Literal["warn", "require_current"] | None = None,
    backing_digest: str | None = None,
    render: bool = False,
    dry_run: bool | None = None,
) -> BlockRepinResult:
    """Repin one projection block adapter-side: this process computes the stamp (Q17).

    The page is named by its workspace path or its file catalog entry. The SDK
    reads the page and its backings, rewrites the marker and declares the block.
    """

    root = mcp_workspace_root()
    sources = WorkspaceFiles(root)
    source_id = sources.file_name(file)
    path = sources.path_for_file(source_id)
    stamp = _daemon_call(
        lambda client: repin_projection_block(
            client,
            instance_id,
            workspace=root,
            file=source_id,
            block_id=block,
            claims=claims,
            queries=queries,
            artifacts=None
            if artifacts is None
            else tuple(parse_artifact_identity(item) for item in artifacts),
            currency_policy=currency_policy,
            backing_digest=backing_digest,
            evaluation_time=datetime.now(UTC),
            render=render,
            dry_run=bool(dry_run),
        ),
        operation_name="cruxible_block_repin",
    )
    return BlockRepinResult(
        status="would_repin" if dry_run else "repinned",
        source_id=source_id,
        block_id=block,
        path=path.relative_to(root).as_posix(),
        declared_generation=stamp.declared_generation,
        stamp=stamp,
    )


#: Each block repair's wire arguments renamed to the MCP tool's own parameters,
#: so a repair is a call an agent makes as written. A wire argument the tool has
#: no parameter for is left out (a successor ambiguity's candidates stay in the
#: row's detail, where the caller picks the one ``backing_digest`` names).
_MCP_BLOCK_REPAIR_ARGUMENTS: Mapping[str, Mapping[str, str]] = {
    "cruxible.block.repin": {"source_id": "file", "block_id": "block", "claim": "claims"},
    "cruxible.block.depublish": {"source_id": "file_id", "block_id": "block_id"},
    "cruxible.block.sync": {"all": "all_files", "paths": "files"},
    "cruxible.block.detach": {"paths": "files"},
}


def _mcp_block_repair(repair: object) -> object:
    if not isinstance(repair, RepairOperation):
        return repair
    names = _MCP_BLOCK_REPAIR_ARGUMENTS.get(repair.operation)
    if names is None:
        return repair
    arguments = {names[key]: value for key, value in repair.arguments.items() if key in names}
    if repair.operation == "cruxible.block.repin" and repair.arguments.get("clear_claims"):
        arguments["claims"] = []
    return repair.model_copy(update={"arguments": arguments})


def _mcp_block_sync_result(result: BlockSyncResult) -> BlockSyncResult:
    """The sync rows with each repair spelled in this surface's tool arguments."""

    return result.model_copy(
        update={
            "items": tuple(
                item
                if item.repair is None
                else item.model_copy(update={"repair": _mcp_block_repair(item.repair)})
                for item in result.items
            )
        }
    )


def handle_playbill_block_sync(
    instance_id: str,
    *,
    files: Sequence[str] = (),
    all_files: bool = False,
) -> contracts.BlockSyncResult:
    """Check every block's backings adapter-side; reads only, edits no page.

    Detaching retired blocks edits pages, so it is its own write-tier tool
    (`handle_playbill_block_detach`), never a flag on this read.
    """

    root = mcp_workspace_root()
    paths = tuple(resolve_workspace_path(item, root=root, kind="file") for item in files)
    return _mcp_block_sync_result(
        _daemon_call(
            lambda client: sync_projection_blocks(
                client, instance_id, workspace=root, paths=paths, all_files=all_files
            ),
            operation_name="cruxible_block_sync",
        )
    )


def handle_playbill_block_detach(
    instance_id: str,
    *,
    files: Sequence[str],
    dry_run: bool | None = None,
    at: str | None = None,
) -> BlockDetachResult:
    """Remove retired blocks' markers from pages, keeping their bodies (R12 previewed).

    A preview reports what the edit would change and edits nothing. The
    outcome is pinned to the exact page bytes the adapter read -- the same
    bytes each replacement compare-and-swaps against -- so a commit carrying
    ``at`` refuses if any page changed since its preview, and a page edited
    after that check is left as it is.
    """

    if not files:
        raise DataValidationError("name at least one page to detach retired blocks from")
    root = mcp_workspace_root()
    pages = tuple(resolve_workspace_path(item, root=root, kind="file") for item in files)
    detached = _daemon_call(
        lambda client: detach_projection_pages(
            client, instance_id, root=root, pages=pages, dry_run=dry_run, at=at
        ),
        operation_name="cruxible_block_detach",
    )
    return detached.model_copy(update={"sync": _mcp_block_sync_result(detached.sync)})


def handle_playbill_block_depublish(
    instance_id: str,
    file_id: str,
    block_id: str,
    *,
    dry_run: bool | None = None,
    at: str | None = None,
) -> contracts.BlockDepublishResult:
    return _daemon_call(
        lambda client: client.depublish_block(
            instance_id, file_id, block_id, dry_run=dry_run, at=at
        ),
        operation_name="cruxible_block_depublish",
    )


def handle_playbill_backlinks(
    instance_id: str,
    *,
    ref: str | None,
    file: str | None,
    section: Sequence[str] | None,
    limit: int,
    cursor: str | None,
    at: contracts.AcceptedCoordinate | str | None,
) -> BacklinksResult:
    """Backlinks of one target; section rows are checked against the MCP workspace."""

    from cruxible_client.authoring.backlink_sections import observe_drift, section_source
    from cruxible_client.contracts.backlinks import BacklinksRequest

    workspace = optional_mcp_workspace_root()

    def _run(client: Any) -> BacklinksResult:
        try:
            request = BacklinksRequest(
                ref=ref,
                file=(
                    None
                    if file is None
                    else section_source(
                        workspace,
                        file,
                        client=client,
                        instance_id=instance_id,
                        at=at,
                        cursor=cursor,
                        allow_multiple=(section is None),
                    )
                ),
                section=None if section is None else tuple(section),
                limit=limit,
                cursor=cursor,
                at=at,
                surface="mcp",
            )
        except ValidationError as exc:
            raise DataValidationError(
                'Invalid backlinks request; example: {"ref": "kind/id"}, '
                '{"file": "notes.md"}, or {"file": "notes.md", "section": ["Triage"]}',
                errors=[
                    f"$.{'.'.join(str(part) for part in error['loc'])}: {error['msg']}"
                    for error in exc.errors(include_url=False)
                ],
            ) from exc
        raw = client.backlinks(instance_id, request=request)
        return observe_drift(raw, workspace, client=client, instance_id=instance_id)

    return _daemon_call(_run, operation_name="cruxible_backlinks")


def handle_playbill_get(
    instance_id: str,
    *,
    ref: str,
    detail: str = "summary",
    range: ByteRange | None = None,
    at: contracts.AcceptedCoordinate | str | None = None,
    evaluation_time: str | None = None,
    limit: int | None = None,
    cursor: str | None = None,
    field: str | None = None,
) -> GetResult:
    proof_full = detail in {"proof_full", "proof-full", "full"}
    try:
        request = GetRequest.model_validate(
            {
                "ref": ref,
                "detail": "proof" if proof_full else detail,
                "range": range,
                "at": at,
                "evaluation_time": evaluation_time,
                "surface": "mcp",
                "limit": limit,
                "cursor": cursor,
                "field": field,
            }
        )
    except ValidationError as exc:
        raise DataValidationError(
            "Invalid get request; example: "
            '{"ref": "CLM-0123abcd", "detail": "evidence"} or '
            '{"ref": "Document:design", "detail": "body", "range": {"start": 0, "end": 4096}}',
            errors=[
                f"$.{'.'.join(str(part) for part in error['loc'])}: {error['msg']}"
                for error in exc.errors(include_url=False)
            ],
        ) from exc

    def _run_get(client: Any) -> GetResult:
        res: GetResult = client.get(instance_id, request=request)
        if isinstance(res, GetResult) and (
            res.backlinks is not None or res.notes is not None or res.kind == "subject"
        ):
            from cruxible_client.authoring.backlink_sections import observe_get_drift

            # Section rows and note pointers checked against the MCP workspace, as
            # cruxible_backlinks does.
            res = observe_get_drift(
                res, optional_mcp_workspace_root(), client=client, instance_id=instance_id
            )
        return res

    result = _daemon_call(_run_get, operation_name="cruxible_get")
    if (
        isinstance(result, GetResult)
        and result.kind == "claim"
        and result.detail == "proof"
        and not proof_full
        and result.proof
    ):
        # S1: a Claim's proof is its verdict and cited Captures; proof_full is whole.
        from cruxible_client.contracts.get_text import claim_proof_summary

        return result.model_copy(update={"proof": claim_proof_summary(result.proof)})
    return result


def _playbill_query_request(
    tool: str, evaluation_time: str | None, fields: Mapping[str, Any]
) -> contracts.QueryRequest:
    try:
        return contracts.QueryRequest.model_validate(
            {
                **{name: value for name, value in fields.items() if value is not None},
                "evaluation_time": parse_datetime(evaluation_time),
            }
        )
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in error['loc']) or 'request'}: {error['msg']}"
            for error in exc.errors()
        )
        raise DataValidationError(f"{tool}: {problems}") from exc


def handle_playbill_query(
    instance_id: str,
    *,
    evaluation_time: str | None = None,
    **fields: Any,
) -> contracts.QueryResultRecord:
    """Build one typed compact or named ``query`` request and answer it."""
    request = _playbill_query_request("cruxible_query", evaluation_time, fields)
    return _daemon_call(
        lambda client: client.query(instance_id, request=request), operation_name="cruxible_query"
    )


_WRITE_EXAMPLES = {
    "cruxible_set": (
        '{"subject": "dev.roadmap_item/tidy-cli", "field": "adoption_state", '
        '"value": "adopted", "because": "Agreed in review."}'
    ),
    "cruxible_retire": (
        '{"target": "CLM-0123456789abcdef0123456789abcdef", "because": "Stated in error."}'
    ),
    "cruxible_write": (
        '{"changes": [{"op": "add", "subject": "dev.card/c1", "field": "governs", '
        '"value": "dev.roadmap_item/tidy-cli"}], "because": "Linked in review."}'
    ),
}

_WriteRequestT = TypeVar("_WriteRequestT", SetRequest, RetireRequest, WriteRequest)


def _write_request(
    model: type[_WriteRequestT], operation: str, fields: Mapping[str, Any]
) -> _WriteRequestT:
    """One typed write request for this surface, with its file evidence read here.

    The daemon never reads workspace files, so a ``file`` evidence is observed
    from the MCP workspace before the request leaves this adapter.
    """

    try:
        request = model.model_validate({**fields, "surface": "mcp"})
    except ValidationError as exc:
        raise DataValidationError(
            f"Invalid {operation.removeprefix('cruxible_')} request; example: "
            + _WRITE_EXAMPLES[operation],
            errors=[
                f"$.{'.'.join(str(part) for part in error['loc'])}: {error['msg']}"
                for error in exc.errors(include_url=False)
            ],
        ) from exc
    return request


def handle_playbill_set(instance_id: str, **fields: Any) -> WriteOutcome:
    """Put one value in one field of one Subject."""

    request = _write_request(SetRequest, "cruxible_set", fields)
    if isinstance(request.evidence, FileEvidence | SectionEvidence | SnapshotEvidence):
        # Through the workspace write, as cruxible_write: cited files and snapshots
        # are observed here and auto-registered into the governed ledger.
        return _daemon_call(
            lambda client: write_workspace(
                as_write_request(request),
                workspace=mcp_workspace_root(),
                submit=lambda observed: client.write(instance_id, request=observed),
                client=client,
                instance_id=instance_id,
            ),
            operation_name="cruxible_set",
        )
    return _daemon_call(
        lambda client: client.set(instance_id, request=request), operation_name="cruxible_set"
    )


def handle_playbill_retire(instance_id: str, **fields: Any) -> WriteOutcome:
    """End one live Claim, by ID or by its Subject and field."""

    request = _write_request(RetireRequest, "cruxible_retire", fields)
    return _daemon_call(
        lambda client: client.retire(instance_id, request=request), operation_name="cruxible_retire"
    )


def handle_playbill_write(instance_id: str, **fields: Any) -> WriteOutcome:
    """Apply create, set, add and retire changes as one change set."""

    request = _write_request(WriteRequest, "cruxible_write", fields)
    if not request.docs and not any(
        isinstance(c, AboutChange)
        or isinstance(
            getattr(c, "evidence", None), FileEvidence | SectionEvidence | SnapshotEvidence
        )
        for c in request.changes
    ):
        return _daemon_call(
            lambda client: client.write(instance_id, request=request),
            operation_name="cruxible_write",
        )
    return _daemon_call(
        lambda client: write_workspace(
            request,
            workspace=mcp_workspace_root(),
            submit=lambda observed: client.write(instance_id, request=observed),
            client=client,
            instance_id=instance_id,
        ),
        operation_name="cruxible_write",
    )


def handle_playbill_link(
    instance_id: str,
    *,
    source: str,
    about: Sequence[str] = (),
    guides: Sequence[str] = (),
    unlink: bool = False,
    because: str | None = None,
    proposal_name: str | None = None,
    dry_run: bool = False,
    accept: WriteAccept = "if_allowed",
    at: str | None = None,
) -> WriteOutcome | GuidanceLinkOutcome:
    """Link a section about Subjects (a note), or a registered page as guidance.

    The same code as ``cruxible link``: the about lane is one workspace write;
    the guides lane records the links in this workspace's catalog and proposes
    the Document's next revision, read and compiled here.
    """

    if bool(about) == bool(guides):
        raise WriteRefusalError(
            LINK_ONE_LANE,
            "link takes about (a section's note) or guides (a page's guidance), "
            + ("not both" if about else "and got neither"),
            repair_line="pass about with source FILE#Heading, or guides with source FILE",
        )
    if about:
        if because is None:
            raise DataValidationError("an about link records a note: give it because")
        request = about_link_request(
            source,
            subjects=about,
            unlink=unlink,
            because=because,
            dry_run=dry_run,
            accept=accept,
            at=at,
            surface="mcp",
        )
        return _daemon_call(
            lambda client: write_workspace(
                request,
                workspace=mcp_workspace_root(),
                submit=lambda observed: client.write(instance_id, request=observed),
                client=client,
                instance_id=instance_id,
            ),
            operation_name="cruxible_link",
        )
    if because is not None:
        raise DataValidationError(
            "because goes with about; a guides link is a Document proposal (name it with "
            "proposal_name)"
        )
    outcome = _daemon_call(
        lambda client: link_guides(
            client,
            instance_id,
            workspace=mcp_workspace_root(),
            source=source,
            guides=guides,
            unlink=unlink,
            proposal_name=proposal_name,
            dry_run=dry_run,
            accept=accept,
            at=at,
            surface="mcp",
        ),
        operation_name="cruxible_link",
    )
    return outcome.model_copy(update={"proposal": _mcp_landing(outcome.proposal)})


def handle_playbill_query_spec(
    instance_id: str,
    *,
    spec: QueryDefinitionSpec,
    evaluation_time: str | None = None,
    **fields: Any,
) -> contracts.QueryResultRecord:
    """Run one full QueryDefinition spec through the same ``query`` request path."""
    request = _playbill_query_request(
        "cruxible_query_spec", evaluation_time, {**fields, "spec": spec}
    )
    return _daemon_call(
        lambda client: client.query(instance_id, request=request),
        operation_name="cruxible_query_spec",
    )


def handle_playbill_sql(
    instance_id: str,
    *,
    sql: str,
    params: Sequence[contracts.SqlParam] | None = None,
    limit: int = contracts.SQL_DEFAULT_LIMIT,
    at: str | None = None,
    timeout_ms: int = contracts.SQL_DEFAULT_TIMEOUT_MS,
) -> contracts.SqlReadResponse:
    """Run one bounded, CTE-safe read-only SQL query against an accepted coordinate."""
    request = contracts.SqlReadRequest(
        sql=sql,
        params=tuple(params or ()),
        limit=limit,
        at=at,
        timeout_ms=timeout_ms,
    )
    return _daemon_call(
        lambda client: client.sql(instance_id, request=request),
        operation_name="cruxible_sql",
    )


def handle_playbill_procedure_run(
    instance_id: str,
    name: str,
    *,
    evaluation_time: str | None,
    at: dict[str, Any] | None,
    input: Any,
    parameters: Any = None,
    bindings: dict[str, str] | None = None,
    secrets: dict[str, dict[str, Any]] | None = None,
    resolution_contract: contracts.ResolutionContractReference | None = None,
    trigger_event: contracts.TriggerEventReference | None = None,
) -> contracts.ProcedureRunState:
    evaluated_at = parse_datetime(evaluation_time)
    request = ProcedureRunRequest.model_validate(
        {
            "evaluation_time": evaluated_at,
            "at": at,
            "input": input,
            "parameters": {} if parameters is None else parameters,
            "bindings": bindings or {},
            "secrets": secrets or {},
            "resolution_contract": resolution_contract,
            "trigger_event": trigger_event,
        }
    )
    return _daemon_call(
        lambda client: client.run_procedure(
            instance_id,
            resolution_contract=resolution_contract,
            trigger_event=trigger_event,
            name=name,
            evaluation_time=(
                None if request.evaluation_time is None else request.evaluation_time.isoformat()
            ),
            at=None if request.at is None else request.at.model_dump(mode="json"),
            input=request.input,
            parameters=request.parameters,
            bindings=bindings or None,
            secrets=request.secrets or None,
        ),
        operation_name="cruxible_procedure_run",
    )


def handle_playbill_procedure_measure(
    instance_id: str,
    name: str,
    request: contracts.ProcedureMeasureRequest,
) -> contracts.ProcedureMeasureResult:
    return _daemon_call(
        lambda client: client.measure_procedure(instance_id, name, request=request),
        operation_name="cruxible_procedure_measure",
    )


def handle_playbill_procedure_dispose(
    instance_id: str,
    name: str,
    request: contracts.ProcedureResolutionDispositionRequest,
) -> contracts.ProcedureResolutionDispositionResult:
    return _daemon_call(
        lambda client: client.dispose_procedure_resolution(instance_id, name, request=request),
        operation_name="cruxible_procedure_dispose",
    )


def handle_playbill_procedure_readings(
    instance_id: str,
    name: str,
    request: contracts.ProcedureReadingsRequest,
) -> contracts.ProcedureReadingsResult:
    return _daemon_call(
        lambda client: client.list_procedure_readings(instance_id, name, request=request),
        operation_name="cruxible_procedure_readings",
    )


def handle_playbill_line_enable(
    instance_id: str, line: str, *, dry_run: bool | None = None, at: str | None = None
) -> contracts.LineEnablement:
    return _daemon_call(
        lambda client: client.enable_line(instance_id, line, dry_run=dry_run, at=at),
        operation_name="cruxible_line_enable",
    )


def handle_playbill_line_disable(
    instance_id: str, line: str, *, dry_run: bool | None = None, at: str | None = None
) -> contracts.LineEnablement:
    return _daemon_call(
        lambda client: client.disable_line(instance_id, line, dry_run=dry_run, at=at),
        operation_name="cruxible_line_disable",
    )


def handle_playbill_line_evaluate(
    instance_id: str, line: str, request: contracts.LineEvaluateRequest
) -> contracts.LineEvaluateResult:
    return _daemon_call(
        lambda client: client.evaluate_line(instance_id, line, request=request),
        operation_name="cruxible_line_evaluate",
    )


def handle_playbill_line_dispatch(
    instance_id: str, line: str, request: contracts.LineDispatchRequest
) -> contracts.LineDispatchResult:
    return _daemon_call(
        lambda client: client.dispatch_line(instance_id, line, request=request),
        operation_name="cruxible_line_dispatch",
    )


def handle_playbill_inbox_list(
    instance_id: str,
    *,
    line: str | None = None,
    status: contracts.InboxItemStatus | None = None,
    limit: int = contracts.INBOX_LIST_DEFAULT_LIMIT,
    cursor: str | None = None,
) -> contracts.InboxList:
    return _daemon_call(
        lambda client: client.list_inbox(
            instance_id, line=line, status=status, limit=limit, cursor=cursor
        ),
        operation_name="cruxible_inbox_list",
    )


def handle_playbill_inbox_get(instance_id: str, item_id: str) -> contracts.InboxItem:
    return _daemon_call(
        lambda client: client.get_inbox_item(instance_id, item_id),
        operation_name="cruxible_inbox_get",
    )


def handle_playbill_inbox_ack(instance_id: str, item_id: str) -> contracts.InboxDispositionResult:
    return _daemon_call(
        lambda client: client.ack_inbox_item(instance_id, item_id),
        operation_name="cruxible_inbox_ack",
    )


def handle_playbill_inbox_dismiss(
    instance_id: str, item_id: str, reason: str
) -> contracts.InboxDispositionResult:
    return _daemon_call(
        lambda client: client.dismiss_inbox_item(instance_id, item_id, reason=reason),
        operation_name="cruxible_inbox_dismiss",
    )


def handle_playbill_inbox_link(
    instance_id: str, item_id: str, target: contracts.InboxLinkTarget
) -> contracts.InboxDispositionResult:
    return _daemon_call(
        lambda client: client.link_inbox_item(instance_id, item_id, target=target),
        operation_name="cruxible_inbox_link",
    )


def handle_playbill_line_run(
    instance_id: str,
    line: str,
    *,
    occurrence_id: str | None,
    evaluation_time: str | None = None,
    resolution_contract: contracts.ResolutionContractReference | None = None,
    event: contracts.TriggerEventReference | None = None,
    repeat: bool = False,
    parameters: object = None,
) -> contracts.ProcedureRunState:
    request = LineRunRequest.model_validate(
        {
            "line": line,
            "resolution_contract": resolution_contract,
            "event": event,
            "repeat": repeat,
            "parameters": parameters,
            "occurrence_id": occurrence_id,
            "evaluation_time": (
                None if evaluation_time is None else parse_datetime(evaluation_time)
            ),
        }
    )
    return _daemon_call(
        lambda client: client.run_line(
            instance_id,
            resolution_contract=resolution_contract,
            event=event,
            repeat=repeat,
            parameters=request.parameters,
            line=line,
            occurrence_id=request.occurrence_id,
            evaluation_time=(
                None if request.evaluation_time is None else request.evaluation_time.isoformat()
            ),
        ),
        operation_name="cruxible_line_run",
    )


def handle_playbill_runbook_run(instance_id: str, runbook: str) -> RunbookRunResult:
    return _daemon_call(
        lambda client: client.run_runbook(instance_id, runbook),
        operation_name="cruxible_runbook_run",
    )


def handle_playbill_runbook_preview(instance_id: str, runbook: str) -> RunbookPreview:
    return _daemon_call(
        lambda client: client.preview_runbook(instance_id, runbook),
        operation_name="cruxible_runbook_preview",
    )


def handle_playbill_prediction_list(
    instance_id: str, request: contracts.ResolutionContractsRequest
) -> contracts.ResolutionContractsResult:
    return _daemon_call(
        lambda client: client.list_predictions(instance_id, request=request),
        operation_name="cruxible_prediction_list",
    )


def handle_playbill_predict(
    instance_id: str,
    request: contracts.PredictRequest,
) -> contracts.PredictResult:
    return _daemon_call(
        lambda client: client.predict(instance_id, request=request),
        operation_name="cruxible_prediction_propose",
    )


def handle_playbill_settle_prediction(
    instance_id: str,
    prediction_id: str,
    request: contracts.SettleRequest,
) -> contracts.SettleResult:
    return _daemon_call(
        lambda client: client.settle_prediction(
            instance_id,
            prediction_id,
            request=request,
        ),
        operation_name="cruxible_prediction_settle",
    )


def handle_playbill_since(
    instance_id: str,
    *,
    generation: int,
    at: dict[str, Any] | None,
    access_profile: dict[str, Any] | None,
    max_rows: int,
    max_bytes: int,
    cursor: dict[str, Any] | None,
) -> contracts.SinceResult:
    profile = access_profile or {
        "tag": "playbill-coverage-access-profile-v1",
        "profile_id": "mcp-since",
        "permitted_access_classes": ["instance", "public"],
        "disclose_restricted_existence": True,
    }
    request = validate_playbill_since_request(
        {
            "generation": generation,
            "at": at,
            "access_profile": profile,
            "max_rows": max_rows,
            "max_bytes": max_bytes,
            "cursor": cursor,
        }
    )
    return _daemon_call(
        lambda client: client.since(
            instance_id,
            generation=request.generation,
            at=request.at,
            access_profile=request.access_profile,
            max_rows=request.max_rows,
            max_bytes=request.max_bytes,
            cursor=request.cursor,
        ),
        operation_name="cruxible_since",
    )


def handle_playbill_next(
    instance_id: str,
    *,
    evaluation_time: str | None = None,
    access_profile: Mapping[str, Any] | None = None,
    expiring_within: Mapping[str, Any] | None = None,
    since_result_digest: str | None = None,
    limit: int | None = None,
    cursor: str | None = None,
) -> contracts.NextResult:
    """Rank outstanding repair work, observing the MCP workspace as `cruxible next` does."""

    stamped = (
        datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
        if evaluation_time is None
        else evaluation_time
    )
    profile = CoverageAccessProfile.model_validate(
        access_profile
        or {"profile_id": "mcp-next", "permitted_access_classes": ["instance", "public"]}
    ).model_dump(mode="json")
    # The workspace observation is optional: a root that is no workspace is observed
    # as no workspace rather than refusing the queue.
    workspace = mcp_workspace_root(guard=False)
    # Rows render as MCP tool calls, and a row whose repair is a tool this
    # session does not advertise keeps its place with the repair withheld and
    # `repair_requires` naming the tool and profile it needs.
    from cruxible_core.mcp.curation import session_tool_names

    tools = tuple(sorted(session_tool_names()))

    def remote(client: CruxibleClient) -> contracts.NextResult:
        observation = observe_next_workspace(
            workspace,
            skip_uncited_v1_sources=hasattr(client, "list_sources"),
        )
        observed, coordinate = observe_next_workspace_with_coverage(
            client,
            instance_id,
            workspace,
            observation=observation,
            access_profile=profile,
        )
        return client.next(
            instance_id,
            evaluation_time=stamped,
            access_profile=profile,
            at=coordinate,
            expiring_within=expiring_within,
            workspace_observation=observed,
            since_result_digest=since_result_digest,
            limit=limit,
            cursor=cursor,
            caller_surface="mcp",
            caller_tools=tools,
        )

    return _daemon_call(remote, operation_name="cruxible_next")


def handle_playbill_duplicates(
    instance_id: str,
    *,
    kind: str,
    limit: int = DUPLICATES_AUDIT_DEFAULT_LIMIT,
    cursor: str | None = None,
) -> DuplicatesAuditResult:
    return _daemon_call(
        lambda client: client.duplicates(instance_id, kind=kind, limit=limit, cursor=cursor),
        operation_name="cruxible_duplicates",
    )


def handle_playbill_audit(
    instance_id: str,
    *,
    evaluation_time: str,
    access_profile: dict[str, Any] | None,
    claim_type_identities: list[str],
    subject_kinds: list[str],
    max_rows: int,
    max_bytes: int,
    cursor: dict[str, Any] | None,
) -> contracts.AuditResult:
    profile = access_profile or {
        "tag": "playbill-coverage-access-profile-v1",
        "profile_id": "mcp-audit",
        "permitted_access_classes": ["instance", "public"],
        "disclose_restricted_existence": True,
    }
    ordered_claim_types = tuple(
        sorted(set(claim_type_identities), key=lambda item: item.encode("utf-8"))
    )
    ordered_subject_kinds = tuple(sorted(set(subject_kinds), key=lambda item: item.encode("utf-8")))
    return _daemon_call(
        lambda client: client.audit(
            instance_id,
            evaluation_time=evaluation_time,
            access_profile=profile,
            claim_type_identities=ordered_claim_types,
            subject_kinds=ordered_subject_kinds,
            max_rows=max_rows,
            max_bytes=max_bytes,
            cursor=cursor,
        ),
        operation_name="cruxible_audit",
    )


def handle_playbill_coverage(
    instance_id: str,
    *,
    observations: list[dict[str, Any]] | None = None,
    bindings: Mapping[str, str] | None = None,
    files: tuple[str, ...] = (),
    ranges: tuple[str, ...] = (),
    grep_results: str | None = None,
    whole_working_set: bool = False,
    budget: dict[str, Any] | None = None,
    scan_budget: dict[str, Any] | None = None,
) -> contracts.CoverageResult:
    """Resolve caller observations, or ones the adapter derives from workspace files.

    Workspace files are bound to their sources by the file catalog; ``bindings``
    override it path by path.
    """

    selecting = bool(files or ranges or grep_results is not None or whole_working_set)
    if observations is not None:
        if bindings is not None or selecting:
            raise DataValidationError(
                "observations are resolved as given; bindings, files, ranges, grep_results "
                "and whole_working_set select workspace files instead"
            )
        observed = tuple(WorkingSourceObservation.model_validate(item) for item in observations)
    else:
        root = mcp_workspace_root()
        declared = {**_catalog_coverage_bindings(root), **(bindings or {})}
        observed = _workspace_observations(
            declared,
            files=files,
            ranges=ranges,
            grep_results=grep_results,
            whole_working_set=whole_working_set,
        )
    cards = None if budget is None else CoverageCardBudget.model_validate(budget)
    scan = None if scan_budget is None else CoverageScanBudget.model_validate(scan_budget)
    return _daemon_call(
        lambda client: client.resolve_coverage(
            instance_id,
            observations=[item.model_dump(mode="json") for item in observed],
            budget=(None if cards is None else cards.model_dump(mode="json")),
            scan_budget=(None if scan is None else scan.model_dump(mode="json")),
        ),
        operation_name="cruxible_coverage_resolve",
    )


def _load_mcp_file_catalog_inputs(
    *,
    catalog_path: str | None = None,
    repository_root: str = ".",
    local_catalog_path: str | None = None,
    root_aliases: Mapping[str, str] | None = None,
) -> tuple[FileCatalog, Path, dict[str, Path]]:
    workspace = mcp_workspace_root()
    if catalog_path is None:
        if local_catalog_path is not None:
            raise DataValidationError(
                "local_catalog_path needs catalog_path; omit both to discover them"
            )
        catalog = WorkspaceFiles(workspace).catalog
    else:
        catalog = load_file_catalog(
            resolve_workspace_path(catalog_path, root=workspace, kind="file"),
            (
                None
                if local_catalog_path is None
                else resolve_workspace_path(local_catalog_path, root=workspace, kind="file")
            ),
        )
    repository = resolve_workspace_path(repository_root, root=workspace, kind="directory")
    aliases = mapped_root_aliases(
        {
            name: resolve_workspace_path(path, root=workspace, kind="directory")
            for name, path in (root_aliases or {}).items()
        }
    )
    return catalog, repository, aliases


def _compile_mcp_file_catalog(
    instance_id: str,
    *,
    catalog: FileCatalog,
    repository: Path,
    aliases: Mapping[str, Path],
) -> FileCompilationBundle:
    return _daemon_call(
        lambda client: compile_client_file_context(
            client,
            instance_id,
            catalog=catalog,
            repository_root=repository,
            aliases=aliases,
        ),
        operation_name="cruxible_files_compile",
    )


def handle_playbill_files_compile(
    instance_id: str,
    *,
    catalog_path: str | None = None,
    repository_root: str = ".",
    local_catalog_path: str | None = None,
    root_aliases: Mapping[str, str] | None = None,
) -> FileCompilationBundle:
    """Compile the workspace's catalogued files without exposing path or digest plumbing.

    With no ``catalog_path`` the catalog is discovered as every other command
    finds it (``.cruxible/files.yaml`` or ``files.yaml``, plus
    ``.cruxible/files.local.yaml``).
    """

    catalog, repository, aliases = _load_mcp_file_catalog_inputs(
        catalog_path=catalog_path,
        repository_root=repository_root,
        local_catalog_path=local_catalog_path,
        root_aliases=root_aliases,
    )
    return _compile_mcp_file_catalog(
        instance_id,
        catalog=catalog,
        repository=repository,
        aliases=aliases,
    )


def _catalog_coverage_bindings(root: Path) -> dict[str, str]:
    """The file catalog's bindings, or none when the workspace has no catalog."""

    try:
        sources = WorkspaceFiles(root)
    except SourceSelectionError:
        return {}
    return sources.coverage_bindings()


def _workspace_observations(
    bindings: Mapping[str, str],
    *,
    files: tuple[str, ...],
    ranges: tuple[str, ...],
    grep_results: str | None,
    whole_working_set: bool,
) -> tuple[WorkingSourceObservation, ...]:
    """Read selected workspace bytes and lower them to existing coverage wire."""

    workspace = mcp_workspace_root()
    return tuple(
        observe_workspace(
            bindings_from_mapping(bindings),
            root=workspace,
            files=files,
            ranges=ranges,
            grep_text=grep_results,
            whole_working_set=whole_working_set,
        )
    )


def handle_playbill_vocabulary_export(
    instance_id: str, *, force: bool = False
) -> VocabularyExportResult:
    """Write the accepted vocabulary to the MCP workspace's ``.cruxible/vocabulary.yaml``."""

    root = mcp_workspace_root()
    return _daemon_call(
        lambda client: vocabulary_export_for(
            client, instance_id, workspace=root, force=force, surface="mcp"
        ),
        operation_name="cruxible_vocabulary_export",
    )


def handle_playbill_vocabulary_plan(instance_id: str, *, file: str | None = None) -> VocabularyPlan:
    """Plan the MCP workspace's vocabulary file; the daemon receives no path."""

    root = mcp_workspace_root()
    path = None if file is None else resolve_workspace_path(file, root=root, kind="file")
    return _daemon_call(
        lambda client: vocabulary_plan_for(
            client, instance_id, workspace=root, path=path, surface="mcp"
        ),
        operation_name="cruxible_vocabulary_plan",
    )


def handle_playbill_vocabulary_apply(
    instance_id: str,
    *,
    file: str | None = None,
    rationale: str | None = None,
    accept: AuthoringAccept = "if_allowed",
) -> VocabularyApplyResult:
    """Apply the MCP workspace's vocabulary file as one change set."""

    root = mcp_workspace_root()
    path = None if file is None else resolve_workspace_path(file, root=root, kind="file")
    return _daemon_call(
        lambda client: vocabulary_apply_for(
            client,
            instance_id,
            workspace=root,
            path=path,
            rationale=rationale,
            accept=accept,
            surface="mcp",
        ),
        operation_name="cruxible_vocabulary_apply",
    )


FloorExportMode = Literal["bytes", "write", "status"]


def handle_playbill_floor_export(
    instance_id: str,
    *,
    mode: FloorExportMode,
    force: bool = False,
    include: tuple[contracts.FloorExportPart, ...] = (),
) -> contracts.FloorExport | contracts.WorkspaceFloorWriteResult | contracts.WorkspaceFloorStatus:
    """Return floor bytes, write them under the MCP workspace, or report that floor's status."""

    if force and mode != "write":
        raise DataValidationError("force applies only to floor export mode 'write'")
    if include and mode == "status":
        raise DataValidationError("include applies only to floor export modes 'bytes' and 'write'")
    if mode == "status":
        head = _daemon_call(
            lambda client: client.head(instance_id), operation_name="cruxible_floor_export"
        )
        return inspect_workspace_floor(
            mcp_floor_workspace_root(),
            current_coordinate=contracts.AcceptedCoordinate.model_validate(
                head.coordinate.model_dump(mode="json")
            ),
        )
    parts = floor_export_parts(include)
    if mode == "bytes":
        return _daemon_call(
            lambda client: client.export_floor(instance_id, **parts),
            operation_name="cruxible_floor_export",
        )
    # The CLI's write path: export, write, and record the refresh profile with
    # its opt-in parts, naming the daemon this MCP server talks to.
    workspace = mcp_floor_workspace_root()
    daemon = resolve_daemon_target()
    transport: dict[str, str | None] = (
        {"server_socket": daemon.server_socket}
        if daemon.server_socket
        else {"server_url": daemon.server_url}
    )

    def write(
        export_floor: Callable[[], contracts.FloorExport],
        delivery: Callable[[], contracts.FloorDeliveryResult | None] | None = None,
    ) -> contracts.WorkspaceFloorWriteResult:
        return write_workspace_floor(
            export_floor,
            delivery=delivery,
            instance_id=instance_id,
            workspace=workspace,
            include=include,
            force=force,
            **transport,
        )[1]

    def write_delta(client: Any) -> contracts.WorkspaceFloorWriteResult:
        # The default floor goes through the one shared apply, as a delta from
        # the floor already there.
        return write_workspace_floor_delta(
            lambda generation, renderer: client.floor_delta(
                instance_id, base_generation=generation, base_renderer=renderer
            ),
            delivery=lambda: daemon_floor_delivery(client, instance_id, workspace),
            instance_id=instance_id,
            workspace=workspace,
            force=force,
            **transport,
        )[1]

    if not include:
        return _daemon_call(write_delta, operation_name="cruxible_floor_export")
    return _daemon_call(
        lambda client: write(
            lambda: client.export_floor(instance_id, **parts),
            lambda: daemon_floor_delivery(client, instance_id, workspace, include=tuple(include)),
        ),
        operation_name="cruxible_floor_export",
    )
