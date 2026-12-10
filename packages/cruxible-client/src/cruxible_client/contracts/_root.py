"""Pydantic wire contracts for the public surface."""

from __future__ import annotations

import hashlib
import re
from typing import Annotated, Any, Literal, TypeAlias

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from cruxible_client.contracts._read_limits import (
    CURATION_LIST_DEFAULT_LIMIT as CURATION_LIST_DEFAULT_LIMIT,
)
from cruxible_client.contracts._read_limits import (
    CURATION_LIST_MAX_LIMIT as CURATION_LIST_MAX_LIMIT,
)
from cruxible_client.contracts._read_limits import (
    NEXT_DEFAULT_LIMIT as NEXT_DEFAULT_LIMIT,
)
from cruxible_client.contracts._read_limits import (
    NEXT_MAX_LIMIT as NEXT_MAX_LIMIT,
)
from cruxible_client.contracts._read_limits import (
    PROPOSAL_LIST_DEFAULT_LIMIT as PROPOSAL_LIST_DEFAULT_LIMIT,
)
from cruxible_client.contracts._read_limits import (
    PROPOSAL_LIST_MAX_LIMIT as PROPOSAL_LIST_MAX_LIMIT,
)
from cruxible_client.contracts.actions import (
    ActionRunOutcome as ActionRunOutcome,
)
from cruxible_client.contracts.actions import (
    ActionRunOutcomeStatus as ActionRunOutcomeStatus,
)
from cruxible_client.contracts.actions import (
    ActionRunRequest as ActionRunRequest,
)
from cruxible_client.contracts.actions import ActionRunResult as ActionRunResult
from cruxible_client.contracts.approval_policy import ApprovalPolicyMode
from cruxible_client.contracts.authoring.inputs import AuthoringInput
from cruxible_client.contracts.authoring.models import (
    BlockSyncItem as BlockSyncItem,
)
from cruxible_client.contracts.authoring.models import (
    BlockSyncReadRequest as BlockSyncReadRequest,
)
from cruxible_client.contracts.authoring.models import (
    BlockSyncReadResult as BlockSyncReadResult,
)
from cruxible_client.contracts.authoring.models import (
    BlockSyncResult as BlockSyncResult,
)
from cruxible_client.contracts.authoring.models import (
    BlockSyncSuccessorCandidate as BlockSyncSuccessorCandidate,
)
from cruxible_client.contracts.authoring.models import (
    DiagnosticFrontier as DiagnosticFrontier,
)
from cruxible_client.contracts.authoring.models import (
    PreflightCertificate as PreflightCertificate,
)
from cruxible_client.contracts.authoring.models import (
    ProjectionCheckRequest as ProjectionCheckRequest,
)
from cruxible_client.contracts.authoring.models import (
    ProjectionCheckResult as ProjectionCheckResult,
)
from cruxible_client.contracts.authoring.models import ResolvedTriggerCaptureContract
from cruxible_client.contracts.authoring_landing import (
    AuthoringLanded as AuthoringLanded,
)
from cruxible_client.contracts.authoring_landing import (
    AuthoringLanding as AuthoringLanding,
)
from cruxible_client.contracts.authoring_landing import (
    AuthoringProposed as AuthoringProposed,
)
from cruxible_client.contracts.authoring_landing import (
    AuthoringRefused as AuthoringRefused,
)
from cruxible_client.contracts.blast_radius import BlastRadius
from cruxible_client.contracts.canonical import Sha256Value
from cruxible_client.contracts.capture_contract_inputs import (
    CaptureContractInputRecord as CaptureContractInputRecord,
)
from cruxible_client.contracts.capture_reads import BodyRestricted as BodyRestricted
from cruxible_client.contracts.change_control import StateCoordinate
from cruxible_client.contracts.claim_evidence import ClaimsDiagnostic, RunCompleteness
from cruxible_client.contracts.claim_type_structure import (
    is_observation_only_claim_type as is_observation_only_claim_type,
)
from cruxible_client.contracts.claims import ClaimStatementCard as ClaimStatementCard
from cruxible_client.contracts.codes import CurrentCode
from cruxible_client.contracts.compact_query import (
    QUERY_ANSWER_MAX_RESULTS as QUERY_ANSWER_MAX_RESULTS,
)
from cruxible_client.contracts.compact_query import (
    QUERY_DEFAULT_LIMIT as QUERY_DEFAULT_LIMIT,
)
from cruxible_client.contracts.compact_query import (
    QUERY_MAX_LIMIT as QUERY_MAX_LIMIT,
)
from cruxible_client.contracts.compact_query import QueryClaimValue as QueryClaimValue
from cruxible_client.contracts.compact_query import QueryColumn as QueryColumn
from cruxible_client.contracts.compact_query import QueryFilterContains as QueryFilterContains
from cruxible_client.contracts.compact_query import QueryFilterEq as QueryFilterEq
from cruxible_client.contracts.compact_query import QueryFilterExists as QueryFilterExists
from cruxible_client.contracts.compact_query import QueryFilterGt as QueryFilterGt
from cruxible_client.contracts.compact_query import QueryFilterGte as QueryFilterGte
from cruxible_client.contracts.compact_query import QueryFilterIn as QueryFilterIn
from cruxible_client.contracts.compact_query import QueryFilterLt as QueryFilterLt
from cruxible_client.contracts.compact_query import QueryFilterLte as QueryFilterLte
from cruxible_client.contracts.compact_query import QueryFilterNe as QueryFilterNe
from cruxible_client.contracts.compact_query import QueryFollow as QueryFollow
from cruxible_client.contracts.compact_query import QueryReceipt as QueryReceipt
from cruxible_client.contracts.compact_query import QueryRequest as QueryRequest
from cruxible_client.contracts.compact_query import QueryResultRecord as QueryResultRecord
from cruxible_client.contracts.compiler_upgrade import CompilerUpgradeNotice
from cruxible_client.contracts.floor import FloorDelta
from cruxible_client.contracts.gate_outcome import (
    GateOutcome as GateOutcome,
)
from cruxible_client.contracts.gate_outcome import (
    GateOutcomeCause as GateOutcomeCause,
)
from cruxible_client.contracts.gate_outcome import (
    GateOutcomeStatus as GateOutcomeStatus,
)
from cruxible_client.contracts.gate_outcome import gate_outcome_for_procedure_run
from cruxible_client.contracts.line_dispatch import (
    LineDispatchItem as LineDispatchItem,
)
from cruxible_client.contracts.line_dispatch import (
    LineDispatchRequest as LineDispatchRequest,
)
from cruxible_client.contracts.line_dispatch import (
    LineDispatchResult as LineDispatchResult,
)
from cruxible_client.contracts.line_dispatch import (
    LineEnablement as LineEnablement,
)
from cruxible_client.contracts.line_dispatch import (
    LineEnablementOutcome as LineEnablementOutcome,
)
from cruxible_client.contracts.line_dispatch import (
    LineEnablementPrincipal as LineEnablementPrincipal,
)
from cruxible_client.contracts.line_dispatch import (
    LineEnablementStopReason as LineEnablementStopReason,
)
from cruxible_client.contracts.line_dispatch import (
    LineEvaluateRequest as LineEvaluateRequest,
)
from cruxible_client.contracts.line_dispatch import (
    LineEvaluateResult as LineEvaluateResult,
)
from cruxible_client.contracts.line_dispatch import (
    LineTriggerOccurrence as LineTriggerOccurrence,
)
from cruxible_client.contracts.line_dispatch import (
    LineTriggerVersion as LineTriggerVersion,
)
from cruxible_client.contracts.line_inbox import (
    INBOX_ITEM_MAX_BYTES as INBOX_ITEM_MAX_BYTES,
)
from cruxible_client.contracts.line_inbox import (
    INBOX_LIST_DEFAULT_LIMIT as INBOX_LIST_DEFAULT_LIMIT,
)
from cruxible_client.contracts.line_inbox import INBOX_LIST_MAX_LIMIT as INBOX_LIST_MAX_LIMIT
from cruxible_client.contracts.line_inbox import (
    INBOX_RECENT_DISPOSITIONS as INBOX_RECENT_DISPOSITIONS,
)
from cruxible_client.contracts.line_inbox import (
    INBOX_RECENT_SIGHTINGS as INBOX_RECENT_SIGHTINGS,
)
from cruxible_client.contracts.line_inbox import (
    INBOX_RUN_ITEM_CAP_DEFAULT as INBOX_RUN_ITEM_CAP_DEFAULT,
)
from cruxible_client.contracts.line_inbox import (
    INBOX_RUN_ITEM_CAP_MAX as INBOX_RUN_ITEM_CAP_MAX,
)
from cruxible_client.contracts.line_inbox import (
    INBOX_RUN_MAX_BYTES as INBOX_RUN_MAX_BYTES,
)
from cruxible_client.contracts.line_inbox import InboxAcknowledged as InboxAcknowledged
from cruxible_client.contracts.line_inbox import InboxDismissed as InboxDismissed
from cruxible_client.contracts.line_inbox import InboxDismissRequest as InboxDismissRequest
from cruxible_client.contracts.line_inbox import InboxDisposition as InboxDisposition
from cruxible_client.contracts.line_inbox import (
    InboxDispositionResult as InboxDispositionResult,
)
from cruxible_client.contracts.line_inbox import InboxItem as InboxItem
from cruxible_client.contracts.line_inbox import InboxItemEnvelope as InboxItemEnvelope
from cruxible_client.contracts.line_inbox import InboxItemStatus as InboxItemStatus
from cruxible_client.contracts.line_inbox import InboxLinked as InboxLinked
from cruxible_client.contracts.line_inbox import InboxLinkProposal as InboxLinkProposal
from cruxible_client.contracts.line_inbox import InboxLinkRequest as InboxLinkRequest
from cruxible_client.contracts.line_inbox import InboxLinkSubject as InboxLinkSubject
from cruxible_client.contracts.line_inbox import InboxLinkTarget as InboxLinkTarget
from cruxible_client.contracts.line_inbox import InboxList as InboxList
from cruxible_client.contracts.line_inbox import InboxListEntry as InboxListEntry
from cruxible_client.contracts.line_inbox import InboxRow as InboxRow
from cruxible_client.contracts.line_inbox import InboxRows as InboxRows
from cruxible_client.contracts.line_inbox import InboxSighting as InboxSighting
from cruxible_client.contracts.operational_reads import GetRunNode, GetRunTerminalSummary
from cruxible_client.contracts.orient import (
    ORIENT_DEFAULT_LIMIT as ORIENT_DEFAULT_LIMIT,
)
from cruxible_client.contracts.orient import (
    ORIENT_MAX_LIMIT as ORIENT_MAX_LIMIT,
)
from cruxible_client.contracts.orient import (
    Head as Head,
)
from cruxible_client.contracts.orient import (
    OrientFloor as OrientFloor,
)
from cruxible_client.contracts.orient import (
    OrientResult as OrientResult,
)
from cruxible_client.contracts.orient import (
    OrientSection as OrientSection,
)
from cruxible_client.contracts.orient import (
    OrientSurface as OrientSurface,
)
from cruxible_client.contracts.orient import (
    OrientVocabularyFile as OrientVocabularyFile,
)
from cruxible_client.contracts.orient import (
    OrientWorkspaceFiles as OrientWorkspaceFiles,
)
from cruxible_client.contracts.policy_rows import PolicyInForce as PolicyInForce
from cruxible_client.contracts.policy_rows import PolicyKind as PolicyKind
from cruxible_client.contracts.predictions import (
    ObservationSettlementEvidence as ObservationSettlementEvidence,
)
from cruxible_client.contracts.predictions import (
    PredictionEqualityRule as PredictionEqualityRule,
)
from cruxible_client.contracts.predictions import (
    PredictionObservationSelector as PredictionObservationSelector,
)
from cruxible_client.contracts.predictions import (
    PredictionPresenceRule as PredictionPresenceRule,
)
from cruxible_client.contracts.predictions import (
    PredictionThresholdRule as PredictionThresholdRule,
)
from cruxible_client.contracts.predictions import (
    PredictRequest as PredictRequest,
)
from cruxible_client.contracts.predictions import PredictResult as PredictResult
from cruxible_client.contracts.predictions import (
    ResolutionContractInput as ResolutionContractInput,
)
from cruxible_client.contracts.predictions import SettleRequest as SettleRequest
from cruxible_client.contracts.predictions import SettleResult as SettleResult
from cruxible_client.contracts.predictions import (
    TerminalSettlementEvidence as TerminalSettlementEvidence,
)
from cruxible_client.contracts.primitives import canonical_json
from cruxible_client.contracts.principals import AuthoringRefusal
from cruxible_client.contracts.procedures.artifacts import (
    ProcedureArtifact as _ProcedureArtifact,
)
from cruxible_client.contracts.procedures.artifacts import (
    ProcedureNodeSupport,
    ProcedureRunnable,
)
from cruxible_client.contracts.procedures.dispositions import (
    ProcedureMeasurementReview as ProcedureMeasurementReview,
)
from cruxible_client.contracts.procedures.dispositions import (
    ProcedureResolutionDispositionRequest as ProcedureResolutionDispositionRequest,
)
from cruxible_client.contracts.procedures.dispositions import (
    ProcedureResolutionDispositionResult as ProcedureResolutionDispositionResult,
)
from cruxible_client.contracts.procedures.dispositions import (
    ResolutionDispositionSummary as ResolutionDispositionSummary,
)
from cruxible_client.contracts.procedures.node_summary import (
    ReobservationRefusalReason as _ReobservationRefusalReason,
)
from cruxible_client.contracts.procedures.node_summary import (
    RunCounts,
)
from cruxible_client.contracts.procedures.node_summary import (
    SummaryCount as _SummaryCount,
)
from cruxible_client.contracts.procedures.readings import (
    ProcedureMeasurementContractStatus as ProcedureMeasurementContractStatus,
)
from cruxible_client.contracts.procedures.readings import (
    ProcedureMeasurementEligibility as ProcedureMeasurementEligibility,
)
from cruxible_client.contracts.procedures.readings import (
    ProcedureMeasurementRefusalCode as ProcedureMeasurementRefusalCode,
)
from cruxible_client.contracts.procedures.readings import (
    ProcedureMeasurementResolutionSummary as ProcedureMeasurementResolutionSummary,
)
from cruxible_client.contracts.procedures.readings import (
    ProcedureMeasurementRow as ProcedureMeasurementRow,
)
from cruxible_client.contracts.procedures.readings import (
    ProcedureMeasureRequest as ProcedureMeasureRequest,
)
from cruxible_client.contracts.procedures.readings import (
    ProcedureMeasureResult as ProcedureMeasureResult,
)
from cruxible_client.contracts.procedures.readings import (
    ProcedureReadingsRequest as ProcedureReadingsRequest,
)
from cruxible_client.contracts.procedures.readings import (
    ProcedureReadingsResult as ProcedureReadingsResult,
)
from cruxible_client.contracts.procedures.readings import (
    ProcedureReadingSummary as ProcedureReadingSummary,
)
from cruxible_client.contracts.procedures.results import (
    ProcedureChildInvocation,
    ProcedureRunAttribution,
    ProcedureRunAttributionWithheld,
    ProcedureRunReceipt,
    ProcedureRunReceiptWithheld,
    ProcedureSourceObservation,
    ProcedureTerminal,
    ProcedureTerminalEgress,
)
from cruxible_client.contracts.procedures.windows import (
    LineTriggerBinding,
)
from cruxible_client.contracts.procedures.windows import (
    TriggerEventReference as TriggerEventReference,
)
from cruxible_client.contracts.projection import AcceptedCoordinate as AcceptedCoordinate
from cruxible_client.contracts.proposal_models import OriginatingLine as OriginatingLine
from cruxible_client.contracts.proposal_models import ProposalItemReason as ProposalItemReason
from cruxible_client.contracts.proposal_summary import (
    ProposalReviewSummary as ProposalReviewSummary,
)
from cruxible_client.contracts.proposal_summary import (
    ReviewGuidance as ReviewGuidance,
)
from cruxible_client.contracts.provider_installation import (
    InstalledProvider as InstalledProvider,
)
from cruxible_client.contracts.provider_installation import (
    ProviderBuildResolutionV1 as ProviderBuildResolutionV1,
)
from cruxible_client.contracts.provider_installation import (
    ProviderBuildSummaryV1 as ProviderBuildSummaryV1,
)
from cruxible_client.contracts.provider_installation import (
    ProviderCatalog as ProviderCatalog,
)
from cruxible_client.contracts.provider_installation import (
    ProviderInstallRequest as ProviderInstallRequest,
)
from cruxible_client.contracts.provider_installation import (
    ProviderInstallResult as ProviderInstallResult,
)
from cruxible_client.contracts.provider_installation import (
    ProviderMoveRequest as ProviderMoveRequest,
)
from cruxible_client.contracts.provider_installation import ProviderMoveResult as ProviderMoveResult
from cruxible_client.contracts.provider_installation import (
    ProviderOperationReadiness as ProviderOperationReadiness,
)
from cruxible_client.contracts.provider_installation import (
    ProviderPackageSummary as ProviderPackageSummary,
)
from cruxible_client.contracts.provider_installation import ProviderRepinV1 as ProviderRepinV1
from cruxible_client.contracts.provider_installation import (
    ProviderRetireRequest as ProviderRetireRequest,
)
from cruxible_client.contracts.provider_installation import (
    ProviderRetireResult as ProviderRetireResult,
)
from cruxible_client.contracts.provider_installation import (
    ProviderWheelObject as ProviderWheelObject,
)
from cruxible_client.contracts.provider_installation import (
    StoppedAutomationV1 as StoppedAutomationV1,
)
from cruxible_client.contracts.public_names import NamePair as NamePair
from cruxible_client.contracts.public_names import PublicNameMap as PublicNameMap
from cruxible_client.contracts.read_values import ClaimLine as ClaimLine
from cruxible_client.contracts.read_values import TruncatedText as TruncatedText
from cruxible_client.contracts.read_values import WholeValueRead as WholeValueRead
from cruxible_client.contracts.recompilation import ProposalRecompiled as ProposalRecompiled
from cruxible_client.contracts.refusal_receipts import (
    PriorRefusalCoverage as PriorRefusalCoverage,
)
from cruxible_client.contracts.refusal_receipts import PriorRefusalReceipt as PriorRefusalReceipt
from cruxible_client.contracts.refusal_receipts import ProposalReasonCode
from cruxible_client.contracts.resolution_contracts import (
    ClaimVersionReference as ClaimVersionReference,
)
from cruxible_client.contracts.resolution_contracts import (
    InvestigationBinding,
)
from cruxible_client.contracts.resolution_contracts import (
    ResolutionContract as ResolutionContract,
)
from cruxible_client.contracts.resolution_contracts import (
    ResolutionContractReference as ResolutionContractReference,
)
from cruxible_client.contracts.resolution_contracts import (
    ResolutionContractsRequest as ResolutionContractsRequest,
)
from cruxible_client.contracts.resolution_contracts import (
    ResolutionContractsResult as ResolutionContractsResult,
)
from cruxible_client.contracts.runtime_credentials import (
    RuntimeCredentialPermissionMode as RuntimeCredentialPermissionMode,
)
from cruxible_client.contracts.shapes import Contract as _Contract
from cruxible_client.contracts.triggers import (
    CadenceSchedule as CadenceSchedule,
)
from cruxible_client.contracts.triggers import (
    CaptureLandingSchedule as CaptureLandingSchedule,
)
from cruxible_client.contracts.triggers import (
    CronSchedule as CronSchedule,
)
from cruxible_client.contracts.triggers import (
    Trigger as Trigger,
)
from cruxible_client.contracts.triggers import (
    WindowCloseSchedule as WindowCloseSchedule,
)
from cruxible_client.contracts.workspace_advertisement import (
    NOT_ATTACHED_ADVERTISEMENT,
    WorkspaceAdvertisement,
)
from cruxible_client.contracts.workspace_file import (
    ExecutedWorkspaceFileSourceRequestV2 as ExecutedWorkspaceFileSourceRequestV2,
)
from cruxible_client.contracts.workspace_file import (
    SourceReadReceipt as SourceReadReceipt,
)
from cruxible_client.contracts.workspace_file import (
    WorkspaceFileSourceRequest as WorkspaceFileSourceRequest,
)
from cruxible_client.contracts.workspace_file import (
    WorkspaceFileSourceRequestV2 as WorkspaceFileSourceRequestV2,
)

