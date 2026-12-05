"""Regression tests for Round 1 Findings #6, #7, #8, #9, #16 (migration, concurrency, YAML, CLI)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from tests.test_sources.test_source_cli_sdk_and_floor import _context, _patch_cli

from cruxible_client.advanced import SourceFileError
from cruxible_client.authoring.selectors import WorkspaceFiles
from cruxible_client.authoring.source_file import load_source_file, load_source_file_full
from cruxible_client.authoring.workspace import write_workspace_floor
from cruxible_core.cli.main import cli


def test_r1_f6_legacy_catalog_migration_preserves_documents_and_procedure_projections(
    playbill_http: tuple[Any, str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding #6: legacy migration preserves Document declarations and Procedure projections."""

    cx, _instance, workspace = _context(playbill_http, tmp_path)
    runner, prefix = _patch_cli(monkeypatch, cx, workspace)

    (workspace / "docs").mkdir(parents=True, exist_ok=True)
    (workspace / "docs" / "notes.md").write_text("# Notes\nEvidence only.\n")
    (workspace / "docs" / "policy.md").write_text("# Policy\nGoverned policy body.\n")
    (workspace / "docs" / "triage.md").write_text("# Triage\nProcedure projection target.\n")

    files_yaml = workspace / ".cruxible" / "files.yaml"
    files_yaml.parent.mkdir(parents=True, exist_ok=True)
    legacy_payload = {
        "catalog_kind": "portable",
        "entries": [
            {"name": "notes", "locator": "docs/notes.md"},
            {
                "name": "policy-doc",
                "locator": "docs/policy.md",
                "document_id": "policy",
                "document_kind": "policy",
                "title": "Release Policy",
                "media_type": "text/markdown",
                "governance_scope": ["project.work_item"],
                "required_tier": "governed_write",
                "public_uri": "https://example.com/policy",
                "links": [
                    {
                        "relation": "guides",
                        "target_identity": "ClaimType:project.work_item.status",
                    }
                ],
            },
            {
                "kind": "procedure",
                "procedure_identity": {"kind": "Procedure", "name": "triage"},
                "locator": "docs/triage.md",
            },
        ],
    }
    files_yaml.write_text(yaml.safe_dump(legacy_payload, sort_keys=False))

    # 1. Import via `cruxible source apply`
    applied = runner.invoke(
        cli, [*prefix, "source", "apply", "--workspace-root", str(workspace), "--json"]
    )
    assert applied.exit_code == 0, applied.output
    assert json.loads(applied.stdout)["status"] == "landed"

    # 2. Export to `cruxible-sources-v1` (without --force) -> preserves metadata & projections.
    exported = runner.invoke(
        cli, [*prefix, "source", "export", "--workspace-root", str(workspace), "--json"]
    )
    assert exported.exit_code == 0, exported.output
    parsed_yaml = yaml.safe_load(files_yaml.read_text())
    assert parsed_yaml["format"] == "cruxible-sources-v1"
    assert parsed_yaml["sources"]["policy-doc"]["document_kind"] == "policy"
    assert parsed_yaml["sources"]["policy-doc"]["title"] == "Release Policy"
    assert parsed_yaml["sources"]["policy-doc"]["governance_scope"] == ["project.work_item"]
    assert parsed_yaml["sources"]["policy-doc"]["required_tier"] == "governed_write"
    assert parsed_yaml["sources"]["policy-doc"]["public_uri"] == "https://example.com/policy"
    assert len(parsed_yaml["sources"]["policy-doc"]["links"]) == 1
    assert len(parsed_yaml["procedure_projections"]) == 1
    assert parsed_yaml["procedure_projections"][0]["procedure_identity"]["name"] == "triage"

    # 3. `WorkspaceFiles` reconstructs complete Document + Procedure projection entries cleanly!
    wf = WorkspaceFiles(workspace)
    doc_entry = next(e for e in wf.file_entries if e.name == "policy-doc")
    assert doc_entry.is_document
    assert doc_entry.document_id == "policy"
    assert doc_entry.document_kind == "policy"
    assert doc_entry.title == "Release Policy"
    assert doc_entry.public_uri == "https://example.com/policy"
    assert len(doc_entry.links) == 1
    assert len(wf.procedure_projection_entries) == 1
    assert wf.procedure_projection_entries[0].locator == "docs/triage.md"

    # 4. `cruxible files compile` and `cruxible files check` succeed after migration!
    bundle_out = tmp_path / "bundle.json"
    compiled = runner.invoke(
        cli,
        [
            *prefix,
            "files",
            "compile",
            "--root",
            str(workspace),
            "--output",
            str(bundle_out),
        ],
    )
    assert compiled.exit_code == 0, compiled.output
    checked = runner.invoke(cli, [*prefix, "files", "check", "--root", str(workspace), "--json"])
    assert checked.exit_code == 0, checked.output
    checked_json = json.loads(checked.stdout)
    assert any(item["name"] == "policy-doc" for item in checked_json["alignments"]), checked_json


