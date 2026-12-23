"""MCP handler implementations for the 20-tool MCP surface."""

from __future__ import annotations

import os
import threading
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, TypeVar, cast

from pydantic import BaseModel, ValidationError

from cruxible_client import CruxibleClient, contracts
from cruxible_client.advanced import observe_next_workspace
from cruxible_client.authoring.doc_writes import write_workspace
from cruxible_client.authoring.folder_identity import VerifiedFolderIdentity
from cruxible_client.authoring.principal_settings import principal_key, principal_key_missing
from cruxible_client.authoring.signing import LocalEd25519ApprovalSigner
from cruxible_client.authoring.workspace import (
    observe_next_workspace_with_coverage,
    workspace_catalog_files,
    workspace_floor_freshness,
    workspace_vocabulary_at,
    workspace_vocabulary_freshness,
)
from cruxible_client.compatibility import check_daemon_compatibility
from cruxible_client.contracts.attestations import (
    ApprovalStatement,
    parse_approval_attestation,
)
from cruxible_client.contracts.authoring_landing import (
    AuthoringProposed,
    AuthoringRefused,
    landing_for_surface,
)
from cruxible_client.contracts.backlinks import BacklinksResult
from cruxible_client.contracts.errors import ReviewedCandidateChanged
from cruxible_client.contracts.get_reads import (
    ByteRange,
    GetRequest,
    GetResult,
)
from cruxible_client.contracts.governance import governance_identifier
from cruxible_client.contracts.principals import (
    PRINCIPAL_ID_ENV,
    PRINCIPAL_KEY_ENV,
    AuthoringRefusal,
)
from cruxible_client.contracts.repairs import hand_edit_repair
from cruxible_client.contracts.temporal import parse_datetime
from cruxible_client.contracts.types import PrincipalRecord
from cruxible_client.contracts.write import (
    AboutChange,
    FileEvidence,
    SectionEvidence,
    SnapshotEvidence,
    WriteOutcome,
    WriteRequest,
)
from cruxible_client.errors import DaemonOperationScopeError as ClientDaemonOperationScopeError
from cruxible_client.errors import ServerUnreachableError
from cruxible_client.transport.http import configured_principal_id
from cruxible_core import __version__
from cruxible_core.coverage.contracts import CoverageAccessProfile
from cruxible_core.errors import ConfigError, DaemonOperationScopeError, DataValidationError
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
from cruxible_core.mcp.permissions import (
    PermissionMode,
    get_capability_ceiling,
)
from cruxible_core.mcp.results import (
    McpServerInfoResult,
    McpWhoAmIResult,
)
from cruxible_core.mcp.target import configured_instance_id
from cruxible_core.mcp.workspace import (
    MCP_KEY_DIR_ENV,
    mcp_approval_key_dir,
    mcp_custody_forbidden_roots,
    mcp_workspace_root,
    optional_mcp_workspace_root,
)
from cruxible_core.server.config import get_runtime_bearer_token

_client_cache: CruxibleClient | None = None
_client_cache_key: tuple[str | None, ...] | None = None
_client_cache_lock = threading.RLock()
ResultT = TypeVar("ResultT")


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


def handle_playbill_review(
    instance_id: str,
    proposal_id: str,
    *,
    include_body: bool | None,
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
    groups: bool = False,
    include_changes: bool = True,
    include_blast_radius: bool = True,
) -> contracts.ProposalReviewResponse:
    def _review(client: CruxibleClient) -> contracts.ProposalReviewResponse:
        extra_limit: dict[str, Any] = (
            {} if changes_limit is None else {"changes_limit": changes_limit}
        )
        if evidence_only:
            extra_limit["evidence_only"] = True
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


def _prepare_approval(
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
        operation_name="cruxible_proposal_approve",
    )