HostStatus = Literal["created", "already_exists", "would_create"]
HostWorkspaceRegistrationStatus = Literal["registered", "not_registered"]
AuthoringExampleName = Literal[
    "claim-existing-capture",
    "claim-flow-a",
    "claim-self-source",
    "claim-subject-relation",
    "claim-revision",
    "procedure",
    "claim-adjudicate-contradicting-evidence",
    "claim-cite-supporting-evidence",
    "claim-adjudicate-unreviewed-evidence",
    "query-definition",
    "query-claims-by-type",
    "query-ontology",
    "query-procedures",
    "subject",
    "subject-kind",
    "approval-policy",
    "procedure-runtime-policy",
    "procedure-mandate",
    "capture-contract",
    "contract",
    "capability",
    "line",
    "trigger",
    "change-set",
    "claim-type-succession",
]
NextReason: TypeAlias = Literal[
    "claim_conflicted",
    "claim_uncovered",
    "claim_stale_evidence",
    "citation_drifted",
    "citation_source_unobserved",
    "evidence_expiring",
    "floor_invalid",
    "projection_dirty",
    "projection_backing_stale",
    "claim_dependency_stale",
    "claim_attestation_threshold_met",
    "claim_contradicting_evidence_available",
    "claim_new_evidence_supporting",
    "claim_new_evidence_unreviewed",
    "document_modified",
    "workspace_binding_missing",
    "unregistered_projection_block",
    "projection_marker_invalid",
    "proposal_stale",
    "proposal_awaiting_approval",
    "proposal_awaiting_activation",
    "mandate_expiring",
    "consumer_stalled",
    "line_coverage_gap",
    "trigger_instants_missed",
    "line_work_pending",
    "line_disabled_by_upgrade",
    "line_not_enabled",
    "line_run_failed",
    "line_settled_prior_refusals",
    "line_inbox_unread",
    "line_input_missing",
    "evidence_unavailable",
    "claim_evidence_erased",
    "prediction_settleable",
    "prediction_window_unbindable",
    "subject_kind_undeclared",
    "kit_resume_blocked",
    "vocabulary_file_behind",
    "vocabulary_file_baseline_invalid",
]
#: How much a row asks of its reader, most first. ``setup`` is a choice the
#: operator owns rather than something wrong (a Line accepted but not yet
#: enabled): it sorts after every problem and no problem count includes it.
NextSeverity: TypeAlias = Literal["blocking", "repair", "warning", "setup"]
#: An operand only the caller holds, which a repair's command shows as a
#: placeholder to replace: ``because`` (TEXT), ``file`` (FILE#ANCHOR),
#: ``capture`` (CAP), ``value`` (VALUE).
NextRepairOperand: TypeAlias = Literal["because", "file", "capture", "value"]
#: Why a repair is withheld from this caller: its permission ``tier``, its MCP
#: tool ``profile``, a caller that cannot author here at all (``authoring``),
#: or a repair only its ``author`` may run (a stale proposal's readmit).
NextRepairGate: TypeAlias = Literal["tier", "profile", "authoring", "author"]
NextRepairOperation: TypeAlias = Literal[
    "cruxible.authoring.example",
    "cruxible.authoring.submit",
    "cruxible.authoring.bind",
    "cruxible.claim.retire",
    "cruxible.rebind",
    "cruxible.get",
    "cruxible.set",
    "cruxible.write",
    "cruxible.floor.export",
    "cruxible.block.depublish",
    "cruxible.block.detach",
    "cruxible.block.repin",
    "cruxible.block.sync",
    "cruxible.files.propose",
    "cruxible.proposal.readmit",
    "cruxible.proposal.approve",
    "cruxible.proposal.activate",
    "cruxible.compiler.upgrade",
    "cruxible.line.enable",
    "cruxible.line.evaluate",
    "cruxible.line.dispatch",
    "cruxible.runbook.run",
    "cruxible.action.run",
    "cruxible.inbox.list",
    "cruxible.prediction.settle",
    "cruxible.kit.add",
    "cruxible.vocabulary.export",
    "hand_edit",
]
# The next queue's own refusals that carry a declared repair. A page cursor
# names the whole queue it continues; once that queue moves, re-reading page
# one is the repair.
NextRefusalCode: TypeAlias = Literal["cruxible.next.cursor_mismatch"]
ProviderLaneUnavailableCode: TypeAlias = Literal[
    "provider_process_lease_invalid",
    "provider_process_lease_missing",
    "provider_process_lease_echo_failed",
    "provider_process_lease_echo_mismatch",
    "provider_process_group_survived_recovery",
    "provider_runtime_recovery_failed",
    "provider_runtime_directory_unavailable",
]


