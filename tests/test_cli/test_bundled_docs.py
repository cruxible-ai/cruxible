"""Bundled plain-Markdown user/SDK docs exposure and slim skill guardrails."""

from __future__ import annotations

import json
import os
import tomllib
from pathlib import Path

import pytest
from click.testing import CliRunner

from cruxible_core.agent_skills import CORE_SKILL_NAMES
from cruxible_core.bundled_docs import (
    BUNDLED_DOC_NAMES,
    PYTHON_SDK_DOC_NAME,
    USER_DOC_NAMES,
    DocBundleError,
    bundled_doc_paths,
    bundled_docs_root,
    bundled_python_sdk_doc,
)
from cruxible_core.cli.main import cli

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_pyproject_force_include_matches_23_user_docs_plus_python_sdk() -> None:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    hatch = pyproject["tool"]["hatch"]["build"]["targets"]
    wheel_force = hatch["wheel"]["force-include"]
    sdist_force = hatch["sdist"]["force-include"]
    sdist_exclude = hatch["sdist"]["exclude"]

    assert "/docs/**" in sdist_exclude
    expected_wheel = {
        **{f"docs/{name}": f"cruxible_core/bundled_docs/{name}" for name in USER_DOC_NAMES},
        "packages/cruxible-client/README.md": f"cruxible_core/bundled_docs/{PYTHON_SDK_DOC_NAME}",
    }
    expected_sdist = {
        **{f"docs/{name}": f"docs/{name}" for name in USER_DOC_NAMES},
        "packages/cruxible-client/README.md": "packages/cruxible-client/README.md",
    }
    actual_wheel = {
        src: dest
        for src, dest in wheel_force.items()
        if src.startswith("docs/") or dest.startswith("cruxible_core/bundled_docs/")
    }
    actual_sdist = {
        src: dest
        for src, dest in sdist_force.items()
        if src.startswith("docs/") or src == "packages/cruxible-client/README.md"
    }
    assert actual_wheel == expected_wheel
    assert actual_sdist == expected_sdist
    assert len(USER_DOC_NAMES) == 24
    assert len(BUNDLED_DOC_NAMES) == 25
    assert not any("dev/" in src or "assets/" in src for src in actual_wheel)


def test_bundled_doc_paths_resolve_all_24_files_byte_for_byte() -> None:
    root = bundled_docs_root()
    assert root.resolve() == (REPO_ROOT / "docs").resolve()
    sdk_doc = bundled_python_sdk_doc()
    assert sdk_doc == (REPO_ROOT / "packages/cruxible-client/README.md").resolve()
    assert "Defining a vocabulary" in sdk_doc.read_text(encoding="utf-8")
    paths = bundled_doc_paths()
    assert sorted(paths) == list(BUNDLED_DOC_NAMES)
    for name in USER_DOC_NAMES:
        assert paths[name] == (REPO_ROOT / "docs" / name).resolve()
    assert paths[PYTHON_SDK_DOC_NAME] == sdk_doc


def test_docs_print_cli_command_is_not_registered() -> None:
    result = CliRunner().invoke(cli, ["docs"])
    assert result.exit_code == 2
    assert "No such command 'docs'" in result.output


def test_skills_install_reports_bundled_docs_dir_and_sdk_doc(tmp_path: Path) -> None:
    runner = CliRunner()
    expected_root = (REPO_ROOT / "docs").resolve()
    expected_sdk_doc = (REPO_ROOT / "packages/cruxible-client/README.md").resolve()

    json_res = runner.invoke(
        cli,
        ["skills", "install", "--dir", str(tmp_path / "s1"), "--json"],
        catch_exceptions=False,
    )
    assert json_res.exit_code == 0, json_res.output
    payload = json.loads(json_res.output)
    assert Path(payload["docs_dir"]).resolve() == expected_root
    assert Path(payload["sdk_doc"]).resolve() == expected_sdk_doc

    text_res = runner.invoke(
        cli,
        ["skills", "install", "--dir", str(tmp_path / "s2")],
        catch_exceptions=False,
    )
    assert text_res.exit_code == 0, text_res.output
    assert f"docs: {expected_root}" in text_res.output
    assert f"sdk doc: {expected_sdk_doc}" in text_res.output


def test_slimmed_skills_stay_compact_and_never_instruct_doc_printing() -> None:
    skills_dir = REPO_ROOT / "skills"
    for name in CORE_SKILL_NAMES:
        skill_text = (skills_dir / name / "SKILL.md").read_text(encoding="utf-8")
        assert len(skill_text) <= 2_500, f"{name}/SKILL.md grew to {len(skill_text)} chars"
        assert "cruxible docs" not in skill_text
        assert "cruxible orient" in skill_text
        assert "cruxible next" in skill_text
        assert "cruxible python" in skill_text
        assert "rg" in skill_text
        # No hardcoded schema/code blocks inside SKILL.md.
        assert "```" not in skill_text

    # Shared references remain concise and free of stale doc-printer or MCP tool dumps.
    for ref in (skills_dir / "_shared" / "references").glob("*.md"):
        ref_text = ref.read_text(encoding="utf-8")
        assert "cruxible docs" not in ref_text
        assert "cruxible_proposal_approve" not in ref_text
        assert "cruxible_init" not in ref_text


def test_bundled_docs_root_refuses_symlinked_packaged_and_checkout_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import cruxible_core.bundled_docs as bundled_mod

    external = tmp_path / "external-docs"
    external.mkdir()
    pkg_dir = tmp_path / "repo" / "src" / "cruxible_core"
    pkg_dir.mkdir(parents=True)
    fake_file = pkg_dir / "bundled_docs.py"
    fake_file.write_text("# stub\n", encoding="utf-8")
    os.symlink(external, pkg_dir / "bundled_docs")
    monkeypatch.setattr(bundled_mod, "__file__", str(fake_file))
    with pytest.raises(DocBundleError, match="symbolic link"):
        bundled_docs_root()

    (pkg_dir / "bundled_docs").unlink()
    os.symlink(external, tmp_path / "repo" / "docs")
    with pytest.raises(DocBundleError, match="symbolic link"):
        bundled_docs_root()

    (tmp_path / "repo" / "docs").unlink()
    (tmp_path / "repo" / "docs").mkdir()
    outside_sdk = tmp_path / "outside-sdk.md"
    outside_sdk.write_text("# outside\n", encoding="utf-8")
    sdk_dir = tmp_path / "repo" / "packages" / "cruxible-client"
    sdk_dir.mkdir(parents=True)
    os.symlink(outside_sdk, sdk_dir / "README.md")
    with pytest.raises(DocBundleError, match="symbolic link"):
        bundled_python_sdk_doc()