def test_r1_f7_source_apply_detects_concurrent_replacement_and_converges_disjoint_edits(
    playbill_http: tuple[Any, str, Path], tmp_path: Path
) -> None:
    """Finding #7: concurrent replace conflicts cleanly; disjoint edits converge."""

    cx, _instance, workspace = _context(playbill_http, tmp_path)
    for name in ("first.md", "second.md", "third.md", "b1.md", "b2.md", "new-a.md", "new-b.md"):
        (workspace / name).write_text(f"# {name}\n")

    assert cx.sources.add("doc-a", "first.md").status == "landed"
    assert cx.sources.add("doc-b", "b1.md").status == "landed"

    # Export baseline at G1.
    files_yaml = workspace / ".cruxible" / "files.yaml"
    cx.sources.export()
    base_data = yaml.safe_load(files_yaml.read_text())

    # 1. Disjoint edits: remote updates doc-b -> b2.md while local edits doc-a -> second.md.
    assert cx.sources.add("doc-b", "b2.md", replace=True).status == "landed"
    local_edit = yaml.safe_load(yaml.safe_dump(base_data))
    local_edit["sources"]["doc-a"]["path"] = "second.md"
    files_yaml.write_text(yaml.safe_dump(local_edit, sort_keys=False))

    disjoint = cx.sources.apply()
    assert disjoint.status == "landed", disjoint
    live_after_disjoint = {
        item.source.source_id: item.source.spec.path  # type: ignore[union-attr]
        for item in cx.sources.list(source_class="workspace").items
    }
    assert live_after_disjoint == {"doc-a": "second.md", "doc-b": "b2.md"}

    # 2. Conflicting concurrent replacement on the SAME source (`doc-a`):
    #    Re-export at current head (doc-a == second.md), concurrent writer moves doc-a -> third.md,
    #    local edits doc-a -> first.md -> MUST REFUSE with predecessor_mismatch!
    cx.sources.export()
    g2_data = yaml.safe_load(files_yaml.read_text())
    assert cx.sources.add("doc-a", "third.md", replace=True).status == "landed"

    conflict_edit = yaml.safe_load(yaml.safe_dump(g2_data))
    conflict_edit["sources"]["doc-a"]["path"] = "first.md"
    files_yaml.write_text(yaml.safe_dump(conflict_edit, sort_keys=False))

    conflicted = cx.sources.apply()
    assert conflicted.status == "refused", conflicted
    assert any("predecessor_mismatch" in d for d in conflicted.diagnostics), conflicted.diagnostics
    # Verify concurrent writer's `third.md` was NOT overwritten!
    live_after_conflict = {
        item.source.source_id: item.source.spec.path  # type: ignore[union-attr]
        for item in cx.sources.list(source_class="workspace").items
    }
    assert live_after_conflict["doc-a"] == "third.md"

    # 3. Conflicting concurrent add of a new source_id:
    cx.sources.export(force=True)
    g3_data = yaml.safe_load(files_yaml.read_text())
    assert cx.sources.add("doc-new", "new-b.md").status == "landed"
    add_conflict = yaml.safe_load(yaml.safe_dump(g3_data))
    add_conflict["sources"]["doc-new"] = {"class": "workspace", "path": "new-a.md"}
    files_yaml.write_text(yaml.safe_dump(add_conflict, sort_keys=False))
    add_res = cx.sources.apply()
    assert add_res.status == "refused", add_res
    assert any("source.conflict" in d for d in add_res.diagnostics), add_res.diagnostics


