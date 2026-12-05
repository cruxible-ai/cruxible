"""Client package for talking to a governed Cruxible daemon.

Start with ``cx = Cruxible.connect()``, then read: ``cx.orient()`` maps
accepted state, ``cx.query(kind, ...)`` answers questions over it, ``cx.get(ref)``
opens one thing, and the exported floor (``.cruxible/floor/current/``) is
greppable. ``cx.world()`` exposes typed kinds and ``w.write(...)`` (with drafted
``w.note(...)``), ``cx.world().describe()`` names every verb and the vocabulary,
``cx.rebind(...)`` and ``cx.attest(...)`` update citations and attestations,
``cx.change_set()`` authors definitions and automation, and ``cx.next(...)``
says what needs attention.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cruxible_client.authoring.approval import ApprovalReviewMismatch, ReviewedProposal
    from cruxible_client.authoring.attestations import (
        ClaimAttestationSigner,
        LocalEd25519ClaimAttestationSigner,
    )
    from cruxible_client.authoring.cite import CitationSpec, cite
    from cruxible_client.authoring.compact_query import CompactQuery, QueryNameError, QueryResult
    from cruxible_client.authoring.gate import GateFunction, GateSpec, NeedsReview, gate
    from cruxible_client.authoring.procedures import Sequence as ProcedureSequence
    from cruxible_client.authoring.schema import (
        ContendedClaimError,
        Field,
        Ref,
        SchemaDefinitionError,
        Subject,
        ref,
    )
    from cruxible_client.authoring.sdk import Cruxible, Prediction, PredictionSettlement
    from cruxible_client.authoring.sdk_types import (
        AbsentSubject,
        AccessProfile,
        ActivationPolicy,
        CapabilityNotServed,
        CaptureRef,
        CaptureView,
        Cardinality,
        ClaimRef,
        ClaimRole,
        ClaimRoleNotPermittedError,
        ClaimTypeRef,
        ClaimValueError,
        Disposition,
        Duration,
        EffectivePeriod,
        ExactContent,
        ExactContentTypeError,
        LiteralValue,
        LiteralValueTypeError,
        PendingClaimTypeRef,
        PendingSubjectRef,
        ProcedureRef,
        QueryRef,
        ReferentSensitivity,
        SourceRef,
        SubjectRef,
        TypedRef,
        WholeValueUnavailable,
    )
    from cruxible_client.authoring.signing import ApprovalSigner, LocalEd25519ApprovalSigner
    from cruxible_client.authoring.source_file import (
        SourceApplyResult,
        SourceBatchMutationResult,
        SourceExportResult,
        SourceFileError,
        SourceMutationResult,
        SourcePlan,
        Sources,
    )
    from cruxible_client.authoring.tx import Tx, TxReceipt, TxRefusalError, TxStatus
    from cruxible_client.authoring.workspace import (
        WorkspaceError,
        observe_next_workspace,
    )
    from cruxible_client.authoring.world import (
        KindNamespace,
        World,
        WorldClaimType,
        WorldNote,
        WorldStructureError,
        WorldSubject,
    )
    from cruxible_client.contracts._capture_decodings import (
        CaptureCsvDecoding,
        CaptureDecoding,
        CaptureDecodingLimits,
    )
    from cruxible_client.contracts.artifacts import (
        ArtifactIdentity,
        ArtifactLifecycle,
        ArtifactPin,
    )
    from cruxible_client.contracts.authoring.inputs import (
        CapabilityInput,
        CaptureContractInput,
        ContractFieldInput,
        ContractInput,
        LineInput,
        ProcedureInput,
        ProcedureMandateInput,
        TriggerInput,
    )
    from cruxible_client.contracts.authoring.models import (
        CaptureEventByNameWindow,
        CaptureLandingByNameSchedule,
        MandateConditionAuthoring,
        MandateScopeAuthoring,
        WindowCloseAuthoringSchedule,
    )
    from cruxible_client.contracts.capture_contract_inputs import CaptureContractInputRecord
    from cruxible_client.contracts.capture_layouts import CaptureLayout, LayoutRecordSet
    from cruxible_client.contracts.captures import CanonicalDuration
    from cruxible_client.contracts.gate_outcome import (
        GateOutcome,
        GateOutcomeCause,
        GateOutcomeStatus,
    )
    from cruxible_client.contracts.mandate_scope import (
        MandateChanges,
        MandateChangeScope,
        MandateValueCondition,
    )
    from cruxible_client.contracts.policies import (
        ClaimAdmissionPolicy,
        ClaimResolutionPolicy,
    )
    from cruxible_client.contracts.procedures.acquisition_rules import LineAcquisitionRule
    from cruxible_client.contracts.procedures.authored import (
        ClaimsExpectBySpec,
        ClaimsSubjectSpec,
        ClaimsTargetGroupSpec,
        ClaimTemplateSpec,
        DedupeSpec,
        FilterSpec,
        ProcedureLimits,
        ReturnFields,
        ReturnFrom,
    )
    from cruxible_client.contracts.procedures.extract import ExtractField
    from cruxible_client.contracts.procedures.line_specs import LineFindings
    from cruxible_client.contracts.procedures.models import (
        ProcedureBudget,
        ProcedureDefinition,
        ProcedureHardCaps,
        ProcedureSlot,
        ProjectNode,
        ReadNode,
        TransformNode,
    )
    from cruxible_client.contracts.read_values import (
        ShownObject,
        TruncatedText,
    )
    from cruxible_client.contracts.refs import item_ref
    from cruxible_client.contracts.repin import (
        RepinBlockedClaim,
        RepinClaimOutcome,
        RepinEdgeReport,
        RepinOutcome,
        RepinRequest,
        RepinSummary,
    )
    from cruxible_client.contracts.sources import (
        RemoteSourceSpec,
        SnapshotSourceSpec,
        SourceListItem,
        SourceListResponse,
        SourceRegistration,
        WorkspaceSourceSpec,
    )
    from cruxible_client.contracts.sql_read import SqlReadResponse
    from cruxible_client.contracts.triggers import (
        CadenceSchedule,
        CronSchedule,
        GenerationAcceptedSchedule,
    )
    from cruxible_client.contracts.write import (
        CaptureEvidence,
        ContractEvidence,
        Evidence,
        FileEvidence,
        NoneValue,
        SectionEvidence,
        SelfEvidence,
        SlotRef,
        SnapshotEvidence,
        WriteSourceRegistration,
    )
    from cruxible_client.transport.http import CruxibleClient


__all__ = [
    "ApprovalReviewMismatch",
    "ReviewedProposal",
    "ApprovalSigner",
    "LocalEd25519ApprovalSigner",
    "AbsentSubject",
    "AccessProfile",
    "ActivationPolicy",
    "ArtifactIdentity",
    "ArtifactLifecycle",
    "ArtifactPin",
    "CapabilityNotServed",
    "Cardinality",
    "CitationSpec",
    "CompactQuery",
    "CaptureRef",
    "CaptureView",
    "ClaimAdmissionPolicy",
    "ClaimAttestationSigner",
    "ClaimRef",
    "ClaimRole",
    "ClaimTypeRef",
    "ClaimResolutionPolicy",
    "CruxibleClient",
    "Disposition",
    "Duration",
    "CanonicalDuration",
    "EffectivePeriod",
    "ExactContent",
    "ClaimRoleNotPermittedError",
    "ExactContentTypeError",
    "KindNamespace",
    "ClaimValueError",
    "LiteralValue",
    "LiteralValueTypeError",
    "LocalEd25519ClaimAttestationSigner",
    "PendingClaimTypeRef",
    "PendingSubjectRef",
    "AffectedLineSummary",
    "AffectedMandateSummary",
    "AffectedTriggerSummary",
    "Automation",
    "AutomationSuccessionDraft",
    "AutomationSuccessionPreview",
    "ContendedClaimError",
    "Cruxible",
    "Field",
    "GateFunction",
    "GateSpec",
    "NeedsReview",
    "SchemaDefinitionError",
    "Subject",
    "Tx",
    "TxReceipt",
    "TxRefusalError",
    "TxStatus",
    "cite",
    "gate",
    "ref",
    "DraftPreview",
    "FilePipelineInput",
    "MandateDemotionInfo",
    "MandateRenewalDraft",
    "MandateRenewalPreview",
    "PipelineDraft",
    "PipelineError",
    "PipelinePlan",
    "PipelinePreview",
    "PipelineRefusalSpec",
    "PipelineStalePreviewError",
    "PipelineTarget",
    "Prediction",
    "PredictionSettlement",
    "SourcePipelineInput",
    "StatePipelineInput",
    "WorkspaceError",
    "observe_next_workspace",
    "ProcedureRef",
    "ProcedureBudget",
    "ProcedureDefinition",
    "ProcedureHardCaps",
    "ProcedureSlot",
    "ProjectNode",
    "QueryNameError",
    "QueryRef",
    "QueryResult",
    "ReferentSensitivity",
    "RepinBlockedClaim",
    "RepinClaimOutcome",
    "RepinEdgeReport",
    "RepinOutcome",
    "RepinRequest",
    "RepinSummary",
    "CaptureEvidence",
    "ContractEvidence",
    "Evidence",
    "FileEvidence",
    "GateOutcome",
    "GateOutcomeCause",
    "GateOutcomeStatus",
    "NoneValue",
    "RemoteSourceSpec",
    "SectionEvidence",
    "SelfEvidence",
    "SlotRef",
    "SnapshotEvidence",
    "SnapshotSourceSpec",
    "SourceApplyResult",
    "SourceBatchMutationResult",
    "SourceExportResult",
    "SourceFileError",
    "SourceListItem",
    "SourceListResponse",
    "SourceMutationResult",
    "SourcePlan",
    "SourceRef",
    "SourceRegistration",
    "Sources",
    "SqlReadResponse",
    "WorkspaceSourceSpec",
    "WriteSourceRegistration",
    "ReadNode",
    "SubjectRef",
    "TypedRef",
    "TransformNode",
    "World",
    "WorldClaimType",
    "WorldNote",
    "WorldStructureError",
    "WorldSubject",
    "ShownObject",
    "TruncatedText",
    "WholeValueUnavailable",
    "CadenceSchedule",
    "CapabilityInput",
    "CaptureContractInput",
    "CaptureContractInputRecord",
    "CaptureCsvDecoding",
    "CaptureDecoding",
    "CaptureDecodingLimits",
    "CaptureEventByNameWindow",
    "CaptureLandingByNameSchedule",
    "CaptureLayout",
    "ClaimTemplateSpec",
    "ClaimsExpectBySpec",
    "ClaimsSubjectSpec",
    "ClaimsTargetGroupSpec",
    "ContractFieldInput",
    "ContractInput",
    "CronSchedule",
    "DedupeSpec",
    "ExtractField",
    "FilterSpec",
    "GenerationAcceptedSchedule",
    "LayoutRecordSet",
    "LineAcquisitionRule",
    "LineFindings",
    "LineInput",
    "MandateChangeScope",
    "MandateChanges",
    "MandateConditionAuthoring",
    "MandateScopeAuthoring",
    "MandateValueCondition",
    "ProcedureInput",
    "ProcedureLimits",
    "ProcedureMandateInput",
    "ProcedureSequence",
    "Ref",
    "ReturnFields",
    "ReturnFrom",
    "TriggerInput",
    "WindowCloseAuthoringSchedule",
    "item_ref",
]

__version__ = "0.6.5"


def __dir__() -> list[str]:
    """Every public name, though most load only on first use.

    Next: ``Cruxible.connect(...)`` to open a connection, then ``cx.orient()``.
    """

    return sorted({*__all__, "__version__"})


def __getattr__(name: str) -> Any:
    """Load public adapters only when requested."""
    if name in {"ApprovalReviewMismatch", "ReviewedProposal"}:
        from cruxible_client.authoring import approval

        return getattr(approval, name)
    if name in {"ApprovalSigner", "LocalEd25519ApprovalSigner"}:
        from cruxible_client.authoring import signing

        return getattr(signing, name)
    if name == "CruxibleClient":
        from cruxible_client.transport.http import CruxibleClient

        return CruxibleClient
    if name in {
        "ContendedClaimError",
        "Field",
        "Ref",
        "SchemaDefinitionError",
        "Subject",
        "ref",
    }:
        from cruxible_client.authoring import schema

        return getattr(schema, name)
    if name in {"GateFunction", "GateSpec", "NeedsReview", "gate"}:
        from cruxible_client.authoring import gate as gate_mod

        return getattr(gate_mod, name)
    if name in {"Tx", "TxReceipt", "TxRefusalError", "TxStatus"}:
        from cruxible_client.authoring import tx

        return getattr(tx, name)
    if name in {"Cruxible", "DraftPreview", "Prediction", "PredictionSettlement"}:
        from cruxible_client.authoring import sdk

        return getattr(sdk, name)
    if name in {
        "AffectedLineSummary",
        "AffectedMandateSummary",
        "AffectedTriggerSummary",
        "Automation",
        "AutomationSuccessionDraft",
        "AutomationSuccessionPreview",
        "MandateDemotionInfo",
        "MandateRenewalDraft",
        "MandateRenewalPreview",
    }:
        from cruxible_client.authoring import automation

        return getattr(automation, name)
    if name in {
        "FilePipelineInput",
        "PipelineDraft",
        "PipelineError",
        "PipelinePlan",
        "PipelinePreview",
        "PipelineRefusalSpec",
        "PipelineStalePreviewError",
        "PipelineTarget",
        "SourcePipelineInput",
        "StatePipelineInput",
    }:
        from cruxible_client.authoring import pipeline

        return getattr(pipeline, name)
    if name in {"CitationSpec", "cite"}:
        from cruxible_client.authoring import cite as cite_mod

        return getattr(cite_mod, name)
    if name in {"CompactQuery", "QueryNameError", "QueryResult"}:
        from cruxible_client.authoring import compact_query

        return getattr(compact_query, name)
    if name in {"ClaimAttestationSigner", "LocalEd25519ClaimAttestationSigner"}:
        from cruxible_client.authoring import attestations

        return getattr(attestations, name)
    if name in {
        "AbsentSubject",
        "AccessProfile",
        "ActivationPolicy",
        "CapabilityNotServed",
        "Cardinality",
        "CaptureRef",
        "CaptureView",
        "ClaimRef",
        "ClaimRole",
        "ClaimTypeRef",
        "Disposition",
        "Duration",
        "EffectivePeriod",
        "ExactContent",
        "ClaimRoleNotPermittedError",
        "ExactContentTypeError",
        "ClaimValueError",
        "LiteralValue",
        "LiteralValueTypeError",
        "PendingClaimTypeRef",
        "PendingSubjectRef",
        "ProcedureRef",
        "QueryRef",
        "ReferentSensitivity",
        "SourceRef",
        "SubjectRef",
        "TypedRef",
        "WholeValueUnavailable",
    }:
        from cruxible_client.authoring import sdk_types

        return getattr(sdk_types, name)
    if name in {"ShownObject", "TruncatedText"}:
        from cruxible_client.contracts import read_values

        return getattr(read_values, name)
    if name in {
        "CaptureEvidence",
        "ContractEvidence",
        "Evidence",
        "FileEvidence",
        "NoneValue",
        "SectionEvidence",
        "SelfEvidence",
        "SlotRef",
        "SnapshotEvidence",
        "WriteSourceRegistration",
    }:
        from cruxible_client.contracts import write

        return getattr(write, name)
    if name in {
        "RemoteSourceSpec",
        "SnapshotSourceSpec",
        "SourceListItem",
        "SourceListResponse",
        "SourceRegistration",
        "WorkspaceSourceSpec",
    }:
        from cruxible_client.contracts import sources

        return getattr(sources, name)
    if name in {
        "SourceApplyResult",
        "SourceBatchMutationResult",
        "SourceExportResult",
        "SourceFileError",
        "SourceMutationResult",
        "SourcePlan",
        "Sources",
    }:
        from cruxible_client.authoring import source_file

        return getattr(source_file, name)
    if name in {
        "KindNamespace",
        "World",
        "WorldClaimType",
        "WorldNote",
        "WorldStructureError",
        "WorldSubject",
    }:
        from cruxible_client.authoring import world

        return getattr(world, name)
    if name in {"ArtifactIdentity", "ArtifactLifecycle", "ArtifactPin"}:
        from cruxible_client.contracts import artifacts as artifact_models

        return getattr(artifact_models, name)
    if name == "CanonicalDuration":
        from cruxible_client.contracts import captures

        return captures.CanonicalDuration
    if name in {"ClaimAdmissionPolicy", "ClaimResolutionPolicy"}:
        from cruxible_client.contracts import policies

        return getattr(policies, name)
    if name in {
        "ProcedureBudget",
        "ProcedureDefinition",
        "ProcedureHardCaps",
        "ProcedureSlot",
        "ProjectNode",
        "ReadNode",
        "TransformNode",
    }:
        from cruxible_client.contracts.procedures import models

        return getattr(models, name)
    if name in {
        "WorkspaceError",
        "observe_next_workspace",
    }:
        from cruxible_client.authoring import workspace

        return getattr(workspace, name)
    if name == "ProcedureSequence":
        from cruxible_client.authoring.procedures import Sequence

        return Sequence
    if name in {
        "CapabilityInput",
        "CaptureContractInput",
        "ContractFieldInput",
        "ContractInput",
        "LineInput",
        "ProcedureInput",
        "ProcedureMandateInput",
        "TriggerInput",
    }:
        from cruxible_client.contracts.authoring import inputs as authoring_inputs

        return getattr(authoring_inputs, name)
    if name in {
        "CaptureEventByNameWindow",
        "CaptureLandingByNameSchedule",
        "MandateConditionAuthoring",
        "MandateScopeAuthoring",
        "WindowCloseAuthoringSchedule",
    }:
        from cruxible_client.contracts.authoring import models as authoring_models

        return getattr(authoring_models, name)
    if name == "CaptureContractInputRecord":
        from cruxible_client.contracts import capture_contract_inputs

        return capture_contract_inputs.CaptureContractInputRecord
    if name in {"CaptureCsvDecoding", "CaptureDecoding", "CaptureDecodingLimits"}:
        from cruxible_client.contracts import _capture_decodings

        return getattr(_capture_decodings, name)
    if name in {"CaptureLayout", "LayoutRecordSet"}:
        from cruxible_client.contracts import capture_layouts

        return getattr(capture_layouts, name)
    if name == "ExtractField":
        from cruxible_client.contracts.procedures import extract

        return extract.ExtractField
    if name == "SqlReadResponse":
        from cruxible_client.contracts.sql_read import SqlReadResponse

        return SqlReadResponse
    if name == "LineAcquisitionRule":
        from cruxible_client.contracts.procedures import acquisition_rules

        return acquisition_rules.LineAcquisitionRule
    if name == "LineFindings":
        from cruxible_client.contracts.procedures import line_specs

        return line_specs.LineFindings
    if name in {
        "ClaimsExpectBySpec",
        "ClaimsSubjectSpec",
        "ClaimsTargetGroupSpec",
        "ClaimTemplateSpec",
        "DedupeSpec",
        "FilterSpec",
        "ProcedureLimits",
        "ReturnFields",
        "ReturnFrom",
    }:
        from cruxible_client.contracts.procedures import authored

        return getattr(authored, name)
    if name in {"GateOutcome", "GateOutcomeCause", "GateOutcomeStatus"}:
        from cruxible_client.contracts import gate_outcome

        return getattr(gate_outcome, name)
    if name in {"MandateChangeScope", "MandateChanges", "MandateValueCondition"}:
        from cruxible_client.contracts import mandate_scope

        return getattr(mandate_scope, name)
    if name == "item_ref":
        from cruxible_client.contracts import refs

        return refs.item_ref
    if name in {
        "RepinBlockedClaim",
        "RepinClaimOutcome",
        "RepinEdgeReport",
        "RepinOutcome",
        "RepinRequest",
        "RepinSummary",
    }:
        from cruxible_client.contracts import repin

        return getattr(repin, name)
    if name in {"CadenceSchedule", "CronSchedule", "GenerationAcceptedSchedule"}:
        from cruxible_client.contracts import triggers

        return getattr(triggers, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
