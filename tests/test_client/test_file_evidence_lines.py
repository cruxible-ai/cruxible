"""Line-range file citations: validated in the contract, resolved by content on the client."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from cruxible_client.authoring.sdk_types import SourceAnchorNotUnique, SourceSelectionError
from cruxible_client.authoring.selectors import FileSelector
from cruxible_client.contracts.write import (
    FILE_EVIDENCE_MAX_BYTES,
    FILE_EVIDENCE_MAX_LINES,
    FileEvidence,
)

SOURCE = (
    b"def handler(request):\n    check(request)\n    return None\n\n\n"
    b"def other():\n    return None\n"
)


def test_lines_validate_and_parse_from_the_cli_spelling() -> None:
    assert FileEvidence(file="app.py", lines=12).lines == (12, 12)
    assert FileEvidence(file="app.py", lines=(2, 5)).lines == (2, 5)
    assert FileEvidence.model_validate({"file": "app.py", "lines": [2, 5]}).lines == (2, 5)
    for bad in ((0, 2), (5, 4)):
        with pytest.raises(ValidationError, match="count from 1"):
            FileEvidence(file="app.py", lines=bad)
    with pytest.raises(ValidationError, match="not both"):
        FileEvidence(file="app.py#def handler", lines=(1, 1))
    with pytest.raises(ValidationError, match="PATH#ANCHOR, or PATH with lines"):
        FileEvidence(file="app.py")
    with pytest.raises(ValidationError, match="at most"):
        FileEvidence(file="app.py", lines=(1, FILE_EVIDENCE_MAX_LINES + 1))
    assert FileEvidence.parse("src/app.py:7").lines == (7, 7)
    parsed = FileEvidence.parse("src/app.py:2-5")
    assert (parsed.file, parsed.lines) == ("src/app.py", (2, 5))
    # A '#' always quotes: the anchor may itself hold ':12'.
    quoted = FileEvidence.parse("notes.md#Ratio 3:12")
    assert (quoted.anchor, quoted.lines) == ("Ratio 3:12", None)
    # Unset lines stay off the wire, so anchor citations serialize as before.
    assert "lines" not in FileEvidence(file="a.py#x").model_dump(mode="json")


def test_lines_select_their_bytes_once_and_refuse_with_a_repair() -> None:
    selector = FileSelector(Path("app.py"), "doc-app.py", SOURCE)
    selection = selector.lines(1, 2)
    observation = selection.observation()
    assert observation.selected_content == b"def handler(request):\n    check(request)"
    assert observation.selector.anchor == "def handler(request):\n    check(request)"
    assert (selection.start_byte, selection.end_byte) == (0, len(observation.selected_content))
    # A single indented line keeps its indentation.
    assert selector.lines(2, 2).observation().selected_content == b"    check(request)"
    # Leading blank lines and trailing whitespace are dropped, as a quoted anchor drops them.
    assert selector.lines(4, 6).observation().selected_content == b"def other():"
    with pytest.raises(SourceAnchorNotUnique, match=r"widen the range \(for example 2-4\)"):
        selector.lines(3, 3)  # "    return None" occurs twice
    with pytest.raises(SourceSelectionError, match="the file has 7 lines"):
        selector.lines(7, 8)
    with pytest.raises(SourceSelectionError, match="blank"):
        selector.lines(4, 5)
    huge = FileSelector(Path("big.txt"), "doc-big.txt", b"x" * (FILE_EVIDENCE_MAX_BYTES + 1))
    with pytest.raises(SourceSelectionError, match="governed Document"):
        huge.lines(1, 1)
    crlf = FileSelector(Path("w.txt"), "doc-w.txt", b"a\r\nb\r\nc\r\n")
    assert crlf.lines(2, 3).observation().selected_content == b"b\r\nc"