def test_r1_f8_section_prefers_live_ledger_and_at_pins_sources_export_and_plan(
    playbill_http: tuple[Any, str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding #8: `section` ignores stale local mirror; `cx.at(old).sources.export()` pins."""

    cx, _instance, workspace = _context(playbill_http, tmp_path)
    runner, prefix = _patch_cli(monkeypatch, cx, workspace)

    (workspace / "old.md").write_text("# Title\nOLD CONTENT.\n")
    (workspace / "new.md").write_text("# Title\nNEW AUTHORITATIVE CONTENT.\n")
    (workspace / "later.md").write_text("# Later\nAdded later.\n")

    added_spec = cx.sources.add("spec", "old.md")
    assert added_spec.status == "landed" and added_spec.coordinate is not None
    old_coord = added_spec.coordinate
    old_oid = old_coord.git_oid
    # Populate BOTH `.cruxible/files.yaml` and `.cruxible/floor/sources/LEDGER` with `old.md`.
    cx.sources.export()
    write_workspace_floor(
        lambda: cx._client.export_floor(cx._instance_id),
        instance_id=cx._instance_id,
        workspace=workspace,
    )

    # Replace `spec` to `new.md` in ledger WITHOUT updating local files.yaml or floor!
    assert cx.sources.add("spec", "new.md", replace=True).status == "landed"
    assert cx.sources.add("later-doc", "later.md").status == "landed"

    # `cruxible section spec#Title` MUST read `new.md` from live ledger, NOT stale `old.md`!
    sec_new = runner.invoke(
        cli, [*prefix, "section", "spec#Title", "--workspace-root", str(workspace)]
    )
    assert sec_new.exit_code == 0, sec_new.output
    assert "NEW AUTHORITATIVE CONTENT." in sec_new.stdout
    assert "OLD CONTENT." not in sec_new.stdout

    # Retire `spec` in ledger WITHOUT updating local files.yaml or floor -> MUST refuse!
    assert cx.sources.remove("spec").status == "landed"
    sec_retired = runner.invoke(
        cli, [*prefix, "section", "spec#Title", "--workspace-root", str(workspace)]
    )
    assert sec_retired.exit_code != 0
    assert "OLD CONTENT." not in sec_retired.output
    assert "cruxible.doc.file_not_catalogued" in sec_retired.output

    # Historical `cx.at(old_coord).sources.export(...)` and `.plan(...)` MUST honor `old_oid`!
    hist_path = tmp_path / "historical-files.yaml"
    hist_export = cx.at(old_coord).sources.export(hist_path)
    assert hist_export.coordinate.git_oid == old_oid
    assert hist_export.sources == 1
    hist_yaml = yaml.safe_load(hist_path.read_text())
    assert hist_yaml["based_on"]["git_oid"] == old_oid
    assert set(hist_yaml["sources"]) == {"spec"}
    assert hist_yaml["sources"]["spec"]["path"] == "old.md"

    hist_plan = cx.at(old_coord).sources.plan(hist_path)
    assert hist_plan.coordinate.git_oid == old_oid
    assert hist_plan.actionable == ()


def test_r1_f9_malformed_duplicate_key_and_unrecognized_yaml_refuse_cleanly(
    playbill_http: tuple[Any, str, Path], tmp_path: Path
) -> None:
    """Finding #9: duplicate keys, unrecognized YAML, and missing fields raise SourceFileError."""

    cx, _instance, workspace = _context(playbill_http, tmp_path)
    files_yaml = workspace / ".cruxible" / "files.yaml"
    files_yaml.parent.mkdir(parents=True, exist_ok=True)

    # 1. Duplicate YAML mapping key -> SourceFileError (not silent last-key-wins) + blocks export.
    files_yaml.write_text(
        "format: cruxible-sources-v1\n"
        "sources:\n"
        "  dup:\n"
        "    class: workspace\n"
        "    path: a.md\n"
        "  dup:\n"
        "    class: workspace\n"
        "    path: b.md\n"
    )
    with pytest.raises(SourceFileError) as dup_err:
        load_source_file_full(files_yaml)
    assert dup_err.value.error_code == "cruxible.source_file.invalid"
    with pytest.raises(SourceFileError) as dup_export:
        cx.sources.export()
    assert dup_export.value.error_code == "cruxible.source_file.export_refused"

    # 2. Unrecognized YAML (missing `format: cruxible-sources-v1`) -> NOT treated as empty catalog!
    files_yaml.write_text("hello: world\ncustom_notes: [1, 2, 3]\n")
    with pytest.raises(SourceFileError) as fmt_err:
        load_source_file(files_yaml)
    assert fmt_err.value.error_code == "cruxible.source_file.unsupported_format"
    with pytest.raises(SourceFileError) as fmt_export:
        cx.sources.export()
    assert fmt_export.value.error_code == "cruxible.source_file.export_refused"

    # 3. Missing required fields on workspace / remote / snapshot -> SourceFileError, no KeyError.
    for bad_entry in (
        {"class": "workspace"},
        {"class": "remote", "uri": "https://example.com/a"},
        {"class": "snapshot", "body_digest": "sha256:" + "0" * 64},
    ):
        files_yaml.write_text(
            yaml.safe_dump({"format": "cruxible-sources-v1", "sources": {"bad": bad_entry}})
        )
        with pytest.raises(SourceFileError) as missing_err:
            load_source_file(files_yaml)
        assert missing_err.value.error_code == "cruxible.source_file.invalid"


def test_r1_f16_cli_source_documented_options_match_click_surface(
    playbill_http: tuple[Any, str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding #16: every documented flag on `cruxible source` works cleanly."""

    cx, _instance, workspace = _context(playbill_http, tmp_path)
    runner, prefix = _patch_cli(monkeypatch, cx, workspace)

    (workspace / "a.md").write_text("# A\n")
    (workspace / "b.md").write_text("# B\n")
    assert (added_a := cx.sources.add("src-a", "a.md")).status == "landed"
    assert added_a.coordinate is not None
    oid_after_a = added_a.coordinate.git_oid
    assert cx.sources.add("src-b", "b.md").status == "landed"

    # `source list --root default --path a.md`
    listed = runner.invoke(
        cli, [*prefix, "source", "list", "--root", "default", "--path", "a.md", "--json"]
    )
    assert listed.exit_code == 0, listed.output
    listed_ids = [item["source"]["identity"]["name"] for item in json.loads(listed.stdout)["items"]]
    assert listed_ids == ["src-a"]

    # `source show src-a --at <oid_after_a>`
    shown = runner.invoke(cli, [*prefix, "source", "show", "src-a", "--at", oid_after_a, "--json"])
    assert shown.exit_code == 0, shown.output
    assert json.loads(shown.stdout)["card"]["source"] == "Source:src-a"

    # `source export <positional FILE>`
    custom_out = tmp_path / "exported.yaml"
    exported = runner.invoke(
        cli,
        [*prefix, "source", "export", str(custom_out), "--workspace-root", str(workspace)],
    )
    assert exported.exit_code == 0, exported.output
    assert custom_out.is_file()

    # `--no-accept` on `source add`
    (workspace / "c.md").write_text("# C\n")
    proposed = runner.invoke(
        cli,
        [
            *prefix,
            "source",
            "add",
            "--id",
            "src-c",
            "c.md",
            "--workspace-root",
            str(workspace),
            "--no-accept",
            "--json",
        ],
    )
    assert proposed.exit_code == 0, proposed.output
    assert json.loads(proposed.stdout)["status"] == "proposed"
