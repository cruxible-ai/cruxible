"""Compact MCP content[0].text rendering and hard payload byte budgets."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from typing import Any

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from cruxible_client import contracts
from cruxible_client.contracts.compact_query import (
    QueryClaim,
    QueryColumn,
    QueryReceipt,
    QueryResultRecord,
)
from cruxible_client.contracts.get_reads import GetCoordinate
from cruxible_client.contracts.read_values import TruncatedText, WholeValueRead
from cruxible_client.contracts.write import ChangeOutcome, WriteOutcome
from cruxible_core.mcp import handlers
from cruxible_core.mcp.server import create_server

_COORD = contracts.AcceptedCoordinate(
    git_oid="6c3a0aec002a75e310da6722b69d58d516670e8e7c6b3009dd67d06a09583ddc",
    semantic_root="sha256:" + "b" * 64,
    generation_root="sha256:" + "c" * 64,
    compiler_digest="sha256:" + "d" * 64,
)
_ATTEST_HEAD = "sha256:" + "a" * 64
_RESULT_DIGEST = "sha256:" + "e" * 64


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


def _healthy_next_status(**overrides: Any) -> contracts.NextStatus:
    base: dict[str, Any] = {
        "blocking": False,
        "instance": contracts.NextHealth(state="active"),
        "floor": contracts.NextHealth(state="current", detail={"generation": 42}),
        "ledger_mirror": contracts.NextHealth(state="not_configured"),
        "provider_lane": contracts.NextHealth(state="available"),
        "procedure_catalog": contracts.NextHealth(state="complete"),
        "compiler": contracts.NextHealth(
            state="current",
            detail={
                "accepted_compiler_digest": _COORD.compiler_digest,
                "accepted_compiler_revision": "based-on-observation-carry",
                "running_compiler_digest": _COORD.compiler_digest,
                "running_compiler_revision": "based-on-observation-carry",
            },
        ),
        "line_dispatch": contracts.NextHealth(state="idle"),
        "consumers": contracts.NextHealth(
            state="current",
            detail={
                "workers": [
                    {
                        "kind": "next",
                        "state": "running",
                        "facts": {"initialized": True, "state": "running"},
                        "evidence": {"initialized": True, "state": "running"},
                        "prediction": {"initialized": True, "state": "running"},
                        "line_inputs": {"initialized": True, "state": "running"},
                        "line_upgrades": {"generation": 42, "state": "running"},
                        "run_failures": {"run_failures_pending": False, "state": "running"},
                        "settled_refusals": {"settled_counts_pending": False, "state": "running"},
                    }
                ]
            },
        ),
        "triggers": contracts.NextHealth(
            state="scheduled",
            detail={
                "scheduled": {
                    "evidence.sweep": ["Trigger:evidence-sweep"],
                    "floor.refresh": ["Trigger:floor-refresh"],
                    "prediction.anchor_retry": ["Trigger:prediction-anchor-retry"],
                }
            },
        ),
        "held": 0,
    }
    base.update(overrides)
    return contracts.NextStatus(**base)


def _citation_drifted_item(index: int) -> contracts.NextItem:
    claim_id = f"CLM-{index:032x}"
    citation_id = f"sha256:{index + 1:064x}"
    citation_handle = f"{index + 1:012x}"
    subject = f"arch.decision/dec-{index:02d}-storage-engine"
    predicate = "arch.decision.rationale"
    source_id = "doc-docs-architecture.md"
    coord_dict = _COORD.model_dump(mode="json")
    return contracts.NextItem(
        item_id=f"sha256:{index + 1000:064x}",
        severity="repair",
        reason="citation_drifted",
        subject_identity=f"Claim:{claim_id}",
        related_identities=[citation_id, f"subjects/{subject}.json"],
        detail={
            "accepted_claim_identity": f"Claim:{claim_id}",
            "accepted_coordinate": coord_dict,
            "citation_id": citation_id,
            "drift_state": "changed",
            "exact_occurrence_count": 0,
            "exact_occurrence_spans": [],
            "expected_commitment_digest": f"sha256:{index + 2000:064x}",
            "logical_source": {
                "identity": source_id,
                "plane": "external",
                "tag": "playbill-logical-source-identity-v1",
            },
            "observed_window_digest": f"sha256:{index + 3000:064x}",
            "original_span": {"end_byte": 240, "start_byte": 120},
            "predicate": predicate,
        },
        repair=contracts.NextRepair(
            operation="cruxible.rebind",
            target=f"Claim:{claim_id}",
            required_change="rebind_or_retire_drifted_claim",
            arguments={
                "citation": citation_handle,
                "claim_id": claim_id,
                "source_id": source_id,
            },
            command=(
                f'cruxible_write(changes=[{{"op": "rebind", "target": "{claim_id}", '
                f'"citation": "{citation_handle}", '
                f'"evidence": {{"kind": "file", "file": "<FILE#ANCHOR>"}}}}], '
                'because="<TEXT>")'
            ),
            operands_to_add=("file", "because"),
            alternatives=(
                contracts.NextRepair(
                    operation="cruxible.set",
                    target=f"Claim:{claim_id}",
                    required_change="set_new_value_with_new_evidence",
                    arguments={
                        "claim_id": claim_id,
                        "field": predicate,
                        "role": "observation",
                        "subject": subject,
                    },
                    command=(
                        f'cruxible_set(subject="{subject}", field="{predicate}", '
                        'value="<VALUE>", role="observation", '
                        'evidence={"kind": "file", "file": "<FILE#ANCHOR>"}, '
                        'because="<TEXT>")'
                    ),
                    operands_to_add=("value", "file", "because"),
                ),
                contracts.NextRepair(
                    operation="cruxible.claim.retire",
                    target=f"Claim:{claim_id}",
                    required_change="retire_claim_with_attribution",
                    arguments={
                        "claim_id": claim_id,
                        "expected_coordinate": coord_dict,
                    },
                    command=f'cruxible_retire(target="{claim_id}", because="<TEXT>")',
                    operands_to_add=("because",),
                ),
            ),
        ),
    )


async def _call_via_protocol(
    server: Any,
    tool_name: str,
    arguments: dict[str, Any],
) -> tuple[str, dict[str, Any]]:
    import jsonschema

    async with create_connected_server_and_client_session(server._mcp_server) as session:
        await session.initialize()
        tools = await session.list_tools()
        tool_schema = next(t.outputSchema for t in tools.tools if t.name == tool_name)
        assert tool_schema is not None
        result = await session.call_tool(tool_name, arguments)
        assert not result.isError, result
        assert len(result.content) == 1
        text = result.content[0].text  # type: ignore[union-attr]
        assert isinstance(result.structuredContent, dict)
        jsonschema.validate(result.structuredContent, tool_schema)
        return text, result.structuredContent


def test_empty_cruxible_next_fits_under_1kb_and_omits_healthy_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cruxible_client.contracts.primitives import compact_json

    empty_result = contracts.NextResult(
        coordinate=_COORD,
        evaluation_time="2026-10-01T00:00:00Z",
        observed_domains=[
            "accepted_state",
            "workspace_floor",
            "workspace_sources",
            "workspace_projections",
        ],
        unobserved_domains=[],
        status=_healthy_next_status(),
        items=[],
        total_items=0,
        next_cursor=None,
        result_digest=_RESULT_DIGEST,
        attestation_head_digest=_ATTEST_HEAD,
    )
    monkeypatch.setattr(handlers, "handle_playbill_next", lambda *_a, **_k: empty_result)
    server = create_server()

    text, structured = _run(_call_via_protocol(server, "cruxible_next", {"instance_id": "inst_1"}))
    raw_bytes = len(text.encode("utf-8"))
    struct_bytes = len(compact_json(structured).encode("utf-8"))
    pretty_bytes = len(json.dumps(empty_result.model_dump(mode="json"), indent=2).encode("utf-8"))

    assert raw_bytes <= 1_024, f"empty cruxible_next text was {raw_bytes} bytes (budget 1024)"
    assert struct_bytes <= 1_024, (
        f"empty cruxible_next structuredContent was {struct_bytes} bytes (budget 1024)"
    )
    assert text == compact_json(structured)
    assert raw_bytes < pretty_bytes // 5
    parsed = json.loads(text)
    assert parsed["coordinate"] == {"git_oid": _COORD.git_oid[:12]}
    assert parsed["total_items"] == 0
    assert "next_cursor" not in parsed
    assert parsed["result_digest"] == _RESULT_DIGEST
    assert parsed["items"] == []
    assert "status" not in parsed
    assert "unobserved_domains" not in parsed
    assert "status" not in structured


def test_cruxible_next_keeps_status_only_for_degraded_or_unobserved_facets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    degraded = contracts.NextResult(
        coordinate=_COORD,
        evaluation_time="2026-10-01T00:00:00Z",
        observed_domains=["accepted_state"],
        unobserved_domains=["workspace_floor", "workspace_sources"],
        status=_healthy_next_status(
            floor=contracts.NextHealth(
                state="stale",
                detail={"behind_generations": 3},
                repair=contracts.NextRepair(
                    operation="cruxible.floor.export",
                    target="workspace_floor",
                    required_change="export_floor",
                    command='cruxible_floor_export(mode="write")',
                ),
            ),
            held=2,
        ),
        items=[],
        total_items=0,
        next_cursor=None,
        result_digest=_RESULT_DIGEST,
        attestation_head_digest=_ATTEST_HEAD,
    )
    monkeypatch.setattr(handlers, "handle_playbill_next", lambda *_a, **_k: degraded)
    server = create_server()

    text, _structured = _run(_call_via_protocol(server, "cruxible_next", {"instance_id": "inst_1"}))
    assert len(text.encode("utf-8")) <= 1_024
    parsed = json.loads(text)
    assert parsed["unobserved_domains"] == ["workspace_floor", "workspace_sources"]
    assert parsed["status"]["held"] == 2
    assert parsed["status"]["floor"]["state"] == "stale"
    assert parsed["status"]["floor"]["repair"]["command"] == 'cruxible_floor_export(mode="write")'
    # Healthy facets stay omitted.
    assert "compiler" not in parsed["status"]
    assert "triggers" not in parsed["status"]
    assert "consumers" not in parsed["status"]


def test_28_citation_drifted_cruxible_next_fits_under_12kb(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    items = [_citation_drifted_item(i) for i in range(28)]
    drifted_result = contracts.NextResult(
        coordinate=_COORD,
        evaluation_time="2026-10-01T00:00:00Z",
        observed_domains=[
            "accepted_state",
            "workspace_floor",
            "workspace_sources",
            "workspace_projections",
        ],
        unobserved_domains=[],
        status=_healthy_next_status(),
        items=items,
        total_items=28,
        next_cursor=None,
        result_digest=_RESULT_DIGEST,
        attestation_head_digest=_ATTEST_HEAD,
    )
    monkeypatch.setattr(handlers, "handle_playbill_next", lambda *_a, **_k: drifted_result)
    server = create_server()

    from cruxible_client.contracts.primitives import compact_json

    text, structured = _run(_call_via_protocol(server, "cruxible_next", {"instance_id": "inst_1"}))
    raw_bytes = len(text.encode("utf-8"))
    struct_bytes = len(compact_json(structured).encode("utf-8"))
    pretty_bytes = len(json.dumps(drifted_result.model_dump(mode="json"), indent=2).encode("utf-8"))

    assert raw_bytes <= 12_288, (
        f"28 citation_drifted cruxible_next text was {raw_bytes} bytes (budget 12288)"
    )
    assert struct_bytes <= 12_288, (
        f"28 citation_drifted cruxible_next structured was {struct_bytes} bytes (budget 12288)"
    )
    assert text == compact_json(structured)
    assert pretty_bytes > 100_000
    assert "accepted_coordinate" not in text
    assert "expected_coordinate" not in text
    assert "playbill-next-item-v1" not in text

    parsed = json.loads(text)
    assert parsed["total_items"] == 28
    assert len(parsed["items"]) == 28
    first = parsed["items"][0]
    assert first["severity"] == "repair"
    assert first["reason"] == "citation_drifted"
    assert first["subject_identity"] == f"Claim:CLM-{0:032x}"
    assert "related_identities" not in first
    assert first["detail"] == {
        "drift_state": "changed",
        "logical_source": "external:doc-docs-architecture.md",
        "field_ref": "arch.decision/dec-00-storage-engine#rationale",
    }
    assert first["repair"]["operation"] == "cruxible.rebind"
    assert first["repair"]["arguments"] == {"citation": f"{1:012x}"}
    assert "cruxible_write" in first["repair"]["command"]
    assert first["repair"]["operands_to_add"] == ["file", "because"]
    assert first["repair"]["alternatives"] == [
        {"operation": "cruxible.set"},
        {"operation": "cruxible.claim.retire"},
    ]
    second = parsed["items"][1]
    assert second["repair"]["operation"] == "cruxible.rebind"
    assert second["repair"]["arguments"] == {"citation": f"{2:012x}"}
    assert "command" not in second["repair"]
    assert "alternatives" not in second["repair"]
    assert len(structured["items"]) == 28
    assert "accepted_coordinate" not in structured["items"][0]["detail"]


def test_cruxible_next_retains_stale_inputs_concisely(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dep_item = contracts.NextItem(
        item_id="sha256:" + "9" * 64,
        severity="repair",
        reason="claim_dependency_stale",
        subject_identity="Claim:CLM-" + "1" * 32,
        related_identities=["Claim:CLM-" + "2" * 32],
        detail={
            "stale_inputs": [
                {
                    "source_claim_identity": "Claim:CLM-" + "2" * 32,
                    "used_artifact_digest": "sha256:" + "3" * 64,
                    "current_artifact_digest": "sha256:" + "4" * 64,
                    "impact_reasons": ["revised"],
                    "lineage_complete": True,
                }
            ]
        },
        repair=contracts.NextRepair(
            operation="cruxible.get",
            target="Claim:CLM-" + "1" * 32,
            required_change="read_what_changed_then_judge_the_claim",
            arguments={"claim_id": "CLM-" + "1" * 32, "ref": "CLM-" + "2" * 32},
            command=f'cruxible_get(ref="CLM-{"2" * 32}")',
            alternatives=(
                contracts.NextRepair(
                    operation="cruxible.claim.retire",
                    target="Claim:CLM-" + "1" * 32,
                    required_change="retire_claim_with_attribution",
                    arguments={"claim_id": "CLM-" + "1" * 32},
                    command=f'cruxible_retire(target="CLM-{"1" * 32}", because="<TEXT>")',
                    operands_to_add=("because",),
                ),
            ),
        ),
    )
    result = contracts.NextResult(
        coordinate=_COORD,
        evaluation_time="2026-10-01T00:00:00Z",
        observed_domains=["accepted_state"],
        unobserved_domains=[],
        status=_healthy_next_status(),
        items=[dep_item],
        total_items=1,
        next_cursor=None,
        result_digest=_RESULT_DIGEST,
        attestation_head_digest=_ATTEST_HEAD,
    )
    monkeypatch.setattr(handlers, "handle_playbill_next", lambda *_a, **_k: result)
    server = create_server()

    text, _ = _run(_call_via_protocol(server, "cruxible_next", {"instance_id": "inst_1"}))
    parsed = json.loads(text)
    item = parsed["items"][0]
    assert item["detail"]["stale_inputs"] == [
        {
            "source_claim_identity": "Claim:CLM-" + "2" * 32,
            "impact_reasons": ["revised"],
        }
    ]
    assert item["repair"]["operation"] == "cruxible.get"
    assert item["repair"]["command"] == f'cruxible_get(ref="CLM-{"2" * 32}")'
    assert item["repair"]["alternatives"] == [
        {
            "operation": "cruxible.claim.retire",
            "command": f'cruxible_retire(target="CLM-{"1" * 32}", because="<TEXT>")',
            "operands_to_add": ["because"],
        }
    ]


def test_85_change_accepted_cruxible_write_fits_under_10kb(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    long_before = "Previous architectural rationale describing legacy pooling limits. " * 6
    long_after = "Updated architectural rationale describing PgBouncer transaction pooling. " * 6
    changes = tuple(
        ChangeOutcome(
            op="create",
            subject=f"arch.decision/dec-{i:02d}",
            resolved="created",
        )
        for i in range(15)
    ) + tuple(
        ChangeOutcome(
            op="set",
            subject=f"arch.decision/dec-{i % 15:02d}",
            field=f"f{i // 15}",
            predicate=f"arch.decision.f{i // 15}",
            before=long_before if i % 3 == 0 else None,
            after=long_after,
            claim=f"CLM-{i:032x}",
            revises=f"CLM-{i:032x}" if i % 3 == 0 else None,
            verdict="supported",
            capture=f"CAP-{i:012x}",
            role="observation",
        )
        for i in range(70)
    )
    assert len(changes) == 85
    outcome = WriteOutcome(
        status="accepted",
        changes=changes,
        coordinate=GetCoordinate(git_oid="a" * 12, generation=12),
        base=GetCoordinate(git_oid="b" * 12, generation=11),
        next='cruxible_get(ref="arch.decision/dec-00")',
    )
    monkeypatch.setattr(handlers, "handle_playbill_write", lambda *_a, **_k: outcome)
    server = create_server()

    from cruxible_client.contracts.primitives import compact_json

    text, structured = _run(
        _call_via_protocol(
            server,
            "cruxible_write",
            {"instance_id": "inst_1", "because": "Bulk update", "changes": []},
        )
    )
    raw_bytes = len(text.encode("utf-8"))
    struct_bytes = len(compact_json(structured).encode("utf-8"))
    pretty_bytes = len(json.dumps(outcome.model_dump(mode="json"), indent=2).encode("utf-8"))

    assert raw_bytes <= 10_240, (
        f"85-change cruxible_write text was {raw_bytes} bytes (budget 10240)"
    )
    assert struct_bytes <= 10_240, (
        f"85-change cruxible_write structuredContent was {struct_bytes} bytes (budget 10240)"
    )
    assert text == compact_json(structured)
    assert pretty_bytes > 40_000
    assert long_before not in text
    assert long_after not in text
    parsed = json.loads(text)
    assert parsed["status"] == "accepted"
    assert parsed["coordinate"] == {"git_oid": "a" * 12, "generation": 12}
    assert parsed["base"] == {"git_oid": "b" * 12, "generation": 11}
    assert len(parsed["changes"]) == 85
    first_set = parsed["changes"][15]
    assert first_set["op"] == "set"
    assert first_set["subject"] == "arch.decision/dec-00"
    assert first_set["field"] == "f0"
    assert first_set["claim"] == f"CLM-{0:032x}"
    assert "revises" not in first_set
    assert "verdict" not in first_set
    assert "before" not in first_set and "after" not in first_set
    assert "after" not in structured["changes"][15]


def test_85_change_dry_run_cruxible_write_fits_under_10kb(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cruxible_client.contracts.primitives import compact_json

    long_before = "Previous architectural rationale describing legacy pooling limits. " * 6
    long_after = "Updated architectural rationale describing PgBouncer transaction pooling. " * 6
    changes = tuple(
        ChangeOutcome(
            op="set",
            subject=f"arch.item/i-{i:02d}",
            field="summary",
            predicate="arch.item.summary",
            before=long_before,
            after=long_after,
            claim=f"CLM-{i:032x}",
            revises=f"CLM-{i:032x}",
            verdict="supported",
        )
        for i in range(85)
    )
    outcome = WriteOutcome(
        status="would_accept",
        changes=changes,
        coordinate=GetCoordinate(git_oid="a" * 12, generation=12),
    )
    monkeypatch.setattr(handlers, "handle_playbill_write", lambda *_a, **_k: outcome)
    server = create_server()

    text, structured = _run(
        _call_via_protocol(
            server,
            "cruxible_write",
            {"instance_id": "inst_1", "because": "Bulk dry run", "changes": [], "dry_run": True},
        )
    )
    assert len(text.encode("utf-8")) <= 10_240
    assert len(compact_json(structured).encode("utf-8")) <= 10_240
    assert long_before not in text
    assert long_after not in text


def test_85_all_set_accepted_cruxible_write_fits_under_10kb(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prose = "Detailed service invariant prose that should not be echoed back on accept. " * 6
    changes = tuple(
        ChangeOutcome(
            op="set",
            subject=f"arch.item/i-{i:02d}",
            field="summary",
            predicate="arch.item.summary",
            before=None,
            after=prose,
            claim=f"CLM-{i:032x}",
            verdict="supported",
            capture=f"CAP-{i:012x}",
            role="observation",
        )
        for i in range(85)
    )
    outcome = WriteOutcome(
        status="accepted",
        changes=changes,
        coordinate=GetCoordinate(git_oid="a" * 12, generation=12),
        base=GetCoordinate(git_oid="b" * 12, generation=11),
    )
    monkeypatch.setattr(handlers, "handle_playbill_write", lambda *_a, **_k: outcome)
    server = create_server()

    text, _ = _run(
        _call_via_protocol(
            server,
            "cruxible_write",
            {"instance_id": "inst_1", "because": "Bulk set", "changes": []},
        )
    )
    assert len(text.encode("utf-8")) <= 10_240
    assert prose not in text


def test_non_accepted_write_retains_before_after_and_non_supported_verdict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    outcome = WriteOutcome(
        status="would_accept",
        changes=(
            ChangeOutcome(
                op="set",
                subject="arch.item/i-1",
                field="status",
                predicate="arch.item.status",
                before="draft",
                after="active",
                claim="CLM-" + "1" * 32,
                revises="CLM-" + "1" * 32,
                verdict="uncovered",
            ),
        ),
        coordinate=GetCoordinate(git_oid="a" * 12, generation=12),
    )
    monkeypatch.setattr(handlers, "handle_playbill_write", lambda *_a, **_k: outcome)
    server = create_server()

    text, _ = _run(
        _call_via_protocol(
            server,
            "cruxible_write",
            {"instance_id": "inst_1", "because": "Preview", "changes": [], "dry_run": True},
        )
    )
    parsed = json.loads(text)
    change = parsed["changes"][0]
    assert change["before"] == "draft"
    assert "after" not in change
    assert change["verdict"] == "uncovered"
    assert change["revises"] == "CLM-" + "1" * 32


def test_cruxible_query_claims_true_does_not_duplicate_long_row_strings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    long_short = "Service invariant prose under five hundred characters. " * 6
    long_preview = "Truncated architectural rationale preview text. " * 10
    claim_short_id = "CLM-" + "1" * 32
    claim_trunc_id = "CLM-" + "2" * 32
    claim_overturned_id = "CLM-" + "3" * 32
    overturned_val = "Legacy superseded rationale that differs from the winning value."

    query_result = QueryResultRecord(
        kind="arch.decision",
        columns=(
            QueryColumn(name="summary", predicate="arch.decision.summary", type="string"),
            QueryColumn(name="rationale", predicate="arch.decision.rationale", type="string"),
            QueryColumn(name="empty_col", predicate="arch.decision.empty_col", type="string"),
        ),
        rows=(
            {
                "subject": "arch.decision/dec-1",
                "subject_id": "dec-1",
                "summary": long_short,
                "rationale": TruncatedText(
                    truncated=True,
                    preview=long_preview,
                    length=900,
                ),
                "empty_col": None,
                "flags": [],
                "claims": {
                    "summary": [
                        QueryClaim(
                            claim=claim_short_id,
                            value=long_short,
                            verdict="supported",
                            status="accepted",
                            role="observation",
                        ),
                        QueryClaim(
                            claim=claim_overturned_id,
                            value=overturned_val,
                            verdict="contradicted",
                            status="overturned",
                            role="observation",
                        ),
                    ],
                    "rationale": [
                        QueryClaim(
                            claim=claim_trunc_id,
                            value=TruncatedText(
                                truncated=True,
                                preview=long_preview,
                                length=900,
                                read_whole=WholeValueRead(ref=claim_trunc_id, at=_COORD.git_oid),
                            ),
                            verdict="supported",
                            status="accepted",
                            role="observation",
                        )
                    ],
                },
            },
        ),
        truncated=False,
        next_cursor=None,
        remaining=0,
        capped=(),
        notes=(),
        receipt=QueryReceipt(
            mode="inline",
            spec_digest="sha256:" + "f" * 64,
            coordinate=_COORD,
            evaluation_time=datetime(2026, 10, 1, tzinfo=UTC),
        ),
    )
    monkeypatch.setattr(handlers, "handle_playbill_query", lambda *_a, **_k: query_result)
    server = create_server()

    text, structured = _run(
        _call_via_protocol(
            server,
            "cruxible_query",
            {"instance_id": "inst_1", "kind": "arch.decision", "claims": True},
        )
    )
    # Neither the long string nor the truncated preview is duplicated in content[0].text.
    assert text.count(long_short) == 1
    assert text.count(long_preview) == 1
    assert "\n" not in text

    parsed = json.loads(text)
    row = parsed["rows"][0]
    assert "empty_col" not in row
    assert "flags" not in row
    assert row["summary"] == long_short
    summary_claims = row["claims"]["summary"]
    assert summary_claims[0] == {
        "claim": claim_short_id,
        "verdict": "supported",
        "status": "accepted",
        "role": "observation",
    }
    assert "value" not in summary_claims[0]
    # Differing overturned claim keeps its value so nothing actionable is lost.
    assert summary_claims[1]["value"] == overturned_val
    rationale_claim = row["claims"]["rationale"][0]
    assert rationale_claim == {
        "claim": claim_trunc_id,
        "verdict": "supported",
        "status": "accepted",
        "role": "observation",
    }
    assert "value" not in rationale_claim
    from cruxible_client.contracts.primitives import compact_json

    assert text == compact_json(structured)
    assert "value" not in structured["rows"][0]["claims"]["summary"][0]
    assert structured["rows"][0]["claims"]["summary"][1]["value"] == overturned_val


def test_grouped_citation_source_unobserved_and_multi_stale_inputs_stay_compact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cruxible_client.contracts.primitives import compact_json

    source_id = "doc-feeds-rfc-08-session-migration.md-069a7d24d0a8"
    expected_digest = "sha256:" + "a" * 64
    prose = "Detailed architectural rationale describing session cookie migration rules. " * 4
    findings = [
        contracts.NextFinding(
            severity="warning",
            reason="citation_source_unobserved",
            subject_identity=f"Claim:CLM-{i + 1:032x}",
            detail={"expected_source_digest": expected_digest, "source_id": source_id},
            repair=contracts.NextRepair(
                operation="cruxible.set",
                target=f"Claim:CLM-{i + 1:032x}",
                required_change="re_ground_claim",
                arguments={
                    "subject": f"arch.decision/d{i:02d}",
                    "field": "arch.decision.rationale",
                    "role": "normative",
                },
                command=(
                    f'cruxible_set(subject="arch.decision/d{i:02d}", '
                    f'field="arch.decision.rationale", value="{prose}", '
                    'role="normative", because="<TEXT>")'
                ),
                operands_to_add=("because",),
            ),
        )
        for i in range(10)
    ]
    unobserved_item = contracts.NextItem(
        item_id="sha256:" + "b" * 64,
        severity="warning",
        reason="citation_source_unobserved",
        subject_identity="Claim:CLM-" + "0" * 32,
        related_identities=[
            *(f"Claim:CLM-{i + 1:032x}" for i in range(10)),
            *(f"sha256:{i + 50:064x}" for i in range(10)),
        ],
        detail={"expected_source_digest": expected_digest, "source_id": source_id},
        repair=contracts.NextRepair(
            operation="cruxible.set",
            target="Claim:CLM-" + "0" * 32,
            required_change="re_ground_claim",
            arguments={
                "subject": "arch.premise/p1",
                "field": "arch.premise.summary",
                "role": "normative",
            },
            command=(
                'cruxible_set(subject="arch.premise/p1", field="arch.premise.summary", '
                'value="P1 summary", role="normative", because="<TEXT>")'
            ),
            operands_to_add=("because",),
        ),
        findings=findings,
    )
    stale_ids = [f"Claim:CLM-{i + 100:032x}" for i in range(6)]
    stale_item = contracts.NextItem(
        item_id="sha256:" + "c" * 64,
        severity="repair",
        reason="claim_dependency_stale",
        subject_identity="Claim:CLM-" + "e" * 32,
        related_identities=stale_ids,
        detail={
            "stale_inputs": [
                {
                    "source_claim_identity": cid,
                    "impact_reasons": ["cruxible.impact.source_superseded"],
                }
                for cid in stale_ids
            ]
        },
        repair=contracts.NextRepair(
            operation="cruxible.get",
            target="Claim:CLM-" + "e" * 32,
            required_change="read_what_changed_then_judge_the_claim",
            arguments={
                "claim_id": "CLM-" + "e" * 32,
                "ref": stale_ids[0].removeprefix("Claim:"),
            },
            command=f'cruxible_get(ref="{stale_ids[0].removeprefix("Claim:")}")',
            alternatives=(
                *(
                    contracts.NextRepair(
                        operation="cruxible.get",
                        target="Claim:CLM-" + "e" * 32,
                        required_change="read_what_changed_then_judge_the_claim",
                        arguments={
                            "claim_id": "CLM-" + "e" * 32,
                            "ref": cid.removeprefix("Claim:"),
                        },
                        command=f'cruxible_get(ref="{cid.removeprefix("Claim:")}")',
                    )
                    for cid in stale_ids[1:]
                ),
                contracts.NextRepair(
                    operation="cruxible.claim.retire",
                    target="Claim:CLM-" + "e" * 32,
                    required_change="retire_claim_with_attribution",
                    arguments={"claim_id": "CLM-" + "e" * 32},
                    command=f'cruxible_retire(target="CLM-{"e" * 32}", because="<TEXT>")',
                    operands_to_add=("because",),
                ),
            ),
        ),
    )
    result = contracts.NextResult(
        coordinate=_COORD,
        evaluation_time="2026-10-01T00:00:00Z",
        observed_domains=["accepted_state"],
        unobserved_domains=[],
        status=_healthy_next_status(),
        items=[unobserved_item, stale_item],
        total_items=2,
        next_cursor=None,
        result_digest=_RESULT_DIGEST,
        attestation_head_digest=_ATTEST_HEAD,
    )
    monkeypatch.setattr(handlers, "handle_playbill_next", lambda *_a, **_k: result)
    server = create_server()

    text, structured = _run(_call_via_protocol(server, "cruxible_next", {"instance_id": "inst_1"}))
    assert text == compact_json(structured)
    assert prose not in text
    assert expected_digest not in text
    unobs, stale = structured["items"]
    assert "related_identities" not in unobs
    assert unobs["detail"] == {"source_id": source_id, "field_ref": "arch.premise/p1#summary"}
    child0 = unobs["findings"][0]
    assert "severity" not in child0 and "reason" not in child0
    assert child0["detail"] == {"field_ref": "arch.decision/d00#rationale"}
    assert child0["repair"] == {"operation": "cruxible.set"}
    assert "related_identities" not in stale
    assert stale["repair"]["operation"] == "cruxible.get"
    assert stale["repair"]["alternatives"] == [
        {"operation": "cruxible.get"},
        {
            "operation": "cruxible.claim.retire",
            "command": f'cruxible_retire(target="CLM-{"e" * 32}", because="<TEXT>")',
            "operands_to_add": ["because"],
        },
    ]


def test_default_profile_tools_emit_compact_single_line_json(
    monkeypatch: pytest.MonkeyPatch,
    mcp_daemon: object,
) -> None:
    from cruxible_client.contracts.primitives import compact_json

    server = create_server()
    text, structured = _run(_call_via_protocol(server, "cruxible_server_info", {}))
    assert "\n" not in text
    assert text == compact_json(structured)
    parsed = json.loads(text)
    assert parsed["adapter_version"] == structured["adapter_version"]


def test_cruxible_orient_and_policies_compact_text_and_structured_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cruxible_client.contracts.orient import OrientResult, OrientYou
    from cruxible_client.contracts.policy_rows import PolicyInForce
    from cruxible_client.contracts.primitives import compact_json

    default_orient = OrientResult(
        instance="inst_1",
        coordinate=_COORD,
        generation=12,
        proposed_at=datetime(2026, 10, 1, tzinfo=UTC),
        evaluation_time=datetime(2026, 10, 1, tzinfo=UTC),
        you=OrientYou(actor=None, can_author=False),
        kinds=(),
        queries=(),
        truncated=False,
        next=(),
    )
    policies = tuple(
        PolicyInForce(
            placement="standalone" if i == 0 else "embedded",
            policy_kind="approval_policy" if i == 0 else "claim_evidence_admission_policy",
            declaring_artifact_identity=(
                "ApprovalPolicy:instance" if i == 0 else f"ClaimType:arch.item.field_{i:02d}"
            ),
            declaring_artifact_kind="ApprovalPolicy" if i == 0 else "ClaimType",
            declaring_artifact_digest=f"sha256:{i + 1:064x}",
            path=(
                "governance/approval-policy.json"
                if i == 0
                else f"claim-types/arch.item.field_{i:02d}.json"
            ),
            field_path="/" if i == 0 else "/evidence_admission_policy",
            policy={
                "tag": "playbill-approval-policy-v1"
                if i == 0
                else "playbill-claim-evidence-admission-policy-v1",
                "mode": "self_approval_allowed" if i == 0 else "admitted_only",
                "unused": None,
                "empty_list": [],
            },
        )
        for i in range(40)
    )
    policies_orient = OrientResult(
        instance="inst_1",
        coordinate=_COORD,
        generation=12,
        proposed_at=datetime(2026, 10, 1, tzinfo=UTC),
        evaluation_time=datetime(2026, 10, 1, tzinfo=UTC),
        section="policies",
        policies=policies,
        truncated=False,
        next=(),
    )

    monkeypatch.setattr(
        handlers,
        "handle_playbill_orient",
        lambda *_a, **kw: policies_orient if kw.get("section") == "policies" else default_orient,
    )
    server = create_server()

    def_text, def_struct = _run(
        _call_via_protocol(server, "cruxible_orient", {"instance_id": "inst_1"})
    )
    assert def_text == compact_json(def_struct)
    assert "playbill-orient-v1" not in def_text
    assert "semantic_root" not in def_text
    assert def_struct["coordinate"] == {"git_oid": _COORD.git_oid[:12]}
    # Required nullable field OrientYou.actor=None stays intact.
    assert def_struct["you"] == {"actor": None, "can_author": False}
    assert "truncated" not in def_struct
    assert "next" not in def_struct
    assert "queries" not in def_struct

    pol_text, pol_struct = _run(
        _call_via_protocol(
            server,
            "cruxible_orient",
            {"instance_id": "inst_1", "section": "policies"},
        )
    )
    assert pol_text == compact_json(pol_struct)
    raw_pretty_bytes = len(
        json.dumps(policies_orient.model_dump(mode="json"), indent=2).encode("utf-8")
    )
    compact_bytes = len(pol_text.encode("utf-8"))
    assert compact_bytes < raw_pretty_bytes * 0.6
    assert "playbill-policy-in-force-v1" not in pol_text
    assert "declaring_artifact_digest" not in pol_text
    assert "playbill-approval-policy-v1" not in pol_text
    assert "playbill-claim-evidence-admission-policy-v1" not in pol_text
    assert len(pol_struct["policies"]) == 40
    assert pol_struct["policies"][0] == {
        "placement": "standalone",
        "policy_kind": "approval_policy",
        "declaring_artifact_identity": "ApprovalPolicy:instance",
        "declaring_artifact_kind": "ApprovalPolicy",
        "path": "governance/approval-policy.json",
        "field_path": "/",
        "policy": {"mode": "self_approval_allowed"},
    }


def test_cruxible_get_compacts_summary_why_dependents_and_evidence(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    from cruxible_client.contracts.get_reads import GetRequest
    from cruxible_client.contracts.primitives import compact_json
    from cruxible_client.contracts.write import WriteRequest
    from cruxible_core.service.authoring.write_verbs import service_playbill_write
    from cruxible_core.service.discovery.get import service_playbill_get
    from cruxible_core.storage.cas import BodyAccessContext
    from tests.core_support._write_support import KIND, caller, seed_write_surface

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    instance, _ = seed_write_surface(state_dir)
    access = BodyAccessContext(principal_id="mcp-test", can_read_body=True)
    p1 = f"{KIND}/p1"
    dep = f"{KIND}/dep-1"
    written = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Seed premise and dependent for MCP get compaction.",
                "changes": [
                    {"op": "set", "subject": p1, "field": "status", "value": "ready"},
                    {"op": "set", "subject": p1, "field": "title", "value": "Premise one"},
                    {
                        "op": "set",
                        "subject": dep,
                        "field": "status",
                        "value": "ready",
                        "based_on": [f"{p1}#status"],
                    },
                ],
            }
        ),
        caller=caller(),
    )
    claim_id = next(c.claim for c in written.changes if c.subject == p1 and c.field == "status")
    assert claim_id is not None

    raw_by_key: dict[tuple[str, str], dict[str, Any]] = {}

    class _ServiceClient:
        def get(self, instance_id: str, *, request: GetRequest) -> Any:
            assert instance_id == "inst_1"
            res = service_playbill_get(instance, request=request, access=access)
            raw_by_key[(request.ref, request.detail)] = res.model_dump(mode="json")
            return res

    monkeypatch.setattr(handlers, "_get_client", lambda: _ServiceClient())
    server = create_server()

    # 1. summary (subject & claim)
    subj_text, subj_struct = _run(
        _call_via_protocol(server, "cruxible_get", {"instance_id": "inst_1", "ref": p1})
    )
    assert subj_text == compact_json(subj_struct)
    assert "playbill-get-result-v1" not in subj_text
    assert all("flags" not in c for c in subj_struct["card"]["claims"])

    claim_text, claim_struct = _run(
        _call_via_protocol(server, "cruxible_get", {"instance_id": "inst_1", "ref": claim_id})
    )
    assert claim_text == compact_json(claim_struct)
    assert "playbill-get-result-v1" not in claim_text
    assert "contenders" not in claim_struct["card"]
    assert "flags" not in claim_struct["card"]

    # 2. why (claim): strips tags, nulls/empties, and compacts all nested 4-hash coordinates
    why_text, why_struct = _run(
        _call_via_protocol(
            server,
            "cruxible_get",
            {"instance_id": "inst_1", "ref": claim_id, "detail": "why"},
        )
    )
    assert why_text == compact_json(why_struct)
    raw_why_pretty = len(json.dumps(raw_by_key[(claim_id, "why")], indent=2).encode("utf-8"))
    assert len(why_text.encode("utf-8")) < raw_why_pretty * 0.5
    assert "playbill-accepted-coordinate-v1" not in why_text
    assert "semantic_root" not in why_text
    assert "generation_root" not in why_text
    assert "compiler_digest" not in why_text
    assert "cruxible-claim-explanation-v4" not in why_text
    assert len(why_struct["why"]["coordinate"]["git_oid"]) == 12
    assert len(why_struct["why"]["claim"]["coordinate"]["git_oid"]) == 12

    # 3. dependents (non-empty and empty)
    dep_text, dep_struct = _run(
        _call_via_protocol(
            server,
            "cruxible_get",
            {"instance_id": "inst_1", "ref": claim_id, "detail": "dependents"},
        )
    )
    assert dep_text == compact_json(dep_struct)
    assert "playbill-get-result-v1" not in dep_text
    assert "truncated" not in dep_struct["dependents"]
    assert len(dep_struct["dependents"]["dependents"]) == 1

    empty_dep_text, empty_dep_struct = _run(
        _call_via_protocol(
            server,
            "cruxible_get",
            {"instance_id": "inst_1", "ref": f"{p1}#title", "detail": "dependents"},
        )
    )
    assert empty_dep_text == compact_json(empty_dep_struct)
    assert empty_dep_struct["dependents"]["dependents"] == []

    # 4. evidence
    ev_text, ev_struct = _run(
        _call_via_protocol(
            server,
            "cruxible_get",
            {"instance_id": "inst_1", "ref": claim_id, "detail": "evidence"},
        )
    )
    assert ev_text == compact_json(ev_struct)
    assert "playbill-get-result-v1" not in ev_text
    assert ev_struct["evidence"]["value"] == "ready"
    assert len(ev_struct["evidence"]["captures"]) == 1
    assert ev_struct["evidence"]["attestations"] == []

    # 5. proof_full preserves full cryptographic proof envelope and accepted_coordinate
    proof_text, proof_struct = _run(
        _call_via_protocol(
            server,
            "cruxible_get",
            {"instance_id": "inst_1", "ref": claim_id, "detail": "proof_full"},
        )
    )
    assert proof_text == compact_json(proof_struct)
    assert "semantic_root" in proof_struct["accepted_coordinate"]
    assert proof_struct["proof"] == raw_by_key[(claim_id, "proof")]["proof"]
