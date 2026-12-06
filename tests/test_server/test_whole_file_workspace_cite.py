"""End-to-end tests for whole-file workspace citations via cite(...)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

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

    # 4. Appending a line leaves old bytes occurring once, yet whole-file drift MUST fire.
    original_text = '{"tick": 10, "status": "ok"}\n'
    feed.write_text(original_text + "// appended note\n", encoding="utf-8")
    appended_next = cx.next()
    appended_drifted = [item for item in appended_next.items if item.reason == "citation_drifted"]
    assert len(appended_drifted) >= 2
    assert all(item.detail.get("drift_state") == "changed" for item in appended_drifted)

    # 5. Prepending a line also leaves old bytes occurring once and MUST trigger drift.
    feed.write_text("// prepended header\n" + original_text, encoding="utf-8")
    prepended_next = cx.next()
    prepended_drifted = [item for item in prepended_next.items if item.reason == "citation_drifted"]
    assert len(prepended_drifted) >= 2
    assert all(item.detail.get("drift_state") == "changed" for item in prepended_drifted)

    # 6. Modifying bytes inside the window also reports citation_drifted.
    feed.write_text('{"tick": 10, "status": "alert"}\n', encoding="utf-8")
    drifted_next = cx.next()
    drifted = [item for item in drifted_next.items if item.reason == "citation_drifted"]
    assert len(drifted) >= 1


def test_two_workspace_roots_same_relpath_do_not_collide_in_doc_writes_cache(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    """Citing another root's README.md then default README.md binds distinct sources."""
    import json

    from cruxible_client.contracts.write import FileEvidence

    client, instance_id, _key = playbill_http
    default_ws = tmp_path / "default-ws"
    other_ws = tmp_path / "other-ws"
    default_ws.mkdir(parents=True)
    other_ws.mkdir(parents=True)
    (default_ws / "README.md").write_text("DEFAULT ROOT CONTENT\n", encoding="utf-8")
    (other_ws / "README.md").write_text("OTHER ROOT CONTENT\n", encoding="utf-8")
    (default_ws / ".cruxible").mkdir(parents=True, exist_ok=True)
    (default_ws / ".cruxible" / "files.local.yaml").write_text(
        f"root_aliases:\n  other: {json.dumps(str(other_ws))}\n",
        encoding="utf-8",
    )
    (default_ws / ".cruxible" / "files.yaml").write_text(
        "format: cruxible-sources-v1\n"
        "sources:\n"
        "  other-readme:\n"
        "    class: workspace\n"
        "    root: other\n"
        "    path: README.md\n",
        encoding="utf-8",
    )

    cx = _make_sdk(client, instance_id, default_ws)
    applied = cx.sources.apply()
    assert applied.status == "landed", applied

    with cx.tx(because="Cite other root then default root README.md in one tx") as tx:
        tx.schema(FeedCheck)
        tx.put(
            FeedCheck(id="fc-other", status="ok", tick=1),
            cite=FileEvidence(file="other-readme", whole=True),
        )
        tx.put(
            FeedCheck(id="fc-default", status="ok", tick=2),
            cite=FileEvidence(file="README.md", whole=True),
        )

    # Directly verify both source IDs and retained bytes via workspace drift and source list.
    sources_page = cx._client.list_sources(  # noqa: SLF001
        instance_id, source_class="workspace", include_retired=False
    )
    by_locator = {
        (item.source.spec.root, item.source.spec.path): item.source.source_id
        for item in sources_page.items
        if isinstance(item.source.spec, WorkspaceSourceSpec)
    }
    assert ("other", "README.md") in by_locator
    assert ("default", "README.md") in by_locator
    default_source_id = by_locator[("default", "README.md")]
    assert default_source_id != "other-readme"

    # Mutate ONLY the default workspace README.md: fc-default drifts, fc-other stays clean.
    (default_ws / "README.md").write_text("DEFAULT ROOT CHANGED\n", encoding="utf-8")
    drifted_default = [item for item in cx.next().items if item.reason == "citation_drifted"]
    assert drifted_default
    assert {item.detail["logical_source"]["identity"] for item in drifted_default} == {
        default_source_id
    }

    # Restore default and mutate ONLY the other workspace README.md: only other-readme drifts.
    (default_ws / "README.md").write_text("DEFAULT ROOT CONTENT\n", encoding="utf-8")
    (other_ws / "README.md").write_text("OTHER ROOT CHANGED\n", encoding="utf-8")
    drifted_other = [item for item in cx.next().items if item.reason == "citation_drifted"]
    assert drifted_other
    assert {item.detail["logical_source"]["identity"] for item in drifted_other} == {"other-readme"}


