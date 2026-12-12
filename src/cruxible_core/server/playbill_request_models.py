"""Strict HTTP request contracts."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from cruxible_client.contracts import (
    NEXT_DEFAULT_LIMIT,
    NEXT_MAX_LIMIT,
    FloorExportPart,
)
from cruxible_client.contracts.attestations import AnyApprovalAttestation
from cruxible_client.contracts.authoring.inputs import AuthoringInput
from cruxible_client.contracts.authoring_landing import AuthoringAccept
from cruxible_client.contracts.builtin_claim_types import BuiltinClaimTypeName
from cruxible_client.contracts.capture_contract_inputs import CaptureContractInputRecord
from cruxible_client.contracts.change_control import DryRun, PreviewAt
from cruxible_client.contracts.declared_blocks import (
    DeclaredBlockPageObservation,
    ProjectionBlockStampAny,
    ReviewWorkspaceObservation,
)
from cruxible_client.contracts.documents import DocumentShell
from cruxible_client.contracts.file_catalog import FileCompilationBundle
from cruxible_client.contracts.ledger_mirror import MIRROR_URL_MAX_LENGTH
from cruxible_client.contracts.placeholders import CallerText
from cruxible_client.contracts.proposal_summary import (
    REVIEW_CHANGES_PAGE,
    REVIEW_CHANGES_PAGE_MAX,
)
from cruxible_client.contracts.refusal_receipts import ProposalReasonCode
from cruxible_client.contracts.types import (
    DECOMMISSION_REASON_MAX_LENGTH,
    CompilerCoordinate,
    GitObjectFormat,
    OperatingProfile,
    PrincipalRecord,
    validate_decommission_prose,
)
from cruxible_core.claims.claim_type_inputs import ClaimTypeInputRecord
from cruxible_core.coverage.adapter import WorkingSourceObservation
from cruxible_core.coverage.contracts import CoverageCardBudget
from cruxible_core.coverage.indexes import CoverageScanBudget
from cruxible_core.curation.curation_calibration import (
    AUDIT_BUDGET_DEFAULT_MAX_BYTES,
    AUDIT_BUDGET_DEFAULT_MAX_ROWS,
)
from cruxible_core.indexes.projection import AcceptedCoordinate


class _StrictPlaybillRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


class InitRequest(_StrictPlaybillRequest):
    principals: tuple[PrincipalRecord, ...]
    operating_profile: OperatingProfile = "local"
    require_independent_approval: bool = False
    workspace_root: str | None = None
    # None inherits an attached workspace's format, else the SHA-1 default. An
    # explicit value that contradicts the workspace refuses before any state is
    # written.
    git_object_format: GitObjectFormat | None = None
    # Optional at bootstrap: an instance
    # that publishes nowhere is a complete instance, and `ledger set-mirror`
    # binds one later without rebuilding anything.
    mirror_url: str | None = Field(default=None, max_length=MIRROR_URL_MAX_LENGTH)


class LedgerMirrorRequest(_StrictPlaybillRequest):
    """The remote this ledger publishes to. Never a URL carrying a credential."""

    url: str = Field(min_length=1, max_length=MIRROR_URL_MAX_LENGTH)
    #: Publishing to a new remote cannot be called back: previews by default.
    dry_run: DryRun = None
    at: PreviewAt = None


class LedgerMirrorClearRequest(_StrictPlaybillRequest):
    """Stop publishing to the bound mirror. Commits by default; preview with dry_run."""

    dry_run: DryRun = None
    at: PreviewAt = None


class LedgerPublishRequest(_StrictPlaybillRequest):
    """Wait at most this many seconds for the configured mirror to acknowledge."""

    timeout: float = Field(default=60.0, ge=0.0, le=60.0, allow_inf_nan=False, strict=True)
    dry_run: DryRun = None
    at: PreviewAt = None


class InstanceDecommissionRequest(_StrictPlaybillRequest):
    """The operator's stated reason for ending this instance's governed writes."""

    reason: CallerText = Field(min_length=1, max_length=DECOMMISSION_REASON_MAX_LENGTH)
    #: Decommissioning cannot be undone: previews by default, commits with ``at``.
    dry_run: DryRun = None
    at: PreviewAt = None

    @field_validator("reason")
    @classmethod
    def _prose(cls, value: str) -> str:
        # The bound alone is not the record's constraint: a control character
        # passes it here and then fails strict validation inside the write,
        # where the ValidationError is an untyped 500 rather than a refusal the
        # caller can read. The same function decides at both layers.
        return validate_decommission_prose(value)


class StoreBodyRequest(_StrictPlaybillRequest):
    content_base64: str


class ProposeDocumentRequest(_StrictPlaybillRequest):
    shell: DocumentShell
    proposal_name: CallerText
    source_compilation_digest: str | None = None
    base: AcceptedCoordinate | None = None
    dry_run: DryRun = None
    at: PreviewAt = None
    #: if_allowed: land the change when policy and the caller allow it;
    #: never: keep the proposal.
    accept: AuthoringAccept = "if_allowed"


class CompilerUpgradeRequest(_StrictPlaybillRequest):
    #: Omitted: the compiler this daemon runs.
    target: CompilerCoordinate | None = None
    #: Omitted: the current accepted coordinate.
    base: AcceptedCoordinate | None = None
    #: Omitted: ``upgrade-to-<revision label>``.
    proposal_name: CallerText | None = None
    dry_run: DryRun = None
    at: PreviewAt = None


class ProposePrincipalRequest(_StrictPlaybillRequest):
    principal: PrincipalRecord
    proposal_name: CallerText
    base: AcceptedCoordinate | None = None
    dry_run: DryRun = None
    at: PreviewAt = None


class RotateDaemonKeyRequest(_StrictPlaybillRequest):
    proposal_name: CallerText
    base: AcceptedCoordinate | None = None
    dry_run: DryRun = None
    at: PreviewAt = None


class ApprovalRequest(_StrictPlaybillRequest):
    attestation: AnyApprovalAttestation
    #: Sign only: leave activating a now-complete candidate to someone else.
    hold: bool = False
    #: The candidate digest the signer reviewed: the approval then settles that
    #: candidate or refuses, naming the proposal that took its place at the head.
    reviewed_candidate_digest: str | None = None
    #: Scoped workspace observation verifying affected workspace citations on repin settlement.
    workspace_observation: dict[str, Any] | None = None


class ActivateProposalRequest(_StrictPlaybillRequest):
    #: Scoped workspace observation verifying affected workspace citations on repin settlement.
    workspace_observation: dict[str, Any] | None = None


class ReviewRequest(_StrictPlaybillRequest):
    detail: bool = False
    summary_after: str | None = None
    summary_group: str | None = None
    rows_after: str | None = None
    rows_limit: int = Field(default=5, ge=1, le=10)
    groups_limit: int = Field(default=5, ge=1, le=10)
    findings_after: str | None = None
    #: The reviewer's view pages by position: the previous page's
    #: ``changes_next`` and ``definitions_next``.
    changes_from: int = Field(default=0, ge=0)
    changes_limit: int = Field(default=REVIEW_CHANGES_PAGE, ge=1, le=REVIEW_CHANGES_PAGE_MAX)
    definitions_from: int = Field(default=0, ge=0)
    #: Include the grouped rows (stored fields by kind); a group cursor implies it.
    groups: bool = True
    #: Include the value changes page; changes_from > 0 implies it.
    include_changes: bool = True
    #: Include full blast_radius root/dependent/subject lists (False keeps summary counts only).
    include_blast_radius: bool = True
    include_body: bool | None = None
    workspace_observation: ReviewWorkspaceObservation | None = None
    # A Procedure proposal's item reasons are paged: the page after this cursor.
    item_reasons_after: str | None = None
    item_reasons_limit: int | None = Field(default=None, ge=1, le=500)


class ApprovalChallengeRequest(_StrictPlaybillRequest):
    signer_id: str
    include_body: bool = False
    #: The candidate digest the signer reviewed: a challenge for any other
    #: candidate is refused, naming the proposal and candidate there is now.
    reviewed_candidate_digest: str | None = None
    #: Scoped workspace observation when landing a workspace-cited repin
    #: proposal at the head for a signer registered after its base.
    workspace_observation: dict[str, Any] | None = None


class FileBundleRequest(_StrictPlaybillRequest):
    bundle: FileCompilationBundle


class FileProposeRequest(FileBundleRequest):
    file: str
    proposal_name: CallerText
    dry_run: DryRun = None
    at: PreviewAt = None
    #: if_allowed: land the change when policy and the caller allow it;
    #: never: keep the proposal.
    accept: AuthoringAccept = "if_allowed"


class ProposeBuiltinClaimTypeRequest(_StrictPlaybillRequest):
    tag: Literal["cruxible-builtin-claim-type-propose-request-v1"] = (
        "cruxible-builtin-claim-type-propose-request-v1"
    )
    builtin: BuiltinClaimTypeName
    proposal_name: CallerText
    base: AcceptedCoordinate | None = None
    dry_run: DryRun = None
    at: PreviewAt = None
    #: if_allowed: land the change when policy and the caller allow it;
    #: never: keep the proposal.
    accept: AuthoringAccept = "if_allowed"


class ProposeCaptureContractRequest(_StrictPlaybillRequest):
    input: CaptureContractInputRecord
    proposal_name: CallerText
    base: AcceptedCoordinate | None = None
    dry_run: DryRun = None
    at: PreviewAt = None
    accept: AuthoringAccept = "if_allowed"


class ProposeClaimTypeInputRequest(_StrictPlaybillRequest):
    tag: Literal["playbill-claim-type-input-propose-request-v1"] = (
        "playbill-claim-type-input-propose-request-v1"
    )
    input: ClaimTypeInputRecord
    proposal_name: CallerText
    base: AcceptedCoordinate | None = None
    dry_run: DryRun = None
    at: PreviewAt = None
    #: if_allowed: land the change when policy and the caller allow it;
    #: never: keep the proposal.
    accept: AuthoringAccept = "if_allowed"


class AuthoringInputCompileRequest(_StrictPlaybillRequest):
    tag: Literal["playbill-authoring-input-compile-request-v1"] = (
        "playbill-authoring-input-compile-request-v1"
    )
    input: AuthoringInput
    intent_id: str | None = None


class AuthoringInputSubmitRequest(_StrictPlaybillRequest):
    """Compile one tagless input and submit it, or preview it with ``dry_run``.

    With ``intent_id`` the input replaces that staged intent's payload before
    the submit. ``dry_run`` previews a new input: it returns the preflight the
    submit would run and saves no intent, so it takes no ``intent_id``.
    """

    tag: Literal["playbill-authoring-input-submit-request-v1"] = (
        "playbill-authoring-input-submit-request-v1"
    )
    input: AuthoringInput
    intent_id: str | None = None
    accept: AuthoringAccept = "if_allowed"
    dry_run: bool = False

    @model_validator(mode="after")
    def _dry_run_takes_no_intent(self) -> "AuthoringInputSubmitRequest":
        if self.dry_run and self.intent_id is not None:
            raise ValueError("a dry run previews a new input and takes no intent_id")
        return self


class AuthoringPreflightRequest(_StrictPlaybillRequest):
    tag: Literal["playbill-authoring-intent-preflight-request-v1"] = (
        "playbill-authoring-intent-preflight-request-v1"
    )


class AuthoringSubmitRequest(_StrictPlaybillRequest):
    tag: Literal["playbill-authoring-intent-submit-request-v1"] = (
        "playbill-authoring-intent-submit-request-v1"
    )

    accept: AuthoringAccept = "if_allowed"


class BlockDeclareRequest(_StrictPlaybillRequest):
    """The stamp a workspace just wrote, offered to the instance for registration."""

    stamp: ProjectionBlockStampAny


class BlockDepublishRequest(_StrictPlaybillRequest):
    """The page block whose publication registration is being released."""

    file_id: str = Field(
        min_length=1,
        description=(
            "The stored projection file identity; the file and catalog entry need not still exist."
        ),
    )
    block_id: str = Field(min_length=1)
    dry_run: DryRun = None
    at: PreviewAt = None


class ProposalReadmitRequest(_StrictPlaybillRequest):
    tag: Literal["playbill-proposal-readmit-request-v1"] = "playbill-proposal-readmit-request-v1"
    dry_run: DryRun = None
    at: PreviewAt = None


class ProposalWithdrawRequest(_StrictPlaybillRequest):
    tag: Literal["playbill-proposal-withdraw-request-v1"] = "playbill-proposal-withdraw-request-v1"
    reason: CallerText = Field(min_length=1, max_length=1_000)
    reason_code: ProposalReasonCode | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    dry_run: DryRun = None
    at: PreviewAt = None


class ProposalRejectRequest(_StrictPlaybillRequest):
    tag: Literal["playbill-proposal-reject-request-v1"] = "playbill-proposal-reject-request-v1"
    reason: CallerText = Field(min_length=1, max_length=1_000)
    reason_code: ProposalReasonCode | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    dry_run: DryRun = None
    at: PreviewAt = None


class NextRequest(_StrictPlaybillRequest):
    tag: Literal["playbill-next-request-v2"] = "playbill-next-request-v2"
    at: AcceptedCoordinate | None = None
    evaluation_time: datetime
    access_profile: dict[str, Any]
    expiring_within: dict[str, Any] | None = None
    workspace_observation: dict[str, Any] | None = None
    since_result_digest: str | None = None
    limit: int = Field(default=NEXT_DEFAULT_LIMIT, ge=1, le=NEXT_MAX_LIMIT)
    cursor: str | None = Field(default=None, max_length=2048)
    at_attestation_head_digest: str | None = Field(
        default=None,
        pattern=r"^sha256:[0-9a-f]{64}$",
    )
    # Who reads the queue: the surface a repair renders for, and the tools an
    # MCP session advertises. The daemon supplies the caller's tier itself.
    caller_surface: Literal["cli", "mcp", "sdk"] | None = None
    caller_tools: tuple[str, ...] | None = None
    full_ids: bool = Field(default=False, exclude_if=lambda value: not value)


class BlockObserveRequest(_StrictPlaybillRequest):
    """The declared blocks a client read on the pages it touched, for block churn."""

    tag: Literal["playbill-block-observe-request-v1"] = "playbill-block-observe-request-v1"
    pages: tuple[DeclaredBlockPageObservation, ...]
    dry_run: DryRun = None
    at: PreviewAt = None


class AuditRequest(_StrictPlaybillRequest):
    tag: Literal["playbill-audit-request-v1"] = "playbill-audit-request-v1"
    at: AcceptedCoordinate | None = None
    evaluation_time: datetime
    access_profile: dict[str, Any]
    scope: dict[str, Any] = Field(
        default_factory=lambda: {
            "tag": "playbill-audit-scope-v1",
            "claim_type_identities": [],
            "subject_kinds": [],
        }
    )
    budget: dict[str, Any] = Field(
        default_factory=lambda: {
            "tag": "playbill-audit-budget-v1",
            "max_rows": AUDIT_BUDGET_DEFAULT_MAX_ROWS,
            "max_bytes": AUDIT_BUDGET_DEFAULT_MAX_BYTES,
        }
    )
    cursor: dict[str, Any] | None = None


class ResolveCoverageRequest(_StrictPlaybillRequest):
    """The vendor-neutral coverage request (§11.7).

    Observations, never paths: the caller binds each working path to a declared
    logical source and hashes the bytes it read, and only the resulting
    observation crosses the wire. The daemon reads no client filesystem, and no
    access profile is accepted here -- a request may not widen its own
    disclosure.
    """

    at: AcceptedCoordinate | None = None
    observations: tuple[WorkingSourceObservation, ...]
    budget: CoverageCardBudget | None = None
    scan_budget: CoverageScanBudget | None = None
    only_observed_sources: bool = True


class FloorDeltaRequest(_StrictPlaybillRequest):
    """Ask for what brings a floor at ``base_generation`` to ``at`` (default: head).

    ``base_generation`` and ``base_renderer`` come from the client's own floor
    manifest; with either absent the answer is the whole floor.
    """

    at: AcceptedCoordinate | None = None
    base_generation: int | None = Field(default=None, ge=0)
    base_renderer: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")


class FloorExportRequest(_StrictPlaybillRequest):
    at: AcceptedCoordinate | None = None
    # Opt-in parts of the floor; "discovery" adds the discovery cards.
    include: tuple[FloorExportPart, ...] = ()
