"""Regression tests for Round 1 Findings #10, #11, #12 (O(1) cost model, settlement reuse, MCP)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from tests.test_sources.test_source_cli_sdk_and_floor import WI1, WI2, _context

from cruxible_client.advanced import FileEvidence
from cruxible_client.authoring import workspace as ws_mod
from cruxible_client.authoring.workspace import (
    observe_next_workspace_with_coverage,
    write_workspace_floor,
    write_workspace_floor_delta,
)
from cruxible_core.mcp import handlers
from cruxible_core.mcp.server import create_server


def _seed_workspace_sources(cx: Any, workspace: Path, count: int) -> None:
    docs = workspace / "bulk"
    docs.mkdir(parents=True, exist_ok=True)
    for i in range(count):
        (docs / f"doc-{i:03d}.md").write_text(f"# Doc {i}\nBody line {i}.\n", encoding="utf-8")
    # Batch all registrations into one governed apply via files.yaml for fast test setup.
    sources_map = {
        f"bulk-{i:03d}": {"class": "workspace", "path": f"bulk/doc-{i:03d}.md"}
        for i in range(count)
    }
    import yaml

    files_yaml = workspace / ".cruxible" / "files.yaml"
    files_yaml.parent.mkdir(parents=True, exist_ok=True)
    files_yaml.write_text(
        yaml.safe_dump({"format": "cruxible-sources-v1", "sources": sources_map}, sort_keys=False),
        encoding="utf-8",
    )
    res = cx.sources.apply()
    assert res.status == "landed", res
    # Remove `.cruxible/files.yaml` so tests measure pure ledger-governed source paths!
    files_yaml.unlink()


def test_r1_f10a_single_file_write_is_constant_in_workspace_source_count(
    playbill_http: tuple[Any, str, Path], tmp_path: Path
) -> None:
    """Finding #10a: citing one workspace file does O(1) keyed lookups at 5 vs 50 sources."""

    cx, _instance, workspace = _context(playbill_http, tmp_path)
    (workspace / "target.md").write_text("# Target\nExact fact.\n", encoding="utf-8")
    assert cx.sources.add("target-src", "target.md").status == "landed"

    def _measure_one_write(subject: str) -> tuple[int, int]:
        list_calls = 0
        returned_items = 0
        orig_list = cx._client.list_sources

        def counting_list(*args: Any, **kwargs: Any) -> Any:
            nonlocal list_calls, returned_items
            list_calls += 1
            resp = orig_list(*args, **kwargs)
            returned_items += len(resp.items)
            return resp

        cx._client.list_sources = counting_list  # type: ignore[method-assign]
        try:
            out = cx.set(
                subject,
                "title",
                f"Title {subject}",
                because="Cite one workspace file",
                evidence=FileEvidence(file="target.md#Exact fact."),
            )
            assert out.status == "accepted", out
        finally:
            cx._client.list_sources = orig_list  # type: ignore[method-assign]
        return list_calls, returned_items

    _seed_workspace_sources(cx, workspace, 5)
    calls_5, items_5 = _measure_one_write(WI1)

    _seed_workspace_sources(cx, workspace, 50)
    calls_50, items_50 = _measure_one_write(WI2)

    assert calls_5 == calls_50 <= 2, (calls_5, calls_50)
    assert items_5 == items_50 <= 1, (items_5, items_50)


