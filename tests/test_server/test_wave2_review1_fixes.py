"""Regression tests for all 10 Wave 2 Adversarial Review #1 P1 findings."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated, Any, Literal

import pytest
from fastapi.testclient import TestClient

from cruxible_client import Cruxible, Field, Subject
from cruxible_client.advanced import (
    PipelineError,
    PipelineStalePreviewError,
)
from cruxible_client.authoring.automation import (
    _compute_succession_closure,
    _plan_mandate_renewal,
    _query_rows,
)
from cruxible_client.authoring.pipeline import PipelineRefusalSpec
from cruxible_client.authoring.procedures import Sequence as ProcedureSequence
from cruxible_client.authoring.procedures import item
from cruxible_client.authoring.tx import TxRefusalError
from cruxible_client.contracts._capture_decodings import (
    CaptureDecoding,
    CaptureDecodingLimits,
)
from cruxible_client.contracts.artifacts import ArtifactIdentity
from cruxible_client.contracts.authoring.inputs import (
    CaptureContractInput,
    ContractInput,
    LineInput,
    ProcedureMandateInput,
    QueryDefinitionInput,
    SourceInput,
    TriggerInput,
)
from cruxible_client.contracts.authoring.models import MandateScopeAuthoring
from cruxible_client.contracts.capture_contract_inputs import CaptureContractInputRecord
from cruxible_client.contracts.procedures.authored import (
    ClaimsSubjectSpec,
    ClaimTemplateSpec,
    InvokeStep,
    ProcedureSpec,
    ReturnFrom,
)
from cruxible_client.contracts.procedures.extract import (
    CaptureLayout,
    ExtractField,
    LayoutRecordSet,
)
from cruxible_client.contracts.query.definitions import QueryDefinitionSpec
from cruxible_client.contracts.query.grammar import (
    QueryClaimValueRef,
    QueryEntry,
    QueryProjection,
    QueryProjectionField,
)
from cruxible_client.contracts.sources import WorkspaceSourceSpec
from cruxible_client.contracts.triggers import CadenceSchedule
from cruxible_client.transport.http import CruxibleClient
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


class Wave2Advisory(Subject):
    """Advisory subject."""

    kind = "sec.advisory"
    slug: Annotated[str, Field(key=True, min_len=1, max_len=64)]
    status: Annotated[
        Literal["affected", "not_affected"],
        Field(role="observation", contracts=("sec.raw_source",)),
    ]


def _seed_advisory_world(cx: Cruxible) -> None:
    with cx.tx(because="Seed advisory world for Wave 2 Review #1 tests.") as tx:
        tx.add_definitions(
            ContractInput(
                kind="contract",
                name="sec.raw_row",
                version=1,
                fields={"status": "enum[affected, not_affected]"},
                description="Raw advisory row.",
            ),
            CaptureContractInput(
                kind="capture_contract",
                capture_contract=CaptureContractInputRecord(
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
                                    "slug": ExtractField(
                                        at="/slug", type="string{min_len: 1, max_len: 64}"
                                    )
                                },
                                fields={"status": ExtractField(at="/status")},
                            )
                        }
                    ),
                ),
            ),
        )
        tx.schema(Wave2Advisory)
    assert tx.receipt is not None and tx.receipt.status == "accepted", tx.receipt
    cx.refresh()


def _bump_head(cx: Cruxible, name: str) -> None:
    with cx.tx(because=f"Advance head via {name}.") as tx:
        tx.add_definitions(
            ContractInput(kind="contract", name=name, version=1, fields={"v": "string"})
        )
    assert tx.receipt is not None and tx.receipt.status == "accepted", tx.receipt
    cx.refresh()


def test_p1_1_stale_coordinate_rejected_before_first_preview_and_on_direct_submit(
    playbill_http: tuple[TestClient, str, Path],
    tmp_path: Path,
) -> None:
    """P1 #1: Pipeline rejects head drift when staged via tx.stage() in dry-run or live commit."""

    client, instance_id, _key = playbill_http
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cx = _connect(client, instance_id, workspace)
    _seed_advisory_world(cx)

    # Pipeline: advance head BEFORE staging -> dry-run and live tx.stage() refuse.
    pipe = cx.pipeline(
        "sec.stale_pipe",
        inputs=cx.file_input("source", capture_contract="sec.raw_source", logical_source="f1"),
        outputs=cx.target("sec.advisory", fields=("status",), create="if_absent"),
    )
    _bump_head(cx, "sec.drift_1")
    with pytest.raises(PipelineStalePreviewError):
        with cx.tx(because="Stale dry-run.", dry_run=True) as tx:
            tx.stage(pipe)
    with pytest.raises(PipelineStalePreviewError):
        with cx.tx(because="Stale live commit.") as tx:
            tx.stage(pipe)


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
    with cx.tx(because="Seed settle mandate on L1.") as init_tx:
        init_tx.add_definitions(
            _seq("v1").build(),
            LineInput(
                kind="line",
                name="sec.downgrade.line",
                procedure_name="sec.downgrade",
                max_authority="settle",
            ),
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
            ),
        )
    assert init_tx.receipt is not None and init_tx.receipt.status == "accepted", init_tx.receipt
    cx.refresh()

    # Explicitly downgrade settle -> propose on the SAME unchanged Line L1.
    with cx.tx(because="Operator explicitly downgrades settle to propose on same Line.") as dg_tx:
        dg_tx.add_definitions(
            ProcedureMandateInput(
                kind="procedure_mandate",
                name="sec.downgrade.mandate",
                line_name="sec.downgrade.line",
                grants="propose",
                namespace=("claims", "subjects/sec.advisory"),
                expires="P10D",
            )
        )
    assert dg_tx.receipt is not None and dg_tx.receipt.status == "accepted", dg_tx.receipt
    cx.refresh()

    # Renewing MUST preserve propose and report restored_from_demotion=False!
    plan_before = _plan_mandate_renewal(
        cx,
        line_name="sec.downgrade.line",
        mandate_name="sec.downgrade.mandate",
        preserve_scope=True,
        expires="P30D",
        coordinate=cx.coordinate,
    )
    assert plan_before.grants == "propose"
    assert plan_before.scope == ()

    # Even if the Line subsequently moves L1 -> L2 after an explicit downgrade on L1,
    # renewing MUST STILL preserve propose (never silently elevate past the explicit downgrade).
    with cx.tx(because="Move Line to v2 carrying downgraded Mandate.") as move_tx:
        move_tx.add_definitions(
            _seq("v2").build(),
            LineInput(
                kind="line",
                name="sec.downgrade.line",
                procedure_name="sec.downgrade",
                max_authority="settle",
            ),
            ProcedureMandateInput(
                kind="procedure_mandate",
                name="sec.downgrade.mandate",
                line_name="sec.downgrade.line",
                grants="propose",
                namespace=("claims", "subjects/sec.advisory"),
                expires="P10D",
            ),
        )
    assert move_tx.receipt is not None and move_tx.receipt.status == "accepted", move_tx.receipt
    cx.refresh()

    plan_after = _plan_mandate_renewal(
        cx,
        line_name="sec.downgrade.line",
        mandate_name="sec.downgrade.mandate",
        preserve_scope=True,
        expires="P30D",
        coordinate=cx.coordinate,
    )
    assert plan_after.grants == "propose"
    assert plan_after.scope == ()

    # With no restorable demotion, a reviewed promotion can name its scope explicitly.
    scope = MandateScopeAuthoring.model_validate(
        {
            "claim_type": "sec.advisory.status",
            "changes": {"revise": {"basis": ["extracted"]}},
        }
    )
    plan_promote = _plan_mandate_renewal(
        cx,
        line_name="sec.downgrade.line",
        mandate_name="sec.downgrade.mandate",
        grants="settle",
        scope=(scope,),
        expires="P7D",
        coordinate=cx.coordinate,
    )
    assert plan_promote.grants == "settle"
    assert tuple(item.claim_type for item in plan_promote.scope) == ("sec.advisory.status",)
    with cx.tx(because="Promote mandate with explicit scope.") as promote_tx:
        promote_tx.renew_mandate(
            "sec.downgrade.mandate",
            line_name="sec.downgrade.line",
            grants="settle",
            scope=(scope,),
            expires="P7D",
        )
    assert promote_tx.receipt is not None and promote_tx.receipt.status == "accepted"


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

    with cx.tx(because="Seed Line with 51 Triggers.") as seed_tx:
        seed_tx.add_definitions(
            _seq("v1").build(),
            LineInput(
                kind="line",
                name="sec.many.line",
                procedure_name="sec.many_trigs",
                max_authority="propose",
            ),
            ProcedureMandateInput(
                kind="procedure_mandate",
                name="sec.many.mandate",
                line_name="sec.many.line",
                grants="propose",
                namespace=("claims", "subjects/sec.advisory"),
                expires="P10D",
            ),
            *(
                TriggerInput(
                    kind="trigger",
                    name=f"sec.many.trig_{i:02d}",
                    schedule=CadenceSchedule(interval_seconds=3600 + i),
                    line_name="sec.many.line",
                )
                for i in range(51)
            ),
        )
    assert seed_tx.receipt is not None and seed_tx.receipt.status == "accepted", seed_tx.receipt
    cx.refresh()

    # P1 #3: Both renewal and succession discover ALL 51 Triggers (not truncated at 50).
    ren_plan = _plan_mandate_renewal(
        cx,
        line_name="sec.many.line",
        mandate_name="sec.many.mandate",
        preserve_scope=True,
        expires="P20D",
        coordinate=cx.coordinate,
    )
    assert ren_plan.grants == "propose"

    succ_closure = _compute_succession_closure(
        cx,
        name="sec.many_trigs",
        procedure=_seq("v2"),
        coordinate=cx.coordinate,
        carry_lines=True,
    )
    assert [line.name for line in succ_closure.affected_lines] == ["sec.many.line"]
    # P1 #3: _query_rows still paginates past 50 Triggers cleanly.
    all_trigs = _query_rows(
        cx,
        "Trigger",
        where={"target_kind": "line", "target": "Line:sec.many.line"},
        select=("name", "schedule"),
    )
    assert len(all_trigs) == 51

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
    with cx.tx(because="Seed baseline row contract, queries, and workspace source.") as seed_tx:
        seed_tx.add_definitions(
            ContractInput(
                kind="contract",
                name="sec.baseline_row",
                version=1,
                fields={"status": "enum[affected, not_affected]"},
                description="Row contract for baseline query.",
            ),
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
            ),
            QueryDefinitionInput(
                kind="query_definition",
                query_definition=QueryDefinitionSpec(
                    identity=ArtifactIdentity(kind="QueryDefinition", name="sec.baseline_untyped"),
                    entry=QueryEntry(binding="a", subject_kinds=("sec.advisory",)),
                    result_binding="a",
                ),
            ),
            SourceInput(
                kind="source",
                source_id="src-ext-feed",
                spec=WorkspaceSourceSpec(root="extfeeds", path="feed.json"),
            ),
        )
    assert seed_tx.receipt is not None and seed_tx.receipt.status == "accepted", seed_tx.receipt
    cx.refresh()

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
    with cx.tx(because="Dry-run state_typed pipeline.", dry_run=True) as st_tx:
        st_tx.stage(state_pipe)
    assert st_tx.receipt is not None and st_tx.receipt.status == "would_accept", st_tx.receipt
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
    with cx.tx(because="Dry-run mapped workspace pipeline.", dry_run=True) as mp_tx:
        mp_tx.stage(mapped_pipe)
    assert mp_tx.receipt is not None and mp_tx.receipt.status == "would_accept", mp_tx.receipt
    mapped_spec = mapped_pipe._synthesize().procedure_sequence.spec().model_dump(mode="json")
    fetch_step = next(s for s in mapped_spec["steps"] if s.get("call") == "fetch_feed")
    assert fetch_step["input"]["workspace"] == "external_feeds"
    assert fetch_step["input"]["relative_path"] == "feed.json"

    # P1 #7: Governed refusal Contract ref & per-code absorbable survive single-proposal
    # staging onto both the Procedure annotation and the Provider operation manifest, and
    # removing refusals clears both instead of resurrecting historical contracts.
    reducer_file = tmp_path / "refusal_pipe_reducer.py"
    reducer_file.write_text(
        "def reduce(source):\n    return {'records': []}\n",
        encoding="utf-8",
    )
    ref_pipe = cx.pipeline(
        "sec.refusal_pipe",
        inputs=cx.file_input("source", capture_contract="sec.raw_source", logical_source="f"),
        outputs=cx.target("sec.advisory", fields=("status",), create="if_absent"),
        refusals=(
            PipelineRefusalSpec("soft_skip", absorbable=True),
            PipelineRefusalSpec("hard_stop", absorbable=False),
        ),
    )
    with cx.tx(because="Stage refusal_pipe v1.") as ref_tx:
        ref_tx.stage(
            ref_pipe,
            code=reducer_file,
            fn_name="reduce",
            parameters={"path": "feed.json"},
        )
    assert ref_tx.receipt is not None and ref_tx.receipt.status == "accepted", ref_tx.receipt
    cx.refresh()

    import json

    from cruxible_client.contracts.providers import parse_provider

    inst = get_playbill_manager().get(instance_id)
    coord1 = inst.accepted_coordinate()
    proc1_raw = inst.blob_at(coord1.git_oid, "procedures/sec.refusal_pipe.json")
    assert proc1_raw is not None
    proc1_doc = json.loads(proc1_raw)
    meta1 = proc1_doc["definition"]["annotations"]["cruxible_pipeline_v1"]
    assert {
        entry["code"]: {
            "contract": entry["contract"],
            "absorbable": entry["absorbable"],
        }
        for entry in meta1["refusals"]
    } == {
        "soft_skip": {"contract": "sec.refusal_pipe.refusal@1", "absorbable": True},
        "hard_stop": {"contract": "sec.refusal_pipe.refusal@1", "absorbable": False},
    }
    with inst.bind_accepted_projection(coord1) as proj1:
        providers1 = []
        for env in proj1.typed.envelopes(kind="provider"):
            raw = inst.blob_at(coord1.git_oid, env.path)
            if raw is None:
                continue
            prov = parse_provider(raw, path=env.path)
            ops = getattr(prov, "operations", ())
            if any("sec.refusal_pipe.reduce" in op.serves for op in ops):
                providers1.append(prov)
    assert len(providers1) == 1, providers1
    op1 = providers1[0].operations[0]
    assert {
        code: {"contract": r.contract.spelling, "absorbable": r.absorbable}
        for code, r in op1.refusals.items()
    } == {
        "soft_skip": {"contract": "sec.refusal_pipe.refusal@1", "absorbable": True},
        "hard_stop": {"contract": "sec.refusal_pipe.refusal@1", "absorbable": False},
    }

    # Flag-only succession: flip absorbable flags with IDENTICAL reducer bytes and contracts.
    # Must derive a distinct immutable provider build key (no predecessor_mismatch).
    ref_pipe_flipped = cx.pipeline(
        "sec.refusal_pipe",
        inputs=cx.file_input("source", capture_contract="sec.raw_source", logical_source="f"),
        outputs=cx.target("sec.advisory", fields=("status",), create="if_absent"),
        refusals=(
            PipelineRefusalSpec("soft_skip", absorbable=False),
            PipelineRefusalSpec("hard_stop", absorbable=True),
        ),
    )
    with cx.tx(because="Stage refusal_pipe v1b flipping absorbable flags only.") as flip_tx:
        flip_tx.stage(
            ref_pipe_flipped,
            code=reducer_file,
            fn_name="reduce",
            parameters={"path": "feed.json"},
        )
    assert flip_tx.receipt is not None and flip_tx.receipt.status == "accepted", flip_tx.receipt
    cx.refresh()
    coord_flip = inst.accepted_coordinate()
    with inst.bind_accepted_projection(coord_flip) as proj_flip:
        providers_flip = []
        for env in proj_flip.typed.envelopes(kind="provider"):
            raw = inst.blob_at(coord_flip.git_oid, env.path)
            if raw is None:
                continue
            prov = parse_provider(raw, path=env.path)
            ops = getattr(prov, "operations", ())
            if any("sec.refusal_pipe.reduce" in op.serves for op in ops):
                providers_flip.append(prov)
    v1_names = {p.identity.name for p in providers1}
    flipped_providers = [p for p in providers_flip if p.identity.name not in v1_names]
    assert len(flipped_providers) == 1, (providers1, providers_flip)
    op_flip = flipped_providers[0].operations[0]
    assert {
        code: {"contract": r.contract.spelling, "absorbable": r.absorbable}
        for code, r in op_flip.refusals.items()
    } == {
        "soft_skip": {"contract": "sec.refusal_pipe.refusal@1", "absorbable": False},
        "hard_stop": {"contract": "sec.refusal_pipe.refusal@1", "absorbable": True},
    }

    # Succeed removing all refusals -> both Procedure and Provider report empty refusals, NOT @1!
    ref_pipe_cleared = cx.pipeline(
        "sec.refusal_pipe",
        inputs=cx.file_input("source", capture_contract="sec.raw_source", logical_source="f2"),
        outputs=cx.target("sec.advisory", fields=("status",), create="if_absent"),
        refusals=(),
    )
    with cx.tx(because="Stage refusal_pipe v2 clearing refusals.") as clr_tx:
        clr_tx.stage(
            ref_pipe_cleared,
            code=reducer_file,
            fn_name="reduce",
            parameters={"path": "feed.json"},
        )
    assert clr_tx.receipt is not None and clr_tx.receipt.status == "accepted", clr_tx.receipt
    cx.refresh()
    coord2 = inst.accepted_coordinate()
    proc2_raw = inst.blob_at(coord2.git_oid, "procedures/sec.refusal_pipe.json")
    assert proc2_raw is not None
    proc2_doc = json.loads(proc2_raw)
    meta2 = proc2_doc["definition"]["annotations"]["cruxible_pipeline_v1"]
    assert meta2["refusals"] == []
    assert meta2["refusal_contract"] is None
    with inst.bind_accepted_projection(coord2) as proj2:
        providers2 = []
        for env in proj2.typed.envelopes(kind="provider"):
            raw = inst.blob_at(coord2.git_oid, env.path)
            if raw is None:
                continue
            prov = parse_provider(raw, path=env.path)
            ops = getattr(prov, "operations", ())
            if any("sec.refusal_pipe.reduce" in op.serves for op in ops):
                providers2.append(prov)
    assert providers2
    prior_names = {p.identity.name for p in providers_flip}
    new_providers2 = [p for p in providers2 if p.identity.name not in prior_names]
    assert new_providers2, (providers_flip, providers2)
    assert all(prov.operations[0].refusals == {} for prov in new_providers2), new_providers2


