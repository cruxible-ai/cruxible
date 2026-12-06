"""End-to-end tests for whole-file workspace citations via cite(...)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from fastapi.testclient import TestClient

from cruxible_client import Cruxible, Subject, cite
from cruxible_client.contracts.sources import WorkspaceSourceSpec
from cruxible_client.transport.http import CruxibleClient


class FeedCheck(Subject):
    status: Literal["ok", "alert"]
    tick: int


def _make_sdk(client: TestClient, instance_id: str, workspace: Path) -> Cruxible:
    transport = CruxibleClient(base_url="http://testserver")
    transport._client._client = client  # type: ignore[attr-defined]  # noqa: SLF001
    workspace.mkdir(parents=True, exist_ok=True)
    return Cruxible._from_client(  # noqa: SLF001
        transport,
        instance_id=instance_id,
        workspace=workspace,
        clock=lambda: datetime(2026, 10, 1, 12, tzinfo=UTC),
    )


def test_whole_file_workspace_cite_preserves_workspace_source_and_detects_drift(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    client, instance_id, _key = playbill_http
    workspace = tmp_path / "ws"
    cx = _make_sdk(client, instance_id, workspace)

    feed = workspace / "compliance_feeds" / "tick_10.json"
    feed.parent.mkdir(parents=True, exist_ok=True)
    feed.write_text('{"tick": 10, "status": "ok"}\n', encoding="utf-8")

    # 1. Dry-run succeeds with both bare path and whole=True.
    dry_tx = cx.tx(because="Preview whole-file workspace cite", dry_run=True)
    dry_tx.schema(FeedCheck)
    dry_tx.put(
        FeedCheck(id="fc10", status="ok", tick=10),
        cite=cite("compliance_feeds/tick_10.json"),
    )
    dry_tx.put(
        FeedCheck(id="fc11", status="ok", tick=10),
        cite=cite("compliance_feeds/tick_10.json", whole=True),
    )
    dry_receipt = dry_tx.commit()
    assert dry_receipt.status == "would_accept"

    # 2. Live commit lands and registers a portable WorkspaceSourceSpec.
    with cx.tx(because="Record feed check from workspace JSON") as tx:
        tx.schema(FeedCheck)
        tx.put(
            FeedCheck(id="fc10", status="ok", tick=10),
            cite=cite("compliance_feeds/tick_10.json"),
        )
        tx.put(
            FeedCheck(id="fc11", status="ok", tick=10),
            cite=cite("compliance_feeds/tick_10.json", whole=True),
        )

    sources_page = cx._client.list_sources(  # noqa: SLF001
        instance_id, source_class="workspace", include_retired=False
    )
    ws_specs = [
        item.source.spec
        for item in sources_page.items
        if isinstance(item.source.spec, WorkspaceSourceSpec)
    ]
    assert any(
        spec.root == "default" and spec.path == "compliance_feeds/tick_10.json" for spec in ws_specs
    )

    # Ensure no snapshot source was created for the workspace file.
    snap_page = cx._client.list_sources(  # noqa: SLF001
        instance_id, source_class="snapshot", include_retired=False
    )
    assert snap_page.items == ()

    # 3. cruxible next sees zero drift while the file is unchanged.
    clean_next = cx.next()
    assert [item for item in clean_next.items if item.reason == "citation_drifted"] == []

    # 4. Modifying the file on disk causes cruxible next to report citation_drifted.
    feed.write_text('{"tick": 10, "status": "alert"}\n', encoding="utf-8")
    drifted_next = cx.next()
    drifted = [item for item in drifted_next.items if item.reason == "citation_drifted"]
    assert len(drifted) >= 1
