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
    PendingSubjectRef,
    ProcedureRef,
    QueryRef,
    SourceRef,
    SubjectRef,
)
from cruxible_client.contracts.projection import AcceptedCoordinate

#: What an SDK user is handed and reads ``help()`` on.
_SDK_CLASSES: tuple[type, ...] = (
    sdk.Cruxible,
    sdk.Intent,
    sdk.Proposal,
    sdk.WriteBatch,
    sdk.ChangeSetDraft,
    sdk.ClaimDraft,
    sdk.ClaimTypeDraft,
    sdk.SubjectDraft,
    sdk.ProcedureDraft,
    sdk.QueryDraft,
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
        (
            PendingSubjectRef("sec.package/new", _COORDINATE),
            "PendingSubjectRef('sec.package/new' @ ",
        ),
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
        f"CaptureRef(CAP-{'ab' * 6} evidence of 'capture-contracts/repo.reports.json'"
        " @ 0123456789ab)"
    )


class _Client:
    def whoami(self, _instance_id: str) -> object:
        from types import SimpleNamespace

        return SimpleNamespace(coordinate=_COORDINATE)

    def close(self) -> None:
        return None


def test_playbill_intent_and_proposal_repr_without_io(tmp_path: Path) -> None:
    from cruxible_client import contracts as api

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

    intent = sdk.Intent(pinned, None, {"intent_id": "int-1", "intent_revision": 2})
    assert repr(intent) == "Intent('int-1', revision=2, not observed)"
    intent._candidate_status = api.CandidateStatusRecord.model_construct(
        state="awaiting_approval", proposal_id="sha256:" + "d" * 64
    )
    assert repr(intent) == (
        f"Intent('int-1', revision=2, awaiting_approval, proposal='sha256:{'d' * 64}')"
    )

    proposal = sdk.Proposal(pinned, "sha256:" + "e" * 64)
    assert repr(proposal) == f"Proposal('sha256:{'e' * 64}')"


def test_read_whole_and_the_values_it_reads_are_top_level_names() -> None:
    """``cx.read_whole(preview)`` raises WholeValueUnavailable; both come from one import."""

    from cruxible_client.authoring.sdk_types import WholeValueUnavailable
    from cruxible_client.contracts.read_values import ShownObject, TruncatedText

    assert cruxible_client.advanced.WholeValueUnavailable is WholeValueUnavailable
    assert cruxible_client.advanced.TruncatedText is TruncatedText
    assert cruxible_client.advanced.ShownObject is ShownObject
    for name in ("WholeValueUnavailable", "TruncatedText", "ShownObject"):
        assert name in cruxible_client.advanced.__all__


def test_write_evidence_types_are_in_advanced_and_primary_surface_is_clean() -> None:
    """Low-level write-evidence types live in ``cruxible_client.advanced``; ``cite`` is primary."""

    from cruxible_client.contracts import write

    assert "cite" in cruxible_client.__all__
    assert "Subject" in cruxible_client.__all__
    assert "World" not in cruxible_client.__all__
    assert not hasattr(cruxible_client, "World")

    names = (
        "CaptureEvidence",
        "ContractEvidence",
        "Evidence",
        "FileEvidence",
        "SectionEvidence",
        "SelfEvidence",
    )
    for name in names:
        assert name in cruxible_client.advanced.__all__
        assert name in dir(cruxible_client.advanced)
        assert getattr(cruxible_client.advanced, name) is getattr(write, name)


