"""The MCP write tools: declared parameters, the default profile, and their requests."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from cruxible_client.contracts.get_reads import GetCoordinate
from cruxible_client.contracts.write import (
    FileEvidence,
    SetChange,
    WriteOutcome,
    WriteRequest,
)
from cruxible_core.errors import DataValidationError
from cruxible_core.mcp import handlers
from cruxible_core.mcp.server import create_server


def test_mcp_doc_write_observes_and_applies_through_shared_seam(monkeypatch, tmp_path):
    from cruxible_core.service.authoring.write_verbs import service_playbill_write
    from tests.core_support._write_support import KIND, caller, seed_write_surface

    (tmp_path / "state").mkdir()
    instance, _ = seed_write_surface(tmp_path / "state")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("CRUXIBLE_MCP_WORKSPACE_ROOT", str(workspace))

    class Client:
        def write(self, instance_id, *, request):
            assert request.docs[0].source_id == "doc-notes.md"
            assert str(workspace) not in request.model_dump_json()
            assert "notes.md" not in request.docs[0].model_dump_json().replace("doc-notes.md", "")
            assert [item.source_id for item in request.sources] == ["doc-notes.md"]
            return service_playbill_write(instance, request=request, caller=caller())

    monkeypatch.setattr(handlers, "_get_client", lambda: Client())
    outcome = handlers.handle_playbill_write(
        "inst_write",
        because="Record basis",
        docs=[{"op": "append", "id": "basis", "file": "notes.md", "text": "# Decision\nReady"}],
        changes=[
            {
                "op": "set",
                "subject": f"{KIND}/wi-1",
                "field": "status",
                "value": "ready",
                "evidence": {"kind": "section", "ref": "basis"},
            }
        ],
    )
    assert outcome.docs[0].written and outcome.changes[0].verdict == "supported"
    assert (workspace / "notes.md").read_text() == "# Decision\nReady\n\n"


def _object_properties(schema: dict[str, Any], defs: dict[str, Any]) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    seen_refs: set[str] = set()
    stack = [schema]
    while stack:
        option = stack.pop()
        if "$ref" in option:
            ref = option["$ref"]
            if ref in seen_refs:
                continue
            seen_refs.add(ref)
            option = defs[ref.rsplit("/", 1)[1]]
        stack.extend(option.get("anyOf", []))
        stack.extend(option.get("oneOf", []))
        if option.get("type") == "array" and isinstance(option.get("items"), dict):
            stack.append(option["items"])
        if option.get("type") == "object":
            found.append(option)
    return found


@pytest.mark.parametrize(
    ("tool", "required", "declared"),
    [
        (
            "cruxible_set",
            ["subject", "field", "value", "because"],
            {
                "instance_id",
                "subject",
                "field",
                "value",
                "because",
                "evidence",
                "role",
                "contend",
                "expect",
                "based_on",
                "dry_run",
                "accept",
                "at",
            },
        ),
        (
            "cruxible_retire",
            ["target", "because"],
            {
                "instance_id",
                "target",
                "because",
                "with_claims",
                "reason",
                "expect",
                "dry_run",
                "accept",
                "at",
            },
        ),
        (
            "cruxible_write",
            ["because"],
            {
                "instance_id",
                "changes",
                "definitions",
                "docs",
                "because",
                "subject",
                "dry_run",
                "accept",
                "at",
            },
        ),
    ],
)
def test_write_tools_are_default_governed_write_tools_with_declared_parameters(
    monkeypatch: pytest.MonkeyPatch, tool: str, required: list[str], declared: set[str]
) -> None:
    monkeypatch.setenv("CRUXIBLE_MODE", "governed_write")
    tools = {item.name: item for item in asyncio.run(create_server().list_tools())}

    schema = tools[tool].inputSchema
    defs = schema.get("$defs", {})
    assert sorted(schema["required"]) == sorted(required)
    assert set(schema["properties"]) == declared
    for name, prop in schema["properties"].items():
        for option in _object_properties(prop, defs):
            assert option.get("properties"), name
            assert option.get("additionalProperties") is not True, name
    assert tools[tool].outputSchema is not None


def _capture(monkeypatch: pytest.MonkeyPatch, method: str, *, result: Any = "outcome") -> list[Any]:
    """Record the typed request the handler sends the daemon client's ``method``."""

    captured: list[Any] = []

    def call(instance_id: str, *, request: Any) -> Any:
        assert instance_id == "inst_write"
        captured.append(request)
        return result

    stub = getattr(handlers._get_client, "stub", None)
    if stub is None:
        stub = SimpleNamespace()

        def get_client() -> Any:
            return stub

        get_client.stub = stub  # type: ignore[attr-defined]
        monkeypatch.setattr(handlers, "_get_client", get_client)
    setattr(stub, method, call)
    return captured


