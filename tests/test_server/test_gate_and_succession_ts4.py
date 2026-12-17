"""Tests for unified cx.pipeline, tx.stage(), and single-transaction succession (T-S4)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, ClassVar, Literal

import pytest
from fastapi.testclient import TestClient

from cruxible_client import Cruxible, Field, Subject
from cruxible_client.authoring.pipeline import compile_pipeline_definitions
from cruxible_client.contracts.authoring.inputs import (
    CaptureContractInput,
    LineInput,
    ProcedureMandateInput,
)
from cruxible_client.contracts.capture_contract_inputs import CaptureContractInputRecord
from cruxible_client.contracts.procedure_mandates import ProcedureMandate
from cruxible_client.contracts.procedures.authored import ClaimsSubjectSpec, ClaimTemplateSpec
from cruxible_client.contracts.procedures.line_specs import LineSpec, line_spec_digest
from cruxible_client.transport.http import CruxibleClient
from cruxible_core.runtime.playbill_manager import get_playbill_manager


class Waiver(Subject):
    kind: ClassVar[str] = "sec.waiver"
    status: Literal["active", "expired"]


class Advisory(Subject):
    kind: ClassVar[str] = "sec.advisory"
    status: Annotated[
        Literal["affected", "not_affected"], Field(permitted_roles=("normative", "observation"))
    ]
    note: Annotated[str | None, Field(permitted_roles=("normative", "observation"))] = None


class Tick(Subject):
    kind: ClassVar[str] = "sec.tick"
    checked: Annotated[bool, Field(permitted_roles=("normative", "observation"))]


def _make_sdk(client: TestClient, instance_id: str, workspace: Path) -> Cruxible:
    transport = CruxibleClient(base_url="http://testserver")
    transport._client._client = client  # type: ignore[attr-defined]  # noqa: SLF001
    workspace.mkdir(parents=True, exist_ok=True)
    return Cruxible._from_client(  # noqa: SLF001
        transport,
        instance_id=instance_id,
        workspace=workspace,
        clock=lambda: datetime(2026, 10, 5, 12, tzinfo=UTC),
    )


def _gen_seq(instance_id: str) -> int:
    instance = get_playbill_manager().get(instance_id)
    with instance.accepted_history_reader() as history:
        return int(history.sequence)


def test_tx_stage_rejects_non_pipeline_draft(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    client, instance_id, _key = playbill_http
    cx = _make_sdk(client, instance_id, tmp_path / "ws")

    assert not hasattr(cx, "gate")
    with pytest.raises(TypeError, match=r"Pipeline"):
        with cx.tx(because="Reject invalid stage object") as tx:
            assert not hasattr(tx, "gate")
            tx.stage(object())


def test_tx_stage_registers_and_succeeds_in_one_atomic_transaction(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    client, instance_id, _key = playbill_http
    workspace = tmp_path / "ws"
    cx = _make_sdk(client, instance_id, workspace)

    with cx.tx(because="Seed feed contract and pipeline vocabulary") as seed:
        seed.add_definitions(
            CaptureContractInput(
                kind="capture_contract",
                capture_contract=CaptureContractInputRecord(
                    name="sec.feed",
                    shape="http_response",
                    grade="observed",
                ),
            )
        )
        seed.schema(Waiver, Advisory, Tick)
    assert seed.receipt is not None and seed.receipt.status == "accepted"

    feed_input = cx.file_input(
        "feed",
        capture_contract="sec.feed",
        logical_source="sec.feed",
        path="feeds/advisories.json",
    )
    waivers_input = cx.state_input(
        "waivers",
        claim_type="sec.waiver.status",
        subject_kind="sec.waiver",
        all=1000,
    )

    pipe_v1 = cx.pipeline(
        "sec.triage",
        inputs=[feed_input, waivers_input],
        outputs=Advisory.emit(cx),
        refusals={"ambiguous_waiver": "Conflicting waivers."},
        description="Triage advisories v1.",
    )

    gen_before = _gen_seq(instance_id)
    with cx.tx(because="Register sec.triage pipeline v1") as reg_tx:
        reg_tx.stage(pipe_v1)
    assert reg_tx.receipt is not None
    assert reg_tx.receipt.status == "accepted"
    assert reg_tx.receipt.pipelines == ("sec.triage",)
    assert "pipelines=sec.triage" in reg_tx.receipt.summary()
    assert _gen_seq(instance_id) == gen_before + 1

    proc_v1 = cx._get("Procedure:sec.triage", "proof", None, None)  # noqa: SLF001
    assert proc_v1.proof is not None
    v1_digest = proc_v1.proof["artifact_digest"]

    # Succeed pipeline v1 -> v2 (adding Tick output) in ONE atomic transaction.
    pipe_v2 = cx.pipeline(
        "sec.triage",
        inputs=[feed_input, waivers_input],
        outputs={"advisories": Advisory.emit(cx), "ticks": Tick.emit(cx)},
        refusals={"ambiguous_waiver": "Conflicting waivers."},
        description="Triage advisories v2 with tick emission.",
    )

    gen_v1 = _gen_seq(instance_id)
    with cx.tx(because="Succeed sec.triage pipeline to v2") as succ_tx:
        succ_tx.stage(pipe_v2)
    assert succ_tx.receipt is not None
    assert succ_tx.receipt.status == "accepted"
    assert succ_tx.receipt.pipelines == ("sec.triage",)
    assert _gen_seq(instance_id) == gen_v1 + 1

    proc_v2 = cx._get("Procedure:sec.triage", "proof", None, None)  # noqa: SLF001
    assert proc_v2.proof is not None
    assert proc_v2.proof["artifact_digest"] != v1_digest


def test_tx_stage_registers_new_line_parameters_and_mandate_definitions(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    client, instance_id, _key = playbill_http
    cx = _make_sdk(client, instance_id, tmp_path / "ws")

    with cx.tx(because="Seed feed contract and Advisory vocabulary") as seed:
        seed.add_definitions(
            CaptureContractInput(
                kind="capture_contract",
                capture_contract=CaptureContractInputRecord(
                    name="sec.feed",
                    shape="http_response",
                    grade="observed",
                ),
            )
        )
        seed.schema(Advisory)

    pipe = cx.pipeline(
        "sec.triage_param",
        inputs=[
            cx.file_input(
                "feed",
                capture_contract="sec.feed",
                logical_source="sec.feed",
                path_param="archive",
            )
        ],
        outputs=Advisory.emit(cx),
    )

    name, members = compile_pipeline_definitions(
        cx,
        pipe,
        provider="triage_prov/1.0.0",
        operation="reduce",
        parameters={"archive": "feeds/tick_01.json"},
        mandate="settle",
        expires="P30D",
    )
    assert name == "sec.triage_param"
    line_inputs = [m for m in members if isinstance(m, LineInput)]
    mandate_inputs = [m for m in members if isinstance(m, ProcedureMandateInput)]
    assert len(line_inputs) == 1
    assert line_inputs[0].bindings["reduce"] == "triage_prov/1.0.0#reduce"
    assert line_inputs[0].parameters == {"archive": "feeds/tick_01.json"}
    assert len(mandate_inputs) == 1
    assert mandate_inputs[0].grants == "settle"


def test_single_tx_pipeline_succession_renews_settle_mandate_without_demotion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T-S4: Procedure succession + Line carry + settle Mandate renewal land in ONE proposal."""
    from cruxible_client.authoring.procedures import Sequence as ProcedureSequence
    from cruxible_client.authoring.procedures import item
    from tests.test_server.test_automation_succession_f53 import (
        _approve_and_activate,
        _bootstrap_independent_instance,
        _seed_automation_world,
    )

    gen, _client, instance_id, reviewer_key, cx = _bootstrap_independent_instance(
        tmp_path, monkeypatch
    )
    try:
        _seed_automation_world(cx, reviewer_key)

        line_before_proof = cx._get("Line:sec.ingest.line", "proof", None, None).proof  # noqa: SLF001
        assert isinstance(line_before_proof, dict)
        old_line_digest = line_spec_digest(
            LineSpec.model_validate(line_before_proof["envelope"])
        ).tagged

        seq_v2 = ProcedureSequence(
            "sec.ingest",
            slots={"read_file": {"capability": "workspace.file@1"}},
            description="Ingest from feed.v2 with atomic settle mandate renewal.",
        )
        fetched = seq_v2.call(
            "fetch",
            slot="read_file",
            input={"relative_path": "feeds/v2.json", "logical_source": "feed.v2"},
            captures={"capture": "sec.raw_source"},
        )
        rows = seq_v2.extract("rows", capture=fetched["capture"], records="items")
        seq_v2.claims(
            (ClaimTemplateSpec(type="sec.advisory.status", value=item("fields", "status")),),
            for_each=rows["records"],
            subject=ClaimsSubjectSpec(
                kind="sec.advisory",
                key={"slug": item("key", "slug")},
                create="if_absent",
            ),
        )

        gen_before = _gen_seq(instance_id)
        with cx.tx(
            because="T-S4 single-proposal pipeline succession with renewed settle mandate.",
            accept="never",
        ) as succ_tx:
            succ_tx.add_definitions(
                seq_v2.build(),
                LineInput(
                    kind="line",
                    name="sec.ingest.line",
                    procedure_name="sec.ingest",
                    max_authority="settle",
                ),
            )
            succ_tx.renew_mandate(
                "sec.ingest.mandate",
                line_name="sec.ingest.line",
                expires="P30D",
            )
        assert succ_tx.receipt is not None and succ_tx.receipt.proposal_id is not None
        _approve_and_activate(cx, reviewer_key, succ_tx.receipt.proposal_id)
        assert _gen_seq(instance_id) == gen_before + 1

        line_after_proof = cx._get("Line:sec.ingest.line", "proof", None, None).proof  # noqa: SLF001
        assert isinstance(line_after_proof, dict)
        new_line_digest = line_spec_digest(
            LineSpec.model_validate(line_after_proof["envelope"])
        ).tagged
        assert new_line_digest != old_line_digest

        mandate_after_proof = cx._get(  # noqa: SLF001
            "ProcedureMandate:sec.ingest.mandate", "proof", None, None
        ).proof
        assert isinstance(mandate_after_proof, dict)
        mandate_after = ProcedureMandate.model_validate(mandate_after_proof["envelope"])
        assert mandate_after.grants == "settle"
        assert mandate_after.line.artifact_digest == new_line_digest
        assert mandate_after.lifecycle.predecessor_digest is not None
        assert [s.claim_type.target.name for s in mandate_after.scope] == ["sec.advisory.status"]
        assert mandate_after.subject_creation == ("sec.advisory",)
        assert mandate_after.expires_at - mandate_after.valid_from == timedelta(days=30)

        class SeededAdvisory(Subject):
            kind: ClassVar[str] = "sec.advisory"
            key: ClassVar[tuple[str, ...]] = ("slug",)
            slug: str
            status: Literal["affected", "not_affected"]

        class ExtraFinding(Subject):
            kind: ClassVar[str] = "sec.extra_finding"
            key: ClassVar[tuple[str, ...]] = ("slug",)
            slug: str
            note: str

        with cx.tx(because="Register ExtraFinding vocabulary", accept="never") as ef_tx:
            ef_tx.schema(ExtraFinding)
        assert ef_tx.receipt is not None and ef_tx.receipt.proposal_id is not None
        _approve_and_activate(cx, reviewer_key, ef_tx.receipt.proposal_id)

        feed_input = cx.file_input(
            "feed",
            capture_contract="sec.raw_source",
            logical_source="feed.v3",
            path="feeds/v3.json",
        )
        pipe_v3 = cx.pipeline(
            "sec.ingest",
            inputs=[feed_input],
            outputs=SeededAdvisory.emit(cx),
            description="Pipeline v3 succession.",
        )

        name, members = compile_pipeline_definitions(
            cx,
            pipe_v3,
            bindings={"reduce": "triage_prov/2.0.0#reduce"},
            renew_mandate=True,
            expires="P45D",
        )
        assert name == "sec.ingest"
        line_inputs = [m for m in members if isinstance(m, LineInput)]
        mandate_inputs = [m for m in members if isinstance(m, ProcedureMandateInput)]
        assert len(line_inputs) == 1
        assert line_inputs[0].name == "sec.ingest.line"
        assert line_inputs[0].bindings["reduce"] == "triage_prov/2.0.0#reduce"
        assert len(mandate_inputs) == 1
        assert mandate_inputs[0].name == "sec.ingest.mandate"
        assert mandate_inputs[0].grants == "settle"

        # Renewing a settle Mandate on a successor pipeline that adds a new
        # output kind/predicate must NOT silently widen scope or subject_creation.
        pipe_v4 = cx.pipeline(
            "sec.ingest",
            inputs=[feed_input],
            outputs={
                "advisory": SeededAdvisory.emit(cx),
                "extra_finding": ExtraFinding.emit(cx, role="normative"),
            },
            description="Pipeline v4 adding an extra output.",
        )

        # Renewing a settle Mandate on a successor pipeline that adds a new
        # output kind/predicate must NOT silently widen scope or subject_creation:
        # default scope="preserve" fails fast client-side naming the missing ClaimType,
        # while explicit scope="from_pipeline" compiles the full predicate list for approval.
        from cruxible_client.advanced import PipelineError

        with pytest.raises(PipelineError, match=r"sec\.extra_finding\.note"):
            compile_pipeline_definitions(
                cx,
                pipe_v4,
                bindings={"reduce": "triage_prov/2.0.0#reduce"},
                renew_mandate=True,
                expires="P45D",
            )
        _n4, members_v4 = compile_pipeline_definitions(
            cx,
            pipe_v4,
            bindings={"reduce": "triage_prov/2.0.0#reduce"},
            renew_mandate=True,
            scope="from_pipeline",
            expires="P45D",
        )
        m_v4 = [m for m in members_v4 if isinstance(m, ProcedureMandateInput)]
        assert len(m_v4) == 1
        assert [s.claim_type for s in (m_v4[0].scope or ())] == [
            "sec.advisory.status",
            "sec.extra_finding.note",
        ]
        assert m_v4[0].subject_creation == ("sec.advisory",)

        # P1#4: mandate="none" on succession retires an existing settle Mandate (no propose leak).
        _n_none, members_none = compile_pipeline_definitions(
            cx,
            pipe_v3,
            bindings={"reduce": "triage_prov/2.0.0#reduce"},
            mandate="none",
        )
        m_none = [m for m in members_none if isinstance(m, ProcedureMandateInput)]
        assert len(m_none) == 1
        assert m_none[0].retire is True

        # P2#6: succession preserves schedule= and trigger_name= instead of silently dropping them.
        # Renewing the active settle Mandate requires explicit expires= / expires_at=.
        from cruxible_client.advanced import PipelineError
        from cruxible_client.contracts.authoring.inputs import TriggerInput
        from cruxible_client.contracts.triggers import CadenceSchedule

        sched = CadenceSchedule(interval_seconds=3600)
        with pytest.raises(PipelineError, match=r"expires=.*expires_at="):
            compile_pipeline_definitions(
                cx,
                pipe_v3,
                bindings={"reduce": "triage_prov/2.0.0#reduce"},
                renew_mandate=True,
                schedule=sched,
                trigger_name="sec.ingest.hourly",
            )
        _n_sched, members_sched = compile_pipeline_definitions(
            cx,
            pipe_v3,
            bindings={"reduce": "triage_prov/2.0.0#reduce"},
            expires="P30D",
            schedule=sched,
            trigger_name="sec.ingest.hourly",
        )
        trigs = [m for m in members_sched if isinstance(m, TriggerInput)]
        assert len(trigs) == 1
        assert trigs[0].name == "sec.ingest.hourly"
        assert trigs[0].line_name == "sec.ingest.line"

        # Explicit expires_at= works for settle renewal on pipeline succession too.
        fixed_expiry = datetime(2028, 6, 1, tzinfo=UTC)
        _n_exp_at, members_exp_at = compile_pipeline_definitions(
            cx,
            pipe_v3,
            bindings={"reduce": "triage_prov/2.0.0#reduce"},
            renew_mandate=True,
            expires_at=fixed_expiry,
        )
        m_exp_at = [m for m in members_exp_at if isinstance(m, ProcedureMandateInput)]
        assert len(m_exp_at) == 1
        assert m_exp_at[0].expires_at == fixed_expiry
        assert m_exp_at[0].expires is None

        # Passing renew_mandate=False demotes to propose without requiring expires=.
        _n_demote, members_demote = compile_pipeline_definitions(
            cx,
            pipe_v3,
            bindings={"reduce": "triage_prov/2.0.0#reduce"},
            renew_mandate=False,
        )
        m_demote = [m for m in members_demote if isinstance(m, ProcedureMandateInput)]
        assert len(m_demote) == 1
        assert m_demote[0].grants == "propose"

        # P2#6: unknown line_name= rejected; carry_lines=False with line options rejected.
        with pytest.raises(PipelineError, match="not bound to pipeline"):
            compile_pipeline_definitions(cx, pipe_v3, line_name="missing.line")
        with pytest.raises(PipelineError, match="carry_lines=False"):
            compile_pipeline_definitions(
                cx, pipe_v3, carry_lines=False, parameters={"archive": "x.json"}
            )

        # Add a second Line ("sec.ingest.test") with a propose Mandate so we verify:
        # (a) line_name= scopes bindings/parameters/mandate ONLY to the targeted Line, and
        # (b) mandate="none" retires BOTH settle (checked above) and propose Mandates!
        prod_line = LineSpec.model_validate(line_after_proof["envelope"])
        with cx.tx(because="Add second line sec.ingest.test", accept="never") as add_line_tx:
            add_line_tx.add_definitions(
                LineInput(
                    kind="line",
                    name="sec.ingest.test",
                    procedure_name="sec.ingest",
                    bindings={},
                    max_authority="propose",
                    parameters={},
                ),
                ProcedureMandateInput(
                    kind="procedure_mandate",
                    name="sec.ingest.test.mandate",
                    line_name="sec.ingest.test",
                    grants="propose",
                    namespace=("claims", "subjects/sec.advisory"),
                    expires="P14D",
                ),
            )
        assert add_line_tx.receipt is not None and add_line_tx.receipt.proposal_id is not None
        _approve_and_activate(cx, reviewer_key, add_line_tx.receipt.proposal_id)

        pipe_v5 = cx.pipeline(
            "sec.ingest",
            inputs=[feed_input],
            outputs=SeededAdvisory.emit(cx),
            description="Pipeline v5 multi-line scoping check.",
        )
        # Passing overrides with 2 carried lines and no line_name= refuses (P2#3).
        from cruxible_client.contracts.procedures.line_specs import LineFindings

        for bad_kwargs in (
            {"parameters": {"env": "staging"}},
            {"mandate": "propose"},
            {"expires": "P7D"},
            {"bindings": {"reduce": "triage_prov/9.0.0#reduce"}},
            {"findings": LineFindings()},
        ):
            with pytest.raises(PipelineError, match="multiple carried lines"):
                compile_pipeline_definitions(cx, pipe_v5, **bad_kwargs)

        # P2#3: targeted propose successor Mandate honors explicit expires= override.
        _np, members_propose_exp = compile_pipeline_definitions(
            cx,
            pipe_v5,
            line_name="sec.ingest.test",
            mandate="propose",
            expires="P45D",
        )
        m_prop_map = {
            m.name: m for m in members_propose_exp if isinstance(m, ProcedureMandateInput)
        }
        assert m_prop_map["sec.ingest.test.mandate"].grants == "propose"
        assert m_prop_map["sec.ingest.test.mandate"].expires == "P45D"
        assert m_prop_map["sec.ingest.test.mandate"].valid_from is None

        # Targeting line_name="sec.ingest.test" applies overrides & mandate="none" ONLY to test.
        _n5, members_v5 = compile_pipeline_definitions(
            cx,
            pipe_v5,
            line_name="sec.ingest.test",
            bindings={"reduce": "triage_prov/9.0.0#reduce"},
            parameters={"env": "canary"},
            mandate="none",
        )
        lines_v5 = {m.name: m for m in members_v5 if isinstance(m, LineInput)}
        assert lines_v5["sec.ingest.test"].parameters == {"env": "canary"}
        assert lines_v5["sec.ingest.test"].bindings["reduce"] == "triage_prov/9.0.0#reduce"
        assert lines_v5["sec.ingest.line"].parameters == dict(prod_line.parameters)
        assert lines_v5["sec.ingest.line"].bindings.get("reduce") != "triage_prov/9.0.0#reduce"
        mandates_v5 = {m.name: m for m in members_v5 if isinstance(m, ProcedureMandateInput)}
        # Existing propose mandate on targeted test line is retired (P1#4 propose -> none).
        assert mandates_v5["sec.ingest.test.mandate"].retire is True
        # An untargeted sibling carries its mandate as propose until explicitly renewed.
        assert mandates_v5["sec.ingest.mandate"].retire is False
        assert mandates_v5["sec.ingest.mandate"].grants == "propose"

        # Verify live retirement using the exact ProcedureMandateInput emitted for BOTH
        # propose -> none and settle -> none transitions.
        with cx.tx(
            because="Retire propose and settle mandates via emitted inputs", accept="never"
        ) as ret_tx:
            ret_tx.add_definitions(
                mandates_v5["sec.ingest.test.mandate"],
                m_none[0],
            )
        assert ret_tx.receipt is not None and ret_tx.receipt.proposal_id is not None
        _approve_and_activate(cx, reviewer_key, ret_tx.receipt.proposal_id)
        for mname in ("sec.ingest.test.mandate", "sec.ingest.mandate"):
            retired_proof = cx._get(f"ProcedureMandate:{mname}", "proof", None, None).proof  # noqa: SLF001
            assert isinstance(retired_proof, dict)
            assert ProcedureMandate.model_validate(retired_proof["envelope"]).lifecycle.state == (
                "retired"
            )
    finally:
        for _ in gen:
            pass


