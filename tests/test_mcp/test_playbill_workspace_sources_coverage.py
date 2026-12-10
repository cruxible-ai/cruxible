"""MCP workspace adapters derive source and coverage wire from local bytes."""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any

import pytest

from cruxible_client import contracts
from cruxible_client.contracts.file_catalog import FileCatalog, FileCatalogEntry
from cruxible_core.errors import DataValidationError
from cruxible_core.mcp import handlers


def _coordinate() -> contracts.AcceptedCoordinate:
    return contracts.AcceptedCoordinate(
        git_oid="1" * 40,
        semantic_root="sha256:" + "2" * 64,
        generation_root="sha256:" + "3" * 64,
        compiler_digest="sha256:" + "4" * 64,
    )


def _write_catalog(workspace: Path, *, path: str = "catalog.json") -> None:
    catalog = FileCatalog(
        catalog_kind="portable",
        entries=(
            FileCatalogEntry(
                name="decision",
                locator="docs/decision.md",
                document_id="decision",
                document_kind="decision",
                title="Decision",
                media_type="text/markdown",
                governance_scope=("project:playbill",),
            ),
            # Evidence-only: cited and covered, never compiled.
            FileCatalogEntry(name="notes", locator="docs/notes.md"),
        ),
    )
    (workspace / path).parent.mkdir(parents=True, exist_ok=True)
    (workspace / path).write_text(catalog.model_dump_json(), encoding="utf-8")


