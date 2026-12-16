"""Transport-tier and curation laws for the 20-tool Cruxible MCP surface."""

from __future__ import annotations

import asyncio

import pytest

from cruxible_core.errors import ConfigError, PermissionDeniedError
from cruxible_core.mcp.server import create_server
from cruxible_core.runtime.permissions import (
    PERMISSION_REQUIREMENTS,
    RUNTIME_OPERATION_PERMISSIONS,
    TOOL_PERMISSIONS,
    PermissionMode,
    check_permission,
    reset_permissions,
)


def _tool_names() -> set[str]:
    return {tool.name for tool in asyncio.run(create_server().list_tools())}


EXPECTED_MCP_TOOLS = {
    "cruxible_orient",
    "cruxible_query",
    "cruxible_sql",
    "cruxible_get",
    "cruxible_backlinks",
    "cruxible_next_claim",
    "cruxible_next_renew",
    "cruxible_next_release",
    "cruxible_source_capture_landings",
    "cruxible_next",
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
}

RETIRED_MCP_TOOLS = {
    "cruxible_set",
    "cruxible_retire",
    "cruxible_link",
    "cruxible_init",
    "cruxible_console",
    "cruxible_query_spec",
    "cruxible_since",
    "cruxible_duplicates",
    "cruxible_audit",
    "cruxible_floor_export",
    "cruxible_coverage_resolve",
    "cruxible_capture_read",
    "cruxible_capture_erase",
    "cruxible_body_store",
    "cruxible_document_propose",
    "cruxible_files_check",
    "cruxible_files_compile",
    "cruxible_files_propose",
    "cruxible_vocabulary_export",
    "cruxible_vocabulary_plan",
    "cruxible_vocabulary_apply",
    "cruxible_provider_list",
    "cruxible_provider_install",
    "cruxible_provider_retire",
    "cruxible_provider_move",
    "cruxible_kit_build",
    "cruxible_kit_status",
    "cruxible_kit_add",
    "cruxible_kit_remove",
    "cruxible_procedure_run",
    "cruxible_procedure_measure",
    "cruxible_procedure_dispose",
    "cruxible_procedure_readings",
    "cruxible_line_enable",
    "cruxible_line_disable",
    "cruxible_line_evaluate",
    "cruxible_line_dispatch",
    "cruxible_line_run",
    "cruxible_runbook_run",
    "cruxible_runbook_preview",
    "cruxible_inbox_list",
    "cruxible_inbox_get",
    "cruxible_inbox_link",
    "cruxible_prediction_list",
    "cruxible_prediction_propose",
    "cruxible_prediction_settle",
    "cruxible_block_repin",
    "cruxible_block_sync",
    "cruxible_block_detach",
    "cruxible_block_depublish",
    "cruxible_claim_type_migrate",
    "cruxible_claim_attest",
    "cruxible_proposal_readmit",
    "cruxible_proposal_reject",
    "cruxible_proposal_approve_prepare",
    "cruxible_proposal_approve_submit",
    "cruxible_compiler_upgrade",
    "cruxible_principal_propose",
}


def test_single_mcp_surface_serves_exact_20_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CRUXIBLE_MODE", "admin")
    reset_permissions()

    assert len(EXPECTED_MCP_TOOLS) == 20
    assert set(TOOL_PERMISSIONS) == EXPECTED_MCP_TOOLS
    assert _tool_names() == EXPECTED_MCP_TOOLS
    # Legacy CRUXIBLE_MCP_PROFILE=default remains a harmless no-op on the 20-tool surface.
    monkeypatch.setenv("CRUXIBLE_MCP_PROFILE", "default")
    assert _tool_names() == EXPECTED_MCP_TOOLS


def test_removed_tools_are_unregistered_but_keep_runtime_operation_permissions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CRUXIBLE_MODE", "admin")
    reset_permissions()

    server = create_server()
    registered = {tool.name for tool in server._tool_manager.list_tools()}
    assert registered == EXPECTED_MCP_TOOLS
    assert RETIRED_MCP_TOOLS.isdisjoint(registered)
    assert RETIRED_MCP_TOOLS.isdisjoint(TOOL_PERMISSIONS)
    assert RETIRED_MCP_TOOLS <= set(RUNTIME_OPERATION_PERMISSIONS)
    assert RETIRED_MCP_TOOLS <= set(PERMISSION_REQUIREMENTS)


@pytest.mark.parametrize(
    ("mode_name", "mode"),
    [
        ("read_only", PermissionMode.READ_ONLY),
        ("governed_write", PermissionMode.GOVERNED_WRITE),
        ("graph_write", PermissionMode.GRAPH_WRITE),
        ("admin", PermissionMode.ADMIN),
    ],
)
def test_cruxible_mode_filters_the_20_tool_surface_by_tier(
    monkeypatch: pytest.MonkeyPatch,
    mode_name: str,
    mode: PermissionMode,
) -> None:
    monkeypatch.setenv("CRUXIBLE_MODE", mode_name)
    reset_permissions()

    expected = {name for name, tier in TOOL_PERMISSIONS.items() if mode >= tier}
    assert _tool_names() == expected