def test_tx_stage_enforces_stale_preview_instance_binding_and_first_reg_options(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    """P1#2 + P2#6: tx.stage enforces stale-preview guard, instance check, and Line options."""
    from cruxible_client.advanced import PipelineError, PipelineStalePreviewError
    from cruxible_client.authoring.tx import TxRefusalError

    client, instance_id, _key = playbill_http
    cx = _make_sdk(client, instance_id, tmp_path / "ws")

    with cx.tx(because="Seed feed contract and Advisory vocabulary") as seed:
        seed.add_definitions(
            CaptureContractInput(
                kind="capture_contract",
                capture_contract=CaptureContractInputRecord(
                    name="sec.feed",
                    shape="http_response",
                    grade="observed",
                ),
            )
        )
        seed.schema(Advisory)

    feed = cx.file_input(
        "feed", capture_contract="sec.feed", logical_source="sec.feed", path="feeds/a.json"
    )
    draft_a = cx.pipeline(
        "sec.race", inputs=[feed], outputs=Advisory.emit(cx), description="Draft A"
    )
    draft_a.plan()

    # P2#6: first registration with mandate=/expires= but no code=/provider=/bindings= refuses.
    with pytest.raises(PipelineError, match="requires code=, provider=, or bindings="):
        with cx.tx(because="Reject silent drop of mandate") as bad_tx:
            bad_tx.stage(draft_a, mandate="settle", expires="P30D")

    # P1#2 (instance mismatch): draft bound to another instance_id refuses.
    other_cx = object.__new__(Cruxible)
    other_cx._client = cx._client  # noqa: SLF001
    other_cx._instance_id = "inst_other"  # noqa: SLF001
    with pytest.raises(PipelineError, match="cannot be staged on a transaction for instance"):
        compile_pipeline_definitions(other_cx, draft_a)

    # Stage draft_a while head is fresh, then accept draft_b BEFORE draft_a's tx commits!
    tx_a = cx.tx(because="Commit stale draft A after concurrent B")
    tx_a.stage(draft_a)

    draft_b = cx.pipeline(
        "sec.race", inputs=[feed], outputs=Advisory.emit(cx), description="Draft B"
    )
    with cx.tx(because="Accept concurrent draft B") as tx_b:
        tx_b.stage(draft_b)
    assert tx_b.receipt is not None and tx_b.receipt.status == "accepted"

    # Committing tx_a (staged before B landed) raises PipelineStalePreviewError!
    with pytest.raises(PipelineStalePreviewError):
        tx_a.commit()

    # Staging stale draft_a in a fresh tx also raises PipelineStalePreviewError!
    with pytest.raises(PipelineStalePreviewError):
        with cx.tx(because="Stage already-stale draft A") as tx_a2:
            tx_a2.stage(draft_a)

    # Server-side read_at guard also rejects direct stale /write overwriting Procedure:sec.race.
    stale_defs = compile_pipeline_definitions(
        cx,
        cx.pipeline("sec.race", inputs=[feed], outputs=Advisory.emit(cx), description="Draft C"),
    )[1]
    with pytest.raises(TxRefusalError) as race_exc:
        tx_raw = cx.tx(because="Stale at= procedure write", at=draft_a.coordinate)
        tx_raw.add_definitions(*stale_defs)
        tx_raw.commit()
    assert race_exc.value.error_code == "cruxible.write.slot_changed"

    # P2#1: _same_instance_session distinguishes Unix socket paths for same instance_id.
    from cruxible_client.authoring.pipeline import _same_instance_session
    from cruxible_client.transport.http import CruxibleClient

    sock_a = tmp_path / "a.sock"
    sock_b = tmp_path / "b.sock"
    sub_dir = tmp_path / "sub"
    sub_dir.mkdir()
    cx_sock_a = object.__new__(Cruxible)
    cx_sock_a._instance_id = "inst_same"  # noqa: SLF001
    cx_sock_a._client = CruxibleClient(socket_path=sock_a)  # noqa: SLF001
    cx_sock_b = object.__new__(Cruxible)
    cx_sock_b._instance_id = "inst_same"  # noqa: SLF001
    cx_sock_b._client = CruxibleClient(socket_path=sock_b)  # noqa: SLF001
    cx_sock_a_rel = object.__new__(Cruxible)
    cx_sock_a_rel._instance_id = "inst_same"  # noqa: SLF001
    cx_sock_a_rel._client = CruxibleClient(socket_path=sub_dir / ".." / "a.sock")  # noqa: SLF001
    try:
        assert _same_instance_session(cx_sock_a, cx_sock_b) is False
        assert _same_instance_session(cx_sock_a, cx_sock_a_rel) is True
    finally:
        cx_sock_a._client.close()  # noqa: SLF001
        cx_sock_b._client.close()  # noqa: SLF001
        cx_sock_a_rel._client.close()  # noqa: SLF001


def test_automation_definition_concurrent_races_refuse(
    playbill_http: tuple[TestClient, str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Astra R2 P1#1: concurrent automation definition races refuse across plan/submit/activate."""
    import cruxible_core.service.authoring.write_verbs as wv_mod
    from cruxible_client.authoring.tx import TxRefusalError
    from cruxible_client.contracts.errors import CruxibleError
    from cruxible_core.authoring.coordinator import AuthoringIntentCoordinator

    client, instance_id, _key = playbill_http
    cx = _make_sdk(client, instance_id, tmp_path / "ws")

    with cx.tx(because="Seed feed contract and Advisory vocabulary") as seed:
        seed.add_definitions(
            CaptureContractInput(
                kind="capture_contract",
                capture_contract=CaptureContractInputRecord(
                    name="sec.feed",
                    shape="http_response",
                    grade="observed",
                ),
            )
        )
        seed.schema(Advisory)

    feed = cx.file_input(
        "feed", capture_contract="sec.feed", logical_source="sec.feed", path="feeds/a.json"
    )
    first_a = cx.pipeline(
        "sec.concurrent", inputs=[feed], outputs=Advisory.emit(cx), description="First A"
    )
    first_b = cx.pipeline(
        "sec.concurrent", inputs=[feed], outputs=Advisory.emit(cx), description="First B"
    )
    defs_a = compile_pipeline_definitions(cx, first_a)[1]
    defs_b = compile_pipeline_definitions(cx, first_b)[1]

    # Case 1 (first-registration): commit B right after A finishes _Planner.build().
    orig_build = wv_mod._Planner.build  # noqa: SLF001
    injected = False

    def _build_then_race(self: object) -> object:
        nonlocal injected
        result = orig_build(self)
        if not injected and self.request.because == "Register A":  # type: ignore[attr-defined]
            injected = True
            tx_b = cx.tx(because="Register B first")
            tx_b.add_definitions(*defs_b)
            tx_b.commit()
        return result

    monkeypatch.setattr(wv_mod._Planner, "build", _build_then_race)  # noqa: SLF001
    with pytest.raises(TxRefusalError) as exc1:
        tx_a = cx.tx(because="Register A")
        tx_a.add_definitions(*defs_a)
        tx_a.commit()
    assert exc1.value.error_code == "cruxible.write.slot_changed"
    monkeypatch.setattr(wv_mod._Planner, "build", orig_build)  # noqa: SLF001

    got_first = cx._get("Procedure:sec.concurrent", "proof", None, None)  # noqa: SLF001
    assert "First B" in str(got_first.model_dump(mode="json"))

    # Case 2 (succession): commit B right after A creates its intent, inside coordinator.submit().
    succ_a = cx.pipeline(
        "sec.concurrent", inputs=[feed], outputs=Advisory.emit(cx), description="Succ A"
    )
    succ_b = cx.pipeline(
        "sec.concurrent", inputs=[feed], outputs=Advisory.emit(cx), description="Succ B"
    )
    sdefs_a = compile_pipeline_definitions(cx, succ_a)[1]
    sdefs_b = compile_pipeline_definitions(cx, succ_b)[1]

    orig_submit = AuthoringIntentCoordinator.submit
    injected_sub = False

    def _submit_then_race(
        self: AuthoringIntentCoordinator, intent_id: str, **kwargs: object
    ) -> object:
        nonlocal injected_sub
        if not injected_sub:
            injected_sub = True
            tx_sb = cx.tx(because="Succession B inside submit")
            tx_sb.add_definitions(*sdefs_b)
            tx_sb.commit()
        return orig_submit(self, intent_id, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(AuthoringIntentCoordinator, "submit", _submit_then_race)
    with pytest.raises(TxRefusalError) as exc2:
        tx_sa = cx.tx(because="Succession A")
        tx_sa.add_definitions(*sdefs_a)
        tx_sa.commit()
    assert exc2.value.error_code == "cruxible.write.slot_changed"
    monkeypatch.setattr(AuthoringIntentCoordinator, "submit", orig_submit)

    got_succ = cx._get("Procedure:sec.concurrent", "proof", None, None)  # noqa: SLF001
    assert "Succ B" in str(got_succ.model_dump(mode="json"))

    # Case 3 (deferred accept='never' activation): B lands after A's proposal is admitted.
    def_a = cx.pipeline(
        "sec.concurrent", inputs=[feed], outputs=Advisory.emit(cx), description="Deferred A"
    )
    def_b = cx.pipeline(
        "sec.concurrent", inputs=[feed], outputs=Advisory.emit(cx), description="Deferred B"
    )
    ddefs_a = compile_pipeline_definitions(cx, def_a)[1]
    ddefs_b = compile_pipeline_definitions(cx, def_b)[1]
    with cx.tx(because="Propose Deferred A", accept="never") as tx_da:
        tx_da.add_definitions(*ddefs_a)
    assert tx_da.receipt is not None and tx_da.receipt.proposal_id is not None
    with cx.tx(because="Accept Deferred B") as tx_db:
        tx_db.add_definitions(*ddefs_b)
    assert tx_db.receipt is not None and tx_db.receipt.status == "accepted"

    with pytest.raises(CruxibleError):
        cx._client.activate_proposal(instance_id, tx_da.receipt.proposal_id)  # noqa: SLF001
    got_def = cx._get("Procedure:sec.concurrent", "proof", None, None)  # noqa: SLF001
    assert "Deferred B" in str(got_def.model_dump(mode="json"))


def test_pipeline_auto_authors_missing_file_input_capture_contracts_and_checks_conflicts(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    """D1: missing file_input CaptureContracts synthesize as foreign_span/observed."""
    from cruxible_client.authoring.pipeline import PipelineError

    client, instance_id, _key = playbill_http
    cx = _make_sdk(client, instance_id, tmp_path / "ws")

    with cx.tx(because="Seed vocabulary only") as seed:
        seed.schema(Waiver, Advisory, Tick)
    assert seed.receipt is not None and seed.receipt.status == "accepted"

    # Two file_inputs sharing one missing CaptureContract deduplicate and auto-author.
    feed_a = cx.file_input(
        "feed_a",
        capture_contract="sec.auto_feed",
        logical_source="sec.feed_a",
        path="feeds/a.json",
    )
    feed_b = cx.file_input(
        "feed_b",
        capture_contract="sec.auto_feed",
        logical_source="sec.feed_b",
        path="feeds/b.json",
    )
    pipe = cx.pipeline(
        "sec.auto_triage",
        inputs=[feed_a, feed_b],
        outputs=Advisory.emit(cx),
        description="Auto-author missing file_input contract.",
    )
    plan = pipe.plan()
    assert plan.created_artifacts.count("CaptureContract:sec.auto_feed") == 1
    with cx.tx(because="Stage pipeline without pre-authoring file_input contract") as tx:
        tx.stage(pipe)
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    got = cx._get("CaptureContract:sec.auto_feed", "proof", None, None).proof  # noqa: SLF001
    assert isinstance(got, dict)
    env = got["envelope"]
    assert env["shape"] == "foreign_span"
    assert env["epistemic_grade"] == "observed"

    # Re-planning after acceptance reuses the contract cleanly (no created artifacts).
    pipe_again = cx.pipeline(
        "sec.auto_triage",
        inputs=[feed_a, feed_b],
        outputs=Advisory.emit(cx),
        description="Auto-author missing file_input contract.",
    )
    plan2 = pipe_again.plan()
    assert plan2.created_artifacts == ()
    assert "CaptureContract:sec.auto_feed" in plan2.reused_artifacts

    # Explicit compatible CaptureContract staged earlier in the same tx is preserved.
    explicit_feed = cx.file_input(
        "explicit",
        capture_contract="sec.explicit_http",
        logical_source="sec.explicit_http",
        path="feeds/http.json",
    )
    pipe_explicit = cx.pipeline(
        "sec.explicit_triage",
        inputs=[explicit_feed],
        outputs=Advisory.emit(cx),
        description="Preserve explicit staged CaptureContract.",
    )
    with cx.tx(because="Stage explicit http_response then pipeline") as tx_exp:
        tx_exp.add_definitions(
            CaptureContractInput(
                kind="capture_contract",
                capture_contract=CaptureContractInputRecord(
                    name="sec.explicit_http",
                    shape="http_response",
                    grade="observed",
                ),
            )
        )
        tx_exp.stage(pipe_explicit)
    assert tx_exp.receipt is not None and tx_exp.receipt.status == "accepted"
    got_exp = cx._get("CaptureContract:sec.explicit_http", "proof", None, None).proof  # noqa: SLF001
    assert isinstance(got_exp, dict)
    assert got_exp["envelope"]["shape"] == "http_response"

    # Conflicting staged CaptureContract in same tx is refused.
    bad_staged_feed = cx.file_input(
        "bad_staged",
        capture_contract="sec.bad_staged",
        logical_source="sec.bad_staged",
        path="feeds/bad.json",
    )
    pipe_bad_staged = cx.pipeline(
        "sec.bad_staged_triage",
        inputs=[bad_staged_feed],
        outputs=Advisory.emit(cx),
        description="Refuse incompatible staged CaptureContract.",
    )
    with pytest.raises(PipelineError, match="incompatible with file_input"):
        with cx.tx(because="Stage incompatible database_snapshot contract") as tx_bad:
            tx_bad.add_definitions(
                CaptureContractInput(
                    kind="capture_contract",
                    capture_contract=CaptureContractInputRecord(
                        name="sec.bad_staged",
                        shape="database_snapshot",
                        grade="observed",
                    ),
                )
            )
            tx_bad.stage(pipe_bad_staged)

    # Conflicting accepted CaptureContract (derived / incompatible shape) is refused.
    derived_ref = cx.file_input(
        "derived_in",
        capture_contract="sec.auto_triage.derived",
        logical_source="sec.auto_triage.derived",
        path="feeds/derived.json",
    )
    with pytest.raises(PipelineError, match="epistemic_grade='derived'"):
        cx.pipeline(
            "sec.bad_derived",
            inputs=[derived_ref],
            outputs=Advisory.emit(cx),
            description="Refuse derived contract.",
        ).plan()

    with cx.tx(because="Seed incompatible database_snapshot contract") as seed_bad:
        seed_bad.add_definitions(
            CaptureContractInput(
                kind="capture_contract",
                capture_contract=CaptureContractInputRecord(
                    name="sec.db_snap",
                    shape="database_snapshot",
                    grade="observed",
                ),
            )
        )
    db_ref = cx.file_input(
        "db_in",
        capture_contract="sec.db_snap",
        logical_source="sec.db_snap",
        path="feeds/db.json",
    )
    with pytest.raises(PipelineError, match="incompatible with file_input"):
        cx.pipeline(
            "sec.bad_shape",
            inputs=[db_ref],
            outputs=Advisory.emit(cx),
            description="Refuse database_snapshot contract.",
        ).plan()

    # Colliding with the pipeline's own derived output CaptureContract is refused.
    self_ref = cx.file_input(
        "self_in",
        capture_contract="sec.self_collide.derived",
        logical_source="sec.self_collide",
        path="feeds/self.json",
    )
    with pytest.raises(PipelineError, match="collides with the pipeline's derived output"):
        cx.pipeline(
            "sec.self_collide",
            inputs=[self_ref],
            outputs=Advisory.emit(cx),
            description="Refuse collision with derived contract.",
        ).plan()


def test_tx_stage_deduplicates_definitions_across_multiple_parameterized_lines(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    """D1 bonus: staging multiple Lines for one pipeline in one tx avoids path collisions."""
    client, instance_id, _key = playbill_http
    cx = _make_sdk(client, instance_id, tmp_path / "ws")

    with cx.tx(because="Seed vocabulary") as seed:
        seed.schema(Waiver, Advisory, Tick)

    param_feed = cx.file_input(
        "feed",
        capture_contract="sec.param_feed",
        logical_source="sec.param_feed",
    )
    pipe = cx.pipeline(
        "sec.multi_line",
        inputs=[param_feed],
        outputs=Advisory.emit(cx),
        description="Parameterized pipeline staged across two Lines.",
    )
    tx = cx.tx(because="Stage two distinct parameterized Lines in one tx", dry_run=True)
    tx.stage(
        pipe,
        provider="triage_prov/1.0.0",
        operation="reduce",
        line_name="sec.multi_line.us",
        parameters={"path": "feeds/us.json"},
        mandate="none",
    )
    tx.stage(
        pipe,
        provider="triage_prov/1.0.0",
        operation="reduce",
        line_name="sec.multi_line.eu",
        parameters={"path": "feeds/eu.json"},
        mandate="none",
    )
    line_names = [d.name for d in tx._definitions if isinstance(d, LineInput)]  # noqa: SLF001
    assert line_names == ["sec.multi_line.us", "sec.multi_line.eu"]
    proc_defs = [d for d in tx._definitions if d.kind == "procedure"]  # noqa: SLF001
    assert len(proc_defs) == 1
    cc_names = [
        d.capture_contract.name
        for d in tx._definitions  # noqa: SLF001
        if isinstance(d, CaptureContractInput)
    ]
    assert cc_names == ["sec.param_feed", "sec.multi_line.derived"]
    assert tx._pipelines == ["sec.multi_line"]  # noqa: SLF001

    # Conflicting parameters on the same line_name are NOT silently dropped.
    tx.stage(
        pipe,
        provider="triage_prov/1.0.0",
        operation="reduce",
        line_name="sec.multi_line.us",
        parameters={"path": "feeds/other.json"},
        mandate="none",
    )
    assert [d.name for d in tx._definitions if isinstance(d, LineInput)].count(  # noqa: SLF001
        "sec.multi_line.us"
    ) == 2

    # Also test end-to-end acceptance when staging the same pipeline twice with no provider.
    with cx.tx(because="Stage auto-authored pipeline twice without duplicate collision") as tx_dup:
        tx_dup.stage(pipe)
        tx_dup.stage(pipe)
    assert tx_dup.receipt is not None and tx_dup.receipt.status == "accepted"
    assert tx_dup.receipt.pipelines == ("sec.multi_line",)
    assert cx._get("CaptureContract:sec.param_feed", "proof", None, None).proof is not None  # noqa: SLF001

    # Astra R1 P2 #5: tx.stage(pipe) followed by tx.add_definitions(explicit_cc) reconciles cleanly.
    from cruxible_client._error_base import CoreError
    from cruxible_client.authoring.pipeline import PipelineError
    from cruxible_client.contracts.authoring.models import CaptureContractInputRecord

    pipe_rev = cx.pipeline(
        "sec.rev_order",
        inputs={
            "feed": cx.file_input(
                "feed",
                capture_contract="sec.rev_feed",
                logical_source="rev-feed",
                path_param="path",
            ),
        },
        outputs=Advisory.emit(cx),
        description="Verify reverse-order explicit CaptureContract reconciliation.",
    )
    explicit_ok = CaptureContractInput(
        kind="capture_contract",
        capture_contract=CaptureContractInputRecord(
            name="sec.rev_feed",
            shape="http_response",
            grade="observed",
        ),
    )
    with cx.tx(because="Stage then override with explicit CaptureContract", dry_run=True) as tx_rev:
        tx_rev.stage(pipe_rev)
        tx_rev.add_definitions(explicit_ok)
    rev_ccs = [
        d.capture_contract
        for d in tx_rev._definitions  # noqa: SLF001
        if isinstance(d, CaptureContractInput)
        and isinstance(d.capture_contract, CaptureContractInputRecord)
        and d.capture_contract.name == "sec.rev_feed"
    ]
    assert len(rev_ccs) == 1 and rev_ccs[0].shape == "http_response"

    explicit_bad = CaptureContractInput(
        kind="capture_contract",
        capture_contract=CaptureContractInputRecord(
            name="sec.rev_feed",
            shape="procedure_output",
            grade="derived",
        ),
    )
    tx_rev_bad = cx.tx(because="Reject incompatible reverse-order CaptureContract", dry_run=True)
    tx_rev_bad.stage(pipe_rev)
    with pytest.raises(PipelineError, match="incompatible with file_input"):
        tx_rev_bad.add_definitions(explicit_bad)

    # Astra R1 P2 #4: transient read failure must NOT be treated as missing CaptureContract.
    pipe_err = cx.pipeline(
        "sec.err_order",
        inputs={
            "feed": cx.file_input(
                "feed",
                capture_contract="sec.transient_feed",
                logical_source="err-feed",
                path_param="path",
            ),
        },
        outputs=Advisory.emit(cx),
    )
    cx_cls = type(cx)
    orig_get = cx_cls._get  # noqa: SLF001

    def _boom_get(self: object, ref: str, *args: object, **kwargs: object) -> object:
        if ref == "CaptureContract:sec.transient_feed":
            raise CoreError("transient backend failure")
        return orig_get(self, ref, *args, **kwargs)  # type: ignore[arg-type]

    cx_cls._get = _boom_get  # type: ignore[method-assign]  # noqa: SLF001
    try:
        with pytest.raises(CoreError, match="transient backend failure"):
            pipe_err._synthesize()  # noqa: SLF001
    finally:
        cx_cls._get = orig_get  # type: ignore[method-assign]  # noqa: SLF001
