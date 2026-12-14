"""Pydantic wire contracts for the public surface (lazy package exports)."""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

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

if TYPE_CHECKING:
    from cruxible_client.contracts._root import (
        ActivationReceipt as ActivationReceipt,
    )
    from cruxible_client.contracts._root import (
        ApprovalChallenge as ApprovalChallenge,
    )
    from cruxible_client.contracts._root import (
        ApprovalNotActivated as ApprovalNotActivated,
    )
    from cruxible_client.contracts._root import (
        ApprovalReceipt as ApprovalReceipt,
    )
    from cruxible_client.contracts._root import (
        AuditCoverage as AuditCoverage,
    )
    from cruxible_client.contracts._root import (
        AuditCoveredClaim as AuditCoveredClaim,
    )
    from cruxible_client.contracts._root import (
        AuditCursor as AuditCursor,
    )
    from cruxible_client.contracts._root import (
        AuditEvidenceRef as AuditEvidenceRef,
    )
    from cruxible_client.contracts._root import (
        AuditFactors as AuditFactors,
    )
    from cruxible_client.contracts._root import (
        AuditResult as AuditResult,
    )
    from cruxible_client.contracts._root import (
        AuditRow as AuditRow,
    )
    from cruxible_client.contracts._root import (
        AuditScope as AuditScope,
    )
    from cruxible_client.contracts._root import (
        AuthoringExampleName as AuthoringExampleName,
    )
    from cruxible_client.contracts._root import (
        AuthoringExampleResult as AuthoringExampleResult,
    )
    from cruxible_client.contracts._root import (
        AuthoringIntentListRecord as AuthoringIntentListRecord,
    )
    from cruxible_client.contracts._root import (
        AuthoringIntentViewRecord as AuthoringIntentViewRecord,
    )
    from cruxible_client.contracts._root import (
        AuthoringPreflightResult as AuthoringPreflightResult,
    )
    from cruxible_client.contracts._root import (
        AuthoringSubmitResultRecord as AuthoringSubmitResultRecord,
    )
    from cruxible_client.contracts._root import (
        BlockDeclareResult as BlockDeclareResult,
    )
    from cruxible_client.contracts._root import (
        BlockDepublishResult as BlockDepublishResult,
    )
    from cruxible_client.contracts._root import (
        BlockObserveResult as BlockObserveResult,
    )
    from cruxible_client.contracts._root import (
        CandidateStatusRecord as CandidateStatusRecord,
    )
    from cruxible_client.contracts._root import (
        CaptureAdmissionAccount as CaptureAdmissionAccount,
    )
    from cruxible_client.contracts._root import (
        CaptureEvidenceAdmission as CaptureEvidenceAdmission,
    )
    from cruxible_client.contracts._root import (
        CasObjectResult as CasObjectResult,
    )
    from cruxible_client.contracts._root import (
        ClaimTypeInputProposalResult as ClaimTypeInputProposalResult,
    )
    from cruxible_client.contracts._root import (
        ClaimTypeLintCode as ClaimTypeLintCode,
    )
    from cruxible_client.contracts._root import (
        ClaimTypeLintWarning as ClaimTypeLintWarning,
    )
    from cruxible_client.contracts._root import (
        ClaimTypeMigrationPreflight as ClaimTypeMigrationPreflight,
    )
    from cruxible_client.contracts._root import (
        ClaimTypeMigrationResponse as ClaimTypeMigrationResponse,
    )
    from cruxible_client.contracts._root import (
        ClaimTypeMigrationResult as ClaimTypeMigrationResult,
    )
    from cruxible_client.contracts._root import (
        ClaimTypeProposalLint as ClaimTypeProposalLint,
    )
    from cruxible_client.contracts._root import (
        ClaimViewRecord as ClaimViewRecord,
    )
    from cruxible_client.contracts._root import (
        ConsumerStatus as ConsumerStatus,
    )
    from cruxible_client.contracts._root import (
        CoverageResult as CoverageResult,
    )
    from cruxible_client.contracts._root import (
        FileCheckResult as FileCheckResult,
    )
    from cruxible_client.contracts._root import (
        FileContext as FileContext,
    )
    from cruxible_client.contracts._root import (
        FloorConsumerOutcome as FloorConsumerOutcome,
    )
    from cruxible_client.contracts._root import (
        FloorDeliverNowRequest as FloorDeliverNowRequest,
    )
    from cruxible_client.contracts._root import (
        FloorDeliveryRequest as FloorDeliveryRequest,
    )
    from cruxible_client.contracts._root import (
        FloorDeliveryResult as FloorDeliveryResult,
    )
    from cruxible_client.contracts._root import (
        FloorExport as FloorExport,
    )
    from cruxible_client.contracts._root import (
        FloorExportPart as FloorExportPart,
    )
    from cruxible_client.contracts._root import (
        FloorFile as FloorFile,
    )
    from cruxible_client.contracts._root import (
        FloorRefreshResult as FloorRefreshResult,
    )
    from cruxible_client.contracts._root import (
        GitWorkspaceNote as GitWorkspaceNote,
    )
    from cruxible_client.contracts._root import (
        HostCompatibility as HostCompatibility,
    )
    from cruxible_client.contracts._root import (
        HostCompatibilityReason as HostCompatibilityReason,
    )
    from cruxible_client.contracts._root import (
        HostCompatibilityReasonCode as HostCompatibilityReasonCode,
    )
    from cruxible_client.contracts._root import (
        HostInspection as HostInspection,
    )
    from cruxible_client.contracts._root import (
        HostResult as HostResult,
    )
    from cruxible_client.contracts._root import (
        HostStatus as HostStatus,
    )
    from cruxible_client.contracts._root import (
        HostWorkspaceAttachResult as HostWorkspaceAttachResult,
    )
    from cruxible_client.contracts._root import (
        HostWorkspaceRegistration as HostWorkspaceRegistration,
    )
    from cruxible_client.contracts._root import (
        HostWorkspaceRegistrationStatus as HostWorkspaceRegistrationStatus,
    )
    from cruxible_client.contracts._root import (
        InitBaseKit as InitBaseKit,
    )
    from cruxible_client.contracts._root import (
        InitResult as InitResult,
    )
    from cruxible_client.contracts._root import (
        InstanceDecommissionResult as InstanceDecommissionResult,
    )
    from cruxible_client.contracts._root import (
        IsolatedExecutorRegistration as IsolatedExecutorRegistration,
    )
    from cruxible_client.contracts._root import (
        LedgerMirror as LedgerMirror,
    )
    from cruxible_client.contracts._root import (
        LedgerMirrorCleared as LedgerMirrorCleared,
    )
    from cruxible_client.contracts._root import (
        NextRebuildResult as NextRebuildResult,
    )
    from cruxible_client.contracts._root import (
        PolicyInForceList as PolicyInForceList,
    )
    from cruxible_client.contracts._root import (
        ProcedureReadiness as ProcedureReadiness,
    )
    from cruxible_client.contracts._root import (
        ProcedureRunState as ProcedureRunState,
    )
    from cruxible_client.contracts._root import (
        ProjectionAdvisory as ProjectionAdvisory,
    )
    from cruxible_client.contracts._root import (
        ProjectionEvidence as ProjectionEvidence,
    )
    from cruxible_client.contracts._root import (
        ProposalActivationResult as ProposalActivationResult,
    )
    from cruxible_client.contracts._root import (
        ProposalApprovalResult as ProposalApprovalResult,
    )
    from cruxible_client.contracts._root import (
        ProposalInspection as ProposalInspection,
    )
    from cruxible_client.contracts._root import (
        ProposalReadmitResult as ProposalReadmitResult,
    )
    from cruxible_client.contracts._root import (
        ProposalRejectResult as ProposalRejectResult,
    )
    from cruxible_client.contracts._root import (
        ProposalReview as ProposalReview,
    )
    from cruxible_client.contracts._root import (
        ProposalReviewResponse as ProposalReviewResponse,
    )
    from cruxible_client.contracts._root import (
        ProposalSelectorResult as ProposalSelectorResult,
    )
    from cruxible_client.contracts._root import (
        ProposalWithdrawResult as ProposalWithdrawResult,
    )
    from cruxible_client.contracts._root import (
        ProviderLaneStatus as ProviderLaneStatus,
    )
    from cruxible_client.contracts._root import (
        ProviderLaneUnavailableCode as ProviderLaneUnavailableCode,
    )
    from cruxible_client.contracts._root import (
        ReviewedMember as ReviewedMember,
    )
    from cruxible_client.contracts._root import (
        RuntimeCredentialBootstrapResult as RuntimeCredentialBootstrapResult,
    )
    from cruxible_client.contracts._root import (
        RuntimeCredentialListResult as RuntimeCredentialListResult,
    )
    from cruxible_client.contracts._root import (
        RuntimeCredentialMetadata as RuntimeCredentialMetadata,
    )
    from cruxible_client.contracts._root import (
        RuntimeCredentialResult as RuntimeCredentialResult,
    )
    from cruxible_client.contracts._root import (
        SemanticFieldDelta as SemanticFieldDelta,
    )
    from cruxible_client.contracts._root import (
        SemanticFieldValue as SemanticFieldValue,
    )
    from cruxible_client.contracts._root import (
        ServerInfoResult as ServerInfoResult,
    )
    from cruxible_client.contracts._root import (
        ServerRestartResult as ServerRestartResult,
    )
    from cruxible_client.contracts._root import (
        ServerStopResult as ServerStopResult,
    )
    from cruxible_client.contracts._root import (
        SinceCursor as SinceCursor,
    )
    from cruxible_client.contracts._root import (
        SinceRequest as SinceRequest,
    )
    from cruxible_client.contracts._root import (
        SinceResult as SinceResult,
    )
    from cruxible_client.contracts._root import (
        SinceRow as SinceRow,
    )
    from cruxible_client.contracts._root import (
        WhoAmI as WhoAmI,
    )
    from cruxible_client.contracts._root import (
        WorkspaceAttachResult as WorkspaceAttachResult,
    )
    from cruxible_client.contracts._root import (
        WorkspaceDetachResult as WorkspaceDetachResult,
    )
    from cruxible_client.contracts._root import (
        WorkspaceFloorWriteResult as WorkspaceFloorWriteResult,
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
    from cruxible_client.contracts.actions import (
        ActionRunResult as ActionRunResult,
    )
    from cruxible_client.contracts.approval_policy import (
        ApprovalPolicyMode as ApprovalPolicyMode,
    )
    from cruxible_client.contracts.authoring.inputs import (
        AuthoringInput as AuthoringInput,
    )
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
    from cruxible_client.contracts.authoring.models import (
        ResolvedTriggerCaptureContract as ResolvedTriggerCaptureContract,
    )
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
    from cruxible_client.contracts.blast_radius import (
        BLAST_RADIUS_DEFAULT_MAX_DEPTH as BLAST_RADIUS_DEFAULT_MAX_DEPTH,
    )
    from cruxible_client.contracts.blast_radius import (
        BLAST_RADIUS_DEFAULT_MAX_INSPECTED as BLAST_RADIUS_DEFAULT_MAX_INSPECTED,
    )
    from cruxible_client.contracts.blast_radius import (
        BLAST_RADIUS_DEFAULT_MAX_NODES as BLAST_RADIUS_DEFAULT_MAX_NODES,
    )
    from cruxible_client.contracts.blast_radius import (
        BLAST_RADIUS_DEFAULT_MAX_ROOTS as BLAST_RADIUS_DEFAULT_MAX_ROOTS,
    )
    from cruxible_client.contracts.blast_radius import (
        BlastRadius as BlastRadius,
    )
    from cruxible_client.contracts.blast_radius import (
        BlastRadiusDependent as BlastRadiusDependent,
    )
    from cruxible_client.contracts.blast_radius import (
        BlastRadiusEdgeKind as BlastRadiusEdgeKind,
    )
    from cruxible_client.contracts.blast_radius import (
        BlastRadiusRoot as BlastRadiusRoot,
    )
    from cruxible_client.contracts.blast_radius import (
        BlastRadiusTrigger as BlastRadiusTrigger,
    )
    from cruxible_client.contracts.canonical import (
        Sha256Value as Sha256Value,
    )
    from cruxible_client.contracts.capture_contract_inputs import (
        CaptureContractInputRecord as CaptureContractInputRecord,
    )
    from cruxible_client.contracts.capture_reads import (
        BodyRestricted as BodyRestricted,
    )
    from cruxible_client.contracts.change_control import (
        StateCoordinate as StateCoordinate,
    )
    from cruxible_client.contracts.claim_evidence import (
        ClaimsDiagnostic as ClaimsDiagnostic,
    )
    from cruxible_client.contracts.claim_evidence import (
        RunCompleteness as RunCompleteness,
    )
    from cruxible_client.contracts.claim_type_structure import (
        is_observation_only_claim_type as is_observation_only_claim_type,
    )
    from cruxible_client.contracts.claims import (
        ClaimStatementCard as ClaimStatementCard,
    )
    from cruxible_client.contracts.codes import (
        CurrentCode as CurrentCode,
    )
    from cruxible_client.contracts.compact_query import (
        QUERY_ANSWER_MAX_RESULTS as QUERY_ANSWER_MAX_RESULTS,
    )
    from cruxible_client.contracts.compact_query import (
        QUERY_DEFAULT_LIMIT as QUERY_DEFAULT_LIMIT,
    )
    from cruxible_client.contracts.compact_query import (
        QUERY_MAX_LIMIT as QUERY_MAX_LIMIT,
    )
    from cruxible_client.contracts.compact_query import (
        QueryClaimValue as QueryClaimValue,
    )
    from cruxible_client.contracts.compact_query import (
        QueryColumn as QueryColumn,
    )
    from cruxible_client.contracts.compact_query import (
        QueryFilterContains as QueryFilterContains,
    )
    from cruxible_client.contracts.compact_query import (
        QueryFilterEq as QueryFilterEq,
    )
    from cruxible_client.contracts.compact_query import (
        QueryFilterExists as QueryFilterExists,
    )
    from cruxible_client.contracts.compact_query import (
        QueryFilterGt as QueryFilterGt,
    )
    from cruxible_client.contracts.compact_query import (
        QueryFilterGte as QueryFilterGte,
    )
    from cruxible_client.contracts.compact_query import (
        QueryFilterIn as QueryFilterIn,
    )
    from cruxible_client.contracts.compact_query import (
        QueryFilterLt as QueryFilterLt,
    )
    from cruxible_client.contracts.compact_query import (
        QueryFilterLte as QueryFilterLte,
    )
    from cruxible_client.contracts.compact_query import (
        QueryFilterNe as QueryFilterNe,
    )
    from cruxible_client.contracts.compact_query import (
        QueryFollow as QueryFollow,
    )
    from cruxible_client.contracts.compact_query import (
        QueryReceipt as QueryReceipt,
    )
    from cruxible_client.contracts.compact_query import (
        QueryRequest as QueryRequest,
    )
    from cruxible_client.contracts.compact_query import (
        QueryResultRecord as QueryResultRecord,
    )
    from cruxible_client.contracts.compiler_upgrade import (
        CompilerUpgradeNotice as CompilerUpgradeNotice,
    )
    from cruxible_client.contracts.floor import (
        FloorDelta as FloorDelta,
    )
    from cruxible_client.contracts.gate_outcome import (
        GateOutcome as GateOutcome,
    )
    from cruxible_client.contracts.gate_outcome import (
        GateOutcomeCause as GateOutcomeCause,
    )
    from cruxible_client.contracts.gate_outcome import (
        GateOutcomeStatus as GateOutcomeStatus,
    )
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
        LineObligationState as LineObligationState,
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
    from cruxible_client.contracts.line_inbox import (
        INBOX_LIST_MAX_LIMIT as INBOX_LIST_MAX_LIMIT,
    )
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
    from cruxible_client.contracts.line_inbox import (
        InboxAcknowledged as InboxAcknowledged,
    )
    from cruxible_client.contracts.line_inbox import (
        InboxDismissed as InboxDismissed,
    )
    from cruxible_client.contracts.line_inbox import (
        InboxDismissRequest as InboxDismissRequest,
    )
    from cruxible_client.contracts.line_inbox import (
        InboxDisposition as InboxDisposition,
    )
    from cruxible_client.contracts.line_inbox import (
        InboxDispositionResult as InboxDispositionResult,
    )
    from cruxible_client.contracts.line_inbox import (
        InboxItem as InboxItem,
    )
    from cruxible_client.contracts.line_inbox import (
        InboxItemEnvelope as InboxItemEnvelope,
    )
    from cruxible_client.contracts.line_inbox import (
        InboxItemStatus as InboxItemStatus,
    )
    from cruxible_client.contracts.line_inbox import (
        InboxLinked as InboxLinked,
    )
    from cruxible_client.contracts.line_inbox import (
        InboxLinkProposal as InboxLinkProposal,
    )
    from cruxible_client.contracts.line_inbox import (
        InboxLinkRequest as InboxLinkRequest,
    )
    from cruxible_client.contracts.line_inbox import (
        InboxLinkSubject as InboxLinkSubject,
    )
    from cruxible_client.contracts.line_inbox import (
        InboxLinkTarget as InboxLinkTarget,
    )
    from cruxible_client.contracts.line_inbox import (
        InboxList as InboxList,
    )
    from cruxible_client.contracts.line_inbox import (
        InboxListEntry as InboxListEntry,
    )
    from cruxible_client.contracts.line_inbox import (
        InboxRow as InboxRow,
    )
    from cruxible_client.contracts.line_inbox import (
        InboxRows as InboxRows,
    )
    from cruxible_client.contracts.line_inbox import (
        InboxSighting as InboxSighting,
    )
    from cruxible_client.contracts.next_reads import NextFinding as NextFinding
    from cruxible_client.contracts.next_reads import NextHealth as NextHealth
    from cruxible_client.contracts.next_reads import NextItem as NextItem
    from cruxible_client.contracts.next_reads import NextReason as NextReason
    from cruxible_client.contracts.next_reads import NextRefusalCode as NextRefusalCode
    from cruxible_client.contracts.next_reads import NextRepair as NextRepair
    from cruxible_client.contracts.next_reads import NextRepairGate as NextRepairGate
    from cruxible_client.contracts.next_reads import NextRepairOperand as NextRepairOperand
    from cruxible_client.contracts.next_reads import (
        NextRepairOperation as NextRepairOperation,
    )
    from cruxible_client.contracts.next_reads import (
        NextRepairRequirement as NextRepairRequirement,
    )
    from cruxible_client.contracts.next_reads import NextResult as NextResult
    from cruxible_client.contracts.next_reads import NextSeverity as NextSeverity
    from cruxible_client.contracts.next_reads import NextStatus as NextStatus
    from cruxible_client.contracts.next_reads import (
        PriorRefusalCoverage as PriorRefusalCoverage,
    )
    from cruxible_client.contracts.operational_reads import (
        GetRunNode as GetRunNode,
    )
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
    from cruxible_client.contracts.policy_rows import (
        PolicyInForce as PolicyInForce,
    )
    from cruxible_client.contracts.policy_rows import (
        PolicyKind as PolicyKind,
    )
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
    from cruxible_client.contracts.predictions import (
        PredictResult as PredictResult,
    )
    from cruxible_client.contracts.predictions import (
        ResolutionContractInput as ResolutionContractInput,
    )
    from cruxible_client.contracts.predictions import (
        SettleRequest as SettleRequest,
    )
    from cruxible_client.contracts.predictions import (
        SettleResult as SettleResult,
    )
    from cruxible_client.contracts.predictions import (
        TerminalSettlementEvidence as TerminalSettlementEvidence,
    )
    from cruxible_client.contracts.primitives import (
        canonical_json as canonical_json,
    )
    from cruxible_client.contracts.principals import (
        AuthoringRefusal as AuthoringRefusal,
    )
    from cruxible_client.contracts.procedure_replay import (
        ProcedureRunReplayFileCapture as ProcedureRunReplayFileCapture,
    )
    from cruxible_client.contracts.procedure_replay import (
        ProcedureRunReplayInputs as ProcedureRunReplayInputs,
    )
    from cruxible_client.contracts.procedure_replay import (
        ProcedureRunReplayInputValue as ProcedureRunReplayInputValue,
    )
    from cruxible_client.contracts.procedure_replay import (
        ProcedureRunReplayRefusal as ProcedureRunReplayRefusal,
    )
    from cruxible_client.contracts.procedure_replay import (
        ProcedureRunReplayRequest as ProcedureRunReplayRequest,
    )
    from cruxible_client.contracts.procedure_replay import (
        ProcedureRunReplayResult as ProcedureRunReplayResult,
    )
    from cruxible_client.contracts.procedures.artifacts import (
        ProcedureNodeSupport as ProcedureNodeSupport,
    )
    from cruxible_client.contracts.procedures.artifacts import (
        ProcedureRunnable as ProcedureRunnable,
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
        RunCounts as RunCounts,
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
        ProcedureChildInvocation as ProcedureChildInvocation,
    )
    from cruxible_client.contracts.procedures.results import (
        ProcedureRunAttribution as ProcedureRunAttribution,
    )
    from cruxible_client.contracts.procedures.results import (
        ProcedureRunAttributionWithheld as ProcedureRunAttributionWithheld,
    )
    from cruxible_client.contracts.procedures.results import (
        ProcedureRunReceipt as ProcedureRunReceipt,
    )
    from cruxible_client.contracts.procedures.results import (
        ProcedureRunReceiptWithheld as ProcedureRunReceiptWithheld,
    )
    from cruxible_client.contracts.procedures.results import (
        ProcedureSourceObservation as ProcedureSourceObservation,
    )
    from cruxible_client.contracts.procedures.results import (
        ProcedureTerminal as ProcedureTerminal,
    )
    from cruxible_client.contracts.procedures.results import (
        ProcedureTerminalEgress as ProcedureTerminalEgress,
    )
    from cruxible_client.contracts.procedures.windows import (
        LineTriggerBinding as LineTriggerBinding,
    )
    from cruxible_client.contracts.procedures.windows import (
        TriggerEventReference as TriggerEventReference,
    )
    from cruxible_client.contracts.projection import (
        AcceptedCoordinate as AcceptedCoordinate,
    )
    from cruxible_client.contracts.projection import (
        WorkspaceFloorStatus as WorkspaceFloorStatus,
    )
    from cruxible_client.contracts.proposal_list import ProposalList as ProposalList
    from cruxible_client.contracts.proposal_list import (
        ProposalListEntry as ProposalListEntry,
    )
    from cruxible_client.contracts.proposal_models import (
        OriginatingLine as OriginatingLine,
    )
    from cruxible_client.contracts.proposal_models import (
        ProposalItemReason as ProposalItemReason,
    )
    from cruxible_client.contracts.proposal_summary import (
        ProposalReviewSummary as ProposalReviewSummary,
    )
    from cruxible_client.contracts.proposal_summary import (
        ReviewedProviderCodeDiff as ReviewedProviderCodeDiff,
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
    from cruxible_client.contracts.provider_installation import (
        ProviderMoveResult as ProviderMoveResult,
    )
    from cruxible_client.contracts.provider_installation import (
        ProviderOperationReadiness as ProviderOperationReadiness,
    )
    from cruxible_client.contracts.provider_installation import (
        ProviderPackageSummary as ProviderPackageSummary,
    )
    from cruxible_client.contracts.provider_installation import (
        ProviderRepinV1 as ProviderRepinV1,
    )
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
    from cruxible_client.contracts.public_names import (
        NamePair as NamePair,
    )
    from cruxible_client.contracts.public_names import (
        PublicNameMap as PublicNameMap,
    )
    from cruxible_client.contracts.read_values import (
        ClaimLine as ClaimLine,
    )
    from cruxible_client.contracts.read_values import (
        TruncatedText as TruncatedText,
    )
    from cruxible_client.contracts.read_values import (
        WholeValueRead as WholeValueRead,
    )
    from cruxible_client.contracts.recompilation import (
        ProposalRecompiled as ProposalRecompiled,
    )
    from cruxible_client.contracts.refusal_receipts import (
        PriorRefusalReceipt as PriorRefusalReceipt,
    )
    from cruxible_client.contracts.repin import (
        MAX_REPIN_CHANGES as MAX_REPIN_CHANGES,
    )
    from cruxible_client.contracts.repin import (
        RepinBlockedClaim as RepinBlockedClaim,
    )
    from cruxible_client.contracts.repin import (
        RepinBlockedReason as RepinBlockedReason,
    )
    from cruxible_client.contracts.repin import (
        RepinClaimOutcome as RepinClaimOutcome,
    )
    from cruxible_client.contracts.repin import (
        RepinEdgeClassification as RepinEdgeClassification,
    )
    from cruxible_client.contracts.repin import (
        RepinEdgeReport as RepinEdgeReport,
    )
    from cruxible_client.contracts.repin import (
        RepinOutcome as RepinOutcome,
    )
    from cruxible_client.contracts.repin import (
        RepinRequest as RepinRequest,
    )
    from cruxible_client.contracts.repin import (
        RepinSummary as RepinSummary,
    )
    from cruxible_client.contracts.resolution_contracts import (
        ClaimVersionReference as ClaimVersionReference,
    )
    from cruxible_client.contracts.resolution_contracts import (
        InvestigationBinding as InvestigationBinding,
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
    from cruxible_client.contracts.sql_read import (
        SQL_DEFAULT_LIMIT as SQL_DEFAULT_LIMIT,
    )
    from cruxible_client.contracts.sql_read import (
        SQL_DEFAULT_TIMEOUT_MS as SQL_DEFAULT_TIMEOUT_MS,
    )
    from cruxible_client.contracts.sql_read import (
        SQL_MAX_LIMIT as SQL_MAX_LIMIT,
    )
    from cruxible_client.contracts.sql_read import (
        SQL_MAX_PARAMS as SQL_MAX_PARAMS,
    )
    from cruxible_client.contracts.sql_read import (
        SQL_MAX_QUERY_CHARS as SQL_MAX_QUERY_CHARS,
    )
    from cruxible_client.contracts.sql_read import (
        SQL_MAX_RESPONSE_BYTES as SQL_MAX_RESPONSE_BYTES,
    )
    from cruxible_client.contracts.sql_read import (
        SQL_MAX_TIMEOUT_MS as SQL_MAX_TIMEOUT_MS,
    )
    from cruxible_client.contracts.sql_read import (
        SqlParam as SqlParam,
    )
    from cruxible_client.contracts.sql_read import (
        SqlReadRequest as SqlReadRequest,
    )
    from cruxible_client.contracts.sql_read import (
        SqlReadResponse as SqlReadResponse,
    )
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
        NOT_ATTACHED_ADVERTISEMENT as NOT_ATTACHED_ADVERTISEMENT,
    )
    from cruxible_client.contracts.workspace_advertisement import (
        WorkspaceAdvertisement as WorkspaceAdvertisement,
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

_EXPORTS: dict[str, tuple[str, str]] = {
    "BLAST_RADIUS_DEFAULT_MAX_DEPTH": (
        "cruxible_client.contracts.blast_radius",
        "BLAST_RADIUS_DEFAULT_MAX_DEPTH",
    ),
    "BLAST_RADIUS_DEFAULT_MAX_INSPECTED": (
        "cruxible_client.contracts.blast_radius",
        "BLAST_RADIUS_DEFAULT_MAX_INSPECTED",
    ),
    "BLAST_RADIUS_DEFAULT_MAX_NODES": (
        "cruxible_client.contracts.blast_radius",
        "BLAST_RADIUS_DEFAULT_MAX_NODES",
    ),
    "BLAST_RADIUS_DEFAULT_MAX_ROOTS": (
        "cruxible_client.contracts.blast_radius",
        "BLAST_RADIUS_DEFAULT_MAX_ROOTS",
    ),
    "BlastRadius": ("cruxible_client.contracts.blast_radius", "BlastRadius"),
    "BlastRadiusDependent": (
        "cruxible_client.contracts.blast_radius",
        "BlastRadiusDependent",
    ),
    "BlastRadiusEdgeKind": (
        "cruxible_client.contracts.blast_radius",
        "BlastRadiusEdgeKind",
    ),
    "BlastRadiusRoot": ("cruxible_client.contracts.blast_radius", "BlastRadiusRoot"),
    "BlastRadiusTrigger": ("cruxible_client.contracts.blast_radius", "BlastRadiusTrigger"),
    "AcceptedCoordinate": ("cruxible_client.contracts.projection", "AcceptedCoordinate"),
    "ActionRunOutcome": ("cruxible_client.contracts.actions", "ActionRunOutcome"),
    "ActionRunOutcomeStatus": ("cruxible_client.contracts.actions", "ActionRunOutcomeStatus"),
    "ActionRunRequest": ("cruxible_client.contracts.actions", "ActionRunRequest"),
    "ActionRunResult": ("cruxible_client.contracts.actions", "ActionRunResult"),
    "ActivationReceipt": ("cruxible_client.contracts._root", "ActivationReceipt"),
    "ApprovalChallenge": ("cruxible_client.contracts._root", "ApprovalChallenge"),
    "ApprovalNotActivated": ("cruxible_client.contracts._root", "ApprovalNotActivated"),
    "ApprovalPolicyMode": ("cruxible_client.contracts.approval_policy", "ApprovalPolicyMode"),
    "ApprovalReceipt": ("cruxible_client.contracts._root", "ApprovalReceipt"),
    "AuditCoverage": ("cruxible_client.contracts._root", "AuditCoverage"),
    "AuditCoveredClaim": ("cruxible_client.contracts._root", "AuditCoveredClaim"),
    "AuditCursor": ("cruxible_client.contracts._root", "AuditCursor"),
    "AuditEvidenceRef": ("cruxible_client.contracts._root", "AuditEvidenceRef"),
    "AuditFactors": ("cruxible_client.contracts._root", "AuditFactors"),
    "AuditResult": ("cruxible_client.contracts._root", "AuditResult"),
    "AuditRow": ("cruxible_client.contracts._root", "AuditRow"),
    "AuditScope": ("cruxible_client.contracts._root", "AuditScope"),
    "AuthoringExampleName": ("cruxible_client.contracts._root", "AuthoringExampleName"),
    "AuthoringExampleResult": ("cruxible_client.contracts._root", "AuthoringExampleResult"),
    "AuthoringInput": ("cruxible_client.contracts.authoring.inputs", "AuthoringInput"),
    "AuthoringIntentListRecord": ("cruxible_client.contracts._root", "AuthoringIntentListRecord"),
    "AuthoringIntentViewRecord": ("cruxible_client.contracts._root", "AuthoringIntentViewRecord"),
    "AuthoringLanded": ("cruxible_client.contracts.authoring_landing", "AuthoringLanded"),
    "AuthoringLanding": ("cruxible_client.contracts.authoring_landing", "AuthoringLanding"),
    "AuthoringPreflightResult": ("cruxible_client.contracts._root", "AuthoringPreflightResult"),
    "AuthoringProposed": ("cruxible_client.contracts.authoring_landing", "AuthoringProposed"),
    "AuthoringRefusal": ("cruxible_client.contracts.principals", "AuthoringRefusal"),
    "AuthoringRefused": ("cruxible_client.contracts.authoring_landing", "AuthoringRefused"),
    "AuthoringSubmitResultRecord": (
        "cruxible_client.contracts._root",
        "AuthoringSubmitResultRecord",
    ),
    "BlockDeclareResult": ("cruxible_client.contracts._root", "BlockDeclareResult"),
    "BlockDepublishResult": ("cruxible_client.contracts._root", "BlockDepublishResult"),
    "BlockObserveResult": ("cruxible_client.contracts._root", "BlockObserveResult"),
    "BlockSyncItem": ("cruxible_client.contracts.authoring.models", "BlockSyncItem"),
    "BlockSyncReadRequest": ("cruxible_client.contracts.authoring.models", "BlockSyncReadRequest"),
    "BlockSyncReadResult": ("cruxible_client.contracts.authoring.models", "BlockSyncReadResult"),
    "BlockSyncResult": ("cruxible_client.contracts.authoring.models", "BlockSyncResult"),
    "BlockSyncSuccessorCandidate": (
        "cruxible_client.contracts.authoring.models",
        "BlockSyncSuccessorCandidate",
    ),
    "BodyRestricted": ("cruxible_client.contracts.capture_reads", "BodyRestricted"),
    "CadenceSchedule": ("cruxible_client.contracts.triggers", "CadenceSchedule"),
    "CandidateStatusRecord": ("cruxible_client.contracts._root", "CandidateStatusRecord"),
    "CaptureAdmissionAccount": ("cruxible_client.contracts._root", "CaptureAdmissionAccount"),
    "CaptureContractInputRecord": (
        "cruxible_client.contracts.capture_contract_inputs",
        "CaptureContractInputRecord",
    ),
    "CaptureEvidenceAdmission": ("cruxible_client.contracts._root", "CaptureEvidenceAdmission"),
    "CaptureLandingSchedule": ("cruxible_client.contracts.triggers", "CaptureLandingSchedule"),
    "CasObjectResult": ("cruxible_client.contracts._root", "CasObjectResult"),
    "ClaimLine": ("cruxible_client.contracts.read_values", "ClaimLine"),
    "ClaimStatementCard": ("cruxible_client.contracts.claims", "ClaimStatementCard"),
    "ClaimTypeInputProposalResult": (
        "cruxible_client.contracts._root",
        "ClaimTypeInputProposalResult",
    ),
    "ClaimTypeLintCode": ("cruxible_client.contracts._root", "ClaimTypeLintCode"),
    "ClaimTypeLintWarning": ("cruxible_client.contracts._root", "ClaimTypeLintWarning"),
    "ClaimTypeMigrationPreflight": (
        "cruxible_client.contracts._root",
        "ClaimTypeMigrationPreflight",
    ),
    "ClaimTypeMigrationResponse": ("cruxible_client.contracts._root", "ClaimTypeMigrationResponse"),
    "ClaimTypeMigrationResult": ("cruxible_client.contracts._root", "ClaimTypeMigrationResult"),
    "ClaimTypeProposalLint": ("cruxible_client.contracts._root", "ClaimTypeProposalLint"),
    "ClaimVersionReference": (
        "cruxible_client.contracts.resolution_contracts",
        "ClaimVersionReference",
    ),
    "ClaimViewRecord": ("cruxible_client.contracts._root", "ClaimViewRecord"),
    "ClaimsDiagnostic": ("cruxible_client.contracts.claim_evidence", "ClaimsDiagnostic"),
    "CompilerUpgradeNotice": (
        "cruxible_client.contracts.compiler_upgrade",
        "CompilerUpgradeNotice",
    ),
    "ConsumerStatus": ("cruxible_client.contracts._root", "ConsumerStatus"),
    "CoverageResult": ("cruxible_client.contracts._root", "CoverageResult"),
    "CronSchedule": ("cruxible_client.contracts.triggers", "CronSchedule"),
    "CurrentCode": ("cruxible_client.contracts.codes", "CurrentCode"),
    "DiagnosticFrontier": ("cruxible_client.contracts.authoring.models", "DiagnosticFrontier"),
    "ExecutedWorkspaceFileSourceRequestV2": (
        "cruxible_client.contracts.workspace_file",
        "ExecutedWorkspaceFileSourceRequestV2",
    ),
    "FileCheckResult": ("cruxible_client.contracts._root", "FileCheckResult"),
    "FileContext": ("cruxible_client.contracts._root", "FileContext"),
    "FloorConsumerOutcome": ("cruxible_client.contracts._root", "FloorConsumerOutcome"),
    "FloorDeliverNowRequest": ("cruxible_client.contracts._root", "FloorDeliverNowRequest"),
    "FloorDeliveryRequest": ("cruxible_client.contracts._root", "FloorDeliveryRequest"),
    "FloorDeliveryResult": ("cruxible_client.contracts._root", "FloorDeliveryResult"),
    "FloorDelta": ("cruxible_client.contracts.floor", "FloorDelta"),
    "FloorExport": ("cruxible_client.contracts._root", "FloorExport"),
    "FloorExportPart": ("cruxible_client.contracts._root", "FloorExportPart"),
    "FloorFile": ("cruxible_client.contracts._root", "FloorFile"),
    "FloorRefreshResult": ("cruxible_client.contracts._root", "FloorRefreshResult"),
    "GateOutcome": ("cruxible_client.contracts.gate_outcome", "GateOutcome"),
    "GateOutcomeCause": ("cruxible_client.contracts.gate_outcome", "GateOutcomeCause"),
    "GateOutcomeStatus": ("cruxible_client.contracts.gate_outcome", "GateOutcomeStatus"),
    "GetRunNode": ("cruxible_client.contracts.operational_reads", "GetRunNode"),
    "GitWorkspaceNote": ("cruxible_client.contracts._root", "GitWorkspaceNote"),
    "Head": ("cruxible_client.contracts.projection", "Head"),
    "HostCompatibility": ("cruxible_client.contracts._root", "HostCompatibility"),
    "HostCompatibilityReason": ("cruxible_client.contracts._root", "HostCompatibilityReason"),
    "HostCompatibilityReasonCode": (
        "cruxible_client.contracts._root",
        "HostCompatibilityReasonCode",
    ),
    "HostInspection": ("cruxible_client.contracts._root", "HostInspection"),
    "HostResult": ("cruxible_client.contracts._root", "HostResult"),
    "HostStatus": ("cruxible_client.contracts._root", "HostStatus"),
    "HostWorkspaceAttachResult": ("cruxible_client.contracts._root", "HostWorkspaceAttachResult"),
    "HostWorkspaceRegistration": ("cruxible_client.contracts._root", "HostWorkspaceRegistration"),
    "HostWorkspaceRegistrationStatus": (
        "cruxible_client.contracts._root",
        "HostWorkspaceRegistrationStatus",
    ),
    "INBOX_ITEM_MAX_BYTES": ("cruxible_client.contracts.line_inbox", "INBOX_ITEM_MAX_BYTES"),
    "INBOX_LIST_DEFAULT_LIMIT": (
        "cruxible_client.contracts._read_limits",
        "INBOX_LIST_DEFAULT_LIMIT",
    ),
    "INBOX_LIST_MAX_LIMIT": ("cruxible_client.contracts._read_limits", "INBOX_LIST_MAX_LIMIT"),
    "INBOX_RECENT_DISPOSITIONS": (
        "cruxible_client.contracts.line_inbox",
        "INBOX_RECENT_DISPOSITIONS",
    ),
    "INBOX_RECENT_SIGHTINGS": ("cruxible_client.contracts.line_inbox", "INBOX_RECENT_SIGHTINGS"),
    "INBOX_RUN_ITEM_CAP_DEFAULT": (
        "cruxible_client.contracts.line_inbox",
        "INBOX_RUN_ITEM_CAP_DEFAULT",
    ),
    "INBOX_RUN_ITEM_CAP_MAX": ("cruxible_client.contracts.line_inbox", "INBOX_RUN_ITEM_CAP_MAX"),
    "INBOX_RUN_MAX_BYTES": ("cruxible_client.contracts.line_inbox", "INBOX_RUN_MAX_BYTES"),
    "InboxAcknowledged": ("cruxible_client.contracts.line_inbox", "InboxAcknowledged"),
    "InboxDismissRequest": ("cruxible_client.contracts.line_inbox", "InboxDismissRequest"),
    "InboxDismissed": ("cruxible_client.contracts.line_inbox", "InboxDismissed"),
    "InboxDisposition": ("cruxible_client.contracts.line_inbox", "InboxDisposition"),
    "InboxDispositionResult": ("cruxible_client.contracts.line_inbox", "InboxDispositionResult"),
    "InboxItem": ("cruxible_client.contracts.line_inbox", "InboxItem"),
    "InboxItemEnvelope": ("cruxible_client.contracts.line_inbox", "InboxItemEnvelope"),
    "InboxItemStatus": ("cruxible_client.contracts.line_inbox", "InboxItemStatus"),
    "InboxLinkProposal": ("cruxible_client.contracts.line_inbox", "InboxLinkProposal"),
    "InboxLinkRequest": ("cruxible_client.contracts.line_inbox", "InboxLinkRequest"),
    "InboxLinkSubject": ("cruxible_client.contracts.line_inbox", "InboxLinkSubject"),
    "InboxLinkTarget": ("cruxible_client.contracts.line_inbox", "InboxLinkTarget"),
    "InboxLinked": ("cruxible_client.contracts.line_inbox", "InboxLinked"),
    "InboxList": ("cruxible_client.contracts.line_inbox", "InboxList"),
    "InboxListEntry": ("cruxible_client.contracts.line_inbox", "InboxListEntry"),
    "InboxRow": ("cruxible_client.contracts.line_inbox", "InboxRow"),
    "InboxRows": ("cruxible_client.contracts.line_inbox", "InboxRows"),
    "InboxSighting": ("cruxible_client.contracts.line_inbox", "InboxSighting"),
    "InitBaseKit": ("cruxible_client.contracts._root", "InitBaseKit"),
    "InitResult": ("cruxible_client.contracts._root", "InitResult"),
    "InstalledProvider": ("cruxible_client.contracts.provider_installation", "InstalledProvider"),
    "InstanceDecommissionResult": ("cruxible_client.contracts._root", "InstanceDecommissionResult"),
    "InvestigationBinding": (
        "cruxible_client.contracts.resolution_contracts",
        "InvestigationBinding",
    ),
    "IsolatedExecutorRegistration": (
        "cruxible_client.contracts._root",
        "IsolatedExecutorRegistration",
    ),
    "LedgerMirror": ("cruxible_client.contracts._root", "LedgerMirror"),
    "LedgerMirrorCleared": ("cruxible_client.contracts._root", "LedgerMirrorCleared"),
    "LineDispatchItem": ("cruxible_client.contracts.line_dispatch", "LineDispatchItem"),
    "LineDispatchRequest": ("cruxible_client.contracts.line_dispatch", "LineDispatchRequest"),
    "LineDispatchResult": ("cruxible_client.contracts.line_dispatch", "LineDispatchResult"),
    "LineEnablement": ("cruxible_client.contracts.line_dispatch", "LineEnablement"),
    "LineEnablementOutcome": ("cruxible_client.contracts.line_dispatch", "LineEnablementOutcome"),
    "LineEnablementPrincipal": (
        "cruxible_client.contracts.line_dispatch",
        "LineEnablementPrincipal",
    ),
    "LineEnablementStopReason": (
        "cruxible_client.contracts.line_dispatch",
        "LineEnablementStopReason",
    ),
    "LineEvaluateRequest": ("cruxible_client.contracts.line_dispatch", "LineEvaluateRequest"),
    "LineEvaluateResult": ("cruxible_client.contracts.line_dispatch", "LineEvaluateResult"),
    "LineObligationState": ("cruxible_client.contracts.line_dispatch", "LineObligationState"),
    "LineTriggerBinding": ("cruxible_client.contracts.procedures.windows", "LineTriggerBinding"),
    "LineTriggerOccurrence": ("cruxible_client.contracts.line_dispatch", "LineTriggerOccurrence"),
    "LineTriggerVersion": ("cruxible_client.contracts.line_dispatch", "LineTriggerVersion"),
    "NOT_ATTACHED_ADVERTISEMENT": (
        "cruxible_client.contracts.workspace_advertisement",
        "NOT_ATTACHED_ADVERTISEMENT",
    ),
    "NamePair": ("cruxible_client.contracts.public_names", "NamePair"),
    "NextFinding": ("cruxible_client.contracts.next_reads", "NextFinding"),
    "NextHealth": ("cruxible_client.contracts.next_reads", "NextHealth"),
    "NextItem": ("cruxible_client.contracts.next_reads", "NextItem"),
    "NextReason": ("cruxible_client.contracts.next_reads", "NextReason"),
    "NextRebuildResult": ("cruxible_client.contracts._root", "NextRebuildResult"),
    "NextRefusalCode": ("cruxible_client.contracts.next_reads", "NextRefusalCode"),
    "NextRepair": ("cruxible_client.contracts.next_reads", "NextRepair"),
    "NextRepairGate": ("cruxible_client.contracts.next_reads", "NextRepairGate"),
    "NextRepairOperand": ("cruxible_client.contracts.next_reads", "NextRepairOperand"),
    "NextRepairOperation": ("cruxible_client.contracts.next_reads", "NextRepairOperation"),
    "NextRepairRequirement": ("cruxible_client.contracts.next_reads", "NextRepairRequirement"),
    "NextResult": ("cruxible_client.contracts.next_reads", "NextResult"),
    "NextSeverity": ("cruxible_client.contracts.next_reads", "NextSeverity"),
    "NextStatus": ("cruxible_client.contracts.next_reads", "NextStatus"),
    "ORIENT_DEFAULT_LIMIT": ("cruxible_client.contracts._read_limits", "ORIENT_DEFAULT_LIMIT"),
    "ORIENT_MAX_LIMIT": ("cruxible_client.contracts._read_limits", "ORIENT_MAX_LIMIT"),
    "ObservationSettlementEvidence": (
        "cruxible_client.contracts.predictions",
        "ObservationSettlementEvidence",
    ),
    "OrientFloor": ("cruxible_client.contracts.orient", "OrientFloor"),
    "OrientResult": ("cruxible_client.contracts.orient", "OrientResult"),
    "OrientSection": ("cruxible_client.contracts._read_limits", "OrientSection"),
    "OrientSurface": ("cruxible_client.contracts.orient", "OrientSurface"),
    "OrientVocabularyFile": ("cruxible_client.contracts.orient", "OrientVocabularyFile"),
    "OrientWorkspaceFiles": ("cruxible_client.contracts.orient", "OrientWorkspaceFiles"),
    "OriginatingLine": ("cruxible_client.contracts.proposal_models", "OriginatingLine"),
    "PolicyInForce": ("cruxible_client.contracts.policy_rows", "PolicyInForce"),
    "PolicyInForceList": ("cruxible_client.contracts._root", "PolicyInForceList"),
    "PolicyKind": ("cruxible_client.contracts.policy_rows", "PolicyKind"),
    "PredictRequest": ("cruxible_client.contracts.predictions", "PredictRequest"),
    "PredictResult": ("cruxible_client.contracts.predictions", "PredictResult"),
    "PredictionEqualityRule": ("cruxible_client.contracts.predictions", "PredictionEqualityRule"),
    "PredictionObservationSelector": (
        "cruxible_client.contracts.predictions",
        "PredictionObservationSelector",
    ),
    "PredictionPresenceRule": ("cruxible_client.contracts.predictions", "PredictionPresenceRule"),
    "PredictionThresholdRule": ("cruxible_client.contracts.predictions", "PredictionThresholdRule"),
    "PreflightCertificate": ("cruxible_client.contracts.authoring.models", "PreflightCertificate"),
    "PriorRefusalCoverage": ("cruxible_client.contracts.next_reads", "PriorRefusalCoverage"),
    "PriorRefusalReceipt": ("cruxible_client.contracts.refusal_receipts", "PriorRefusalReceipt"),
    "ProcedureChildInvocation": (
        "cruxible_client.contracts.procedures.results",
        "ProcedureChildInvocation",
    ),
    "ProcedureMeasureRequest": (
        "cruxible_client.contracts.procedures.readings",
        "ProcedureMeasureRequest",
    ),
    "ProcedureMeasureResult": (
        "cruxible_client.contracts.procedures.readings",
        "ProcedureMeasureResult",
    ),
    "ProcedureMeasurementContractStatus": (
        "cruxible_client.contracts.procedures.readings",
        "ProcedureMeasurementContractStatus",
    ),
    "ProcedureMeasurementEligibility": (
        "cruxible_client.contracts.procedures.readings",
        "ProcedureMeasurementEligibility",
    ),
    "ProcedureMeasurementRefusalCode": (
        "cruxible_client.contracts.procedures.readings",
        "ProcedureMeasurementRefusalCode",
    ),
    "ProcedureMeasurementResolutionSummary": (
        "cruxible_client.contracts.procedures.readings",
        "ProcedureMeasurementResolutionSummary",
    ),
    "ProcedureMeasurementReview": (
        "cruxible_client.contracts.procedures.dispositions",
        "ProcedureMeasurementReview",
    ),
    "ProcedureMeasurementRow": (
        "cruxible_client.contracts.procedures.readings",
        "ProcedureMeasurementRow",
    ),
    "ProcedureNodeSupport": (
        "cruxible_client.contracts.procedures.artifacts",
        "ProcedureNodeSupport",
    ),
    "ProcedureReadiness": ("cruxible_client.contracts._root", "ProcedureReadiness"),
    "ProcedureReadingSummary": (
        "cruxible_client.contracts.procedures.readings",
        "ProcedureReadingSummary",
    ),
    "ProcedureReadingsRequest": (
        "cruxible_client.contracts.procedures.readings",
        "ProcedureReadingsRequest",
    ),
    "ProcedureReadingsResult": (
        "cruxible_client.contracts.procedures.readings",
        "ProcedureReadingsResult",
    ),
    "ProcedureResolutionDispositionRequest": (
        "cruxible_client.contracts.procedures.dispositions",
        "ProcedureResolutionDispositionRequest",
    ),
    "ProcedureResolutionDispositionResult": (
        "cruxible_client.contracts.procedures.dispositions",
        "ProcedureResolutionDispositionResult",
    ),
    "ProcedureRunAttribution": (
        "cruxible_client.contracts.procedures.results",
        "ProcedureRunAttribution",
    ),
    "ProcedureRunAttributionWithheld": (
        "cruxible_client.contracts.procedures.results",
        "ProcedureRunAttributionWithheld",
    ),
    "ProcedureRunReceipt": ("cruxible_client.contracts.procedures.results", "ProcedureRunReceipt"),
    "ProcedureRunReceiptWithheld": (
        "cruxible_client.contracts.procedures.results",
        "ProcedureRunReceiptWithheld",
    ),
    "ProcedureRunReplayFileCapture": (
        "cruxible_client.contracts.procedure_replay",
        "ProcedureRunReplayFileCapture",
    ),
    "ProcedureRunReplayInputValue": (
        "cruxible_client.contracts.procedure_replay",
        "ProcedureRunReplayInputValue",
    ),
    "ProcedureRunReplayInputs": (
        "cruxible_client.contracts.procedure_replay",
        "ProcedureRunReplayInputs",
    ),
    "ProcedureRunReplayRefusal": (
        "cruxible_client.contracts.procedure_replay",
        "ProcedureRunReplayRefusal",
    ),
    "ProcedureRunReplayRequest": (
        "cruxible_client.contracts.procedure_replay",
        "ProcedureRunReplayRequest",
    ),
    "ProcedureRunReplayResult": (
        "cruxible_client.contracts.procedure_replay",
        "ProcedureRunReplayResult",
    ),
    "ProcedureRunState": ("cruxible_client.contracts._root", "ProcedureRunState"),
    "ProcedureRunnable": ("cruxible_client.contracts.procedures.artifacts", "ProcedureRunnable"),
    "ProcedureSourceObservation": (
        "cruxible_client.contracts.procedures.results",
        "ProcedureSourceObservation",
    ),
    "ProcedureTerminal": ("cruxible_client.contracts.procedures.results", "ProcedureTerminal"),
    "ProcedureTerminalEgress": (
        "cruxible_client.contracts.procedures.results",
        "ProcedureTerminalEgress",
    ),
    "ProjectionAdvisory": ("cruxible_client.contracts._root", "ProjectionAdvisory"),
    "ProjectionCheckRequest": (
        "cruxible_client.contracts.authoring.models",
        "ProjectionCheckRequest",
    ),
    "ProjectionCheckResult": (
        "cruxible_client.contracts.authoring.models",
        "ProjectionCheckResult",
    ),
    "ProjectionEvidence": ("cruxible_client.contracts._root", "ProjectionEvidence"),
    "ProposalActivationResult": ("cruxible_client.contracts._root", "ProposalActivationResult"),
    "ProposalApprovalResult": ("cruxible_client.contracts._root", "ProposalApprovalResult"),
    "ProposalInspection": ("cruxible_client.contracts._root", "ProposalInspection"),
    "ProposalItemReason": ("cruxible_client.contracts.proposal_models", "ProposalItemReason"),
    "ProposalList": ("cruxible_client.contracts.proposal_list", "ProposalList"),
    "ProposalListEntry": ("cruxible_client.contracts.proposal_list", "ProposalListEntry"),
    "ProposalReadmitResult": ("cruxible_client.contracts._root", "ProposalReadmitResult"),
    "ProposalRecompiled": ("cruxible_client.contracts.recompilation", "ProposalRecompiled"),
    "ProposalRejectResult": ("cruxible_client.contracts._root", "ProposalRejectResult"),
    "ProposalReview": ("cruxible_client.contracts._root", "ProposalReview"),
    "ProposalReviewResponse": ("cruxible_client.contracts._root", "ProposalReviewResponse"),
    "ProposalReviewSummary": (
        "cruxible_client.contracts.proposal_summary",
        "ProposalReviewSummary",
    ),
    "ProposalSelectorResult": ("cruxible_client.contracts._root", "ProposalSelectorResult"),
    "ProposalWithdrawResult": ("cruxible_client.contracts._root", "ProposalWithdrawResult"),
    "ProviderBuildResolutionV1": (
        "cruxible_client.contracts.provider_installation",
        "ProviderBuildResolutionV1",
    ),
    "ProviderBuildSummaryV1": (
        "cruxible_client.contracts.provider_installation",
        "ProviderBuildSummaryV1",
    ),
    "ProviderCatalog": ("cruxible_client.contracts.provider_installation", "ProviderCatalog"),
    "ProviderInstallRequest": (
        "cruxible_client.contracts.provider_installation",
        "ProviderInstallRequest",
    ),
    "ProviderInstallResult": (
        "cruxible_client.contracts.provider_installation",
        "ProviderInstallResult",
    ),
    "ProviderLaneStatus": ("cruxible_client.contracts._root", "ProviderLaneStatus"),
    "ProviderLaneUnavailableCode": (
        "cruxible_client.contracts._root",
        "ProviderLaneUnavailableCode",
    ),
    "ProviderMoveRequest": (
        "cruxible_client.contracts.provider_installation",
        "ProviderMoveRequest",
    ),
    "ProviderMoveResult": ("cruxible_client.contracts.provider_installation", "ProviderMoveResult"),
    "ProviderOperationReadiness": (
        "cruxible_client.contracts.provider_installation",
        "ProviderOperationReadiness",
    ),
    "ProviderPackageSummary": (
        "cruxible_client.contracts.provider_installation",
        "ProviderPackageSummary",
    ),
    "ProviderRepinV1": ("cruxible_client.contracts.provider_installation", "ProviderRepinV1"),
    "ProviderRetireRequest": (
        "cruxible_client.contracts.provider_installation",
        "ProviderRetireRequest",
    ),
    "ProviderRetireResult": (
        "cruxible_client.contracts.provider_installation",
        "ProviderRetireResult",
    ),
    "ProviderWheelObject": (
        "cruxible_client.contracts.provider_installation",
        "ProviderWheelObject",
    ),
    "PublicNameMap": ("cruxible_client.contracts.public_names", "PublicNameMap"),
    "QUERY_ANSWER_MAX_RESULTS": (
        "cruxible_client.contracts._read_limits",
        "QUERY_ANSWER_MAX_RESULTS",
    ),
    "QUERY_DEFAULT_LIMIT": ("cruxible_client.contracts._read_limits", "QUERY_DEFAULT_LIMIT"),
    "QUERY_MAX_LIMIT": ("cruxible_client.contracts._read_limits", "QUERY_MAX_LIMIT"),
    "QueryClaimValue": ("cruxible_client.contracts.compact_query", "QueryClaimValue"),
    "QueryColumn": ("cruxible_client.contracts.compact_query", "QueryColumn"),
    "QueryFilterContains": ("cruxible_client.contracts.compact_query", "QueryFilterContains"),
    "QueryFilterEq": ("cruxible_client.contracts.compact_query", "QueryFilterEq"),
    "QueryFilterExists": ("cruxible_client.contracts.compact_query", "QueryFilterExists"),
    "QueryFilterGt": ("cruxible_client.contracts.compact_query", "QueryFilterGt"),
    "QueryFilterGte": ("cruxible_client.contracts.compact_query", "QueryFilterGte"),
    "QueryFilterIn": ("cruxible_client.contracts.compact_query", "QueryFilterIn"),
    "QueryFilterLt": ("cruxible_client.contracts.compact_query", "QueryFilterLt"),
    "QueryFilterLte": ("cruxible_client.contracts.compact_query", "QueryFilterLte"),
    "QueryFilterNe": ("cruxible_client.contracts.compact_query", "QueryFilterNe"),
    "QueryFollow": ("cruxible_client.contracts.compact_query", "QueryFollow"),
    "QueryReceipt": ("cruxible_client.contracts.compact_query", "QueryReceipt"),
    "QueryRequest": ("cruxible_client.contracts.compact_query", "QueryRequest"),
    "QueryResultRecord": ("cruxible_client.contracts.compact_query", "QueryResultRecord"),
    "MAX_REPIN_CHANGES": ("cruxible_client.contracts.repin", "MAX_REPIN_CHANGES"),
    "RepinBlockedClaim": ("cruxible_client.contracts.repin", "RepinBlockedClaim"),
    "RepinBlockedReason": ("cruxible_client.contracts.repin", "RepinBlockedReason"),
    "RepinClaimOutcome": ("cruxible_client.contracts.repin", "RepinClaimOutcome"),
    "RepinEdgeClassification": ("cruxible_client.contracts.repin", "RepinEdgeClassification"),
    "RepinEdgeReport": ("cruxible_client.contracts.repin", "RepinEdgeReport"),
    "RepinOutcome": ("cruxible_client.contracts.repin", "RepinOutcome"),
    "RepinRequest": ("cruxible_client.contracts.repin", "RepinRequest"),
    "RepinSummary": ("cruxible_client.contracts.repin", "RepinSummary"),
    "ResolutionContract": ("cruxible_client.contracts.resolution_contracts", "ResolutionContract"),
    "ResolutionContractInput": ("cruxible_client.contracts.predictions", "ResolutionContractInput"),
    "ResolutionContractReference": (
        "cruxible_client.contracts.resolution_contract_ref",
        "ResolutionContractReference",
    ),
    "ResolutionContractsRequest": (
        "cruxible_client.contracts.resolution_contracts",
        "ResolutionContractsRequest",
    ),
    "ResolutionContractsResult": (
        "cruxible_client.contracts.resolution_contracts",
        "ResolutionContractsResult",
    ),
    "ResolutionDispositionSummary": (
        "cruxible_client.contracts.procedures.dispositions",
        "ResolutionDispositionSummary",
    ),
    "ResolvedTriggerCaptureContract": (
        "cruxible_client.contracts.authoring.models",
        "ResolvedTriggerCaptureContract",
    ),
    "ReviewedProviderCodeDiff": (
        "cruxible_client.contracts.proposal_summary",
        "ReviewedProviderCodeDiff",
    ),
    "ReviewGuidance": ("cruxible_client.contracts.proposal_summary", "ReviewGuidance"),
    "ReviewedMember": ("cruxible_client.contracts._root", "ReviewedMember"),
    "RunCompleteness": ("cruxible_client.contracts.claim_evidence", "RunCompleteness"),
    "RunCounts": ("cruxible_client.contracts.procedures.node_summary", "RunCounts"),
    "RuntimeCredentialBootstrapResult": (
        "cruxible_client.contracts._root",
        "RuntimeCredentialBootstrapResult",
    ),
    "RuntimeCredentialListResult": (
        "cruxible_client.contracts._root",
        "RuntimeCredentialListResult",
    ),
    "RuntimeCredentialMetadata": ("cruxible_client.contracts._root", "RuntimeCredentialMetadata"),
    "RuntimeCredentialPermissionMode": (
        "cruxible_client.contracts.runtime_credentials",
        "RuntimeCredentialPermissionMode",
    ),
    "RuntimeCredentialResult": ("cruxible_client.contracts._root", "RuntimeCredentialResult"),
    "SemanticFieldDelta": ("cruxible_client.contracts._root", "SemanticFieldDelta"),
    "SemanticFieldValue": ("cruxible_client.contracts._root", "SemanticFieldValue"),
    "ServerInfoResult": ("cruxible_client.contracts._root", "ServerInfoResult"),
    "ServerRestartResult": ("cruxible_client.contracts._root", "ServerRestartResult"),
    "ServerStopResult": ("cruxible_client.contracts._root", "ServerStopResult"),
    "SettleRequest": ("cruxible_client.contracts.predictions", "SettleRequest"),
    "SettleResult": ("cruxible_client.contracts.predictions", "SettleResult"),
    "Sha256Value": ("cruxible_client.contracts.canonical", "Sha256Value"),
    "SinceCursor": ("cruxible_client.contracts._root", "SinceCursor"),
    "SinceRequest": ("cruxible_client.contracts._root", "SinceRequest"),
    "SinceResult": ("cruxible_client.contracts._root", "SinceResult"),
    "SinceRow": ("cruxible_client.contracts._root", "SinceRow"),
    "SQL_DEFAULT_LIMIT": ("cruxible_client.contracts.sql_read", "SQL_DEFAULT_LIMIT"),
    "SQL_DEFAULT_TIMEOUT_MS": ("cruxible_client.contracts.sql_read", "SQL_DEFAULT_TIMEOUT_MS"),
    "SQL_MAX_LIMIT": ("cruxible_client.contracts.sql_read", "SQL_MAX_LIMIT"),
    "SQL_MAX_PARAMS": ("cruxible_client.contracts.sql_read", "SQL_MAX_PARAMS"),
    "SQL_MAX_QUERY_CHARS": ("cruxible_client.contracts.sql_read", "SQL_MAX_QUERY_CHARS"),
    "SQL_MAX_RESPONSE_BYTES": ("cruxible_client.contracts.sql_read", "SQL_MAX_RESPONSE_BYTES"),
    "SQL_MAX_TIMEOUT_MS": ("cruxible_client.contracts.sql_read", "SQL_MAX_TIMEOUT_MS"),
    "SourceReadReceipt": ("cruxible_client.contracts.workspace_file", "SourceReadReceipt"),
    "SqlParam": ("cruxible_client.contracts.sql_read", "SqlParam"),
    "SqlReadRequest": ("cruxible_client.contracts.sql_read", "SqlReadRequest"),
    "SqlReadResponse": ("cruxible_client.contracts.sql_read", "SqlReadResponse"),
    "StateCoordinate": ("cruxible_client.contracts.change_control", "StateCoordinate"),
    "StoppedAutomationV1": (
        "cruxible_client.contracts.provider_installation",
        "StoppedAutomationV1",
    ),
    "TerminalSettlementEvidence": (
        "cruxible_client.contracts.predictions",
        "TerminalSettlementEvidence",
    ),
    "Trigger": ("cruxible_client.contracts.triggers", "Trigger"),
    "TriggerEventReference": (
        "cruxible_client.contracts.procedures.windows",
        "TriggerEventReference",
    ),
    "TruncatedText": ("cruxible_client.contracts.read_values", "TruncatedText"),
    "WhoAmI": ("cruxible_client.contracts._root", "WhoAmI"),
    "WholeValueRead": ("cruxible_client.contracts.read_values", "WholeValueRead"),
    "WindowCloseSchedule": ("cruxible_client.contracts.triggers", "WindowCloseSchedule"),
    "WorkspaceAdvertisement": (
        "cruxible_client.contracts.workspace_advertisement",
        "WorkspaceAdvertisement",
    ),
    "WorkspaceAttachResult": ("cruxible_client.contracts._root", "WorkspaceAttachResult"),
    "WorkspaceDetachResult": ("cruxible_client.contracts._root", "WorkspaceDetachResult"),
    "WorkspaceFileSourceRequest": (
        "cruxible_client.contracts.workspace_file",
        "WorkspaceFileSourceRequest",
    ),
    "WorkspaceFileSourceRequestV2": (
        "cruxible_client.contracts.workspace_file",
        "WorkspaceFileSourceRequestV2",
    ),
    "WorkspaceFloorStatus": ("cruxible_client.contracts.projection", "WorkspaceFloorStatus"),
    "WorkspaceFloorWriteResult": ("cruxible_client.contracts._root", "WorkspaceFloorWriteResult"),
    "canonical_json": ("cruxible_client.contracts.primitives", "canonical_json"),
    "is_observation_only_claim_type": (
        "cruxible_client.contracts.claim_type_structure",
        "is_observation_only_claim_type",
    ),
}

_PRIVATE_EXPORTS: dict[str, tuple[str, str]] = {
    "_Contract": ("cruxible_client.contracts.shapes", "Contract"),
    "_ProcedureArtifact": ("cruxible_client.contracts.procedures.artifacts", "ProcedureArtifact"),
    "_ReobservationRefusalReason": (
        "cruxible_client.contracts.procedures.node_summary",
        "ReobservationRefusalReason",
    ),
    "_SummaryCount": ("cruxible_client.contracts.procedures.node_summary", "SummaryCount"),
    "_since_digest": ("cruxible_client.contracts._root", "_since_digest"),
    "_validate_since_access_profile": (
        "cruxible_client.contracts._root",
        "_validate_since_access_profile",
    ),
}

__all__ = [
    "BLAST_RADIUS_DEFAULT_MAX_DEPTH",
    "BLAST_RADIUS_DEFAULT_MAX_INSPECTED",
    "BLAST_RADIUS_DEFAULT_MAX_NODES",
    "BLAST_RADIUS_DEFAULT_MAX_ROOTS",
    "BlastRadius",
    "BlastRadiusDependent",
    "BlastRadiusEdgeKind",
    "BlastRadiusRoot",
    "BlastRadiusTrigger",
    "AcceptedCoordinate",
    "ActionRunOutcome",
    "ActionRunOutcomeStatus",
    "ActionRunRequest",
    "ActionRunResult",
    "ActivationReceipt",
    "ApprovalChallenge",
    "ApprovalNotActivated",
    "ApprovalPolicyMode",
    "ApprovalReceipt",
    "AuditCoverage",
    "AuditCoveredClaim",
    "AuditCursor",
    "AuditEvidenceRef",
    "AuditFactors",
    "AuditResult",
    "AuditRow",
    "AuditScope",
    "AuthoringExampleName",
    "AuthoringExampleResult",
    "AuthoringInput",
    "AuthoringIntentListRecord",
    "AuthoringIntentViewRecord",
    "AuthoringLanded",
    "AuthoringLanding",
    "AuthoringPreflightResult",
    "AuthoringProposed",
    "AuthoringRefusal",
    "AuthoringRefused",
    "AuthoringSubmitResultRecord",
    "BlockDeclareResult",
    "BlockDepublishResult",
    "BlockObserveResult",
    "BlockSyncItem",
    "BlockSyncReadRequest",
    "BlockSyncReadResult",
    "BlockSyncResult",
    "BlockSyncSuccessorCandidate",
    "BodyRestricted",
    "CURATION_LIST_DEFAULT_LIMIT",
    "CURATION_LIST_MAX_LIMIT",
    "CadenceSchedule",
    "CandidateStatusRecord",
    "CaptureAdmissionAccount",
    "CaptureContractInputRecord",
    "CaptureEvidenceAdmission",
    "CaptureLandingSchedule",
    "CasObjectResult",
    "ClaimLine",
    "ClaimStatementCard",
    "ClaimTypeInputProposalResult",
    "ClaimTypeLintCode",
    "ClaimTypeLintWarning",
    "ClaimTypeMigrationPreflight",
    "ClaimTypeMigrationResponse",
    "ClaimTypeMigrationResult",
    "ClaimTypeProposalLint",
    "ClaimVersionReference",
    "ClaimViewRecord",
    "ClaimsDiagnostic",
    "CompilerUpgradeNotice",
    "ConsumerStatus",
    "CoverageResult",
    "CronSchedule",
    "CurrentCode",
    "DiagnosticFrontier",
    "ExecutedWorkspaceFileSourceRequestV2",
    "FileCheckResult",
    "FileContext",
    "FloorConsumerOutcome",
    "FloorDeliverNowRequest",
    "FloorDeliveryRequest",
    "FloorDeliveryResult",
    "FloorDelta",
    "FloorExport",
    "FloorExportPart",
    "FloorFile",
    "FloorRefreshResult",
    "GateOutcome",
    "GateOutcomeCause",
    "GateOutcomeStatus",
    "GetRunNode",
    "GitWorkspaceNote",
    "Head",
    "HostCompatibility",
    "HostCompatibilityReason",
    "HostCompatibilityReasonCode",
    "HostInspection",
    "HostResult",
    "HostStatus",
    "HostWorkspaceAttachResult",
    "HostWorkspaceRegistration",
    "HostWorkspaceRegistrationStatus",
    "INBOX_ITEM_MAX_BYTES",
    "INBOX_LIST_DEFAULT_LIMIT",
    "INBOX_LIST_MAX_LIMIT",
    "INBOX_RECENT_DISPOSITIONS",
    "INBOX_RECENT_SIGHTINGS",
    "INBOX_RUN_ITEM_CAP_DEFAULT",
    "INBOX_RUN_ITEM_CAP_MAX",
    "INBOX_RUN_MAX_BYTES",
    "InboxAcknowledged",
    "InboxDismissRequest",
    "InboxDismissed",
    "InboxDisposition",
    "InboxDispositionResult",
    "InboxItem",
    "InboxItemEnvelope",
    "InboxItemStatus",
    "InboxLinkProposal",
    "InboxLinkRequest",
    "InboxLinkSubject",
    "InboxLinkTarget",
    "InboxLinked",
    "InboxList",
    "InboxListEntry",
    "InboxRow",
    "InboxRows",
    "InboxSighting",
    "InitBaseKit",
    "InitResult",
    "InstalledProvider",
    "InstanceDecommissionResult",
    "InvestigationBinding",
    "IsolatedExecutorRegistration",
    "LedgerMirror",
    "LedgerMirrorCleared",
    "LineDispatchItem",
    "LineDispatchRequest",
    "LineDispatchResult",
    "LineEnablement",
    "LineEnablementOutcome",
    "LineEnablementPrincipal",
    "LineEnablementStopReason",
    "LineEvaluateRequest",
    "LineEvaluateResult",
    "LineObligationState",
    "LineTriggerBinding",
    "LineTriggerOccurrence",
    "LineTriggerVersion",
    "NEXT_DEFAULT_LIMIT",
    "NEXT_MAX_LIMIT",
    "NOT_ATTACHED_ADVERTISEMENT",
    "NamePair",
    "NextFinding",
    "NextHealth",
    "NextItem",
    "NextReason",
    "NextRebuildResult",
    "NextRefusalCode",
    "NextRepair",
    "NextRepairGate",
    "NextRepairOperand",
    "NextRepairOperation",
    "NextRepairRequirement",
    "NextResult",
    "NextSeverity",
    "NextStatus",
    "ORIENT_DEFAULT_LIMIT",
    "ORIENT_MAX_LIMIT",
    "ObservationSettlementEvidence",
    "OrientFloor",
    "OrientResult",
    "OrientSection",
    "OrientSurface",
    "OrientVocabularyFile",
    "OrientWorkspaceFiles",
    "OriginatingLine",
    "PROPOSAL_LIST_DEFAULT_LIMIT",
    "PROPOSAL_LIST_MAX_LIMIT",
    "PolicyInForce",
    "PolicyInForceList",
    "PolicyKind",
    "PredictRequest",
    "PredictResult",
    "PredictionEqualityRule",
    "PredictionObservationSelector",
    "PredictionPresenceRule",
    "PredictionThresholdRule",
    "PreflightCertificate",
    "PriorRefusalCoverage",
    "PriorRefusalReceipt",
    "ProcedureChildInvocation",
    "ProcedureMeasureRequest",
    "ProcedureMeasureResult",
    "ProcedureMeasurementContractStatus",
    "ProcedureMeasurementEligibility",
    "ProcedureMeasurementRefusalCode",
    "ProcedureMeasurementResolutionSummary",
    "ProcedureMeasurementReview",
    "ProcedureMeasurementRow",
    "ProcedureNodeSupport",
    "ProcedureReadiness",
    "ProcedureReadingSummary",
    "ProcedureReadingsRequest",
    "ProcedureReadingsResult",
    "ProcedureResolutionDispositionRequest",
    "ProcedureResolutionDispositionResult",
    "ProcedureRunAttribution",
    "ProcedureRunAttributionWithheld",
    "ProcedureRunReceipt",
    "ProcedureRunReceiptWithheld",
    "ProcedureRunReplayFileCapture",
    "ProcedureRunReplayInputValue",
    "ProcedureRunReplayInputs",
    "ProcedureRunReplayRefusal",
    "ProcedureRunReplayRequest",
    "ProcedureRunReplayResult",
    "ProcedureRunState",
    "ProcedureRunnable",
    "ProcedureSourceObservation",
    "ProcedureTerminal",
    "ProcedureTerminalEgress",
    "ProjectionAdvisory",
    "ProjectionCheckRequest",
    "ProjectionCheckResult",
    "ProjectionEvidence",
    "ProposalActivationResult",
    "ProposalApprovalResult",
    "ProposalInspection",
    "ProposalItemReason",
    "ProposalList",
    "ProposalListEntry",
    "ProposalReadmitResult",
    "ProposalRecompiled",
    "ProposalRejectResult",
    "ProposalReview",
    "ProposalReviewResponse",
    "ProposalReviewSummary",
    "ReviewedProviderCodeDiff",
    "ProposalSelectorResult",
    "ProposalWithdrawResult",
    "ProviderBuildResolutionV1",
    "ProviderBuildSummaryV1",
    "ProviderCatalog",
    "ProviderInstallRequest",
    "ProviderInstallResult",
    "ProviderLaneStatus",
    "ProviderLaneUnavailableCode",
    "ProviderMoveRequest",
    "ProviderMoveResult",
    "ProviderOperationReadiness",
    "ProviderPackageSummary",
    "ProviderRepinV1",
    "ProviderRetireRequest",
    "ProviderRetireResult",
    "ProviderWheelObject",
    "PublicNameMap",
    "QUERY_ANSWER_MAX_RESULTS",
    "QUERY_DEFAULT_LIMIT",
    "QUERY_MAX_LIMIT",
    "QueryClaimValue",
    "QueryColumn",
    "QueryFilterContains",
    "QueryFilterEq",
    "QueryFilterExists",
    "QueryFilterGt",
    "QueryFilterGte",
    "QueryFilterIn",
    "QueryFilterLt",
    "QueryFilterLte",
    "QueryFilterNe",
    "QueryFollow",
    "QueryReceipt",
    "QueryRequest",
    "QueryResultRecord",
    "MAX_REPIN_CHANGES",
    "RepinBlockedClaim",
    "RepinBlockedReason",
    "RepinClaimOutcome",
    "RepinEdgeClassification",
    "RepinEdgeReport",
    "RepinOutcome",
    "RepinRequest",
    "RepinSummary",
    "ResolutionContract",
    "ResolutionContractInput",
    "ResolutionContractReference",
    "ResolutionContractsRequest",
    "ResolutionContractsResult",
    "ResolutionDispositionSummary",
    "ResolvedTriggerCaptureContract",
    "ReviewGuidance",
    "ReviewedMember",
    "RunCompleteness",
    "RunCounts",
    "RuntimeCredentialBootstrapResult",
    "RuntimeCredentialListResult",
    "RuntimeCredentialMetadata",
    "RuntimeCredentialPermissionMode",
    "RuntimeCredentialResult",
    "SemanticFieldDelta",
    "SemanticFieldValue",
    "ServerInfoResult",
    "ServerRestartResult",
    "ServerStopResult",
    "SettleRequest",
    "SettleResult",
    "Sha256Value",
    "SinceCursor",
    "SinceRequest",
    "SinceResult",
    "SinceRow",
    "SQL_DEFAULT_LIMIT",
    "SQL_DEFAULT_TIMEOUT_MS",
    "SQL_MAX_LIMIT",
    "SQL_MAX_PARAMS",
    "SQL_MAX_QUERY_CHARS",
    "SQL_MAX_RESPONSE_BYTES",
    "SQL_MAX_TIMEOUT_MS",
    "SourceReadReceipt",
    "SqlParam",
    "SqlReadRequest",
    "SqlReadResponse",
    "StateCoordinate",
    "StoppedAutomationV1",
    "TerminalSettlementEvidence",
    "Trigger",
    "TriggerEventReference",
    "TruncatedText",
    "WhoAmI",
    "WholeValueRead",
    "WindowCloseSchedule",
    "WorkspaceAdvertisement",
    "WorkspaceAttachResult",
    "WorkspaceDetachResult",
    "WorkspaceFileSourceRequest",
    "WorkspaceFileSourceRequestV2",
    "WorkspaceFloorStatus",
    "WorkspaceFloorWriteResult",
    "canonical_json",
    "is_observation_only_claim_type",
]


def __getattr__(name: str) -> Any:
    target = _EXPORTS.get(name) or _PRIVATE_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    value = getattr(importlib.import_module(module_name), attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
