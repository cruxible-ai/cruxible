"""The SDK says what to call next from Python itself (roadmap Q20).

An agent in a REPL has ``dir()``, ``help()`` and ``repr()``. Every public SDK
member therefore carries a docstring that names the next call, written against
the read verbs that survive the surface cut (``cx.orient``, ``cx.query``,
``cx.get`` and the greppable floor) and never against the read tools it cut.
"""

from __future__ import annotations

import inspect
import re
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

import cruxible_client
from cruxible_client.authoring import compact_query, sdk
from cruxible_client.authoring.sdk_types import (
    CaptureRef,
    ClaimRef,
    ClaimTypeRef,
    ProcedureRef,
    QueryRef,
    SourceRef,
    SubjectRef,
)
from cruxible_client.contracts.projection import AcceptedCoordinate

#: What an SDK user is handed and reads ``help()`` on.
_SDK_CLASSES: tuple[type, ...] = (
    sdk.Cruxible,
    sdk.Proposal,
    sdk.Prediction,
    sdk.PredictionSettlement,
    sdk.Procedure,
    sdk.ProcedureRun,
    sdk.MeasurementBatch,
    sdk.MeasurementOutcome,
    sdk.NextPage,
    sdk.KnowledgeCard,
    sdk.ClaimView,
    sdk.ProjectionBlocks,
    compact_query.QueryResult,
)

#: Read tools the surface cut removes; a docstring that names one sends the
#: reader to a call that will not exist.
_CUT_TOOL_CALL = re.compile(
    r"\.(?:search|explain|run_query|claim_values|discover|expand|dereference|claim_view)\("
    r"|\bpb\.list\("
)


def _members(cls: type) -> Iterator[tuple[str, object]]:
    """Public methods and properties a class defines or inherits from SDK code."""

    for name in sorted(dir(cls)):
        if name.startswith("_"):
            continue
        attribute = inspect.getattr_static(cls, name)
        if isinstance(attribute, property):
            target: object = attribute.fget
        elif isinstance(attribute, (staticmethod, classmethod)):
            target = attribute.__func__
        elif inspect.isfunction(attribute):
            target = attribute
        else:
            continue
        module = getattr(target, "__module__", "") or ""
        if module.startswith("cruxible_client."):
            yield name, target


def test_every_public_sdk_member_names_the_next_call() -> None:
    missing: list[str] = []
    for cls in _SDK_CLASSES:
        for name, target in _members(cls):
            doc = inspect.getdoc(target) or ""
            if "Next:" not in doc:
                missing.append(f"{cls.__name__}.{name}")
    assert not missing, "a public SDK member's docstring names no next call:\n" + "\n".join(missing)


def test_every_sdk_class_has_its_own_docstring() -> None:
    undocumented = [
        cls.__name__
        for cls in _SDK_CLASSES
        # A dataclass without one is given its signature as a docstring.
        if not cls.__doc__ or cls.__doc__.startswith(f"{cls.__name__}(")
    ]
    assert not undocumented, undocumented


def test_no_sdk_docstring_sends_the_reader_to_a_cut_read_tool() -> None:
    offenders: list[str] = []
    for cls in _SDK_CLASSES:
        for text, where in (
            (cls.__doc__ or "", cls.__name__),
            *(
                (inspect.getdoc(target) or "", f"{cls.__name__}.{name}")
                for name, target in _members(cls)
            ),
        ):
            if _CUT_TOOL_CALL.search(text):
                offenders.append(where)
    assert not offenders, offenders


def test_the_package_dir_lists_every_lazily_loaded_name() -> None:
    listed = dir(cruxible_client)

    assert {
        "Cruxible",
        "Subject",
        "Ref",
        "Field",
        "cite",
        "GateOutcome",
        "Tx",
        "CruxibleClient",
        "advanced",
        "__version__",
    } <= set(listed)
    assert "World" not in set(listed)
    for removed in ("gate", "GateFunction", "GateSpec", "NeedsReview"):
        assert removed not in set(listed)
    assert set(cruxible_client.__all__) <= set(listed)
    assert listed == sorted(listed)
    assert "Next:" in (cruxible_client.__dir__.__doc__ or "")


