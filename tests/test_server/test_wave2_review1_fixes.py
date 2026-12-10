"""Regression tests for all 10 Wave 2 Adversarial Review #1 P1 findings."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from cruxible_client import Cruxible
from cruxible_client.advanced import (
    CadenceSchedule,
    CaptureContractInputRecord,
    CaptureDecoding,
    CaptureDecodingLimits,
    CaptureLayout,
    ExtractField,
    LayoutRecordSet,
    PipelineError,
    PipelineRefusalSpec,
    PipelineStalePreviewError,
    ProcedureMandateInput,
    ProcedureSequence,
)
from cruxible_client.authoring.automation import _query_rows
from cruxible_client.authoring.procedures import item
from cruxible_client.contracts.artifacts import ArtifactIdentity
from cruxible_client.contracts.authoring.inputs import (
    QueryDefinitionInput,
    SourceInput,
)
from cruxible_client.contracts.authoring.models import MandateScopeAuthoring
from cruxible_client.contracts.procedures.authored import (
    ClaimsSubjectSpec,
    ClaimTemplateSpec,
    InvokeStep,
    ProcedureSpec,
    ReturnFrom,
)
from cruxible_client.contracts.query.definitions import QueryDefinitionSpec
from cruxible_client.contracts.query.grammar import (
    QueryClaimValueRef,
    QueryEntry,
    QueryProjection,
    QueryProjectionField,
)
from cruxible_client.contracts.sources import WorkspaceSourceSpec
from cruxible_client.transport.http import CruxibleClient
from cruxible_core.cli.provider_publish import _resolve_pipeline_binding
from cruxible_core.runtime.playbill_manager import get_playbill_manager


def _connect(client: TestClient, instance_id: str, workspace: Path) -> Cruxible:
    transport = CruxibleClient(base_url="http://testserver")
    transport._client._client = client  # type: ignore[attr-defined]  # noqa: SLF001
    return Cruxible._from_client(  # noqa: SLF001
        transport,
        instance_id=instance_id,
        workspace=workspace,
        clock=lambda: datetime.now(UTC),
    )


def _seed_advisory_world(cx: Cruxible) -> None:
    cs = cx.change_set(rationale="Seed advisory world for Wave 2 Review #1 tests.")
    cs.capture_contract(
        CaptureContractInputRecord(
            name="sec.raw_source",
            shape="http_response",
            grade="observed",
            decoding=CaptureDecoding(
                format="json",
                limits=CaptureDecodingLimits(decoded_bytes=65536, depth=16, records=100),
            ),
            layout=CaptureLayout(
                records={
                    "items": LayoutRecordSet(
                        at="/items/*",
                        row="sec.raw_row@1",
                        key={
                            "slug": ExtractField(at="/slug", type="string{min_len: 1, max_len: 64}")
                        },
                        fields={
                            "status": ExtractField(at="/status"),
                        },
                    )
                }
            ),
        )
    )
    cs.contract(
        "sec.raw_row",
        version=1,
        fields={
            "status": "enum[affected, not_affected]",
        },
        description="Raw advisory row.",
    )
    cs.field("sec.advisory", "slug", "string{min_len: 1, max_len: 64}", key=True)
    cs.field(
        "sec.advisory",
        "status",
        "enum[affected, not_affected]",
        default_role="observation",
        evidence=("sec.raw_source",),
    )
    cs.subject_kind(name="sec.advisory", description="Advisory subject.")
    res = cs.submit()
    assert res.outcome is not None and getattr(res.outcome, "status", None) == "landed", (
        res.diagnostics
    )


def _bump_head(cx: Cruxible, name: str) -> None:
    res = (
        cx.change_set(rationale=f"Advance head via {name}.")
        .contract(name, version=1, fields={"v": "string"})
        .submit()
    )
    assert res.outcome is not None and getattr(res.outcome, "status", None) == "landed", (
        res.diagnostics
    )


def test_p1_1_stale_coordinate_rejected_before_first_preview_and_on_direct_submit(
    playbill_http: tuple[TestClient, str, Path],
    tmp_path: Path,
) -> None:
    """P1 #1: PipelineDraft, AutomationSuccessionDraft, MandateRenewalDraft reject head drift
    even BEFORE the first preview() or on a direct prepare()/submit()."""

    client, instance_id, _key = playbill_http
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cx = _connect(client, instance_id, workspace)
    _seed_advisory_world(cx)

    # 1. PipelineDraft: advance head BEFORE first preview() -> preview, prepare, submit refuse.
    pipe = cx.pipeline(
        "sec.stale_pipe",
        inputs=cx.file_input("source", capture_contract="sec.raw_source", logical_source="f1"),
        outputs=cx.target("sec.advisory", fields=("status",), create="if_absent"),
    )
    _bump_head(cx, "sec.drift_1")
    with pytest.raises(PipelineStalePreviewError):
        pipe.preview()
    with pytest.raises(PipelineStalePreviewError):
        pipe.prepare()
    with pytest.raises(PipelineStalePreviewError):
        pipe.submit()

    # Seed one simple Procedure + Line + Mandate to test succession & renewal drift.
    seq_v1 = ProcedureSequence(
        "sec.ingest",
        slots={"read_file": {"capability": "workspace.file@1"}},
        description="v1",
    )
    fetched = seq_v1.call(
        "fetch",
        slot="read_file",
        input={"relative_path": "feeds/v1.json", "logical_source": "feed.v1"},
        captures={"capture": "sec.raw_source"},
    )
    rows = seq_v1.extract("rows", capture=fetched["capture"], records="items")
    seq_v1.claims(
        (ClaimTemplateSpec(type="sec.advisory.status", value=item("fields", "status")),),
        for_each=rows["records"],
        subject=ClaimsSubjectSpec(
            kind="sec.advisory",
            key={"slug": item("key", "slug")},
            create="if_absent",
        ),
    )
    seed = (
        cx.change_set(rationale="Seed ingest Line and Mandate.")
        .procedure(definition=seq_v1)
        .line(name="sec.ingest.line", procedure="sec.ingest", max_authority="settle")
        .procedure_mandate(
            ProcedureMandateInput(
                kind="procedure_mandate",
                name="sec.ingest.mandate",
                line_name="sec.ingest.line",
                grants="propose",
                namespace=("claims", "subjects/sec.advisory"),
                expires="P10D",
            )
        )
        .submit()
    )
    assert seed.outcome is not None and getattr(seed.outcome, "status", None) == "landed", (
        seed.diagnostics
    )

    # 2. AutomationSuccessionDraft: advance head BEFORE first preview() -> refuses.
    seq_v2 = ProcedureSequence(
        "sec.ingest",
        slots={"read_file": {"capability": "workspace.file@1"}},
        description="v2",
    )
    fetched2 = seq_v2.call(
        "fetch",
        slot="read_file",
        input={"relative_path": "feeds/v2.json", "logical_source": "feed.v2"},
        captures={"capture": "sec.raw_source"},
    )
    rows2 = seq_v2.extract("rows", capture=fetched2["capture"], records="items")
    seq_v2.claims(
        (ClaimTemplateSpec(type="sec.advisory.status", value=item("fields", "status")),),
        for_each=rows2["records"],
        subject=ClaimsSubjectSpec(
            kind="sec.advisory",
            key={"slug": item("key", "slug")},
            create="if_absent",
        ),
    )
    succ = cx.automation("sec.ingest").succeed(procedure=seq_v2, carry_lines=True)
    renewal = cx.line("sec.ingest.line").renew_mandate("sec.ingest.mandate", expires="P20D")

    _bump_head(cx, "sec.drift_2")
    with pytest.raises(PipelineStalePreviewError):
        succ.preview()
    with pytest.raises(PipelineStalePreviewError):
        succ.prepare()
    with pytest.raises(PipelineStalePreviewError):
        succ.submit()

    # 3. MandateRenewalDraft: advance head BEFORE first preview() -> refuses.
    with pytest.raises(PipelineStalePreviewError):
        renewal.preview()
    with pytest.raises(PipelineStalePreviewError):
        renewal.prepare()
    with pytest.raises(PipelineStalePreviewError):
        renewal.submit()


def test_p1_2_mandate_renewal_preserves_propose_after_explicit_downgrade(
    playbill_http: tuple[TestClient, str, Path],
    tmp_path: Path,
) -> None:
    """P1 #2: An intentional settle->propose downgrade on an unchanged Line must NOT be
    misclassified as automatic Line-move demotion."""

    client, instance_id, _key = playbill_http
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cx = _connect(client, instance_id, workspace)
    _seed_advisory_world(cx)

    def _seq(src: str) -> ProcedureSequence:
        s = ProcedureSequence(
            "sec.downgrade",
            slots={"read_file": {"capability": "workspace.file@1"}},
            description=src,
        )
        f = s.call(
            "fetch",
            slot="read_file",
            input={"relative_path": f"feeds/{src}.json", "logical_source": src},
            captures={"capture": "sec.raw_source"},
        )
        r = s.extract("rows", capture=f["capture"], records="items")
        s.claims(
            (ClaimTemplateSpec(type="sec.advisory.status", value=item("fields", "status")),),
            for_each=r["records"],
            subject=ClaimsSubjectSpec(
                kind="sec.advisory",
                key={"slug": item("key", "slug")},
                create="if_absent",
            ),
        )
        return s

    # Start with a settle Mandate on L1.
    init = (
        cx.change_set(rationale="Seed settle mandate on L1.")
        .procedure(definition=_seq("v1"))
        .line(name="sec.downgrade.line", procedure="sec.downgrade", max_authority="settle")
        .procedure_mandate(
            ProcedureMandateInput(
                kind="procedure_mandate",
                name="sec.downgrade.mandate",
                line_name="sec.downgrade.line",
                grants="settle",
                namespace=("claims",),
                expires="P10D",
                scope=(
                    MandateScopeAuthoring.model_validate(
                        {
                            "claim_type": "sec.advisory.status",
                            "changes": {
                                "create": {"basis": ["extracted"]},
                                "revise": {"basis": ["extracted"]},
                            },
                        }
                    ),
                ),
                subject_creation=("sec.advisory",),
            )
        )
        .submit()
    )
    assert init.outcome is not None and getattr(init.outcome, "status", None) == "landed", (
        init.diagnostics
    )

    # Explicitly downgrade settle -> propose on the SAME unchanged Line L1.
    downgrade = (
        cx.change_set(rationale="Operator explicitly downgrades settle to propose on same Line.")
        .procedure_mandate(
            ProcedureMandateInput(
                kind="procedure_mandate",
                name="sec.downgrade.mandate",
                line_name="sec.downgrade.line",
                grants="propose",
                namespace=("claims", "subjects/sec.advisory"),
                expires="P10D",
            )
        )
        .submit()
    )
    assert downgrade.outcome is not None and getattr(downgrade.outcome, "status", None) == "landed"

    # Renewing MUST preserve propose and report restored_from_demotion=False!
    preview = (
        cx.line("sec.downgrade.line")
        .renew_mandate("sec.downgrade.mandate", preserve_scope=True, expires="P30D")
        .preview()
    )
    assert preview.ready, preview.diagnostics
    assert preview.restored_from_demotion is False
    assert preview.proposed_grants == "propose"
    assert preview.demotions == ()

    # Even if the Line subsequently moves L1 -> L2 after an explicit downgrade on L1,
    # renewing MUST STILL preserve propose (never silently elevate past the explicit downgrade).
    moved = cx.automation("sec.downgrade").succeed(procedure=_seq("v2"), carry_lines=True).submit()
    assert moved.outcome is not None and getattr(moved.outcome, "status", None) == "landed", (
        moved.diagnostics
    )
    preview_after_move = (
        cx.line("sec.downgrade.line")
        .renew_mandate("sec.downgrade.mandate", preserve_scope=True, expires="P30D")
        .preview()
    )
    assert preview_after_move.ready, preview_after_move.diagnostics
    assert preview_after_move.restored_from_demotion is False
    assert preview_after_move.proposed_grants == "propose"
    assert preview_after_move.demotions == ()

    # With no restorable demotion, a reviewed promotion can name its scope explicitly.
    scope = MandateScopeAuthoring.model_validate(
        {
            "claim_type": "sec.advisory.status",
            "changes": {"revise": {"basis": ["extracted"]}},
        }
    )
    promotion = cx.line("sec.downgrade.line").renew_mandate(
        "sec.downgrade.mandate",
        grants="settle",
        scope=(scope,),
        expires="P7D",
    )
    planned = promotion.preview()
    assert planned.ready and planned.proposed_grants == "settle"
    assert planned.restored_from_demotion is False
    assert planned.scope_predicates == ("sec.advisory.status",)
    renewed = promotion.submit(accept="if_allowed")
    assert renewed.outcome is not None and renewed.outcome.status == "landed"


def test_p1_3_and_4_closure_paginates_beyond_50_and_uses_triggers_by_target_index(
    playbill_http: tuple[TestClient, str, Path],
    tmp_path: Path,
) -> None:
    """P1 #3 & #4: Closure follows cursors past 50 Triggers, refuses capped results,
    and uses the triggers_by_target(target_kind, target, identity) partial index."""

    client, instance_id, _key = playbill_http
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cx = _connect(client, instance_id, workspace)
    _seed_advisory_world(cx)

    def _seq(src: str) -> ProcedureSequence:
        s = ProcedureSequence(
            "sec.many_trigs",
            slots={"read_file": {"capability": "workspace.file@1"}},
            description=src,
        )
        f = s.call(
            "fetch",
            slot="read_file",
            input={"relative_path": f"feeds/{src}.json", "logical_source": src},
            captures={"capture": "sec.raw_source"},
        )
        r = s.extract("rows", capture=f["capture"], records="items")
        s.claims(
            (ClaimTemplateSpec(type="sec.advisory.status", value=item("fields", "status")),),
            for_each=r["records"],
            subject=ClaimsSubjectSpec(
                kind="sec.advisory",
                key={"slug": item("key", "slug")},
                create="if_absent",
            ),
        )
        return s

    cs = (
        cx.change_set(rationale="Seed Line with 51 Triggers.")
        .procedure(definition=_seq("v1"))
        .line(name="sec.many.line", procedure="sec.many_trigs", max_authority="propose")
        .procedure_mandate(
            ProcedureMandateInput(
                kind="procedure_mandate",
                name="sec.many.mandate",
                line_name="sec.many.line",
                grants="propose",
                namespace=("claims", "subjects/sec.advisory"),
                expires="P10D",
            )
        )
    )
    for i in range(51):
        cs.trigger(
            name=f"sec.many.trig_{i:02d}",
            schedule=CadenceSchedule(interval_seconds=3600 + i),
            line="sec.many.line",
        )
    seeded = cs.submit()
    assert seeded.outcome is not None and getattr(seeded.outcome, "status", None) == "landed", (
        seeded.diagnostics
    )

    # P1 #3: Both renewal and succession discover ALL 51 Triggers (not truncated at 50).
    ren_preview = (
        cx.line("sec.many.line")
        .renew_mandate("sec.many.mandate", preserve_scope=True, expires="P20D")
        .preview()
    )
    assert len(ren_preview.affected_triggers) == 51

    succ_preview = (
        cx.automation("sec.many_trigs").succeed(procedure=_seq("v2"), carry_lines=True).preview()
    )
    assert len(succ_preview.affected_triggers) == 51
    assert len(succ_preview.affected_lines[0].triggers) == 51

    # P1 #3: _query_rows refuses when server reports a capped page.
    fake_page = SimpleNamespace(
        page=SimpleNamespace(capped=("max_results=2000",)),
        rows=[],
        truncated=True,
        next_cursor=None,
    )
    fake_page.pages = lambda: iter([fake_page])
    fake_reader = SimpleNamespace(query=lambda *args, **kwargs: fake_page)
    with pytest.raises(PipelineError, match="server cap"):
        _query_rows(fake_reader, "Trigger", where={"target_kind": "line", "target": "Line:x"})  # type: ignore[arg-type]

    # P1 #4: Verify SQLite uses triggers_by_target partial index for (target_kind, target)
    # with default live predicate (no full table scan).
    instance = get_playbill_manager().get(instance_id)
    with instance.bind_accepted_projection(instance.accepted_coordinate()) as proj:
        plan_rows = proj.typed.connection.execute(
            "EXPLAIN QUERY PLAN SELECT identity, revision, schedule_kind, target_kind, target, "
            "lifecycle FROM triggers WHERE target_kind IN (?) AND target IN (?) AND "
            "lifecycle='live' ORDER BY identity",
            ("line", "Line:sec.many.line"),
        ).fetchall()
    plan_text = " ".join(str(tuple(r)) for r in plan_rows)
    assert "triggers_by_target" in plan_text, plan_text
    assert "SCAN triggers" not in plan_text, plan_text


def test_p1_5_6_7_state_input_source_root_fidelity_and_governed_refusals(
    playbill_http: tuple[TestClient, str, Path],
    tmp_path: Path,
) -> None:
    """P1 #5, #6, #7: Typed Query/Claim state_input (no forbidden json), workspace Source
    root fidelity, and governed refusal Contract + absorbable metadata."""

    client, instance_id, _key = playbill_http
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    extra_root = tmp_path / "external_feeds"
    extra_root.mkdir()
    cx = _connect(client, instance_id, workspace)
    _seed_advisory_world(cx)

    # Seed: QueryDefinition WITH row_contract, QueryDefinition WITHOUT row_contract,
    # and workspace SourceRegistration with non-default root alias "extfeeds".
    row_c_cs = (
        cx.change_set(rationale="Seed baseline row contract, queries, and workspace source.")
        .contract(
            "sec.baseline_row",
            version=1,
            fields={"status": "enum[affected, not_affected]"},
            description="Row contract for baseline query.",
        )
        .query_definition(
            QueryDefinitionInput(
                kind="query_definition",
                query_definition=QueryDefinitionSpec(
                    identity=ArtifactIdentity(kind="QueryDefinition", name="sec.baseline_typed"),
                    entry=QueryEntry(binding="a", subject_kinds=("sec.advisory",)),
                    result_binding="a",
                    projection=QueryProjection(
                        fields=(
                            QueryProjectionField(
                                name="status",
                                value=QueryClaimValueRef(
                                    binding="a",
                                    predicate="sec.advisory.status",
                                ),
                            ),
                        )
                    ),
                    row_contract="sec.baseline_row@1",
                ),
            )
        )
        .query_definition(
            QueryDefinitionInput(
                kind="query_definition",
                query_definition=QueryDefinitionSpec(
                    identity=ArtifactIdentity(kind="QueryDefinition", name="sec.baseline_untyped"),
                    entry=QueryEntry(binding="a", subject_kinds=("sec.advisory",)),
                    result_binding="a",
                ),
            )
        )
        .submit()
    )
    assert row_c_cs.outcome is not None and getattr(row_c_cs.outcome, "status", None) == "landed", (
        row_c_cs.diagnostics
    )

    from cruxible_client.contracts.authoring.inputs import lower_authoring_input

    src_cs2 = cx.change_set(rationale="Register non-default workspace source.")
    src_cs2._member(
        lower_authoring_input(
            SourceInput(
                kind="source",
                source_id="src-ext-feed",
                spec=WorkspaceSourceSpec(root="extfeeds", path="feed.json"),
            )
        ),
        {"kind": "source", "source_id": "src-ext-feed"},
    )
    src_res = src_cs2.submit()
    assert src_res.outcome is not None and getattr(src_res.outcome, "status", None) == "landed", (
        src_res.diagnostics
    )

    # P1 #5a: Untyped QueryDefinition (no row_contract) refuses cleanly.
    with pytest.raises(PipelineError, match="row_contract"):
        cx.pipeline(
            "sec.bad_state",
            inputs=cx.state_input("baseline", query="sec.baseline_untyped"),
            outputs=cx.target("sec.advisory", fields=("status",), create="if_absent"),
        ).plan()

    # P1 #5b: Typed Query state_input + Claim state_input (both one and all) preview cleanly
    # with ZERO forbidden "json" types and using read_handle.whole (no nonexistent "claims").
    state_pipe = cx.pipeline(
        "sec.state_typed",
        inputs=(
            cx.state_input("baseline", query="sec.baseline_typed"),
            cx.state_input(
                "single_claim",
                claim_type="sec.advisory.status",
                subject="adv-1",
                subject_kind="sec.advisory",
            ),
            cx.state_input(
                "all_claims",
                claim_type="sec.advisory.status",
                subject_param="target_slug",
                subject_kind="sec.advisory",
                all=25,
            ),
        ),
        outputs=cx.target("sec.advisory", fields=("status",), create="if_absent"),
    )
    state_preview = state_pipe.preview()
    assert state_preview.ready, (state_preview.local_diagnostics, state_preview.diagnostics)
    spec_dict = state_pipe._synthesize().procedure_sequence.spec().model_dump(mode="json")
    reduce_step = next(s for s in spec_dict["steps"] if s.get("call") == "reduce")
    assert reduce_step["input"]["baseline"] == {
        "$ref": "step",
        "step": "read_baseline",
        "path": ["rows"],
    }
    assert reduce_step["input"]["single_claim"] == {"$ref": "step", "step": "read_single_claim"}
    assert reduce_step["input"]["all_claims"] == {"$ref": "step", "step": "read_all_claims"}
    assert reduce_step["input"]["cruxible_observed_at"] == {
        "$ref": "step",
        "step": "read_baseline",
        "path": ["result", "evaluated_at"],
    }

    # P1 #6: Non-default workspace Source root without local mapping or explicit workspace= refuses.
    with pytest.raises(PipelineError, match="non-default workspace root 'extfeeds'"):
        cx.pipeline(
            "sec.src_unmapped",
            inputs=cx.source_input(
                "feed", capture_contract="sec.raw_source", source_id="src-ext-feed"
            ),
            outputs=cx.target("sec.advisory", fields=("status",), create="if_absent"),
        ).plan()

    # With explicit workspace= selector -> Procedure workspace.file call carries exact workspace.
    mapped_pipe = cx.pipeline(
        "sec.src_explicit",
        inputs=cx.source_input(
            "feed",
            capture_contract="sec.raw_source",
            source_id="src-ext-feed",
            workspace="external_feeds",
        ),
        outputs=cx.target("sec.advisory", fields=("status",), create="if_absent"),
    )
    mapped_preview = mapped_pipe.preview()
    assert mapped_preview.ready, (mapped_preview.local_diagnostics, mapped_preview.diagnostics)
    mapped_spec = mapped_pipe._synthesize().procedure_sequence.spec().model_dump(mode="json")
    fetch_step = next(s for s in mapped_spec["steps"] if s.get("call") == "fetch_feed")
    assert fetch_step["input"]["workspace"] == "external_feeds"
    assert fetch_step["input"]["relative_path"] == "feed.json"

    # P1 #7: Governed refusal Contract ref & per-code absorbable survive publish resolution,
    # and removing refusals clears binding.refusals instead of resurrecting historical contracts.
    ref_pipe = cx.pipeline(
        "sec.refusal_pipe",
        inputs=cx.file_input("source", capture_contract="sec.raw_source", logical_source="f"),
        outputs=cx.target("sec.advisory", fields=("status",), create="if_absent"),
        refusals=(
            PipelineRefusalSpec("soft_skip", absorbable=True),
            PipelineRefusalSpec("hard_stop", absorbable=False),
        ),
    )
    ref_intent = ref_pipe.submit()
    assert (
        ref_intent.outcome is not None and getattr(ref_intent.outcome, "status", None) == "landed"
    )

    binding1 = _resolve_pipeline_binding(cx._client, instance_id, "sec.refusal_pipe")
    assert binding1.refusals == {
        "soft_skip": {"contract": "sec.refusal_pipe.refusal@1", "absorbable": True},
        "hard_stop": {"contract": "sec.refusal_pipe.refusal@1", "absorbable": False},
    }

    # Succeed removing all refusals -> binding must report empty refusals, NOT @1!
    ref_pipe_cleared = cx.pipeline(
        "sec.refusal_pipe",
        inputs=cx.file_input("source", capture_contract="sec.raw_source", logical_source="f2"),
        outputs=cx.target("sec.advisory", fields=("status",), create="if_absent"),
        refusals=(),
    )
    cleared_intent = ref_pipe_cleared.submit()
    assert (
        cleared_intent.outcome is not None
        and getattr(cleared_intent.outcome, "status", None) == "landed"
    )
    binding2 = _resolve_pipeline_binding(cx._client, instance_id, "sec.refusal_pipe")
    assert binding2.refusals == {}


def test_p1_8_changeset_procedure_sequence_stages_directly_for_multi_fault_preview_and_prepare(
    playbill_http: tuple[TestClient, str, Path],
    tmp_path: Path,
) -> None:
    """P1 #8: ChangeSetDraft.procedure(definition=bad_seq) must NOT raise eagerly; both
    preview() and prepare() collect protected path, missing record set, and invalid enum."""

    client, instance_id, _key = playbill_http
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cx = _connect(client, instance_id, workspace)
    _seed_advisory_world(cx)

    bad_seq = ProcedureSequence(
        "sec.multi_fault",
        slots={"read_file": {"capability": "workspace.file@1"}},
    )
    fetched = bad_seq.call(
        "fetch",
        slot="read_file",
        input={"relative_path": ".cruxible/config.json", "logical_source": "bad"},
        captures={"capture": "sec.raw_source"},
    )
    rows = bad_seq.extract("rows", capture=fetched["capture"], records="nonexistent_records")
    bad_seq.claims(
        (ClaimTemplateSpec(type="sec.advisory.status", value="not_an_enum_member"),),
        for_each=rows["records"],
        subject=ClaimsSubjectSpec(
            kind="sec.advisory",
            key={"slug": item("key", "slug")},
            create="if_absent",
        ),
    )

    # Staging bad_seq directly MUST NOT throw eagerly!
    draft = cx.change_set(rationale="Multi-fault sequence check.").procedure(definition=bad_seq)

    preview = draft.preview()
    assert not preview.ready
    preview_codes = {d.code for d in (*preview.local_diagnostics, *preview.diagnostics)}
    assert any("workspace_protected_path" in c for c in preview_codes), sorted(preview_codes)
    assert any("extract_records_unknown" in c for c in preview_codes), sorted(preview_codes)
    assert any("claims_literal_invalid" in c for c in preview_codes), sorted(preview_codes)

    prepared = draft.prepare()
    assert prepared.refused
    prepare_codes = {d.code for d in prepared.diagnostics}
    assert any("workspace_protected_path" in c for c in prepare_codes), sorted(prepare_codes)
    assert any("extract_records_unknown" in c for c in prepare_codes), sorted(prepare_codes)
    assert any("claims_literal_invalid" in c for c in prepare_codes), sorted(prepare_codes)


def test_p1_9_and_10_automation_identity_check_and_invoked_child_slot_carry(
    playbill_http: tuple[TestClient, str, Path],
    tmp_path: Path,
) -> None:
    """P1 #9 & #10: succeed() refuses mismatched Procedure names and preserves invoked-child
    qualified slot bindings when carrying a Line."""

    client, instance_id, _key = playbill_http
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cx = _connect(client, instance_id, workspace)
    _seed_advisory_world(cx)

    # P1 #9: Mismatched replacement Procedure name raises PipelineError immediately.
    wrong_seq = ProcedureSequence(
        "sec.different",
        slots={"read_file": {"capability": "workspace.file@1"}},
    )
    f_wrong = wrong_seq.call(
        "fetch",
        slot="read_file",
        input={"relative_path": "feeds/x.json", "logical_source": "x"},
        captures={"capture": "sec.raw_source"},
    )
    wrong_seq.returns(f_wrong)
    with pytest.raises(PipelineError, match="does not match replacement Procedure 'sec.different'"):
        cx.automation("sec.ingest").succeed(procedure=wrong_seq, carry_lines=False)

    # P1 #10: Parent Procedure invoking child Procedure -> carrying Line preserves qualified
    # child slot build pin AND secret binding `<invoke_id>.<child_slot>`!
    from cruxible_client.authoring.automation import (
        _extract_new_slot_caps,
        _line_bindings_for_carry,
        _line_secrets_for_carry,
        _resolve_definition_slot_caps,
    )
    from cruxible_client.contracts.artifacts import ArtifactNameRef, ArtifactPin
    from cruxible_client.contracts.procedures.line_specs import LineBudgets, LineSpec
    from cruxible_client.contracts.procedures.models import InvokeNode
    from cruxible_client.contracts.provider_operations import LineBinding, LineSecretRef

    child_seq = ProcedureSequence(
        "sec.child_fetch",
        input={"path": "string{min_len: 1, max_len: 256}"},
        output={"capture": "capture<sec.raw_source>"},
        slots={"read_child": {"capability": "workspace.file@1"}},
        description="Child workspace reader.",
    )
    cf = child_seq.call(
        "fetch",
        slot="read_child",
        input={"relative_path": child_seq.input["path"], "logical_source": "child.feed"},
        captures={"capture": "sec.raw_source"},
    )
    child_seq.returns(cf)
    child_landed = (
        cx.change_set(rationale="Seed child procedure.").procedure(definition=child_seq).submit()
    )
    assert (
        child_landed.outcome is not None
        and getattr(child_landed.outcome, "status", None) == "landed"
    ), child_landed.diagnostics

    coord = cx.refresh().coordinate
    # Old accepted parent definition invoking sec.child_fetch via InvokeNode `sub`.
    old_parent_def = SimpleNamespace(
        slots={},
        nodes=(
            InvokeNode(
                node_id="sub",
                procedure=ArtifactNameRef(
                    target=ArtifactIdentity(kind="Procedure", name="sec.child_fetch"),
                ),
                input={"path": "feeds/a.json"},
                **{"as": "sub"},
            ),
        ),
    )
    new_parent_spec = ProcedureSpec(
        procedure="sec.parent_proc",
        output={"capture": "capture<sec.raw_source>"},
        description="parent v2",
        steps=(
            InvokeStep(
                invoke="sec.child_fetch",
                input={"path": "feeds/b.json"},
                **{"as": "sub"},
            ),
        ),
        returns=ReturnFrom(**{"from": "sub"}),
    )
    old_caps = _resolve_definition_slot_caps(cx, coord, old_parent_def)
    new_caps = _extract_new_slot_caps(cx, coord, new_parent_spec)
    assert old_caps == {"sub.read_child": "workspace.file@1"}
    assert new_caps == {"sub.read_child": "workspace.file@1"}

    # Existing Line holds a qualified child slot pin + secret binding; carrying preserves BOTH.
    zero_digest = "sha256:" + "0" * 64
    line_spec = LineSpec(
        artifact_format="cruxible-line-v9",
        identity=ArtifactIdentity(kind="Line", name="sec.parent.line"),
        occurrence_epoch=1,
        procedure=ArtifactPin(
            role="procedure",
            target=ArtifactIdentity(kind="Procedure", name="sec.parent_proc"),
            artifact_digest=zero_digest,
        ),
        parameters={},
        bindings={
            "sub.read_child": LineBinding(
                build=ArtifactPin(
                    role="provider",
                    target=ArtifactIdentity(kind="Provider", name="custom.pkg/build123"),
                    artifact_digest=zero_digest,
                ),
                operation="custom.fetch",
                secrets={"api_token": LineSecretRef(realm="sec", name="custom_api_token")},
            )
        },
        budgets=LineBudgets(
            max_wall_clock_microseconds=60_000_000,
            max_provider_calls=4,
            max_capture_bytes=1_048_576,
        ),
        epsilon={"$decimal": "0"},
        max_authority="observe",
    )
    carried_bindings = _line_bindings_for_carry(
        line_spec,
        old_slot_caps=old_caps,
        new_slot_caps=new_caps,
    )
    carried_secrets = _line_secrets_for_carry(
        line_spec,
        old_slot_caps=old_caps,
        new_slot_caps=new_caps,
    )
    assert carried_bindings == {"sub.read_child": "custom.pkg/build123#custom.fetch"}
    assert carried_secrets == {
        "sub.read_child": {"api_token": {"realm": "sec", "name": "custom_api_token"}}
    }


def test_recheck2_item6_alias_basename_collision_refuses_without_explicit_workspace(
    playbill_http: tuple[TestClient, str, Path],
    tmp_path: Path,
) -> None:
    """Wave 2 Re-Check #2 Item #6: A local alias pointing to external/feeds when only
    default/feeds is attached must NOT silently emit workspace='feeds'."""

    import json

    from cruxible_client.contracts.authoring.inputs import lower_authoring_input

    client, instance_id, _key = playbill_http
    default_feeds = tmp_path / "default" / "feeds"
    default_feeds.mkdir(parents=True)
    external_feeds = tmp_path / "external" / "feeds"
    external_feeds.mkdir(parents=True)
    # Write local root alias mapping extfeeds -> external/feeds (same basename "feeds"!).
    alias_dir = default_feeds / ".cruxible"
    alias_dir.mkdir(parents=True)
    (alias_dir / "files.local.yaml").write_text(
        f"root_aliases:\n  extfeeds: {json.dumps(str(external_feeds))}\n",
        encoding="utf-8",
    )
    cx = _connect(client, instance_id, default_feeds)
    _seed_advisory_world(cx)

    src_cs = cx.change_set(rationale="Register extfeeds source for basename-collision test.")
    src_cs._member(
        lower_authoring_input(
            SourceInput(
                kind="source",
                source_id="src-ext-collide",
                spec=WorkspaceSourceSpec(root="extfeeds", path="feed.json"),
            )
        ),
        {"kind": "source", "source_id": "src-ext-collide"},
    )
    src_res = src_cs.submit()
    assert src_res.outcome is not None and getattr(src_res.outcome, "status", None) == "landed"

    # Even if daemon reports default/feeds attached (same basename "feeds"),
    # canonical path verification MUST refuse and demand an explicit workspace=.
    orig_reg = cx._client.host_workspace_registration
    cx._client.host_workspace_registration = lambda _iid, **_kw: SimpleNamespace(  # type: ignore[method-assign]
        workspace_path=str(default_feeds)
    )
    try:
        with pytest.raises(PipelineError, match="could not be verified"):
            cx.pipeline(
                "sec.collide_pipe",
                inputs=cx.source_input(
                    "feed", capture_contract="sec.raw_source", source_id="src-ext-collide"
                ),
                outputs=cx.target("sec.advisory", fields=("status",), create="if_absent"),
            ).plan()
    finally:
        cx._client.host_workspace_registration = orig_reg  # type: ignore[method-assign]


def test_recheck2_item10_child_readiness_failure_propagates_and_retry_recovers(
    playbill_http: tuple[TestClient, str, Path],
    tmp_path: Path,
) -> None:
    """Wave 2 Re-Check #2 Item #10: Transient child procedure_readiness failure propagates
    as PipelineError without caching None, and a subsequent retry recovers qualified pins."""

    from cruxible_client.authoring.automation import (
        _extract_new_slot_caps,
        _resolve_definition_slot_caps,
    )
    from cruxible_client.contracts.artifacts import ArtifactNameRef
    from cruxible_client.contracts.procedures.models import InvokeNode

    client, instance_id, _key = playbill_http
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cx = _connect(client, instance_id, workspace)
    _seed_advisory_world(cx)

    child_seq = ProcedureSequence(
        "sec.child_retry",
        input={"path": "string{min_len: 1, max_len: 256}"},
        output={"capture": "capture<sec.raw_source>"},
        slots={"read_child": {"capability": "workspace.file@1"}},
        description="Child reader for retry test.",
    )
    cf = child_seq.call(
        "fetch",
        slot="read_child",
        input={"relative_path": child_seq.input["path"], "logical_source": "retry.feed"},
        captures={"capture": "sec.raw_source"},
    )
    child_seq.returns(cf)
    landed = cx.change_set(rationale="Seed child_retry.").procedure(definition=child_seq).submit()
    assert landed.outcome is not None and getattr(landed.outcome, "status", None) == "landed"

    coord = cx.refresh().coordinate
    old_parent_def = SimpleNamespace(
        slots={},
        nodes=(
            InvokeNode(
                node_id="sub",
                procedure=ArtifactNameRef(
                    target=ArtifactIdentity(kind="Procedure", name="sec.child_retry")
                ),
                input={"path": "feeds/a.json"},
                **{"as": "sub"},
            ),
        ),
    )
    new_parent_spec = ProcedureSpec(
        procedure="sec.parent_retry",
        output={"capture": "capture<sec.raw_source>"},
        description="parent v2",
        steps=(
            InvokeStep(
                invoke="sec.child_retry",
                input={"path": "feeds/b.json"},
                **{"as": "sub"},
            ),
        ),
        returns=ReturnFrom(**{"from": "sub"}),
    )

    shared_cache: dict[str, Any] = {}
    orig_readiness = cx._client.procedure_readiness
    fail_once = {"remaining": 1}

    def flaky_readiness(iid: str, name: str, **kwargs: Any) -> Any:
        if name == "sec.child_retry" and fail_once["remaining"] > 0:
            fail_once["remaining"] -= 1
            raise TimeoutError("transient child readiness timeout")
        return orig_readiness(iid, name, **kwargs)

    cx._client.procedure_readiness = flaky_readiness  # type: ignore[method-assign]
    try:
        # First call MUST fail closed with PipelineError and MUST NOT poison shared_cache!
        with pytest.raises(PipelineError, match="sec.child_retry"):
            _resolve_definition_slot_caps(cx, coord, old_parent_def, cache=shared_cache)
        assert "sec.child_retry" not in shared_cache

        # Retry succeeds and recovers exact qualified child slot capability for both traversals.
        old_caps = _resolve_definition_slot_caps(cx, coord, old_parent_def, cache=shared_cache)
        new_caps = _extract_new_slot_caps(cx, coord, new_parent_spec, cache=shared_cache)
        assert old_caps == {"sub.read_child": "workspace.file@1"}
        assert new_caps == {"sub.read_child": "workspace.file@1"}
    finally:
        cx._client.procedure_readiness = orig_readiness  # type: ignore[method-assign]
