"""Client-owned Cruxible authoring, SDK, and workspace adapters."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cruxible_client.authoring.approval import ApprovalReviewMismatch, ReviewedProposal
    from cruxible_client.authoring.attestations import (
        ClaimAttestationSigner,
        LocalEd25519ClaimAttestationSigner,
    )
    from cruxible_client.authoring.automation import (
        AffectedLineSummary,
        AffectedMandateSummary,
        AffectedTriggerSummary,
        Automation,
        AutomationSuccessionDraft,
        AutomationSuccessionPreview,
        MandateDemotionInfo,
        MandateRenewalDraft,
        MandateRenewalPreview,
    )
    from cruxible_client.authoring.pipeline import (
        FilePipelineInput,
        PipelineDraft,
        PipelineError,
        PipelinePlan,
        PipelinePreview,
        PipelineRefusalSpec,
        PipelineStalePreviewError,
        PipelineTarget,
        SourcePipelineInput,
        StatePipelineInput,
    )
    from cruxible_client.authoring.procedures import Sequence as ProcedureSequence
    from cruxible_client.authoring.sdk import (
        Cruxible,
        DraftPreview,
        Prediction,
        PredictionSettlement,
    )
    from cruxible_client.authoring.sdk_types import AuthoringRefusalError
    from cruxible_client.authoring.signing import ApprovalSigner, LocalEd25519ApprovalSigner

__all__ = [
    "AffectedLineSummary",
    "AffectedMandateSummary",
    "AffectedTriggerSummary",
    "ApprovalReviewMismatch",
    "AuthoringRefusalError",
    "Automation",
    "AutomationSuccessionDraft",
    "AutomationSuccessionPreview",
    "MandateDemotionInfo",
    "MandateRenewalDraft",
    "MandateRenewalPreview",
    "ReviewedProposal",
    "ApprovalSigner",
    "LocalEd25519ApprovalSigner",
    "ClaimAttestationSigner",
    "LocalEd25519ClaimAttestationSigner",
    "Cruxible",
    "DraftPreview",
    "FilePipelineInput",
    "PipelineDraft",
    "PipelineError",
    "PipelinePlan",
    "PipelinePreview",
    "PipelineRefusalSpec",
    "PipelineStalePreviewError",
    "PipelineTarget",
    "ProcedureSequence",
    "Prediction",
    "PredictionSettlement",
    "SourcePipelineInput",
    "StatePipelineInput",
]


def __getattr__(name: str) -> Any:
    if name == "ProcedureSequence":
        from cruxible_client.authoring.procedures import Sequence

        return Sequence
    if name in {"ApprovalReviewMismatch", "ReviewedProposal"}:
        from cruxible_client.authoring import approval

        return getattr(approval, name)
    if name in {"ApprovalSigner", "LocalEd25519ApprovalSigner"}:
        from cruxible_client.authoring import signing

        return getattr(signing, name)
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
    if name == "AuthoringRefusalError":
        from cruxible_client.authoring.sdk_types import AuthoringRefusalError

        return AuthoringRefusalError
    if name in {
        "Cruxible",
        "DraftPreview",
        "Prediction",
        "PredictionSettlement",
    }:
        from cruxible_client.authoring import sdk

        return getattr(sdk, name)
    if name in {"ClaimAttestationSigner", "LocalEd25519ClaimAttestationSigner"}:
        from cruxible_client.authoring import attestations

        return getattr(attestations, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
