"""Curation enforcement over the real Cruxible MCP protocol."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.tools.tool_manager import ToolManager
from mcp.shared.memory import create_connected_server_and_client_session

from cruxible_core.errors import ConfigError
from cruxible_core.mcp.server import create_server, validate_runtime_tools


def _protocol_session(server: FastMCP):
    return create_connected_server_and_client_session(server._mcp_server)


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


def test_protocol_list_serves_exact_20_tool_surface(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CRUXIBLE_MCP_PROFILE", raising=False)
    server = create_server()

    async def exercise() -> set[str]:
        async with _protocol_session(server) as session:
            await session.initialize()
            listed = await session.list_tools()
            # Bound the complete protocol response, including descriptions,
            # argument schemas, and every tool's advertised result schema.
            payload = listed.model_dump_json(by_alias=True, exclude_none=True).encode()
            assert len(payload) <= 48 * 1024, len(payload)
            get = next(tool for tool in listed.tools if tool.name == "cruxible_get")
            assert get.outputSchema is not None
            assert "coordinate" in get.outputSchema["required"]
            assert "$defs" not in get.outputSchema
            return {tool.name for tool in listed.tools}

    names = _run(exercise())
    assert len(names) == 20
    assert {
        "cruxible_orient",
        "cruxible_query",
        "cruxible_sql",
        "cruxible_get",
        "cruxible_backlinks",
        "cruxible_next",
        "cruxible_next_claim",
        "cruxible_next_renew",
        "cruxible_next_release",
        "cruxible_source_capture_landings",
        "cruxible_write",
        "cruxible_proposal_list",
        "cruxible_proposal_review",
        "cruxible_proposal_approve",
        "cruxible_proposal_withdraw",
        "cruxible_proposal_activate",
        "cruxible_inbox_ack",
        "cruxible_inbox_dismiss",
        "cruxible_whoami",
        "cruxible_server_info",
    } == names
    for removed in (
        "cruxible_query_spec",
        "cruxible_set",
        "cruxible_retire",
        "cruxible_authoring_compile",
        "cruxible_document_propose",
        "cruxible_block_repin",
        "cruxible_kit_add",
        "cruxible_init",
        "cruxible_console",
        "cruxible_curation_list",
    ):
        assert removed not in names


def test_protocol_call_refuses_removed_mcp_tool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CRUXIBLE_MCP_PROFILE", raising=False)
    server = create_server()

    async def exercise() -> tuple[bool, str]:
        async with _protocol_session(server) as session:
            await session.initialize()
            result = await session.call_tool(
                "cruxible_block_repin",
                {"instance_id": "inst_missing", "block": "status", "source": "runbook"},
            )
            text = " ".join(block.text for block in result.content if hasattr(block, "text"))
            return bool(result.isError), text

    is_error, message = _run(exercise())
    assert is_error
    assert "cruxible_block_repin" in message


def test_protocol_call_allows_advertised_tool(
    monkeypatch: pytest.MonkeyPatch, mcp_daemon: object
) -> None:
    monkeypatch.delenv("CRUXIBLE_MCP_PROFILE", raising=False)
    server = create_server()

    async def exercise() -> tuple[bool, str]:
        async with _protocol_session(server) as session:
            await session.initialize()
            result = await session.call_tool("cruxible_server_info", {})
            text = " ".join(block.text for block in result.content if hasattr(block, "text"))
            return bool(result.isError), text

    is_error, message = _run(exercise())
    assert not is_error
    assert "adapter_version" in message


def test_protocol_explicit_allowlist_is_enforced_on_list_and_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        "CRUXIBLE_MCP_TOOLS",
        "cruxible_server_info,cruxible_get",
    )
    server = create_server()

    async def exercise() -> tuple[set[str], bool, str]:
        async with _protocol_session(server) as session:
            await session.initialize()
            listed = await session.list_tools()
            result = await session.call_tool("cruxible_orient", {"instance_id": "inst_missing"})
            text = " ".join(block.text for block in result.content if hasattr(block, "text"))
            return {tool.name for tool in listed.tools}, bool(result.isError), text

    names, is_error, message = _run(exercise())
    assert names == {"cruxible_server_info", "cruxible_get"}
    assert is_error
    assert "cruxible_orient" in message
    assert "CRUXIBLE_MCP_TOOLS" in message


def test_protocol_permission_tier_hides_and_refuses_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CRUXIBLE_MODE", "read_only")
    server = create_server()

    async def exercise() -> tuple[set[str], bool, str]:
        async with _protocol_session(server) as session:
            await session.initialize()
            listed = await session.list_tools()
            result = await session.call_tool(
                "cruxible_write",
                {"instance_id": "inst_missing", "because": "test", "changes": []},
            )
            text = " ".join(block.text for block in result.content if hasattr(block, "text"))
            return {tool.name for tool in listed.tools}, bool(result.isError), text

    names, is_error, message = _run(exercise())
    assert "cruxible_write" not in names
    assert is_error
    assert message.startswith("cruxible.mcp.mode_insufficient:")
    assert "needs the governed_write tier" in message
    assert "this MCP server runs at read_only (CRUXIBLE_MODE)" in message


def test_unknown_allowlist_name_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CRUXIBLE_MCP_TOOLS", "cruxible_server_info,cruxible_evaluate")

    with pytest.raises(ConfigError, match="Unknown MCP tools"):
        create_server()


def test_protocol_listing_is_static_when_daemon_transport_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CRUXIBLE_REQUIRE_SERVER", "true")
    monkeypatch.delenv("CRUXIBLE_SERVER_URL", raising=False)
    monkeypatch.delenv("CRUXIBLE_SERVER_SOCKET", raising=False)
    server = create_server()

    async def exercise() -> tuple[set[str], bool, str]:
        async with _protocol_session(server) as session:
            await session.initialize()
            listed = await session.list_tools()
            result = await session.call_tool("cruxible_server_info", {})
            text = " ".join(block.text for block in result.content if hasattr(block, "text"))
            return {tool.name for tool in listed.tools}, bool(result.isError), text

    names, is_error, message = _run(exercise())
    assert "cruxible_orient" in names
    assert "cruxible_next" in names
    assert is_error
    assert "CRUXIBLE_SERVER_URL" in message


def test_curation_private_seams_are_pinned(monkeypatch: pytest.MonkeyPatch) -> None:
    server = create_server()

    async def renamed_call_tool(self, tool_name, args, ctx=None):  # noqa: ANN001
        raise AssertionError("not called")

    monkeypatch.setattr(ToolManager, "call_tool", renamed_call_tool)
    with pytest.raises(ConfigError, match="MCP curation seam ToolManager.call_tool"):
        validate_runtime_tools(server)


def test_unwrapped_curation_seams_fail_startup() -> None:
    server = create_server()
    server._tool_manager.call_tool = ToolManager.call_tool.__get__(server._tool_manager)

    with pytest.raises(ConfigError, match="tools/call is not curated"):
        validate_runtime_tools(server)


def test_input_schema_catalog_stays_within_agent_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The 20-tool model-visible catalog stays within the approved budget.

    The metric is what MCP hosts send the model: every tool's input schema
    plus its description, estimated as JSON text length over four. Output
    schemas are not call grammar and are not counted; their size is a
    separately measured follow-up.

    Any change to MCP parameter text -- a shared ``Annotated`` description
    (``ReadAt``, ``InstanceId``, ``DryRun``...) or a contract field or model
    docstring an MCP tool exposes -- must run this test: one shared
    description is repeated in every tool that takes it.
    """
    from tests.core_support._mcp_budget import (
        DEFAULT_PROFILE_MODEL_VISIBLE_TOKENS,
        catalog_model_visible_tokens,
    )

    monkeypatch.delenv("CRUXIBLE_MCP_PROFILE", raising=False)
    tools = _run(create_server().list_tools())
    assert len(tools) == 20
    assert "cruxible_prediction_settle" not in {tool.name for tool in tools}
    estimate = catalog_model_visible_tokens(tools)
    assert estimate <= DEFAULT_PROFILE_MODEL_VISIBLE_TOKENS, (
        f"20-tool input schemas plus descriptions cost about {estimate:.0f} tokens"
    )


