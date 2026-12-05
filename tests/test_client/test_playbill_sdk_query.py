"""`Cruxible.query`, its QueryResult, and the World's typed where/select sugar."""

from __future__ import annotations

from datetime import UTC, datetime
from keyword import iskeyword
from pathlib import Path

import pytest

from cruxible_client import Cruxible
from cruxible_client import contracts as api
from cruxible_client.authoring.compact_query import (
    QueryResult,
    keyword_field,
    keyword_name,
    parse_where,
)
from cruxible_client.contracts.compact_query import QueryRequest
from tests.test_client.test_playbill_sdk_world import (
    _COORDINATE,
    SEVERITY,
    _workspace,
    _WorldClient,
)

WHEN = datetime(2026, 9, 7, 12, tzinfo=UTC)


class _QueryClient(_WorldClient):
    """A daemon answering query in two pages of one row each."""

    def __init__(self) -> None:
        super().__init__()
        self.requests: list[QueryRequest] = []

    def query(self, _instance_id: str, *, request: QueryRequest) -> api.QueryResultRecord:
        if "retired" in request.status:
            # The World's own Subject listing, served as the base fake serves it.
            return super().query(_instance_id, request=request)
        self.requests.append(request)
        second = request.cursor == "page-2"
        subject_id = "cve-2" if second else "cve-1"
        return api.QueryResultRecord(
            kind="sec.vulnerability",
            columns=(api.QueryColumn(name="severity", predicate=SEVERITY, type="enum"),),
            rows=(
                {
                    "subject": f"sec.vulnerability/{subject_id}",
                    "subject_id": subject_id,
                    "severity": "high",
                    "flags": ["stale"] if second else [],
                },
            ),
            truncated=not second,
            next_cursor=None if second else "page-2",
            receipt=api.QueryReceipt(
                mode="inline",
                spec_digest="sha256:" + "6" * 64,
                coordinate=_COORDINATE.model_dump(mode="json"),  # type: ignore[arg-type]
                evaluation_time=WHEN,
            ),
        )


@pytest.fixture
def connection(tmp_path: Path) -> tuple[Cruxible, _QueryClient]:
    _workspace(tmp_path)
    client = _QueryClient()
    playbill = Cruxible._from_client(  # type: ignore[arg-type]
        client,
        instance_id="inst_world",
        workspace=tmp_path,
        clock=lambda: WHEN,
    )
    return playbill, client


def test_query_returns_a_result_page_that_continues_and_prints(
    connection: tuple[Cruxible, _QueryClient],
) -> None:
    playbill, client = connection

    result = playbill.query(
        "sec.vulnerability",
        where=[{"field": "severity", "eq": "high"}],
        select=["severity"],
        follow=[("affects_package", "pkg")],
    )

    assert isinstance(result, QueryResult)
    assert result.rows[0]["subject_id"] == "cve-1"
    assert result.truncated is True
    request = client.requests[0]
    assert request.kind == "sec.vulnerability"
    assert request.where[0].field == "severity" and request.where[0].value == "high"
    assert request.follow[0].as_ == "pkg"
    assert request.at is None
    assert request.evaluation_time == WHEN

    following = result.next_page()
    assert following is not None
    assert [row["subject_id"] for row in following] == ["cve-2"]
    assert client.requests[1].cursor == "page-2"
    assert client.requests[1].at is not None
    assert following.next_page() is None
    table = following.table()
    assert "subject" in table.splitlines()[0] and "flags" in table.splitlines()[0]
    assert "sec.vulnerability/cve-2  high      stale" in table


def test_query_follows_backwards_from_a_tuple_a_mapping_or_the_model(
    connection: tuple[Cruxible, _QueryClient],
) -> None:
    playbill, client = connection

    playbill.query(
        "dev.roadmap_item",
        follow=[
            ("dev.batch.delivers", "batch", "reverse"),
            ("refines", "parent"),
            {"field": "governs", "as": "decision", "direction": "reverse"},
            api.QueryFollow(field="blocks", as_="blocker", direction="reverse"),
        ],
    )

    assert [(item.field, item.as_, item.direction) for item in client.requests[0].follow] == [
        ("dev.batch.delivers", "batch", "reverse"),
        ("refines", "parent", "forward"),
        ("governs", "decision", "reverse"),
        ("blocks", "blocker", "reverse"),
    ]
    with pytest.raises(ValueError, match="direction"):
        playbill.query("dev.roadmap_item", follow=[("x", "y", "sideways")])  # type: ignore[list-item]


@pytest.mark.parametrize(
    "field", ["self", "class", "status", "status__ne", "note_", "_", "__x", "a__b__in", "match"]
)
@pytest.mark.parametrize("operator", ["eq", "ne", "in", "exists", "contains"])
def test_where_keyword_escape_round_trips(field: str, operator: str) -> None:
    spelled = keyword_name(field)
    assert spelled is not None and spelled.isidentifier() and not iskeyword(spelled)
    key = spelled if operator == "eq" else f"{spelled}__{operator}"
    assert keyword_field(key) == (field, operator)


@pytest.mark.parametrize(
    "expression", ["1abc=3", "true=1", "1abc in a,b", "null in a,b", "true exists", "false !exists"]
)
def test_legacy_where_refusals_are_value_errors_about_the_original_input(expression):
    with pytest.raises(ValueError) as caught:
        parse_where(expression)
    assert type(caught.value) is ValueError
    assert repr(expression) in str(caught.value)
    assert "column" not in str(caught.value)
