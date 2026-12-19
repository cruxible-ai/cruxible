"""Client package for talking to a governed Cruxible daemon.

Start with ``cx = Cruxible.connect()`` and plain typed ``Subject`` subclasses
(generated into ``.cruxible/schema.py`` by ``cruxible stub`` or defined inline).
Write atomically with ``with cx.tx(because=...) as tx:`` (``tx.schema``,
``tx.put``, ``tx.update``, ``tx.retire``, ``tx.rebind``, ``tx.stage``), attach
evidence with ``cite(...)``, read plain values with ``cx.get(Model, id)`` and
``cx.list(Model)``, and build deterministic automation with ``cx.pipeline(...)``.
Low-level authoring, DAG, source, signing, and contract APIs live under
``cruxible_client.advanced``.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cruxible_client import advanced, contracts, errors
    from cruxible_client.authoring.approval import ReviewedProposalPage
    from cruxible_client.authoring.attestations import (
        ClaimAttestationSigner,
        LocalClaimAttestationKeyUnavailable,
        LocalEd25519ClaimAttestationSigner,
    )
    from cruxible_client.authoring.cite import CitationSpec, cite
    from cruxible_client.authoring.claim_type_migrations import AffectedClaimDisposition
    from cruxible_client.authoring.coverage_sdk import (
        CoverageCitedPassage,
        CoverageClaim,
        CoverageCompleteness,
        CoverageReport,
        CoverageSdkError,
        CoverageSpan,
        CoverageSummary,
        FileBundleAlignment,
        FileBundleCheckReport,
        FileBundleProposalResult,
    )
    from cruxible_client.authoring.pipeline import (
        Pipeline,
        PipelineTestRefusal,
        PipelineTestResult,
    )
    from cruxible_client.authoring.pipeline_staging import (
        Derive,
        Emit,
        LineGrantDelta,
        LineGrantPreview,
        OverlappingMandateInfo,
        Read,
    )
    from cruxible_client.authoring.pipeline_types import (
        PipelineTypeDriftDiff,
        PipelineTypeDriftReport,
        PipelineTypesResult,
    )
    from cruxible_client.authoring.refusals import Refusals
    from cruxible_client.authoring.resolved_output import (
        PolicyAuthorityDelta,
        ResolvedAuthoringDefinition,
        ResolvedAuthoringMap,
        ResolvedClaimType,
        ResolvedLine,
        ResolvedProcedure,
        ResolvedProcedureMandate,
        ResolvedProvider,
        ResolvedReviewedProposal,
        ResolvedSubjectKind,
    )
    from cruxible_client.authoring.schema import (
        CLEAR,
        ClaimPolicy,
        ContendedClaimError,
        Field,
        Ref,
        SchemaDefinitionError,
        Subject,
        ref,
    )
    from cruxible_client.authoring.sdk import Cruxible, NextDeltaUnavailableError, NextPage
    from cruxible_client.authoring.sdk_types import (
        CaptureView,
        EvidenceVerificationResult,
        RunSourceCapture,
    )
    from cruxible_client.authoring.selectors import StaleFileSelectionError
    from cruxible_client.authoring.tx import Tx, TxReceipt, TxRefusalError, TxStatus
    from cruxible_client.contracts.gate_outcome import GateOutcome
    from cruxible_client.contracts.procedure_replay import (
        ProcedureRunReplayRefusal,
        ProcedureRunReplayResult,
    )
    from cruxible_client.contracts.proposal_summary import ReviewedProviderCodeDiff
    from cruxible_client.contracts.write import SnapshotEvidence
    from cruxible_client.transport.http import CruxibleClient

_PRIMARY_EXPORTS: dict[str, tuple[str, str]] = {
    "AffectedClaimDisposition": (
        "cruxible_client.authoring.claim_type_migrations",
        "AffectedClaimDisposition",
    ),
    "CLEAR": ("cruxible_client.authoring.schema", "CLEAR"),
    "EvidenceVerificationResult": (
        "cruxible_client.authoring.sdk_types",
        "EvidenceVerificationResult",
    ),
    "CaptureView": ("cruxible_client.authoring.sdk_types", "CaptureView"),
    "CitationSpec": ("cruxible_client.authoring.cite", "CitationSpec"),
    "ClaimAttestationSigner": (
        "cruxible_client.authoring.attestations",
        "ClaimAttestationSigner",
    ),
    "ClaimPolicy": ("cruxible_client.authoring.schema", "ClaimPolicy"),
    "ContendedClaimError": ("cruxible_client.authoring.schema", "ContendedClaimError"),
    "CoverageCitedPassage": (
        "cruxible_client.authoring.coverage_sdk",
        "CoverageCitedPassage",
    ),
    "CoverageClaim": ("cruxible_client.authoring.coverage_sdk", "CoverageClaim"),
    "CoverageCompleteness": (
        "cruxible_client.authoring.coverage_sdk",
        "CoverageCompleteness",
    ),
    "CoverageReport": ("cruxible_client.authoring.coverage_sdk", "CoverageReport"),
    "CoverageSdkError": ("cruxible_client.authoring.coverage_sdk", "CoverageSdkError"),
    "CoverageSpan": ("cruxible_client.authoring.coverage_sdk", "CoverageSpan"),
    "CoverageSummary": ("cruxible_client.authoring.coverage_sdk", "CoverageSummary"),
    "Cruxible": ("cruxible_client.authoring.sdk", "Cruxible"),
    "CruxibleClient": ("cruxible_client.transport.http", "CruxibleClient"),
    "Derive": ("cruxible_client.authoring.pipeline_staging", "Derive"),
    "Emit": ("cruxible_client.authoring.pipeline_staging", "Emit"),
    "Field": ("cruxible_client.authoring.schema", "Field"),
    "FileBundleAlignment": (
        "cruxible_client.authoring.coverage_sdk",
        "FileBundleAlignment",
    ),
    "FileBundleCheckReport": (
        "cruxible_client.authoring.coverage_sdk",
        "FileBundleCheckReport",
    ),
    "FileBundleProposalResult": (
        "cruxible_client.authoring.coverage_sdk",
        "FileBundleProposalResult",
    ),
    "GateOutcome": ("cruxible_client.contracts.gate_outcome", "GateOutcome"),
    "LineGrantDelta": ("cruxible_client.authoring.pipeline_staging", "LineGrantDelta"),
    "LineGrantPreview": ("cruxible_client.authoring.pipeline_staging", "LineGrantPreview"),
    "LocalClaimAttestationKeyUnavailable": (
        "cruxible_client.authoring.attestations",
        "LocalClaimAttestationKeyUnavailable",
    ),
    "LocalEd25519ClaimAttestationSigner": (
        "cruxible_client.authoring.attestations",
        "LocalEd25519ClaimAttestationSigner",
    ),
    "NextDeltaUnavailableError": ("cruxible_client.authoring.sdk", "NextDeltaUnavailableError"),
    "NextPage": ("cruxible_client.authoring.sdk", "NextPage"),
    "OverlappingMandateInfo": (
        "cruxible_client.authoring.pipeline_staging",
        "OverlappingMandateInfo",
    ),
    "Pipeline": ("cruxible_client.authoring.pipeline", "Pipeline"),
    "PipelineTestRefusal": ("cruxible_client.authoring.pipeline", "PipelineTestRefusal"),
    "Refusals": ("cruxible_client.authoring.refusals", "Refusals"),
    "PipelineTestResult": ("cruxible_client.authoring.pipeline", "PipelineTestResult"),
    "PipelineTypeDriftDiff": (
        "cruxible_client.authoring.pipeline_types",
        "PipelineTypeDriftDiff",
    ),
    "PipelineTypeDriftReport": (
        "cruxible_client.authoring.pipeline_types",
        "PipelineTypeDriftReport",
    ),
    "PipelineTypesResult": (
        "cruxible_client.authoring.pipeline_types",
        "PipelineTypesResult",
    ),
    "PolicyAuthorityDelta": ("cruxible_client.authoring.resolved_output", "PolicyAuthorityDelta"),
    "ProcedureRunReplayRefusal": (
        "cruxible_client.contracts.procedure_replay",
        "ProcedureRunReplayRefusal",
    ),
    "ProcedureRunReplayResult": (
        "cruxible_client.contracts.procedure_replay",
        "ProcedureRunReplayResult",
    ),
    "Read": ("cruxible_client.authoring.pipeline_staging", "Read"),
    "Ref": ("cruxible_client.authoring.schema", "Ref"),
    "ReviewedProviderCodeDiff": (
        "cruxible_client.contracts.proposal_summary",
        "ReviewedProviderCodeDiff",
    ),
    "ResolvedAuthoringDefinition": (
        "cruxible_client.authoring.resolved_output",
        "ResolvedAuthoringDefinition",
    ),
    "ResolvedAuthoringMap": ("cruxible_client.authoring.resolved_output", "ResolvedAuthoringMap"),
    "ResolvedClaimType": ("cruxible_client.authoring.resolved_output", "ResolvedClaimType"),
    "ResolvedLine": ("cruxible_client.authoring.resolved_output", "ResolvedLine"),
    "ResolvedProcedure": ("cruxible_client.authoring.resolved_output", "ResolvedProcedure"),
    "ResolvedProcedureMandate": (
        "cruxible_client.authoring.resolved_output",
        "ResolvedProcedureMandate",
    ),
    "ResolvedProvider": ("cruxible_client.authoring.resolved_output", "ResolvedProvider"),
    "ResolvedReviewedProposal": (
        "cruxible_client.authoring.resolved_output",
        "ResolvedReviewedProposal",
    ),
    "ResolvedSubjectKind": ("cruxible_client.authoring.resolved_output", "ResolvedSubjectKind"),
    "ReviewedProposalPage": ("cruxible_client.authoring.approval", "ReviewedProposalPage"),
    "RunSourceCapture": ("cruxible_client.authoring.sdk_types", "RunSourceCapture"),
    "SchemaDefinitionError": ("cruxible_client.authoring.schema", "SchemaDefinitionError"),
    "SnapshotEvidence": ("cruxible_client.contracts.write", "SnapshotEvidence"),
    "StaleFileSelectionError": (
        "cruxible_client.authoring.selectors",
        "StaleFileSelectionError",
    ),
    "Subject": ("cruxible_client.authoring.schema", "Subject"),
    "Tx": ("cruxible_client.authoring.tx", "Tx"),
    "TxReceipt": ("cruxible_client.authoring.tx", "TxReceipt"),
    "TxRefusalError": ("cruxible_client.authoring.tx", "TxRefusalError"),
    "TxStatus": ("cruxible_client.authoring.tx", "TxStatus"),
    "cite": ("cruxible_client.authoring.cite", "cite"),
    "ref": ("cruxible_client.authoring.schema", "ref"),
}

_SUBMODULES = frozenset({"advanced", "contracts", "errors"})

__all__ = [
    "AffectedClaimDisposition",
    "CLEAR",
    "CaptureView",
    "EvidenceVerificationResult",
    "CitationSpec",
    "ClaimAttestationSigner",
    "ClaimPolicy",
    "ContendedClaimError",
    "CoverageCitedPassage",
    "CoverageClaim",
    "CoverageCompleteness",
    "CoverageReport",
    "CoverageSdkError",
    "CoverageSpan",
    "CoverageSummary",
    "Cruxible",
    "CruxibleClient",
    "Derive",
    "Emit",
    "Field",
    "FileBundleAlignment",
    "FileBundleCheckReport",
    "FileBundleProposalResult",
    "GateOutcome",
    "LineGrantDelta",
    "LineGrantPreview",
    "LocalClaimAttestationKeyUnavailable",
    "LocalEd25519ClaimAttestationSigner",
    "NextDeltaUnavailableError",
    "NextPage",
    "OverlappingMandateInfo",
    "Pipeline",
    "PipelineTestRefusal",
    "PipelineTestResult",
    "Refusals",
    "PipelineTypeDriftDiff",
    "PipelineTypeDriftReport",
    "PipelineTypesResult",
    "PolicyAuthorityDelta",
    "ProcedureRunReplayRefusal",
    "ProcedureRunReplayResult",
    "Read",
    "Ref",
    "ResolvedAuthoringDefinition",
    "ResolvedAuthoringMap",
    "ResolvedClaimType",
    "ResolvedLine",
    "ResolvedProcedure",
    "ResolvedProcedureMandate",
    "ResolvedProvider",
    "ResolvedReviewedProposal",
    "ResolvedSubjectKind",
    "ReviewedProposalPage",
    "ReviewedProviderCodeDiff",
    "RunSourceCapture",
    "SchemaDefinitionError",
    "SnapshotEvidence",
    "StaleFileSelectionError",
    "Subject",
    "Tx",
    "TxReceipt",
    "TxRefusalError",
    "TxStatus",
    "advanced",
    "cite",
    "contracts",
    "errors",
    "ref",
]

__version__ = "0.8.2"


def __dir__() -> list[str]:
    """Primary public names; low-level APIs live in ``cruxible_client.advanced``.

    Next: ``Cruxible.connect(...)`` to open a connection, then ``cx.tx(...)`` or ``cx.get(...)``.
    """

    return sorted({*__all__, "__version__"})


def __getattr__(name: str) -> Any:
    """Load primary public symbols lazily on first access."""
    if name in _SUBMODULES:
        return importlib.import_module(f"cruxible_client.{name}")
    target = _PRIMARY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    module = importlib.import_module(module_name)
    return getattr(module, attr_name)
