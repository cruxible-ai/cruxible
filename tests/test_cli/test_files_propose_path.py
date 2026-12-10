"""Unit and CLI tests for `files propose` accepting workspace paths."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from click.testing import CliRunner

from cruxible_client import contracts
from cruxible_client.authoring.files import (
    FileProposeResolutionError,
    resolve_propose_file,
)
from cruxible_client.contracts.file_catalog import (
    FileCatalog,
    FileCatalogEntry,
    FileCompilationBundle,
    ResolvedFileInput,
    compile_file_catalog,
)
from cruxible_core.cli.commands import playbill as playbill_cmd
from cruxible_core.cli.main import cli


def _coordinate() -> contracts.AcceptedCoordinate:
    return contracts.AcceptedCoordinate(
        git_oid="1" * 40,
        semantic_root="sha256:" + "2" * 64,
        generation_root="sha256:" + "3" * 64,
        compiler_digest="sha256:" + "4" * 64,
    )


def _doc_entry(
    name: str,
    locator: str,
    *,
    document_id: str | None = None,
) -> FileCatalogEntry:
    return FileCatalogEntry(
        name=name,
        locator=locator,
        document_id=document_id or name,
        document_kind="guide",
        title=f"Title {name}",
        media_type="text/markdown",
        governance_scope=("project:test",),
    )


def _compile(workspace: Path, catalog: FileCatalog) -> FileCompilationBundle:
    return compile_file_catalog(
        catalog,
        repository_root=workspace,
        root_aliases={},
        accepted_base=_coordinate(),
        accepted_documents={},
    )


def test_resolved_file_input_stays_path_free() -> None:
    """Zero wire/bundle digest change: ResolvedFileInput carries no path/locator fields."""

    assert "locator" not in ResolvedFileInput.model_fields
    assert "path" not in ResolvedFileInput.model_fields


def test_resolve_propose_file_name_and_relative_path(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    (workspace / "project-state/docs").mkdir(parents=True)
    (workspace / "project-state/docs/guide.md").write_text("# Guide\n", encoding="utf-8")
    (workspace / "project-state/docs/notes.md").write_text("# Notes\n", encoding="utf-8")
    catalog = FileCatalog(
        catalog_kind="portable",
        entries=(
            _doc_entry("guide", "project-state/docs/guide.md"),
            FileCatalogEntry(name="notes", locator="project-state/docs/notes.md"),
        ),
    )
    bundle = _compile(workspace, catalog)

    assert "project-state/docs/guide.md" not in bundle.model_dump_json()

    # Exact registered source.name match first.
    assert (
        resolve_propose_file("guide", bundle=bundle, catalog=catalog, repository_root=workspace)
        == "guide"
    )
    # Relative workspace path lookup (plain, dotted, and absolute).
    assert (
        resolve_propose_file(
            "project-state/docs/guide.md",
            bundle=bundle,
            catalog=catalog,
            repository_root=workspace,
        )
        == "guide"
    )
    assert (
        resolve_propose_file(
            "./project-state/docs/guide.md",
            bundle=bundle,
            catalog=catalog,
            repository_root=workspace,
        )
        == "guide"
    )
    assert (
        resolve_propose_file(
            str(workspace / "project-state/docs/guide.md"),
            bundle=bundle,
            catalog=catalog,
            repository_root=workspace,
        )
        == "guide"
    )


def test_resolve_propose_file_refuses_evidence_only_by_name_and_path(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    (workspace / "docs").mkdir(parents=True)
    (workspace / "docs/guide.md").write_text("# Guide\n", encoding="utf-8")
    (workspace / "docs/notes.md").write_text("# Notes\n", encoding="utf-8")
    catalog = FileCatalog(
        catalog_kind="portable",
        entries=(
            _doc_entry("guide", "docs/guide.md"),
            FileCatalogEntry(name="notes", locator="docs/notes.md"),
        ),
    )
    bundle = _compile(workspace, catalog)

    with pytest.raises(FileProposeResolutionError) as by_name:
        resolve_propose_file("notes", bundle=bundle, catalog=catalog, repository_root=workspace)
    assert by_name.value.reason == "evidence_only"
    assert "evidence-only" in str(by_name.value)

    with pytest.raises(FileProposeResolutionError) as by_path:
        resolve_propose_file(
            "docs/notes.md", bundle=bundle, catalog=catalog, repository_root=workspace
        )
    assert by_path.value.reason == "evidence_only"
    assert "notes" in str(by_path.value)
    assert "evidence-only" in str(by_path.value)


def test_resolve_propose_file_refuses_ambiguous_path(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    (workspace / "docs").mkdir(parents=True)
    (workspace / "docs/shared.md").write_text("# Shared\n", encoding="utf-8")
    catalog = FileCatalog(
        catalog_kind="portable",
        entries=(
            _doc_entry("alpha", "docs/shared.md", document_id="doc-alpha"),
            _doc_entry("beta", "docs/shared.md", document_id="doc-beta"),
        ),
    )
    bundle = _compile(workspace, catalog)

    with pytest.raises(FileProposeResolutionError) as exc:
        resolve_propose_file(
            "docs/shared.md", bundle=bundle, catalog=catalog, repository_root=workspace
        )
    assert exc.value.reason == "ambiguous"
    assert exc.value.candidates == ("alpha", "beta")
    assert "alpha, beta" in str(exc.value)


def test_resolve_propose_file_matches_governed_workspace_source_paths(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    (workspace / "docs").mkdir(parents=True)
    (workspace / "docs/guide.md").write_text("# Guide\n", encoding="utf-8")
    (workspace / "docs/alt.md").write_text("# Alt\n", encoding="utf-8")
    catalog = FileCatalog(
        catalog_kind="portable",
        entries=(_doc_entry("guide", "docs/guide.md"),),
    )
    bundle = _compile(workspace, catalog)

    class _StubClient:
        def list_sources(
            self,
            instance_id: str,
            *,
            source_class: str | None = None,
            root: str | None = None,
            path: str | None = None,
            include_retired: bool = False,
            limit: int = 10,
        ) -> Any:
            if source_class == "workspace" and root == "default" and path == "docs/alt.md":
                return SimpleNamespace(
                    items=(SimpleNamespace(source=SimpleNamespace(source_id="guide")),)
                )
            if source_class == "workspace" and root == "default" and path == "docs/gov-notes.md":
                return SimpleNamespace(
                    items=(SimpleNamespace(source=SimpleNamespace(source_id="gov-notes")),)
                )
            return SimpleNamespace(items=())

    # Matches a governed workspace source whose source_id is in bundle.documents.
    assert (
        resolve_propose_file(
            "docs/alt.md",
            bundle=bundle,
            catalog=catalog,
            repository_root=workspace,
            client=_StubClient(),
            instance_id="inst_test",
        )
        == "guide"
    )
    # Matches a governed workspace source that has no Document entry -> evidence-only refusal.
    with pytest.raises(FileProposeResolutionError) as exc:
        resolve_propose_file(
            "docs/gov-notes.md",
            bundle=bundle,
            catalog=catalog,
            repository_root=workspace,
            client=_StubClient(),
            instance_id="inst_test",
        )
    assert exc.value.reason == "evidence_only"
    assert "gov-notes" in str(exc.value)


def test_resolve_propose_file_frozen_bundle_candidate_hint(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    (workspace / "docs").mkdir(parents=True)
    (workspace / "docs/guide.md").write_text("# Guide\n", encoding="utf-8")
    (workspace / "docs/policy.md").write_text("# Policy\n", encoding="utf-8")
    catalog = FileCatalog(
        catalog_kind="portable",
        entries=(
            _doc_entry("guide", "docs/guide.md"),
            _doc_entry("policy", "docs/policy.md"),
        ),
    )
    bundle = _compile(workspace, catalog)

    # Registered source.name still works on a frozen bundle.
    assert resolve_propose_file("guide", bundle=bundle, catalog=None) == "guide"

    # A workspace path on a standalone frozen bundle refuses with candidates & repair hint.
    with pytest.raises(FileProposeResolutionError) as exc:
        resolve_propose_file("docs/guide.md", bundle=bundle, catalog=None)
    assert exc.value.reason == "bundle_target_missing"
    assert exc.value.candidates == ("guide", "policy")
    assert "guide, policy" in str(exc.value)
    assert exc.value.repair_commands
    assert "guide, policy" in exc.value.repair_commands[0]


def test_cli_files_propose_accepts_workspace_path_and_prints_bundle_hint(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "ws"
    (workspace / "project-state/docs").mkdir(parents=True)
    (workspace / "project-state/docs/guide.md").write_text("# Guide\n", encoding="utf-8")
    (workspace / "project-state/docs/notes.md").write_text("# Notes\n", encoding="utf-8")
    (workspace / "project-state/docs/shared.md").write_text("# Shared\n", encoding="utf-8")
    catalog = FileCatalog(
        catalog_kind="portable",
        entries=(
            _doc_entry("guide", "project-state/docs/guide.md"),
            FileCatalogEntry(name="notes", locator="project-state/docs/notes.md"),
            _doc_entry("dup-a", "project-state/docs/shared.md", document_id="doc-dup-a"),
            _doc_entry("dup-b", "project-state/docs/shared.md", document_id="doc-dup-b"),
        ),
    )
    catalog_path = workspace / ".cruxible/files.yaml"
    catalog_path.parent.mkdir(parents=True)
    catalog_path.write_text(catalog.model_dump_json(), encoding="utf-8")

    bundle_path = tmp_path / "frozen.json"
    bundle_path.write_text(_compile(workspace, catalog).model_dump_json(), encoding="utf-8")

    sent: list[dict[str, Any]] = []

    class _StubClient:
        def file_context(self, instance_id: str) -> contracts.FileContext:
            return contracts.FileContext(accepted_coordinate=_coordinate(), documents=[])

        def propose_file_bundle(
            self, instance_id: str, **kwargs: Any
        ) -> contracts.ProposalInspection:
            sent.append(kwargs)
            return contracts.ProposalInspection(
                proposal={"admission": {"proposal_id": "prop-1"}},
                accepted_coordinate=_coordinate(),
            )

    monkeypatch.setattr(
        playbill_cmd,
        "_server_call",
        lambda call, **_kw: call(_StubClient(), "inst_test"),
    )
    monkeypatch.chdir(workspace)
    runner = CliRunner()

    # 1. Name lookup.
    res_name = runner.invoke(
        cli,
        ["files", "propose", "--file", "guide", "--name", "rev-1", "--root", str(workspace)],
    )
    assert res_name.exit_code == 0, res_name.output
    assert sent[-1]["file"] == "guide"

    # 2. Relative workspace path lookup -> sends canonical source.name.
    res_path = runner.invoke(
        cli,
        [
            "files",
            "propose",
            "--file",
            "project-state/docs/guide.md",
            "--name",
            "rev-2",
            "--root",
            str(workspace),
        ],
    )
    assert res_path.exit_code == 0, res_path.output
    assert sent[-1]["file"] == "guide"
    assert "guide:" in res_path.output

    # 3. Evidence-only refusal by path.
    res_ev = runner.invoke(
        cli,
        [
            "files",
            "propose",
            "--file",
            "project-state/docs/notes.md",
            "--name",
            "rev-notes",
            "--root",
            str(workspace),
        ],
    )
    assert res_ev.exit_code != 0
    assert "evidence-only" in res_ev.output

    # 4. Ambiguity refusal by path.
    res_ambig = runner.invoke(
        cli,
        [
            "files",
            "propose",
            "--file",
            "project-state/docs/shared.md",
            "--name",
            "rev-shared",
            "--root",
            str(workspace),
        ],
    )
    assert res_ambig.exit_code != 0
    assert "ambiguous" in res_ambig.output
    assert "dup-a, dup-b" in res_ambig.output

    # 5. Frozen --bundle path failure prints repair hint with registered source.name candidates.
    res_frozen = runner.invoke(
        cli,
        [
            "files",
            "propose",
            "--bundle",
            str(bundle_path),
            "--file",
            "project-state/docs/guide.md",
            "--name",
            "rev-frozen",
        ],
    )
    assert res_frozen.exit_code != 0
    assert "dup-a, dup-b, guide" in res_frozen.output
    assert "Repair:" in res_frozen.output
