"""Explicit escape hatch for advanced signing, approval, pipeline, and workspace helpers.

Most scripts should import from ``cruxible_client`` instead: ``Cruxible``,
``Subject``, ``Ref``, ``Field``, ``ClaimPolicy``, ``CLEAR``, ``cite``,
``ClaimAttestationSigner``, ``LocalEd25519ClaimAttestationSigner``, ``cx.tx(...)``,
``cx.get(...)``, and ``cx.list(...)``. Low-level wire contracts live directly
under ``cruxible_client.contracts``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cruxible_client.authoring.approval import (
        ApprovalReviewMismatch as ApprovalReviewMismatch,
    )
    from cruxible_client.authoring.approval import (
        ReviewedProposal as ReviewedProposal,
    )
    from cruxible_client.authoring.pipeline import (
        Pipeline as Pipeline,
    )
    from cruxible_client.authoring.pipeline import (
        PipelineError as PipelineError,
    )
    from cruxible_client.authoring.pipeline import (
        PipelineStalePreviewError as PipelineStalePreviewError,
    )
    from cruxible_client.authoring.sdk_types import (
        AccessProfile as AccessProfile,
    )
    from cruxible_client.authoring.sdk_types import (
        ClaimRef as ClaimRef,
    )
    from cruxible_client.authoring.sdk_types import (
        Duration as Duration,
    )
    from cruxible_client.authoring.sdk_types import (
        SubjectRef as SubjectRef,
    )
    from cruxible_client.authoring.sdk_types import (
        WholeValueUnavailable as WholeValueUnavailable,
    )
    from cruxible_client.authoring.signing import (
        ApprovalSigner as ApprovalSigner,
    )
    from cruxible_client.authoring.signing import (
        LocalEd25519ApprovalSigner as LocalEd25519ApprovalSigner,
    )
    from cruxible_client.authoring.workspace import (
        observe_next_workspace as observe_next_workspace,
    )
    from cruxible_client.contracts.write import (
        FileEvidence as FileEvidence,
    )
    from cruxible_client.contracts.write import (
        SlotRef as SlotRef,
    )

_EXPORTS: dict[str, tuple[str, str]] = {
    "AccessProfile": ("cruxible_client.authoring.sdk_types", "AccessProfile"),
    "ApprovalReviewMismatch": ("cruxible_client.authoring.approval", "ApprovalReviewMismatch"),
    "ApprovalSigner": ("cruxible_client.authoring.signing", "ApprovalSigner"),
    "ClaimRef": ("cruxible_client.authoring.sdk_types", "ClaimRef"),
    "Duration": ("cruxible_client.authoring.sdk_types", "Duration"),
    "FileEvidence": ("cruxible_client.contracts.write", "FileEvidence"),
    "LocalEd25519ApprovalSigner": (
        "cruxible_client.authoring.signing",
        "LocalEd25519ApprovalSigner",
    ),
    "Pipeline": ("cruxible_client.authoring.pipeline", "Pipeline"),
    "PipelineError": ("cruxible_client.authoring.pipeline", "PipelineError"),
    "PipelineStalePreviewError": (
        "cruxible_client.authoring.pipeline",
        "PipelineStalePreviewError",
    ),
    "ReviewedProposal": ("cruxible_client.authoring.approval", "ReviewedProposal"),
    "SlotRef": ("cruxible_client.contracts.write", "SlotRef"),
    "SubjectRef": ("cruxible_client.authoring.sdk_types", "SubjectRef"),
    "WholeValueUnavailable": ("cruxible_client.authoring.sdk_types", "WholeValueUnavailable"),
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