def test_handlers_build_typed_requests_for_the_mcp_surface(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    writes = _capture(monkeypatch, "write")

    handlers.handle_playbill_set(
        "inst_write",
        subject="dev.item/a",
        field="status",
        value="done",
        because="Shipped.",
        dry_run=True,
        at="0123456789ab",
        expect="ready",
        evidence={"kind": "capture", "capture": "CAP-0123456789ab"},
    )
    handlers.handle_playbill_retire(
        "inst_write",
        target={"subject": "dev.item/a", "field": "status"},
        because="Gone.",
        expect=["done", "ready"],
    )
    handlers.handle_playbill_write(
        "inst_write",
        changes=[
            {
                "op": "add",
                "subject": "dev.item/a",
                "field": "governs",
                "value": "dev.item/b",
                "expect_absent": True,
            },
            {
                "op": "set",
                "field": "status",
                "value": "done",
                "evidence": {"kind": "contract", "contract": "repo.reports"},
            },
        ],
        because="Linked.",
        subject="dev.item/a",
    )

    set_request, retire_request, write_request = writes
    assert isinstance(set_request, WriteRequest)
    assert set_request.surface == "mcp" and set_request.dry_run and set_request.at == "0123456789ab"
    assert set_request.changes[0].op == "set"
    assert set_request.changes[0].expect == "ready"  # type: ignore[union-attr]
    assert set_request.changes[0].evidence.capture == "CAP-0123456789ab"  # type: ignore[union-attr]
    assert isinstance(retire_request, WriteRequest) and retire_request.surface == "mcp"
    assert retire_request.changes[0].op == "retire"
    assert retire_request.changes[0].expect == ("done", "ready")  # type: ignore[union-attr]
    assert isinstance(write_request, WriteRequest)
    assert write_request.changes[0].op == "add"
    assert write_request.changes[0].expect_absent  # type: ignore[union-attr]
    assert write_request.subject == "dev.item/a"
    assert write_request.changes[1].subject is None  # type: ignore[union-attr]
    assert write_request.changes[1].evidence.contract == "repo.reports"  # type: ignore[union-attr]


def test_a_malformed_write_names_the_json_path_and_an_example(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _capture(monkeypatch, "write")
    with pytest.raises(DataValidationError) as caught:
        handlers.handle_playbill_write(
            "inst_write",
            changes=[{"op": "set", "subject": "no-slash", "field": "status", "value": "x"}],
            because="x",
        )
    assert "example:" in str(caught.value)
    assert any(error.startswith("$.changes.0.set.subject") for error in caught.value.errors)


def test_file_evidence_is_read_in_the_mcp_workspace(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    workspace = tmp_path / "workspace"
    (workspace / ".cruxible").mkdir(parents=True)
    (workspace / "notes.md").write_text("# Notes\n\nStatus: done\n", encoding="utf-8")
    (workspace / ".cruxible" / "files.yaml").write_text(
        """\
tag: playbill-source-catalog-v1
catalog_kind: portable
entries:
  - name: repo.notes
    locator: notes.md
    document_id: notes
    document_kind: note
    title: Notes
    media_type: text/markdown
    compiler_profile: document-v1
    required_tier: governed_write
    governance_scope: [Document:notes]
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("CRUXIBLE_MCP_WORKSPACE_ROOT", str(workspace))
    # cruxible_set with file evidence goes through the workspace write too.
    # The workspace write reads the outcome it returns, so the stub answers a real one.
    accepted = WriteOutcome(
        status="accepted", coordinate=GetCoordinate(git_oid="a" * 12, generation=1)
    )
    writes = _capture(monkeypatch, "write", result=accepted)
    evidence = {"kind": "file", "file": "notes.md#Status: done"}

    handlers.handle_playbill_set(
        "inst_write",
        subject="dev.item/a",
        field="status",
        value="done",
        because="The notes say so.",
        evidence=evidence,
    )
    handlers.handle_playbill_write(
        "inst_write",
        changes=[
            {
                "op": "set",
                "subject": "dev.item/a",
                "field": "status",
                "value": "done",
                "evidence": evidence,
            }
        ],
        because="The notes say so.",
    )

    observed = writes[0].changes[0].evidence
    assert isinstance(observed, FileEvidence) and observed.observation is not None
    assert observed.observation.source_id == "repo.notes"
    change = writes[1].changes[0]
    assert isinstance(change, SetChange) and isinstance(change.evidence, FileEvidence)
    assert change.evidence.observation == observed.observation


def test_write_tool_outputs_declare_each_warning_variant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CRUXIBLE_MODE", "governed_write")
    tools = {item.name: item for item in asyncio.run(create_server().list_tools())}
    for name in ("cruxible_set", "cruxible_retire", "cruxible_write"):
        schema = tools[name].outputSchema
        assert schema is not None
        defs = schema.get("$defs", {})
        verdict = defs["VerdictNotSupportedWarning"]
        newer = defs["NewerCaptureNotCitableWarning"]
        retained = defs["CitationsRetainedWarning"]
        assert verdict["properties"]["code"]["const"] == "cruxible.write.verdict_not_supported"
        assert newer["properties"]["code"]["const"] == "cruxible.write.newer_capture_not_citable"
        assert retained["properties"]["code"]["const"] == "cruxible.write.citations_retained"
        assert "verdict" in verdict["required"] and "capture" not in verdict["properties"]
        assert "capture" in newer["required"] and "verdict" not in newer["properties"]
        assert (
            "retained_citations" in retained["required"] and "verdict" not in retained["properties"]
        )


def test_docs_only_hint_in_mcp_structured_and_text_results(monkeypatch, tmp_path):
    import json

    from cruxible_client.contracts.write import DOCS_ONLY_HINT
    from cruxible_core.service.authoring.write_verbs import service_playbill_write
    from tests.core_support._write_support import caller, seed_write_surface

    (tmp_path / "state").mkdir()
    instance, _ = seed_write_surface(tmp_path / "state")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("CRUXIBLE_MCP_WORKSPACE_ROOT", str(workspace))

    class Client:
        def write(self, instance_id, *, request):
            return service_playbill_write(instance, request=request, caller=caller())

    monkeypatch.setattr(handlers, "_get_client", lambda: Client())
    server = create_server()
    content, structured = asyncio.run(
        server.call_tool(
            "cruxible_write",
            {
                "instance_id": "inst_write",
                "because": "A note",
                "docs": [{"op": "append", "file": "notes.md", "text": "# Note\nDraft"}],
            },
        )
    )
    assert structured["hint"] == DOCS_ONLY_HINT
    assert any(json.loads(block.text).get("hint") == DOCS_ONLY_HINT for block in content)
    assert not structured.get("warnings")


def test_write_doc_ops_advertise_optional_fields_by_type_and_validate_as_the_contract() -> None:
    """The MCP doc ops cost less to read; what they accept and send is the contract's."""

    from cruxible_client.contracts.write import AppendSection, ReplaceSection
    from cruxible_core.mcp.tools import McpAppendSection, McpReplaceSection

    props = McpAppendSection.model_json_schema()["properties"]
    assert {props[name]["type"] for name in ("id", "heading", "name")} == {"string"}
    assert McpReplaceSection.model_json_schema()["properties"]["expect"]["type"] == "string"
    sent = {"file": "n.md", "id": None, "heading": None, "text": "# Basis\n"}
    append = McpAppendSection.model_validate(sent)
    assert append.model_dump(mode="json") == AppendSection.model_validate(sent).model_dump(
        mode="json"
    )
    replace = {"file": "n.md", "section": ["Basis"], "text": "Body.\n", "heading": "Basis"}
    assert McpReplaceSection.model_validate(replace).model_dump(mode="json") == (
        ReplaceSection.model_validate(replace).model_dump(mode="json")
    )
    with pytest.raises(ValueError):
        McpReplaceSection.model_validate({**replace, "expect": "not-a-digest"})


def test_a_create_key_by_field_and_a_wrong_key_shape_on_mcp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Walkthrough S10/S11: the mapping key validates; a wrong shape names the shapes."""

    from cruxible_client.contracts.write import CREATE_KEY_SHAPES, CreateKeyPart

    captured = _capture(monkeypatch, "write")
    handlers.handle_playbill_write(
        "inst_write",
        changes=[
            {
                "op": "create",
                "label": "pair",
                "subject_kind": "sec.exposure",
                "key": {"component": "sec.component/a", "vulnerability": {"created": "v"}},
            },
            {"op": "create", "label": "v", "subject_kind": "sec.vuln", "key": "CVE-2024-1"},
        ],
        because="x",
    )
    assert captured[0].changes[0].key[0] == CreateKeyPart(
        predicate="sec.exposure.component", value="sec.component/a"
    )
    with pytest.raises(DataValidationError) as caught:
        handlers.handle_playbill_write(
            "inst_write",
            changes=[{"op": "create", "label": "a", "subject_kind": "k.x", "key": ["v"]}],
            because="x",
        )
    (error,) = caught.value.errors
    assert CREATE_KEY_SHAPES in error


def test_mcp_write_catalogues_the_workspace_file_it_cites(monkeypatch, tmp_path):
    """Walkthrough S14: an MCP-only agent cites code with no catalogue step of its own."""

    from cruxible_client.contracts.write import CataloguedFile
    from cruxible_core.service.authoring.write_verbs import service_playbill_write
    from tests.core_support._write_support import KIND, caller, seed_write_surface

    (tmp_path / "state").mkdir()
    instance, _ = seed_write_surface(tmp_path / "state")
    workspace = tmp_path / "workspace"
    (workspace / "app").mkdir(parents=True)
    (workspace / "app" / "forms.py").write_text("def handler(request):\n    return None\n")
    monkeypatch.setenv("CRUXIBLE_MCP_WORKSPACE_ROOT", str(workspace))

    class Client:
        def write(self, instance_id, *, request):
            return service_playbill_write(instance, request=request, caller=caller())

    monkeypatch.setattr(handlers, "_get_client", lambda: Client())
    evidence = {"kind": "file", "file": "app/forms.py#def handler"}
    outcome = handlers.handle_playbill_write(
        "inst_write",
        because="Read the handler",
        changes=[
            {
                "op": "set",
                "subject": f"{KIND}/wi-1",
                "field": "status",
                "value": "ready",
                "evidence": evidence,
            }
        ],
    )
    assert outcome.status == "accepted", outcome
    assert outcome.catalogued == (
        CataloguedFile(file="app/forms.py", name="doc-app-forms.py", written=True),
    )
    # Governed auto-registration lands in the ledger without mutating .cruxible/files.yaml.
    assert not (workspace / ".cruxible/files.yaml").exists()
    head = instance.accepted_coordinate()
    assert "sources/doc-app-forms.py.json" in instance.immutable_tree_at(head.git_oid)


def test_mcp_write_cites_a_line_range_read_by_the_adapter(monkeypatch, tmp_path):
    """cruxible_write file evidence takes lines; the adapter reads them, never the daemon."""

    from cruxible_core.service.authoring.write_verbs import service_playbill_write
    from tests.core_support._write_support import KIND, caller, seed_write_surface

    (tmp_path / "state").mkdir()
    instance, _ = seed_write_surface(tmp_path / "state")
    workspace = tmp_path / "workspace"
    (workspace / "app").mkdir(parents=True)
    (workspace / "app" / "forms.py").write_text(
        "def handler(request):\n    check(request)\n    return None\n"
    )
    monkeypatch.setenv("CRUXIBLE_MCP_WORKSPACE_ROOT", str(workspace))
    sent = []

    class Client:
        def write(self, instance_id, *, request):
            sent.append(request)
            return service_playbill_write(instance, request=request, caller=caller())

    monkeypatch.setattr(handlers, "_get_client", lambda: Client())
    outcome = handlers.handle_playbill_write(
        "inst_write",
        because="Read the handler",
        changes=[
            {
                "op": "set",
                "subject": f"{KIND}/wi-1",
                "field": "status",
                "value": "ready",
                "evidence": {"kind": "file", "file": "app/forms.py", "lines": [1, 2]},
            }
        ],
    )
    assert outcome.status == "accepted", outcome
    (request,) = sent
    observation = request.changes[0].evidence.observation
    assert observation.selected_content == b"def handler(request):\n    check(request)"
    assert "app/forms.py" not in observation.model_dump_json()
    set_outcome = handlers.handle_playbill_set(
        "inst_write",
        subject=f"{KIND}/wi-2",
        field="status",
        value="ready",
        because="Read the handler",
        evidence={"kind": "file", "file": "app/forms.py", "lines": 2},
    )
    assert set_outcome.status == "accepted", set_outcome
    assert sent[-1].changes[0].evidence.observation.selected_content == b"    check(request)"


def test_mcp_set_catalogues_the_workspace_file_it_cites(monkeypatch, tmp_path):
    """cruxible_set with file evidence goes through the same workspace write."""

    from cruxible_client.contracts.write import CataloguedFile
    from cruxible_core.service.authoring.write_verbs import service_playbill_write
    from tests.core_support._write_support import KIND, caller, seed_write_surface

    (tmp_path / "state").mkdir()
    instance, _ = seed_write_surface(tmp_path / "state")
    workspace = tmp_path / "workspace"
    (workspace / "app").mkdir(parents=True)
    (workspace / "app" / "forms.py").write_text("def handler(request):\n    return None\n")
    monkeypatch.setenv("CRUXIBLE_MCP_WORKSPACE_ROOT", str(workspace))

    class Client:
        def write(self, instance_id, *, request):
            return service_playbill_write(instance, request=request, caller=caller())

    monkeypatch.setattr(handlers, "_get_client", lambda: Client())
    outcome = handlers.handle_playbill_set(
        "inst_write",
        subject=f"{KIND}/wi-1",
        field="status",
        value="ready",
        because="Read the handler",
        evidence={"kind": "file", "file": "app/forms.py#def handler"},
    )
    assert outcome.status == "accepted", outcome
    assert outcome.catalogued == (
        CataloguedFile(file="app/forms.py", name="doc-app-forms.py", written=True),
    )


@pytest.mark.parametrize(
    ("mode", "ceiling"),
    [("read_only", "read_only"), ("governed_write", "governed_write"), ("admin", None)],
)
def test_a_capped_server_sends_its_cap_with_every_daemon_request(
    monkeypatch: pytest.MonkeyPatch, mode: str, ceiling: str | None
) -> None:
    """Round 2 of gapa-06: the cap is authority. The daemon client carries it, so
    the daemon serves a write, a run or a whoami at the lower of the cap and the
    request's own tier (``test_a_client_ceiling_is_authority_not_wording``)."""

    from cruxible_core.runtime.permissions import reset_permissions

    monkeypatch.setenv("CRUXIBLE_MODE", mode)
    reset_permissions()
    try:
        assert handlers._permission_ceiling() == ceiling
    finally:
        reset_permissions()
