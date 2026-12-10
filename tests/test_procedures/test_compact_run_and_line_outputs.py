"""Tests for compact ProcedureRun summary and `cruxible line run --json` / `--full`."""

from __future__ import annotations

import json
from datetime import UTC, datetime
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