def _submit_approval(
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
        operation_name="cruxible_proposal_approve",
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
    challenge = _prepare_approval(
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
    result = _submit_approval(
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
        landed = _prepare_approval(
            instance_id, result.proposal_id, signer_id=signer, include_body=False
        )
        landed_sources = tuple(getattr(landed, "required_workspace_sources", ()))
        landed_extra: dict[str, Any] = (
            {"required_workspace_sources": landed_sources} if landed_sources else {}
        )
        result = _submit_approval(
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


_WRITE_EXAMPLE = (
    '{"changes": [{"op": "add", "subject": "dev.card/c1", "field": "governs", '
    '"value": "dev.roadmap_item/tidy-cli"}], "because": "Linked in review."}'
)


def _write_request(fields: Mapping[str, Any]) -> WriteRequest:
    """One typed write request for this surface."""

    try:
        return WriteRequest.model_validate({**fields, "surface": "mcp"})
    except ValidationError as exc:
        raise DataValidationError(
            f"Invalid write request; example: {_WRITE_EXAMPLE}",
            errors=[
                f"$.{'.'.join(str(part) for part in error['loc'])}: {error['msg']}"
                for error in exc.errors(include_url=False)
            ],
        ) from exc


def handle_playbill_write(instance_id: str, **fields: Any) -> WriteOutcome:
    """Apply create, set, add, retire, rebind, about, docs, and definitions as one change set."""

    request = _write_request(fields)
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


def handle_playbill_source_capture_landings(
    instance_id: str, source_id: str, *, limit: int = 50, cursor: str | None = None
) -> contracts.SourceCaptureLandings:
    return _daemon_call(
        lambda client: client.source_capture_landings(
            instance_id, source_id, limit=limit, cursor=cursor
        ),
        operation_name="cruxible_source_capture_landings",
    )


def handle_playbill_next_claim(
    instance_id: str, item_id: str, *, ttl_seconds: int | None = None
) -> contracts.WorkLeaseResult:
    return _daemon_call(
        lambda client: client.next_claim(instance_id, item_id, ttl_seconds=ttl_seconds),
        operation_name="cruxible_next_claim",
    )


def handle_playbill_next_renew(
    instance_id: str,
    item_id: str,
    *,
    ttl_seconds: int | None = None,
    lease_token: str | None = None,
) -> contracts.WorkLeaseResult:
    return _daemon_call(
        lambda client: client.next_renew(
            instance_id, item_id, ttl_seconds=ttl_seconds, lease_token=lease_token
        ),
        operation_name="cruxible_next_renew",
    )


def handle_playbill_next_release(
    instance_id: str, item_id: str, *, lease_token: str | None = None, force: bool = False
) -> contracts.WorkLeaseResult:
    return _daemon_call(
        lambda client: client.next_release(
            instance_id, item_id, lease_token=lease_token, force=force
        ),
        operation_name="cruxible_next_release",
    )


def handle_playbill_next(
    instance_id: str,
    *,
    ref: str | None = None,
    evaluation_time: str | None = None,
    access_profile: Mapping[str, Any] | None = None,
    expiring_within: Mapping[str, Any] | None = None,
    since_result_digest: str | None = None,
    include_claimed: bool = False,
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
    # `repair_requires` naming what it needs.
    from cruxible_core.mcp.curation import session_tool_names

    tools = tuple(sorted(session_tool_names()))

    def remote(client: CruxibleClient) -> contracts.NextResult:
        observation = (
            None
            if ref is not None
            else observe_next_workspace(
                workspace,
                skip_uncited_v1_sources=hasattr(client, "list_sources"),
            )
        )
        observe_kwargs: dict[str, Any] = {
            "observation": observation,
            "access_profile": profile,
            "allow_unchanged_shortcut": True,
        }
        if ref is not None:
            observe_kwargs["ref"] = ref
        observed, coordinate = observe_next_workspace_with_coverage(
            client,
            instance_id,
            workspace,
            **observe_kwargs,
        )
        next_kwargs: dict[str, Any] = {
            "evaluation_time": stamped,
            "access_profile": profile,
            "at": coordinate,
            "expiring_within": expiring_within,
            "workspace_observation": observed,
            "since_result_digest": since_result_digest,
            "include_claimed": include_claimed,
            "limit": limit,
            "cursor": cursor,
            "caller_surface": "mcp",
            "caller_tools": tools,
        }
        if ref is not None:
            next_kwargs["ref"] = ref
        return client.next(instance_id, **next_kwargs)

    return _daemon_call(remote, operation_name="cruxible_next")