def test_cruxible_write_covers_mcp_writes_at_governed_write_tier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CRUXIBLE_MODE", "governed_write")
    reset_permissions()
    names = _tool_names()

    assert "cruxible_write" in names
    assert "cruxible_proposal_withdraw" in names
    assert {"cruxible_inbox_ack", "cruxible_inbox_dismiss"} <= names
    assert "cruxible_proposal_approve" not in names
    assert "cruxible_proposal_activate" not in names
    assert not {name for name in names if name.startswith("cruxible_authoring_")}
    for retired in ("cruxible_set", "cruxible_retire", "cruxible_add", "cruxible_claim_retire"):
        assert retired not in TOOL_PERMISSIONS
    assert TOOL_PERMISSIONS["cruxible_write"] == PermissionMode.GOVERNED_WRITE


def test_cruxible_mcp_tools_allowlist_narrows_and_refuses_removed_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CRUXIBLE_MODE", "admin")
    monkeypatch.setenv("CRUXIBLE_MCP_TOOLS", "cruxible_orient,cruxible_sql,cruxible_write")
    reset_permissions()

    assert _tool_names() == {"cruxible_orient", "cruxible_sql", "cruxible_write"}

    monkeypatch.setenv("CRUXIBLE_MODE", "read_only")
    reset_permissions()
    assert _tool_names() == {"cruxible_orient", "cruxible_sql"}

    monkeypatch.setenv("CRUXIBLE_MODE", "admin")
    monkeypatch.setenv("CRUXIBLE_MCP_TOOLS", "cruxible_orient,cruxible_kit_add")
    reset_permissions()
    with pytest.raises(ConfigError, match="Unknown MCP tools in allowlist"):
        create_server()


def test_full_profile_is_retired_and_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CRUXIBLE_MCP_PROFILE", "full")

    with pytest.raises(ConfigError, match="retired"):
        create_server()


def test_standalone_launcher_exits_1_with_concise_stderr_on_retired_full_profile() -> None:
    import os
    import subprocess
    import sys

    env = {
        **{k: v for k, v in os.environ.items() if not k.startswith("CRUXIBLE_")},
        "CRUXIBLE_MCP_PROFILE": "full",
    }
    proc = subprocess.run(
        [sys.executable, "-m", "cruxible_core.mcp"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert proc.returncode == 1
    assert proc.stdout == ""
    assert proc.stderr.startswith("Error: CRUXIBLE_MCP_PROFILE='full' has been retired")
    assert "Traceback" not in proc.stderr


@pytest.mark.parametrize("profile", ["", "expert", "all", "state_authoring", "review"])
def test_retired_profile_names_are_refused(
    monkeypatch: pytest.MonkeyPatch,
    profile: str,
) -> None:
    monkeypatch.setenv("CRUXIBLE_MCP_PROFILE", profile)

    with pytest.raises(ConfigError, match="Invalid CRUXIBLE_MCP_PROFILE"):
        create_server()


def test_permission_checks_fail_closed_for_unknown_and_higher_tier_operations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CRUXIBLE_MODE", "governed_write")
    reset_permissions()
    check_permission("cruxible_body_store")
    with pytest.raises(PermissionDeniedError):
        check_permission("cruxible_proposal_approve_submit")
    with pytest.raises(PermissionDeniedError):
        check_permission("cruxible_init")
    with pytest.raises(ConfigError):
        check_permission("cruxible_evaluate")


def test_a_permission_denial_names_what_the_required_tier_allows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cruxible_client.errors import ErrorResponse, response_to_error
    from cruxible_core.server.errors import error_to_response

    monkeypatch.setenv("CRUXIBLE_MODE", "governed_write")
    reset_permissions()
    with pytest.raises(PermissionDeniedError) as caught:
        check_permission("cruxible_proposal_approve_submit")

    message = str(caught.value)
    assert "requires GRAPH_WRITE mode" in message
    assert "plus submitting approvals and activating" in message
    status, body = error_to_response(caught.value)
    client_error = response_to_error(status, ErrorResponse.model_validate(body.model_dump()))
    assert str(client_error) == message


def test_a_cli_permission_denial_names_the_verb_and_the_tier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import click
    from click.testing import CliRunner

    from cruxible_client.errors import ErrorResponse, response_to_error
    from cruxible_core.cli.main import handle_errors
    from cruxible_core.server.errors import error_to_response

    monkeypatch.setenv("CRUXIBLE_MODE", "governed_write")
    reset_permissions()
    with pytest.raises(PermissionDeniedError) as caught:
        check_permission("cruxible_proposal_approve_submit")
    status, body = error_to_response(caught.value)
    remote = response_to_error(status, ErrorResponse.model_validate(body.model_dump()))

    for error in (caught.value, remote):

        @click.group()
        def root() -> None:
            pass

        # A path outside MUTATING_COMMAND_TARGETS keeps the write-target echo out.
        @root.group()
        def probe() -> None:
            pass

        @probe.command()
        @handle_errors
        def approve() -> None:
            raise error

        result = CliRunner().invoke(root, ["probe", "approve"])
        assert result.exit_code == 1
        assert result.output.strip().splitlines()[0] == (
            # CRUXIBLE_MODE also sets the daemon's capability ceiling here.
            "Error: cruxible probe approve needs the graph_write tier, but the daemon "
            "capability ceiling is governed_write (this request: governed_write). "
            "graph_write mode does everything governed_write does, plus submitting "
            "approvals and activating."
        )
        assert "cruxible_proposal_approve_submit" not in result.output