class GitWorkspaceNote(BaseModel):
    """Client-side advisory when CWD wins over inherited Git selectors."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    code: Literal["inherited_git_workspace_ignored"]
    cwd_workspace_root: str
    inherited_workspace_root: str


class HostResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    instance_id: str
    status: HostStatus
    git_workspace_note: GitWorkspaceNote | None = None
    #: The host's registry row the allocation was checked against (absent, for
    #: a new host), read where it is written; commit a preview with ``at``.
    coordinate: StateCoordinate | None = None


class HostWorkspaceRegistration(BaseModel):
    """Whether one daemon host has a daemon-local workspace registration."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-host-workspace-registration-v1"] = (
        "playbill-host-workspace-registration-v1"
    )
    instance_id: str
    status: HostWorkspaceRegistrationStatus
    workspace_path: str | None = None
    floor_delivery: bool = False
    #: Answered only when the caller names a workspace root: whether the daemon
    #: delivers that workspace's floor (delivery on and registered to that root).
    #: The daemon compares paths and never echoes its own, so this works over TCP.
    delivers_here: bool | None = None


HostCompatibility: TypeAlias = Literal[
    "uninitialized", "writable", "reseed_required", "decommissioned", "refused"
]
HostCompatibilityReasonCode: TypeAlias = Literal[
    "legacy_layout_requires_reseed",
    "host_state_incomplete",
    "host_state_malformed",
    "compiler_lineage_not_writable",
    "instance_decommissioned",
    "location_outside_state_root",
]


class HostCompatibilityReason(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    code: HostCompatibilityReasonCode
    detail: str
    repair_commands: tuple[str, ...]


class HostInspection(BaseModel):
    """Credential-safe compatibility view of one governed daemon host."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-host-inspection-v1"] = "playbill-host-inspection-v1"
    instance_id: str
    managed_root: str | None
    workspace_root: str | None
    floor_delivery: bool = False
    compiler_coordinate: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")
    compiler_revision: str | None = None
    compatibility: HostCompatibility
    writable: bool
    reason: HostCompatibilityReason | None = None

    @model_validator(mode="after")
    def _compatibility_fields_agree(self) -> HostInspection:
        if self.writable != (self.compatibility == "writable"):
            raise ValueError("writable must agree with compatibility")
        if self.compatibility == "uninitialized" and (
            self.compiler_coordinate is not None
            or self.compiler_revision is not None
            or self.reason is not None
        ):
            raise ValueError("uninitialized host cannot carry compiler or reason")
        if self.compatibility in {"reseed_required", "decommissioned", "refused"} and (
            self.reason is None
        ):
            raise ValueError(f"{self.compatibility} host must carry a typed reason")
        return self


class RuntimeCredentialBootstrapResult(BaseModel):
    #: ``would_claim`` answers a preview: the secret checked out and nothing was
    #: claimed, so no token is issued.
    status: Literal["claimed", "would_claim"]
    credential_id: str
    instance_id: str
    permission_mode: Literal["admin"]
    token: str | None = None
    #: The host's credentials the claim was checked against (none, for a
    #: claimable host), read where the claim is written.
    coordinate: StateCoordinate | None = None


class RuntimeCredentialMetadata(BaseModel):
    credential_id: str
    instance_id: str
    # The principal this credential acts as. None only for the unbound
    # operator credentials (the bootstrap claim, local recovery, and any
    # credential minted before credentials named a principal): they carry
    # transport authority but can never author.
    principal_id: str | None = None
    # A description only; it never decides who acts.
    label: str
    permission_mode: RuntimeCredentialPermissionMode
    created_at: str
    created_by: str | None = None
    revoked_at: str | None = None


class RuntimeCredentialResult(BaseModel):
    #: ``would_*`` answers a preview: nothing was minted, revoked, rotated or
    #: recovered, and no token is issued.
    status: Literal[
        "minted",
        "revoked",
        "rotated",
        "recovered",
        "would_mint",
        "would_revoke",
        "would_rotate",
        "would_recover",
    ]
    credential: RuntimeCredentialMetadata
    token: str | None = None
    #: The credential state the change was checked against (the credential
    #: itself, or for a mint or recovery the credentials it adds to), read where
    #: it writes. A commit of a revoke or rotate (which cannot be undone)
    #: passes its digest as ``at``; it exists before Cruxible is initialized.
    coordinate: StateCoordinate | None = None


class RuntimeCredentialListResult(BaseModel):
    credentials: list[RuntimeCredentialMetadata] = Field(default_factory=list)


class ProviderLaneStatus(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["cruxible-provider-lane-status-v1"] = "cruxible-provider-lane-status-v1"
    # `not_applicable` is a third answer, not a softer `unavailable`: the lane
    # is not broken, it is not part of this deployment's surface. A hosted
    # profile that cannot run Provider code at all reported `available` and then
    # refused every run, which is the one thing a health field must not do; and
    # `unavailable` would have demanded a refusal code, and every code in that
    # vocabulary describes a lane that broke.
    state: Literal["available", "unavailable", "not_applicable"]
    code: ProviderLaneUnavailableCode | None
    detail: str | None
    # Backend ids of the isolated executors this daemon registered at start, from
    # the `cruxible.isolated_executors` entry-point group. Empty is the ordinary
    # answer and the honest one: core ships no executor, so a hosted profile
    # that names a backend nothing registered can be seen to be naming nothing.
    isolated_executors: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _state_matches_reason(self) -> ProviderLaneStatus:
        if self.state != "unavailable" and self.code is not None:
            raise ValueError("only an unavailable Provider lane carries a refusal code")
        if self.state == "unavailable" and (self.code is None or self.detail is None):
            raise ValueError("unavailable Provider lane requires a typed code and detail")
        if self.state == "not_applicable" and self.detail is None:
            raise ValueError("an inapplicable Provider lane must say why it does not apply")
        if self.isolated_executors != tuple(
            sorted(set(self.isolated_executors), key=lambda item: item.encode("utf-8"))
        ):
            raise ValueError("Provider lane isolated executor ids must be sorted and unique")
        return self


class ConsumerStatus(BaseModel):
    """One daemon consumer on one instance: an enabled Line, or a built-in worker."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-consumer-status-v1"] = "playbill-consumer-status-v1"
    instance_id: str
    kind: str
    consumer_id: str
    state: Literal["running", "lagging", "stopped", "stalled", "disabled"]
    detail: dict[str, Any] = Field(default_factory=dict)


class ServerInfoResult(BaseModel):
    server_required: bool
    state_root: str
    version: str
    instance_count: int
    auth_enabled: bool
    auth_required: bool
    provider_lane: ProviderLaneStatus
    compiler_coordinate: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")
    compiler_revision: str | None = None
    hosts: tuple[HostInspection, ...] = ()
    consumers: tuple[ConsumerStatus, ...] = ()
    #: The stored-to-public display names for core's reserved identities, so a
    #: client applies served data instead of copying the rule.
    public_names: PublicNameMap | None = Field(default=None, exclude_if=lambda value: value is None)


class ServerRestartResult(BaseModel):
    scheduled: bool
    version: str
    state_root: str
    # The process image that acknowledged the restart; a waiting client knows
    # the new image answers once the probe reports a different boot id.
    boot_id: str | None = None