def test_every_top_level_export_resolves_and_automation_builders_lower() -> None:
    """Every ``__all__`` export loads cleanly, and Contract/Capability builders lower."""

    from cruxible_client import Cruxible
    from cruxible_client.advanced import CapabilityInput, ContractFieldInput, ContractInput
    from cruxible_client.contracts.authoring.models import (
        CapabilityAuthoringPayload,
        ContractAuthoringPayload,
        authoring_member_identity,
    )

    for name in cruxible_client.__all__:
        assert getattr(cruxible_client, name) is not None
    for name in cruxible_client.advanced.__all__:
        assert getattr(cruxible_client.advanced, name) is not None

    pb = object.__new__(Cruxible)
    draft = sdk.ChangeSetDraft(pb)
    assert not hasattr(draft, "runbook")

    # Both typed input models and concise keyword forms lower through the shared path.
    draft.contract(
        ContractInput(
            kind="contract",
            name="demo.req",
            version=1,
            fields={"id": ContractFieldInput(type="string", description="Identifier.")},
        )
    )
    draft.contract("demo.res", fields={"ok": "bool"}, description="Result.")
    draft.capability(
        CapabilityInput(
            kind="capability",
            name="demo.check",
            version=1,
            description="Check identifier.",
            effect="pure",
            in_="demo.req@1",
            out="demo.res@1",
        )
    )
    draft.capability(
        "demo.check",
        version=2,
        description="Check identifier v2.",
        effect="pure",
        in_="demo.req@1",
        out="demo.res@1",
    )

    compiled = draft._compiled()
    identities = {authoring_member_identity(m) for m in compiled.payload.members}
    assert identities == {
        "Contract:demo.req/v1",
        "Contract:demo.res/v1",
        "Capability:demo.check/v1",
        "Capability:demo.check/v2",
    }
    assert any(isinstance(m, ContractAuthoringPayload) for m in compiled.payload.members)
    assert any(isinstance(m, CapabilityAuthoringPayload) for m in compiled.payload.members)

    with pytest.raises(TypeError, match="requires fields="):
        sdk.ChangeSetDraft(pb).contract("demo.missing")  # type: ignore[call-overload]
    with pytest.raises(TypeError, match="requires description="):
        sdk.ChangeSetDraft(pb).capability("demo.missing")  # type: ignore[call-overload]


