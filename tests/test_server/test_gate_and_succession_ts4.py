"""Tests for annotated @cx.gate, NeedsReview, and single-transaction gate succession (T-S4)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar, Literal

import pytest
from fastapi.testclient import TestClient

from cruxible_client import Cruxible, GateOutcome, NeedsReview, Subject, gate
from cruxible_client.advanced import CaptureContractInput, CaptureContractInputRecord
from cruxible_client.contracts.procedure_mandates import ProcedureMandate
from cruxible_client.contracts.procedures.line_specs import LineSpec, line_spec_digest
from cruxible_client.transport.http import CruxibleClient
from cruxible_core.runtime.playbill_manager import get_playbill_manager


class Waiver(Subject):
    kind: ClassVar[str] = "sec.waiver"
    status: Literal["active", "expired"]


class Advisory(Subject):
    kind: ClassVar[str] = "sec.advisory"
    status: Literal["affected", "not_affected"]
    note: str | None = None


class Tick(Subject):
    kind: ClassVar[str] = "sec.tick"
    checked: bool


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


def test_gate_decorator_derives_contracts_and_maps_needs_review() -> None:
    @gate(
        "sec.triage",
        refusals={"ambiguous_waiver": "Multiple active waivers conflict."},
    )
    def triage(feed: dict[str, Any], waivers: list[Waiver]) -> list[Advisory | Tick]:
        """Classify advisories against active waivers."""
        if feed.get("ambiguous"):
            raise NeedsReview(
                "two active waivers disagree on ADV-1",
                code="ambiguous_waiver",
                affected_identities=["sec.advisory/adv-1"],
                repair="Retire one conflicting waiver.",
            )
        if not feed.get("items"):
            return []
        active = {w.id for w in waivers if w.status == "active"}
        out: list[Advisory | Tick] = []
        for item in feed["items"]:
            aid = item["id"]
            out.append(
                Advisory(
                    id=aid,
                    status="not_affected" if aid in active else "affected",
                )
            )
        out.append(Tick(id="t1", checked=True))
        return out

    assert triage.spec.name == "sec.triage"
    assert [(p.name, p.kind) for p in triage.spec.params] == [
        ("feed", "input"),
        ("waivers", "state"),
    ]
    assert triage.spec.outputs == (Advisory, Tick)
    assert set(triage.spec.refusal_codes) == {"ambiguous_waiver", "needs_review"}

    # Plain call preserves raw Python behavior
    raw = triage({"items": [{"id": "adv-1"}]}, [Waiver(id="adv-1", status="active")])
    assert len(raw) == 2 and isinstance(raw[0], Advisory) and raw[0].status == "not_affected"

    # invoke() serializes subjects and returns GateOutcome
    rows, outcome = triage.invoke(
        {"items": [{"id": "adv-1"}]}, [Waiver(id="adv-1", status="active")]
    )
    assert outcome == GateOutcome(status="settled", cause="settled")
    assert rows is not None
    assert rows["advisory"] == [{"id": "adv-1", "status": "not_affected"}]
    assert rows["tick"] == [{"id": "t1", "checked": True}]

    empty_rows, empty_outcome = triage.invoke({"items": []}, [])
    assert empty_outcome == GateOutcome(status="no_changes", cause="no_changes")
    assert empty_rows is not None and empty_rows["advisory"] == []

    declined_rows, declined = triage.invoke({"ambiguous": True}, [])
    assert declined_rows is None
    assert declined.status == "review_required"
    assert declined.cause == "declared_domain_refusal"
    assert declined.code == "ambiguous_waiver"
    assert declined.message == "two active waivers disagree on ADV-1"
    assert declined.affected_identities == ("sec.advisory/adv-1",)
    assert declined.retryable is False


def test_tx_gate_registers_and_succeeds_in_one_atomic_transaction(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    client, instance_id, _key = playbill_http
    workspace = tmp_path / "ws"
    cx = _make_sdk(client, instance_id, workspace)

    # Seed vocabulary + feed capture contract first (then test gate create in 1 tx).
    with cx.tx(because="Seed feed contract and gate vocabulary") as seed:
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

    @cx.gate(
        "sec.triage",
        inputs={"feed": feed_input},
        refusals={"ambiguous_waiver": "Conflicting waivers."},
    )
    def triage_v1(feed: dict[str, Any], waivers: list[Waiver]) -> list[Advisory]:
        """Triage advisories v1."""
        del feed, waivers
        return []

    gen_before = _gen_seq(instance_id)
    with cx.tx(because="Register sec.triage gate v1") as reg_tx:
        reg_tx.gate(triage_v1)
    assert reg_tx.receipt is not None
    assert reg_tx.receipt.status == "accepted"
    assert reg_tx.receipt.gates == ("sec.triage",)
    assert _gen_seq(instance_id) == gen_before + 1

    # Verify compiled rev-77 Procedure exists with refusal contract
    proc_v1 = cx._get("Procedure:sec.triage", "proof", None, None)  # noqa: SLF001
    assert proc_v1.proof is not None
    v1_digest = proc_v1.proof["artifact_digest"]

    # Succeed gate v1 -> v2 (adding Tick output) in ONE atomic transaction!
    @cx.gate(
        "sec.triage",
        inputs={"feed": feed_input},
        refusals={"ambiguous_waiver": "Conflicting waivers."},
    )
    def triage_v2(feed: dict[str, Any], waivers: list[Waiver]) -> list[Advisory | Tick]:
        """Triage advisories v2 with tick emission."""
        del feed, waivers
        return []

    gen_v1 = _gen_seq(instance_id)
    with cx.tx(because="Succeed sec.triage gate to v2") as succ_tx:
        succ_tx.gate(triage_v2)
    assert succ_tx.receipt is not None
    assert succ_tx.receipt.status == "accepted"
    assert _gen_seq(instance_id) == gen_v1 + 1

    proc_v2 = cx._get("Procedure:sec.triage", "proof", None, None)  # noqa: SLF001
    assert proc_v2.proof is not None
    assert proc_v2.proof["artifact_digest"] != v1_digest


def test_single_tx_gate_succession_renews_settle_mandate_without_demotion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T-S4: Procedure succession + Line carry + settle Mandate renewal land in ONE proposal."""
    from datetime import timedelta

    from cruxible_client.advanced import ProcedureSequence
    from cruxible_client.authoring.procedures import item
    from cruxible_client.contracts.authoring.inputs import LineInput, ProcedureMandateInput
    from cruxible_client.contracts.procedures.authored import ClaimsSubjectSpec, ClaimTemplateSpec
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

        # Preview shows carried Line + renewed_settle Mandate (no demotion to propose!).
        succ = cx.automation("sec.ingest").succeed(
            procedure=seq_v2,
            carry_lines=True,
            renew_mandate=True,
            mandate_expires="P30D",
            rationale="T-S4 single-proposal gate succession with renewed settle mandate.",
        )
        preview = succ.preview()
        assert preview.ready, (preview.local_diagnostics, preview.diagnostics)
        assert len(preview.affected_mandates) == 1
        assert preview.affected_mandates[0].disposition == "renewed_settle"
        assert preview.affected_mandates[0].old_grants == "settle"
        assert preview.affected_mandates[0].new_grants == "settle"

        # Single proposal + single independent review advances ledger by exactly 1 generation!
        gen_before = _gen_seq(instance_id)
        intent = succ.submit(accept="never")
        assert intent.proposal_id is not None
        _approve_and_activate(cx, reviewer_key, intent.proposal_id)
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

        # Also verify compile_gate_definitions() emits Line carry + renewed settle Mandate
        # in the same atomic member batch when succeeding an existing gate with a settle Mandate.
        from cruxible_client.authoring.gate import compile_gate_definitions

        class SeededAdvisory(Subject):
            kind: ClassVar[str] = "sec.advisory"
            key: ClassVar[tuple[str, ...]] = ("slug",)
            slug: str
            status: Literal["affected", "not_affected"]

        feed_input = cx.file_input(
            "feed",
            capture_contract="sec.raw_source",
            logical_source="feed.v3",
            path="feeds/v3.json",
        )

        @cx.gate("sec.ingest", inputs={"feed": feed_input}, mandate="settle")
        def gate_v3(feed: dict[str, Any]) -> list[SeededAdvisory]:
            """Gate v3 succession."""
            del feed
            return []

        name, members = compile_gate_definitions(
            cx,
            gate_v3,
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

        # Review 1B P1 #8: renewing a settle Mandate on a successor gate that adds a new
        # output kind/predicate must NOT silently widen scope or subject_creation.
        class ExtraFinding(Subject):
            kind: ClassVar[str] = "sec.extra_finding"
            key: ClassVar[tuple[str, ...]] = ("slug",)
            slug: str
            note: str

        @cx.gate("sec.ingest", inputs={"feed": feed_input}, mandate="settle")
        def gate_v4(feed: dict[str, Any]) -> list[SeededAdvisory | ExtraFinding]:
            """Gate v4 adding an extra output."""
            del feed
            return []

        _n4, members_v4 = compile_gate_definitions(
            cx,
            gate_v4,
            bindings={"reduce": "triage_prov/2.0.0#reduce"},
            renew_mandate=True,
            expires="P45D",
        )
        m_v4 = [m for m in members_v4 if isinstance(m, ProcedureMandateInput)]
        assert len(m_v4) == 1
        assert [s.claim_type for s in (m_v4[0].scope or ())] == ["sec.advisory.status"]
        assert m_v4[0].subject_creation == ("sec.advisory",)
    finally:
        for _ in gen:
            pass


def test_review1b_gate_colliding_output_names_and_readme_example() -> None:
    """Review 1B P2 #2 & P2 #3: colliding output record sets match; README example runs."""
    from cruxible_client import NeedsReview, gate

    class OpsSecTicket(Subject):
        kind: ClassVar[str] = "ops.sec_ticket"
        title: str

    class OpsTicket(Subject):
        kind: ClassVar[str] = "ops.ticket"
        title: str

    class SecTicket(Subject):
        kind: ClassVar[str] = "sec.ticket"
        title: str

    @gate("dual.tickets")
    def emit_both(raw: dict[str, Any]) -> list[OpsSecTicket | OpsTicket | SecTicket]:
        del raw
        return [
            OpsSecTicket(id="os1", title="ops-sec"),
            OpsTicket(id="o1", title="ops"),
            SecTicket(id="s1", title="sec"),
        ]

    rs_map = emit_both._output_record_set_names()  # noqa: SLF001
    assert len(set(rs_map.values())) == 3
    records, outcome = emit_both.invoke({})
    assert outcome.status == "settled"
    assert records is not None
    assert set(records.keys()) == set(rs_map.values())
    assert len(records[rs_map["ops.sec_ticket"]]) == 1
    assert len(records[rs_map["ops.ticket"]]) == 1
    assert len(records[rs_map["sec.ticket"]]) == 1

    # README gate pattern: raises NeedsReview(reason, code=...) or returns Subject.
    class ReadmeDecision(Subject):
        kind: ClassVar[str] = "sec.decision"
        status: Literal["active", "waived"]
        summary: str

    @gate(name="sec.check_mfa")
    def check_mfa(scan: dict[str, Any]) -> ReadmeDecision:
        if scan.get("ambiguous"):
            raise NeedsReview("Manual review required", code="ambiguous_scan")
        return ReadmeDecision(id=scan["id"], status="active", summary="MFA verified")

    rec_ok, out_ok = check_mfa.invoke({"id": "d1", "ambiguous": False})
    assert out_ok.status == "settled" and rec_ok is not None
    rec_nr, out_nr = check_mfa.invoke({"id": "d2", "ambiguous": True})
    assert rec_nr is None and out_nr.status == "review_required" and out_nr.code == "ambiguous_scan"
