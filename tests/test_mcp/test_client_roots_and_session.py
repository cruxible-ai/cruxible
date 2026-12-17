"""MCP session flows: independent approval, tier refusals, and MCP client roots."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from mcp.shared.memory import create_connected_server_and_client_session

from cruxible_client import contracts
from cruxible_core.cli.main import cli
from cruxible_core.mcp import daemon, handlers
from cruxible_core.mcp.daemon import ensure_local_daemon as real_ensure_local_daemon
from cruxible_core.mcp.server import create_server
from cruxible_core.mcp.target import require_instance_id
from cruxible_core.runtime.permissions import reset_permissions
from tests.core_support._knowledge_loop_support import SUBJECT_KIND
from tests.core_support._subject_kind_support import create_by_slug_input


@pytest.fixture
def world(daemon_world: dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    # The adapter finds the scratch daemon on the state root's default socket,
    # exactly as a plugin session does; nothing is started.
    monkeypatch.setattr(daemon, "ensure_local_daemon", real_ensure_local_daemon)
    daemon.forget_local_daemon()
    return daemon_world


def _subject_definitions(slug: str) -> list[dict[str, Any]]:
    payload = create_by_slug_input(SUBJECT_KIND, slug, declare=True).model_dump(mode="json")  # type: ignore[attr-defined]
    if payload.get("kind") == "change_set":
        return list(payload["members"])
    return [payload]


def _call(name: str, arguments: dict[str, Any]) -> tuple[bool, str]:
    server = create_server()

    async def exercise() -> tuple[bool, str]:
        async with create_connected_server_and_client_session(server._mcp_server) as session:
            await session.initialize()
            result = await session.call_tool(name, arguments)
            text = " ".join(block.text for block in result.content if hasattr(block, "text"))
            return bool(result.isError), text

    return asyncio.run(exercise())


def test_read_only_tier_refuses_write_and_governed_write_refuses_approve(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CRUXIBLE_MODE", "read_only")
    reset_permissions()
    is_error, text = _call("cruxible_write", {"because": "test", "changes": []})
    assert is_error and text.startswith(
        "cruxible.mcp.mode_insufficient: tool 'cruxible_write' needs the governed_write tier; "
        "this MCP server runs at read_only (CRUXIBLE_MODE)"
    )
    assert "Repair: set CRUXIBLE_MODE=governed_write (or higher)" in text

    monkeypatch.setenv("CRUXIBLE_MODE", "governed_write")
    reset_permissions()
    is_error, text = _call("cruxible_proposal_approve", {"proposal_id": "PROP-1"})
    assert is_error and text.startswith(
        "cruxible.mcp.mode_insufficient: tool 'cruxible_proposal_approve' needs the "
        "graph_write tier; this MCP server runs at governed_write (CRUXIBLE_MODE)"
    )
    assert "Repair: set CRUXIBLE_MODE=graph_write (or higher)" in text
    reset_permissions()


def test_write_review_and_approve_under_independent_approval(
    world: dict[str, Path],
) -> None:
    result = CliRunner().invoke(
        cli,
        [
            "--server-socket",
            str(world["socket"]),
            "init",
            "--principal-id",
            "owner",
            "--reviewer-key-dir",
            str(world["config"] / "reviewer-keys"),
            "--require-independent-approval",
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    handlers.reset_client_cache()
    instance_id = require_instance_id()

    written = handlers.handle_playbill_write(
        instance_id,
        because="Seed work item wi-2 under independent approval.",
        definitions=_subject_definitions("wi-2"),
    )

    assert written.status == "awaiting_approval", written
    assert written.proposal is not None and written.proposal.proposal_id is not None
    proposal_id = written.proposal.proposal_id
    review = handlers.handle_playbill_review(instance_id, proposal_id, include_body=None)
    assert isinstance(review, contracts.ProposalReviewSummary)
    approved = handlers.handle_playbill_approve(
        instance_id,
        proposal_id,
        signer_id="reviewer",
        candidate_digest=review.candidate_digest,
    )
    assert isinstance(approved, contracts.ApprovalReceipt)
    assert approved.signer_id == "reviewer" and approved.activation is not None


def test_codex_plugin_cache_cwd_uses_client_roots_and_refuses_without_roots(
    world: dict[str, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from mcp import types as mcp_types
    from pydantic import AnyUrl

    from cruxible_core.mcp.workspace import PluginDirectoryConflict

    plugin_cache = tmp_path / "codex-cache" / "cruxible" / "0.5.0"
    plugin_cache.mkdir(parents=True)
    (plugin_cache / "plugin.json").write_text(
        json.dumps({"name": "cruxible", "version": "0.5.0"}), encoding="utf-8"
    )
    (plugin_cache / "mcp.json").write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")

    project_a = world["folder"]
    project_b = tmp_path / "project-b"
    project_b.mkdir()

    def _cli_init(folder: Path) -> str:
        monkeypatch.chdir(folder)
        out = CliRunner().invoke(
            cli,
            [
                "--server-socket",
                str(world["socket"]),
                "init",
                "--principal-id",
                "owner",
                "--json",
            ],
        )
        assert out.exit_code == 0, out.output
        return str(json.loads(out.stdout)["instance_id"])

    inst_a = _cli_init(project_a)
    inst_b = _cli_init(project_b)
    assert inst_a != inst_b
    handlers.reset_client_cache()

    monkeypatch.delenv("CRUXIBLE_MCP_WORKSPACE_ROOT", raising=False)
    monkeypatch.chdir(plugin_cache)

    # Without client roots or CRUXIBLE_MCP_WORKSPACE_ROOT, never touch the plugin cache.
    with pytest.raises(PluginDirectoryConflict, match="CRUXIBLE_MCP_WORKSPACE_ROOT"):
        require_instance_id()
    assert not (plugin_cache / ".cruxible").exists()

    # With MCP client roots, the server discovers the user's project despite plugin-cache cwd.
    monkeypatch.setenv("CRUXIBLE_MODE", "admin")
    reset_permissions()
    server = create_server()
    active_roots: list[Path] = [project_a]

    async def list_roots_callback(_context: Any) -> mcp_types.ListRootsResult:
        return mcp_types.ListRootsResult(
            roots=[
                mcp_types.Root(uri=AnyUrl(path.as_uri()), name=path.name) for path in active_roots
            ]
        )

    async def exercise() -> tuple[str, str]:
        async with create_connected_server_and_client_session(
            server._mcp_server,
            list_roots_callback=list_roots_callback,
        ) as session:
            await session.initialize()
            whoami_a = await session.call_tool("cruxible_whoami", {})
            assert not whoami_a.isError, whoami_a
            payload_a = json.loads(whoami_a.content[0].text)  # type: ignore[union-attr]
            assert payload_a["instance_id"] == inst_a
            assert payload_a["identity"]["actor_id"] == "owner"
            assert not (plugin_cache / ".cruxible").exists()

            # Switching roots via notification invalidates the cached roots.
            active_roots[:] = [project_b]
            await session.send_roots_list_changed()
            whoami_b = await session.call_tool("cruxible_whoami", {})
            assert not whoami_b.isError, whoami_b
            payload_b = json.loads(whoami_b.content[0].text)  # type: ignore[union-attr]
            assert payload_b["instance_id"] == inst_b
            return payload_a["instance_id"], payload_b["instance_id"]

    seen_a, seen_b = asyncio.run(exercise())
    assert (seen_a, seen_b) == (inst_a, inst_b)
    assert not (plugin_cache / ".cruxible").exists()