_COORDINATE = AcceptedCoordinate.model_validate(
    {
        "git_oid": "0123456789ab" + "c" * 28,
        "semantic_root": "sha256:" + "1" * 64,
        "generation_root": "sha256:" + "2" * 64,
        "compiler_digest": "sha256:" + "3" * 64,
    }
)


@pytest.mark.parametrize(
    ("ref", "shown"),
    [
        (SubjectRef("sec.package/click", _COORDINATE), "SubjectRef('sec.package/click' @ "),
        (ClaimTypeRef("sec.vuln.severity", _COORDINATE), "ClaimTypeRef('sec.vuln.severity' @ "),
        (ClaimRef("CLM-" + "a" * 32, _COORDINATE), f"ClaimRef('CLM-{'a' * 32}' @ "),
        (ProcedureRef("triage", _COORDINATE), "ProcedureRef('triage' @ "),
        (QueryRef("open-items", _COORDINATE), "QueryRef('open-items' @ "),
        (SourceRef("corpus.runbook", _COORDINATE), "SourceRef('corpus.runbook' @ "),
    ],
)
def test_a_ref_reprs_as_its_address_and_short_coordinate(ref: object, shown: str) -> None:
    assert repr(ref) == shown + "0123456789ab)"


def test_a_capture_ref_reprs_as_its_handle() -> None:
    ref = CaptureRef(
        capture_digest="sha256:" + "ab" * 32,
        contract_address="capture-contracts/repo.reports.json",
        coordinate=_COORDINATE,
        citation_role="evidence",
    )

    assert ref.handle == "CAP-" + "ab" * 6
    assert repr(ref) == (
        f"CaptureRef(CAP-{'ab' * 6} evidence of 'capture-contracts/repo.reports.json')"
    )


class _Client:
    def whoami(self, _instance_id: str) -> object:
        from types import SimpleNamespace

        return SimpleNamespace(coordinate=_COORDINATE)

    def close(self) -> None:
        return None


def test_playbill_and_proposal_repr_without_io(tmp_path: Path) -> None:
    pb = sdk.Cruxible(
        client=_Client(),  # type: ignore[arg-type]
        instance_id="inst_demo",
        workspace=tmp_path,
        access_profile=sdk.AccessProfile(
            profile_id="sdk-default",
            permitted_access_classes=("instance",),
            disclose_restricted_existence=True,
        ),
        clock=lambda: datetime(2026, 9, 30, tzinfo=UTC),
    )
    assert repr(pb) == "Cruxible('inst_demo', no coordinate yet, live)"
    pinned = pb.at(_COORDINATE)
    assert repr(pinned) == "Cruxible('inst_demo', at 0123456789ab, pinned)"

    proposal = sdk.Proposal(pinned, "sha256:" + "e" * 64)
    assert repr(proposal) == f"Proposal('sha256:{'e' * 64}')"


def test_read_whole_and_the_values_it_reads_are_top_level_names() -> None:
    """``cx.read_whole(preview)`` raises WholeValueUnavailable; contract values are in contracts."""

    from cruxible_client.authoring.sdk_types import WholeValueUnavailable
    from cruxible_client.contracts.read_values import ShownObject, TruncatedText

    assert cruxible_client.advanced.WholeValueUnavailable is WholeValueUnavailable
    assert "WholeValueUnavailable" in cruxible_client.advanced.__all__
    assert TruncatedText is not None and ShownObject is not None


