"""Workspace catalog helpers (`cx.files`) and zero-overlap CLI split (`files` vs `source`)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import pytest
import yaml
from click.testing import CliRunner

from cruxible_client.authoring.files import (
    FileCatalogEditError,
    WorkspaceCatalog,
    add_catalog_entry,
    catalog_file,
    remove_catalog_entry,
)
from cruxible_client.authoring.selectors import WorkspaceFiles
from cruxible_core.cli.main import cli


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    root = tmp_path / "ws"
    (root / "notes").mkdir(parents=True)
    (root / "notes" / "standup.md").write_text("# Standup\n", encoding="utf-8")
    (root / "notes" / "status.md").write_text("# Status\n", encoding="utf-8")
    return root


def test_add_creates_the_catalog_and_the_workspace_reads_it(workspace: Path) -> None:
    edit = WorkspaceCatalog(workspace).add("standup", "notes/standup.md")
    assert edit.status == "added"
    assert edit.entry.locator == "notes/standup.md"
    catalog = workspace / ".cruxible" / "files.yaml"
    assert yaml.safe_load(catalog.read_text()) == {
        "catalog_kind": "portable",
        "entries": [{"name": "standup", "locator": "notes/standup.md"}],
    }
    assert (
        WorkspaceFiles(workspace).path_for_file("standup")
        == (workspace / "notes" / "standup.md").resolve()
    )


def test_add_declares_a_document_and_keeps_entries_sorted(workspace: Path) -> None:
    cat = WorkspaceCatalog(workspace)
    assert cat.add("standup", "notes/standup.md").status == "added"
    edit = cat.add(
        "status-page",
        "notes/status.md",
        document_id="status",
        document_kind="page",
        title="Status",
        governance_scope=("team",),
    )
    assert edit.status == "added"
    assert edit.entry.media_type == "text/markdown"
    entries = yaml.safe_load((workspace / ".cruxible" / "files.yaml").read_text())["entries"]
    assert [entry["name"] for entry in entries] == ["standup", "status-page"]
    assert entries[1]["governance_scope"] == ["team"]


def test_a_duplicate_name_refuses_unless_replace(workspace: Path) -> None:
    cat = WorkspaceCatalog(workspace)
    assert cat.add("standup", "notes/standup.md").status == "added"
    before = (workspace / ".cruxible" / "files.yaml").read_bytes()
    with pytest.raises(FileCatalogEditError) as refused:
        cat.add("standup", "notes/status.md")
    assert refused.value.reason == "entry_exists"
    assert (workspace / ".cruxible" / "files.yaml").read_bytes() == before
    replaced = cat.add("standup", "notes/status.md", replace=True)
    assert replaced.status == "replaced"
    assert replaced.entry.locator == "notes/status.md"


@pytest.mark.parametrize(
    ("fields", "reason"),
    [
        ({"document_id": "status"}, "entry_invalid"),
        ({"name": "Bad Name"}, "name_invalid"),
    ],
    ids=["partial-document", "malformed-name"],
)
def test_an_invalid_entry_refuses_typed_and_writes_nothing(
    workspace: Path, fields: dict[str, object], reason: str
) -> None:
    name = str(fields.pop("name", "status-page"))
    with pytest.raises(FileCatalogEditError) as raised:
        add_catalog_entry(
            workspace, name=name, path=workspace / "notes" / "status.md", fields=fields
        )
    assert raised.value.reason == reason
    assert not (workspace / ".cruxible" / "files.yaml").exists()


def test_a_duplicate_document_target_refuses(workspace: Path) -> None:
    document = {
        "document_id": "status",
        "document_kind": "page",
        "title": "Status",
        "media_type": "text/markdown",
        "governance_scope": ("team",),
    }
    add_catalog_entry(
        workspace, name="one", path=workspace / "notes" / "status.md", fields=document
    )
    with pytest.raises(FileCatalogEditError) as raised:
        add_catalog_entry(
            workspace, name="two", path=workspace / "notes" / "standup.md", fields=document
        )
    assert raised.value.reason == "entry_invalid"


def test_paths_outside_the_workspace_or_missing_refuse(workspace: Path, tmp_path: Path) -> None:
    outside = tmp_path / "elsewhere.md"
    outside.write_text("x\n", encoding="utf-8")
    with pytest.raises(FileCatalogEditError) as raised:
        add_catalog_entry(workspace, name="out", path=outside, fields={})
    assert raised.value.reason == "path_outside_workspace"
    with pytest.raises(FileCatalogEditError) as missing:
        add_catalog_entry(workspace, name="gone", path=workspace / "notes" / "gone.md", fields={})
    assert missing.value.reason == "path_not_a_file"


def test_remove_drops_one_entry_and_the_file_with_the_last(workspace: Path) -> None:
    cat = WorkspaceCatalog(workspace)
    cat.add("standup", "notes/standup.md")
    cat.add("status-page", "notes/status.md")
    first = remove_catalog_entry(workspace, name="standup")
    assert first.status == "removed"
    assert not first.catalog_removed
    entries = yaml.safe_load((workspace / ".cruxible" / "files.yaml").read_text())["entries"]
    assert [entry["name"] for entry in entries] == ["status-page"]
    with pytest.raises(FileCatalogEditError) as missing:
        remove_catalog_entry(workspace, name="standup")
    assert missing.value.reason == "entry_missing"
    last = remove_catalog_entry(workspace, name="status-page")
    assert last.status == "removed" and last.catalog_removed
    assert not (workspace / ".cruxible" / "files.yaml").exists()


@pytest.mark.parametrize(
    "relative",
    [
        ".cruxible/sources.yaml",
        "sources.yaml",
        ".cruxible/sources.local.yaml",
        "sources.local.yaml",
    ],
)
def test_old_catalog_names_refuse_with_a_rename_repair_and_no_reads(
    workspace: Path, relative: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cruxible_client.authoring.files import load_file_catalog
    from cruxible_client.contracts.file_catalog import FileCatalogRenameRequired

    old = workspace / relative
    old.parent.mkdir(parents=True, exist_ok=True)
    old.write_bytes(b"invalid YAML; must never be read")
    new = old.with_name(old.name.replace("sources", "files", 1))

    def no_read(*args: object, **kwargs: object) -> bytes:
        raise AssertionError("legacy catalog contents must not be read")

    with monkeypatch.context() as guarded:
        guarded.setattr(Path, "read_bytes", no_read)
        for action in (
            lambda: WorkspaceFiles(workspace),
            lambda: add_catalog_entry(
                workspace, name="standup", path=workspace / "notes/standup.md", fields={}
            ),
            lambda: load_file_catalog(old, None),
        ):
            with pytest.raises(FileCatalogRenameRequired) as refused:
                action()
            assert refused.value.error_code == "cruxible.files.catalog_rename_required"
            assert refused.value.renames == ((old, new),)
            assert f"rename {old} to {new}" in str(refused.value)
    assert old.read_bytes() == b"invalid YAML; must never be read"
    assert not new.exists()


def test_old_overlay_is_not_silently_ignored_with_a_new_portable_catalog(workspace: Path) -> None:
    from cruxible_client.contracts.file_catalog import FileCatalogRenameRequired

    WorkspaceCatalog(workspace).add("standup", "notes/standup.md")
    old = workspace / ".cruxible/sources.local.yaml"
    old.write_text("not read")
    with pytest.raises(FileCatalogRenameRequired):
        WorkspaceFiles(workspace)


def test_public_catalog_cli_cuts_old_names_and_enforces_zero_overlap() -> None:
    runner = CliRunner()
    old = runner.invoke(cli, ["sources", "--help"])
    assert old.exit_code != 0
    assert "No such command 'sources'" in old.output
    # Zero-overlap CLI split: `cruxible files` keeps only compile|check|propose.
    assert runner.invoke(cli, ["files", "add"]).exit_code == 2
    assert runner.invoke(cli, ["files", "remove"]).exit_code == 2
    files_help = runner.invoke(cli, ["files", "--help"])
    assert files_help.exit_code == 0
    for expected in ("compile", "check", "propose"):
        assert expected in files_help.output
    # `cruxible source` owns ingest|add|remove|list|show|export|plan|apply.
    source_help = runner.invoke(cli, ["source", "--help"])
    assert source_help.exit_code == 0
    for expected in ("ingest", "add", "remove", "list", "show", "export", "plan", "apply"):
        assert expected in source_help.output
    repin = runner.invoke(cli, ["block", "repin", "--help"])
    assert repin.exit_code == 0
    assert "FILE BLOCK_ID" in repin.output
    propose = runner.invoke(cli, ["files", "propose", "--help"])
    assert propose.exit_code == 0
    assert "--file" in propose.output
    assert "--source" not in propose.output


def test_depublish_help_names_the_stored_file_identity() -> None:
    result = CliRunner().invoke(cli, ["block", "depublish", "--help"])
    assert result.exit_code == 0
    assert "FILE_ID BLOCK_ID" in result.output
    assert "SOURCE_ID" not in result.output
    assert (
        "the stored projection file identity; the file and catalog entry need not still exist"
        in " ".join(result.output.split())
    )


def test_the_sdk_catalog_helper_declares_documents_and_removes_them(
    workspace: Path, tmp_path: Path
) -> None:
    from cruxible_client.authoring.sdk import Cruxible

    twin = tmp_path / "twin"
    (twin / "notes").mkdir(parents=True)
    (twin / "notes" / "status.md").write_text("# Status\n", encoding="utf-8")
    direct = catalog_file(
        workspace,
        name="status-page",
        path=workspace / "notes" / "status.md",
        document_id="status",
        document_kind="page",
        title="Status",
        governance_scope=("team", "ops"),
    )
    cx = Cruxible(
        client=cast(Any, None),
        instance_id="inst",
        workspace=twin,
        access_profile=cast(Any, None),
        clock=None,
    )
    edit = cx.files.add(
        "status-page",
        "notes/status.md",
        document_id="status",
        document_kind="page",
        title="Status",
        governance_scope=("team", "ops"),
    )
    assert edit.model_dump(mode="json") == direct.model_dump(mode="json")
    assert (twin / ".cruxible" / "files.yaml").read_bytes() == (
        workspace / ".cruxible" / "files.yaml"
    ).read_bytes()
    with pytest.raises(FileCatalogEditError) as refused:
        cx.files.add("status-page", "notes/status.md")
    assert refused.value.reason == "entry_exists"
    assert cx.files.remove("status-page").catalog_removed


def test_name_is_optional_and_a_bad_one_refuses_with_a_valid_example(workspace: Path) -> None:
    """Walkthrough S15: PATH alone takes the name a citing write gives it."""

    with pytest.raises(FileCatalogEditError) as refused:
        WorkspaceCatalog(workspace).add("notes/standup.md", "notes/standup.md")
    assert "'notes/standup.md' is not a catalog name" in str(refused.value)
    assert "e.g. doc-notes-standup.md" in str(refused.value)
    assert not (workspace / ".cruxible" / "files.yaml").exists()

    edit = WorkspaceCatalog(workspace).add("notes/status.md")
    assert (edit.name, edit.entry.locator) == ("doc-notes-status.md", "notes/status.md")
