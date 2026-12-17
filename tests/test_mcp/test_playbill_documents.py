"""MCP proposal registration, dispatch, permission, and custody tests."""

from __future__ import annotations

import asyncio

from cruxible_core.mcp import handlers
from cruxible_core.mcp.server import create_server
from cruxible_core.runtime.permissions import (
    RUNTIME_OPERATION_PERMISSIONS,
    TOOL_PERMISSIONS,
    PermissionMode,
)

MCP_PROPOSAL_TOOLS = {
    "cruxible_proposal_list",
    "cruxible_proposal_review",
    "cruxible_proposal_approve",
    "cruxible_proposal_withdraw",
    "cruxible_proposal_activate",
}


def test_proposal_tools_register_without_private_key_or_local_path_inputs() -> None:
    tools = {tool.name: tool for tool in asyncio.run(create_server().list_tools())}
    assert MCP_PROPOSAL_TOOLS <= set(tools)
    approval = tools["cruxible_proposal_approve"].inputSchema
    assert set(approval["properties"]) == {
        "instance_id",
        "proposal_id",
        "signer_id",
        "candidate_digest",
        "hold",
    }
    serialized = str({name: tools[name].inputSchema for name in MCP_PROPOSAL_TOOLS})
    assert "private_key" not in serialized
    assert "private_key_path" not in serialized
    assert "local_path" not in serialized


def test_permission_tiers_separate_write_approval_and_activation() -> None:
    assert TOOL_PERMISSIONS["cruxible_proposal_list"] == PermissionMode.READ_ONLY
    assert TOOL_PERMISSIONS["cruxible_proposal_review"] == PermissionMode.READ_ONLY
    assert TOOL_PERMISSIONS["cruxible_proposal_withdraw"] == PermissionMode.GOVERNED_WRITE
    assert TOOL_PERMISSIONS["cruxible_proposal_approve"] == PermissionMode.GRAPH_WRITE
    assert TOOL_PERMISSIONS["cruxible_proposal_activate"] == PermissionMode.GRAPH_WRITE
    assert TOOL_PERMISSIONS["cruxible_get"] == PermissionMode.READ_ONLY
    assert TOOL_PERMISSIONS["cruxible_write"] == PermissionMode.GOVERNED_WRITE
    # Removed admin/authoring tools remain gated as runtime operations for CLI/HTTP.
    assert RUNTIME_OPERATION_PERMISSIONS["cruxible_init"] == PermissionMode.ADMIN
    assert RUNTIME_OPERATION_PERMISSIONS["cruxible_body_store"] == PermissionMode.GOVERNED_WRITE
    assert (
        RUNTIME_OPERATION_PERMISSIONS["cruxible_document_propose"] == PermissionMode.GOVERNED_WRITE
    )
    assert (
        RUNTIME_OPERATION_PERMISSIONS["cruxible_proposal_approve_prepare"]
        == PermissionMode.READ_ONLY
    )
    assert (
        RUNTIME_OPERATION_PERMISSIONS["cruxible_proposal_approve_submit"]
        == PermissionMode.GRAPH_WRITE
    )
    for retired in (
        "cruxible_init",
        "cruxible_body_store",
        "cruxible_document_propose",
        "cruxible_proposal_approve_prepare",
        "cruxible_proposal_approve_submit",
    ):
        assert retired not in TOOL_PERMISSIONS


def test_review_summary_options_are_forwarded_by_the_mcp_handler(monkeypatch):
    calls = []
    result = object()

    class Client:
        def review_proposal(self, instance_id, proposal_id, **options):
            calls.append((instance_id, proposal_id, options))
            return result

    monkeypatch.setattr(handlers, "_get_client", lambda: Client())
    assert handlers.handle_playbill_review("inst_1", "proposal", include_body=False) is result
    assert calls[-1][2]["detail"] is False
    assert (
        handlers.handle_playbill_review(
            "inst_1",
            "proposal",
            include_body=False,
            summary_group="group",
            rows_after="cursor",
            rows_limit=3,
            groups_limit=2,
            findings_after="findings",
        )
        is result
    )
    assert calls[-1][2] == {
        "include_body": False,
        "detail": False,
        "summary_after": None,
        "summary_group": "group",
        "rows_after": "cursor",
        "rows_limit": 3,
        "groups_limit": 2,
        "findings_after": "findings",
        "changes_from": 0,
        "definitions_from": 0,
        "groups": False,
        "item_reasons_after": None,
        "item_reasons_limit": None,
    }