def test_write_evidence_types_are_in_contracts_and_primary_surface_is_clean() -> None:
    """``cite`` and ``SnapshotEvidence`` are primary; low-level wire evidence lives in contracts."""

    from cruxible_client.authoring.attestations import (
        ClaimAttestationSigner,
        LocalClaimAttestationKeyUnavailable,
        LocalEd25519ClaimAttestationSigner,
    )
    from cruxible_client.contracts import write

    assert "cite" in cruxible_client.__all__
    assert "SnapshotEvidence" in cruxible_client.__all__
    assert "Subject" in cruxible_client.__all__
    assert "CaptureView" in cruxible_client.__all__
    assert "ClaimAttestationSigner" in cruxible_client.__all__
    assert "LocalEd25519ClaimAttestationSigner" in cruxible_client.__all__
    assert "LocalClaimAttestationKeyUnavailable" in cruxible_client.__all__
    assert cruxible_client.ClaimAttestationSigner is ClaimAttestationSigner
    assert cruxible_client.LocalEd25519ClaimAttestationSigner is LocalEd25519ClaimAttestationSigner
    assert (
        cruxible_client.LocalClaimAttestationKeyUnavailable is LocalClaimAttestationKeyUnavailable
    )
    assert "World" not in cruxible_client.__all__
    assert not hasattr(cruxible_client, "World")

    # FileEvidence remains in advanced as the typed selector factory escape hatch.
    assert "FileEvidence" in cruxible_client.advanced.__all__
    assert cruxible_client.advanced.FileEvidence is write.FileEvidence
    # Wire-only evidence variants live directly in cruxible_client.contracts.write, not advanced.
    for name in (
        "CaptureEvidence",
        "ContractEvidence",
        "Evidence",
        "SectionEvidence",
        "SelfEvidence",
    ):
        assert name not in cruxible_client.advanced.__all__
        assert not hasattr(cruxible_client.advanced, name)
        assert getattr(write, name) is not None


def test_every_top_level_export_resolves_and_retired_drafts_are_absent() -> None:
    """Every ``__all__`` export loads cleanly; advanced is trimmed to the 15-symbol escape hatch."""

    expected_advanced = {
        "AccessProfile",
        "ApprovalReviewMismatch",
        "ApprovalSigner",
        "ClaimRef",
        "Duration",
        "FileEvidence",
        "LocalEd25519ApprovalSigner",
        "Pipeline",
        "PipelineError",
        "PipelineStalePreviewError",
        "ReviewedProposal",
        "SlotRef",
        "SubjectRef",
        "WholeValueUnavailable",
        "observe_next_workspace",
    }
    assert set(cruxible_client.advanced.__all__) == expected_advanced
    assert len(cruxible_client.advanced.__all__) == 15

    for name in cruxible_client.__all__:
        assert getattr(cruxible_client, name) is not None
    for name in cruxible_client.advanced.__all__:
        assert getattr(cruxible_client.advanced, name) is not None

    retired = (
        "ChangeSetDraft",
        "WriteBatch",
        "Intent",
        "ClaimTypeDraft",
        "ClaimDraft",
        "ProcedureDraft",
        "QueryDraft",
        "SubjectDraft",
        "SubjectCreationDraft",
        "PipelineDraft",
        "PipelinePreview",
        "DraftPreview",
        "Automation",
        "AutomationSuccessionDraft",
        "AutomationSuccessionPreview",
        "MandateRenewalDraft",
        "MandateRenewalPreview",
        "AuthoringRefusalError",
    )
    for name in retired:
        assert not hasattr(cruxible_client, name), name
        assert not hasattr(cruxible_client.advanced, name), name
        assert not hasattr(sdk, name), name
    # Attestation signers graduated to primary cruxible_client and are absent from advanced.
    assert not hasattr(cruxible_client.advanced, "ClaimAttestationSigner")
    assert not hasattr(cruxible_client.advanced, "LocalEd25519ClaimAttestationSigner")
    assert cruxible_client.advanced.Pipeline is sdk.Pipeline
    assert "Pipeline" in cruxible_client.advanced.__all__
