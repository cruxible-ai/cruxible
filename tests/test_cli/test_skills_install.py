"""`cruxible skills list|install`: the bundled skills, installed offline and version-locked."""

from __future__ import annotations

import json
import re
import shlex
from pathlib import Path

import pytest
from click.testing import CliRunner

from cruxible_core import __version__
from cruxible_core.agent_skills import (
    CORE_SKILL_NAMES,
    SkillBundleError,
    bundled_skills,
    parse_frontmatter,
)
from cruxible_core.cli.main import cli

REPO_ROOT = Path(__file__).resolve().parents[2]


def _invoke(*args: str, cwd: Path) -> tuple[int, str]:
    runner = CliRunner()
    with runner.isolated_filesystem(temp_dir=cwd):
        result = runner.invoke(cli, list(args), catch_exceptions=False)
        return result.exit_code, result.output


def test_review_skill_registers_a_reviewer_who_can_approve() -> None:
    from cruxible_core.cli.commands.playbill import add_principal

    skill = (REPO_ROOT / "skills/review-state/SKILL.md").read_text()
    example = re.search(r"`cruxible principal add (reviewer [^`]+)`", skill)
    assert example
    with add_principal.make_context("add", shlex.split(example[1])) as ctx:
        assert ctx.params["principal_id"] == "reviewer"
        assert ctx.params["key_dir"] and ctx.params["signer_key"]
        assert ctx.params["permission_mode"] == "graph_write"


def test_bundled_skills_are_the_five_source_folders_byte_for_byte() -> None:
    skills = bundled_skills()
    assert tuple(skill.name for skill in skills) == CORE_SKILL_NAMES
    for skill in skills:
        folder = REPO_ROOT / "skills" / skill.name
        on_disk = {
            path.relative_to(folder).as_posix(): path.read_bytes()
            for path in folder.rglob("*")
            if path.is_file() and not path.name.startswith(".")
        }
        assert {item.path: item.content for item in skill.files} == on_disk
        assert skill.files[0].path == "SKILL.md"
        assert skill.frontmatter["name"] == skill.name
        assert skill.description


def test_frontmatter_requires_name_and_description() -> None:
    with pytest.raises(SkillBundleError):
        parse_frontmatter("# no frontmatter\n", where="x")
    with pytest.raises(SkillBundleError):
        parse_frontmatter("---\nname: a\n---\n", where="x")


def test_skills_list_json_names_version_and_digests(tmp_path: Path) -> None:
    code, output = _invoke("skills", "list", "--json", cwd=tmp_path)
    assert code == 0
    payload = json.loads(output)
    assert payload["version"] == __version__
    assert [row["name"] for row in payload["skills"]] == list(CORE_SKILL_NAMES)
    assert all(row["digest"].startswith("sha256:") for row in payload["skills"])


def test_install_defaults_to_agents_folder_and_is_idempotent(tmp_path: Path) -> None:
    runner = CliRunner()
    with runner.isolated_filesystem(temp_dir=tmp_path) as cwd:
        first = runner.invoke(cli, ["skills", "install", "--json"], catch_exceptions=False)
        assert first.exit_code == 0, first.output
        payload = json.loads(first.output)
        target = Path(cwd) / ".agents" / "skills"
        assert Path(payload["directory"]) == target
        assert {row["outcome"] for row in payload["skills"]} == {"installed"}
        for name in CORE_SKILL_NAMES:
            assert (target / name / "SKILL.md").is_file()
        assert (target / "survey" / "references" / "copy-in.md").is_file()

        again = runner.invoke(cli, ["skills", "install", "--json"], catch_exceptions=False)
        assert {row["outcome"] for row in json.loads(again.output)["skills"]} == {"unchanged"}


def test_install_claude_target_and_named_subset(tmp_path: Path) -> None:
    runner = CliRunner()
    with runner.isolated_filesystem(temp_dir=tmp_path) as cwd:
        result = runner.invoke(
            cli, ["skills", "install", "--claude", "survey"], catch_exceptions=False
        )
        assert result.exit_code == 0, result.output
        installed = sorted(path.name for path in (Path(cwd) / ".claude" / "skills").iterdir())
        assert installed == ["survey"]


def test_install_skips_changed_folder_unless_forced(tmp_path: Path) -> None:
    target = tmp_path / "skills"
    code, _ = _invoke("skills", "install", "--dir", str(target), "survey", cwd=tmp_path)
    assert code == 0
    edited = target / "survey" / "SKILL.md"
    edited.write_text(edited.read_text() + "\nlocal edit\n")
    (target / "survey" / "stray.md").write_text("old release file")

    code, output = _invoke("skills", "install", "--dir", str(target), "survey", cwd=tmp_path)
    assert code == 1
    assert "skipped" in output
    assert "local edit" in edited.read_text()

    code, output = _invoke(
        "skills", "install", "--dir", str(target), "survey", "--force", cwd=tmp_path
    )
    assert code == 0
    assert "replaced" in output
    assert "local edit" not in edited.read_text()
    assert not (target / "survey" / "stray.md").exists()


def test_install_dry_run_writes_nothing(tmp_path: Path) -> None:
    target = tmp_path / "skills"
    code, output = _invoke("skills", "install", "--dir", str(target), "--dry-run", cwd=tmp_path)
    assert code == 0
    assert "would install" in output
    assert not target.exists()


def test_install_refuses_unknown_skill_and_conflicting_targets(tmp_path: Path) -> None:
    runner = CliRunner()
    unknown = runner.invoke(cli, ["skills", "install", "nope", "--dir", str(tmp_path)])
    assert unknown.exit_code == 2
    assert "unknown skill nope" in unknown.output
    both = runner.invoke(cli, ["skills", "install", "--claude", "--dir", str(tmp_path)])
    assert both.exit_code == 2


def test_skills_commands_need_no_daemon_or_workspace(tmp_path: Path, monkeypatch) -> None:
    # A broken workspace binding never reaches a local command.
    (tmp_path / ".cruxible").mkdir()
    (tmp_path / ".cruxible" / "coverage.json").write_text("{not json")
    monkeypatch.setenv("CRUXIBLE_SERVER_SOCKET", str(tmp_path / "absent.sock"))
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["skills", "list"], catch_exceptions=False)
    assert result.exit_code == 0, result.output
