"""Schema laws for the 19-tool Cruxible MCP catalog."""

from __future__ import annotations

import asyncio
from typing import Any

from cruxible_core.mcp.server import create_server
from cruxible_core.runtime.permissions import TOOL_PERMISSIONS


def _schemas() -> dict[str, Any]:
    return {tool.name: tool for tool in asyncio.run(create_server().list_tools())}


def test_registered_schema_catalog_matches_permission_catalog() -> None:
    schemas = _schemas()
    assert len(schemas) == 19
    assert set(schemas) == set(TOOL_PERMISSIONS)


def test_get_publishes_its_protocol_enums_and_admin_tools_stay_off_mcp() -> None:
    schemas = _schemas()
    for removed in ("cruxible_host_create", "cruxible_init", "cruxible_console"):
        assert removed not in schemas

    get = schemas["cruxible_get"].inputSchema
    assert get["properties"]["detail"]["enum"] == [
        "summary",
        "evidence",
        "why",
        "history",
        "incoming",
        "dependents",
        "pairs",
        "runs",
        "backlinks",
        "notes",
        "proof",
        "proof_full",
        "proof-full",
        "body",
    ]


def test_every_instance_id_is_optional_and_names_its_default() -> None:
    # A cold agent must be able to call any tool without first learning an
    # instance id; the server's CRUXIBLE_INSTANCE_ID supplies it.
    offenders: list[str] = []
    for name, tool in _schemas().items():
        properties = tool.inputSchema.get("properties", {})
        if "instance_id" not in properties:
            continue
        if "instance_id" in tool.inputSchema.get("required", ()):
            offenders.append(f"{name}: required")
        elif "CRUXIBLE_INSTANCE_ID" not in (properties["instance_id"].get("description", "")):
            offenders.append(f"{name}: undocumented default")
    assert offenders == []


def test_agent_schema_never_accepts_private_keys_or_local_paths() -> None:
    forbidden = {"private_key", "private_key_path", "local_path", "workspace_root"}
    violations: list[str] = []
    for name, tool in _schemas().items():
        properties = set(tool.inputSchema.get("properties", {}))
        overlap = properties & forbidden
        if overlap:
            violations.append(f"{name}: {sorted(overlap)}")
    assert violations == []


def test_playbill_tools_publish_typed_output_schemas() -> None:
    schemas = _schemas()
    for name, tool in schemas.items():
        assert tool.outputSchema is not None, name


def test_write_tool_exposes_changes_and_definitions_not_plumbing() -> None:
    schemas = _schemas()
    write_schema = schemas["cruxible_write"].inputSchema

    assert {
        "instance_id",
        "because",
        "changes",
        "definitions",
    } <= set(write_schema["properties"])
    forbidden = {"base", "claim_id", "candidate_digest", "predecessor_digest"}
    assert forbidden.isdisjoint(write_schema["properties"])
    for retired in (
        "cruxible_set",
        "cruxible_retire",
        "cruxible_authoring_compile",
        "cruxible_authoring_submit",
        "cruxible_authoring_example",
        "cruxible_authoring_bind",
        "cruxible_claim_type_propose",
        "cruxible_capture_contract_propose",
    ):
        assert retired not in schemas


def test_sql_backlinks_and_inbox_disposition_schemas() -> None:
    schemas = _schemas()
    sql_schema = schemas["cruxible_sql"].inputSchema
    assert set(sql_schema["properties"]) == {
        "instance_id",
        "sql",
        "params",
        "limit",
        "at",
        "timeout_ms",
    }
    assert set(sql_schema["required"]) == {"sql"}

    backlinks_schema = schemas["cruxible_backlinks"].inputSchema
    assert set(backlinks_schema["properties"]) == {
        "instance_id",
        "ref",
        "file",
        "section",
        "limit",
        "cursor",
        "at",
    }

    ack_schema = schemas["cruxible_inbox_ack"].inputSchema
    assert set(ack_schema["properties"]) == {"instance_id", "item_id"}
    assert set(ack_schema["required"]) == {"item_id"}

    dismiss_schema = schemas["cruxible_inbox_dismiss"].inputSchema
    assert set(dismiss_schema["properties"]) == {"instance_id", "item_id", "reason"}
    assert set(dismiss_schema["required"]) == {"item_id", "reason"}


def test_tool_parameters_use_declared_types_except_instance_defined_query_parameters() -> None:
    import ast
    from pathlib import Path

    from cruxible_core.mcp import tools

    tree = ast.parse(Path(tools.__file__).read_text())
    offenders: list[str] = []
    for function in ast.walk(tree):
        if not isinstance(function, ast.FunctionDef) or not function.name.startswith("cruxible_"):
            continue
        for parameter in (*function.args.args, *function.args.kwonlyargs):
            if (function.name, parameter.arg) == ("cruxible_query", "params"):
                continue  # Its accepted QueryDefinition declares the names and scalar types.
            annotation = parameter.annotation
            names = (
                {node.id for node in ast.walk(annotation) if isinstance(node, ast.Name)}
                if annotation is not None
                else set()
            )
            if annotation is None or names & {"dict", "object", "Any"}:
                offenders.append(f"{function.name}.{parameter.arg}")
    assert offenders == [], f"untyped MCP parameters: {offenders}"


def test_bare_key_reference_schema_agrees_across_sdk_and_write_request() -> None:
    from pydantic import TypeAdapter

    from cruxible_client.contracts.authoring.inputs import AuthoringInput
    from cruxible_client.contracts.subject_kinds import SubjectKeyReference
    from cruxible_client.contracts.write import WriteRequest

    expected = SubjectKeyReference.model_json_schema()
    schemas = [
        TypeAdapter(AuthoringInput).json_schema(),
        WriteRequest.model_json_schema(),
    ]
    for schema in schemas:
        reference = schema["$defs"]["SubjectKeyReference"]
        assert reference == expected
        assert {part["type"] for part in reference["properties"]["key"]["anyOf"]} == {
            "object",
            "string",
            "integer",
            "boolean",
        }


def test_proposal_withdraw_describes_optional_reason_codes() -> None:
    tools = _schemas()
    assert "cruxible_proposal_reject" not in tools
    schema = tools["cruxible_proposal_withdraw"].inputSchema
    field = schema["properties"]["reason_code"]
    assert "reason_code" not in schema["required"]
    assert {"type": "string", "pattern": "^[a-z][a-z0-9-]{0,63}$"} in field["anyOf"]
    for example in (
        "out-of-scope",
        "stale-evidence",
        "duplicate",
        "insufficient-evidence",
        "policy-violation",
        "superseded",
    ):
        assert example in field["description"]
