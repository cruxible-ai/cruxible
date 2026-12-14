"""Tests for FileEvidence typed selector factories, static checks, and multi-citation contracts."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from cruxible_client.contracts.write import (
    FILE_EVIDENCE_MAX_LINES,
    MAX_WRITE_EVIDENCE_ITEMS,
    AddChange,
    CaptureEvidence,
    CreateChange,
    FileEvidence,
    SectionEvidence,
    SelfEvidence,
    SetChange,
    SetRequest,
    SnapshotEvidence,
)


def test_file_evidence_factories_and_snapshot_guidance() -> None:
    """from_lines and from_anchor avoid lines collision and guide to SnapshotEvidence."""

    ranged = FileEvidence.from_lines("src/app.py", 10, 20)
    assert (ranged.path, ranged.lines, ranged.anchor) == ("src/app.py", (10, 20), "")
    assert ranged.model_dump(mode="json") == {
        "kind": "file",
        "file": "src/app.py",
        "lines": [10, 20],
        "observation": None,
    }

    single = FileEvidence.from_lines("src/app.py", 7)
    assert (single.path, single.lines) == ("src/app.py", (7, 7))

    anchored = FileEvidence.from_anchor("src/app.py", "def handler(req):")
    assert (anchored.path, anchored.anchor, anchored.lines) == (
        "src/app.py",
        "def handler(req):",
        None,
    )
    assert anchored.file == "src/app.py#def handler(req):"
    assert "lines" not in anchored.model_dump(mode="json")

    explicit_anchor = FileEvidence(file="src/app.py", anchor="def handler(req):")
    assert explicit_anchor == anchored

    # Factories reject conflicting or empty inputs and guide toward SnapshotEvidence.
    with pytest.raises(ValueError, match="without '#'"):
        FileEvidence.from_lines("src/app.py#x", 1, 2)
    with pytest.raises(ValueError, match="without '#'"):
        FileEvidence.from_anchor("src/app.py#x", "y")
    with pytest.raises(ValueError, match="SnapshotEvidence"):
        FileEvidence.from_anchor("src/app.py", "")
    with pytest.raises(ValidationError, match="SnapshotEvidence"):
        FileEvidence.model_validate({"file": "src/app.py"})
    with pytest.raises(ValidationError, match="SnapshotEvidence"):
        FileEvidence(file="src/app.py", anchor="")
    with pytest.raises(ValidationError, match="not both"):
        FileEvidence(file="src/app.py#a", anchor="b")
    with pytest.raises(ValidationError, match="SnapshotEvidence"):
        FileEvidence.from_lines("src/app.py", 1, FILE_EVIDENCE_MAX_LINES + 1)


def test_static_typecheckers_reject_bare_file_evidence_and_accept_factories(
    tmp_path: Path,
) -> None:
    """Both mypy and pyright reject bare FileEvidence(file='path') and accept selector forms."""

    project = tmp_path / "file-evidence-types"
    project.mkdir()

    ok_py = project / "ok.py"
    ok_py.write_text(
        "from __future__ import annotations\n"
        "from cruxible_client import SnapshotEvidence\n"
        "from cruxible_client.advanced import FileEvidence\n"
        "\n"
        "a: FileEvidence = FileEvidence.from_lines('docs/a.md', 1, 5)\n"
        "b: FileEvidence = FileEvidence.from_lines('docs/a.md', 3)\n"
        "c: FileEvidence = FileEvidence.from_anchor('docs/a.md', 'exact quote')\n"
        "d: FileEvidence = FileEvidence(file='docs/a.md', lines=(1, 5))\n"
        "e: FileEvidence = FileEvidence(file='docs/a.md', lines=3)\n"
        "f: FileEvidence = FileEvidence(file='docs/a.md', anchor='exact quote')\n"
        "g: SnapshotEvidence = SnapshotEvidence(snapshot='docs/a.md', whole=True)\n"
        "_ = (a, b, c, d, e, f, g)\n",
        encoding="utf-8",
    )

    bad_py = project / "bad.py"
    bad_py.write_text(
        "from __future__ import annotations\n"
        "from cruxible_client.advanced import FileEvidence\n"
        "\n"
        "bare = FileEvidence(file='docs/a.md')\n"
        "_ = bare\n",
        encoding="utf-8",
    )

    # 1. Verify mypy accepts ok.py and rejects bare FileEvidence(file='docs/a.md').
    mypy_ok = subprocess.run(
        [sys.executable, "-m", "mypy", "--no-error-summary", str(ok_py)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert mypy_ok.returncode == 0, mypy_ok.stdout + mypy_ok.stderr

    mypy_bad = subprocess.run(
        [sys.executable, "-m", "mypy", "--no-error-summary", str(bad_py)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert mypy_bad.returncode != 0, "expected mypy to reject bare FileEvidence(file='docs/a.md')"
    assert "call-overload" in mypy_bad.stdout or "No overload variant" in mypy_bad.stdout, (
        mypy_bad.stdout
    )

    # 2. Verify pyright (used by `cruxible python --check`) accepts ok.py and rejects bad.py.
    pyright = shutil.which("pyright")
    if pyright is None:
        pytest.skip("pyright not installed")

    (project / "pyrightconfig.json").write_text(
        json.dumps(
            {
                "include": ["ok.py", "bad.py"],
                "pythonPath": sys.executable,
                "typeCheckingMode": "basic",
            }
        ),
        encoding="utf-8",
    )
    proc = subprocess.run(
        [pyright, "-p", str(project), "--outputjson"],
        capture_output=True,
        text=True,
        check=False,
    )
    payload: dict[str, Any] = json.loads(proc.stdout)
    diags = payload.get("generalDiagnostics", [])
    ok_errors = [
        d
        for d in diags
        if d.get("severity") == "error" and str(d.get("file", "")).endswith("ok.py")
    ]
    bad_errors = [
        d
        for d in diags
        if d.get("severity") == "error" and str(d.get("file", "")).endswith("bad.py")
    ]
    assert ok_errors == [], ok_errors
    assert bad_errors, (
        f"expected pyright to reject bare FileEvidence(file='docs/a.md'): {proc.stdout}"
    )


def test_multi_citation_write_contracts_validate_and_normalize() -> None:
    """Write changes accept sequences of independent citations and refuse invalid mixes."""

    ev1 = FileEvidence.from_anchor("docs/a.md", "quote one")
    ev2 = FileEvidence.from_lines("docs/b.md", 1, 3)
    snap = SnapshotEvidence(snapshot="ext.txt", whole=True)
    cap = CaptureEvidence(capture="CAP-" + "a" * 12)

    # 1-element list normalizes to single Evidence (preserving wire compatibility).
    one = SetChange(subject="dev.item/a", field="status", value="ready", evidence=[ev1])
    assert one.evidence == ev1

    # Multi-item sequences preserve order as a tuple across write changes and SetRequest.
    multi_set = SetChange(
        subject="dev.item/a", field="status", value="ready", evidence=[ev1, ev2, snap, cap]
    )
    assert multi_set.evidence == (ev1, ev2, snap, cap)

    multi_add = AddChange(subject="dev.item/a", field="tags", value="t1", evidence=(ev1, ev2))
    assert multi_add.evidence == (ev1, ev2)

    multi_create = CreateChange(
        label="n1", subject_kind="dev.item", key="slug-1", evidence=[ev1, ev2]
    )
    assert multi_create.evidence == (ev1, ev2)

    multi_req = SetRequest(
        subject="dev.item/a",
        field="status",
        value="ready",
        because="Backed by two citations.",
        evidence=[ev1, ev2],
    )
    assert multi_req.evidence == (ev1, ev2)
    assert multi_req.change().evidence == (ev1, ev2)

    # Refusals: empty list, unordered set, SelfEvidence inside sequence, >1 own_words, >max items.
    with pytest.raises(ValidationError, match="must not be empty"):
        SetChange(subject="dev.item/a", field="status", value="ready", evidence=[])
    with pytest.raises(ValidationError, match="not a set"):
        SetChange(subject="dev.item/a", field="status", value="ready", evidence={ev1, ev2})  # type: ignore[arg-type]
    with pytest.raises(ValidationError, match="not SelfEvidence"):
        SetChange(
            subject="dev.item/a",
            field="status",
            value="ready",
            evidence=[SelfEvidence(self="my words"), ev1],
        )
    sec1 = SectionEvidence(file="notes.md", section=("One",), own_words=True)
    sec2 = SectionEvidence(file="notes.md", section=("Two",), own_words=True)
    with pytest.raises(ValidationError, match="at most one own-words"):
        SetChange(subject="dev.item/a", field="status", value="ready", evidence=[sec1, sec2])
    with pytest.raises(ValidationError, match=f"at most {MAX_WRITE_EVIDENCE_ITEMS}"):
        SetChange(
            subject="dev.item/a",
            field="status",
            value="ready",
            evidence=[ev1] * (MAX_WRITE_EVIDENCE_ITEMS + 1),
        )
