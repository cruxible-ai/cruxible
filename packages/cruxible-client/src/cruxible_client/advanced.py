"""Low-level authoring, DAG, pipeline, kit, source, signing, and contract APIs.

Most scripts should use the primary surface from ``cruxible_client`` instead:
``Cruxible``, ``Subject``, ``Ref``, ``Field``, ``cite``, ``cx.pipeline(...)``,
``cx.tx(...)``, ``cx.get(...)``, and ``cx.list(...)``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cruxible_client.contracts.write import (
        FileEvidence as FileEvidence,
    )
    from cruxible_client.contracts.write import (
        SlotRef as SlotRef,
    )
    from cruxible_client.contracts.write import (
        SnapshotEvidence as SnapshotEvidence,
    )

_EXPORTS: dict[str, tuple[str, str]] = {
    "AbsentSubject": ("cruxible_client.authoring.sdk_types", "AbsentSubject"),
    "AccessProfile": ("cruxible_client.authoring.sdk_types", "AccessProfile"),
    "ActivationPolicy": ("cruxible_client.authoring.sdk_types", "ActivationPolicy"),
    "AffectedLineSummary": ("cruxible_client.authoring.automation", "AffectedLineSummary"),
    "AffectedMandateSummary": ("cruxible_client.authoring.automation", "AffectedMandateSummary"),
    "AffectedTriggerSummary": ("cruxible_client.authoring.automation", "AffectedTriggerSummary"),
    "ApprovalReviewMismatch": ("cruxible_client.authoring.approval", "ApprovalReviewMismatch"),
    "ApprovalSigner": ("cruxible_client.authoring.signing", "ApprovalSigner"),
    "ArtifactIdentity": ("cruxible_client.contracts.artifacts", "ArtifactIdentity"),
    "ArtifactLifecycle": ("cruxible_client.contracts.artifacts", "ArtifactLifecycle"),
    "ArtifactPin": ("cruxible_client.contracts.artifacts", "ArtifactPin"),
    "AuthoringRefusalError": ("cruxible_client.authoring.sdk_types", "AuthoringRefusalError"),
    "Automation": ("cruxible_client.authoring.automation", "Automation"),
    "AutomationSuccessionDraft": (
        "cruxible_client.authoring.automation",
        "AutomationSuccessionDraft",
    ),
    "AutomationSuccessionPreview": (
        "cruxible_client.authoring.automation",
        "AutomationSuccessionPreview",
    ),
    "CadenceSchedule": ("cruxible_client.contracts.triggers", "CadenceSchedule"),
    "CanonicalDuration": ("cruxible_client.contracts.captures", "CanonicalDuration"),
    "CapabilityInput": ("cruxible_client.contracts.authoring.inputs", "CapabilityInput"),
    "CapabilityNotServed": ("cruxible_client.authoring.sdk_types", "CapabilityNotServed"),
    "CaptureContractInput": ("cruxible_client.contracts.authoring.inputs", "CaptureContractInput"),
    "CaptureContractInputRecord": (
        "cruxible_client.contracts.capture_contract_inputs",
        "CaptureContractInputRecord",
    ),
    "CaptureCsvDecoding": ("cruxible_client.contracts._capture_decodings", "CaptureCsvDecoding"),
    "CaptureDecoding": ("cruxible_client.contracts._capture_decodings", "CaptureDecoding"),
    "CaptureDecodingLimits": (
        "cruxible_client.contracts._capture_decodings",
        "CaptureDecodingLimits",
    ),
    "CaptureEventByNameWindow": (
        "cruxible_client.contracts.authoring.models",
        "CaptureEventByNameWindow",
    ),
    "CaptureEvidence": ("cruxible_client.contracts.write", "CaptureEvidence"),
    "CaptureLandingByNameSchedule": (
        "cruxible_client.contracts.authoring.models",
        "CaptureLandingByNameSchedule",
    ),
    "CaptureLayout": ("cruxible_client.contracts.procedures.extract", "CaptureLayout"),
    "CaptureRef": ("cruxible_client.authoring.sdk_types", "CaptureRef"),
    "CaptureView": ("cruxible_client.authoring.sdk_types", "CaptureView"),
    "Cardinality": ("cruxible_client.authoring.sdk_types", "Cardinality"),
    "ChangeSetDraft": ("cruxible_client.authoring.sdk", "ChangeSetDraft"),
    "ClaimAdmissionPolicy": ("cruxible_client.contracts.policies", "ClaimAdmissionPolicy"),
    "ClaimAttestationSigner": ("cruxible_client.authoring.attestations", "ClaimAttestationSigner"),
    "ClaimRef": ("cruxible_client.authoring.sdk_types", "ClaimRef"),
    "ClaimResolutionPolicy": ("cruxible_client.contracts.policies", "ClaimResolutionPolicy"),
    "ClaimRole": ("cruxible_client.authoring.sdk_types", "ClaimRole"),
    "ClaimRoleNotPermittedError": (
        "cruxible_client.authoring.sdk_types",
        "ClaimRoleNotPermittedError",
    ),
    "ClaimTemplateSpec": ("cruxible_client.contracts.procedures.authored", "ClaimTemplateSpec"),
    "ClaimTypeRef": ("cruxible_client.authoring.sdk_types", "ClaimTypeRef"),
    "ClaimValueError": ("cruxible_client.authoring.sdk_types", "ClaimValueError"),
    "ClaimsExpectBySpec": ("cruxible_client.contracts.procedures.authored", "ClaimsExpectBySpec"),
    "ClaimsSubjectSpec": ("cruxible_client.contracts.procedures.authored", "ClaimsSubjectSpec"),
    "ClaimsTargetGroupSpec": (
        "cruxible_client.contracts.procedures.authored",
        "ClaimsTargetGroupSpec",
    ),
    "ContractEvidence": ("cruxible_client.contracts.write", "ContractEvidence"),
    "ContractFieldInput": ("cruxible_client.contracts.authoring.inputs", "ContractFieldInput"),
    "ContractInput": ("cruxible_client.contracts.authoring.inputs", "ContractInput"),
    "CronSchedule": ("cruxible_client.contracts.triggers", "CronSchedule"),
    "DedupeSpec": ("cruxible_client.contracts.procedures.authored", "DedupeSpec"),
    "Disposition": ("cruxible_client.authoring.sdk_types", "Disposition"),
    "DraftPreview": ("cruxible_client.authoring.sdk", "DraftPreview"),
    "Duration": ("cruxible_client.authoring.sdk_types", "Duration"),
    "EffectivePeriod": ("cruxible_client.authoring.sdk_types", "EffectivePeriod"),
    "Evidence": ("cruxible_client.contracts.write", "Evidence"),
    "ExactContent": ("cruxible_client.authoring.sdk_types", "ExactContent"),
    "ExactContentTypeError": ("cruxible_client.authoring.sdk_types", "ExactContentTypeError"),
    "ExtractField": ("cruxible_client.contracts.procedures.extract", "ExtractField"),
    "FileEvidence": ("cruxible_client.contracts.write", "FileEvidence"),
    "FilePipelineInput": ("cruxible_client.authoring.pipeline", "FilePipelineInput"),
    "FilterSpec": ("cruxible_client.contracts.procedures.authored", "FilterSpec"),
    "GateOutcome": ("cruxible_client.contracts.gate_outcome", "GateOutcome"),
    "GateOutcomeCause": ("cruxible_client.contracts.gate_outcome", "GateOutcomeCause"),
    "GateOutcomeStatus": ("cruxible_client.contracts.gate_outcome", "GateOutcomeStatus"),
    "GenerationAcceptedSchedule": (
        "cruxible_client.contracts.triggers",
        "GenerationAcceptedSchedule",
    ),
    "GraphRef": ("cruxible_client.contracts.refs", "Ref"),
    "LayoutRecordSet": ("cruxible_client.contracts.procedures.extract", "LayoutRecordSet"),
    "LineAcquisitionRule": (
        "cruxible_client.contracts.procedures.acquisition_rules",
        "LineAcquisitionRule",
    ),
    "LineFindings": ("cruxible_client.contracts.procedures.line_specs", "LineFindings"),
    "LineInput": ("cruxible_client.contracts.authoring.inputs", "LineInput"),
    "LiteralValue": ("cruxible_client.authoring.sdk_types", "LiteralValue"),
    "LiteralValueTypeError": ("cruxible_client.authoring.sdk_types", "LiteralValueTypeError"),
    "LocalEd25519ApprovalSigner": (
        "cruxible_client.authoring.signing",
        "LocalEd25519ApprovalSigner",
    ),
    "LocalEd25519ClaimAttestationSigner": (
        "cruxible_client.authoring.attestations",
        "LocalEd25519ClaimAttestationSigner",
    ),
    "MandateChangeScope": ("cruxible_client.contracts.mandate_scope", "MandateChangeScope"),
    "MandateChanges": ("cruxible_client.contracts.mandate_scope", "MandateChanges"),
    "MandateConditionAuthoring": (
        "cruxible_client.contracts.authoring.models",
        "MandateConditionAuthoring",
    ),
    "MandateDemotionInfo": ("cruxible_client.authoring.automation", "MandateDemotionInfo"),
    "MandateRenewalDraft": ("cruxible_client.authoring.automation", "MandateRenewalDraft"),
    "MandateRenewalPreview": ("cruxible_client.authoring.automation", "MandateRenewalPreview"),
    "MandateScopeAuthoring": (
        "cruxible_client.contracts.authoring.models",
        "MandateScopeAuthoring",
    ),
    "MandateValueCondition": ("cruxible_client.contracts.mandate_scope", "MandateValueCondition"),
    "NoneValue": ("cruxible_client.contracts.write", "NoneValue"),
    "PendingClaimTypeRef": ("cruxible_client.authoring.sdk_types", "PendingClaimTypeRef"),
    "PendingSubjectRef": ("cruxible_client.authoring.sdk_types", "PendingSubjectRef"),
    "PipelineDraft": ("cruxible_client.authoring.pipeline", "PipelineDraft"),
    "PipelineError": ("cruxible_client.authoring.pipeline", "PipelineError"),
    "PipelinePlan": ("cruxible_client.authoring.pipeline", "PipelinePlan"),
    "PipelinePreview": ("cruxible_client.authoring.pipeline", "PipelinePreview"),
    "PipelineRefusalSpec": ("cruxible_client.authoring.pipeline", "PipelineRefusalSpec"),
    "PipelineStalePreviewError": (
        "cruxible_client.authoring.pipeline",
        "PipelineStalePreviewError",
    ),
    "PipelineTarget": ("cruxible_client.authoring.pipeline", "PipelineTarget"),
    "Prediction": ("cruxible_client.authoring.sdk", "Prediction"),
    "PredictionSettlement": ("cruxible_client.authoring.sdk", "PredictionSettlement"),
    "ProcedureBudget": ("cruxible_client.contracts.procedures.models", "ProcedureBudget"),
    "ProcedureDefinition": ("cruxible_client.contracts.procedures.models", "ProcedureDefinition"),
    "ProcedureHardCaps": ("cruxible_client.contracts.procedures.models", "ProcedureHardCaps"),
    "ProcedureInput": ("cruxible_client.contracts.authoring.inputs", "ProcedureInput"),
    "ProcedureLimits": ("cruxible_client.contracts.procedures.authored", "ProcedureLimits"),
    "ProcedureMandateInput": (
        "cruxible_client.contracts.authoring.inputs",
        "ProcedureMandateInput",
    ),
    "ProcedureRef": ("cruxible_client.authoring.sdk_types", "ProcedureRef"),
    "ProcedureSequence": ("cruxible_client.authoring.procedures", "Sequence"),
    "ProcedureSlot": ("cruxible_client.contracts.procedures.models", "ProcedureSlot"),
    "ProjectNode": ("cruxible_client.contracts.procedures.models", "ProjectNode"),
    "QueryNameError": ("cruxible_client.authoring.compact_query", "QueryNameError"),
    "QueryRef": ("cruxible_client.authoring.sdk_types", "QueryRef"),
    "QueryResult": ("cruxible_client.authoring.compact_query", "QueryResult"),
    "ReadNode": ("cruxible_client.contracts.procedures.models", "ReadNode"),
    "ReferentSensitivity": ("cruxible_client.authoring.sdk_types", "ReferentSensitivity"),
    "RemoteSourceSpec": ("cruxible_client.contracts.sources", "RemoteSourceSpec"),
    "RepinBlockedClaim": ("cruxible_client.contracts.repin", "RepinBlockedClaim"),
    "RepinClaimOutcome": ("cruxible_client.contracts.repin", "RepinClaimOutcome"),
    "RepinEdgeReport": ("cruxible_client.contracts.repin", "RepinEdgeReport"),
    "RepinOutcome": ("cruxible_client.contracts.repin", "RepinOutcome"),
    "RepinRequest": ("cruxible_client.contracts.repin", "RepinRequest"),
    "RepinSummary": ("cruxible_client.contracts.repin", "RepinSummary"),
    "ReturnFields": ("cruxible_client.contracts.procedures.authored", "ReturnFields"),
    "ReturnFrom": ("cruxible_client.contracts.procedures.authored", "ReturnFrom"),
    "ReviewedProposal": ("cruxible_client.authoring.approval", "ReviewedProposal"),
    "RunSourceCapture": ("cruxible_client.authoring.sdk_types", "RunSourceCapture"),
    "SectionEvidence": ("cruxible_client.contracts.write", "SectionEvidence"),
    "SelfEvidence": ("cruxible_client.contracts.write", "SelfEvidence"),
    "ShownObject": ("cruxible_client.contracts.read_values", "ShownObject"),
    "SlotRef": ("cruxible_client.contracts.write", "SlotRef"),
    "SnapshotEvidence": ("cruxible_client.contracts.write", "SnapshotEvidence"),
    "SnapshotSourceSpec": ("cruxible_client.contracts.sources", "SnapshotSourceSpec"),
    "SourceApplyResult": ("cruxible_client.authoring.source_file", "SourceApplyResult"),
    "SourceBatchMutationResult": (
        "cruxible_client.authoring.source_file",
        "SourceBatchMutationResult",
    ),
    "SourceExportResult": ("cruxible_client.authoring.source_file", "SourceExportResult"),
    "SourceFileError": ("cruxible_client.authoring.source_file", "SourceFileError"),
    "SourceListItem": ("cruxible_client.contracts.sources", "SourceListItem"),
    "SourceListResponse": ("cruxible_client.contracts.sources", "SourceListResponse"),
    "SourceMutationResult": ("cruxible_client.authoring.source_file", "SourceMutationResult"),
    "SourcePipelineInput": ("cruxible_client.authoring.pipeline", "SourcePipelineInput"),
    "SourcePlan": ("cruxible_client.authoring.source_file", "SourcePlan"),
    "SourceRef": ("cruxible_client.authoring.sdk_types", "SourceRef"),
    "SourceRegistration": ("cruxible_client.contracts.sources", "SourceRegistration"),
    "Sources": ("cruxible_client.authoring.source_file", "Sources"),
    "StatePipelineInput": ("cruxible_client.authoring.pipeline", "StatePipelineInput"),
    "SubjectRef": ("cruxible_client.authoring.sdk_types", "SubjectRef"),
    "TransformNode": ("cruxible_client.contracts.procedures.models", "TransformNode"),
    "TriggerInput": ("cruxible_client.contracts.authoring.inputs", "TriggerInput"),
    "TruncatedText": ("cruxible_client.contracts.read_values", "TruncatedText"),
    "TypedRef": ("cruxible_client.authoring.sdk_types", "TypedRef"),
    "WholeValueUnavailable": ("cruxible_client.authoring.sdk_types", "WholeValueUnavailable"),
    "WindowCloseAuthoringSchedule": (
        "cruxible_client.contracts.authoring.models",
        "WindowCloseAuthoringSchedule",
    ),
    "WorkspaceError": ("cruxible_client.authoring.workspace", "WorkspaceError"),
    "WorkspaceSourceSpec": ("cruxible_client.contracts.sources", "WorkspaceSourceSpec"),
    "WriteSourceRegistration": ("cruxible_client.contracts.write", "WriteSourceRegistration"),
    "item_ref": ("cruxible_client.contracts.refs", "item_ref"),
    "observe_next_workspace": ("cruxible_client.authoring.workspace", "observe_next_workspace"),
}

__all__ = sorted(_EXPORTS)


def __dir__() -> list[str]:
    return list(__all__)


def __getattr__(name: str) -> Any:
    target = _EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    import importlib

    module = importlib.import_module(module_name)
    return getattr(module, attr_name)
