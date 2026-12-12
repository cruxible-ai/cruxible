"""Tests for core-072-mandate-retire-tx-and-expiring-lead."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import ClassVar, Literal

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from cruxible_client import Cruxible, Subject
from cruxible_client.advanced import (
    AuthoringRefusalError,
    CaptureContractInput,
    CaptureContractInputRecord,
    PipelineError,
)
from cruxible_client.authoring.pipeline import compile_pipeline_definitions
from cruxible_client.contracts.authoring.inputs import (
    ProcedureMandateInput,
    lower_authoring_input,
)
from cruxible_client.contracts.authoring.models import ProcedureMandateAuthoringPayload
from cruxible_client.contracts.procedure_mandates import (
    ProcedureMandate,
    procedure_mandate_digest,
    procedure_mandate_path,
    render_procedure_mandate,
)
from cruxible_client.contracts.procedures.line_specs import line_spec_path, render_line_spec
from cruxible_client.contracts.repair_spelling import next_repair_command
from cruxible_client.transport.http import CruxibleClient
from cruxible_core.service.discovery.operational import mandate_expiring_lead, mandate_state


class Advisory(Subject):
    kind: ClassVar[str] = "sec.advisory"
    status: Literal["affected", "not_affected"]
    note: str | None = None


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


def test_procedure_mandate_input_retire_skips_creation_validators() -> None:
    """ProcedureMandateInput(retire=True) needs no creation-only fields; non-retire still does."""
    retire_input = ProcedureMandateInput(
        kind="procedure_mandate",
        name="sec.ingest.mandate",
        retire=True,
    )
    assert retire_input.line_name is None
    assert retire_input.grants is None
    assert retire_input.expires is None
    assert retire_input.expires_at is None

    lowered = lower_authoring_input(retire_input)
    assert isinstance(lowered, ProcedureMandateAuthoringPayload)
    assert lowered.retire is True
    assert lowered.line_name is None
    assert lowered.grants is None

    # Non-retire still requires line_name, grants, and explicit validity.
    with pytest.raises(ValidationError, match="line_name"):
        ProcedureMandateInput(
            kind="procedure_mandate",
            name="sec.ingest.mandate",
            grants="propose",
            expires="P30D",
        )
    with pytest.raises(ValidationError, match="grants"):
        ProcedureMandateInput(
            kind="procedure_mandate",
            name="sec.ingest.mandate",
            line_name="sec.ingest.line",
            expires="P30D",
        )
    with pytest.raises(ValidationError, match="expires"):
        ProcedureMandateInput(
            kind="procedure_mandate",
            name="sec.ingest.mandate",
            line_name="sec.ingest.line",
            grants="propose",
        )


def test_procedure_mandate_retire_lowers_by_cloning_previous_and_tx_methods(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Lowering retire=True clones previous as retired; tx mandate helpers work."""
    from cruxible_client.authoring.tx import TxRefusalError
    from tests.test_server.test_automation_succession_f53 import (
        _approve_and_activate,
        _bootstrap_independent_instance,
        _seed_automation_world,
    )

    gen, _client, _instance_id, reviewer_key, cx = _bootstrap_independent_instance(
        tmp_path, monkeypatch
    )
    try:
        _seed_automation_world(cx, reviewer_key)

        before_proof = cx._get("ProcedureMandate:sec.ingest.mandate", "proof", None, None).proof  # noqa: SLF001
        assert isinstance(before_proof, dict)
        before = ProcedureMandate.model_validate(before_proof["envelope"])
        assert before.lifecycle.state == "live"

        # tx.renew_mandate refuses eagerly when expires/expires_at omitted.
        with pytest.raises(PipelineError, match=r"expires=.*expires_at="):
            with cx.tx(because="Refuse missing expires on tx.renew_mandate") as bad_tx:
                bad_tx.renew_mandate("sec.ingest.mandate")

        # tx.renew_mandate resolves line_name cleanly when cx.tx(at=<git_oid str>, dry_run=True).
        oid_str = cx.coordinate.git_oid
        with cx.tx(
            because="Dry-run renew mandate at string Git OID",
            at=oid_str,
            dry_run=True,
        ) as oid_tx:
            oid_tx.renew_mandate("sec.ingest.mandate", expires="P14D")
        assert oid_tx.receipt is not None
        assert oid_tx.receipt.status == "would_await_approval"

        # tx.renew_mandate resolves line_name automatically and accepts allow_create=False + schema.
        class AdvisoryV2(Subject):
            kind: ClassVar[str] = "sec.advisory"
            status: Literal["affected", "not_affected", "deferred"]

        with cx.tx(
            because="Renew mandate in place with allow_create=False and widen schema",
            accept="never",
        ) as renew_tx:
            renew_tx.schema(AdvisoryV2)
            renew_tx.renew_mandate(
                "sec.ingest.mandate",
                expires="P14D",
                allow_create=False,
            )
        assert renew_tx.receipt is not None and renew_tx.receipt.proposal_id is not None
        _approve_and_activate(cx, reviewer_key, renew_tx.receipt.proposal_id)

        after_renew_proof = cx._get(
            "ProcedureMandate:sec.ingest.mandate", "proof", None, None
        ).proof  # noqa: SLF001
        assert isinstance(after_renew_proof, dict)
        after_renew = ProcedureMandate.model_validate(after_renew_proof["envelope"])
        assert after_renew.lifecycle.state == "live"
        assert after_renew.subject_creation == ()
        assert after_renew.grants == "settle"

        # tx.renew_mandate also supports explicit UTC expires_at=.
        target_end = datetime(2027, 2, 1, 0, 0, tzinfo=UTC)
        with cx.tx(because="Renew mandate with explicit expires_at", accept="never") as renew_at_tx:
            renew_at_tx.renew_mandate("sec.ingest.mandate", expires_at=target_end)
        assert renew_at_tx.receipt is not None and renew_at_tx.receipt.proposal_id is not None
        _approve_and_activate(cx, reviewer_key, renew_at_tx.receipt.proposal_id)

        at_proof = cx._get("ProcedureMandate:sec.ingest.mandate", "proof", None, None).proof  # noqa: SLF001
        assert isinstance(at_proof, dict)
        at_mandate = ProcedureMandate.model_validate(at_proof["envelope"])
        assert at_mandate.expires_at == target_end
        at_digest = procedure_mandate_digest(at_mandate).tagged

        # Retiring a nonexistent mandate refuses cleanly with procedure_mandate_missing.
        with pytest.raises(TxRefusalError) as missing_exc:
            with cx.tx(because="Retire unknown mandate") as missing_tx:
                missing_tx.retire_mandate("sec.does.not.exist")
        assert missing_exc.value.error_code == "cruxible.authoring.procedure_mandate_missing"

        # tx.retire_mandate lowers minimal retire=True by cloning previous as retired.
        with cx.tx(because="Retire mandate via minimal retire=True", accept="never") as retire_tx:
            retire_tx.retire_mandate("sec.ingest.mandate")
        assert retire_tx.receipt is not None and retire_tx.receipt.proposal_id is not None
        _approve_and_activate(cx, reviewer_key, retire_tx.receipt.proposal_id)

        retired_proof = cx._get("ProcedureMandate:sec.ingest.mandate", "proof", None, None).proof  # noqa: SLF001
        assert isinstance(retired_proof, dict)
        retired = ProcedureMandate.model_validate(retired_proof["envelope"])
        assert retired.lifecycle.state == "retired"
        assert retired.lifecycle.predecessor_digest == at_digest
        assert retired.line == at_mandate.line
        assert retired.grants == at_mandate.grants
        assert retired.scope == at_mandate.scope
        assert retired.namespace == at_mandate.namespace
        assert retired.valid_from == at_mandate.valid_from
        assert retired.expires_at == at_mandate.expires_at

        # Retiring an already-retired mandate is idempotent (no new generation).
        head_after_retire = cx._client.head(cx._instance_id).coordinate  # noqa: SLF001
        with cx.tx(because="Retire already-retired mandate") as again_tx:
            again_tx.retire_mandate("sec.ingest.mandate")
        assert again_tx.receipt is not None
        assert again_tx.receipt.coordinate is not None
        assert again_tx.receipt.coordinate.git_oid == head_after_retire.git_oid
    finally:
        for _ in gen:
            pass


