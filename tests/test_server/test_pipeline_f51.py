"""Wave 2 F5.1: Declarative cx.pipeline(...), w.<kind>.emit(...), review view, and staging."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from cruxible_client import (
    CaptureContractInputRecord,
    Cruxible,
    PipelineError,
    PipelineStalePreviewError,
)
from cruxible_client.contracts.proposal_summary import ReviewProcedureDefinition
from cruxible_client.transport.http import CruxibleClient
from cruxible_core.cli.provider_publish import _PipelineBinding, _stage_pipeline_source
from cruxible_core.errors import ConfigError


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
    cs = cx.change_set(rationale="seed advisory vocabulary for pipeline tests")
    cs.capture_contract(
        CaptureContractInputRecord(
            name="sec.raw_source",
            shape="http_response",
            grade="observed",
        )
    )
    cs.field("sec.advisory", "slug", "string{max_len: 32}", key=True)
    cs.field(
        "sec.advisory",
        "status",
        "enum[affected, not_affected]",
        default_role="observation",
        evidence=("sec.raw_source",),
    )
    cs.field(
        "sec.advisory",
        "summary",
        "string{max_len: 256}",
        default_role="observation",
        evidence=("sec.raw_source",),
    )
    cs.subject_kind(name="sec.advisory", description="Advisory tracked by pipeline.")
    outcome = cs.submit()
    assert outcome.outcome is not None and getattr(outcome.outcome, "status", None) == "landed", (
        outcome.outcome,
        outcome.diagnostics,
    )


def test_emit_validation_pipeline_review_summary_and_stale_preview(
    playbill_http: tuple[TestClient, str, Path],
    tmp_path: Path,
) -> None:
    """w.<kind>.emit() + cx.pipeline() synthesize artifacts, show review summary, guard drift."""

    client, instance_id, reviewer_key = playbill_http
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cx = _connect(client, instance_id, workspace)
    _seed_advisory_world(cx)

    w: Any = cx.world()

    # Key ClaimType in emit(fields=...) with create='if_absent' refuses immediately.
    with pytest.raises(PipelineError, match="do not include key ClaimType"):
        w.sec.advisory.emit(fields=("slug", "status"), create="if_absent")

    # Unknown field refuses immediately.
    with pytest.raises(Exception, match="no accepted predicate"):
        w.sec.advisory.emit(fields=("nonexistent_field",))

    target = w.sec.advisory.emit(fields=("status",), create="if_absent")
    assert target.subject_kind == "sec.advisory"
    assert target.predicates == ("sec.advisory.status",)

    pipe = cx.pipeline(
        "sec.triage",
        inputs=cx.file_input(
            "source",
            capture_contract="sec.raw_source",
            logical_source="advisory.feed",
        ),
        outputs=target,
        refusals=("unknown_package", "missing_cve"),
        description="Reduce advisory feed into advisory status claims.",
        rationale="Create declarative triage pipeline.",
    )
    plan = pipe.plan()
    assert plan.capability_ref == "sec.triage.reduce@1"
    assert plan.input_contract == "sec.triage.in@1"
    assert plan.output_contract == "sec.triage.out@1"
    assert plan.derived_capture_contract == "sec.triage.derived"
    assert plan.record_sets == (("advisory", "sec.triage.advisory.row@1"),)
    assert plan.refusal_contract == "sec.triage.refusal@1"
    assert plan.refusal_codes == ("missing_cve", "unknown_package")
    assert plan.claim_type_evidence_updates == ("sec.advisory.status",)

    preview = pipe.preview()
    assert preview.ready, (preview.local_diagnostics, preview.diagnostics)
    assert preview.coordinate is not None

    # Advancing accepted head after preview() triggers stale-preview refusal on prepare/submit.
    bump = (
        cx.change_set(rationale="unrelated contract bump")
        .contract("sec.unrelated_bump", version=1, fields={"x": "string"})
        .submit()
    )
    assert bump.outcome is not None and getattr(bump.outcome, "status", None) == "landed"
    with pytest.raises(PipelineStalePreviewError, match="accepted head moved"):
        pipe.prepare()
    with pytest.raises(PipelineStalePreviewError, match="accepted head moved"):
        pipe.submit()

    # Fresh world + fresh preview + submit(accept="never") -> inspect proposal review summary.
    w2: Any = cx.world()
    pipe2 = cx.pipeline(
        "sec.triage",
        inputs=cx.file_input(
            "source",
            capture_contract="sec.raw_source",
            logical_source="advisory.feed",
        ),
        outputs=w2.sec.advisory.emit(fields=("status",), create="if_absent"),
        refusals=("unknown_package", "missing_cve"),
        description="Reduce advisory feed into advisory status claims.",
        rationale="Create declarative triage pipeline.",
    )
    assert pipe2.preview().ready
    intent = pipe2.submit(accept="never")
    assert intent.proposal_id is not None

    reviewed = intent.review()
    summary = reviewed.summary
    proc_defs = [d for d in summary.definitions if d.kind == "Procedure" and d.name == "sec.triage"]
    assert len(proc_defs) == 1
    proc_detail = proc_defs[0].detail
    assert isinstance(proc_detail, ReviewProcedureDefinition)
    assert proc_detail.authority == "settle"
    assert "reduce -> sec.triage.reduce@1" in proc_detail.slots
    assert "read_file -> workspace.file@1" in proc_detail.slots
    assert len(proc_detail.emissions) == 1
    em = proc_detail.emissions[0]
    assert em.subject_kind == "sec.advisory"
    assert em.create == "if_absent"
    assert em.keys == ("slug",)
    assert em.fields == ("sec.advisory.status",)
    assert em.evidence_captures == ("sec.triage.derived",)
    assert em.evidence_grade == "derived"

    # Underlying ledger artifacts remain individually inspectable in proposal review.
    def_kinds = {d.kind for d in summary.definitions}
    assert {"Contract", "CaptureContract", "Capability", "ClaimType", "Procedure"} <= def_kinds

    # Human text rendering surfaces emitted fields, keys, evidence grade, and creation authority.
    rendered = str(summary)
    assert "sec.advisory" in rendered
    assert "create=if_absent" in rendered
    assert "keys=slug" in rendered
    assert "fields=sec.advisory.status" in rendered
    assert "[derived]" in rendered

    # Approve and activate the pipeline proposal.
    intent.approve(signer=cx.signer("reviewer", key=reviewer_key), reviewed=reviewed, hold=True)
    activation = intent.activate()
    assert activation.status == "accepted"


def test_pipeline_idempotent_reuse_and_incompatible_capture_contract_succession(
    playbill_http: tuple[TestClient, str, Path],
    tmp_path: Path,
) -> None:
    """Identical re-planning reuses artifacts; incompatible layout allocates a new CC name."""

    client, instance_id, _key = playbill_http
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cx = _connect(client, instance_id, workspace)
    _seed_advisory_world(cx)

    w1: Any = cx.world()
    pipe1 = cx.pipeline(
        "sec.triage",
        inputs=cx.file_input(
            "source",
            capture_contract="sec.raw_source",
            logical_source="advisory.feed",
        ),
        outputs=w1.sec.advisory.emit(fields=("status",), create="if_absent"),
    )
    res1 = pipe1.submit()
    assert res1.outcome is not None and getattr(res1.outcome, "status", None) == "landed", (
        res1.outcome,
        res1.diagnostics,
    )

    # Identical schema re-plan reuses every synthesized Contract, CaptureContract, and Capability.
    w2: Any = cx.world()
    pipe2 = cx.pipeline(
        "sec.triage",
        inputs=cx.file_input(
            "source",
            capture_contract="sec.raw_source",
            logical_source="advisory.feed",
        ),
        outputs=w2.sec.advisory.emit(fields=("status",), create="if_absent"),
    )
    plan2 = pipe2.plan()
    assert plan2.created_artifacts == ()
    assert "CaptureContract:sec.triage.derived" in plan2.reused_artifacts
    assert "Capability:sec.triage.reduce@1" in plan2.reused_artifacts
    assert plan2.claim_type_evidence_updates == ()

    # Adding a second emitted field changes row Contract & CaptureContract layout:
    # allocates row@2, derived CaptureContract `sec.triage.derived.v2`, out@2, reduce@2,
    # and updates ClaimType evidence admission cleanly in one atomic changeset.
    pipe3 = cx.pipeline(
        "sec.triage",
        inputs=cx.file_input(
            "source",
            capture_contract="sec.raw_source",
            logical_source="advisory.feed",
        ),
        outputs=w2.sec.advisory.emit(fields=("status", "summary"), create="if_absent"),
    )
    plan3 = pipe3.plan()
    assert plan3.record_sets == (("advisory", "sec.triage.advisory.row@2"),)
    assert plan3.derived_capture_contract == "sec.triage.derived.v2"
    assert plan3.output_contract == "sec.triage.out@2"
    assert plan3.capability_ref == "sec.triage.reduce@2"
    assert set(plan3.claim_type_evidence_updates) == {
        "sec.advisory.status",
        "sec.advisory.summary",
    }
    assert pipe3.preview().ready
    res3 = pipe3.submit()
    assert res3.outcome is not None and getattr(res3.outcome, "status", None) == "landed", (
        res3.outcome,
        res3.diagnostics,
    )

    # Explicit capture_contract colliding with an incompatible existing CaptureContract refuses.
    w3: Any = cx.world()
    bad_pipe = cx.pipeline(
        "sec.other",
        inputs=cx.file_input(
            "source",
            capture_contract="sec.raw_source",
            logical_source="advisory.feed",
        ),
        outputs=w3.sec.advisory.emit(fields=("summary",), create="if_absent"),
        capture_contract="sec.triage.derived",
    )
    with pytest.raises(PipelineError, match="incompatible shape, grade, decoding, or layout"):
        bad_pipe.plan()


def test_stage_pipeline_source_validation_and_explicit_derive_refusal(tmp_path: Path) -> None:
    """Staging enforces plain-function rules, --fn selection, and explicit @derive refusal."""

    binding = _PipelineBinding(
        pipeline="sec.triage",
        coordinate=None,
        slot_name="reduce",
        operation_name="sec.triage.reduce",
        serves="sec.triage.reduce",
        input_contract="sec.triage.in@1",
        output_contract="sec.triage.out@1",
        description="Pure reducer for pipeline sec.triage.",
        capture_inputs=("source",),
        out_capture_field="reduced",
        record_sets=("advisory",),
        refusals={"unknown_package": {"contract": "sec.triage.refusal@1", "absorbable": False}},
    )
    py_file = tmp_path / "triage.py"

    # 1. Single public def (plus private helper) auto-selects cleanly.
    plain = b"def _helper(x):\n    return x\n\ndef reduce(source):\n    return []\n"
    staged, chosen = _stage_pipeline_source(plain, file=py_file, fn=None, binding=binding)
    assert chosen == "reduce"
    assert b"__cruxible_pipeline_op__" in staged
    assert b"sec.triage.reduce" in staged
    assert b"unknown_package" in staged
    # Determinism: exact same bytes every time.
    staged2, _ = _stage_pipeline_source(plain, file=py_file, fn=None, binding=binding)
    assert staged == staged2

    # 2. Multiple public defs require --fn, and --fn selects the named function.
    multi = b"def one(source):\n    return []\n\ndef two(source):\n    return []\n"
    with pytest.raises(ConfigError, match="multiple top-level functions.*--fn"):
        _stage_pipeline_source(multi, file=py_file, fn=None, binding=binding)
    _, chosen2 = _stage_pipeline_source(multi, file=py_file, fn="two", binding=binding)
    assert chosen2 == "two"

    # 3. Explicit @derive refuses --pipeline.
    explicit = (
        b"from cruxible_provider_runtime import derive\n"
        b"@derive('x', serves='x', input_contract='a@1', output_contract='b@1')\n"
        b"def f(x):\n    return {}\n"
    )
    with pytest.raises(ConfigError, match="already defines an explicit @derive"):
        _stage_pipeline_source(explicit, file=py_file, fn=None, binding=binding)

    # 4. Async / generator functions refuse cleanly.
    with pytest.raises(ConfigError, match="async"):
        _stage_pipeline_source(
            b"async def reduce(source):\n    return []\n", file=py_file, fn=None, binding=binding
        )
    with pytest.raises(ConfigError, match="generator"):
        _stage_pipeline_source(
            b"def reduce(source):\n    yield {}\n", file=py_file, fn=None, binding=binding
        )