def test_changeset_draft_exported_from_advanced_and_merges_purely() -> None:
    """``ChangeSetDraft`` is exported from ``cruxible_client.advanced`` and ``.merge()`` is pure."""

    from cruxible_client import Cruxible
    from cruxible_client.advanced import ChangeSetDraft
    from cruxible_client.contracts import AcceptedCoordinate
    from cruxible_client.contracts.authoring.models import authoring_member_identity

    assert ChangeSetDraft is sdk.ChangeSetDraft
    assert "ChangeSetDraft" in cruxible_client.advanced.__all__

    coord_a = AcceptedCoordinate(
        git_oid="a" * 40,
        semantic_root="sha256:" + "1" * 64,
        generation_root="sha256:" + "2" * 64,
        compiler_digest="sha256:" + "3" * 64,
    )
    coord_b = AcceptedCoordinate(
        git_oid="b" * 40,
        semantic_root="sha256:" + "4" * 64,
        generation_root="sha256:" + "5" * 64,
        compiler_digest="sha256:" + "6" * 64,
    )

    def _stub_cx(instance_id: str, coord: AcceptedCoordinate | None) -> Cruxible:
        pb = object.__new__(Cruxible)
        pb._instance_id = instance_id
        pb._coordinate = coord
        return pb

    cx_a = _stub_cx("inst_1", coord_a)
    d1 = ChangeSetDraft(cx_a, rationale="Add request contract")
    d1.contract("demo.req", fields={"id": "string"}, description="Req.")
    d1._keys["demo.item"] = ["demo.item.code"]

    d2 = ChangeSetDraft(cx_a, rationale="Add response contract")
    d2.contract("demo.req", fields={"id": "string"}, description="Req.")  # identical shared member
    d2.contract("demo.res", fields={"ok": "bool"}, description="Res.")
    d2._keys["demo.item"] = ["demo.item.code", "demo.item.region"]

    d3 = ChangeSetDraft(cx_a)
    d3.capability(
        "demo.check",
        description="Check.",
        effect="pure",
        in_="demo.req@1",
        out="demo.res@1",
    )

    merged = d1.merge(d2, d3)

    # Pure / non-mutating: originals keep their original member counts, keys, and rationales.
    assert len(d1._members) == 1
    assert len(d2._members) == 2
    assert len(d3._members) == 1
    assert d1._keys == {"demo.item": ["demo.item.code"]}
    assert d1.rationale == "Add request contract"

    # Merged combines all unique members, merges _keys in order, and joins distinct rationales.
    identities = {authoring_member_identity(m) for m in merged._compiled().payload.members}
    assert identities == {
        "Contract:demo.req/v1",
        "Contract:demo.res/v1",
        "Capability:demo.check/v1",
    }
    assert merged._keys == {"demo.item": ["demo.item.code", "demo.item.region"]}
    assert merged.rationale == "Add request contract; Add response contract"

    # Explicit rationale override works and mutating merged does not affect inputs.
    overridden = d1.merge(d2, rationale="Combined release")
    assert overridden.rationale == "Combined release"
    overridden.contract("demo.extra", fields={"x": "int"}, description="Extra.")
    assert len(d1._members) == 1 and len(d2._members) == 2

    # Conflicting member payloads for the same semantic identity raise ValueError.
    conflict = ChangeSetDraft(cx_a)
    conflict.contract("demo.req", fields={"id": "int"}, description="Different.")
    with pytest.raises(ValueError, match="conflicting members for 'Contract:demo.req/v1'"):
        d1.merge(conflict)

    # Non-ChangeSetDraft arguments raise TypeError.
    with pytest.raises(TypeError, match="ChangeSetDraft"):
        d1.merge("not-a-draft")  # type: ignore[arg-type]

    # Different instance or base coordinate raises ValueError.
    other_instance = ChangeSetDraft(_stub_cx("inst_2", coord_a))
    with pytest.raises(ValueError, match="different instances"):
        d1.merge(other_instance)

    other_coord = ChangeSetDraft(_stub_cx("inst_1", coord_b))
    with pytest.raises(ValueError, match="different base coordinates"):
        d1.merge(other_coord)

    # Identical payloads union compatible reference_expectations in both merge orders.
    from cruxible_client.contracts.authoring.models import AuthoringReferenceExpectation

    exp_a = AuthoringReferenceExpectation(
        payload_path="members[0].claim_type",
        artifact_kind="ClaimType",
        address="demo.item.code",
        minted_coordinate=coord_a,
    )
    exp_b = AuthoringReferenceExpectation(
        payload_path="members[0].claim_type",
        artifact_kind="ClaimType",
        address="demo.item.code",
        minted_coordinate=coord_b,
    )
    bare = ChangeSetDraft(cx_a)
    bare.contract("demo.shared", fields={"id": "string"}, description="Shared.")
    pinned = ChangeSetDraft(cx_a)
    pinned.contract("demo.shared", fields={"id": "string"}, description="Shared.")
    pinned._members[0] = type(pinned._members[0])(
        payload=pinned._members[0].payload,
        expectations=(exp_a,),
        source_map=pinned._members[0].source_map,
        decisions=dict(pinned._members[0].decisions),
        procedure_spec=pinned._members[0].procedure_spec,
    )
    forward = bare.merge(pinned)
    reverse = pinned.merge(bare)
    assert forward._members[0].expectations == (exp_a,)
    assert reverse._members[0].expectations == (exp_a,)
    assert bare._members[0].expectations == ()

    # Conflicting reference_expectations for the same reference raise ValueError.
    pinned_conflict = ChangeSetDraft(cx_a)
    pinned_conflict.contract("demo.shared", fields={"id": "string"}, description="Shared.")
    pinned_conflict._members[0] = type(pinned_conflict._members[0])(
        payload=pinned_conflict._members[0].payload,
        expectations=(exp_b,),
        source_map=pinned_conflict._members[0].source_map,
        decisions=dict(pinned_conflict._members[0].decisions),
        procedure_spec=pinned_conflict._members[0].procedure_spec,
    )
    with pytest.raises(ValueError, match="conflicting reference expectations"):
        pinned.merge(pinned_conflict)
