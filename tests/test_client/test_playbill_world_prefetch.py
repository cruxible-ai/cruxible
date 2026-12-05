"""Batched claim reads preserve contenders and bare JSON-suffixed subject ids."""

from datetime import UTC, datetime
from typing import Any

import pytest

from cruxible_client import Cruxible
from cruxible_client.contracts.claim_reads import ClaimReadBatchRequest, ClaimReadBatchResult
from tests.test_client.test_playbill_sdk_world import (
    _COORDINATE,
    _workspace,
    _WorldClient,
)


@pytest.fixture
def connection(tmp_path: Any) -> tuple[Cruxible, _WorldClient]:
    _workspace(tmp_path)
    client = _WorldClient()
    pb = Cruxible._from_client(  # noqa: SLF001
        client,  # type: ignore[arg-type]
        instance_id="inst_world",
        workspace=tmp_path,
        clock=lambda: datetime(2026, 9, 7, 12, tzinfo=UTC),
    )
    return pb, client


def test_read_claim_batch_pages_and_preserves_contenders(
    connection: tuple[Cruxible, _WorldClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    pb, client = connection
    calls: list[ClaimReadBatchRequest] = []

    def batch(_instance_id: str, *, request: ClaimReadBatchRequest) -> ClaimReadBatchResult:
        calls.append(request)
        view = client._claim_view(  # noqa: SLF001
            _instance_id, "Claim:CLM-" + ("8" if request.cursor else "9") * 32
        )
        client.claim_reads.pop()
        return ClaimReadBatchResult(
            coordinate=_COORDINATE,
            claims=(view,),
            truncated=request.cursor is None,
            cursor="page-two" if request.cursor is None else None,
        )

    monkeypatch.setattr(client, "read_claim_batch", batch, raising=False)
    first = pb._client.read_claim_batch(  # noqa: SLF001
        pb._instance_id,  # noqa: SLF001
        request=ClaimReadBatchRequest(
            subject_paths=("subjects/sec.vulnerability/cve-2026-69247.json",),
            at=_COORDINATE,
            evaluation_time="2026-09-07T12:00:00Z",
            limit=1,
        ),
    )
    second = pb._client.read_claim_batch(  # noqa: SLF001
        pb._instance_id,  # noqa: SLF001
        request=ClaimReadBatchRequest(
            subject_paths=("subjects/sec.vulnerability/cve-2026-69247.json",),
            at=_COORDINATE,
            evaluation_time="2026-09-07T12:00:00Z",
            limit=1,
            cursor=first.cursor,
        ),
    )
    assert len((*first.claims, *second.claims)) == 2
    assert len(calls) == 2
    assert calls[0].at == calls[1].at == _COORDINATE
    assert client.claim_reads == []


def test_read_claim_batch_preserves_json_suffix_in_subject_path(
    connection: tuple[Cruxible, _WorldClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    pb, client = connection
    captured: list[ClaimReadBatchRequest] = []

    def empty(_instance_id: str, *, request: ClaimReadBatchRequest) -> ClaimReadBatchResult:
        captured.append(request)
        return ClaimReadBatchResult(coordinate=_COORDINATE, claims=())

    monkeypatch.setattr(client, "read_claim_batch", empty, raising=False)
    pb._client.read_claim_batch(  # noqa: SLF001
        pb._instance_id,  # noqa: SLF001
        request=ClaimReadBatchRequest(
            subject_paths=("subjects/sec.package/report.json.json",),
            at=_COORDINATE,
            evaluation_time="2026-09-07T12:00:00Z",
        ),
    )
    assert captured[0].subject_paths == ("subjects/sec.package/report.json.json",)
