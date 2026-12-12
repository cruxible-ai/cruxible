"""Lazy type namespace for ``cruxible_client.transport.http`` annotations.

Keeps ``CruxibleClient`` import-time free of heavy contract modules while
allowing ``typing.get_type_hints()`` to resolve every public method signature
at runtime.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cruxible_client.authoring.sdk_types import (
        IncompatibleDaemonVersion as IncompatibleDaemonVersion,
    )
    from cruxible_client.contracts.attestation_evidence import (
        ClaimAttestationEvidenceRequest as ClaimAttestationEvidenceRequest,
    )
    from cruxible_client.contracts.attestation_evidence import (
        ClaimAttestationEvidenceResult as ClaimAttestationEvidenceResult,
    )
    from cruxible_client.contracts.authoring_landing import (
        AuthoringAccept as AuthoringAccept,
    )
    from cruxible_client.contracts.backlinks import (
        BacklinksRequest as BacklinksRequest,
    )
    from cruxible_client.contracts.backlinks import (
        BacklinksResult as BacklinksResult,
    )
    from cruxible_client.contracts.builtin_claim_types import (
        BuiltinClaimTypeName as BuiltinClaimTypeName,
    )
    from cruxible_client.contracts.capture_erasure import (
        CaptureEraseRequest as CaptureEraseRequest,
    )
    from cruxible_client.contracts.capture_erasure import (
        CaptureEraseResult as CaptureEraseResult,
    )
    from cruxible_client.contracts.capture_reads import (
        CaptureRead as CaptureRead,
    )
    from cruxible_client.contracts.capture_reads import (
        CaptureReadRequest as CaptureReadRequest,
    )
    from cruxible_client.contracts.claim_attestations import (
        ClaimAttestationAppendRequest as ClaimAttestationAppendRequest,
    )
    from cruxible_client.contracts.claim_attestations import (
        ClaimAttestationAppendResult as ClaimAttestationAppendResult,
    )
    from cruxible_client.contracts.claim_reads import (
        ClaimBackingsResult as ClaimBackingsResult,
    )
    from cruxible_client.contracts.claim_reads import (
        ClaimReadBatchRequest as ClaimReadBatchRequest,
    )
    from cruxible_client.contracts.claim_reads import (
        ClaimReadBatchResult as ClaimReadBatchResult,
    )
    from cruxible_client.contracts.declared_blocks import (
        DeclaredBlockPageObservation as DeclaredBlockPageObservation,
    )
    from cruxible_client.contracts.duplicates import (
        DuplicatesAuditResult as DuplicatesAuditResult,
    )
    from cruxible_client.contracts.floor import FloorDelta as FloorDelta
    from cruxible_client.contracts.get_reads import (
        GetBatchRequest as GetBatchRequest,
    )
    from cruxible_client.contracts.get_reads import (
        GetBatchResult as GetBatchResult,
    )
    from cruxible_client.contracts.get_reads import GetRequest as GetRequest
    from cruxible_client.contracts.get_reads import GetResult as GetResult
    from cruxible_client.contracts.kits import KitAddRequest as KitAddRequest
    from cruxible_client.contracts.kits import KitBuildRequest as KitBuildRequest
    from cruxible_client.contracts.kits import KitBuildResult as KitBuildResult
    from cruxible_client.contracts.kits import KitChangeResult as KitChangeResult
    from cruxible_client.contracts.kits import KitRemoveRequest as KitRemoveRequest
    from cruxible_client.contracts.kits import KitStatus as KitStatus
    from cruxible_client.contracts.projection import (
        AcceptedCoordinate as AcceptedCoordinate,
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
        ProviderRetireRequest as ProviderRetireRequest,
    )
    from cruxible_client.contracts.provider_installation import (
        ProviderRetireResult as ProviderRetireResult,
    )
    from cruxible_client.contracts.repin import RepinOutcome as RepinOutcome
    from cruxible_client.contracts.repin import RepinRequest as RepinRequest
    from cruxible_client.contracts.runbooks import (
        RunbookPreview as RunbookPreview,
    )
    from cruxible_client.contracts.runbooks import (
        RunbookRunResult as RunbookRunResult,
    )
    from cruxible_client.contracts.runtime_credentials import (
        AnyRuntimeCredentialPrincipalProof as AnyRuntimeCredentialPrincipalProof,
    )
    from cruxible_client.contracts.runtime_credentials import (
        RuntimeCredentialPrincipalProof as RuntimeCredentialPrincipalProof,
    )
    from cruxible_client.contracts.types import (
        CompilerCoordinate as CompilerCoordinate,
    )
    from cruxible_client.contracts.uploads import (
        CaptureUploadCompleteRequest as CaptureUploadCompleteRequest,
    )
    from cruxible_client.contracts.uploads import (
        CaptureUploadCompleteResult as CaptureUploadCompleteResult,
    )
    from cruxible_client.contracts.uploads import (
        CaptureUploadSession as CaptureUploadSession,
    )
    from cruxible_client.contracts.write import RetireRequest as RetireRequest
    from cruxible_client.contracts.write import SetRequest as SetRequest
    from cruxible_client.contracts.write import WriteOutcome as WriteOutcome
    from cruxible_client.contracts.write import WriteRequest as WriteRequest


_EXPORTS: dict[str, tuple[str, str]] = {
    "AcceptedCoordinate": ("cruxible_client.contracts.projection", "AcceptedCoordinate"),
    "AuthoringAccept": ("cruxible_client.contracts.authoring_landing", "AuthoringAccept"),
    "BacklinksRequest": ("cruxible_client.contracts.backlinks", "BacklinksRequest"),
    "BacklinksResult": ("cruxible_client.contracts.backlinks", "BacklinksResult"),
    "BuiltinClaimTypeName": (
        "cruxible_client.contracts.builtin_claim_types",
        "BuiltinClaimTypeName",
    ),
    "CaptureEraseRequest": ("cruxible_client.contracts.capture_erasure", "CaptureEraseRequest"),
    "CaptureEraseResult": ("cruxible_client.contracts.capture_erasure", "CaptureEraseResult"),
    "CaptureRead": ("cruxible_client.contracts.capture_reads", "CaptureRead"),
    "CaptureReadRequest": ("cruxible_client.contracts.capture_reads", "CaptureReadRequest"),
    "CaptureUploadCompleteRequest": (
        "cruxible_client.contracts.uploads",
        "CaptureUploadCompleteRequest",
    ),
    "CaptureUploadCompleteResult": (
        "cruxible_client.contracts.uploads",
        "CaptureUploadCompleteResult",
    ),
    "CaptureUploadSession": ("cruxible_client.contracts.uploads", "CaptureUploadSession"),
    "ClaimAttestationAppendRequest": (
        "cruxible_client.contracts.claim_attestations",
        "ClaimAttestationAppendRequest",
    ),
    "ClaimAttestationAppendResult": (
        "cruxible_client.contracts.claim_attestations",
        "ClaimAttestationAppendResult",
    ),
    "ClaimAttestationEvidenceRequest": (
        "cruxible_client.contracts.attestation_evidence",
        "ClaimAttestationEvidenceRequest",
    ),
    "ClaimAttestationEvidenceResult": (
        "cruxible_client.contracts.attestation_evidence",
        "ClaimAttestationEvidenceResult",
    ),
    "ClaimBackingsResult": ("cruxible_client.contracts.claim_reads", "ClaimBackingsResult"),
    "ClaimReadBatchRequest": ("cruxible_client.contracts.claim_reads", "ClaimReadBatchRequest"),
    "ClaimReadBatchResult": ("cruxible_client.contracts.claim_reads", "ClaimReadBatchResult"),
    "CompilerCoordinate": ("cruxible_client.contracts.types", "CompilerCoordinate"),
    "DeclaredBlockPageObservation": (
        "cruxible_client.contracts.declared_blocks",
        "DeclaredBlockPageObservation",
    ),
    "DuplicatesAuditResult": ("cruxible_client.contracts.duplicates", "DuplicatesAuditResult"),
    "FloorDelta": ("cruxible_client.contracts.floor", "FloorDelta"),
    "GetBatchRequest": ("cruxible_client.contracts.get_reads", "GetBatchRequest"),
    "GetBatchResult": ("cruxible_client.contracts.get_reads", "GetBatchResult"),
    "GetRequest": ("cruxible_client.contracts.get_reads", "GetRequest"),
    "GetResult": ("cruxible_client.contracts.get_reads", "GetResult"),
    "IncompatibleDaemonVersion": (
        "cruxible_client.authoring.sdk_types",
        "IncompatibleDaemonVersion",
    ),
    "KitAddRequest": ("cruxible_client.contracts.kits", "KitAddRequest"),
    "KitBuildRequest": ("cruxible_client.contracts.kits", "KitBuildRequest"),
    "KitBuildResult": ("cruxible_client.contracts.kits", "KitBuildResult"),
    "KitChangeResult": ("cruxible_client.contracts.kits", "KitChangeResult"),
    "KitRemoveRequest": ("cruxible_client.contracts.kits", "KitRemoveRequest"),
    "KitStatus": ("cruxible_client.contracts.kits", "KitStatus"),
    "ProviderCatalog": ("cruxible_client.contracts.provider_installation", "ProviderCatalog"),
    "ProviderInstallRequest": (
        "cruxible_client.contracts.provider_installation",
        "ProviderInstallRequest",
    ),
    "ProviderInstallResult": (
        "cruxible_client.contracts.provider_installation",
        "ProviderInstallResult",
    ),
    "ProviderMoveRequest": (
        "cruxible_client.contracts.provider_installation",
        "ProviderMoveRequest",
    ),
    "ProviderMoveResult": (
        "cruxible_client.contracts.provider_installation",
        "ProviderMoveResult",
    ),
    "ProviderRetireRequest": (
        "cruxible_client.contracts.provider_installation",
        "ProviderRetireRequest",
    ),
    "ProviderRetireResult": (
        "cruxible_client.contracts.provider_installation",
        "ProviderRetireResult",
    ),
    "RepinOutcome": ("cruxible_client.contracts.repin", "RepinOutcome"),
    "RepinRequest": ("cruxible_client.contracts.repin", "RepinRequest"),
    "RetireRequest": ("cruxible_client.contracts.write", "RetireRequest"),
    "RunbookPreview": ("cruxible_client.contracts.runbooks", "RunbookPreview"),
    "RunbookRunResult": ("cruxible_client.contracts.runbooks", "RunbookRunResult"),
    "AnyRuntimeCredentialPrincipalProof": (
        "cruxible_client.contracts.runtime_credentials",
        "AnyRuntimeCredentialPrincipalProof",
    ),
    "RuntimeCredentialPrincipalProof": (
        "cruxible_client.contracts.runtime_credentials",
        "RuntimeCredentialPrincipalProof",
    ),
    "SetRequest": ("cruxible_client.contracts.write", "SetRequest"),
    "WriteOutcome": ("cruxible_client.contracts.write", "WriteOutcome"),
    "WriteRequest": ("cruxible_client.contracts.write", "WriteRequest"),
}


def __getattr__(name: str) -> Any:
    target = _EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    value = getattr(importlib.import_module(module_name), attr_name)
    globals()[name] = value
    return value
