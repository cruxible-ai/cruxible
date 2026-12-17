"""Evidence overrides on a typed record apply to each emitted Claim."""

from pathlib import Path
from typing import Annotated, ClassVar

import pytest
from fastapi.testclient import TestClient

from cruxible_client import Field, Subject, cite
from tests.test_client.test_parity_papercuts_and_based_on import _make_sdk
from tests.test_server.conftest import playbill_http  # noqa: F401


class Report(Subject):
    kind: ClassVar[str] = "mixed.report"
    title: str
    body: Annotated[str, Field(predicate="mixed.report.text")]
    note: str | None = None
    tags: list[str] = []


class Keyed(Subject):
    slug: Annotated[str, Field(key=True)]


def test_refusal_leaves_staged_changes_intact(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
) -> None:
    client, instance, _ = playbill_http
    cx = _make_sdk(client, instance, tmp_path / "ws")
    with cx.tx(because="Keep only valid records") as tx:
        tx.schema(Report)
        tx.put(Report(id="first", title="First", body="one"))
        before = (tx._changes.copy(), tx._docs.copy(), tx._label_counter, tx._pending_refs.copy())
        record = Report(id="next", title="Next", body="two")
        with pytest.raises(TypeError, match="mapping"):
            tx.put(record, cite_by_field=["title"])  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="Report.*text.*available fields: title, body"):
            tx.put(record, cite_by_field={"mixed.report.text": None})
        for name in ("note", "tags"):
            with pytest.raises(ValueError, match=f"Report.{name}"):
                tx.put(record, cite_by_field={name: None})
        with pytest.raises(ValueError, match="Keyed.slug"):
            tx.put(Keyed(slug="key"), cite_by_field={"slug": None})
        with pytest.raises(TypeError, match="unsupported cite"):
            tx.put(record, cite_by_field={"title": None, "body": object()})
        assert (tx._changes, tx._docs, tx._label_counter, tx._pending_refs) == before
        tx.put(record, cite=object(), cite_by_field={"title": None, "body": None})
    assert cx.get(Report, "next").body == "two"


def test_mixed_citations_round_trip(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
) -> None:
    client, instance, _ = playbill_http
    workspace = tmp_path / "ws"
    cx = _make_sdk(client, instance, workspace)
    source = workspace / "facts.txt"
    source.write_text("First\nSecond\nThird\n")
    first, second, third = [cite(source, lines=n, snapshot=True) for n in (1, 2, 3)]
    with cx.tx(because="Define report") as tx:
        tx.schema(Report)
    with cx.tx(because="Record sources for each value") as tx:
        tx.put(
            Report(id="a", title="Title", body="Text", note="Uncited", tags=["x", "y"]),
            cite=first,
            cite_by_field={"body": second, "note": None, "tags": [second, third]},
        )
    report = cx.get(Report, "a")
    for name, line in (("title", 1), ("body", 2)):
        (claim,) = report.claims(name)
        assert len(claim.captures) == 1
        assert cx.verify_evidence(claim.claim, path=source, lines=line).status == "verified"
    assert all(c.citation_role == "copy" for c in report.claims("note")[0].captures)
    tags = report.claims("tags")
    assert len(tags) == 2
    for tag in tags:
        assert len(tag.captures) == 2
        assert {
            line
            for capture in tag.captures
            for line in (2, 3)
            if cx.verify_evidence(capture, path=source, lines=line).status == "verified"
        } == {2, 3}