def test_r1_f10b_idle_next_and_single_cited_source_do_not_scan_uncited_sources(
    playbill_http: tuple[Any, str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding #10b: idle `next` reads 0 uncited workspace files; cited file is read once."""

    cx, _instance, workspace = _context(playbill_http, tmp_path)
    _seed_workspace_sources(cx, workspace, 50)

    reads: list[Path] = []
    orig_read = ws_mod.read_projection_source

    def counting_read(path: Path) -> bytes:
        reads.append(path)
        return orig_read(path)

    monkeypatch.setattr(ws_mod, "read_projection_source", counting_read)

    # 1. Idle `next` with 50 uncited workspace sources reads ZERO workspace files!
    obs_idle, _coord = observe_next_workspace_with_coverage(cx._client, cx._instance_id, workspace)
    assert reads == [], f"idle next must read 0 uncited files, got {len(reads)}"
    assert obs_idle.get("observed_roots") == ["default"]

    # 2. Cite ONE of the 50 workspace sources -> next reads ONLY that 1 file, ONCE (no double read)!
    out = cx.set(
        WI1,
        "title",
        "Cited bulk-000",
        because="Cite one file",
        evidence=FileEvidence(file="bulk/doc-000.md#Body line 0."),
    )
    assert out.status == "accepted", out
    reads.clear()
    _obs_one, _coord2 = observe_next_workspace_with_coverage(cx._client, cx._instance_id, workspace)
    assert len(reads) == 1, f"expected exactly 1 read for 1 cited file, got {len(reads)}: {reads}"
    assert reads[0].name == "doc-000.md"


def test_r1_f10c_unchanged_floor_delta_reads_zero_workspace_sources(
    playbill_http: tuple[Any, str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding #10c: an unchanged floor delta does not re-read every workspace source file."""

    cx, _instance, workspace = _context(playbill_http, tmp_path)
    _seed_workspace_sources(cx, workspace, 50)

    # Initial floor export materializes sources/LEDGER, sources/INDEX, projections/INDEX.
    write_workspace_floor(
        lambda: cx._client.export_floor(cx._instance_id),
        instance_id=cx._instance_id,
        workspace=workspace,
    )

    reads: list[Path] = []
    orig_read = ws_mod.read_projection_source

    def counting_read(path: Path) -> bytes:
        reads.append(path)
        return orig_read(path)

    monkeypatch.setattr(ws_mod, "read_projection_source", counting_read)

    # Unchanged floor delta MUST read 0 workspace files!
    _delta, written = write_workspace_floor_delta(
        lambda gen, renderer: cx._client.floor_delta(
            cx._instance_id, base_generation=gen, base_renderer=renderer
        ),
        instance_id=cx._instance_id,
        workspace=workspace,
    )
    assert written.status == "unchanged"
    assert reads == [], f"unchanged floor delta must read 0 workspace files, got {len(reads)}"


def test_r1_f11_snapshot_registration_reuses_prepared_evaluation_at_settlement(
    playbill_http: tuple[Any, str, Path], tmp_path: Path
) -> None:
    """Finding #11: registering a snapshot Source preserves PreparedEvaluationScope reuse."""

    cx, instance, _workspace = _context(playbill_http, tmp_path)
    ext = tmp_path / "memo.md"
    ext.write_text("# Memo\nSnapshot body for settlement reuse check.\n", encoding="utf-8")

    adapter = instance.prepared_evaluations
    assert adapter is not None
    before = adapter.status()

    # 1. `authoring/submit` (source ingest): preflight evaluation is reused at admission.
    res = cx.sources.ingest(ext, source_id="reuse-snap")
    assert res.status == "landed", res

    mid = adapter.status()
    assert mid["reused"] > before["reused"], (before, mid)
    assert mid["ineligible"] == before["ineligible"], (before, mid)
    assert mid["invalidated"] == before["invalidated"], (before, mid)

    # 2. Atomic write with inline snapshot registration: reused through settlement too.
    ext2 = tmp_path / "memo2.md"
    ext2.write_text("# Memo 2\nExact fact for settlement reuse.\n", encoding="utf-8")
    write_out = cx.set(
        WI1,
        "evidence_note",
        "exact-fact",
        because="Atomic snapshot write settlement reuse",
        evidence=cx.snapshot(f"{ext2}#Exact fact for settlement reuse."),
    )
    assert write_out.status == "accepted", write_out

    after = adapter.status()
    assert after["settlement_reused"] > mid["settlement_reused"], (mid, after)
    assert after["ineligible"] == mid["ineligible"], (mid, after)
    assert after["settlement_invalidated"] == mid["settlement_invalidated"], (mid, after)


def test_r1_f12_mcp_tools_accept_snapshot_evidence_in_set_write_and_rebind(
    playbill_http: tuple[Any, str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding #12: FastMCP schemas accept `kind='snapshot'` in `cruxible_write` set and rebind."""

    cx, _instance, workspace = _context(playbill_http, tmp_path)
    ext = tmp_path / "external_mcp.md"
    ext.write_text("# Spec\nRate limit is 100/s.\nUpdated rate limit is 200/s.\n", encoding="utf-8")

    monkeypatch.setenv("CRUXIBLE_MCP_WORKSPACE_ROOT", str(workspace))
    monkeypatch.setenv("CRUXIBLE_INSTANCE_ID", cx._instance_id)
    monkeypatch.setattr(handlers, "_get_client", lambda: cx._client)

    server = create_server()

    async def _call(name: str, args: dict[str, Any]) -> dict[str, Any]:
        result = await server.call_tool(name, args)
        # FastMCP returns (content_blocks, structured_dict) or list[TextContent].
        if isinstance(result, tuple) and len(result) == 2 and isinstance(result[1], dict):
            return result[1]
        blocks = result[0] if isinstance(result, tuple) else result
        return json.loads(blocks[0].text)

    # 1. `cruxible_write` `set` with inline external snapshot anchor
    set_res = asyncio.run(
        _call(
            "cruxible_write",
            {
                "instance_id": cx._instance_id,
                "because": "Cited external spec via MCP",
                "changes": [
                    {
                        "op": "set",
                        "subject": WI1,
                        "field": "evidence_note",
                        "value": "100/s",
                        "evidence": {
                            "kind": "snapshot",
                            "snapshot": f"{ext}#Rate limit is 100/s.",
                        },
                    }
                ],
            },
        )
    )
    assert set_res["status"] == "accepted", set_res
    assert set_res["changes"][0]["verdict"] == "supported"
    claim_id = set_res["changes"][0]["claim"]

    # 2. `cruxible_write` with `set` + `rebind` using snapshot evidence
    write_res = asyncio.run(
        _call(
            "cruxible_write",
            {
                "instance_id": cx._instance_id,
                "because": "Rebind and add snapshot via MCP write",
                "changes": [
                    {
                        "op": "rebind",
                        "target": claim_id,
                        "evidence": {
                            "kind": "snapshot",
                            "snapshot": f"{ext}#Updated rate limit is 200/s.",
                        },
                    },
                    {
                        "op": "set",
                        "subject": WI2,
                        "field": "evidence_note",
                        "value": "200/s",
                        "evidence": {
                            "kind": "snapshot",
                            "snapshot": str(ext),
                            "whole": True,
                        },
                    },
                ],
            },
        )
    )
    assert write_res["status"] == "accepted", write_res
    assert all(ch["verdict"] == "supported" for ch in write_res["changes"])
