"""The MCP get tool: declared parameters, the default profile, and its request."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from cruxible_client.contracts.get_reads import ByteRange, GetRequest
from cruxible_core.errors import DataValidationError
from cruxible_core.mcp import handlers
from cruxible_core.mcp.server import create_server
from cruxible_core.runtime.permissions import PERMISSION_REQUIREMENTS, PermissionMode


def _object_properties(schema: dict[str, Any], defs: dict[str, Any]) -> list[dict[str, Any]]:
    """Every object schema a parameter can take, with $refs resolved."""

    found: list[dict[str, Any]] = []
    for option in schema.get("anyOf", [schema]):
        if "$ref" in option:
            option = defs[option["$ref"].rsplit("/", 1)[1]]
        if option.get("type") == "object":
            found.append(option)
    return found


def test_get_is_a_read_only_default_tool_with_only_declared_parameters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CRUXIBLE_MODE", "read_only")
    tools = {tool.name: tool for tool in asyncio.run(create_server().list_tools())}

    assert PERMISSION_REQUIREMENTS["cruxible_get"] is PermissionMode.READ_ONLY
    schema = tools["cruxible_get"].inputSchema
    defs = schema.get("$defs", {})
    assert schema["required"] == ["ref"]
    assert set(schema["properties"]) == {
        "instance_id",
        "ref",
        "detail",
        "range",
        "at",
        "evaluation_time",
        "limit",
        "cursor",
        "field",
    }
    assert schema["properties"]["detail"]["enum"] == [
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
    # No free-form object: every object a parameter takes declares its fields.
    for name, prop in schema["properties"].items():
        for option in _object_properties(prop, defs):
            assert option.get("properties"), name
            assert option.get("additionalProperties") is not True, name
    assert tools["cruxible_get"].outputSchema is not None


def test_get_handler_builds_the_request_for_the_mcp_surface(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[GetRequest] = []

    def get(instance_id: str, *, request: GetRequest) -> Any:
        assert instance_id == "inst_get"
        captured.append(request)
        return "result"

    monkeypatch.setattr(handlers, "_get_client", lambda: SimpleNamespace(get=get))

    handlers.handle_playbill_get("inst_get", ref="CLM-0123abcd")
    handlers.handle_playbill_get(
        "inst_get",
        ref="Document:design",
        detail="body",
        range=ByteRange(start=0, end=16),
        at="a" * 40,
        evaluation_time="2026-09-01T00:00:00Z",
    )

    assert captured[0].detail == "summary" and captured[0].surface == "mcp"
    assert captured[1].range == ByteRange(start=0, end=16)
    assert captured[1].at == "a" * 40
    assert captured[1].evaluation_time is not None


def test_a_malformed_get_names_the_json_path_and_an_example() -> None:
    with pytest.raises(DataValidationError) as caught:
        handlers.handle_playbill_get(
            "inst_get", ref="Document:design", range=ByteRange(start=0, end=4)
        )

    assert "example" in str(caught.value)
    assert any(item.startswith("$") for item in caught.value.errors)
    with pytest.raises(DataValidationError) as bad_at:
        handlers.handle_playbill_get("inst_get", ref="x", at="not-an-oid")
    assert any(item.startswith("$.at") for item in bad_at.value.errors)


def test_mcp_get_accepts_subject_field_ref_and_refuses_bad_fields(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """``cruxible_get(ref="kind/id#field")`` works for summary, why, history, and dependents."""

    import json

    from mcp.shared.memory import create_connected_server_and_client_session

    from cruxible_client.contracts.write import WriteRequest
    from cruxible_core.service.authoring.write_verbs import service_playbill_write
    from cruxible_core.service.discovery.get import service_playbill_get
    from cruxible_core.storage.cas import BodyAccessContext
    from tests.core_support._write_support import KIND, caller, seed_write_surface

    (tmp_path / "state").mkdir()
    instance, _ = seed_write_surface(tmp_path / "state")
    access = BodyAccessContext(principal_id="mcp-test", can_read_body=True)
    p1 = f"{KIND}/p1"
    dep = f"{KIND}/dep-1"

    written = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Seed premise and dependent for MCP get.",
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
    dep_claim = next(c.claim for c in written.changes if c.subject == dep and c.claim)
    assert dep_claim is not None

    class _ServiceClient:
        def get(self, instance_id: str, *, request: GetRequest) -> Any:
            assert instance_id == "inst_get"
            return service_playbill_get(instance, request=request, access=access)

    monkeypatch.setattr(handlers, "_get_client", lambda: _ServiceClient())
    server = create_server()

    async def _exercise() -> dict[str, Any]:
        async with create_connected_server_and_client_session(server._mcp_server) as session:
            await session.initialize()
            out: dict[str, Any] = {}
            for key, args in (
                ("summary", {"instance_id": "inst_get", "ref": f"{p1}#status"}),
                (
                    "dependents",
                    {"instance_id": "inst_get", "ref": f"{p1}#status", "detail": "dependents"},
                ),
                (
                    "title_dependents",
                    {"instance_id": "inst_get", "ref": f"{p1}#title", "detail": "dependents"},
                ),
                (
                    "history",
                    {"instance_id": "inst_get", "ref": f"{p1}#status", "detail": "history"},
                ),
                ("why", {"instance_id": "inst_get", "ref": f"{p1}#status", "detail": "why"}),
                ("unknown", {"instance_id": "inst_get", "ref": f"{p1}#statuz"}),
                ("malformed", {"instance_id": "inst_get", "ref": f"{p1}#a#b"}),
            ):
                res = await session.call_tool("cruxible_get", args)
                out[key] = res
            return out

    results = asyncio.run(_exercise())

    summary = results["summary"]
    assert not summary.isError
    summary_data = json.loads(summary.content[0].text)
    assert summary_data["ref"] == f"{p1}#status"
    assert summary_data["kind"] == "subject"
    assert [c["predicate"] for c in summary_data["card"]["claims"]] == ["status"]

    deps = results["dependents"]
    assert not deps.isError
    deps_data = json.loads(deps.content[0].text)
    assert deps_data["ref"] == f"{p1}#status"
    assert [d["claim"] for d in deps_data["dependents"]["dependents"]] == [dep_claim]

    title_deps = results["title_dependents"]
    assert not title_deps.isError
    assert json.loads(title_deps.content[0].text)["dependents"]["dependents"] == []

    hist = results["history"]
    assert not hist.isError
    hist_data = json.loads(hist.content[0].text)
    assert hist_data["history"]["revisions"] == []
    assert [e["field"] for e in hist_data["history"]["events"]] == ["status"]

    why = results["why"]
    assert not why.isError
    why_data = json.loads(why.content[0].text)
    assert why_data["kind"] == "claim"
    assert why_data["ref"] == f"{p1}#status"
    assert why_data["why"] is not None

    unknown = results["unknown"]
    assert unknown.isError
    assert "cruxible.get.unknown_field" in unknown.content[0].text

    malformed = results["malformed"]
    assert malformed.isError
    assert "cruxible.get.ref_malformed" in malformed.content[0].text
