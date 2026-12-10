"""Tests for compact ProcedureRun summary and `cruxible line run --json` / `--full`."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from cruxible_client import contracts
from cruxible_client.contracts.get_reads import GetCoordinate, GetResult
from cruxible_client.contracts.get_text import render_get
from cruxible_client.contracts.operational_reads import (
    RUN_SUMMARY_RESULT_MAX_CHARS,
    GetProcedureRunCard,
    summarize_terminal_egress,
    trim_run_result_preview,
)
from cruxible_client.contracts.procedures.results import (
    ProcedureTerminalEgress,
    ProcedureTerminalEgressChild,
)
from cruxible_core.cli.main import cli

_COORD = contracts.AcceptedCoordinate(
    git_oid="a" * 40,
    semantic_root="sha256:" + "1" * 64,
    generation_root="sha256:" + "2" * 64,
    compiler_digest="sha256:" + "3" * 64,
)


def _big_egress() -> ProcedureTerminalEgress:
    children = tuple(
        ProcedureTerminalEgressChild(
            child_index=idx,
            item_key=f"item-{idx}",
            manifest_digest=f"sha256:{idx:064x}",
        )
        for idx in range(25)
    )
    return ProcedureTerminalEgress(
        node_id="write_claims",
        kind="claims",
        verdict="delivered",
        required_authority="settle",
        settle_outcome="settled",
        accepted_git_oid="b" * 40,
        proposal_id="sha256:" + "c" * 64,
        candidate_digest="sha256:" + "d" * 64,
        target_paths=tuple(f"claims/CLM-{idx:032x}.json" for idx in range(25)),
        children=children,
        claims_same_count=7,
        claims_diagnostics_count=3,
    )


def test_trim_run_result_preview_keeps_small_values_and_truncates_large_payloads() -> None:
    assert trim_run_result_preview(None) == (None, False)
    assert trim_run_result_preview({"ok": True}) == ({"ok": True}, False)
    assert trim_run_result_preview("short") == ("short", False)

    big_str = "x" * (RUN_SUMMARY_RESULT_MAX_CHARS + 200)
    preview_str, truncated_str = trim_run_result_preview(big_str)
    assert truncated_str is True
    assert isinstance(preview_str, str)
    assert preview_str.startswith("x" * RUN_SUMMARY_RESULT_MAX_CHARS)
    assert "detail='proof'" in preview_str

    big_dict = {"items": ["v" * 80] * 30, "meta": "ok"}
    preview_dict, truncated_dict = trim_run_result_preview(big_dict)
    assert truncated_dict is True
    assert isinstance(preview_dict, dict)
    assert preview_dict["truncated"] is True
    assert preview_dict["type"] == "object"
    assert preview_dict["key_count"] == 2
    assert set(preview_dict["keys"]) == {"items", "meta"}
    assert len(preview_dict["preview"]) <= RUN_SUMMARY_RESULT_MAX_CHARS + 10

    big_list = ["item-" + "y" * 60 for _ in range(30)]
    preview_list, truncated_list = trim_run_result_preview(big_list)
    assert truncated_list is True
    assert isinstance(preview_list, dict)
    assert preview_list["type"] == "list"
    assert preview_list["length"] == 30


def test_summarize_terminal_egress_collapses_children_and_paths_to_counts() -> None:
    egress = _big_egress()
    summary = summarize_terminal_egress(egress)
    dumped = summary.model_dump(mode="json")

    assert summary.node_id == "write_claims"
    assert summary.kind == "claims"
    assert summary.verdict == "delivered"
    assert summary.settle_outcome == "settled"
    assert summary.accepted_git_oid == "b" * 40
    assert summary.children_count == 25
    assert summary.target_paths_count == 25
    assert summary.claims_same_count == 7
    assert summary.claims_diagnostics_count == 3
    assert "children" not in dumped
    assert "target_paths" not in dumped
    assert len(json.dumps(dumped)) < len(egress.model_dump_json()) // 4


def test_render_get_renders_trimmed_procedure_run_card() -> None:
    summary = summarize_terminal_egress(_big_egress())
    preview, truncated = trim_run_result_preview({"rows": ["r" * 80] * 40})
    card = GetProcedureRunCard(
        run="RUN-0123456789ab",
        procedure="Procedure:demo.scan",
        status="succeeded",
        nodes_done=3,
        nodes_total=3,
        started_at=datetime(2026, 11, 16, tzinfo=UTC),
        result=preview,
        result_truncated=truncated,
        outcomes_count=42,
        outcomes_by_kind={"capture_landed": 2, "claim_written": 40},
        terminal_egress_summary=(summary,),
        next=("cruxible get ProcedureRun:RUN-0123456789ab --detail proof",),
    )
    res = GetResult(
        ref="ProcedureRun:RUN-0123456789ab",
        kind="procedure_run",
        detail="summary",
        card=card,
        coordinate=GetCoordinate(git_oid="a" * 12, generation=5),
        evaluation_time=datetime(2026, 11, 16, tzinfo=UTC),
    )
    text = render_get(res)
    assert text is not None
    assert "outcomes: 42 (capture_landed 2, claim_written 40)" in text
    assert "terminals:" in text
    assert "write_claims  claims  delivered  settled bbbbbbbbbbbb  children 25" in text
    assert "next: cruxible get ProcedureRun:RUN-0123456789ab --detail proof" in text
    assert "result_truncated:" not in text


def test_cli_line_run_json_is_compact_by_default_and_full_prints_raw_receipt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    big_result = {"rows": ["row-" + "z" * 80 for _ in range(40)]}
    outcomes = [
        {"sequence": idx + 1, "event_kind": "claim_written", "payload_digest": f"sha256:{idx:064x}"}
        for idx in range(30)
    ]
    egress = _big_egress()

    state = contracts.ProcedureRunState(
        run_id="RUN-0123456789abcdef0123456789abcdef",
        procedure_identity={"kind": "Procedure", "name": "triage"},
        procedure_artifact_digest="sha256:" + "9" * 64,
        bound_coordinate=_COORD,
        head_at_admission=_COORD,
        lane="current",
        evaluation_time="2026-11-16T00:00:00Z",
        status="succeeded",
        pending_inputs=[],
        outcomes=outcomes,
        next_operation={"kind": "terminal"},
        result=big_result,
        receipt_digest="sha256:" + "e" * 64,
        terminal_egress=[egress],
    )

    class _StubClient:
        def run_line(self, instance_id: str, line: str, **_kwargs: Any) -> Any:
            return state

    monkeypatch.setattr("cruxible_core.cli.commands._common._get_client", lambda: _StubClient())
    base = [
        "--server-url",
        "https://line.example.test",
        "--instance-id",
        "inst_line",
        "line",
        "run",
        "nightly",
        "--json",
    ]
    runner = CliRunner()
    compact_res = runner.invoke(cli, base)
    full_res = runner.invoke(cli, [*base, "--full"])

    assert compact_res.exit_code == 0, compact_res.output
    assert full_res.exit_code == 0, full_res.output

    compact_payload = json.loads(compact_res.stdout)
    full_payload = json.loads(full_res.stdout)

    # Compact JSON omits raw outcomes/receipt/children dumps and carries counts + proof pointer.
    assert compact_payload["status"] == "succeeded"
    assert compact_payload["run_id"] == state.run_id
    assert compact_payload["outcomes_count"] == 30
    assert compact_payload["outcomes_by_kind"] == {"claim_written": 30}
    assert "outcomes" not in compact_payload
    assert "receipt" not in compact_payload
    assert compact_payload["result_truncated"] is True
    assert compact_payload["result"]["truncated"] is True
    assert compact_payload["terminal_egress"][0]["children_count"] == 25
    assert "children" not in compact_payload["terminal_egress"][0]
    assert compact_payload["proof"] == f"cruxible get ProcedureRun:{state.run_id} --detail proof"

    # --full preserves the complete raw ProcedureRunState receipt.
    assert full_payload["tag"] == "playbill-procedure-run-state-v2"
    assert len(full_payload["outcomes"]) == 30
    assert full_payload["result"] == big_result
    assert len(full_payload["terminal_egress"][0]["children"]) == 25
    assert len(compact_res.stdout) < len(full_res.stdout) // 3


def test_restricted_run_redacts_target_bearing_refusals_across_card_status_and_proof() -> None:
    """Restricted runs strip subject keys from top_refusals while keeping aggregate counts."""

    from cruxible_client.contracts.capture_reads import BodyRestricted
    from cruxible_client.contracts.procedures.node_summary import RunCounts, RunRefusalCount
    from cruxible_core.service.discovery.runs import (
        _withheld_counts,
        _withheld_dump,
        withhold_run_values,
    )

    secret_key_a = "sec.restricted_subject/secret-alpha"
    secret_key_b = "sec.restricted_subject/secret-beta"
    raw_counts = RunCounts(
        complete=True,
        refused=2,
        top_refusals=(
            RunRefusalCount(
                code="held_disagrees",
                count=1,
                target=secret_key_a,
                held_role="normative",
                incoming_role="observation",
            ),
            RunRefusalCount(
                code="held_disagrees",
                count=1,
                target=secret_key_b,
                held_role="normative",
                incoming_role="observation",
            ),
        ),
        needs_attention=True,
    )
    notice = BodyRestricted(
        capture_digests=("sha256:" + "1" * 64,),
        capture_kinds=("restricted.feed",),
    )

    redacted_counts = _withheld_counts(raw_counts)
    assert redacted_counts is not None
    assert redacted_counts.refused == 2
    assert redacted_counts.top_refusals == (RunRefusalCount(code="held_disagrees", count=2),)
    assert secret_key_a not in redacted_counts.model_dump_json()
    assert secret_key_b not in redacted_counts.model_dump_json()

    state = contracts.ProcedureRunState(
        run_id="RUN-" + "a" * 32,
        procedure_identity={"kind": "Procedure", "name": "sec.check"},
        procedure_artifact_digest="sha256:" + "b" * 64,
        bound_coordinate=_COORD,
        head_at_admission=_COORD,
        lane="current",
        evaluation_time="2026-11-16T00:00:00Z",
        status="succeeded",
        pending_inputs=[],
        outcomes=[],
        next_operation={"kind": "terminal"},
        result={"secret": secret_key_a},
        counts=raw_counts,
    )
    redacted_state = withhold_run_values(state, notice)
    assert redacted_state.counts is not None
    assert redacted_state.counts.top_refusals == (RunRefusalCount(code="held_disagrees", count=2),)
    dumped_state = redacted_state.model_dump_json()
    assert secret_key_a not in dumped_state
    assert secret_key_b not in dumped_state

    redacted_proof = _withheld_dump(state.model_dump(mode="json"), notice)
    dumped_proof = json.dumps(redacted_proof)
    assert secret_key_a not in dumped_proof
    assert secret_key_b not in dumped_proof
    assert redacted_proof["counts"]["top_refusals"] == [{"code": "held_disagrees", "count": 2}]


def test_http_get_extended_opt_in_preserves_v071_wire_compatibility(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """POST /get omits 0.7.2-only fields unless ?extended=true (sent by CruxibleClient)."""

    from fastapi.testclient import TestClient

    from cruxible_client.contracts.get_reads import GetRequest
    from cruxible_client.transport.http import CruxibleClient
    from cruxible_core.server.app import create_app
    from cruxible_core.service.procedures.procedure_runs import (
        ProcedureRunRequest,
        service_run_playbill_procedure,
    )
    from tests.core_support._write_support import KIND, seed_write_surface
    from tests.test_floor.test_floor_current import _set, _write
    from tests.test_procedures.test_procedure_run_surface import READ_TIME, _actor, _world

    # 1. Claim evidence: without ?extended=true omits citation_id; with it includes citation_id.
    claim_dir = tmp_path / "claim"
    claim_dir.mkdir()
    instance_c, _owner = seed_write_surface(claim_dir)
    written = _write(instance_c, _set(f"{KIND}/wi-1", "status", "ready"))
    claim_id = written.changes[0].claim
    assert claim_id is not None

    # 2. ProcedureRun summary: without ?extended=true returns legacy v0.7.1 shape; with it compact.
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    instance_r, _owner_r, procedure = _world(runs_dir)
    finished = service_run_playbill_procedure(
        instance_r,
        name=procedure.identity.name,
        request=ProcedureRunRequest(evaluation_time=READ_TIME, input={}),
        actor_context=_actor(instance_r),
    )

    instances = {"inst_c": instance_c, "inst_r": instance_r}

    class _FakeManager:
        def get(self, instance_id: str) -> Any:
            return instances[instance_id]

    monkeypatch.setattr(
        "cruxible_core.runtime.playbill_api.get_playbill_manager", lambda: _FakeManager()
    )
    monkeypatch.setattr(
        "cruxible_core.server.routes.playbill.resolve_server_instance_id", lambda i: i
    )
    app = create_app()
    http = TestClient(app)

    legacy_ev = http.post(
        "/api/v1/inst_c/get",
        json={"ref": str(claim_id), "detail": "evidence"},
    )
    assert legacy_ev.status_code == 200, legacy_ev.text
    assert "citation_id" not in legacy_ev.json()["evidence"]["captures"][0]

    extended_ev = http.post(
        "/api/v1/inst_c/get",
        params={"extended": "true"},
        json={"ref": str(claim_id), "detail": "evidence"},
    )
    assert extended_ev.status_code == 200, extended_ev.text
    assert extended_ev.json()["evidence"]["captures"][0]["citation_id"].startswith("sha256:")

    legacy_run = http.post(
        "/api/v1/inst_r/get",
        json={"ref": f"ProcedureRun:{finished.run_id}", "detail": "summary"},
    )
    assert legacy_run.status_code == 200, legacy_run.text
    legacy_card = legacy_run.json()["card"]
    for forbidden_in_071 in (
        "counts",
        "outcomes_count",
        "outcomes_by_kind",
        "result_truncated",
        "terminal_egress_summary",
    ):
        assert forbidden_in_071 not in legacy_card

    sdk_client = CruxibleClient(base_url="http://testserver")
    sdk_client._client._client = http  # type: ignore[attr-defined]  # noqa: SLF001
    sdk_ev = sdk_client.get("inst_c", request=GetRequest(ref=str(claim_id), detail="evidence"))
    assert sdk_ev.evidence is not None
    assert sdk_ev.evidence.captures[0].citation_id is not None

    sdk_run = sdk_client.get(
        "inst_r",
        request=GetRequest(ref=f"ProcedureRun:{finished.run_id}", detail="summary"),
    )
    assert sdk_run.card is not None
    assert getattr(sdk_run.card, "outcomes_count", None) == len(finished.outcomes)


def test_restricted_egress_redacts_nested_diagnostics_and_counts_all_findings_before_cutoff() -> (
    None
):
    """Restricted runs clear terminal_egress diagnostics and sum codes before top-3 truncation."""

    from cruxible_client.contracts.capture_reads import BodyRestricted
    from cruxible_client.contracts.claim_evidence import ClaimsDiagnostic
    from cruxible_client.contracts.procedures.node_summary import (
        RunCounts,
        RunRefusalCount,
        run_counts,
    )
    from cruxible_core.service.discovery.runs import (
        _legacy_v071_terminal_egress,
        _withheld_counts,
        _withheld_dump,
        _withheld_terminal_egress,
        withhold_run_values,
    )

    findings = [
        ClaimsDiagnostic(
            kind="held_disagrees",
            target=f"sec.secret/subject-{i}",
            role="normative",
            incoming_role="observation",
            held_value=f"held-secret-{i}",
            incoming_value=f"incoming-secret-{i}",
        )
        for i in range(8)
    ] + [
        ClaimsDiagnostic(
            kind="slot_contested",
            target=f"sec.secret/contested-{i}",
        )
        for i in range(2)
    ]
    counts = run_counts(summaries=(), findings=findings)
    assert counts.refused == 0 or len(counts.top_refusals) == 3
    counts = RunCounts(
        complete=True,
        refused=10,
        top_refusals=counts.top_refusals,
        needs_attention=True,
    )
    egress = ProcedureTerminalEgress(
        node_id="write_claims",
        kind="claims",
        verdict="delivered",
        required_authority="settle",
        claims_diagnostics=tuple(findings),
        claims_diagnostics_count=10,
        claims_diagnostics_truncated=2,
    )
    notice = BodyRestricted(
        capture_digests=("sha256:" + "1" * 64,),
        capture_kinds=("restricted.feed",),
    )

    # 1. Restricted counts aggregate all 8 held_disagrees + 2 slot_contested BEFORE top-3 cutoff.
    redacted_counts = _withheld_counts(counts, findings)
    assert redacted_counts is not None
    assert redacted_counts.top_refusals == (
        RunRefusalCount(code="held_disagrees", count=8),
        RunRefusalCount(code="slot_contested", count=2),
    )

    # 2. Restricted terminal egress clears nested claims_diagnostics completely.
    redacted_egress = _withheld_terminal_egress((egress,))
    assert redacted_egress[0].claims_diagnostics == ()
    assert redacted_egress[0].claims_diagnostics_truncated == 0
    assert redacted_egress[0].claims_diagnostics_count == 10
    assert "sec.secret" not in redacted_egress[0].model_dump_json()

    # 3. Full state and proof withholding redact both counts and nested terminal_egress.
    state = contracts.ProcedureRunState(
        run_id="RUN-" + "c" * 32,
        procedure_identity={"kind": "Procedure", "name": "sec.check"},
        procedure_artifact_digest="sha256:" + "b" * 64,
        bound_coordinate=_COORD,
        head_at_admission=_COORD,
        lane="current",
        evaluation_time="2026-11-16T00:00:00Z",
        status="succeeded",
        pending_inputs=[],
        outcomes=[],
        next_operation={"kind": "terminal"},
        findings=tuple(findings),
        counts=counts,
        terminal_egress=(egress,),
    )
    redacted_state = withhold_run_values(state, notice)
    assert redacted_state.counts is not None
    assert redacted_state.counts.top_refusals == (
        RunRefusalCount(code="held_disagrees", count=8),
        RunRefusalCount(code="slot_contested", count=2),
    )
    assert redacted_state.terminal_egress[0].claims_diagnostics == ()
    dumped_state = redacted_state.model_dump_json()
    assert "sec.secret" not in dumped_state
    assert "held-secret" not in dumped_state
    assert "incoming-secret" not in dumped_state

    redacted_proof = _withheld_dump(state.model_dump(mode="json"), notice)
    dumped_proof = json.dumps(redacted_proof)
    assert "sec.secret" not in dumped_proof
    assert "held-secret" not in dumped_proof
    assert "incoming-secret" not in dumped_proof
    assert redacted_proof["counts"]["top_refusals"] == [
        {"code": "held_disagrees", "count": 8},
        {"code": "slot_contested", "count": 2},
    ]

    # 4. Legacy v0.7.1 terminal_egress projection strips incoming_role and drops item_held.
    with_hold = egress.model_copy(
        update={
            "claims_diagnostics": (
                findings[0],
                ClaimsDiagnostic(
                    kind="item_held",
                    target="ADV-1",
                ),
            )
        }
    )
    legacy = _legacy_v071_terminal_egress((with_hold,))
    legacy_json = json.loads(legacy[0].model_dump_json())
    assert len(legacy_json["claims_diagnostics"]) == 1
    assert "incoming_role" not in legacy_json["claims_diagnostics"][0]
    assert legacy_json["claims_diagnostics"][0]["kind"] == "held_disagrees"


def test_cas_read_range_serves_large_body_linearly_without_rereading(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CasBodyStore.read_range avoids O(N^2) full-body reads across sequential 256 KiB slices."""

    import os

    from cruxible_core.storage.cas import BodyAccessContext, ContentAddressedBodyStore

    cas_root = tmp_path / "cas"
    cas_root.mkdir()
    store = ContentAddressedBodyStore(cas_root)
    size = 1024 * 1024  # 1 MiB (4 x 256 KiB ranges)
    payload = bytes(i % 251 for i in range(size))
    meta = store.store(payload)
    access = BodyAccessContext(principal_id="reader", can_read_body=True)

    # First read verifies once; warm subsequent slices read strictly their 256 KiB range via pread.
    full_reads = 0
    orig_verified = store._verified_bytes

    def counting_verified(digest: str) -> bytes:
        nonlocal full_reads
        full_reads += 1
        return orig_verified(digest)

    pread_bytes = 0
    orig_pread = os.pread

    def counting_pread(fd: int, n: int, offset: int) -> bytes:
        nonlocal pread_bytes
        chunk = orig_pread(fd, n, offset)
        pread_bytes += len(chunk)
        return chunk

    monkeypatch.setattr(store, "_verified_bytes", counting_verified)
    monkeypatch.setattr(os, "pread", counting_pread)

    step = 262_144
    reconstructed = bytearray()
    for start in range(0, size, step):
        piece, reported_size = store.read_range(meta.digest, start, start + step, access=access)
        assert reported_size == size
        reconstructed.extend(piece)

    assert bytes(reconstructed) == payload
    assert full_reads <= 1
    assert pread_bytes <= size

    # Repeated metadata() checks on the same verified object also avoid re-reading bytes.
    for _ in range(4):
        info = store.metadata(meta.digest, access=access)
        assert info.present is True and info.byte_length == size
    assert full_reads <= 1