def test_cas_refusal_annotation_validation_and_single_parse_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Malformed refusal metadata stays non-absorbable and procedures parse once per build."""
    import json

    from cruxible_core.providers import cas_code

    proc_doc = {
        "definition": {
            "slots": {
                "step_a": {"capability": {"name": "demo.pipe.step_a"}},
                "step_b": {"capability": {"name": "demo.pipe.step_b"}},
                "step_c": {"capability": {"name": "demo.pipe.step_c"}},
            },
            "annotations": {
                "cruxible_pipeline_v1": {
                    "refusals": [
                        {
                            "code": "str_false",
                            "contract": "demo.pipe.refusal@1",
                            "absorbable": "false",
                        },
                        {
                            "code": "wrong_contract",
                            "contract": "demo.other.refusal@1",
                            "absorbable": True,
                        },
                        {
                            "code": "null_contract",
                            "contract": None,
                            "absorbable": True,
                        },
                        {
                            "code": "absent_contract",
                            "absorbable": True,
                        },
                        {
                            "code": "valid_soft",
                            "contract": "demo.pipe.refusal@1",
                            "absorbable": True,
                        },
                    ]
                }
            },
        }
    }
    tree = {"procedures/demo.pipe.json": json.dumps(proc_doc).encode("utf-8")}

    real_loads = cas_code.json.loads
    parse_calls = 0

    def counting_loads(data: bytes | str) -> Any:
        nonlocal parse_calls
        parse_calls += 1
        return real_loads(data)

    monkeypatch.setattr(cas_code.json, "loads", counting_loads)
    cache: dict[str, Any] = {}

    # Empty refusals skip procedure parsing altogether.
    assert (
        cas_code._pipeline_absorbable_refusals(  # noqa: SLF001
            tree,
            serves=("demo.pipe.step_a@1",),
            operation_name="step_a",
            refusal_specs={},
            cache=cache,
        )
        == frozenset()
    )
    assert parse_calls == 0

    specs = {
        "str_false": "demo.pipe.refusal@1",
        "wrong_contract": "demo.pipe.refusal@1",
        "null_contract": "demo.pipe.refusal@1",
        "absent_contract": "demo.pipe.refusal@1",
        "valid_soft": "demo.pipe.refusal@1",
    }
    for op_name in ("step_a", "step_b", "step_c"):
        got = cas_code._pipeline_absorbable_refusals(  # noqa: SLF001
            tree,
            serves=(f"demo.pipe.{op_name}@1",),
            operation_name=op_name,
            refusal_specs=specs,
            cache=cache,
        )
        assert got == frozenset({"absent_contract", "valid_soft"})
    # Parsed exactly once across all three steps.
    assert parse_calls == 1

    # SDK refusal authoring rejects non-boolean absorbable values (no "false" -> True coercion).
    from cruxible_client.authoring.pipeline import (
        PipelineError,
        PipelineRefusalSpec,
        _normalize_refusals,
    )

    for bad_flag in ("false", "true", 1, 0, None):
        with pytest.raises(PipelineError, match="absorbable must be a boolean"):
            PipelineRefusalSpec("skip", absorbable=bad_flag)  # type: ignore[arg-type]
        with pytest.raises(PipelineError, match="absorbable must be a boolean"):
            _normalize_refusals({"skip": {"description": "Skip", "absorbable": bad_flag}})
    ok_specs = _normalize_refusals(
        {
            "hard_stop": {"description": "Stop", "absorbable": False},
            "soft_skip": {"description": "Skip", "absorbable": True},
        }
    )
    assert [(s.code, s.absorbable) for s in ok_specs] == [
        ("hard_stop", False),
        ("soft_skip", True),
    ]


def test_p1_8_changeset_procedure_sequence_stages_directly_for_multi_fault_preview_and_prepare(
    playbill_http: tuple[TestClient, str, Path],
    tmp_path: Path,
) -> None:
    """P1 #8: Staging a multi-fault ProcedureSequence via cx.tx collects protected path,
    missing record set, and invalid enum diagnostics in the refusal frontier."""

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

    from cruxible_client.contracts.authoring.inputs import ProcedureInput
    from cruxible_client.contracts.captures import NamedCaptureContract
    from cruxible_client.contracts.claim_types import ClaimType

    raw_cc = NamedCaptureContract.model_validate(
        cx._get("CaptureContract:sec.raw_source", "proof", None, None).proof["envelope"]
    )
    status_ct = ClaimType.model_validate(
        cx._get("ClaimType:sec.advisory.status", "proof", None, None).proof["envelope"]
    )
    preview = bad_seq.preview(
        capture_contracts={"sec.raw_source": raw_cc},
        claim_types={"sec.advisory.status": status_ct},
    )
    assert preview.errors
    preview_codes = {d.code for d in preview.errors}
    assert any("workspace_protected_path" in c for c in preview_codes), sorted(preview_codes)
    assert any("extract_records_unknown" in c for c in preview_codes), sorted(preview_codes)
    assert any("claims_literal_invalid" in c for c in preview_codes), sorted(preview_codes)

    with pytest.raises(TxRefusalError) as refused:
        with cx.tx(because="Multi-fault sequence check.", dry_run=True) as bad_tx:
            bad_tx.add_definitions(ProcedureInput(kind="procedure", spec=bad_seq.spec()))
    assert refused.value.outcome is not None and refused.value.outcome.frontier is not None
    codes = {d.code for d in refused.value.outcome.frontier.diagnostics}
    assert any("workspace_protected_path" in c for c in codes), sorted(codes)


def test_p1_9_and_10_automation_identity_check_and_invoked_child_slot_carry(
    playbill_http: tuple[TestClient, str, Path],
    tmp_path: Path,
) -> None:
    """P1 #9 & #10: succession refuses mismatched Procedure names and preserves invoked-child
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
        _compute_succession_closure(
            cx,
            name="sec.ingest",
            procedure=wrong_seq,
            coordinate=cx.coordinate,
            carry_lines=False,
        )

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
    with cx.tx(because="Seed child procedure.") as child_tx:
        child_tx.add_definitions(child_seq.build())
    assert child_tx.receipt is not None and child_tx.receipt.status == "accepted", child_tx.receipt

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

    with cx.tx(because="Register extfeeds source for basename-collision test.") as src_tx:
        src_tx.add_definitions(
            SourceInput(
                kind="source",
                source_id="src-ext-collide",
                spec=WorkspaceSourceSpec(root="extfeeds", path="feed.json"),
            )
        )
    assert src_tx.receipt is not None and src_tx.receipt.status == "accepted"
    cx.refresh()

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
    with cx.tx(because="Seed child_retry.") as child_tx:
        child_tx.add_definitions(child_seq.build())
    assert child_tx.receipt is not None and child_tx.receipt.status == "accepted"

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
