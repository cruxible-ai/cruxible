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

    # Bare workspace file with no selector defaults to whole snapshot
    inside = ws / "report.pdf"
    inside.write_bytes(b"%PDF-1.7\n")
    ev_whole = cite("report.pdf").resolve(workspace=ws)
    assert isinstance(ev_whole, SnapshotEvidence)
    assert ev_whole.whole is True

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
    with pytest.raises(ValueError, match="end must be >= start"):
        cite("a.md:5-2")