def test_legacy_v071_run_nodes_strip_item_held_from_claims_summary() -> None:
    """Legacy v0.7.1 run cards omit the 0.7.2-only item_held key from ClaimsRunSummary.skipped."""

    from cruxible_client.contracts.operational_reads import GetRunNode
    from cruxible_client.contracts.procedures.node_summary import ClaimsRunSummary
    from cruxible_core.service.discovery.runs import _legacy_v071_run_nodes

    node = GetRunNode(
        node="write_claims",
        kind="claims",
        sequence=1,
        verdict="succeeded",
        summary=ClaimsRunSummary(
            written=3,
            revised=0,
            inverse_written=0,
            subjects_created=0,
            re_observed=0,
            no_op=0,
            retired=0,
            surfaced=0,
            downgraded=0,
            skipped={"item_held": 2, "held_disagrees": 1},
            delivery="settled",
        ),
    )
    projected = _legacy_v071_run_nodes([node])
    dumped = json.loads(projected[0].model_dump_json())
    assert dumped["summary"]["skipped"] == {"held_disagrees": 1}
    assert "item_held" not in dumped["summary"]["skipped"]


def test_ranged_document_get_reads_large_body_linearly_end_to_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end ranged Document GET never re-reads the entire body per range via metadata()."""

    from cruxible_client.contracts.documents import (
        DocumentAuthority,
        DocumentLifecycle,
        DocumentShell,
    )
    from cruxible_client.contracts.get_reads import ByteRange, GetRequest
    from cruxible_core.service.authoring.documents import (
        service_activate_playbill_proposal,
        service_propose_playbill_document,
    )
    from cruxible_core.service.discovery.get import service_playbill_get
    from cruxible_core.storage.cas import BodyAccessContext
    from tests.core_support._write_support import seed_write_surface

    instance, _owner = seed_write_surface(tmp_path)
    size = 1024 * 1024  # 1 MiB (4 x 256 KiB ranges)
    body_text = "0123456789abcdef" * (size // 16)
    body_bytes = body_text.encode("utf-8")

    body_meta = instance.store_document_body(body_bytes)
    shell = DocumentShell(
        identity="document:big-body",
        document_kind="design",
        title="Big Body",
        media_type="text/plain",
        body_digest=body_meta.digest,
        authority=DocumentAuthority(required_tier="graph_write"),
        governance_scope=("project:playbill",),
        lifecycle=DocumentLifecycle(revision=1),
    )
    proposed = service_propose_playbill_document(
        instance,
        shell=shell,
        actor_id="owner",
        proposal_name="seed-big-body",
        timestamp="2026-12-09T00:00:00.000000Z",
    )
    assert proposed.proposal is not None
    service_activate_playbill_proposal(
        instance,
        proposal_id=proposed.proposal.admission.proposal_id,
        activated_by="owner",
    )

    raw_store = instance.body_store()
    full_reads = 0
    orig_verified = raw_store._verified_bytes

    def counting_verified(digest: str) -> bytes:
        nonlocal full_reads
        full_reads += 1
        return orig_verified(digest)

    monkeypatch.setattr(raw_store, "_verified_bytes", counting_verified)

    access = BodyAccessContext(principal_id="reader", can_read_body=True)
    step = 262_144
    reconstructed: list[str] = []
    for start in range(0, size, step):
        res = service_playbill_get(
            instance,
            request=GetRequest(
                ref="Document:big-body",
                detail="body",
                range=ByteRange(start=start, end=start + step),
                surface="cli",
            ),
            access=access,
        )
        assert res.body is not None and res.body.text is not None
        assert res.body.size == size
        reconstructed.append(res.body.text)

    assert "".join(reconstructed) == body_text
    assert full_reads <= 1, f"expected <= 1 full body read across 4 ranges, got {full_reads}"