class ServerStopResult(BaseModel):
    """Acknowledgement that this daemon will exit and release its state root."""

    scheduled: bool
    version: str
    state_root: str
    pid: int


class IsolatedExecutorRegistration(BaseModel):
    """What a runtime must publish to be a REGISTERED isolated executor.

    A shared hosted profile executes Provider code only through an executor
    that is registered in the running build. Core registers none, so the record
    exists here as the seam an out-of-tree executor registers through, and so
    the thing being claimed is a pinned artifact rather than an environment
    string: the backend id selects it, the implementation digest says exactly
    which bytes are isolating, and the capabilities say what that isolation
    covers.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["isolated-executor-registration-v1"] = "isolated-executor-registration-v1"
    backend_id: str = Field(min_length=1, max_length=64, pattern=r"^[a-z0-9][a-z0-9._-]*$")
    implementation_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    capabilities: tuple[str, ...] = ()


class InitBaseKit(BaseModel):
    """The base kit creation installs: ``accepted`` at once, or ``proposed`` under
    independent approval, with the proposal that awaits a second approver."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kit_id: str
    version: str
    status: Literal["accepted", "proposed"]
    proposal_id: str | None = None


class InitResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-init-v1"] = "playbill-init-v1"
    instance_id: str
    coordinate: AcceptedCoordinate
    trust_root: dict[str, Any]
    recovery_posture: str
    approval_policy_mode: ApprovalPolicyMode
    workspace_advertisement: WorkspaceAdvertisement
    git_workspace_note: GitWorkspaceNote | None = None
    #: What creation's base kit add did. ``None`` when this init found the
    #: instance already created.
    base_kit: InitBaseKit | None = Field(default=None, exclude_if=lambda value: value is None)


class CasObjectResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    digest: str
    present: bool
    byte_length: int | None
    redacted: bool