def test_tx_stage_allow_create_controls_mandate_subject_creation(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    """tx.stage(..., allow_create=...) overrides settle subject_creation and propose namespace."""
    client, instance_id, _key = playbill_http
    cx = _make_sdk(client, instance_id, tmp_path / "ws")

    with cx.tx(because="Seed feed contract and Advisory schema") as seed:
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
        "sec.allow_create_test",
        inputs=[
            cx.file_input(
                "feed",
                capture_contract="sec.feed",
                logical_source="sec.feed",
                path="feeds/advisories.json",
            )
        ],
        outputs=Advisory.emit(cx, role="normative"),
    )

    _, defs_false = compile_pipeline_definitions(
        cx,
        pipe,
        provider="triage_prov/1.0.0",
        operation="reduce",
        mandate="settle",
        allow_create=False,
    )
    m_false = next(d for d in defs_false if isinstance(d, ProcedureMandateInput))
    assert m_false.subject_creation == ()

    _, defs_true = compile_pipeline_definitions(
        cx,
        pipe,
        provider="triage_prov/1.0.0",
        operation="reduce",
        mandate="settle",
        allow_create=True,
    )
    m_true = next(d for d in defs_true if isinstance(d, ProcedureMandateInput))
    assert m_true.subject_creation == ("sec.advisory",)

    _, defs_model = compile_pipeline_definitions(
        cx,
        pipe,
        provider="triage_prov/1.0.0",
        operation="reduce",
        mandate="settle",
        allow_create=[Advisory],
    )
    m_model = next(d for d in defs_model if isinstance(d, ProcedureMandateInput))
    assert m_model.subject_creation == ("sec.advisory",)

    _, defs_propose = compile_pipeline_definitions(
        cx,
        pipe,
        provider="triage_prov/1.0.0",
        operation="reduce",
        mandate="propose",
        allow_create=False,
    )
    m_propose = next(d for d in defs_propose if isinstance(d, ProcedureMandateInput))
    assert m_propose.namespace == ("claims",)

    _, defs_propose_allow = compile_pipeline_definitions(
        cx,
        pipe,
        provider="triage_prov/1.0.0",
        operation="reduce",
        mandate="propose",
        allow_create=[Advisory],
    )
    m_propose_allow = next(d for d in defs_propose_allow if isinstance(d, ProcedureMandateInput))
    assert m_propose_allow.namespace == ("claims", "subjects/sec.advisory")

    with pytest.raises(PipelineError, match="mandate='none'"):
        compile_pipeline_definitions(
            cx,
            pipe,
            provider="triage_prov/1.0.0",
            operation="reduce",
            mandate="none",
            allow_create=False,
        )