@pytest.mark.parametrize("instance_id", [None, "inst_" + "x" * 32, "inst_" + "x" * 200])
def test_injected_instructions_are_small_and_do_not_enumerate_the_catalog(
    monkeypatch: pytest.MonkeyPatch,
    instance_id: str | None,
) -> None:
    from cruxible_core.mcp.curation import ToolCuration
    from cruxible_core.mcp.server import _build_instructions
    from cruxible_core.runtime.permissions import PermissionMode

    monkeypatch.setattr("cruxible_core.mcp.server.configured_instance_id", lambda: instance_id)
    for mode in PermissionMode:
        instructions = _build_instructions(
            mode,
            curation=ToolCuration(frozenset({"cruxible_get"})),
            transport_error="unreachable " * 100,
        )
        assert len(instructions) / 4 < 300
        assert "never self-approve" in " ".join(instructions.split())
        assert "cruxible_init" not in instructions
        assert "Listing is static" in instructions
        assert "Hidden by curation" not in instructions
        assert "Available tools:" not in instructions
        assert "Denied at this tier" not in instructions
        if instance_id and len(instance_id) <= 40:
            assert instance_id in instructions


def test_the_server_logs_warnings_and_errors_only_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S13: each daemon request logged an INFO line on stderr (``HTTP Request: ...``)."""

    from cruxible_core.mcp.server import mcp_log_level

    monkeypatch.delenv("FASTMCP_LOG_LEVEL", raising=False)
    monkeypatch.delenv("CRUXIBLE_DEBUG", raising=False)
    assert create_server().settings.log_level == "WARNING"
    assert mcp_log_level({}) == "WARNING"
    # Request logs come back on request: the library's own setting, or CRUXIBLE_DEBUG.
    assert mcp_log_level({"FASTMCP_LOG_LEVEL": "info"}) == "INFO"
    assert mcp_log_level({"FASTMCP_LOG_LEVEL": "nonsense"}) == "WARNING"
    assert mcp_log_level({"CRUXIBLE_DEBUG": "1"}) == "INFO"
    monkeypatch.setenv("FASTMCP_LOG_LEVEL", "DEBUG")
    assert create_server().settings.log_level == "DEBUG"
