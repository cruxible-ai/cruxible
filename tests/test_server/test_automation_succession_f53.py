"""Wave 2 F5.3: First-class automation succession and governance-enforced Mandate renewal."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from cruxible_client import Cruxible
from cruxible_client.advanced import (
    CadenceSchedule,
    CaptureContractInputRecord,
    PipelineStalePreviewError,
    ProcedureMandateInput,
    ProcedureSequence,
)
from cruxible_client.authoring.procedures import item
from cruxible_client.contracts.authoring.models import MandateScopeAuthoring
from cruxible_client.contracts.procedure_mandates import ProcedureMandate
from cruxible_client.contracts.procedures.authored import ClaimsSubjectSpec, ClaimTemplateSpec
from cruxible_client.contracts.procedures.line_specs import LineSpec
from cruxible_client.transport.http import CruxibleClient
from tests.test_server.conftest import _playbill_http


def _connect(client: TestClient, instance_id: str, workspace: Path) -> Cruxible:
    transport = CruxibleClient(base_url="http://testserver")
    transport._client._client = client  # type: ignore[attr-defined]  # noqa: SLF001
    return Cruxible._from_client(  # noqa: SLF001
        transport,
        instance_id=instance_id,
        workspace=workspace,
        clock=lambda: datetime.now(UTC),
    )


def _approve_and_activate(cx: Cruxible, reviewer_key: Path, proposal_id: str) -> None:
    prop = cx.proposal(proposal_id)
    reviewed = prop.review()
    prop.approve(signer=cx.signer("reviewer", key=reviewer_key), reviewed=reviewed, hold=True)
    act = prop.activate()
    assert act.status == "accepted", act


def _bootstrap_independent_instance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Any, TestClient, str, Path, Cruxible]:
    gen = _playbill_http(tmp_path, monkeypatch, require_independent_approval=True)
    client, instance_id, reviewer_key = next(gen)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cx = _connect(client, instance_id, workspace)
    # Approve pending genesis seed under independent approval.
    for entry in cx._client.list_proposals(instance_id, status="open").entries:
        if entry.accepted_generation is None:
            _approve_and_activate(cx, reviewer_key, entry.proposal_id)
    return gen, client, instance_id, reviewer_key, cx


def _seed_automation_world(cx: Cruxible, reviewer_key: Path) -> None:
    """Seed advisory world + sec.ingest Procedure/Line/settle Mandate/Trigger + unrelated Line."""

    cs = cx.change_set(rationale="seed advisory vocabulary and capture contracts")
    cs.contract("sec.row", version=1, fields={"status": "enum[affected, not_affected]"})
    cs.capture_contract(
        CaptureContractInputRecord(
            name="sec.raw_source",
            shape="http_response",
            grade="observed",
            decoding={
                "format": "json",
                "limits": {"decoded_bytes": 65536, "depth": 16, "records": 256},
            },
            layout={
                "records": {
                    "items": {
                        "at": "/items/*",
                        "row": "sec.row@1",
                        "key": {"slug": {"at": "slug", "type": "string{max_len: 32}"}},
                        "fields": {"status": {"at": "status"}},
                    }
                }
            },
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
        "note",
        "string{max_len: 256}",
        default_role="observation",
        evidence=("sec.raw_source",),
    )
    cs.subject_kind(name="sec.advisory", description="Advisory under automation.")
    intent = cs.submit(accept="never")
    assert intent.proposal_id is not None
    _approve_and_activate(cx, reviewer_key, intent.proposal_id)

    def _build_ingest(name: str, *, logical_source: str) -> ProcedureSequence:
        seq = ProcedureSequence(
            name,
            slots={"read_file": {"capability": "workspace.file@1"}},
            description=f"Ingest from {logical_source}.",
        )
        fetched = seq.call(
            "fetch",
            slot="read_file",
            input={"relative_path": "feeds/current.json", "logical_source": logical_source},
            captures={"capture": "sec.raw_source"},
        )
        rows = seq.extract("rows", capture=fetched["capture"], records="items")
        seq.claims(
            (ClaimTemplateSpec(type="sec.advisory.status", value=item("fields", "status")),),
            for_each=rows["records"],
            subject=ClaimsSubjectSpec(
                kind="sec.advisory",
                key={"slug": item("key", "slug")},
                create="if_absent",
            ),
        )
        return seq

    setup = cx.change_set(rationale="create target and unrelated automations")
    setup.procedure(definition=_build_ingest("sec.ingest", logical_source="feed.v1"))
    setup.line(name="sec.ingest.line", procedure="sec.ingest", max_authority="settle")
    setup.procedure_mandate(
        ProcedureMandateInput(
            kind="procedure_mandate",
            name="sec.ingest.mandate",
            line_name="sec.ingest.line",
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
    setup.trigger(
        name="sec.ingest.trigger",
        schedule=CadenceSchedule(interval_seconds=3600),
        line="sec.ingest.line",
    )
    # Unrelated automation that must stay out of sec.ingest's closure.
    setup.procedure(definition=_build_ingest("sec.other", logical_source="other.v1"))
    setup.line(name="sec.other.line", procedure="sec.other", max_authority="propose")
    setup.procedure_mandate(
        ProcedureMandateInput(
            kind="procedure_mandate",
            name="sec.other.mandate",
            line_name="sec.other.line",
            grants="propose",
            namespace=("claims", "subjects/sec.advisory"),
            expires="P10D",
        )
    )
    setup.trigger(
        name="sec.other.trigger",
        schedule=CadenceSchedule(interval_seconds=7200),
        line="sec.other.line",
    )
    setup_intent = setup.submit(accept="never")
    assert setup_intent.proposal_id is not None
    _approve_and_activate(cx, reviewer_key, setup_intent.proposal_id)

    # Enable sec.ingest.line so Trigger enablement reset is visible in succession preview.
    en = cx.line("sec.ingest.line").enable()
    assert en.outcome in {"enabled", "already_enabled"}, en


def test_automation_succeed_closure_and_scope_preserving_mandate_renewal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F5.3: succeed() carries Lines + demotes settle Mandates; renew_mandate() restores scope."""

    gen, _client, _instance_id, reviewer_key, cx = _bootstrap_independent_instance(
        tmp_path, monkeypatch
    )
    try:
        _seed_automation_world(cx, reviewer_key)

        # Build v2 of sec.ingest Procedure.
        seq_v2 = ProcedureSequence(
            "sec.ingest",
            slots={"read_file": {"capability": "workspace.file@1"}},
            description="Ingest from feed.v2.",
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

        # 1. carry_lines=False preview reports uncarried dependents accurately.
        no_carry = cx.automation("sec.ingest").succeed(procedure=seq_v2, carry_lines=False)
        nc_preview = no_carry.preview()
        assert nc_preview.old_procedure_digest is not None
        assert [line.name for line in nc_preview.affected_lines] == ["sec.ingest.line"]
        assert nc_preview.affected_lines[0].action == "not_carried"
        assert [m.name for m in nc_preview.affected_mandates] == ["sec.ingest.mandate"]
        assert nc_preview.affected_mandates[0].disposition == "not_carried"
        assert nc_preview.affected_mandates[0].reason == "line_not_carried"

        # 2. carry_lines=True preview computes complete dependent closure & builds atomic draft.
        succ = cx.automation("sec.ingest").succeed(
            procedure=seq_v2,
            carry_lines=True,
            rationale="Upgrade sec.ingest to v2 and carry dependent automation.",
        )
        preview = succ.preview()
        assert preview.ready, (preview.local_diagnostics, preview.diagnostics)
        assert [line.name for line in preview.affected_lines] == ["sec.ingest.line"]
        assert preview.affected_lines[0].action == "carried"
        assert preview.affected_lines[0].enabled is True
        assert preview.affected_lines[0].triggers == ("sec.ingest.trigger",)
        old_line_digest = preview.affected_lines[0].old_digest

        assert [m.name for m in preview.affected_mandates] == ["sec.ingest.mandate"]
        m_sum = preview.affected_mandates[0]
        assert m_sum.old_grants == "settle"
        assert m_sum.new_grants == "propose"
        assert m_sum.disposition == "demoted_to_propose"
        assert m_sum.reason == "procedure_changed"

        assert [t.name for t in preview.affected_triggers] == ["sec.ingest.trigger"]
        assert preview.affected_triggers[0].enablement_reset is True

        # Submit atomic succession under independent approval & activate.
        succ_intent = succ.submit(accept="never")
        assert succ_intent.proposal_id is not None
        _approve_and_activate(cx, reviewer_key, succ_intent.proposal_id)

        # Confirm Line pins new Procedure digest and Mandate was demoted to propose on new Line.
        line_proof = cx._get("Line:sec.ingest.line", "proof", None, None).proof
        assert isinstance(line_proof, dict)
        new_line_digest = str(line_proof["artifact_digest"])
        assert new_line_digest != old_line_digest
        new_line_spec = LineSpec.model_validate(line_proof["envelope"])
        assert new_line_spec.procedure.artifact_digest != preview.old_procedure_digest

        demoted_proof = cx._get("ProcedureMandate:sec.ingest.mandate", "proof", None, None).proof
        assert isinstance(demoted_proof, dict)
        demoted_mandate = ProcedureMandate.model_validate(demoted_proof["envelope"])
        assert demoted_mandate.grants == "propose"
        assert demoted_mandate.line.artifact_digest == new_line_digest

        # 3. cx.line(...).renew_mandate(..., preserve_scope=True, expires="P30D")
        # recovers settled scope from the demoted predecessor, previews duration/digest/demotions/
        # triggers, and submits without manual microsecond valid_from JSON patching.
        renewal = cx.line("sec.ingest.line").renew_mandate(
            "sec.ingest.mandate",
            preserve_scope=True,
            expires="P30D",
            rationale="Restore settle mandate for sec.ingest.line v2.",
        )
        r_preview = renewal.preview()
        assert r_preview.ready, r_preview.diagnostics
        assert r_preview.line_digest == new_line_digest
        assert r_preview.previous_grants == "propose"
        assert r_preview.proposed_grants == "settle"
        assert r_preview.restored_from_demotion is True
        assert len(r_preview.demotions) == 1
        assert r_preview.demotions[0].from_grants == "settle"
        assert r_preview.demotions[0].to_grants == "propose"
        assert r_preview.demotions[0].restored is True
        assert r_preview.duration_changed is True
        assert r_preview.scope_predicates == ("sec.advisory.status",)
        assert r_preview.subject_creation == ("sec.advisory",)
        assert r_preview.affected_triggers == ("sec.ingest.trigger",)

        # Even if accept="if_allowed" is requested, independent approval policy prevents
        # self-acceptance and leaves a reviewable proposal!
        r_intent = renewal.submit(accept="if_allowed")
        assert r_intent.proposal_id is not None
        assert getattr(r_intent.outcome, "status", None) != "landed"

        # Independent reviewer approves and activates the renewed settle Mandate.
        _approve_and_activate(cx, reviewer_key, r_intent.proposal_id)

        restored_proof = cx._get("ProcedureMandate:sec.ingest.mandate", "proof", None, None).proof
        assert isinstance(restored_proof, dict)
        restored = ProcedureMandate.model_validate(restored_proof["envelope"])
        assert restored.grants == "settle"
        assert restored.line.artifact_digest == new_line_digest
        assert [item.claim_type.target.name for item in restored.scope] == ["sec.advisory.status"]
        assert restored.subject_creation == ("sec.advisory",)
        assert restored.expires_at - restored.valid_from == timedelta(days=30)

        # 4. Subsequent duration-only same-name in-place renewal on an active settle Mandate
        # requires explicit expires= or expires_at= (no silent P30D default or span copy).
        from cruxible_client.advanced import PipelineError

        with pytest.raises(PipelineError, match=r"expires=.*expires_at="):
            cx.line("sec.ingest.line").renew_mandate("sec.ingest.mandate")
        with pytest.raises(PipelineError, match=r"expires=.*expires_at="):
            cx.line("sec.ingest.line").renew_mandate("sec.ingest.mandate", expires=None)
        with pytest.raises(PipelineError, match=r"not both"):
            cx.line("sec.ingest.line").renew_mandate(
                "sec.ingest.mandate",
                expires="P30D",
                expires_at=datetime(2028, 1, 1, tzinfo=UTC),
            )
        # Succession with renew_mandate=True and no mandate_expires refuses (no span copy).
        no_exp_succ = cx.automation("sec.ingest").succeed(
            procedure=seq_v2,
            carry_lines=True,
            renew_mandate=True,
        )
        with pytest.raises(PipelineError, match=r"expires=.*expires_at="):
            no_exp_succ.change_set()

        extend = cx.line("sec.ingest.line").renew_mandate(
            "sec.ingest.mandate",
            preserve_scope=True,
            expires="P90D",
        )
        ext_preview = extend.preview()
        assert ext_preview.ready, ext_preview.diagnostics
        assert ext_preview.restored_from_demotion is False
        assert ext_preview.previous_grants == "settle"
        assert ext_preview.proposed_grants == "settle"
        assert ext_preview.duration_changed is True
        ext_intent = extend.submit(accept="never")
        assert ext_intent.proposal_id is not None
        _approve_and_activate(cx, reviewer_key, ext_intent.proposal_id)

        extended_proof = cx._get("ProcedureMandate:sec.ingest.mandate", "proof", None, None).proof
        assert isinstance(extended_proof, dict)
        extended = ProcedureMandate.model_validate(extended_proof["envelope"])
        assert extended.expires_at - extended.valid_from == timedelta(days=90)

        # 4b. Same-name in-place renewal with explicit expires_at= UTC datetime lands cleanly.
        target_expires_at = datetime.now(UTC) + timedelta(days=120)
        fixed_renewal = cx.line("sec.ingest.line").renew_mandate(
            "sec.ingest.mandate",
            preserve_scope=True,
            expires_at=target_expires_at,
        )
        fixed_preview = fixed_renewal.preview()
        assert fixed_preview.ready, fixed_preview.diagnostics
        fixed_intent = fixed_renewal.submit(accept="never")
        assert fixed_intent.proposal_id is not None
        _approve_and_activate(cx, reviewer_key, fixed_intent.proposal_id)

        fixed_proof = cx._get("ProcedureMandate:sec.ingest.mandate", "proof", None, None).proof
        assert isinstance(fixed_proof, dict)
        fixed_mandate = ProcedureMandate.model_validate(fixed_proof["envelope"])
        assert fixed_mandate.expires_at == target_expires_at
        assert fixed_mandate.lifecycle.predecessor_digest == str(extended_proof["artifact_digest"])

        # 5. Stale preview check on renew_mandate refuses if head moves before submit.
        stale = cx.line("sec.ingest.line").renew_mandate(
            "sec.ingest.mandate", preserve_scope=True, expires="P45D"
        )
        assert stale.preview().ready
        bump_intent = (
            cx.change_set(rationale="advance head")
            .contract("sec.head_bump", version=1, fields={"x": "string"})
            .submit(accept="never")
        )
        assert bump_intent.proposal_id is not None
        _approve_and_activate(cx, reviewer_key, bump_intent.proposal_id)
        with pytest.raises(PipelineStalePreviewError, match="accepted head moved"):
            stale.submit(accept="never")
    finally:
        for _ in gen:
            pass


def test_pipeline_succeed_builds_atomic_closure_draft(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """pipe.succeed() delegates to AutomationSuccessionDraft carrying pipeline changes cleanly."""

    gen, _client, _instance_id, reviewer_key, cx = _bootstrap_independent_instance(
        tmp_path, monkeypatch
    )
    try:
        _seed_automation_world(cx, reviewer_key)
        pipe = cx.pipeline(
            "sec.ingest",
            inputs=cx.file_input(
                "source",
                capture_contract="sec.raw_source",
                logical_source="feed.pipeline",
                path="feeds/current.json",
            ),
            outputs=cx.target("sec.advisory", fields=("status",), create="if_absent"),
            description="Pipeline replacement for sec.ingest.",
        )
        # Note: sec.ingest.line currently has no provider installed for the new pure reduce slot,
        # so carry_lines=False previews cleanly while reporting sec.ingest.line + mandate!
        succ = pipe.succeed(carry_lines=False)
        preview = succ.preview()
        assert preview.procedure_name == "sec.ingest"
        assert preview.old_procedure_digest is not None
        assert [line.name for line in preview.affected_lines] == ["sec.ingest.line"]
        assert [m.name for m in preview.affected_mandates] == ["sec.ingest.mandate"]
        assert [t.name for t in preview.affected_triggers] == ["sec.ingest.trigger"]
    finally:
        for _ in gen:
            pass