def test_whole_file_rebind_hints_execute_cleanly_on_cli_and_sdk(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path, monkeypatch: object
) -> None:
    """Rendered CLI and SDK rebind hints for whole-file FileEvidence parse and execute."""
    import shlex

    from click.testing import CliRunner

    from cruxible_client.authoring.write_evidence import rebind_evidence
    from cruxible_client.contracts.write import FileEvidence
    from cruxible_core.cli.main import cli
    from cruxible_core.service.authoring.write_verbs import _render_retained_rebind

    client, instance_id, _key = playbill_http
    workspace = tmp_path / "ws-rebind"
    cx = _make_sdk(client, instance_id, workspace)
    feed = workspace / "feeds" / "current.json"
    feed.parent.mkdir(parents=True, exist_ok=True)
    feed.write_text('{"tick": 1, "status": "ok"}\n', encoding="utf-8")

    # Shared parser lowers a bare workspace path to FileEvidence(whole=True).
    parsed = rebind_evidence(file="feeds/current.json", workspace=workspace)
    assert parsed == FileEvidence(file="feeds/current.json", whole=True)

    with cx.tx(because="Seed whole-file claim") as tx:
        tx.schema(FeedCheck)
        tx.put(
            FeedCheck(id="fc-rb", status="ok", tick=1),
            cite=cite("feeds/current.json"),
        )

    # Modify file to obtain live (claim_id, citation_id) directly from citation_drifted.
    feed.write_text('{"tick": 2, "status": "ok"}\n', encoding="utf-8")
    drifted_1 = [item for item in cx.next().items if item.reason == "citation_drifted"]
    assert drifted_1
    claim_id = str(drifted_1[0].detail["accepted_claim_identity"])
    cit_id = str(drifted_1[0].detail["citation_id"])

    ev = FileEvidence(file="feeds/current.json", whole=True)
    sdk_hint = _render_retained_rebind(
        "sdk",
        claim_id,
        citation=cit_id,
        evidence=ev,
        added_capture=None,
        matching=True,
        retained_kind="file",
    )
    cli_hint = _render_retained_rebind(
        "cli",
        claim_id,
        citation=cit_id,
        evidence=ev,
        added_capture=None,
        matching=True,
        retained_kind="file",
    )
    assert 'file="feeds/current.json"' in sdk_hint
    assert "--file feeds/current.json" in cli_hint

    # Execute the SDK hint on the first drifted citation.
    sdk_receipt = cx.rebind(
        claim_id, citation=cit_id, file="feeds/current.json", because="Rebind via SDK hint"
    )
    assert sdk_receipt.status == "accepted", sdk_receipt

    # Execute the exact rendered CLI hint on the remaining (or newly drifted) citation.
    feed.write_text('{"tick": 3, "status": "ok"}\n', encoding="utf-8")
    drifted_2 = [item for item in cx.next().items if item.reason == "citation_drifted"]
    assert drifted_2
    claim_id2 = str(drifted_2[0].detail["accepted_claim_identity"])
    cit_id2 = str(drifted_2[0].detail["citation_id"])
    cli_hint2 = _render_retained_rebind(
        "cli",
        claim_id2,
        citation=cit_id2,
        evidence=ev,
        added_capture=None,
        matching=True,
        retained_kind="file",
    )
    mp: Any = monkeypatch
    mp.setattr("cruxible_core.cli.commands._common._get_client", lambda: cx._client)
    mp.setenv("CRUXIBLE_INSTANCE_ID", instance_id)
    mp.chdir(workspace)
    tokens = ["Rebind via CLI hint" if tok == "<TEXT>" else tok for tok in shlex.split(cli_hint2)]
    assert tokens[0] == "cruxible"
    cli_res = CliRunner().invoke(cli, ["--instance-id", instance_id, *tokens[1:]])
    assert cli_res.exit_code == 0, cli_res.output