class ProposalInspection(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-proposal-inspection-v1"] = "playbill-proposal-inspection-v1"
    #: ``admitted``: ``proposal`` is the admitted proposal (its own evaluation
    #: says whether it passed). ``would_propose``/``would_block``: a preview that
    #: admitted nothing; ``proposal`` holds its evaluation and candidate (R12).
    status: Literal["admitted", "would_propose", "would_block"] = "admitted"
    proposal: dict[str, Any]
    #: After the call; a preview's is the head it evaluated at, which a commit
    #: passes back as ``at`` (its git oid).
    accepted_coordinate: AcceptedCoordinate
    workspace_advertisement: WorkspaceAdvertisement = NOT_ATTACHED_ADVERTISEMENT
    lint: ClaimTypeProposalLint | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    #: A compiler upgrade's one-way notice: what activating it means.
    compiler_upgrade: CompilerUpgradeNotice | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    #: Whether the call landed the change (policy and caller allowed it) or
    #: stopped at the proposal, and why; absent where the call never tries.
    outcome: AuthoringLanding | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    #: Each kit-bundled definition this change retires, said once (S7): it
    #: stays retired across that kit's upgrades.
    warnings: tuple[str, ...] = Field(default=(), exclude_if=lambda value: not value)


class ProposalListEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-proposal-list-entry-v1"] = "playbill-proposal-list-entry-v1"
    proposal_id: str
    actor_id: str | None
    target_ref: str | None
    admitted_at: str | None
    verdict: Literal["candidate", "refused"] | None
    candidate_digest: str | None = None
    #: ``awaiting_readmit``: the head changed what it touches since its base
    #: (``stale_paths``); it waits for its author's readmit. A proposal whose
    #: base merely moved is ``open``: approval or activation lands it at the head.
    status: Literal["open", "awaiting_readmit", "settled", "incomplete"]
    #: ``superseded``: the same change was proposed again as ``superseded_by``
    #: (at the head, when an approval, activation or readmit met it behind the
    #: head; or by a later run of its Line). Act on that proposal.
    terminal_reason: (
        Literal["accepted", "refused", "withdrawn", "rejected", "superseded"] | None
    ) = None
    incomplete_reasons: tuple[
        Literal["missing_admission", "missing_evaluation", "missing_candidate"], ...
    ] = ()
    withdrawal_present: bool = False
    #: ``awaiting_readmit`` only: the paths changed since its base that it touches
    #: or is judged under, sorted.
    stale_paths: tuple[str, ...] = Field(default=(), exclude_if=lambda value: not value)
    #: An accepted proposal: the accepted generation its change set settled in.
    accepted_generation: int | None = Field(default=None, exclude_if=lambda value: value is None)
    #: A superseded proposal: the proposal that took its place.
    superseded_by: str | None = Field(default=None, exclude_if=lambda value: value is None)
    #: A superseded, rejected or withdrawn proposal: the principal whose act
    #: closed it (absent on a superseded record that predates it).
    closed_by: str | None = Field(default=None, exclude_if=lambda value: value is None)
    #: A rejected or withdrawn proposal: when it closed, and the reason its
    #: closer gave (a reviewer's ``proposal reject --reason``, the author's
    #: ``proposal withdraw --reason``).
    closed_at: str | None = Field(default=None, exclude_if=lambda value: value is None)
    closed_reason: str | None = Field(default=None, exclude_if=lambda value: value is None)


class ProposalList(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-proposal-list-v1"] = "playbill-proposal-list-v1"
    coordinate: AcceptedCoordinate
    status_filter: Literal["open", "awaiting_readmit", "settled", "incomplete"] | None = None
    entries: list[ProposalListEntry]
    truncated: bool = False
    next_cursor: str | None = None

    def __str__(self) -> str:
        """The page as ``cruxible proposal list`` prints it, next page in SDK syntax.

        ``repr()`` counts it.
        """

        from cruxible_client.contracts.text_display import proposal_list_sdk_lines

        return "\n".join(proposal_list_sdk_lines(self))

    def __repr__(self) -> str:
        from cruxible_client.contracts.text_display import proposal_list_summary

        return proposal_list_summary(self)


class ProposalSelectorResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-proposal-selector-result-v1"] = "playbill-proposal-selector-result-v1"
    selector: str
    proposal_id: str


class ProposalReadmitResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-proposal-readmit-result-v1"]
    #: ``already_live``: every change the stale proposal carried is live at the
    #: head; nothing was proposed, the source closed as answered, and
    #: ``proposal`` is absent.
    status: Literal["readmitted", "already_live"] = "readmitted"
    source_proposal_id: str
    operation_digest: str
    proposal: ProposalInspection | None
    accepted_coordinate: AcceptedCoordinate | None = None
    #: Re-observations of unchanged items the readmission could not record, by
    #: reason; omitted when every one was recorded.
    reobservations_refused: dict[_ReobservationRefusalReason, _SummaryCount] = Field(
        default_factory=dict, exclude_if=lambda value: not value
    )


class ProposalWithdrawResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-proposal-withdraw-result-v1"] = "playbill-proposal-withdraw-result-v1"
    #: ``would_withdraw`` answers a preview, which recorded nothing.
    status: Literal["withdrawn", "would_withdraw"] = "withdrawn"
    proposal_id: str
    actor_id: str
    reason: str
    reason_code: ProposalReasonCode | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    withdrawn_at: str
    already_withdrawn: bool = False
    #: The accepted coordinate the withdrawal was checked at; ``at`` pins a commit.
    coordinate: AcceptedCoordinate | None = None


class ProposalRejectResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-proposal-reject-result-v1"] = "playbill-proposal-reject-result-v1"
    #: ``would_reject`` answers a preview, which recorded nothing.
    status: Literal["rejected", "would_reject"] = "rejected"
    proposal_id: str
    actor_id: str
    reason: str
    reason_code: ProposalReasonCode | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    rejected_at: str
    already_rejected: bool = False
    #: The accepted coordinate the rejection was checked at; ``at`` pins a commit.
    coordinate: AcceptedCoordinate | None = None


class WhoAmI(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-whoami-v1"] = "playbill-whoami-v1"
    # None only for an unbound credential, which acts as no principal.
    actor_id: str | None
    # The credential's description; never the source of the actor ID.
    credential_label: str | None
    actor_id_source: Literal[
        "runtime_credential", "unbound_credential", "principal_claim", "local_operator"
    ]
    # False when no bearer credential backs the identity: an auth-off daemon
    # trusts every process of its OS user equally, so the actor ID is a claim.
    authenticated: bool
    credential_permission_mode: Literal["read_only", "governed_write", "graph_write", "admin"]
    # None when the request names no principal (an unbound credential).
    principal_registration_status: Literal["active", "revoked", "absent"] | None
    active_principal_ids: list[str]
    coordinate: AcceptedCoordinate
    # Whether authoring compile would accept this actor, and the refusal it
    # would return otherwise: the same code, detail and repair.
    can_author: bool
    authoring_refusal: AuthoringRefusal | None

    def __str__(self) -> str:
        """Who this connection acts as, as text; ``repr()`` is its first line."""

        from cruxible_client.contracts.text_display import whoami_lines

        return "\n".join(whoami_lines(self))

    def __repr__(self) -> str:
        from cruxible_client.contracts.text_display import one_line_repr

        return one_line_repr(self)


class SemanticFieldValue(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    state: Literal["absent", "present"]
    value: Any

    @model_validator(mode="after")
    def _absent_has_no_value(self) -> "SemanticFieldValue":
        if self.state == "absent" and self.value is not None:
            raise ValueError("an absent semantic field value must carry JSON null")
        return self


class SemanticFieldDelta(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-semantic-field-delta-v1"] = "playbill-semantic-field-delta-v1"
    field_path: str
    before: SemanticFieldValue
    after: SemanticFieldValue


class ReviewedMember(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    path: str
    artifact_kind: str
    disposition: str
    closure_role: Literal["authored", "generated_successor", "invalidation"]
    predecessor_artifact_digest: str | None
    candidate_artifact_digest: str | None
    base_semantic_artifact: dict[str, Any] | None
    candidate_semantic_artifact: dict[str, Any] | None
    semantic_delta: list[SemanticFieldDelta]
    law_identifier: str
    law_digest: str
    law_evidence: dict[str, Any]
    dependency_proof_refs: list[dict[str, Any]]
    # Earlier refusals of this Claim's statement on the same evidence, as recorded.
    prior_refusals: list[PriorRefusalReceipt] = Field(default_factory=list)


class ProjectionAdvisory(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-projection-advisory-v1"] = "playbill-projection-advisory-v1"
    unprojected_count: int = Field(ge=1)
    artifact_identities: list[str]
    message: str

    @field_validator("artifact_identities")
    @classmethod
    def _identities(cls, value: list[str]) -> list[str]:
        if value != sorted(set(value), key=lambda item: item.encode("utf-8")):
            raise ValueError("projection advisory identities must be sorted and unique")
        return value

    @model_validator(mode="after")
    def _count(self) -> "ProjectionAdvisory":
        if self.unprojected_count != len(self.artifact_identities):
            raise ValueError("projection advisory count must match its identities")
        return self


class ProjectionEvidence(BaseModel):
    """Whether one bounded workspace projection observation informed review."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-projection-evidence-v1"] = "playbill-projection-evidence-v1"
    status: Literal["used", "rejected"]
    coordinate: AcceptedCoordinate | None = None
    reason: (
        Literal[
            "observation_invalid",
            "presentation_policy_invalid",
            "coverage_missing",
            "coordinate_not_accepted",
            "coordinate_before_settlement_base",
        ]
        | None
    ) = None

    @model_validator(mode="after")
    def _shape(self) -> "ProjectionEvidence":
        if self.status == "used" and (self.coordinate is None or self.reason is not None):
            raise ValueError("used projection evidence requires a coordinate and no reason")
        if self.status == "rejected" and self.reason is None:
            raise ValueError("rejected projection evidence requires a reason")
        return self


class ProposalReview(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-proposal-review-v1"] = "playbill-proposal-review-v1"
    coordinate_kind: Literal["provisional"] = "provisional"
    proposal_id: str
    candidate: dict[str, Any]
    candidate_digest: str
    parent_semantic_root: str
    settlement_base: AcceptedCoordinate
    base_oid: str
    complete_members: list[dict[str, Any]]
    members: list[ReviewedMember]
    governance: dict[str, Any]
    provenance: dict[str, Any]
    originating_line: OriginatingLine | None = None
    rationale: str | None = None
    item_reasons: list[ProposalItemReason] = Field(default_factory=list)
    item_reason_count: int = 0
    item_reasons_next_cursor: str | None = None
    attestation_coverage: dict[str, Any]
    documents: list[dict[str, Any]]
    #: Documents linked `guides` the ClaimTypes and Procedure the proposal touches.
    guidance: list[ReviewGuidance] = Field(default_factory=list, exclude_if=lambda value: not value)
    #: Bounded transitive downstream Claims pinned to premises this proposal changes or contends.
    blast_radius: BlastRadius | None = Field(default=None, exclude_if=lambda value: value is None)
    redactions: list[str]
    projection_advisory: ProjectionAdvisory | None = None
    projection_evidence: ProjectionEvidence | None = None
    rejection_reason_counts: dict[str, int] = Field(
        default_factory=dict, exclude_if=lambda value: not value
    )
    prior_refusal_coverage: PriorRefusalCoverage | None = None
    #: A compiler upgrade's one-way notice: what activating it means.
    compiler_upgrade: CompilerUpgradeNotice | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    #: C14: candidate values and evidence drawn from Captures withheld from this
    #: reader are left out; the candidate digest and every commitment stay.
    withheld: BodyRestricted | None = Field(default=None, exclude_if=lambda value: value is None)


ProposalReviewResponse: TypeAlias = Annotated[
    ProposalReview | ProposalReviewSummary, Field(discriminator="tag")
]


class ApprovalChallenge(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-approval-challenge-v1"] = "playbill-approval-challenge-v1"
    proposal_id: str
    signer_principal: dict[str, Any]
    signer_key_history_ref: str
    statement: dict[str, Any]
    review: ProposalReview
    required_workspace_sources: tuple[str, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )


class ActivationReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-activation-receipt-v1"] = "playbill-activation-receipt-v1"
    proposal_id: str
    activated_by: str
    status: Literal["accepted", "lost_cas"]
    accepted_coordinate: AcceptedCoordinate | None
    workspace_advertisement: WorkspaceAdvertisement
    #: The proposal this one re-admitted at the head, when it is a readmission
    #: (a moved proposal an approval or activation landed): the one reviewed.
    readmits: str | None = Field(default=None, exclude_if=lambda value: value is None)

    def __str__(self) -> str:
        """What activated, as text; ``repr()`` is its first line."""

        from cruxible_client.contracts.text_display import approval_result_lines

        return "\n".join(approval_result_lines(self))

    def __repr__(self) -> str:
        from cruxible_client.contracts.text_display import one_line_repr

        return one_line_repr(self)


#: Why an approval did not activate its candidate: the signer held activation
#: for someone else, more approvals are required, the caller's tier may not
#: activate, or accepted state moved past the proposal (readmit it first).
ApprovalNotActivated = Literal["held", "approvals_remaining", "activation_not_permitted", "stale"]


class ApprovalReceipt(BaseModel):
    """One recorded approval, and the activation it completed or why there was none.

    An approval that leaves nothing outstanding activates the candidate in the
    same call unless the signer held it (``hold``) or may not activate.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-approval-receipt-v1"] = "playbill-approval-receipt-v1"
    proposal_id: str
    candidate_digest: str
    signer_id: str
    submitted_by: str
    signing_semantic_root: str
    attestation_digest: str
    key_history_ref: str
    activation: ActivationReceipt | None = None
    not_activated: ApprovalNotActivated | None = None
    approvals_remaining: int = Field(default=0, ge=0)
    git_workspace_note: GitWorkspaceNote | None = None
    #: The proposal this one re-admitted at the head, when it is a readmission
    #: (a moved proposal an approval landed): the one the signer reviewed.
    readmits: str | None = Field(default=None, exclude_if=lambda value: value is None)
    #: While approvals remain: who must each still sign (a principal change's
    #: proposer), and who may give the rest.
    required_signers: tuple[str, ...] = Field(default=(), exclude_if=lambda value: not value)
    eligible_signers: tuple[str, ...] = Field(default=(), exclude_if=lambda value: not value)

    def __str__(self) -> str:
        """Who signed and what activated, as text; ``repr()`` is its first line."""

        from cruxible_client.contracts.text_display import approval_result_lines

        return "\n".join(approval_result_lines(self))

    def __repr__(self) -> str:
        from cruxible_client.contracts.text_display import one_line_repr

        return one_line_repr(self)


ProposalActivationResult = ActivationReceipt | ProposalRecompiled
ProposalApprovalResult = ApprovalReceipt | ActivationReceipt | ProposalRecompiled


class FloorRefreshResult(BaseModel):
    """Client-owned truth about the optional workspace floor refresh."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-floor-refresh-result-v1"] = "playbill-floor-refresh-result-v1"
    status: Literal["not_configured", "refreshed", "failed"]
    path: str | None = None
    destination: str | None = None
    floor_digest: str | None = None
    coordinate: AcceptedCoordinate | None = None
    message: str | None = None


class FileContext(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-source-context-v1"] = "playbill-source-context-v1"
    accepted_coordinate: AcceptedCoordinate
    documents: list[dict[str, Any]]


class FileCheckResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-source-check-v1"] = "playbill-source-check-v1"
    compilation_digest: str
    accepted_coordinate: AcceptedCoordinate
    alignments: list[dict[str, Any]]


class NextRebuildResult(BaseModel):
    """Receipt for rebuilding the next worker's facts and rows from nothing."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-next-rebuild-result-v1"] = "playbill-next-rebuild-result-v1"
    instance_id: str
    #: The accepted coordinate the rebuilt state follows.
    coordinate: AcceptedCoordinate
    #: The derivation format the state was rebuilt in.
    format: int
    #: Claims with facts, row keys and stored rows after the rebuild.
    claims: int
    keys: int
    rows: int


class InstanceDecommissionResult(BaseModel):
    """Receipt for the terminal lifecycle state of one governed instance."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-instance-decommission-result-v1"] = (
        "playbill-instance-decommission-result-v1"
    )
    #: ``would_decommission`` answers a preview, which stamped nothing; commit it
    #: with ``at`` set to this coordinate's git oid.
    status: Literal["decommissioned", "would_decommission"]
    instance_id: str
    reason: str
    decommissioned_at: str
    decommissioned_by: str
    coordinate: AcceptedCoordinate


class LedgerMirror(BaseModel):
    """Where one instance publishes its ledger, and whether that copy is current.

    `ledger set-mirror` binds a remote and waits boundedly for initial publication;
    `orient` shows the URL and `next` its health. A publish barrier is acknowledged when
    published_sequence reaches wait_sequence, even if newer work is pending. The
    URL carries no credential -- one that could is refused before it is stored --
    so this model is safe to print, log and hand to anyone who may read the
    instance at all.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-ledger-mirror-v1"] = "playbill-ledger-mirror-v1"
    instance_id: str
    mirror_url: str
    #: ``would_publish`` answers a preview: nothing was bound, requested or sent.
    status: Literal["current", "behind", "pending", "publishing", "would_publish"]
    #: A preview's accepted coordinate; binding a mirror commits only with
    #: ``at`` set to its git oid.
    coordinate: AcceptedCoordinate | None = None
    attempted_at: str | None = None
    published_main_oid: str | None = None
    requested_sequence: int = Field(default=0, ge=0)
    attempted_sequence: int = Field(default=0, ge=0)
    published_sequence: int = Field(default=0, ge=0)
    published_refs: dict[str, str] = Field(default_factory=dict)
    wait_sequence: int | None = Field(default=None, ge=0)
    detail: str | None = None


class LedgerMirrorCleared(BaseModel):
    """The mirror an instance stopped publishing to, or would stop on a preview.

    Clearing calls nothing back: what was already sent stays on the remote.
    ``already_clear`` answers an instance that had no mirror bound.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["cruxible-ledger-mirror-cleared-v1"] = "cruxible-ledger-mirror-cleared-v1"
    instance_id: str
    status: Literal["cleared", "would_clear", "already_clear"]
    previous_mirror_url: str | None = None
    #: A preview's accepted coordinate; commit it with ``at`` set to its git oid.
    coordinate: AcceptedCoordinate | None = None


ClaimTypeLintCode: TypeAlias = Literal[
    "cruxible.claim_type.evidence_policy_admits_no_accepted_contract",
    "cruxible.claim_type.anticipated_source_contract_omitted",
    "cruxible.claim_type.attestation_threshold_disabled",
    # A permitted role no evidence rule admits: a write in that role lands uncovered.
    "cruxible.claim_type.permitted_role_unadmitted",
    # The field's short name is reserved, so it always reads by its full predicate.
    "cruxible.claim_type.field_name_reserved",
    "cruxible.claim_type.inverse_on_enum_or_boolean",
    "cruxible.claim_type.stale_eligible_never_current",
    "cruxible.claim_type.description_missing",
    "cruxible.claim_type.subject_kind_undeclared",
    # Definition-time modelling hints: a field naming what the ledger records, a
    # long free string (prose), an enum whose members name things (a kind).
    "cruxible.claim_type.field_restates_ledger",
    "cruxible.claim_type.string_holds_prose",
    "cruxible.claim_type.enum_members_name_things",
]


class ClaimTypeLintWarning(BaseModel):
    """One advisory finding about a ClaimType's evidence policy, with its fix."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    code: Annotated[ClaimTypeLintCode, CurrentCode]
    field_path: str
    source_id: str | None = None
    # Evidence-policy warnings name the contract they concern; others name none.
    contract_identity: str | None = None
    contract_digest: str | None = None
    #: The rule fragment that would resolve the warning, as authored input.
    replacement_rule_fragment: dict[str, Any]
    #: The definition warned about (``ClaimType:<predicate>``,
    #: ``SubjectKind:<name>``) when one lint covers several: a change set's.
    artifact: str | None = Field(default=None, exclude_if=lambda value: value is None)


class ClaimTypeProposalLint(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-claim-type-proposal-lint-v1"] = "playbill-claim-type-proposal-lint-v1"
    warnings: tuple[ClaimTypeLintWarning, ...]


class ClaimTypeInputProposalResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-claim-type-input-proposal-result-v1"] = (
        "playbill-claim-type-input-proposal-result-v1"
    )
    proposal: ProposalInspection
    lint: ClaimTypeProposalLint


class ClaimTypeMigrationPreflight(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-claim-type-migration-preflight-v1"] = (
        "playbill-claim-type-migration-preflight-v1"
    )
    coordinate: AcceptedCoordinate
    successor_artifact_digest: str
    dependents: list[dict[str, Any]]
    semantic_delta: list[SemanticFieldDelta]
    warnings: list[dict[str, Any]] = []
    lint: ClaimTypeProposalLint | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )


class ClaimTypeMigrationResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-claim-type-migration-result-v3"] = (
        "playbill-claim-type-migration-result-v3"
    )
    operation_digest: str
    dependents: list[dict[str, Any]]
    proposal: ProposalInspection
    semantic_delta: list[SemanticFieldDelta]
    warnings: list[dict[str, Any]] = []
    lint: ClaimTypeProposalLint | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )


ClaimTypeMigrationResponse: TypeAlias = ClaimTypeMigrationPreflight | ClaimTypeMigrationResult


class CaptureEvidenceAdmission(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["cruxible-capture-evidence-admission-v2"]
    status: Literal["admitted", "not_admitted"]
    rule_id: str | None = None
    admission: Literal["origin_only", "direct", "derivational"] | None = None
    refusal_code: str | None = None
    closest_rule_id: str | None = None


class CaptureAdmissionAccount(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["cruxible-capture-admission-account-v2"]
    citation_id: str
    capture_digest: str
    citation_role: Literal["evidence", "copy", "legacy"]
    citation_origin: Literal["independent", "self_source", "legacy"]
    capture_contract_identity: str
    capture_contract_digest: str
    status: Literal["admitted", "not_admitted", "not_evidence"]
    decision: CaptureEvidenceAdmission | None


class ClaimViewRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-claim-read-v2"]
    coordinate_kind: Literal["canonical"]
    coordinate: AcceptedCoordinate
    envelope: dict[str, Any]
    facts: list[dict[str, Any]]
    admission_evaluation_time: str
    admission_accounts: list[CaptureAdmissionAccount]
    statement: ClaimStatementCard


class CandidateStatusRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-candidate-status-v1"] = "playbill-candidate-status-v1"
    state: Literal[
        "draft",
        "preflight_refused",
        "ready_to_submit",
        "awaiting_external_approval",
        "approval_invalid",
        "ready_to_activate",
        "conflicted_after_rebase",
        "superseded",
        "accepted",
        "terminal",
    ]
    proposal_id: str | None = None
    candidate_digest: str | None = None
    current_accepted_coordinate: AcceptedCoordinate
    path_to_acceptance: list[dict[str, Any]] = Field(default_factory=list)
    accepted_generation: AcceptedCoordinate | None = None


class AuthoringIntentViewRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-authoring-intent-view-v1"] = "playbill-authoring-intent-view-v1"
    intent: dict[str, Any]


class AuthoringExampleResult(BaseModel):
    """One model-constructed, executable authoring input example."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-authoring-example-result-v1"] = "playbill-authoring-example-result-v1"
    name: AuthoringExampleName
    payload: AuthoringInput
    #: A line to read beside the payload, such as that cron is evaluated in UTC.
    note: str | None = None


class AuthoringIntentListRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-authoring-intent-list-v1"] = "playbill-authoring-intent-list-v1"
    intents: list[dict[str, Any]] = Field(default_factory=list)


class AuthoringPreflightResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-authoring-preflight-result-v1"] = (
        "playbill-authoring-preflight-result-v1"
    )
    verdict: Literal["passed", "refused"]
    # The same self-digesting certificate and bounded frontier the daemon
    # computed: a reader validates them on parse rather than probing a dict.
    certificate: PreflightCertificate
    frontier: DiagnosticFrontier
    resolved_trigger_contracts: tuple[ResolvedTriggerCaptureContract, ...] = Field(
        default=(),
        exclude_if=lambda value: not value,
    )
    lint: ClaimTypeProposalLint | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    #: The payload is identical to accepted state: a submit proposes nothing
    #: and makes no generation (S2).
    unchanged: bool = Field(default=False, exclude_if=lambda value: value is False)


class AuthoringSubmitResultRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-authoring-submit-result-v1"] = "playbill-authoring-submit-result-v1"
    outcome: AuthoringLanding
    #: Each kit-bundled definition this change retires, said once (S7): it
    #: stays retired across that kit's upgrades.
    warnings: tuple[str, ...] = Field(default=(), exclude_if=lambda value: not value)
    intent: dict[str, Any]
    status: CandidateStatusRecord
    workspace_advertisement: WorkspaceAdvertisement = NOT_ATTACHED_ADVERTISEMENT
    # True when this submit amends an existing Claim identity in place.
    identity_stable: bool = False
    claim_revision: int | None = None
    # One row per submitted member, so a changeset answers the same two
    # questions once per member instead of once for the whole submission.
    members: tuple[dict[str, Any], ...] = ()
    # The preflight this submit ran, when the request compiled and submitted in
    # one call; a refused verdict carries the diagnostics compile would have.
    preflight: AuthoringPreflightResult | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )


class BlockDeclareResult(BaseModel):
    """One projection block registered with the instance that governs its page.

    A block declared with `block repin` was known only to the bytes in the page:
    `next` could ask whether a marker was sanctioned for one declaration road
    and answered it by a string prefix, and `workspace detach` could not refuse
    on a block it had never heard of. The declaration is protocol state, not
    accepted state -- it records that this instance stands behind this marker,
    not what the marker says.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-block-declare-result-v1"] = "playbill-block-declare-result-v1"
    source_id: str
    block_id: str
    outcome: Literal["declared", "redeclared"]
    declared_generation: int = Field(ge=0)
    coordinate: AcceptedCoordinate


class BlockDepublishResult(BaseModel):
    """One declared block released from the registration that demanded it.

    A registration nothing released kept `next` demanding the frame back for a
    block a later ruling had deleted, with the repair "restore it". This is the
    transition out, addressed the way the page names it: a source and a block.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-block-depublish-result-v1"] = "playbill-block-depublish-result-v1"
    source_id: str
    block_id: str
    #: ``would_depublish`` answers a preview, which released nothing.
    outcome: Literal["depublished", "already_depublished", "would_depublish"]
    coordinate: AcceptedCoordinate


class ProcedureReadiness(BaseModel):
    """How one accepted Procedure can run, with its exact artifact (SDK internal read)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-procedure-readiness-result-v2"] = (
        "playbill-procedure-readiness-result-v2"
    )
    coordinate: AcceptedCoordinate
    procedure_identity: dict[str, Any]
    artifact_digest: str
    definition_digest: str
    artifact: _ProcedureArtifact
    #: The governed Contracts the boundaries pin, with the Contracts they nest.
    contracts: list[_Contract] = []
    runnable: ProcedureRunnable
    unsupported_nodes: list[ProcedureNodeSupport]
    next_operation: dict[str, Any]


class PolicyInForceList(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-policy-in-force-list-v1"] = "playbill-policy-in-force-list-v1"
    coordinate: AcceptedCoordinate
    policies: list[PolicyInForce]
    truncated: bool = False
    next_cursor: str | None = None


class ProcedureRunState(BaseModel):
    investigation: InvestigationBinding | None = None
    trigger_binding: LineTriggerBinding | None = None
    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-procedure-run-state-v2"] = "playbill-procedure-run-state-v2"
    run_id: str | None
    procedure_identity: dict[str, Any]
    procedure_artifact_digest: str
    bound_coordinate: AcceptedCoordinate
    head_at_admission: AcceptedCoordinate
    lane: Literal["current", "replay"]
    evaluation_time: str
    status: Literal[
        "running",
        "succeeded",
        "admission_refused",
        "node_refused",
        "operational_failed",
        "internal_failed",
        "halted",
    ]
    pending_inputs: list[str]
    outcomes: list[dict[str, Any]]
    next_operation: dict[str, Any]
    result: Any = None
    #: Withheld (actor left out) from a reader who may not see the run's
    #: arming credential, as on the run card.
    attribution: (
        Annotated[
            ProcedureRunAttribution | ProcedureRunAttributionWithheld,
            Field(discriminator="tag"),
        ]
        | None
    ) = None
    semantic_replay_key_digest: str | None = None
    semantic_result_digest: str | None = None
    receipt: ProcedureRunReceipt | ProcedureRunReceiptWithheld | None = None
    receipt_digest: str | None = None
    terminal: ProcedureTerminal | None = None
    children: list[ProcedureChildInvocation] = Field(default_factory=list)
    source_observations: list[ProcedureSourceObservation] = Field(default_factory=list)
    terminal_egress: list[ProcedureTerminalEgress] = Field(default_factory=list)
    findings: list[ClaimsDiagnostic] = Field(default_factory=list)
    findings_count: int = 0
    completeness: RunCompleteness | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    #: Every node that finished, in journal order, with its run summary.
    nodes: list[GetRunNode] = Field(default_factory=list, exclude_if=lambda value: not value)
    #: A finished run's counts: written/settled/proposed, refused (top codes),
    #: inbox postings and completeness; ``status`` alone says only that it finished.
    counts: RunCounts | None = Field(default=None, exclude_if=lambda value: value is None)
    #: C14: the run read Captures of a restricted kind, so its output, findings
    #: and node summaries are withheld from a reader without the key.
    withheld: BodyRestricted | None = Field(default=None, exclude_if=lambda value: value is None)
    #: F6.2: single top-level structured gate outcome for a finished run.
    gate_outcome: GateOutcome | None = Field(default=None, exclude_if=lambda value: value is None)
    #: Compact wire summary fields populated when ``compact=True`` on Line runs.
    outcomes_count: int | None = Field(default=None, ge=0, exclude_if=lambda value: value is None)
    outcomes_by_kind: dict[str, int] = Field(
        default_factory=dict, exclude_if=lambda value: not value
    )
    terminal_egress_summary: list[GetRunTerminalSummary] = Field(
        default_factory=list, exclude_if=lambda value: not value
    )
    result_truncated: bool = Field(default=False, exclude_if=lambda value: not value)

    @model_validator(mode="after")
    def _populate_gate_outcome(self) -> ProcedureRunState:
        if (self.gate_outcome is None or self.withheld is not None) and self.status != "running":
            object.__setattr__(self, "gate_outcome", gate_outcome_for_procedure_run(self))
        return self

    @property
    def coordinate(self) -> AcceptedCoordinate:
        return self.bound_coordinate


class NextRepair(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    operation: Annotated[NextRepairOperation, CurrentCode]
    target: str
    required_change: str
    arguments: Any = Field(default_factory=dict)
    # Composed by the daemon from the fields beside it; absent on a hand edit
    # and on an operation whose arguments do not name every operand.
    command: str | None = None
    #: Other repairs for the same row when the agent judges which applies (retire
    #: the losing contender, re-bind or retire a drifted citation). Each is
    #: composed for this caller like the primary; one it cannot run is left out.
    #: Absent on a row with one repair, so its bytes and ``item_id`` hold.
    alternatives: tuple[NextRepair, ...] = Field(default=(), exclude_if=lambda value: not value)
    #: Operands only the caller holds; ``command`` shows each as a placeholder
    #: (TEXT, FILE#ANCHOR, CAP) to replace. Absent when it names every operand.
    operands_to_add: tuple[NextRepairOperand, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )

    @field_validator("alternatives")
    @classmethod
    def _flat_alternatives(cls, value: tuple[NextRepair, ...]) -> tuple[NextRepair, ...]:
        if any(item.alternatives for item in value):
            raise ValueError("a repair alternative carries no alternatives of its own")
        return value


class NextRepairRequirement(BaseModel):
    """What running a withheld repair needs that this caller does not have.

    The row stays in the queue; only its repair is withheld. ``because`` names
    the gate: the permission ``tier`` the ``tool`` runs at, the MCP tool
    ``profile`` that advertises it, and/or ``authoring`` when this caller cannot
    author here at all; ``authoring_refusal`` then carries whoami's code,
    detail and repair. ``author``: only the proposal's author runs it.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-next-repair-requirement-v1"] = "playbill-next-repair-requirement-v1"
    operation: Annotated[NextRepairOperation, CurrentCode]
    tool: str
    tier: Literal["read_only", "governed_write", "graph_write", "admin"]
    profile: Literal["full"] | None = None
    because: list[NextRepairGate]
    authoring_refusal: AuthoringRefusal | None = None


class NextFinding(BaseModel):
    """One more finding about the same underlying fact as the row that carries it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-next-finding-v1"] = "playbill-next-finding-v1"
    severity: NextSeverity
    reason: NextReason
    subject_identity: str
    related_identities: list[str] = Field(default_factory=list)
    detail: Any = Field(default_factory=dict)
    # None when this caller cannot run it; `repair_requires` then says why.
    repair: NextRepair | None
    repair_requires: NextRepairRequirement | None = None


class NextItem(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-next-item-v1"] = "playbill-next-item-v1"
    item_id: str
    severity: NextSeverity
    reason: NextReason
    subject_identity: str
    related_identities: list[str] = Field(default_factory=list)
    detail: Any = Field(default_factory=dict)
    # None when this caller's surface, tool profile or tier cannot run it: the
    # row stays, and `repair_requires` says what running it needs.
    repair: NextRepair | None
    findings: list[NextFinding] = Field(
        default_factory=list,
        exclude_if=lambda value: not value,
    )
    repair_requires: NextRepairRequirement | None = None
    #: When the condition this row's reason reports began, read from state that
    #: already records it (a Line's acceptance, a run's failure, an attestation,
    #: a window's close). Absent when no record gives it cheaply. Not part of
    #: ``item_id``: it describes the row, it does not identify it. A delta
    #: carries a kept row whose ``since`` moved, under the same ``item_id``.
    since: str | None = Field(default=None, exclude_if=lambda value: value is None)

    @field_validator("item_id")
    @classmethod
    def _item_id(cls, value: str) -> str:
        Sha256Value.from_tagged(value)
        return value


class NextHealth(BaseModel):
    """One environment facet: its state, what it saw, and the repair if it needs one."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-next-health-v1"] = "playbill-next-health-v1"
    state: str
    detail: Any = Field(default_factory=dict)
    repair: NextRepair | None = None
    # The facet needs a repair this caller cannot perform, so it was dropped.
    repair_hidden: bool = False
    repair_requires: NextRepairRequirement | None = None


class NextStatus(BaseModel):
    """The environment the queue was read in, beside the work rather than in it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-next-status-v1"] = "playbill-next-status-v1"
    blocking: bool
    instance: NextHealth
    floor: NextHealth
    ledger_mirror: NextHealth
    provider_lane: NextHealth
    procedure_catalog: NextHealth
    compiler: NextHealth
    line_dispatch: NextHealth
    consumers: NextHealth
    #: Whether a live Trigger schedules every internal action.
    triggers: NextHealth
    #: Rows parked by a current ``unsure`` attestation. No row is left out for
    #: the caller: one whose repair it cannot run keeps `repair_requires`.
    held: int = Field(default=0, ge=0)
    #: Present only while the earlier-refusal index lags the accepted head.
    prior_refusal_coverage: PriorRefusalCoverage | None = None
    #: Workspace roots cited by accepted state that this caller did not observe
    #: (absent from ``workspace_observation.observed_roots``). Omitted when empty.
    unobserved_roots: list[str] = Field(default_factory=list, exclude_if=lambda value: not value)
    #: Explicit workspace source ID scope evaluated from
    #: ``workspace_observation.observed_source_ids``. Omitted on unscoped reads.
    observed_source_ids: list[str] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    #: True when ``observed_source_ids`` was supplied and at least one live visible
    #: cited workspace source outside that scope was omitted instead of emitting
    #: ``citation_source_unobserved``. Omitted when False.
    unobserved_sources_omitted: bool = Field(default=False, exclude_if=lambda value: not value)


class NextResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-next-result-v2"] = "playbill-next-result-v2"
    coordinate: AcceptedCoordinate
    evaluation_time: str
    observed_domains: list[
        Literal[
            "accepted_state",
            "workspace_floor",
            "workspace_sources",
            "workspace_projections",
        ]
    ]
    unobserved_domains: list[
        Literal[
            "accepted_state",
            "workspace_floor",
            "workspace_sources",
            "workspace_projections",
        ]
    ]
    # The environment the queue was read in: instance, floor, ledger mirror,
    # provider lane and Procedure catalog health, beside the work items.
    status: NextStatus
    items: list[NextItem]
    # Every row the whole answer carries -- the queue, or on a delta its
    # changed rows -- of which `items` is one page. `result_digest` names the
    # whole queue on every page; `next_cursor` continues this answer.
    total_items: int = Field(ge=0)
    next_cursor: str | None = None
    result_digest: str
    # Set only on a delta. Items are the changed rows while result_digest names
    # the complete current queue, so callers may echo it as the next cursor.
    delta_since: str | None = None
    attestation_head_digest: str
    removed_item_ids: list[str] = Field(
        default_factory=list,
        exclude_if=lambda value: not value,
    )

    @field_validator("removed_item_ids")
    @classmethod
    def _removed_item_ids(cls, value: list[str]) -> list[str]:
        for item_id in value:
            Sha256Value.from_tagged(item_id)
        if value != sorted(set(value), key=lambda item: item.encode("ascii")):
            raise ValueError("removed next item IDs must be ASCII byte-sorted and unique")
        return value

    @field_validator("attestation_head_digest")
    @classmethod
    def _attestation_head(cls, value: str) -> str:
        Sha256Value.from_tagged(value)
        return value

    @model_validator(mode="after")
    def _page_shape(self) -> "NextResult":
        if self.removed_item_ids and not self.delta_since:
            raise ValueError("removed next item IDs are valid only on a delta")
        if len(self.items) > self.total_items:
            raise ValueError("a next page cannot carry more rows than its answer")
        if self.next_cursor is not None and len(self.items) == self.total_items:
            raise ValueError("a next answer carried whole has no further page")
        carried_ids = {item.item_id for item in self.items}
        if not set(self.removed_item_ids).issubset(carried_ids):
            raise ValueError("removed next item IDs must name carried delta rows")
        return self


class BlockObserveResult(BaseModel):
    """The declared blocks of the pages a client read, recorded for block-churn detection."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-block-observe-result-v1"] = "playbill-block-observe-result-v1"
    #: ``would_record`` answers a preview, which appended nothing.
    status: Literal["recorded", "would_record"] = "recorded"
    coordinate: AcceptedCoordinate
    generation: int = Field(ge=0)
    observation_coverage: dict[str, Any]


class AuditFactors(BaseModel):
    """Exact integer factors behind one audit row's rank."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    unique_dependent_count: int = Field(ge=0)
    qualifying_consumption_touch_count: int = Field(ge=0)
    stake: int = Field(ge=1)
    single_source: bool
    proposer_observed_only: bool
    zero_corroboration: bool
    near_freshness_horizon: bool
    weakness: int = Field(ge=1, le=5)
    first_accepted_generation: int = Field(ge=0)
    last_independent_verification_generation: int = Field(ge=0)
    never_verified: bool
    staleness: int = Field(ge=1)


class AuditEvidenceRef(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal[
        "accepted_claim",
        "claim_attestation",
        "claim_type",
        "consumption_aggregate",
        "dependent",
        "supporting_capture",
    ]
    identity: str
    artifact_digest: str | None = None
    generation: int | None = Field(default=None, ge=0)
    facts: dict[str, Any] = Field(default_factory=dict)


class AuditRow(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-audit-claim-row-v1"] = "playbill-audit-claim-row-v1"
    claim_path: str
    claim_identity: dict[str, Any]
    claim_artifact_digest: str
    claim_statement_digest: str
    subject_identity: dict[str, Any]
    claim_type_identity: dict[str, Any]
    verdict: str
    currency: str
    factors: AuditFactors
    rank_score: int = Field(ge=1)
    evidence_refs: list[AuditEvidenceRef]
    #: The audited Claim as a text line shows it (subject, field, value).
    statement: ClaimLine | None = Field(default=None, exclude_if=lambda value: value is None)


class AuditScope(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-audit-scope-v1"] = "playbill-audit-scope-v1"
    claim_type_identities: list[str] = Field(default_factory=list)
    subject_kinds: list[str] = Field(default_factory=list)


class AuditCoveredClaim(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    claim_identity: dict[str, Any]
    artifact_digest: str


class AuditCoverage(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-audit-coverage-v1"] = "playbill-audit-coverage-v1"
    access_permitted: bool
    declared_scope: AuditScope
    covered_claims: list[AuditCoveredClaim]
    candidate_claim_count: int = Field(ge=0)
    returned_claim_count: int = Field(ge=0)
    omitted_claim_count: int = Field(ge=0)
    omission_reasons: list[Literal["byte_budget_exceeded", "row_budget_exceeded"]]


class AuditCursor(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-audit-cursor-v1"] = "playbill-audit-cursor-v1"
    coordinate: AcceptedCoordinate
    evaluation_time: str
    operational_input_head_digest: str
    scope_digest: str
    next_offset: int = Field(ge=1)
    cursor_digest: str


class AuditResult(BaseModel):
    """Read-only ranked Claim patrol plus completed-run coverage accounting."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-audit-result-v1"] = "playbill-audit-result-v1"
    coordinate: AcceptedCoordinate
    generation: int = Field(ge=0)
    evaluation_time: str
    operational_input_head_digest: str
    audited_through_generation: int | None = Field(default=None, ge=0)
    rows: list[AuditRow]
    coverage: AuditCoverage
    next_cursor: AuditCursor | None = None
    result_digest: str


def _since_digest(domain: str, payload: dict[str, Any]) -> str:
    return (
        "sha256:"
        + hashlib.sha256(canonical_json({"tag": domain, **payload}).encode("utf-8")).hexdigest()
    )


def _validate_since_access_profile(value: dict[str, Any]) -> dict[str, Any]:
    if (
        set(value)
        != {
            "tag",
            "profile_id",
            "permitted_access_classes",
            "disclose_restricted_existence",
        }
        or value.get("tag") != "playbill-coverage-access-profile-v1"
    ):
        raise ValueError("since access_profile is not a CoverageAccessProfile")
    classes = value.get("permitted_access_classes")
    if not isinstance(classes, list | tuple) or any(not isinstance(item, str) for item in classes):
        raise ValueError("since access_profile classes must be strings")
    if list(classes) != sorted(set(classes)):
        raise ValueError("since access_profile classes must be sorted and unique")
    if any(item not in {"public", "instance", "restricted"} for item in classes):
        raise ValueError("since access_profile contains an unknown access class")
    profile_id = value.get("profile_id")
    if (
        not isinstance(profile_id, str)
        or re.fullmatch(r"[a-z][a-z0-9_.-]{0,127}", profile_id) is None
        or not isinstance(value.get("disclose_restricted_existence"), bool)
    ):
        raise ValueError("since access_profile is malformed")
    return value


class SinceCursor(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-since-cursor-v1"] = "playbill-since-cursor-v1"
    instance_id: str
    lower_generation: int = Field(ge=0)
    head_coordinate: AcceptedCoordinate
    access_profile: dict[str, Any]
    max_rows: int = Field(ge=1, le=1000)
    max_bytes: int = Field(ge=1, le=1_048_576)
    last_generation: int = Field(ge=1)
    last_member_path: str
    cursor_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")

    _profile = field_validator("access_profile")(_validate_since_access_profile)

    @model_validator(mode="after")
    def _digest(self) -> "SinceCursor":
        payload = self.model_dump(mode="json")
        payload.pop("tag")
        payload.pop("cursor_digest")
        if self.cursor_digest != _since_digest("playbill-since-cursor-v1", payload):
            raise ValueError("since cursor digest does not reproduce")
        return self


class SinceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-since-request-v1"] = "playbill-since-request-v1"
    generation: int = Field(ge=0)
    at: AcceptedCoordinate | None = None
    access_profile: dict[str, Any]
    max_rows: int = Field(default=100, ge=1, le=1000)
    max_bytes: int = Field(default=65_536, ge=1, le=1_048_576)
    cursor: SinceCursor | None = None

    _profile = field_validator("access_profile")(_validate_since_access_profile)


class SinceRow(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-since-row-v1"] = "playbill-since-row-v1"
    generation: int = Field(ge=1)
    changeset_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    candidate_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    member_path: str
    artifact_kind: str
    disposition: Literal[
        "generated-successor",
        "hand-authored-successor",
        "invalidation",
        "replacement",
        "create",
        "replace",
        "retire",
        "delete",
    ]
    artifact_digest: str | None
    predecessor_artifact_digest: str | None
    #: A Claim member's statement as that generation recorded it, read from the
    #: row's own artifact; absent for other kinds and from a producer that
    #: reads none, so the result digest of such a page is unchanged.
    statement: ClaimLine | None = Field(default=None, exclude_if=lambda value: value is None)

    @field_validator("artifact_digest", "predecessor_artifact_digest")
    @classmethod
    def _digests(cls, value: str | None) -> str | None:
        if value is not None and (
            len(value) != 71
            or not value.startswith("sha256:")
            or any(character not in "0123456789abcdef" for character in value[7:])
        ):
            raise ValueError("since artifact digest is malformed")
        return value


class SinceResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-since-result-v1"] = "playbill-since-result-v1"
    coordinate: AcceptedCoordinate
    generation: int = Field(ge=0)
    rows: list[SinceRow]
    next_cursor: SinceCursor | None = None
    truncated: bool
    result_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")

    @model_validator(mode="after")
    def _digest(self) -> "SinceResult":
        payload = self.model_dump(mode="json")
        payload.pop("tag")
        payload.pop("result_digest")
        if self.result_digest != _since_digest("playbill-since-result-v1", payload):
            raise ValueError("since result digest does not reproduce")
        return self


class CoverageResult(BaseModel):
    """One resolved coverage answer: the whole `playbill-coverage-result-v1`.

    ``result`` carries the frozen coverage grammar verbatim -- span results,
    cards, the one batch summary, coverage health, accepted coordinate, scope,
    manifest epoch, and the index/overlay/manifest digests the answer was
    resolved against. Coverage remains reproducible from those three digests;
    a successful outer read may additionally append a local consumption touch,
    which enters neither this answer nor accepted state.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-coverage-result-v1"] = "playbill-coverage-result-v1"
    coordinate: AcceptedCoordinate
    result: dict[str, Any]
    #: The Claims the answer's cards address, as text lines show them; outside
    #: the frozen ``result`` grammar, so its digests are unaffected.
    claims: tuple[ClaimLine, ...] = Field(default=(), exclude_if=lambda value: not value)
    #: Server-issued single-use coverage receipt binding this scan to its
    #: coordinate and verified source commitments; outside ``result``.
    observation_receipt: str | None = Field(default=None, exclude_if=lambda value: value is None)


class FloorFile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    path: str
    content_base64: str


FloorExportPart = Literal["discovery"]
"""An opt-in part of a v5 floor export.

``discovery`` adds the discovery cards (``subjects/``, ``claim-types/``,
``procedures/`` and ``coverage-manifest.json``) to the grep-first floor.
"""


class FloorExport(BaseModel):
    """The deterministic greppable floor as base64 bytes keyed by floor path.

    ``manifest`` is the decoded compact root ``manifest.json``: it binds
    ``checksums.json`` (every file's digest and ``changed_at``) and the
    accepted coordinate it was projected from. The service is filesystem-free,
    so materializing the directory is the client's act.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-floor-export-v7"] = "playbill-floor-export-v7"
    coordinate: AcceptedCoordinate
    manifest: dict[str, Any]
    files: list[FloorFile]


class WorkspaceFloorWriteResult(BaseModel):
    """A verified floor export materialized by the workspace writer."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-workspace-floor-write-result-v1"] = (
        "playbill-workspace-floor-write-result-v1"
    )
    # `unchanged`: the directory already held exactly this floor.
    status: Literal["written", "unchanged"] = "written"
    path: str
    destination: str
    floor_digest: str
    coordinate: AcceptedCoordinate
    file_count: int = Field(ge=1)
    git_workspace_note: GitWorkspaceNote | None = None


class FloorDeliveryResult(BaseModel):
    """The same floor delta and write receipt returned by a daemon delivery."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    tag: Literal["playbill-floor-delivery-result-v1"] = "playbill-floor-delivery-result-v1"
    delta: FloorDelta
    written: WorkspaceFloorWriteResult
    export: FloorExport | None = None


class FloorConsumerOutcome(BaseModel):
    """One floor refresh at an accepted head, including a typed stalled outcome."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    tag: Literal["playbill-floor-consumer-outcome-v1"] = "playbill-floor-consumer-outcome-v1"
    generation: int = Field(ge=0)
    status: Literal["written", "unchanged", "failed"]
    file_count: int = Field(default=0, ge=0)
    error: str | None = None


class FloorDeliverNowRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    include: tuple[FloorExportPart, ...] = ()
    at: AcceptedCoordinate | None = None


class FloorDeliveryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    enabled: bool


class WorkspaceAttachResult(BaseModel):
    """Client-owned result of binding local config to an existing daemon host."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-workspace-attach-result-v1"] = "playbill-workspace-attach-result-v1"
    instance_id: str
    workspace_root: str
    config_path: str
    transport: str
    git_workspace_note: GitWorkspaceNote | None = None


class WorkspaceDetachResult(BaseModel):
    """One daemon host released from the Git worktree it was attached to.

    The registry exclusivity is a UNIQUE index on (backend, workspace_root), so
    a worktree can only ever be one host's. Moving one between hosts had no
    verb: the refusal named "archive/rebuild that host", which is not a verb
    either, and the rollback that does exactly this was reachable only from an
    initialization failure.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-workspace-detach-result-v1"] = "playbill-workspace-detach-result-v1"
    instance_id: str
    #: ``would_detach`` answers a preview, which released nothing.
    status: Literal["detached", "not_registered", "would_detach"]
    workspace_root: str | None = None
    #: The host's worktree binding this was checked against; commit a preview
    #: with ``at`` set to its digest.
    coordinate: StateCoordinate | None = None


class HostWorkspaceAttachResult(BaseModel):
    """One daemon host attached to a folder (Git or not), before or after its init.

    An initialized host attaches a plain folder, or a Git worktree in the
    ledger's own Git object format, that holds no part of the host's managed
    root; nothing is rebuilt. ``already_attached`` answers the folder the host
    already has (its ledger mirror is rebound). ``would_attach`` answers a
    preview, which registered nothing.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-host-workspace-attach-result-v1"] = (
        "playbill-host-workspace-attach-result-v1"
    )
    instance_id: str
    status: Literal["attached", "already_attached", "would_attach"]
    workspace_root: str
    #: Whether Cruxible is already initialized under the host.
    initialized: bool
    #: The host's worktree binding this was checked against, read where the
    #: attach writes it; commit a preview with ``at`` set to its digest.
    coordinate: StateCoordinate | None = None


class WorkspaceFloorStatus(BaseModel):
    """Freshness of the configured local floor against a daemon coordinate."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-workspace-floor-status-v1"] = "playbill-workspace-floor-status-v1"
    status: Literal["not_configured", "missing", "current", "stale", "invalid"]
    path: str | None = None
    destination: str | None = None
    installed_coordinate: AcceptedCoordinate | None = None
    current_coordinate: AcceptedCoordinate | None = None
    message: str | None = None
