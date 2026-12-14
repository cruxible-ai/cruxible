"""Tests for W3A-1 list cardinality preservation across typed, untyped, and pipeline reads."""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal

import pytest
from fastapi.testclient import TestClient

from cruxible_client import ContendedClaimError, Cruxible, CruxibleClient, Field, Ref, Subject
from cruxible_client.contracts.get_reads import GetSubjectCard
from tests.test_server.conftest import playbill_http  # noqa: F401


class Maintainer(Subject):
    kind: ClassVar[str] = "w3a_card.maintainer"
    handle: Annotated[str, Field(key=True)]


class Advisory(Subject):
    kind: ClassVar[str] = "w3a_card.advisory"
    status: Literal["affected", "clear"] | None = None
    # Multi-valued Claim collections (cardinality="many"):
    tags: list[str] = []
    reviewers: list[Ref[Maintainer]] = []
    # Single list-valued Claim fields (cardinality="one", ListType):
    aliases: Annotated[list[str] | None, Field(list_value=True)] = None
    milestones: Annotated[list[date] | None, Field(list_value=True)] = None
    pinned_reviewers: Annotated[list[Ref[Maintainer]] | None, Field(list_value=True)] = None


class DigestReport(Subject):
    kind: ClassVar[str] = "w3a_card.report"
    summary: str = ""


def _make_sdk(client: TestClient, instance_id: str, workspace: Path) -> Cruxible:
    workspace.mkdir(parents=True, exist_ok=True)
    transport = CruxibleClient(base_url="http://testserver")
    transport._client._client = client  # type: ignore[attr-defined]  # noqa: SLF001
    return Cruxible._from_client(  # noqa: SLF001
        transport,
        instance_id=instance_id,
        workspace=workspace,
        clock=lambda: datetime(2026, 12, 14, 12, tzinfo=UTC),
    )


