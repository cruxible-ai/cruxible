"""Tests for floor ripgrep .ignore, retained-citation warning cap, and string byte bounds."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from cruxible_client.authoring.workspace import write_projection_index
from cruxible_client.contracts.claim_type_inputs import (
    ClaimTypeInputRecord,
    claim_type_input_defaults,
)
from cruxible_client.contracts.get_reads import GetCoordinate
from cruxible_client.contracts.shapes import (
    CLAIM_STRING_MAX_BYTES,
    StringType,
    claim_literal_problem,
)
from cruxible_client.contracts.text_display import write_outcome_lines
from cruxible_client.contracts.write import (
    MAX_RETAINED_CITATION_WARNINGS,
    CitationsRetainedWarning,
    WriteOutcome,
)


def _coord() -> GetCoordinate:
    return GetCoordinate(generation=1, git_oid="0" * 12)


def _retained_warning(index: int) -> CitationsRetainedWarning:
    hex_id = f"{index:012x}"
    return CitationsRetainedWarning(
        change=index,
        claim=f"CLM-{hex_id}",
        retained_citations=(hex_id,),
        message=f"CLM-{hex_id} kept 1 earlier citation ({hex_id})",
        repair=f"cruxible rebind CLM-{hex_id} {hex_id}",
    )


def test_write_outcome_lines_caps_retained_citation_warnings_at_five() -> None:
    outcome = WriteOutcome(
        status="accepted",
        coordinate=_coord(),
        warnings=tuple(_retained_warning(i) for i in range(8)),
    )
    lines = [text for text, err in write_outcome_lines(outcome) if err]
    assert len(lines) == MAX_RETAINED_CITATION_WARNINGS + 1
    assert lines[-1] == (
        "warning cruxible.write.citations_retained: ... and 3 more retained citations"
    )


def test_write_outcome_lines_combines_server_omitted_retained_citations() -> None:
    outcome = WriteOutcome(
        status="accepted",
        coordinate=_coord(),
        warnings=tuple(_retained_warning(i) for i in range(5)),
        retained_citations_omitted=4,
    )
    lines = [text for text, err in write_outcome_lines(outcome) if err]
    assert len(lines) == 6
    assert lines[-1] == (
        "warning cruxible.write.citations_retained: ... and 4 more retained citations"
    )


@pytest.mark.skipif(shutil.which("rg") is None, reason="ripgrep is not installed")
def test_floor_ignore_lets_ripgrep_search_while_git_ignores_floor(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    floor = tmp_path / ".cruxible" / "floor"
    current = floor / "current" / "decision"
    changes = floor / "changes"
    current.mkdir(parents=True)
    changes.mkdir(parents=True)
    (current / "d04.yaml").write_text("status: accepted_risk\n", encoding="utf-8")
    (current / "d04.body.txt").write_text("accepted_risk raw sidecar\n", encoding="utf-8")
    (current / "INDEX").write_text(
        "decision/d04\tDecision\tstatus=accepted_risk\n", encoding="utf-8"
    )
    (floor / "README.md").write_text("# Floor README\n", encoding="utf-8")
    (floor / "checksums.json").write_text('{"accepted_risk": true}\n', encoding="utf-8")
    (changes / "00000000000000000001.json").write_text(
        '{"rationale": "accepted_risk"}\n', encoding="utf-8"
    )
    (changes / "INDEX").write_text("1\t2026-01-01\towner\tdecision/d04\tinit\n", encoding="utf-8")

    write_projection_index(tmp_path)

    assert (floor / ".gitignore").read_text(encoding="utf-8") == "*\n"
    assert (floor / ".ignore").read_text(encoding="utf-8") == (
        "*\n!*/\n!*.yaml\n!INDEX\n!README.md\n"
    )

    listed = subprocess.run(
        ["rg", "--files", ".cruxible/floor"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert listed.returncode == 0, listed.stderr
    found = set(listed.stdout.splitlines())
    assert ".cruxible/floor/current/decision/d04.yaml" in found
    assert ".cruxible/floor/current/decision/INDEX" in found
    assert ".cruxible/floor/changes/INDEX" in found
    assert ".cruxible/floor/README.md" in found
    assert ".cruxible/floor/current/decision/d04.body.txt" not in found
    assert ".cruxible/floor/checksums.json" not in found
    assert ".cruxible/floor/changes/00000000000000000001.json" not in found

    matched = subprocess.run(
        ["rg", "accepted_risk", ".cruxible/floor"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert matched.returncode == 0, matched.stderr
    assert "d04.yaml" in matched.stdout
    assert "d04.body.txt" not in matched.stdout
    assert "checksums.json" not in matched.stdout
    assert "00000000000000000001.json" not in matched.stdout

    git_status = subprocess.run(
        ["git", "status", "--short"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    assert git_status.stdout == ""


def test_default_claim_type_string_omits_256_cap_and_enforces_physical_bound() -> None:
    expanded = claim_type_input_defaults(
        ClaimTypeInputRecord(
            predicate="sec.item.summary",
            cardinality="one",
            description="Short or medium text.",
        ),
        None,
    )
    assert expanded.value == StringType()
    assert claim_literal_problem("a" * 1024, StringType()) is None
    assert claim_literal_problem("a" * (CLAIM_STRING_MAX_BYTES + 1), StringType()) is not None