def test_workspace_source_compile_and_check_read_bytes_and_derive_bundle(
    monkeypatch,  # type: ignore[no-untyped-def]
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    (workspace / "docs").mkdir(parents=True)
    (workspace / "docs/decision.md").write_text("status: ready\n", encoding="utf-8")
    _write_catalog(workspace)
    monkeypatch.setenv("CRUXIBLE_MCP_WORKSPACE_ROOT", str(workspace))
    checked: dict[str, Any] = {}

    class StubClient:
        def file_context(self, instance_id: str) -> contracts.FileContext:
            return contracts.FileContext(
                accepted_coordinate=_coordinate(),
                documents=[],
            )

        def check_file_bundle(
            self,
            instance_id: str,
            *,
            bundle: dict[str, Any],
        ) -> contracts.FileCheckResult:
            checked.update(bundle)
            return contracts.FileCheckResult(
                compilation_digest=bundle["manifest"]["compilation_digest"],
                accepted_coordinate=_coordinate(),
                alignments=[],
            )

    monkeypatch.setattr(handlers, "_get_client", lambda: StubClient())

    bundle = handlers.handle_playbill_files_compile(
        "inst_test",
        catalog_path="catalog.json",
        repository_root=".",
        local_catalog_path=None,
        root_aliases={},
    )
    result = handlers.handle_playbill_files_check("inst_test", catalog_path="catalog.json")

    assert [item.source.name for item in bundle.documents] == ["decision"]
    assert base64.b64decode(bundle.documents[0].body_base64) == b"status: ready\n"
    assert result.compilation_digest == bundle.manifest.compilation_digest
    assert checked["manifest"]["compilation_digest"] == bundle.manifest.compilation_digest
    assert "repository_root" not in bundle.model_dump_json()


def test_sources_propose_compiles_the_discovered_catalog_and_sends_no_caller_bytes(
    monkeypatch,  # type: ignore[no-untyped-def]
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    (workspace / "docs").mkdir(parents=True)
    (workspace / "docs/decision.md").write_text("status: ready\n", encoding="utf-8")
    _write_catalog(workspace, path=".cruxible/files.yaml")
    monkeypatch.setenv("CRUXIBLE_MCP_WORKSPACE_ROOT", str(workspace))
    proposed: dict[str, Any] = {}

    class StubClient:
        def file_context(self, instance_id: str) -> contracts.FileContext:
            return contracts.FileContext(accepted_coordinate=_coordinate(), documents=[])

        def propose_file_bundle(
            self, instance_id: str, **arguments: Any
        ) -> contracts.ProposalInspection:
            proposed.update(arguments)
            return contracts.ProposalInspection(proposal={}, accepted_coordinate=_coordinate())

    monkeypatch.setattr(handlers, "_get_client", lambda: StubClient())

    handlers.handle_playbill_files_propose(
        "inst_test", file="decision", proposal_name="revise-decision"
    )

    assert proposed["file"] == "decision"
    assert proposed["bundle"]["documents"][0]["source"]["name"] == "decision"
    with pytest.raises(DataValidationError, match="evidence-only"):
        handlers.handle_playbill_files_propose(
            "inst_test", file="notes", proposal_name="revise-notes"
        )


def test_sources_propose_resolves_workspace_path_and_refuses_ambiguous_or_evidence_only(
    monkeypatch,  # type: ignore[no-untyped-def]
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    (workspace / "docs").mkdir(parents=True)
    (workspace / "docs/decision.md").write_text("status: ready\n", encoding="utf-8")
    (workspace / "docs/notes.md").write_text("notes\n", encoding="utf-8")
    (workspace / "docs/shared.md").write_text("shared\n", encoding="utf-8")
    catalog = FileCatalog(
        catalog_kind="portable",
        entries=(
            FileCatalogEntry(
                name="decision",
                locator="docs/decision.md",
                document_id="decision",
                document_kind="decision",
                title="Decision",
                media_type="text/markdown",
                governance_scope=("project:playbill",),
            ),
            FileCatalogEntry(name="notes", locator="docs/notes.md"),
            FileCatalogEntry(
                name="shared-a",
                locator="docs/shared.md",
                document_id="shared-a",
                document_kind="decision",
                title="Shared A",
                media_type="text/markdown",
                governance_scope=("project:playbill",),
            ),
            FileCatalogEntry(
                name="shared-b",
                locator="docs/shared.md",
                document_id="shared-b",
                document_kind="decision",
                title="Shared B",
                media_type="text/markdown",
                governance_scope=("project:playbill",),
            ),
        ),
    )
    catalog_file = workspace / ".cruxible/files.yaml"
    catalog_file.parent.mkdir(parents=True, exist_ok=True)
    catalog_file.write_text(catalog.model_dump_json(), encoding="utf-8")
    monkeypatch.setenv("CRUXIBLE_MCP_WORKSPACE_ROOT", str(workspace))
    proposed: dict[str, Any] = {}

    class StubClient:
        def file_context(self, instance_id: str) -> contracts.FileContext:
            return contracts.FileContext(accepted_coordinate=_coordinate(), documents=[])

        def propose_file_bundle(
            self, instance_id: str, **arguments: Any
        ) -> contracts.ProposalInspection:
            proposed.clear()
            proposed.update(arguments)
            return contracts.ProposalInspection(proposal={}, accepted_coordinate=_coordinate())

    monkeypatch.setattr(handlers, "_get_client", lambda: StubClient())

    # Relative workspace path resolves to canonical source.name ("decision").
    handlers.handle_playbill_files_propose(
        "inst_test", file="docs/decision.md", proposal_name="revise-decision-path"
    )
    assert proposed["file"] == "decision"
    assert "docs/decision.md" not in str(proposed["bundle"])

    # Evidence-only path refuses clearly.
    with pytest.raises(DataValidationError, match="evidence-only"):
        handlers.handle_playbill_files_propose(
            "inst_test", file="docs/notes.md", proposal_name="revise-notes-path"
        )

    # Ambiguous path refuses with candidate source names.
    with pytest.raises(DataValidationError, match="shared-a, shared-b"):
        handlers.handle_playbill_files_propose(
            "inst_test", file="docs/shared.md", proposal_name="revise-shared-path"
        )


def test_workspace_coverage_derives_observations_from_decision_bearing_selection(
    monkeypatch,  # type: ignore[no-untyped-def]
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    source = workspace / "docs/decision.md"
    source.parent.mkdir(parents=True)
    source.write_text("first\nstatus: ready\nthird\n", encoding="utf-8")
    monkeypatch.setenv("CRUXIBLE_MCP_WORKSPACE_ROOT", str(workspace))
    captured: list[dict[str, Any]] = []

    class StubClient:
        def resolve_coverage(
            self,
            instance_id: str,
            *,
            observations: list[dict[str, Any]],
            budget: dict[str, Any] | None,
            scan_budget: dict[str, Any] | None,
        ) -> contracts.CoverageResult:
            captured.extend(observations)
            return contracts.CoverageResult(
                coordinate=_coordinate(),
                result={"tag": "playbill-coverage-result-v2", "spans": []},
            )

    monkeypatch.setattr(handlers, "_get_client", lambda: StubClient())

    handlers.handle_playbill_coverage(
        "inst_test",
        bindings={"docs/decision.md": "external:workspace.decision"},
        ranges=("docs/decision.md:2-2",),
    )
    # The same selection as inline grep output: no saved file, no path.
    handlers.handle_playbill_coverage(
        "inst_test",
        bindings={"docs/decision.md": "external:workspace.decision"},
        grep_results="docs/decision.md:2:status: ready\n",
    )

    assert len(captured) == 2
    assert captured[1]["selections"] == captured[0]["selections"]
    assert captured[0]["source"] == {
        "tag": "playbill-logical-source-identity-v1",
        "plane": "external",
        "identity": "workspace.decision",
    }
    assert base64.b64decode(captured[0]["content_base64"]) == source.read_bytes()
    assert captured[0]["selections"][0]["start_byte"] == len(b"first\n")
    assert "content_digest" in captured[0]


def test_workspace_coverage_status_observes_every_declared_binding(
    monkeypatch,  # type: ignore[no-untyped-def]
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "one.md").write_text("one\n", encoding="utf-8")
    (workspace / "two.md").write_text("two\n", encoding="utf-8")
    monkeypatch.setenv("CRUXIBLE_MCP_WORKSPACE_ROOT", str(workspace))
    counts: list[int] = []

    class StubClient:
        def resolve_coverage(
            self,
            instance_id: str,
            *,
            observations: list[dict[str, Any]],
            budget: dict[str, Any] | None,
            scan_budget: dict[str, Any] | None,
        ) -> contracts.CoverageResult:
            counts.append(len(observations))
            return contracts.CoverageResult(
                coordinate=_coordinate(),
                result={"tag": "playbill-coverage-result-v2", "spans": []},
            )

    monkeypatch.setattr(handlers, "_get_client", lambda: StubClient())

    handlers.handle_playbill_coverage(
        "inst_test",
        bindings={
            "one.md": "external:one",
            "two.md": "ledger:two",
        },
        whole_working_set=True,
    )

    assert counts == [2]


def test_workspace_coverage_binds_through_the_file_catalog(
    monkeypatch,  # type: ignore[no-untyped-def]
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    (workspace / "docs").mkdir(parents=True)
    (workspace / "docs/decision.md").write_text("status: ready\n", encoding="utf-8")
    (workspace / "docs/notes.md").write_text("notes\n", encoding="utf-8")
    _write_catalog(workspace, path=".cruxible/files.yaml")
    monkeypatch.setenv("CRUXIBLE_MCP_WORKSPACE_ROOT", str(workspace))
    sources: list[dict[str, Any]] = []

    class StubClient:
        def resolve_coverage(self, instance_id: str, **arguments: Any) -> contracts.CoverageResult:
            sources.extend(item["source"] for item in arguments["observations"])
            return contracts.CoverageResult(
                coordinate=_coordinate(),
                result={"tag": "playbill-coverage-result-v2", "spans": []},
            )

    monkeypatch.setattr(handlers, "_get_client", lambda: StubClient())

    handlers.handle_playbill_coverage("inst_test", whole_working_set=True)
    handlers.handle_playbill_coverage(
        "inst_test", bindings={"docs/notes.md": "ledger:notes.json"}, files=("docs/notes.md",)
    )

    assert [(item["plane"], item["identity"]) for item in sources] == [
        ("external", "decision"),
        ("external", "notes"),
        ("ledger", "notes.json"),
    ]


def test_merged_tools_take_exactly_one_input_shape() -> None:
    with pytest.raises(DataValidationError, match="observations are resolved as given"):
        handlers.handle_playbill_coverage("inst_test", observations=[], bindings={})
    with pytest.raises(DataValidationError, match="observations are resolved as given"):
        handlers.handle_playbill_coverage("inst_test", observations=[], whole_working_set=True)
    with pytest.raises(DataValidationError, match="a bundle is checked as given"):
        handlers.handle_playbill_files_check("inst_test", bundle={}, root_aliases={"a": "b"})
    with pytest.raises(DataValidationError, match="force applies only"):
        handlers.handle_playbill_floor_export("inst_test", mode="bytes", force=True)