def test_list_cardinality_0_1_many_across_typed_untyped_and_pipeline_reads(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
) -> None:
    """0 / 1 / many collections preserve list shape across typed, untyped, and pipeline reads,
    while single list-valued Claim fields stay strictly distinct from cardinality='many' fields."""
    client, instance_id, _key = playbill_http
    workspace = tmp_path / "ws"
    cx = _make_sdk(client, instance_id, workspace)

    with cx.tx(because="Seed list cardinality vocabulary") as tx:
        tx.schema(Maintainer, Advisory, DigestReport)
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    with cx.tx(because="Seed maintainers") as tx:
        alice = tx.put(Maintainer(handle="alice"))
        bob = tx.put(Maintainer(handle="bob"))
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    with cx.tx(
        because="Seed empty, singleton, and multi-element collections and list_values"
    ) as tx:
        # 0 members in multi-valued collections; None (absent) for list_value fields
        tx.put(Advisory(id="adv-0", status="clear", tags=[], reviewers=[]))
        # 1 member in multi-valued collections; singleton / empty list_value fields
        tx.put(
            Advisory(
                id="adv-1",
                status="affected",
                tags=["auth"],
                reviewers=[alice],
                aliases=["only-alias"],
                milestones=[date(2026, 12, 1)],
                pinned_reviewers=[alice],
            )
        )
        # 2 members in multi-valued collections; empty & multi-element list_value fields
        tx.put(
            Advisory(
                id="adv-2",
                status="affected",
                tags=["auth", "crypto"],
                reviewers=[alice, bob],
                aliases=[],
                milestones=[date(2026, 12, 1), date(2026, 12, 15)],
                pinned_reviewers=[alice, bob],
            )
        )
    assert tx.receipt is not None and tx.receipt.status == "accepted"
    coord_seeded = tx.receipt.accepted_coordinate
    assert coord_seeded is not None

    # 1. Typed single reads: cx.get(Advisory, id)
    g0 = cx.get(Advisory, "adv-0")
    g1 = cx.get(Advisory, "adv-1")
    g2 = cx.get(Advisory, "adv-2")

    assert g0.tags == []
    assert g0.reviewers == []
    assert g0.aliases is None  # single-valued list_value field absent -> None, NOT []
    assert g0.milestones is None
    assert g0.pinned_reviewers is None

    assert g1.tags == ["auth"]
    assert g1.reviewers == [alice]
    assert g1.reviewers[0]._model is Maintainer  # noqa: SLF001
    assert g1.aliases == ["only-alias"]  # single Claim holding list -> NOT [["only-alias"]]
    assert len(g1.claims("aliases")) == 1
    assert g1.milestones == [date(2026, 12, 1)]
    assert g1.pinned_reviewers == [alice]
    assert g1.pinned_reviewers[0]._model is Maintainer  # noqa: SLF001

    assert sorted(g2.tags) == ["auth", "crypto"]
    assert len(g2.claims("tags")) == 2
    assert set(g2.reviewers) == {alice, bob}
    assert g2.aliases == []  # single Claim holding explicit empty list []
    assert len(g2.claims("aliases")) == 1
    assert g2.milestones == [date(2026, 12, 1), date(2026, 12, 15)]
    assert g2.pinned_reviewers == [alice, bob]

    # 2. Typed list reads: cx.list(Advisory)
    typed_by_id = {rec.id: rec for rec in cx.list(Advisory)}
    assert typed_by_id["adv-0"].tags == []
    assert typed_by_id["adv-0"].aliases is None
    assert typed_by_id["adv-1"].tags == ["auth"]
    assert typed_by_id["adv-1"].reviewers == [alice]
    assert typed_by_id["adv-1"].aliases == ["only-alias"]
    assert sorted(typed_by_id["adv-2"].tags) == ["auth", "crypto"]
    assert typed_by_id["adv-2"].aliases == []

    # 3. Untyped kind list reads: cx.list("w3a_card.advisory")
    untyped_rows = {row["subject_id"]: row for row in cx.list("w3a_card.advisory")}
    assert untyped_rows["adv-0"]["tags"] == []
    assert untyped_rows["adv-0"]["reviewers"] == []
    assert "aliases" not in untyped_rows["adv-0"]
    assert "milestones" not in untyped_rows["adv-0"]

    assert untyped_rows["adv-1"]["tags"] == ["auth"]
    assert untyped_rows["adv-1"]["reviewers"] == [alice.subject_path]
    assert untyped_rows["adv-1"]["aliases"] == ["only-alias"]
    assert untyped_rows["adv-1"]["milestones"] == ["2026-12-01"]
    assert untyped_rows["adv-1"]["pinned_reviewers"] == [alice.canonical]

    assert sorted(untyped_rows["adv-2"]["tags"]) == ["auth", "crypto"]
    assert set(untyped_rows["adv-2"]["reviewers"]) == {alice.subject_path, bob.subject_path}
    assert untyped_rows["adv-2"]["aliases"] == []
    assert untyped_rows["adv-2"]["milestones"] == ["2026-12-01", "2026-12-15"]

    # Pinned untyped list also preserves exact cardinality at coord_seeded.
    pinned_rows = {row["subject_id"]: row for row in cx.at(coord_seeded).list("w3a_card.advisory")}
    assert pinned_rows == untyped_rows

    # 4. Untyped query reads: cx.query("w3a_card.advisory")
    q_rows = {
        row["subject_id"]: row
        for row in cx.query(
            "w3a_card.advisory",
            select=["status", "tags", "reviewers", "aliases"],
        ).rows
    }
    assert q_rows["adv-0"]["tags"] == []
    assert q_rows["adv-0"]["reviewers"] == []
    assert q_rows["adv-0"]["aliases"] is None
    assert q_rows["adv-1"]["tags"] == ["auth"]
    assert q_rows["adv-1"]["reviewers"] == [alice.canonical]
    assert q_rows["adv-1"]["aliases"] == ["only-alias"]
    assert sorted(q_rows["adv-2"]["tags"]) == ["auth", "crypto"]
    assert q_rows["adv-2"]["aliases"] == []

    # 5. Untyped get card keeps singleton list for cardinality="many" and single list_value.
    card1 = cx.get("w3a_card.advisory/adv-1").value
    assert isinstance(card1, GetSubjectCard)
    card1_by_pred = {c.predicate: c.value for c in card1.claims}
    assert card1_by_pred["tags"] == ["auth"]
    assert card1_by_pred["reviewers"] == [alice.canonical]
    assert card1_by_pred["aliases"] == ["only-alias"]

    # 6. Pipeline state_input reads preserve singleton [x], multi [x, y], and list_value shapes.
    seen_rows: list[dict[str, Any]] = []

    def inspect_rows(advisories: list[dict[str, Any]]) -> list[dict[str, Any]]:
        seen_rows.clear()
        seen_rows.extend(advisories)
        return [{"id": "latest", "summary": f"count={len(advisories)}"}]

    pipe = cx.pipeline(
        "w3a_card.check",
        inputs=[cx.state_input("advisories", model=Advisory)],
        outputs=DigestReport.emit(cx, role="normative"),
        fn=inspect_rows,
    )
    _rows, _outcome = pipe.test()
    pipe_by_id = {row["subject_id"]: row for row in seen_rows}
    assert pipe_by_id["adv-0"]["tags"] == []
    assert pipe_by_id["adv-0"]["reviewers"] == []
    assert "aliases" not in pipe_by_id["adv-0"]
    assert pipe_by_id["adv-1"]["tags"] == ["auth"]
    assert pipe_by_id["adv-1"]["reviewers"] == [f"Subject:{alice.canonical}"]
    assert pipe_by_id["adv-1"]["aliases"] == ["only-alias"]
    assert pipe_by_id["adv-2"]["tags"] == ["auth", "crypto"]
    assert pipe_by_id["adv-2"]["aliases"] == []

    # 7. Contention distinction: list_value (cardinality="one") contends on 2 live Claims,
    # whereas cardinality="many" never contends.
    cx.set(
        "w3a_card.advisory/adv-1",
        "aliases",
        ["competing-alias"],
        contend=True,
        because="Contest single-valued list Claim",
    )
    contended_adv = cx.get(Advisory, "adv-1")
    assert contended_adv.tags == ["auth"]  # cardinality="many" unaffected
    with pytest.raises(ContendedClaimError):
        _ = contended_adv.aliases

    # 8. Untyped cx.list("kind") propagates orient failures instead of silently dropping
    # declared cardinality="many" metadata.
    from cruxible_client.contracts.errors import ReadRefusalError

    orig_orient = cx._client.orient  # noqa: SLF001

    def _failing_orient(*args: Any, **kwargs: Any) -> Any:
        raise ReadRefusalError("cruxible.orient.unavailable", "simulated orient failure")

    cx._client.orient = _failing_orient  # type: ignore[method-assign]  # noqa: SLF001
    try:
        with pytest.raises(ReadRefusalError, match="simulated orient failure"):
            cx.list("w3a_card.advisory")
    finally:
        cx._client.orient = orig_orient  # type: ignore[method-assign]  # noqa: SLF001
