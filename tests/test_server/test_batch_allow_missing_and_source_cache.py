"""Tests for GetBatchRequest.allow_missing, batched tx.schema lookups, and source cache."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar

from fastapi.testclient import TestClient

from cruxible_client import Cruxible, Subject, cite
from cruxible_client.authoring.doc_writes import write_workspace
from cruxible_client.contracts.artifacts import ArtifactIdentity
from cruxible_client.contracts.get_reads import GetBatchRequest, GetCoordinate
from cruxible_client.contracts.sources import (
    SourceListItem,
    SourceListResponse,
    SourceRegistration,
    WorkspaceSourceSpec,
)
from cruxible_client.contracts.write import (
    ChangeOutcome,
    FileEvidence,
    SetChange,
    WriteOutcome,
    WriteRequest,
)
from cruxible_client.transport.http import CruxibleClient


def _make_sdk(client: TestClient, instance_id: str, workspace: Path) -> Cruxible:
    transport = CruxibleClient(base_url="http://testserver")
    transport._client._client = client  # type: ignore[attr-defined]  # noqa: SLF001
    workspace.mkdir(parents=True, exist_ok=True)
    return Cruxible._from_client(  # noqa: SLF001
        transport,
        instance_id=instance_id,
        workspace=workspace,
        clock=lambda: datetime(2026, 10, 1, 12, tzinfo=UTC),
    )


def test_get_batch_allow_missing_returns_200_with_missing_and_default_returns_404(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    client, instance_id, _key = playbill_http
    cx = _make_sdk(client, instance_id, tmp_path / "ws")

    class ExistingItem(Subject):
        kind: ClassVar[str] = "batch.existing"
        label: str

    with cx.tx(because="Seed one kind for get-batch allow_missing test") as tx:
        tx.schema(ExistingItem)

    # 1. Default allow_missing=False still fails with HTTP 404 when a ref is missing.
    resp_404 = client.post(
        f"/api/v1/{instance_id}/get-batch",
        json=GetBatchRequest(
            refs=("SubjectKind:batch.existing", "SubjectKind:batch.absent"),
            detail="proof",
            subject_suggestions=False,
        ).model_dump(mode="json", exclude_none=True),
    )
    assert resp_404.status_code == 404

    # 2. allow_missing=True with mixed found + missing refs returns HTTP 200.
    resp_mixed = client.post(
        f"/api/v1/{instance_id}/get-batch",
        json=GetBatchRequest(
            refs=(
                "SubjectKind:batch.existing",
                "SubjectKind:batch.absent_one",
                "ClaimType:batch.existing.label",
                "ClaimType:batch.absent.field",
            ),
            detail="proof",
            subject_suggestions=False,
            allow_missing=True,
        ).model_dump(mode="json", exclude_none=True),
    )
    assert resp_mixed.status_code == 200
    payload_mixed = resp_mixed.json()
    assert len(payload_mixed["results"]) == 2
    assert payload_mixed["missing"] == [
        "SubjectKind:batch.absent_one",
        "ClaimType:batch.absent.field",
    ]
    assert payload_mixed["coordinate"]["git_oid"]

    # 3. allow_missing=True with ALL refs missing still returns HTTP 200 with valid coordinate.
    resp_all_missing = client.post(
        f"/api/v1/{instance_id}/get-batch",
        json=GetBatchRequest(
            refs=("SubjectKind:batch.none_a", "ClaimType:batch.none_a.x"),
            detail="proof",
            subject_suggestions=False,
            allow_missing=True,
        ).model_dump(mode="json", exclude_none=True),
    )
    assert resp_all_missing.status_code == 200
    payload_all = resp_all_missing.json()
    assert payload_all["results"] == []
    assert payload_all["missing"] == ["SubjectKind:batch.none_a", "ClaimType:batch.none_a.x"]
    assert payload_all["coordinate"]["git_oid"]


def test_tx_schema_with_ten_new_kinds_uses_batched_get_batch_with_zero_404s(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    client, instance_id, _key = playbill_http
    cx = _make_sdk(client, instance_id, tmp_path / "ws")

    models: list[type[Subject]] = []
    for idx in range(10):
        model = type(
            f"BatchKind{idx}",
            (Subject,),
            {
                "__annotations__": {
                    "kind": ClassVar[str],
                    "title": str,
                    "score": int,
                },
                "kind": f"batch10.kind_{idx}",
            },
        )
        models.append(model)

    batch_calls: list[tuple[int, int]] = []
    orig_post = client.post

    def tracking_post(url: str, *args: Any, **kwargs: Any) -> Any:
        resp = orig_post(url, *args, **kwargs)
        if url.endswith("/get-batch"):
            req_json = kwargs.get("json") or {}
            batch_calls.append((len(req_json.get("refs", ())), resp.status_code))
        return resp

    client.post = tracking_post  # type: ignore[method-assign]
    try:
        with cx.tx(because="Declare 10 kinds in one tx") as tx:
            tx.schema(*models)
    finally:
        client.post = orig_post  # type: ignore[method-assign]

    # 10 new kinds + 30 new predicates -> exactly 2 get-batch calls, zero 404s.
    assert len(batch_calls) == 2
    assert all(status == 200 for _, status in batch_calls)
    assert batch_calls[0][0] == 10
    assert batch_calls[1][0] == 30


def test_doc_writes_caches_repeated_source_lookups_within_one_write(tmp_path: Path) -> None:
    feed = tmp_path / "docs" / "spec.md"
    feed.parent.mkdir(parents=True, exist_ok=True)
    feed.write_text("# Spec\n\nRule alpha.\nRule beta.\n", encoding="utf-8")

    reg = SourceRegistration(
        identity=ArtifactIdentity(kind="Source", name="spec-doc"),
        spec=WorkspaceSourceSpec(root="default", path="docs/spec.md"),
        observation="live",
        media_type="text/markdown",
    )
    calls: list[dict[str, Any]] = []

    class _CountingSourceClient:
        def list_sources(self, _instance_id: str, **kwargs: Any) -> SourceListResponse:
            calls.append(dict(kwargs))
            sid = kwargs.get("source_id")
            path = kwargs.get("path")
            matched = []
            if sid == "spec-doc" or path == "docs/spec.md" or (sid is None and path is None):
                matched.append(SourceListItem(source=reg, artifact_digest="sha256:" + "0" * 64))
            return SourceListResponse(git_oid="a" * 40, items=tuple(matched), next_cursor=None)

    request = WriteRequest(
        because="Cite same registered file repeatedly via path and source_id",
        changes=(
            SetChange(
                subject="item/i1",
                field="item.a",
                value="v1",
                evidence=FileEvidence.from_anchor("docs/spec.md", "Rule alpha."),
            ),
            SetChange(
                subject="item/i2",
                field="item.b",
                value="v2",
                evidence=FileEvidence.from_anchor("docs/spec.md", "Rule beta."),
            ),
            SetChange(
                subject="item/i3",
                field="item.c",
                value="v3",
                evidence=FileEvidence.from_anchor("spec-doc", "Rule alpha."),
            ),
            SetChange(
                subject="item/i4",
                field="item.d",
                value="v4",
                evidence=FileEvidence(file="docs/spec.md", whole=True),
            ),
        ),
    )

    def submit(_observed: WriteRequest) -> WriteOutcome:
        return WriteOutcome(
            status="accepted",
            coordinate=GetCoordinate(git_oid="a" * 12, generation=1),
            changes=(
                ChangeOutcome(
                    op="set",
                    subject="item/i1",
                    field="item.a",
                    file="spec-doc",
                ),
            ),
        )

    outcome = write_workspace(
        request,
        workspace=tmp_path,
        submit=submit,
        client=_CountingSourceClient(),
        instance_id="inst_cache",
    )
    assert outcome.status == "accepted"
    assert outcome._file_paths["spec-doc"] == "docs/spec.md"  # noqa: SLF001
    # Exactly ONE GET /sources call total for all 4 citations (by path + source_id) and
    # zero extra GET /sources calls in _with_file_paths!
    assert len(calls) == 1
    assert calls[0].get("path") == "docs/spec.md"


def test_tx_repeated_workspace_cite_caches_source_lookups_end_to_end(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path
) -> None:
    client, instance_id, _key = playbill_http
    workspace = tmp_path / "ws"
    cx = _make_sdk(client, instance_id, workspace)

    feed = workspace / "compliance_feeds" / "tick_10.json"
    feed.parent.mkdir(parents=True, exist_ok=True)
    feed.write_text('{"tick": 10, "status": "ok"}\n', encoding="utf-8")

    class TickItem(Subject):
        kind: ClassVar[str] = "cache.tick_item"
        status: str

    with cx.tx(because="Register schema and source") as tx:
        tx.schema(TickItem)
        tx.put(TickItem(id="t0", status="ok"), cite=cite("compliance_feeds/tick_10.json"))

    source_gets: list[str] = []
    orig_get = client.get

    def tracking_get(url: str, *args: Any, **kwargs: Any) -> Any:
        if "/sources" in url:
            source_gets.append(url)
        return orig_get(url, *args, **kwargs)

    client.get = tracking_get  # type: ignore[method-assign]
    try:
        with cx.tx(because="Cite same registered workspace file 5 times in one tx") as tx:
            for idx in range(1, 6):
                tx.put(
                    TickItem(id=f"t{idx}", status="ok"),
                    cite=cite("compliance_feeds/tick_10.json"),
                )
    finally:
        client.get = orig_get  # type: ignore[method-assign]

    assert len(source_gets) == 1
