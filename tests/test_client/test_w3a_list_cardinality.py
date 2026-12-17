"""Tests for W3A-1 list cardinality preservation across typed, untyped, and pipeline reads."""

from __future__ import annotations

import importlib.util
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal

import pytest
from fastapi.testclient import TestClient

from cruxible_client import ContendedClaimError, Cruxible, CruxibleClient, Field, Ref, Subject
from cruxible_client.authoring.schema_stub import render_schema_stub_for, write_schema_stub
from cruxible_client.contracts.get_reads import GetSubjectCard
from cruxible_client.contracts.shapes import ListType, StringType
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
        clock=lambda: datetime.now(UTC) + timedelta(minutes=1),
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
    before_writes = datetime.now(UTC) - timedelta(hours=1)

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
    assert untyped_rows["adv-0"]["aliases"] is None
    assert untyped_rows["adv-0"]["milestones"] is None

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

    # Earlier evaluation_time before Claim observation preserves empty cardinality="many" lists.
    pipe.test(evaluation_time=before_writes)
    early_by_id = {row["subject_id"]: row for row in seen_rows}
    assert early_by_id["adv-0"]["tags"] == []
    assert early_by_id["adv-1"]["tags"] == []
    assert early_by_id["adv-2"]["tags"] == []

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


class NestedBoard(Subject):
    kind: ClassVar[str] = "w3a_card.nested_board"
    # Multi-valued collections whose members are themselves lists (cardinality="many", ListType):
    pairs: Annotated[list[list[str]], Field(max_items=16)] = []
    constrained_pairs: Annotated[
        list[list[Annotated[str, Field(min_len=2, max_len=12)]]],
        Field(max_items=8),
    ] = []
    matrices: Annotated[
        list[list[Annotated[list[str], Field(max_items=4)]]],
        Field(max_items=6),
    ] = []
    # Single list-valued Claim field (cardinality="one", ListType):
    aliases: Annotated[list[str] | None, Field(list_value=True, max_items=10)] = None


def test_generated_schema_stub_nested_list_round_trips_cardinality_and_members(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
) -> None:
    """Generated schema stubs preserve cardinality='many' for nested lists and
    cardinality='one' for Field(list_value=True), and reloaded models accept valid
    nested members while rejecting invalid ones."""
    client, instance_id, _key = playbill_http
    workspace = tmp_path / "stub_ws"
    cx = _make_sdk(client, instance_id, workspace)

    with cx.tx(because="Seed nested-list and list-valued ClaimTypes") as tx:
        tx.schema(NestedBoard)
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    rendered = render_schema_stub_for(cx._client, instance_id)  # noqa: SLF001
    assert "pairs: Annotated[list[list[str]], Field(max_items=16)] = []" in rendered
    assert (
        "constrained_pairs: Annotated["
        "list[list[Annotated[str, Field(min_len=2, max_len=12)]]], Field(max_items=8)] = []"
        in rendered
    )
    assert (
        "matrices: Annotated["
        "list[list[Annotated[list[str], Field(max_items=4)]]], Field(max_items=6)] = []" in rendered
    )
    assert (
        "aliases: Annotated[list[str] | None, Field(list_value=True, max_items=10)] = None"
        in rendered
    )

    assert rendered.types_text is not None
    assert "pairs: list[list[str]]" in rendered.types_text
    assert "constrained_pairs: list[list[str]]" in rendered.types_text
    assert "matrices: list[list[list[str]]]" in rendered.types_text
    assert "aliases: list[str] | None" in rendered.types_text
    assert "Field(" not in rendered.types_text
    assert "Annotated[" not in rendered.types_text

    write_schema_stub(workspace, rendered)
    stub_dir = workspace / ".cruxible"
    stub_path = stub_dir / "schema.py"
    types_path = stub_dir / "schema_types.py"
    assert stub_path.is_file()
    assert types_path.is_file()

    # Load the generated schema module (and companion schema_types.py) dynamically
    # without mutating sys.path.
    mod_name = f"_w3a_reloaded_schema_{abs(hash(str(stub_path)))}"
    prior_schema_types = sys.modules.get("schema_types")
    try:
        types_spec = importlib.util.spec_from_file_location("schema_types", types_path)
        assert types_spec is not None and types_spec.loader is not None
        types_module = importlib.util.module_from_spec(types_spec)
        sys.modules["schema_types"] = types_module
        types_spec.loader.exec_module(types_module)

        spec = importlib.util.spec_from_file_location(mod_name, stub_path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = module
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(mod_name, None)
        if prior_schema_types is None:
            sys.modules.pop("schema_types", None)
        else:
            sys.modules["schema_types"] = prior_schema_types

    reloaded_board = module.NestedBoard
    fields = reloaded_board.subject_fields()

    assert fields["pairs"].cardinality == "many"
    assert fields["pairs"].spec.list_value is False
    assert fields["pairs"].field_type == ListType(item=StringType(), max_items=16)

    assert fields["constrained_pairs"].cardinality == "many"
    assert fields["constrained_pairs"].spec.list_value is False
    assert fields["constrained_pairs"].field_type == ListType(
        item=StringType(min_len=2, max_len=12),
        max_items=8,
    )

    assert fields["matrices"].cardinality == "many"
    assert fields["matrices"].spec.list_value is False
    assert fields["matrices"].field_type == ListType(
        item=ListType(item=StringType(), max_items=4),
        max_items=6,
    )

    assert fields["aliases"].cardinality == "one"
    assert fields["aliases"].spec.list_value is True
    assert fields["aliases"].field_type == ListType(item=StringType(), max_items=10)

    # Exercise the reloaded model against the live daemon: valid nested members pass,
    # invalid members and single-valued list_value fields are rejected cleanly.
    with cx.tx(because="Create board using reloaded stub model") as tx:
        board_ref = tx.put(
            reloaded_board(
                id="b-1",
                pairs=[["k1", "v1"]],
                constrained_pairs=[["ab", "cd"]],
                matrices=[[["a", "b"], ["c"]]],
                aliases=["only-alias"],
            )
        )
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    with cx.tx(because="Add nested-list members using reloaded stub model") as tx:
        tx.add_member(board_ref, "pairs", ["k2", "v2"])
        tx.add_member(board_ref, "matrices", [["x"], ["y", "z"]])
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    loaded = cx.get(reloaded_board, "b-1")
    assert sorted(loaded.pairs) == [["k1", "v1"], ["k2", "v2"]]
    assert sorted(loaded.matrices) == [[["a", "b"], ["c"]], [["x"], ["y", "z"]]]
    assert loaded.aliases == ["only-alias"]

    with cx.tx(because="Remove one nested-list member using reloaded stub model") as tx:
        tx.remove_member(board_ref, "pairs", ["k1", "v1"])
    assert tx.receipt is not None and tx.receipt.status == "accepted"
    assert cx.get(reloaded_board, "b-1").pairs == [["k2", "v2"]]

    with cx.tx(because="Invalid nested members must be refused") as tx:
        with pytest.raises(TypeError, match="expected list, got str"):
            tx.add_member(board_ref, "pairs", "not-a-list")
        with pytest.raises(TypeError, match="expected str, got int"):
            tx.add_member(board_ref, "pairs", ["ok", 123])
        with pytest.raises(TypeError, match="expected list, got str"):
            tx.add_member(board_ref, "matrices", ["flat-not-matrix"])
        with pytest.raises(TypeError, match=r"single list-valued Claim field"):
            tx.add_member(board_ref, "aliases", "not-a-collection")