def test_mandate_renewal_draft_submit_is_fail_closed_by_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MandateRenewalDraft.submit() raises AuthoringRefusalError unless raise_on_refusal=False."""
    from tests.test_server.test_automation_succession_f53 import (
        _bootstrap_independent_instance,
        _seed_automation_world,
    )

    gen, _client, _instance_id, reviewer_key, cx = _bootstrap_independent_instance(
        tmp_path, monkeypatch
    )
    try:
        _seed_automation_world(cx, reviewer_key)

        # Passing an expires_at in the past triggers a preflight validity refusal.
        bad_draft = cx.line("sec.ingest.line").renew_mandate(
            "sec.ingest.mandate",
            expires_at=datetime(2020, 1, 1, 0, 0, tzinfo=UTC),
        )
        with pytest.raises(AuthoringRefusalError) as exc_info:
            bad_draft.submit()
        assert exc_info.value.intent.refused
        assert exc_info.value.diagnostics
        assert exc_info.value.error_code is not None

        opt_out = bad_draft.submit(raise_on_refusal=False)
        assert opt_out.refused
        assert opt_out.diagnostics == exc_info.value.diagnostics
    finally:
        for _ in gen:
            pass


def test_mandate_expiring_lead_clamped_to_quarter_ttl_and_repair_text(tmp_path: Path) -> None:
    """mandate_expiring lead window clamps to min(7d, ttl / 4) across next, orient, and get."""
    from cruxible_client.contracts.captures import CanonicalDuration
    from cruxible_client.contracts.cas_contracts import BodyAccessContext
    from cruxible_client.contracts.get_reads import GetMandateCard, GetRequest
    from cruxible_core.coverage.contracts import CoverageAccessProfile
    from cruxible_core.procedures.reference_binding import authored_procedure
    from cruxible_core.service.discovery.get import service_playbill_get
    from cruxible_core.service.discovery.next import NextRequest, service_playbill_next
    from cruxible_core.service.discovery.orient import service_playbill_orient
    from tests.core_support._support import initialize_local
    from tests.support.procedures import procedure_members
    from tests.test_consumers.test_next_queue import _drain
    from tests.test_indexes.test_resolution_contracts import _accept_tree
    from tests.test_procedures.test_procedure_mandates import _line, _mandate, _procedure

    procedure = _procedure()
    line = _line(procedure=procedure)
    t0 = datetime(2026, 8, 24, 12, 0, tzinfo=UTC)

    # Unit checks on mandate_expiring_lead & factual-only mandate_state across TTLs.
    m_30d = _mandate(procedure=procedure, line=line).model_copy(
        update={"valid_from": t0, "expires_at": t0 + timedelta(days=30)}
    )
    assert mandate_expiring_lead(m_30d) == timedelta(days=7)
    assert mandate_state(m_30d, now=t0 + timedelta(days=22)) == "active"
    assert mandate_state(m_30d, now=t0 + timedelta(days=23)) == "active"
    assert mandate_state(m_30d, now=t0 + timedelta(days=30)) == "expired"

    m_1d = _mandate(procedure=procedure, line=line).model_copy(
        update={"valid_from": t0, "expires_at": t0 + timedelta(hours=24)}
    )
    assert mandate_expiring_lead(m_1d) == timedelta(hours=6)
    assert mandate_state(m_1d, now=t0) == "active"
    assert mandate_state(m_1d, now=t0 + timedelta(hours=12)) == "active"
    assert mandate_state(m_1d, now=t0 + timedelta(hours=17, minutes=59)) == "active"
    assert mandate_state(m_1d, now=t0 + timedelta(hours=18)) == "active"
    assert mandate_state(m_1d, now=t0 + timedelta(hours=24)) == "expired"

    m_1h = _mandate(procedure=procedure, line=line).model_copy(
        update={"valid_from": t0, "expires_at": t0 + timedelta(hours=1)}
    )
    assert mandate_expiring_lead(m_1h) == timedelta(minutes=15)
    assert mandate_state(m_1h, now=t0) == "active"
    assert mandate_state(m_1h, now=t0 + timedelta(minutes=44)) == "active"
    assert mandate_state(m_1h, now=t0 + timedelta(minutes=45)) == "active"
    assert mandate_state(m_1h, now=t0 + timedelta(hours=1)) == "expired"

    # End-to-end check on a live instance with a 1-day Mandate.
    instance, owner = initialize_local(tmp_path)
    _accept_tree(
        instance,
        owner,
        {
            **instance.tree_at(instance.accepted_coordinate().git_oid),
            **procedure_members(authored_procedure(procedure)),
            line_spec_path(line.identity.name): render_line_spec(line),
            procedure_mandate_path("triage"): render_procedure_mandate(m_1d),
        },
        timestamp="2026-08-24T12:00:00.000000Z",
        proposal_name="short-lived-mandate",
    )
    _drain(instance, at=t0 + timedelta(hours=1))

    access = CoverageAccessProfile(
        profile_id="test-all", permitted_access_classes=("instance", "public", "restricted")
    )

    # At T0 + 1h (23h left > 6h lead): NOT expiring in next, orient, or get.
    early = t0 + timedelta(hours=1)
    early_next = service_playbill_next(
        instance, request=NextRequest(evaluation_time=early, access_profile=access)
    )
    assert all(item.reason != "mandate_expiring" for item in early_next.items)
    early_orient = service_playbill_orient(instance, evaluation_time=early, surface="sdk")
    assert early_orient.attention is not None
    assert all("mandate_expiring" not in entry for entry in early_orient.attention.top)
    early_orient_mandates = service_playbill_orient(
        instance, section="mandates", evaluation_time=early, surface="sdk"
    )
    assert early_orient_mandates.mandates is not None
    assert early_orient_mandates.mandates[0].state == "active"
    body_access = BodyAccessContext(
        principal_id="owner", can_read_body=True, can_read_restricted=True
    )
    early_get = service_playbill_get(
        instance,
        request=GetRequest(ref="Mandate:triage", evaluation_time=early),
        access=body_access,
    )
    assert isinstance(early_get.card, GetMandateCard)
    assert early_get.card.state == "active"

    # At T0 + 19h (5h left <= 6h lead): next/orient.attention warn mandate_expiring,
    # while factual MandateState on orient(section="mandates") and get remains "active".
    late = t0 + timedelta(hours=19)
    _drain(instance, at=late)
    late_next = service_playbill_next(
        instance,
        request=NextRequest(
            evaluation_time=late,
            access_profile=access,
            expiring_within=CanonicalDuration(microseconds=7 * 86_400_000_000),
        ),
    )
    expiring_rows = [item for item in late_next.items if item.reason == "mandate_expiring"]
    assert len(expiring_rows) == 1
    row = expiring_rows[0]
    assert row.repair.operation == "cruxible.authoring.example"
    assert row.repair.required_change == "renew_or_retire_mandate"
    assert row.repair.arguments == {
        "example": "procedure-mandate",
        "mandate_name": "triage",
        "line": "triage-line",
    }
    assert row.repair.command == "cruxible authoring example procedure-mandate"
    sdk_line = next_repair_command(
        row.repair.operation,
        arguments=row.repair.arguments,
        surface="sdk",
    )
    assert (
        sdk_line == 'cx.line("triage-line").renew_mandate("triage", expires="<EXPIRES>").submit()'
    )

    late_orient = service_playbill_orient(instance, evaluation_time=late, surface="sdk")
    assert late_orient.attention is not None
    assert any("mandate_expiring" in entry for entry in late_orient.attention.top)
    late_orient_mandates = service_playbill_orient(
        instance, section="mandates", evaluation_time=late, surface="sdk"
    )
    assert late_orient_mandates.mandates is not None
    assert late_orient_mandates.mandates[0].state == "active"
    late_get = service_playbill_get(
        instance,
        request=GetRequest(ref="Mandate:triage", evaluation_time=late),
        access=body_access,
    )
    assert isinstance(late_get.card, GetMandateCard)
    assert late_get.card.state == "active"
