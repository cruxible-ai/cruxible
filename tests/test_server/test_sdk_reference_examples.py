"""The SDK reference's worked examples run against a scratch instance."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from cruxible_client.authoring.sdk import Cruxible
from cruxible_client.transport.http import CruxibleClient

ADVANCED_SDK = Path(__file__).resolve().parents[2] / "docs" / "advanced-sdk.md"


def _example(heading: str) -> str:
    """The first python block under one advanced SDK reference heading."""

    text = ADVANCED_SDK.read_text(encoding="utf-8")
    start = text.index(f"\n{heading}\n")
    found = re.search(r"^```python\n(?P<body>.*?)^```$", text[start:], re.MULTILINE | re.DOTALL)
    assert found is not None, heading
    return found["body"]


def _connect(client: TestClient, instance_id: str, workspace: Path) -> Cruxible:
    transport = CruxibleClient(base_url="http://testserver")
    transport._client._client = client  # type: ignore[attr-defined]  # noqa: SLF001
    return Cruxible._from_client(  # noqa: SLF001
        transport, instance_id=instance_id, workspace=workspace, clock=lambda: datetime.now(UTC)
    )


def test_the_vocabulary_example_defines_a_keyed_kind_and_admits_own_words(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    client, instance_id, _key = playbill_http
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    namespace: dict[str, Any] = {"cx": _connect(client, instance_id, workspace)}

    exec(compile(_example("### Defining a vocabulary"), "README.md", "exec"), namespace)  # noqa: S102

    assert namespace["tx"].receipt is not None
    assert namespace["tx"].receipt.status == "accepted", namespace["tx"].receipt
    outcome = namespace["outcome"]
    assert outcome.status == "accepted", outcome
    assert {change.verdict for change in outcome.changes} == {"supported"}, outcome


def test_blank_workspace_notes_and_section_example_and_typo_guard(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    """F3.3: blank-workspace w.note/w.section scaffolds under=, populated docs still catch typos."""

    import pytest

    from cruxible_client.contracts.errors import WriteRefusalError

    client, instance_id, _key = playbill_http
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cx = _connect(client, instance_id, workspace)
    namespace: dict[str, Any] = {"cx": cx}

    # Define shop.part vocabulary first, then execute the blank-workspace README example.
    exec(compile(_example("### Defining a vocabulary"), "README.md", "exec"), namespace)  # noqa: S102
    cx.refresh()
    assert not (workspace / "notes.md").exists()

    exec(  # noqa: S102
        compile(
            _example("### Notes and section evidence in a blank workspace"), "README.md", "exec"
        ),
        namespace,
    )

    written = namespace["written"]
    assert written.status == "accepted", written
    assert len(written.docs) == 2
    assert all(doc.written for doc in written.docs), written.docs
    assert [doc.section for doc in written.docs] == [
        ("Notes", "Stock check"),
        ("Notes", "Handling note"),
    ]
    assert {change.verdict for change in written.changes if change.op in {"set", "add"}} == {
        "supported"
    }
    assert (workspace / "notes.md").read_text(encoding="utf-8") == (
        "# Notes\n\n"
        "## Stock check\n\nConfirmed bp-3300 on the shelf.\n\n"
        "## Handling note\n\nKeep bp-3300 in dry storage.\n\n"
    )
    part = namespace["part"]
    cx.refresh()
    backlinks = cx.backlinks(str(part))
    assert any(link.relation == "about" for link in backlinks.links), backlinks

    # Empty existing file also initializes nested parent headings cleanly.
    (workspace / "empty.md").write_text("", encoding="utf-8")
    nested = cx.note(
        "empty.md",
        heading="Follow-up",
        under=("Notes", "2026"),
        text="Initialized from an empty file.",
        about=[str(part)],
        because="Record nested note on empty file.",
    )
    assert nested.status == "accepted" and nested.docs[0].written
    assert nested.docs[0].section == ("Notes", "2026", "Follow-up")
    assert (workspace / "empty.md").read_text(encoding="utf-8") == (
        "# Notes\n\n## 2026\n\n### Follow-up\n\nInitialized from an empty file.\n\n"
    )

    # Regression guard: populated documents still refuse misspelled headings with real headings.
    cx.refresh()
    with pytest.raises(WriteRefusalError) as note_typo:
        cx.note(
            "notes.md",
            heading="Typo note",
            under="Notess",
            text="Must not create a duplicate root heading.",
            about=[str(part)],
            because="Verify typo detection on populated notes.md.",
        )
    assert note_typo.value.error_code == "cruxible.doc.section_not_found"
    assert note_typo.value.repair_line is not None
    assert "Notes" in note_typo.value.repair_line

    with pytest.raises(WriteRefusalError) as section_typo:
        cx.set(
            "shop.part/bp-3300",
            "status",
            "discontinued",
            because="Verify section typo detection on populated notes.md.",
            evidence=cx.section("notes.md", heading="Typo basis", under="Notess", body="Bad."),
        )
    assert section_typo.value.error_code == "cruxible.doc.section_not_found"
    assert section_typo.value.repair_line is not None
    assert "Notes" in section_typo.value.repair_line
    assert "Notess" not in (workspace / "notes.md").read_text(encoding="utf-8")
