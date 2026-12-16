"""String note targets resolve unambiguous staged keys just like typed Refs."""

from pathlib import Path
from typing import ClassVar

import pytest
from fastapi.testclient import TestClient

from cruxible_client import Subject
from tests.test_client.test_parity_papercuts_and_based_on import _make_sdk
from tests.test_server.conftest import playbill_http  # noqa: F401


class Ticket(Subject):
    kind: ClassVar[str] = "demo.ticket"
    title: str
    owner: str | None = None
    tags: list[str] = []


def test_note_raw_key_and_slug(playbill_http: tuple[TestClient, str, Path], tmp_path: Path) -> None:  # noqa: F811
    cx = _make_sdk(*playbill_http[:2], tmp_path / "workspace")
    (tmp_path / "workspace/notes.md").write_text("# Notes\n")
    with cx.tx(because="Define tickets") as tx:
        tx.schema(Ticket)
    with cx.tx(because="Link a staged ticket by either spelling") as tx:
        tx.put(Ticket(id="ADV-007", title="Ticket"))
        for heading, key in (("Raw", "ADV-007"), ("Slug", "adv-007")):
            tx.note("notes.md", heading=heading, text="Linked", about=[f"demo.ticket/{key}"])
    notes = cx.get("demo.ticket/adv-007", detail="notes").value.notes
    assert len(notes) == 2
    assert {note.section for note in notes} == {("Notes", "Raw"), ("Notes", "Slug")}


@pytest.mark.parametrize("keys", [("ADV-007", "adv-007"), ("adv-007", "ADV-007")])
def test_note_ambiguous_slug(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path, keys: tuple[str, str]
) -> None:  # noqa: F811
    cx = _make_sdk(*playbill_http[:2], tmp_path / "workspace")
    with pytest.raises(ValueError, match="ambiguous.*Ref returned"):
        with cx.tx(because="Ambiguous aliases cannot select the intended ticket") as tx:
            tx.schema(Ticket)
            for key in keys:
                tx.put(Ticket(id=key, title=key))
            tx.note("notes.md", heading="Which", text="Linked", about=["demo.ticket/adv-007"])
