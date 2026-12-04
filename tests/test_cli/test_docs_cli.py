"""`cruxible docs`: offline bundled user docs CLI, section slicing, search, and guardrails."""

from __future__ import annotations

import ast
import json
import re
import subprocess
import tomllib
from pathlib import Path

import pytest
from click.testing import CliRunner

from cruxible_core import __version__
from cruxible_core.bundled_docs import (
    BUNDLED_DOC_NAMES,
    DocNotFoundError,
    DocSectionAmbiguousError,
    DocSectionNotFoundError,
    bundled_docs,
    bundled_docs_root,
    doc_sections,
    get_bundled_doc,
    github_heading_slug,
    search_bundled_docs,
    slice_doc_section,
)
from cruxible_core.cli.main import cli

REPO_ROOT = Path(__file__).resolve().parents[2]


def _invoke(*args: str) -> tuple[int, str]:
    runner = CliRunner()
    result = runner.invoke(cli, list(args), catch_exceptions=False)
    return result.exit_code, result.output


def test_bundled_doc_names_match_git_tracked_user_docs_and_pyproject() -> None:
    tracked = subprocess.run(
        ["git", "ls-files", "docs/*.md"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    tracked_top_level = tuple(
        sorted(
            Path(rel).name
            for rel in tracked.stdout.splitlines()
            if rel.startswith("docs/") and "/" not in rel.removeprefix("docs/")
        )
    )
    assert len(tracked_top_level) == 23
    assert BUNDLED_DOC_NAMES == tracked_top_level
    assert all("dev" not in name for name in BUNDLED_DOC_NAMES)

    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    wheel_fi = pyproject["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]
    sdist_cfg = pyproject["tool"]["hatch"]["build"]["targets"]["sdist"]
    sdist_fi = sdist_cfg["force-include"]

    expected_wheel = {
        f"docs/{name}": f"cruxible_core/bundled_docs/{name}" for name in BUNDLED_DOC_NAMES
    }
    expected_sdist = {f"docs/{name}": f"docs/{name}" for name in BUNDLED_DOC_NAMES}
    actual_wheel_docs = {k: v for k, v in wheel_fi.items() if k.startswith("docs/")}
    actual_sdist_docs = {k: v for k, v in sdist_fi.items() if k.startswith("docs/")}

    assert actual_wheel_docs == expected_wheel
    assert actual_sdist_docs == expected_sdist
    assert "/docs/**" in sdist_cfg["exclude"]


def test_bundled_docs_read_all_23_files_byte_for_byte() -> None:
    root = bundled_docs_root()
    assert root == REPO_ROOT / "docs"
    docs = bundled_docs()
    assert tuple(doc.name for doc in docs) == BUNDLED_DOC_NAMES
    for doc in docs:
        disk = REPO_ROOT / "docs" / doc.name
        raw = disk.read_bytes()
        assert doc.path == disk.resolve()
        assert doc.byte_length == len(raw)
        assert doc.content == raw.decode("utf-8")
        assert doc.slug == doc.name.removesuffix(".md")
        assert doc.title
        assert doc.sections


def test_github_heading_slug_matches_existing_doc_anchors() -> None:
    assert github_heading_slug("A pure provider in one file") == "a-pure-provider-in-one-file"
    assert (
        github_heading_slug("Pages that reflect state: projection blocks")
        == "pages-that-reflect-state-projection-blocks"
    )
    assert github_heading_slug("Registering sources (`cruxible source`)") == (
        "registering-sources-cruxible-source"
    )
    assert github_heading_slug("6. Require a second reviewer (optional)") == (
        "6-require-a-second-reviewer-optional"
    )


def test_docs_list_human_and_json() -> None:
    code, output = _invoke("docs", "list")
    assert code == 0, output
    assert "cli-reference" in output
    assert "lines-and-automation.md" in output
    assert "sections:" in output

    code, raw = _invoke("docs", "list", "--json")
    assert code == 0, raw
    payload = json.loads(raw)
    assert payload["version"] == __version__
    assert payload["count"] == 23
    assert [row["name"] for row in payload["docs"]] == list(BUNDLED_DOC_NAMES)
    cli_row = next(row for row in payload["docs"] if row["slug"] == "cli-reference")
    assert cli_row["line_count"] > 1000
    assert cli_row["byte_length"] > 100_000
    assert any(sec["slug"] == "docs" for sec in cli_row["sections"])


def test_docs_show_by_slug_filename_and_json() -> None:
    expected = (REPO_ROOT / "docs" / "index.md").read_text(encoding="utf-8")

    code, by_slug = _invoke("docs", "show", "index")
    assert code == 0
    assert by_slug == expected

    code, by_filename = _invoke("docs", "show", "index.md")
    assert code == 0
    assert by_filename == expected

    code, raw = _invoke("docs", "show", "index", "--json")
    assert code == 0, raw
    payload = json.loads(raw)
    assert payload["name"] == "index.md"
    assert payload["slug"] == "index"
    assert payload["title"] == "Cruxible documentation"
    assert Path(payload["path"]) == (REPO_ROOT / "docs" / "index.md").resolve()
    assert payload["line_count"] == len(expected.splitlines())
    assert payload["byte_length"] == len(expected.encode("utf-8"))
    assert payload["content"] == expected
    assert isinstance(payload["sections"], list) and payload["sections"]


def test_docs_show_sections_outline_for_large_reference() -> None:
    code, output = _invoke("docs", "show", "cli-reference", "--sections")
    assert code == 0, output
    assert "[#docs]" in output
    assert "[#skills]" in output
    assert "[#proposal]" in output
    assert len(output) < 20_000  # compact outline, never the 380 KiB body

    code, raw = _invoke("docs", "show", "cli-reference", "--sections", "--json")
    assert code == 0, raw
    payload = json.loads(raw)
    assert payload["slug"] == "cli-reference"
    assert all(1 <= sec["level"] <= 3 for sec in payload["sections"])
    docs_sec = next(sec for sec in payload["sections"] if sec["slug"] == "docs")
    assert docs_sec["level"] == 2
    assert docs_sec["start_line"] < docs_sec["end_line"]


def test_docs_show_section_by_slug_title_shorthand_and_substring() -> None:
    doc = get_bundled_doc("lines-and-automation")
    sec, sliced = slice_doc_section(doc, "a-pure-provider-in-one-file")
    assert sec.title == "A pure provider in one file"
    assert sliced.startswith("## A pure provider in one file\n")
    assert "## Recovering missed work" not in sliced

    code, by_slug = _invoke(
        "docs", "show", "lines-and-automation", "--section", "a-pure-provider-in-one-file"
    )
    assert code == 0, by_slug
    assert by_slug == sliced

    code, by_title = _invoke(
        "docs", "show", "lines-and-automation", "--section", "A pure provider in one file"
    )
    assert code == 0, by_title
    assert by_title == sliced

    code, by_shorthand = _invoke("docs", "show", "lines-and-automation#a-pure-provider-in-one-file")
    assert code == 0, by_shorthand
    assert by_shorthand == sliced

    code, by_substring = _invoke(
        "docs", "show", "lines-and-automation", "--section", "pure provider"
    )
    assert code == 0, by_substring
    assert by_substring == sliced

    code, raw = _invoke(
        "docs", "show", "lines-and-automation#a-pure-provider-in-one-file", "--json"
    )
    assert code == 0, raw
    payload = json.loads(raw)
    assert payload["section"]["slug"] == "a-pure-provider-in-one-file"
    assert payload["content"] == sliced


def test_docs_show_refuses_unknown_doc_missing_section_ambiguous_section_and_conflicts() -> None:
    with pytest.raises(DocNotFoundError, match="Available docs"):
        get_bundled_doc("not-a-doc")

    cli_doc = get_bundled_doc("cli-reference")
    with pytest.raises(DocSectionNotFoundError, match="Available sections"):
        slice_doc_section(cli_doc, "definitely-nonexistent-heading")

    with pytest.raises(DocSectionAmbiguousError, match="matched"):
        slice_doc_section(cli_doc, "a")

    code, unknown_doc = _invoke("docs", "show", "does-not-exist")
    assert code == 2
    assert "Available docs" in unknown_doc

    code, missing_sec = _invoke("docs", "show", "index", "--section", "no-such-section")
    assert code == 2
    assert "Available sections" in missing_sec
    assert "start-here" in missing_sec

    code, ambiguous_sec = _invoke("docs", "show", "cli-reference", "--section", "operational")
    assert code == 2
    assert "matched" in ambiguous_sec or "ambiguous" in ambiguous_sec

    code, both_sec = _invoke("docs", "show", "index#start-here", "--section", "guides")
    assert code == 2

    code, outline_and_sec = _invoke("docs", "show", "index", "--sections", "--section", "guides")
    assert code == 2


def test_docs_search_ranking_multi_word_filters_and_bounds() -> None:
    # Heading match should rank above body matches for a heading phrase.
    hits, total = search_bundled_docs("pure provider", limit=5, max_chars=160)
    assert total >= 1
    assert hits
    assert hits[0].match_kind in {"title", "heading"}
    assert hits[0].doc_slug == "lines-and-automation"
    assert hits[0].section_slug == "a-pure-provider-in-one-file"
    assert all(len(hit.excerpt) <= 160 for hit in hits)

    # CLI search with --doc, --limit, --max-chars, --json
    code, raw = _invoke(
        "docs",
        "search",
        "based-on",
        "--doc",
        "cli-reference",
        "--limit",
        "4",
        "--max-chars",
        "120",
        "--json",
    )
    assert code == 0, raw
    payload = json.loads(raw)
    assert payload["doc"] == "cli-reference"
    assert payload["limit"] == 4
    assert payload["max_chars"] == 120
    assert 1 <= len(payload["hits"]) <= 4
    for hit in payload["hits"]:
        assert hit["doc"] == "cli-reference"
        assert len(hit["excerpt"]) <= 120
        assert hit["line"] >= 1
        assert hit["section_slug"]

    # Human output
    code, human = _invoke("docs", "search", "based-on", "--limit", "3")
    assert code == 0, human
    assert "L" in human

    # No matches
    code, empty = _invoke("docs", "search", "zzzyyyxxx-no-match-token")
    assert code == 0
    assert "No matches" in empty


def test_docs_path_directory_and_file() -> None:
    code, dir_out = _invoke("docs", "path")
    assert code == 0
    assert Path(dir_out.strip()) == (REPO_ROOT / "docs").resolve()

    code, file_out = _invoke("docs", "path", "lines-and-automation")
    assert code == 0
    assert Path(file_out.strip()) == (REPO_ROOT / "docs" / "lines-and-automation.md").resolve()

    code, raw = _invoke("docs", "path", "cli-reference.md", "--json")
    assert code == 0
    payload = json.loads(raw)
    assert payload["slug"] == "cli-reference"
    assert Path(payload["path"]) == (REPO_ROOT / "docs" / "cli-reference.md").resolve()


def test_docs_commands_need_no_daemon_or_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A broken workspace binding and absent daemon socket must never break `cruxible docs`.
    (tmp_path / ".cruxible").mkdir()
    (tmp_path / ".cruxible" / "coverage.json").write_text("{not json", encoding="utf-8")
    monkeypatch.setenv("CRUXIBLE_SERVER_SOCKET", str(tmp_path / "absent.sock"))
    monkeypatch.chdir(tmp_path)

    for argv in (
        ["docs", "list"],
        ["docs", "show", "index", "--sections"],
        ["docs", "search", "cruxible", "--limit", "2"],
        ["docs", "path"],
    ):
        result = CliRunner().invoke(cli, argv, catch_exceptions=False)
        assert result.exit_code == 0, (argv, result.output)


def test_doc_sections_ignores_fenced_code_comments() -> None:
    doc = get_bundled_doc("cli-reference")
    sections = doc_sections(doc)
    # Comments inside ```bash or ~~~text fences must never be parsed as headings.
    assert not any(sec.title.startswith("add ") or "TODO" in sec.title for sec in sections)
    assert all(sec.start_line <= sec.end_line for sec in sections)


def test_create_state_skill_python_snippet_is_syntactically_valid() -> None:
    text = (REPO_ROOT / "skills" / "create-state" / "SKILL.md").read_text(encoding="utf-8")
    blocks = re.findall(r"(?:```|~~~)python\n(.*?)\n(?:```|~~~)", text, flags=re.DOTALL)
    assert len(blocks) == 1, f"expected one concise Python SDK snippet, found {len(blocks)}"
    snippet = blocks[0]
    ast.parse(snippet, filename="skills/create-state/SKILL.md")
    for required in ("Cruxible.connect()", "cx.world()", ".define(", "w.note(", "w.write("):
        assert required in snippet, f"missing {required!r} in create-state Python snippet"


def test_audit_doc_and_skill_inaccuracies_stay_fixed() -> None:
    agents_md = (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8")
    assert "graph-format-6" not in agents_md
    assert "graph-format-8" in agents_md

    lines_doc = (REPO_ROOT / "docs" / "lines-and-automation.md").read_text(encoding="utf-8")
    assert "The capability, those Contracts" not in lines_doc
    assert "--declares FILE" in lines_doc
    assert "never Capabilities" in lines_doc

    create_skill = (REPO_ROOT / "skills" / "create-state" / "SKILL.md").read_text(encoding="utf-8")
    assert "until review and attestation harden" not in create_skill
    assert "never rebinds drifted citations" in create_skill
    assert "never refreshes `based-on` pins" in create_skill

    for doc_name in (
        "keeping-knowledge-current.md",
        "evidence-and-admission.md",
        "for-ai-agents.md",
    ):
        body = (REPO_ROOT / "docs" / doc_name).read_text(encoding="utf-8")
        assert "claim attest" in body
        assert "rebind" in body
        assert "based-on" in body


def test_bundled_docs_root_refuses_symlinked_packaged_and_checkout_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    import cruxible_core.bundled_docs as bundled_mod
    from cruxible_core.bundled_docs import DocBundleError, bundled_docs_root

    external = tmp_path / "external"
    external.mkdir()
    (external / "index.md").write_text("# External\n", encoding="utf-8")

    # 1. Symlinked packaged bundled_docs/ root must fail closed without falling back.
    pkg_dir = tmp_path / "pkg" / "src" / "cruxible_core"
    pkg_dir.mkdir(parents=True)
    fake_file = pkg_dir / "bundled_docs.py"
    fake_file.write_text("", encoding="utf-8")
    os.symlink(external, pkg_dir / "bundled_docs")
    monkeypatch.setattr(bundled_mod, "__file__", str(fake_file))
    with pytest.raises(DocBundleError, match="symbolic link"):
        bundled_docs_root()

    # 2. Symlinked checkout docs/ root must also fail closed.
    (pkg_dir / "bundled_docs").unlink()
    os.symlink(external, tmp_path / "pkg" / "docs")
    with pytest.raises(DocBundleError, match="symbolic link"):
        bundled_docs_root()
