"""Tests for unified cite(...) evidence constructor."""

from __future__ import annotations

from pathlib import Path

import pytest

from cruxible_client import CitationSpec, cite
from cruxible_client.authoring.cite import resolve_evidence_arg
from cruxible_client.contracts.write import (
    CaptureEvidence,
    FileEvidence,
    SectionEvidence,
    SelfEvidence,
    SnapshotEvidence,
)


def test_cite_workspace_file_shorthands_and_explicit_selectors(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    doc = ws / "docs" / "spec.md"
    doc.parent.mkdir()
    doc.write_text("# Overview\n\nRule one.\nRule two.\n", encoding="utf-8")

    # Line range shorthand & explicit lines
    ev_range = cite("docs/spec.md:3-4").resolve(workspace=ws)
    assert isinstance(ev_range, FileEvidence)
    assert ev_range.file == "docs/spec.md"
    assert ev_range.lines == (3, 4)

    ev_single = cite("docs/spec.md:3").resolve(workspace=ws)
    assert isinstance(ev_single, FileEvidence)
    assert ev_single.lines == (3, 3)

    ev_kw_lines = cite(doc, lines=(2, 4)).resolve(workspace=ws)
    assert isinstance(ev_kw_lines, FileEvidence)
    assert ev_kw_lines.file == "docs/spec.md"
    assert ev_kw_lines.lines == (2, 4)

    ev_str_lines = cite("docs/spec.md", lines="3-4").resolve(workspace=ws)
    assert isinstance(ev_str_lines, FileEvidence)
    assert ev_str_lines.lines == (3, 4)

    # Anchor shorthand & explicit anchor
    ev_anchor = cite("docs/spec.md#Rule one.").resolve(workspace=ws)
    assert isinstance(ev_anchor, FileEvidence)
    assert ev_anchor.path == "docs/spec.md"
    assert ev_anchor.anchor == "Rule one."

    ev_anchor_kw = cite("docs/spec.md", anchor="Rule two.").resolve(workspace=ws)
    assert isinstance(ev_anchor_kw, FileEvidence)
    assert ev_anchor_kw.anchor == "Rule two."

    # Section path (string and sequence) + preamble
    ev_sec = cite("docs/spec.md", section="Overview/Details").resolve(workspace=ws)
    assert isinstance(ev_sec, SectionEvidence)
    assert ev_sec.file == "docs/spec.md"
    assert ev_sec.section == ("Overview", "Details")

    ev_sec_seq = cite("docs/spec.md", section=["A/B", "C"]).resolve(workspace=ws)
    assert isinstance(ev_sec_seq, SectionEvidence)
    assert ev_sec_seq.section == ("A/B", "C")

    ev_preamble = cite("docs/spec.md#").resolve(workspace=ws)
    assert isinstance(ev_preamble, SectionEvidence)
    assert ev_preamble.section == ()


def test_cite_external_file_and_snapshot_options(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    ext = tmp_path / "external_advisory.json"
    ext.write_text('{"id": "ADV-1"}\n', encoding="utf-8")

    # External path auto-detects SnapshotEvidence
    ev_ext = cite(ext).resolve(workspace=ws)
    assert isinstance(ev_ext, SnapshotEvidence)
    assert ev_ext.snapshot == str(ext.resolve())
    assert ev_ext.whole is True

    ev_ext_lines = cite(
        ext, lines=(1, 1), source_id="adv-feed", media_type="application/json", replace=True
    ).resolve(workspace=ws)
    assert isinstance(ev_ext_lines, SnapshotEvidence)
    assert ev_ext_lines.lines == (1, 1)
    assert ev_ext_lines.source_id == "adv-feed"
    assert ev_ext_lines.media_type == "application/json"
    assert ev_ext_lines.replace is True
    assert ev_ext_lines.whole is False

    # Bare workspace file and whole=True workspace file stay FileEvidence (WorkspaceSourceSpec)
    inside = ws / "report.pdf"
    inside.write_bytes(b"%PDF-1.7\n")
    ev_whole = cite("report.pdf").resolve(workspace=ws)
    assert isinstance(ev_whole, FileEvidence)
    assert ev_whole.file == "report.pdf"
    assert ev_whole.whole is True

    feed = ws / "compliance_feeds" / "tick_10.json"
    feed.parent.mkdir()
    feed.write_text('{"tick": 10, "status": "ok"}\n', encoding="utf-8")
    ev_bare_ws = cite("compliance_feeds/tick_10.json").resolve(workspace=ws)
    assert isinstance(ev_bare_ws, FileEvidence)
    assert ev_bare_ws.file == "compliance_feeds/tick_10.json"
    assert ev_bare_ws.whole is True

    ev_whole_ws = cite("compliance_feeds/tick_10.json", whole=True).resolve(workspace=ws)
    assert isinstance(ev_whole_ws, FileEvidence)
    assert ev_whole_ws.file == "compliance_feeds/tick_10.json"
    assert ev_whole_ws.whole is True

    # Absolute path inside workspace preserves repo-relative path without leaking host paths
    ev_abs_ws = cite(feed).resolve(workspace=ws)
    assert isinstance(ev_abs_ws, FileEvidence)
    assert ev_abs_ws.file == "compliance_feeds/tick_10.json"
    assert ev_abs_ws.whole is True

    # Explicit snapshot=True forces a CAS snapshot even for a workspace file
    ev_forced_snap = cite("report.pdf", snapshot=True).resolve(workspace=ws)
    assert isinstance(ev_forced_snap, SnapshotEvidence)
    assert ev_forced_snap.snapshot == str(inside.resolve())
    assert ev_forced_snap.whole is True

    # Existing registered snapshot source id
    ev_sid = cite("advisory-2026").resolve(workspace=ws)
    assert isinstance(ev_sid, SnapshotEvidence)
    assert ev_sid.source_id == "advisory-2026"
    assert ev_sid.snapshot is None
    assert ev_sid.whole is True


def test_cite_capture_ref_and_multi_evidence_resolution(tmp_path: Path) -> None:
    ev_cap = cite("CAP-0123456789ab").resolve(workspace=tmp_path)
    assert isinstance(ev_cap, CaptureEvidence)
    assert ev_cap.capture == "CAP-0123456789ab"

    digest = "sha256:" + "a" * 64
    ev_sha = cite(digest).resolve(workspace=tmp_path)
    assert isinstance(ev_sha, CaptureEvidence)
    assert ev_sha.capture == digest

    multi = resolve_evidence_arg(
        [cite("CAP-0123456789ab"), SelfEvidence(self="note")],
        workspace=tmp_path,
    )
    assert isinstance(multi, tuple) and len(multi) == 2
    assert isinstance(cite("CAP-0123456789ab"), CitationSpec)


def test_cite_rejects_conflicting_selectors() -> None:
    with pytest.raises(ValueError, match="inline '#anchor'"):
        cite("a.md#foo", lines=1)
    with pytest.raises(ValueError, match="inline ':start-end'"):
        cite("a.md:1-2", anchor="foo")
    with pytest.raises(ValueError, match="at most one"):
        cite("a.md", lines=1, section="Intro")
    with pytest.raises(ValueError, match="whole=True"):
        cite("a.md", whole=True, lines=1)
    with pytest.raises(ValueError, match="Capture citation"):
        cite("CAP-0123456789ab", whole=True)
    with pytest.raises(ValueError, match="Capture citation"):
        cite("CAP-0123456789ab", snapshot=True)
    with pytest.raises(ValueError, match="end must be >= start"):
        cite("a.md:5-2")


def test_file_evidence_whole_flag_validation() -> None:
    ev = FileEvidence(file="compliance_feeds/tick_10.json", whole=True)
    assert ev.whole is True
    assert ev.path == "compliance_feeds/tick_10.json"
    assert ev.model_dump(mode="json")["whole"] is True
    assert "whole" not in FileEvidence.from_lines("docs/a.md", 1, 2).model_dump(mode="json")

    with pytest.raises(ValueError, match="whole=True"):
        FileEvidence.model_validate({"file": "docs/a.md#anchor", "whole": True})
    with pytest.raises(ValueError, match="whole=True"):
        FileEvidence.model_validate({"file": "docs/a.md", "lines": (1, 2), "whole": True})


def test_match_exact_lines_and_workspace_relative_resolution(tmp_path: Path) -> None:
    path = tmp_path / "sample.txt"
    path.write_bytes(b"a needle\r\nneedle\r\n  details\r\nend")
    assert cite(path, match="needle").lines == (2, 2)
    spec = cite("sample.txt", match="needle\n  details")
    assert isinstance(spec, CitationSpec)
    evidence = spec.resolve(workspace=tmp_path)
    assert isinstance(evidence, FileEvidence) and evidence.lines == (2, 3)
    snapshot = cite(path, match="end", snapshot=True).resolve(workspace=tmp_path)
    assert isinstance(snapshot, SnapshotEvidence) and snapshot.lines == (4, 4)
    with pytest.raises(ValueError, match="no match"):
        cite(path, match="need")
    with pytest.raises(ValueError, match="another selector"):
        cite(path, match="needle", lines=1)
    with pytest.raises(ValueError, match="another selector"):
        cite(f"{path}:1", match="needle")
    prior = cite(path, match="end")
    path.write_text("end\n")
    with pytest.raises(ValueError, match="moved"):
        prior.resolve(workspace=tmp_path)
    path.write_text("x\nx\nx")
    with pytest.raises(ValueError, match="ambiguous"):
        cite(path, match="x\nx")


def test_match_trailing_blank_line_does_not_match_past_eof(tmp_path: Path) -> None:
    path = tmp_path / "single.txt"
    for raw in (b"alpha\n", b"alpha\r\n", b"alpha"):
        path.write_bytes(raw)
        assert cite(path, match="alpha").lines == (1, 1)
        assert cite(path, match="alpha\n").lines == (1, 1)
        with pytest.raises(ValueError, match="no match"):
            cite(path, match="alpha\n\n")
        with pytest.raises(ValueError, match="no match"):
            cite(path, match="alpha\r\n\r\n")

    path.write_bytes(b"alpha\n\n")
    assert cite(path, match="alpha\n\n").lines == (1, 2)
    with pytest.raises(ValueError, match="no match"):
        cite(path, match="alpha\n\n\n")

    path.write_bytes(b"alpha\n\nbeta\n")
    assert cite(path, match="alpha\n\n").lines == (1, 2)
    assert cite(path, match="alpha\n\nbeta").lines == (1, 3)


def test_match_json_object_with_escaped_and_nested_braces(tmp_path: Path) -> None:
    path = tmp_path / "items.json"
    path.write_text(
        '[\n  {"id":"other"},\n  {\n    "id":"ADV-007",\n'
        '    "data":{"nested":true,"label":"} \\" { "}\n  }\n]\n'
    )
    assert cite(path, match={"id": "ADV-007"}).lines == (3, 6)
    assert cite(path, match={"nested": True}).lines == (5, 5)
    with pytest.raises(ValueError, match="no match"):
        cite(path, match={"nested": 1})
    path.write_text('[{"id":"x"},{"id":"x"}]')
    with pytest.raises(ValueError, match="ambiguous"):
        cite(path, match={"id": "x"})
    path.write_text('{"id":"x","id":"y"}')
    with pytest.raises(ValueError, match="duplicate"):
        cite(path, match={"id": "x"})


def test_match_line_budget(tmp_path: Path) -> None:
    path = tmp_path / "items.json"
    for size in (200, 201):
        path.write_text('{"id":"x",\n' + "\n" * (size - 2) + '"ok":true}')
        if size == 200:
            assert cite(path, match={"id": "x"}).lines == (1, size)
        else:
            with pytest.raises(ValueError, match="200 lines"):
                cite(path, match={"id": "x"})
