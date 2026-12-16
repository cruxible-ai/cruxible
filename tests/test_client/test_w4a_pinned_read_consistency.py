"""Real two-generation regression suite for W4A sdk-pinned-read-consistency (+ gen-566 wording).

Verifies that a pinned SDK session (``snap = cx.at(coord_a)``) enforces ``coord_a``
across every accepted-state read path (``get``, ``list``, ``query``, ``sources.list`` /
``sources.get`` / ``sources.export`` / ``sources.plan``, ``sql``, ``orient``,
``backlinks``, ``since``, ``audit``, ``read_whole`` / ``read_whole_many``, ``at``, and
pagination continuations) for all three selector cases:

1. Omitted ``at=`` -> reads strictly at ``coord_a`` (never live head ``coord_b``).
2. Matching ``at=`` -> accepts ``AcceptedCoordinate``, ``GetCoordinate``, full git OID,
   12+ hex prefix, generation number string, typed refs, and cursors bound to ``coord_a``.
3. Conflicting ``at=`` / ref / cursor -> refuses immediately with gen-566 wording naming
   ``coord_a.git_oid``, the conflicting target, and ``cx.at(...)`` on the unpinned client
   (never misleadingly claiming that accepted state moved forward).

Also verifies that unpinned historical reads on ``cx`` continue working cleanly.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal

import pytest
from fastapi.testclient import TestClient

from cruxible_client import Cruxible, Field, Ref, Subject, ref
from cruxible_client.authoring.sdk_types import (
    ClaimRef,
    ClaimTypeRef,
    QueryRef,
    SourceRef,
    SubjectRef,
)
from cruxible_client.authoring.selectors import SourceSelectionError
from cruxible_client.contracts.get_reads import GetCoordinate
from cruxible_client.contracts.projection import AcceptedCoordinate
from cruxible_client.contracts.read_values import TruncatedText, WholeValueRead
from cruxible_client.errors import CoreError
from cruxible_client.transport.http import CruxibleClient
from tests.test_server.conftest import _fresh_playbill_http

AdvisoryStatus = Literal["affected", "clear", "contested"]
WaiverStatus = Literal["active", "revoked"]


class Maintainer(Subject):
    kind: ClassVar[str] = "w4a.maintainer"
    handle: Annotated[str, Field(key=True)]


class Advisory(Subject):
    kind: ClassVar[str] = "w4a.advisory"
    status: AdvisoryStatus | None = None
    summary: str | None = None
    tags: list[str] = []


class Waiver(Subject):
    kind: ClassVar[str] = "w4a.waiver"
    status: WaiverStatus | None = None
    reviewers: list[Ref[Maintainer]] = []


@dataclass(frozen=True)
class _TwoGenWorld:
    cx: Cruxible
    workspace: Path
    coord_a: AcceptedCoordinate
    coord_b: AcceptedCoordinate
    gen_a: int
    gen_b: int
    waiver_ref_a: SubjectRef
    waiver_ref_b: SubjectRef
    claim_ref_a: ClaimRef
    claim_ref_b: ClaimRef
    source_id_a: str
    source_id_b: str
    source_ref_a: SourceRef
    source_ref_b: SourceRef
    query_cursor_a: str
    query_cursor_b: str
    orient_cursor_a: str
    orient_cursor_b: str
    backlinks_cursor_a: str
    backlinks_cursor_b: str
    since_cursor_b: object
    audit_cursor_b: object
    long_claim_a: str
    long_claim_b: str
    long_text_a: str
    long_text_b: str


def _assert_pinned_conflict(
    exc: ValueError,
    *,
    pinned: AcceptedCoordinate,
    target_token: str,
) -> None:
    msg = str(exc)
    assert pinned.git_oid in msg, f"expected pinned git_oid in error: {msg!r}"
    assert target_token in msg, f"expected conflicting target {target_token!r} in error: {msg!r}"
    assert "cx.at(target_coordinate)" in msg, (
        f"expected runnable cx.at(target_coordinate) repair guidance in error: {msg!r}"
    )
    assert f"cx.at({target_token})" not in msg, (
        f"repair guidance must not pass a raw string/selector to cx.at(...): {msg!r}"
    )
    assert "unpinned client" in msg, f"expected unpinned client guidance in error: {msg!r}"
    assert "has moved" not in msg.lower(), (
        f"pinned-session conflict must not claim accepted state moved forward: {msg!r}"
    )


@pytest.fixture(scope="module")
def two_gen_world(tmp_path_factory: pytest.TempPathFactory) -> Iterator[_TwoGenWorld]:
    root = tmp_path_factory.mktemp("w4a_pinned_reads")
    workspace = root / "workspace"
    workspace.mkdir()
    (workspace / "docs").mkdir()
    (workspace / "docs" / "alpha.md").write_text("# Alpha\n\nAlpha guidance.\n", encoding="utf-8")
    (workspace / "docs" / "beta.md").write_text("# Beta\n\nBeta guidance.\n", encoding="utf-8")
    (workspace / "docs" / "gamma.md").write_text("# Gamma\n\nGamma guidance.\n", encoding="utf-8")
    (workspace / "notes.md").write_text("# Notes\n\nSeed notes.\n", encoding="utf-8")

    with pytest.MonkeyPatch.context() as mp:
        gen = _fresh_playbill_http(root / "server", mp, require_independent_approval=False)
        test_client: TestClient
        test_client, instance_id, _reviewer_key = next(gen)
        try:
            http_client = CruxibleClient(base_url="http://testserver")
            http_client._client._client = test_client  # type: ignore[attr-defined]  # noqa: SLF001
            cx = Cruxible._from_client(
                http_client,
                instance_id=instance_id,
                workspace=workspace,
                clock=lambda: datetime(2026, 12, 13, 12, 0, tzinfo=UTC),
            )

            # Register schema + initial sources + generation A subjects, claims, and notes.
            with cx.tx(because="Define W4A pinned read test vocabulary") as tx:
                tx.schema(Maintainer, Advisory, Waiver)

            add_alpha = cx.sources.add("docs/alpha.md", because="Register alpha source at gen A")
            add_beta = cx.sources.add("docs/beta.md", because="Register beta source at gen A")
            assert add_alpha.status == "landed" and add_beta.status == "landed"
            source_id_a = add_alpha.source_id

            long_text_a = "generation-a-long-summary " + ("a" * 620)
            with cx.tx(because="Seed generation A state") as tx:
                tx.put(Maintainer(handle="maint-a"))
                tx.put(Maintainer(handle="maint-b"))
                tx.put(
                    Advisory(
                        id="adv-1",
                        status="affected",
                        summary=long_text_a,
                        tags=["auth", "edge"],
                    )
                )
                tx.put(Advisory(id="adv-2", status="affected", summary="short-a2", tags=["io"]))
                tx.put(Advisory(id="adv-3", status="clear", summary="short-a3", tags=["ui"]))
                tx.put(
                    Waiver(
                        id="adv-1",
                        status="active",
                        reviewers=[ref(Maintainer, "maint-a"), ref(Maintainer, "maint-b")],
                    )
                )
                tx.note(
                    "notes.md",
                    heading="Gen A Note One",
                    text="First note at generation A.",
                    about=[ref(Waiver, "adv-1")],
                )
                tx.note(
                    "notes.md",
                    heading="Gen A Note Two",
                    text="Second note at generation A.",
                    about=[ref(Waiver, "adv-1")],
                )

            coord_a = cx.coordinate
            orient_a = cx.orient()
            gen_a = orient_a.generation
            waiver_card_a = cx.get("w4a.waiver/adv-1")
            waiver_ref_a = waiver_card_a.ref
            assert isinstance(waiver_ref_a, SubjectRef)
            waiver_status_claims_a = waiver_card_a.claims("status")
            assert len(waiver_status_claims_a) == 1
            claim_ref_a = ClaimRef(waiver_status_claims_a[0].claim, coord_a)
            adv1_summary_claims_a = cx.get("w4a.advisory/adv-1").claims("summary")
            assert len(adv1_summary_claims_a) == 1
            long_claim_a = adv1_summary_claims_a[0].claim
            source_ref_a = SourceRef(source_id_a, coord_a)

            snap_a_init = cx.at(coord_a)
            q_page1_a = snap_a_init.query("w4a.advisory", limit=1)
            assert q_page1_a.truncated and q_page1_a.next_cursor is not None
            query_cursor_a = q_page1_a.next_cursor

            o_page1_a = snap_a_init.orient(section="generations", limit=1)
            assert o_page1_a.truncated and o_page1_a.next_cursor is not None
            orient_cursor_a = o_page1_a.next_cursor

            b_page1_a = snap_a_init.backlinks("w4a.waiver/adv-1", limit=1)
            assert b_page1_a.truncated and b_page1_a.next_cursor is not None
            backlinks_cursor_a = b_page1_a.next_cursor

            # Advance accepted state to generation B with distinct values, subjects, source & note.
            add_gamma = cx.sources.add("docs/gamma.md", because="Register gamma source at gen B")
            assert add_gamma.status == "landed"
            source_id_b = add_gamma.source_id

            long_text_b = "generation-b-long-summary " + ("b" * 620)
            with cx.tx(because="Advance state to generation B") as tx:
                tx.update(
                    Waiver,
                    "adv-1",
                    status="revoked",
                    reviewers=[ref(Maintainer, "maint-a")],
                )
                tx.update(
                    Advisory,
                    "adv-1",
                    status="clear",
                    summary=long_text_b,
                )
                tx.put(
                    Advisory(
                        id="adv-4",
                        status="contested",
                        summary="added-at-b",
                        tags=["gen-b"],
                    ),
                    cite="docs/gamma.md",
                )
                tx.note(
                    "notes.md",
                    heading="Gen B Note Three",
                    text="Third note added at generation B.",
                    about=[ref(Waiver, "adv-1")],
                )

            coord_b = cx.coordinate
            assert coord_b != coord_a
            orient_b = cx.orient()
            gen_b = orient_b.generation
            assert gen_b > gen_a

            waiver_card_b = cx.get("w4a.waiver/adv-1")
            waiver_ref_b = waiver_card_b.ref
            assert isinstance(waiver_ref_b, SubjectRef)
            waiver_status_claims_b = waiver_card_b.claims("status")
            assert len(waiver_status_claims_b) == 1
            claim_ref_b = ClaimRef(waiver_status_claims_b[0].claim, coord_b)
            adv1_summary_claims_b = cx.get("w4a.advisory/adv-1").claims("summary")
            assert len(adv1_summary_claims_b) == 1
            long_claim_b = adv1_summary_claims_b[0].claim
            source_ref_b = SourceRef(source_id_b, coord_b)

            q_page1_b = cx.query("w4a.advisory", limit=1)
            assert q_page1_b.truncated and q_page1_b.next_cursor is not None
            query_cursor_b = q_page1_b.next_cursor

            o_page1_b = cx.orient(section="generations", limit=1)
            assert o_page1_b.truncated and o_page1_b.next_cursor is not None
            orient_cursor_b = o_page1_b.next_cursor

            b_page1_b = cx.backlinks("w4a.waiver/adv-1", limit=1)
            assert b_page1_b.truncated and b_page1_b.next_cursor is not None
            backlinks_cursor_b = b_page1_b.next_cursor

            since_page1_b = cx.since(0, max_rows=1)
            assert since_page1_b.next_cursor is not None
            since_cursor_b = since_page1_b.next_cursor

            audit_page1_b = cx.audit(max_rows=1)
            assert audit_page1_b.next_cursor is not None
            audit_cursor_b = audit_page1_b.next_cursor

            yield _TwoGenWorld(
                cx=cx,
                workspace=workspace,
                coord_a=coord_a,
                coord_b=coord_b,
                gen_a=gen_a,
                gen_b=gen_b,
                waiver_ref_a=waiver_ref_a,
                waiver_ref_b=waiver_ref_b,
                claim_ref_a=claim_ref_a,
                claim_ref_b=claim_ref_b,
                source_id_a=source_id_a,
                source_id_b=source_id_b,
                source_ref_a=source_ref_a,
                source_ref_b=source_ref_b,
                query_cursor_a=query_cursor_a,
                query_cursor_b=query_cursor_b,
                orient_cursor_a=orient_cursor_a,
                orient_cursor_b=orient_cursor_b,
                backlinks_cursor_a=backlinks_cursor_a,
                backlinks_cursor_b=backlinks_cursor_b,
                since_cursor_b=since_cursor_b,
                audit_cursor_b=audit_cursor_b,
                long_claim_a=long_claim_a,
                long_claim_b=long_claim_b,
                long_text_a=long_text_a,
                long_text_b=long_text_b,
            )
        finally:
            for _ in gen:
                pass


def _matching_selectors(w: _TwoGenWorld) -> list[tuple[str, object]]:
    return [
        ("accepted_coordinate", w.coord_a),
        ("full_git_oid", w.coord_a.git_oid),
        ("prefix_12", w.coord_a.git_oid[:12]),
        (
            "get_coordinate",
            GetCoordinate(git_oid=w.coord_a.git_oid[:12], generation=w.gen_a),
        ),
        ("generation_str", str(w.gen_a)),
    ]


def _conflicting_selectors(w: _TwoGenWorld) -> list[tuple[str, object, str]]:
    return [
        ("accepted_coordinate", w.coord_b, w.coord_b.git_oid),
        ("full_git_oid", w.coord_b.git_oid, w.coord_b.git_oid),
        ("prefix_12", w.coord_b.git_oid[:12], w.coord_b.git_oid[:12]),
        (
            "get_coordinate",
            GetCoordinate(git_oid=w.coord_b.git_oid[:12], generation=w.gen_b),
            w.coord_b.git_oid[:12],
        ),
        ("generation_str", str(w.gen_b), w.coord_b.git_oid),
        ("head_literal", "head", "head"),
    ]


def test_pinned_get_typed_subject_and_cards(two_gen_world: _TwoGenWorld) -> None:
    w = two_gen_world
    snap = w.cx.at(w.coord_a)

    # 1. Omitted at= reads strictly at coord_a (never live head coord_b).
    waiver = snap.get(Waiver, "adv-1")
    assert waiver.status == "active"
    assert sorted(r.id for r in waiver.reviewers) == ["maint-a", "maint-b"]

    card = snap.get("w4a.waiver/adv-1")
    assert card.coordinate == w.coord_a
    assert [c.value for c in card.claims("status")] == ["active"]

    hist = snap.get("w4a.waiver/adv-1", detail="history")
    assert hist.coordinate == w.coord_a
    assert "revoked" not in str(hist)

    # 2. Matching selectors in every form succeed at coord_a.
    for _label, selector in _matching_selectors(w):
        got_model = snap.get(Waiver, "adv-1", at=selector)  # type: ignore[arg-type]
        assert got_model.status == "active"
        got_card = snap.get("w4a.waiver/adv-1", at=selector)  # type: ignore[arg-type]
        assert got_card.coordinate == w.coord_a

    assert snap.get(Waiver, w.waiver_ref_a).status == "active"  # type: ignore[arg-type]
    assert snap.get(w.waiver_ref_a).coordinate == w.coord_a
    assert snap.get(w.claim_ref_a).coordinate == w.coord_a
    assert snap.get(w.source_ref_a).coordinate == w.coord_a

    # 3. Conflicting selectors (all forms + typed refs + mixed ref/at) refuse with gen-566 wording.
    for _label, selector, token in _conflicting_selectors(w):
        with pytest.raises(ValueError) as exc_model:
            snap.get(Waiver, "adv-1", at=selector)  # type: ignore[arg-type]
        _assert_pinned_conflict(exc_model.value, pinned=w.coord_a, target_token=token)

        with pytest.raises(ValueError) as exc_card:
            snap.get("w4a.waiver/adv-1", at=selector)  # type: ignore[arg-type]
        _assert_pinned_conflict(exc_card.value, pinned=w.coord_a, target_token=token)

    for foreign_ref in (w.waiver_ref_b, w.claim_ref_b, w.source_ref_b):
        with pytest.raises(ValueError) as exc_ref:
            snap.get(foreign_ref)
        _assert_pinned_conflict(exc_ref.value, pinned=w.coord_a, target_token=w.coord_b.git_oid)

    with pytest.raises(ValueError) as exc_typed_ref:
        snap.get(Waiver, w.waiver_ref_b)  # type: ignore[arg-type]
    _assert_pinned_conflict(exc_typed_ref.value, pinned=w.coord_a, target_token=w.coord_b.git_oid)

    # Foreign ref combined with matching at= MUST still refuse; matching ref with foreign at= too.
    with pytest.raises(ValueError) as exc_mixed_1:
        snap.get(w.waiver_ref_b, at=w.coord_a)
    _assert_pinned_conflict(exc_mixed_1.value, pinned=w.coord_a, target_token=w.coord_b.git_oid)

    with pytest.raises(ValueError) as exc_mixed_2:
        snap.get(w.waiver_ref_a, at=w.coord_b.git_oid)
    _assert_pinned_conflict(exc_mixed_2.value, pinned=w.coord_a, target_token=w.coord_b.git_oid)

    with pytest.raises(ValueError) as exc_src_mixed:
        snap.get(w.source_ref_a, at=w.coord_b.git_oid)
    _assert_pinned_conflict(exc_src_mixed.value, pinned=w.coord_a, target_token=w.coord_b.git_oid)


def test_pinned_list_typed_and_kind_rows(two_gen_world: _TwoGenWorld) -> None:
    w = two_gen_world
    snap = w.cx.at(w.coord_a)

    # 1. Omitted at= sees only generation A advisories (no adv-4, adv-1 still "affected").
    typed_a = snap.list(Advisory)
    assert {item.id: item.status for item in typed_a} == {
        "adv-1": "affected",
        "adv-2": "affected",
        "adv-3": "clear",
    }
    raw_a = snap.list("w4a.advisory")
    assert {row["subject_id"]: row["status"] for row in raw_a} == {
        "adv-1": "affected",
        "adv-2": "affected",
        "adv-3": "clear",
    }

    # 2. Matching selectors in every form succeed at coord_a.
    for _label, selector in _matching_selectors(w):
        items = snap.list(Advisory, at=selector)  # type: ignore[arg-type]
        assert {item.id for item in items} == {"adv-1", "adv-2", "adv-3"}
        rows = snap.list("w4a.advisory", at=selector)  # type: ignore[arg-type]
        assert {row["subject_id"] for row in rows} == {"adv-1", "adv-2", "adv-3"}

    # 3. Conflicting selectors refuse immediately with gen-566 wording.
    for _label, selector, token in _conflicting_selectors(w):
        with pytest.raises(ValueError) as exc_typed:
            snap.list(Advisory, at=selector)  # type: ignore[arg-type]
        _assert_pinned_conflict(exc_typed.value, pinned=w.coord_a, target_token=token)

        with pytest.raises(ValueError) as exc_raw:
            snap.list("w4a.advisory", at=selector)  # type: ignore[arg-type]
        _assert_pinned_conflict(exc_raw.value, pinned=w.coord_a, target_token=token)


def test_pinned_query_and_pagination_continuations(two_gen_world: _TwoGenWorld) -> None:
    w = two_gen_world
    snap = w.cx.at(w.coord_a)

    # 1. Omitted at= and multi-page continuation stay strictly at coord_a.
    first = snap.query("w4a.advisory", limit=1)
    assert first.receipt.coordinate == w.coord_a
    all_rows = [row for page in first.pages() for row in page.rows]
    assert {row["subject_id"]: row["status"] for row in all_rows} == {
        "adv-1": "affected",
        "adv-2": "affected",
        "adv-3": "clear",
    }

    # 2. Matching selectors and matching continuation cursor succeed at coord_a.
    for _label, selector in _matching_selectors(w):
        res = snap.query("w4a.advisory", at=selector)  # type: ignore[arg-type]
        assert res.receipt.coordinate == w.coord_a
        assert {row["subject_id"] for row in res.rows} == {"adv-1", "adv-2", "adv-3"}

    page2_a = snap.query("w4a.advisory", limit=1, cursor=w.query_cursor_a)
    assert page2_a.receipt.coordinate == w.coord_a
    assert len(page2_a.rows) == 1

    # 3. Conflicting selectors, foreign QueryRef, and foreign continuation cursor refuse.
    for _label, selector, token in _conflicting_selectors(w):
        with pytest.raises(ValueError) as exc_at:
            snap.query("w4a.advisory", at=selector)  # type: ignore[arg-type]
        _assert_pinned_conflict(exc_at.value, pinned=w.coord_a, target_token=token)

    with pytest.raises(ValueError) as exc_cursor:
        snap.query("w4a.advisory", limit=1, cursor=w.query_cursor_b)
    _assert_pinned_conflict(
        exc_cursor.value,
        pinned=w.coord_a,
        target_token=w.coord_b.git_oid[:16],
    )

    with pytest.raises(ValueError) as exc_qref:
        snap.query(name=QueryRef("some.query", w.coord_b))
    _assert_pinned_conflict(exc_qref.value, pinned=w.coord_a, target_token=w.coord_b.git_oid)


def test_pinned_sql_across_all_selector_forms(two_gen_world: _TwoGenWorld) -> None:
    w = two_gen_world
    snap = w.cx.at(w.coord_a)
    sql_waiver = (
        "SELECT subject_id, value FROM v_w4a_waiver "
        "WHERE predicate = 'w4a.waiver.status' ORDER BY subject_id"
    )
    sql_adv = (
        "SELECT subject_id, value FROM v_w4a_advisory "
        "WHERE predicate = 'w4a.advisory.status' ORDER BY subject_id"
    )

    # 1. Omitted at= reads strictly at coord_a.
    res_w = snap.sql(sql_waiver)
    assert res_w.coordinate == w.coord_a
    assert res_w.rows == ({"subject_id": "adv-1", "value": "active"},)

    res_a = snap.sql(sql_adv)
    assert res_a.coordinate == w.coord_a
    assert [row["subject_id"] for row in res_a.rows] == ["adv-1", "adv-2", "adv-3"]
    assert res_a.rows[0]["value"] == "affected"

    # 2. Matching selectors in every form succeed at coord_a.
    for _label, selector in _matching_selectors(w):
        got = snap.sql(sql_waiver, at=selector)  # type: ignore[arg-type]
        assert got.coordinate == w.coord_a
        assert got.rows == ({"subject_id": "adv-1", "value": "active"},)

    # 3. Conflicting selectors (including string git_oid!) refuse immediately with gen-566 wording.
    for _label, selector, token in _conflicting_selectors(w):
        with pytest.raises(ValueError) as exc_sql:
            snap.sql(sql_waiver, at=selector)  # type: ignore[arg-type]
        _assert_pinned_conflict(exc_sql.value, pinned=w.coord_a, target_token=token)


def test_pinned_sources_list_get_export_plan(two_gen_world: _TwoGenWorld, tmp_path: Path) -> None:
    w = two_gen_world
    snap = w.cx.at(w.coord_a)

    # 1. Omitted at= sees only generation A sources (alpha & beta, never gamma).
    listed = snap.sources.list()
    assert listed.git_oid == w.coord_a.git_oid
    listed_ids = {item.source.source_id for item in listed.items}
    assert w.source_id_a in listed_ids
    assert w.source_id_b not in listed_ids

    # Keyset continuation stays pinned at coord_a.
    p1 = snap.sources.list(limit=1)
    assert p1.git_oid == w.coord_a.git_oid
    assert p1.next_cursor is not None
    p2 = snap.sources.list(limit=1, cursor=p1.next_cursor)
    assert p2.git_oid == w.coord_a.git_oid
    paged_ids = {item.source.source_id for item in (*p1.items, *p2.items)}
    assert w.source_id_b not in paged_ids

    # 2. Matching selectors succeed across list/get/export/plan.
    for _label, selector in _matching_selectors(w):
        got = snap.sources.list(at=selector)  # type: ignore[arg-type]
        assert got.git_oid == w.coord_a.git_oid
        assert w.source_id_b not in {item.source.source_id for item in got.items}

    got_src = snap.sources.get(w.source_id_a, at=w.coord_a.git_oid)
    assert got_src.coordinate == w.coord_a

    export_path = tmp_path / "sources-a.yaml"
    exported = snap.sources.export(export_path, force=True, at=w.coord_a.git_oid)
    assert exported.coordinate == w.coord_a
    planned = snap.sources.plan(export_path, at=w.coord_a.git_oid)
    assert planned.coordinate == w.coord_a
    assert planned.actionable == ()

    # 3. Conflicting selectors refuse across list, get, export, and plan.
    for _label, selector, token in _conflicting_selectors(w):
        with pytest.raises(ValueError) as exc_list:
            snap.sources.list(at=selector)  # type: ignore[arg-type]
        _assert_pinned_conflict(exc_list.value, pinned=w.coord_a, target_token=token)

    with pytest.raises(ValueError) as exc_get:
        snap.sources.get(w.source_id_a, at=w.coord_b.git_oid)
    _assert_pinned_conflict(exc_get.value, pinned=w.coord_a, target_token=w.coord_b.git_oid)

    with pytest.raises(ValueError) as exc_export:
        snap.sources.export(export_path, force=True, at=w.coord_b.git_oid)
    _assert_pinned_conflict(exc_export.value, pinned=w.coord_a, target_token=w.coord_b.git_oid)

    with pytest.raises(ValueError) as exc_plan:
        snap.sources.plan(export_path, at=w.coord_b.git_oid)
    _assert_pinned_conflict(exc_plan.value, pinned=w.coord_a, target_token=w.coord_b.git_oid)


def test_pinned_orient_backlinks_since_audit_read_whole_and_repin(
    two_gen_world: _TwoGenWorld,
) -> None:
    w = two_gen_world
    snap = w.cx.at(w.coord_a)

    # orient: stays at coord_a, accepts coord_a cursor, refuses coord_b cursor.
    orient_res = snap.orient()
    assert orient_res.coordinate == w.coord_a
    assert orient_res.generation == w.gen_a
    adv_kind = next(k for k in orient_res.kinds if k.kind == "w4a.advisory")
    assert adv_kind.subjects == 3

    orient_page2 = snap.orient(section="generations", limit=1, cursor=w.orient_cursor_a)
    assert orient_page2.coordinate == w.coord_a

    with pytest.raises(ValueError) as exc_orient_cur:
        snap.orient(section="generations", limit=1, cursor=w.orient_cursor_b)
    _assert_pinned_conflict(exc_orient_cur.value, pinned=w.coord_a, target_token=w.coord_b.git_oid)

    # backlinks: stays at coord_a (2 notes, not 3), refuses foreign ref & foreign cursor.
    bl = snap.backlinks("w4a.waiver/adv-1")
    assert w.coord_a.git_oid.startswith(bl.coordinate.git_oid)
    assert len(bl.links) == 2

    bl_page2 = snap.backlinks("w4a.waiver/adv-1", limit=1, cursor=w.backlinks_cursor_a)
    assert w.coord_a.git_oid.startswith(bl_page2.coordinate.git_oid)

    with pytest.raises(ValueError) as exc_bl_ref:
        snap.backlinks(w.waiver_ref_b)
    _assert_pinned_conflict(exc_bl_ref.value, pinned=w.coord_a, target_token=w.coord_b.git_oid)

    with pytest.raises(ValueError) as exc_bl_cur:
        snap.backlinks("w4a.waiver/adv-1", limit=1, cursor=w.backlinks_cursor_b)
    _assert_pinned_conflict(exc_bl_cur.value, pinned=w.coord_a, target_token=w.coord_b.git_oid)

    # since: stays at coord_a, refuses coord_b cursor.
    since_a = snap.since(0, max_rows=5)
    assert since_a.coordinate == w.coord_a
    with pytest.raises(ValueError) as exc_since_cur:
        snap.since(0, max_rows=1, cursor=w.since_cursor_b)  # type: ignore[arg-type]
    _assert_pinned_conflict(exc_since_cur.value, pinned=w.coord_a, target_token=w.coord_b.git_oid)

    # audit: stays at coord_a, refuses coord_b cursor.
    audit_a = snap.audit(max_rows=5)
    assert audit_a.coordinate == w.coord_a
    with pytest.raises(ValueError) as exc_audit_cur:
        snap.audit(max_rows=1, cursor=w.audit_cursor_b)  # type: ignore[arg-type]
    _assert_pinned_conflict(exc_audit_cur.value, pinned=w.coord_a, target_token=w.coord_b.git_oid)

    # read_whole & read_whole_many: accept preview from coord_a, refuse preview from coord_b.
    preview_a = TruncatedText(
        truncated=True,
        preview=w.long_text_a[:120],
        length=len(w.long_text_a),
        read_whole=WholeValueRead(ref=w.long_claim_a, at=w.coord_a.git_oid),
    )
    preview_b = TruncatedText(
        truncated=True,
        preview=w.long_text_b[:120],
        length=len(w.long_text_b),
        read_whole=WholeValueRead(ref=w.long_claim_b, at=w.coord_b.git_oid),
    )
    assert snap.read_whole(preview_a) == w.long_text_a
    assert snap.read_whole_many([preview_a]) == {w.long_claim_a: w.long_text_a}

    with pytest.raises(ValueError) as exc_rw:
        snap.read_whole(preview_b)
    _assert_pinned_conflict(exc_rw.value, pinned=w.coord_a, target_token=w.coord_b.git_oid)

    with pytest.raises(ValueError) as exc_rwm:
        snap.read_whole_many([preview_b])
    _assert_pinned_conflict(exc_rwm.value, pinned=w.coord_a, target_token=w.coord_b.git_oid)

    # snap.at(coord_a) is idempotent; snap.at(coord_b) refuses with gen-566 wording.
    same_snap = snap.at(w.coord_a)
    assert same_snap.coordinate == w.coord_a
    assert same_snap.get(Waiver, "adv-1").status == "active"

    with pytest.raises(ValueError) as exc_repin:
        snap.at(w.coord_b)
    _assert_pinned_conflict(exc_repin.value, pinned=w.coord_a, target_token=w.coord_b.git_oid)


def test_unpinned_historical_reads_continue_working(two_gen_world: _TwoGenWorld) -> None:
    w = two_gen_world
    cx = w.cx

    # Unpinned live reads see coord_b.
    assert cx.get(Waiver, "adv-1").status == "revoked"
    assert {item.id for item in cx.list(Advisory)} == {"adv-1", "adv-2", "adv-3", "adv-4"}
    assert w.source_id_b in {item.source.source_id for item in cx.sources.list().items}

    evidence = cx.get("w4a.advisory/adv-4", detail="evidence").value
    digest = next(c.digest for c in evidence.captures if c.origin == "independent")
    assert cx.coordinate == w.coord_b
    assert len(cx.list(Advisory.kind, at=w.coord_a.git_oid)) == 3
    assert cx.coordinate == w.coord_b
    view = cx.capture(digest)
    assert view.result.status == "verified" and view.coordinate is not None
    assert view.accepted_coordinate == w.coord_b
    assert cx.capture(digest, at=w.coord_b.git_oid).content == view.content
    assert cx.capture(digest, at=w.coord_a).accepted_coordinate == w.coord_a
    assert cx.coordinate == w.coord_b
    assert cx.get(w.waiver_ref_a).coordinate == w.coord_a
    assert cx.coordinate == w.coord_b

    # Unpinned historical reads with typed coordinates and string OIDs return coord_a cleanly.
    assert cx.get(Waiver, "adv-1", at=w.coord_a).status == "active"
    assert cx.get(Waiver, "adv-1", at=w.coord_a.git_oid).status == "active"
    assert cx.get(Waiver, "adv-1", at=w.coord_a.git_oid[:12]).status == "active"
    assert cx.get("w4a.waiver/adv-1", at=w.coord_a).coordinate == w.coord_a
    assert cx.get("w4a.waiver/adv-1", at=w.coord_a.git_oid).coordinate == w.coord_a

    assert {item.id for item in cx.list(Advisory, at=w.coord_a)} == {"adv-1", "adv-2", "adv-3"}
    assert {row["subject_id"] for row in cx.list("w4a.advisory", at=w.coord_a.git_oid)} == {
        "adv-1",
        "adv-2",
        "adv-3",
    }

    q_hist = cx.query("w4a.advisory", at=w.coord_a)
    assert q_hist.receipt.coordinate == w.coord_a
    assert {row["subject_id"] for row in q_hist.rows} == {"adv-1", "adv-2", "adv-3"}

    sql_hist = cx.sql(
        "SELECT subject_id, value FROM v_w4a_waiver "
        "WHERE predicate = 'w4a.waiver.status' ORDER BY subject_id",
        at=w.coord_a.git_oid,
    )
    assert cx.coordinate == w.coord_b
    assert sql_hist.coordinate == w.coord_a
    assert sql_hist.rows == ({"subject_id": "adv-1", "value": "active"},)

    src_hist_typed = cx.sources.list(at=w.coord_a)
    assert src_hist_typed.git_oid == w.coord_a.git_oid
    assert w.source_id_b not in {item.source.source_id for item in src_hist_typed.items}

    src_hist_oid = cx.sources.list(at=w.coord_a.git_oid)
    assert src_hist_oid.git_oid == w.coord_a.git_oid
    assert w.source_id_b not in {item.source.source_id for item in src_hist_oid.items}

    # Unpinned cx can open independent pinned sessions at both coord_a and coord_b.
    assert cx.at(w.coord_a).get(Waiver, "adv-1").status == "active"
    assert cx.at(w.coord_b).get(Waiver, "adv-1").status == "revoked"


def test_pinned_stub_and_vocabulary_export_plan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """H1: snap.stub(), snap.vocabulary.export(), and snap.vocabulary.plan() stay at pin A."""
    gen = _fresh_playbill_http(tmp_path / "server", monkeypatch, require_independent_approval=False)
    test_client, instance_id, _reviewer_key = next(gen)
    try:
        ws = tmp_path / "ws"
        ws.mkdir()
        http_client = CruxibleClient(base_url="http://testserver")
        http_client._client._client = test_client  # noqa: SLF001
        cx = Cruxible._from_client(
            http_client,
            instance_id=instance_id,
            workspace=ws,
            clock=lambda: datetime(2026, 12, 13, 12, 0, tzinfo=UTC),
        )

        class TicketA(Subject):
            kind: ClassVar[str] = "h1.ticket"
            status: Literal["open", "closed"] | None = None

        class OnlyAtB(Subject):
            kind: ClassVar[str] = "h1.only_at_b"
            label: str | None = None

        with cx.tx(because="Gen A schema and single open ticket") as tx_a:
            tx_a.schema(TicketA)
            tx_a.put(TicketA(id="t-1", status="open"))
        coord_a = cx.refresh().coordinate

        with cx.tx(because="Gen B adds OnlyAtB kind and second open ticket") as tx_b:
            tx_b.schema(OnlyAtB)
            tx_b.put(TicketA(id="t-2", status="open"))
            tx_b.put(OnlyAtB(id="b-1", label="from-b"))
        coord_b = cx.refresh().coordinate
        assert coord_a != coord_b

        snap = cx.at(coord_a)

        # 1. snap.stub() renders vocabulary at A (no OnlyAtB), while live cx.stub() sees OnlyAtB.
        stub_a = snap.stub()
        stub_b = cx.stub()
        assert "h1.ticket" in stub_a
        assert "h1.only_at_b" not in stub_a
        assert "OnlyAtB" not in stub_a
        assert "h1.only_at_b" in stub_b

        # 2. snap.vocabulary.export() writes A's vocabulary (no h1.only_at_b).
        exported_a = snap.vocabulary.export(force=True)
        assert exported_a.based_on.coordinate == coord_a
        vocab_path = ws / ".cruxible" / "vocabulary.yaml"
        raw_a = vocab_path.read_text(encoding="utf-8")
        assert "h1.ticket:" in raw_a
        assert "h1.only_at_b:" not in raw_a

        # Edit A's exported vocabulary to rename "open" -> "active" (triggers claim scan).
        import yaml

        vocab_data = yaml.safe_load(raw_a)
        vocab_data["kinds"]["h1.ticket"]["fields"]["status"]["enum"] = {
            "active": None,
            "closed": None,
            "open": {"becomes": "active"},
        }
        vocab_path.write_text(yaml.safe_dump(vocab_data, sort_keys=False), encoding="utf-8")

        # 3. snap.vocabulary.plan() reads Claims at A (only t-1, NOT t-2 from B) and does not
        #    run live-head preflight against B.
        plan_a = snap.vocabulary.plan()
        assert {c.subject for c in plan_a.claims} == {"h1.ticket/t-1"}
        assert plan_a.preflight.verdict == "not_run"
        assert coord_a.git_oid[:12] in (plan_a.preflight.note or "")

        # Unpinned live cx.vocabulary.plan() still reads live Claims at B (both t-1 and t-2).
        plan_live = cx.vocabulary.plan()
        assert {c.subject for c in plan_live.claims} == {"h1.ticket/t-1", "h1.ticket/t-2"}

        # 4. A vocabulary.yaml exported at B refuses on snap = cx.at(coord_a) with gen-566 error.
        exported_b = cx.vocabulary.export(force=True)
        assert exported_b.based_on.coordinate == coord_b
        with pytest.raises(ValueError) as exc_vocab_plan:
            snap.vocabulary.plan()
        _assert_pinned_conflict(exc_vocab_plan.value, pinned=coord_a, target_token=coord_b.git_oid)
    finally:
        for _ in gen:
            pass


def test_pinned_source_resolution_file_display_source_card_and_drift(
    two_gen_world: _TwoGenWorld,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """H2: snap.file(), _display_file_paths, _source_card, and drift respect pin A."""
    w = two_gen_world
    cx = w.cx
    snap = cx.at(w.coord_a)

    # Export modern cruxible-sources-v1 files.yaml at live head B so only-at-B source_id_b
    # exists on disk in .cruxible/files.yaml while remaining absent at gen A.
    exported_live = cx.sources.export(force=True)
    assert exported_live.coordinate == w.coord_b
    files_yaml = w.workspace / ".cruxible" / "files.yaml"
    assert w.source_id_b in files_yaml.read_text(encoding="utf-8")

    # 1. snap.file() selects gen A source, refuses gen B source by ID and by path.
    selected_a = snap.file(w.source_id_a)
    assert selected_a.source_id == w.source_id_a

    with pytest.raises(SourceSelectionError):
        snap.file(w.source_id_b)
    with pytest.raises(SourceSelectionError):
        snap.file("docs/gamma.md")

    # Live unpinned cx.file() still sees source_id_b.
    assert cx.file(w.source_id_b).source_id == w.source_id_b

    # 2. _display_file_paths() at pin A excludes source_id_b even though files.yaml at B has it.
    display_a = snap._display_file_paths()  # noqa: SLF001
    assert w.source_id_a in display_a
    assert w.source_id_b not in display_a

    # 3. _source_card refuses missing source at A (never falls back to modern files.yaml labeled A)
    #    and never swallows coordinate conflicts.
    with pytest.raises(CoreError):
        snap.get(SourceRef(w.source_id_b, w.coord_a))

    with pytest.raises(ValueError) as exc_src_conflict:
        snap.get(SourceRef(w.source_id_a, w.coord_b))
    _assert_pinned_conflict(
        exc_src_conflict.value, pinned=w.coord_a, target_token=w.coord_b.git_oid
    )

    # 4. backlinks / get(detail="backlinks") drift observation passes at=coord_a.git_oid.
    observed_at_args: list[str | None] = []
    real_list_sources = cx._client.list_sources

    def _spy_list_sources(*args: object, **kwargs: object) -> object:
        observed_at_args.append(kwargs.get("at") if isinstance(kwargs.get("at"), str) else None)
        return real_list_sources(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(cx._client, "list_sources", _spy_list_sources)
    bl = snap.backlinks("w4a.waiver/adv-1")
    assert len(bl.links) == 2
    get_bl = snap.get("w4a.waiver/adv-1", detail="backlinks")
    assert get_bl.coordinate == w.coord_a
    assert observed_at_args, "expected drift observation to call list_sources with pinned at="
    assert all(arg == w.coord_a.git_oid for arg in observed_at_args), observed_at_args


def test_pinned_projection_blocks_sync_and_detach_dry_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """H3: snap.block.sync() and detach(dry_run=True) pass pin A and verify coordinate."""
    from cruxible_core.runtime import host_api

    gen = _fresh_playbill_http(tmp_path / "server", monkeypatch, require_independent_approval=False)
    test_client, instance_id, _reviewer_key = next(gen)
    try:
        ws = tmp_path / "ws"
        ws.mkdir()
        (ws / ".cruxible").mkdir()
        (ws / ".cruxible" / "coverage.json").write_text(
            "{"
            '"tag":"playbill-coverage-workspace-config-v2",'
            '"server_url":"http://testserver",'
            f'"instance_id":"{instance_id}"'
            "}",
            encoding="utf-8",
        )
        host_api.attach_workspace(instance_id, str(ws))
        http_client = CruxibleClient(base_url="http://testserver")
        http_client._client._client = test_client  # noqa: SLF001
        cx = Cruxible._from_client(
            http_client,
            instance_id=instance_id,
            workspace=ws,
            clock=lambda: datetime(2026, 12, 13, 12, 0, tzinfo=UTC),
        )

        with cx.tx(because="Seed H3 schema and live claim at gen A") as tx_a:
            tx_a.schema(Waiver)
            tx_a.put(Waiver(id="w-1", status="active"))
        page = ws / "status.md"
        page.write_text(
            "# Status\n\n"
            "<!-- cruxible:block:w1 -->\n"
            "Waiver w-1 is active.\n"
            "<!-- /cruxible:block:w1 -->\n",
            encoding="utf-8",
        )
        added = cx.sources.add("status.md", because="Register status page")
        assert added.status == "landed"
        cx.sources.export(force=True)
        cx.refresh()
        claim_id_a = cx.get("w4a.waiver/w-1").claims("status")[0].claim
        cx.block.repin(added.source_id, "w1", claims=[claim_id_a])
        coord_a = cx.refresh().coordinate

        # Gen B retires the backing Claim.
        with cx.tx(because="Gen B retires w-1 status claim") as tx_b:
            tx_b.retire(Waiver, "w-1", reason="superseded")
        coord_b = cx.refresh().coordinate
        assert coord_a != coord_b

        snap = cx.at(coord_a)

        # At pin A: backing claim is still current -> sync reports unchanged; detach refuses!
        sync_a = snap.block.sync("status.md")
        assert [item.outcome for item in sync_a.items] == ["unchanged"]
        detach_a = snap.block.detach("status.md", dry_run=True)
        assert [item.outcome for item in detach_a.items] == ["refused"]

        # At live head B: backing claim is retired -> sync is stale, detach would_detach.
        sync_b = cx.block.sync("status.md")
        assert [item.outcome for item in sync_b.items] == ["stale"]
        detach_b = cx.block.detach("status.md", dry_run=True)
        assert [item.outcome for item in detach_b.items] == ["would_detach"]

        # Coordinate mismatch before interpreting results or modifying pages raises ValueError.
        real_check = cx._client.check_projection_blocks

        def _skewed_check(inst: str, *, request: object) -> object:
            res = real_check(inst, request=request)  # type: ignore[arg-type]
            return res.model_copy(update={"coordinate": coord_b})

        monkeypatch.setattr(cx._client, "check_projection_blocks", _skewed_check)
        with pytest.raises(ValueError, match="different requested coordinate"):
            snap.block.sync("status.md")
    finally:
        for _ in gen:
            pass


def test_pinned_accepted_definition_previews_refuse_historical_and_allow_live_head(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """H4: runbook.preview, Line enable/disable/evaluate dry_run, and kits refuse stale pins."""
    from cruxible_client.contracts.authoring.inputs import (
        LineInput,
        ProcedureInput,
        RunbookInput,
    )
    from cruxible_client.contracts.authoring.models import RunbookStepAuthoring
    from cruxible_client.contracts.procedures.authored import ProcedureSpec

    gen = _fresh_playbill_http(tmp_path / "server", monkeypatch, require_independent_approval=False)
    test_client, instance_id, _reviewer_key = next(gen)
    try:
        ws = tmp_path / "ws"
        ws.mkdir()
        http_client = CruxibleClient(base_url="http://testserver")
        http_client._client._client = test_client  # noqa: SLF001
        cx = Cruxible._from_client(
            http_client,
            instance_id=instance_id,
            workspace=ws,
            clock=lambda: datetime(2026, 12, 13, 12, 0, tzinfo=UTC),
        )

        with cx.tx(because="Seed H4 procedure, line, runbook, and schema") as tx_a:
            tx_a.schema(Waiver)
            tx_a.add_definitions(
                ProcedureInput(
                    kind="procedure",
                    spec=ProcedureSpec.model_validate(
                        {
                            "procedure": "h4.proc",
                            "steps": [
                                {
                                    "read": "w",
                                    "claim_type": "w4a.waiver.status",
                                    "subject": "w4a.waiver/w-a",
                                },
                            ],
                            "returns": {
                                "fields": {
                                    "val": {"$ref": "step", "step": "w", "path": ["value"]},
                                }
                            },
                            "output": {"val": "string?"},
                        }
                    ),
                ),
                LineInput(
                    kind="line",
                    name="h4.line",
                    procedure_name="h4.proc",
                    max_authority="observe",
                ),
                RunbookInput(
                    kind="runbook",
                    name="h4.rb",
                    description="Runbook invoking h4.line",
                    steps=(RunbookStepAuthoring(line="h4.line"),),
                ),
            )
        coord_a = cx.refresh().coordinate

        # Advance head to B.
        with cx.tx(because="Advance head to B for H4 test") as tx_b:
            tx_b.put(Waiver(id="w-b", status="active"))
        coord_b = cx.refresh().coordinate
        assert coord_a != coord_b

        snap_a = cx.at(coord_a)

        # On historical pin A (head is B), all live-only definition previews refuse cleanly.
        for fn in (
            lambda: snap_a.runbook("h4.rb").preview(),
            lambda: snap_a.line("h4.line").enable(dry_run=True),
            lambda: snap_a.line("h4.line").disable(dry_run=True),
            lambda: snap_a.line("h4.line").evaluate(dry_run=True),
            lambda: snap_a.kits(),
        ):
            with pytest.raises(ValueError) as exc_live_only:
                fn()
            _assert_pinned_conflict(
                exc_live_only.value, pinned=coord_a, target_token=coord_b.git_oid
            )

        # Operational queues keep their live semantics on a pinned session.
        assert snap_a.inbox().list().rows == ()
        assert snap_a.proposals().entries is not None

        # On a live-head pin (pin == coord_b), previews succeed and conflicting at= refuses.
        snap_b = cx.at(coord_b)
        assert snap_b.runbook("h4.rb").preview().generation_root == coord_b.generation_root
        assert snap_b.line("h4.line").enable(dry_run=True).outcome == "would_enable"
        assert snap_b.line("h4.line").evaluate(dry_run=True).coordinate == coord_b
        assert snap_b.kits().kits == cx.kits().kits

        with pytest.raises(ValueError) as exc_line_at:
            snap_b.line("h4.line").enable(dry_run=True, at=coord_a.git_oid)
        _assert_pinned_conflict(exc_line_at.value, pinned=coord_b, target_token=coord_a.git_oid)
    finally:
        for _ in gen:
            pass


def test_pinned_pipeline_staging_enforces_selector_before_branching(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """H5: Pinned pipeline staging resolves at= against pin A before branching."""
    from cruxible_client.contracts.authoring.inputs import CaptureContractInput
    from cruxible_client.contracts.capture_contract_inputs import CaptureContractInputRecord

    gen = _fresh_playbill_http(tmp_path / "server", monkeypatch, require_independent_approval=False)
    test_client, instance_id, _reviewer_key = next(gen)
    try:
        ws = tmp_path / "ws"
        ws.mkdir()
        http_client = CruxibleClient(base_url="http://testserver")
        http_client._client._client = test_client  # noqa: SLF001
        cx = Cruxible._from_client(
            http_client,
            instance_id=instance_id,
            workspace=ws,
            clock=lambda: datetime(2026, 12, 13, 12, 0, tzinfo=UTC),
        )

        with cx.tx(because="Seed H5 schema and capture contract") as tx_seed:
            tx_seed.schema(Advisory)
            tx_seed.add_definitions(
                CaptureContractInput(
                    kind="capture_contract",
                    capture_contract=CaptureContractInputRecord(
                        name="h5.feed", shape="http_response", grade="observed"
                    ),
                )
            )
        feed = cx.file_input("feed", capture_contract="h5.feed", logical_source="h5.feed", path="f")
        pipe_v1 = cx.pipeline(
            "h5.pipe",
            inputs=[feed],
            outputs=cx.target(Advisory, fields=("status",), role="normative"),
        )
        with cx.tx(because="Stage initial h5.pipe at gen A") as tx_a:
            tx_a.stage(pipe_v1)
        coord_a = cx.refresh().coordinate

        with cx.tx(because="Advance head to B") as tx_b:
            tx_b.put(Advisory(id="adv-h5", status="affected"))
        coord_b = cx.refresh().coordinate

        reducer = tmp_path / "h5_red.py"
        reducer.write_text("def reduce(feed):\n    return []\n", encoding="utf-8")

        # Branch 1: cross-pin target refuses immediately on snap_a.pipeline(...).
        snap_a = cx.at(coord_a)
        with pytest.raises(ValueError) as exc_foreign_target:
            snap_a.pipeline(
                "h5.pipe",
                inputs=[feed],
                outputs=cx.target(Advisory, fields=("status",), role="normative"),
            )
        _assert_pinned_conflict(
            exc_foreign_target.value, pinned=coord_a, target_token=coord_b.git_oid
        )

        # Branch 2: conflicting at=coord_b.git_oid on snap_a.tx refuses immediately
        # BEFORE issuing any B proof read or staging calls.
        pipe_add = snap_a.pipeline(
            "h5.pipe",
            inputs=[feed],
            outputs=snap_a.target(Advisory, fields=("status", "summary"), role="normative"),
        )
        get_calls: list[object] = []
        real_get = cx._client.get

        def _spy_get(inst: str, *, request: object) -> object:
            get_calls.append(request)
            return real_get(inst, request=request)  # type: ignore[arg-type]

        monkeypatch.setattr(cx._client, "get", _spy_get)
        with pytest.raises(ValueError) as exc_stage_conflict:
            with snap_a.tx(
                because="Conflicting pin selector on dry-run stage",
                dry_run=True,
                at=coord_b.git_oid,
            ) as tx_bad:
                tx_bad.stage(pipe_add, code=reducer, fn_name="reduce")
        _assert_pinned_conflict(
            exc_stage_conflict.value, pinned=coord_a, target_token=coord_b.git_oid
        )
        assert get_calls == [], f"expected no proof read before pin conflict refusal: {get_calls}"
    finally:
        for _ in gen:
            pass


def test_pinned_foreign_field_ref_compact_gen_prefix_digests_and_mixed_whole_reads(
    two_gen_world: _TwoGenWorld,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """M1/M2/M3/L1: field ref coords, compact gen, prefix check, digest pins, mixed whole."""
    w = two_gen_world
    snap = w.cx.at(w.coord_a)

    # M1: Foreign typed history field=ClaimTypeRef(..., coord_b) refuses; matching coord_a succeeds.
    hist_ok = snap.get(
        "w4a.waiver/adv-1",
        detail="history",
        field=ClaimTypeRef("w4a.waiver.status", w.coord_a),
    )
    assert hist_ok.coordinate == w.coord_a

    with pytest.raises(ValueError) as exc_field_ref:
        snap.get(
            "w4a.waiver/adv-1",
            detail="history",
            field=ClaimTypeRef("w4a.waiver.status", w.coord_b),
        )
    _assert_pinned_conflict(exc_field_ref.value, pinned=w.coord_a, target_token=w.coord_b.git_oid)

    # M2a: Compact GetCoordinate with matching OID prefix but WRONG generation refuses.
    wrong_gen = GetCoordinate(git_oid=w.coord_a.git_oid[:12], generation=w.gen_b)
    with pytest.raises(ValueError) as exc_wrong_gen:
        snap.get("w4a.waiver/adv-1", at=wrong_gen)
    _assert_pinned_conflict(
        exc_wrong_gen.value,
        pinned=w.coord_a,
        target_token=f"generation {w.gen_b}",
    )

    # M2b: Matching string prefix still passes through daemon prefix resolution (ambiguous refuses).
    real_head = w.cx._client.head

    def _ambiguous_head(inst: str, *, at: object = None) -> object:
        if isinstance(at, str) and len(at) == 12:
            raise CoreError(
                f"cruxible.read.ambiguous_coordinate: prefix {at!r} matches multiple generations"
            )
        return real_head(inst, at=at)  # type: ignore[arg-type]

    monkeypatch.setattr(w.cx._client, "head", _ambiguous_head)
    with pytest.raises(CoreError, match="ambiguous_coordinate"):
        snap.get("w4a.waiver/adv-1", at=w.coord_a.git_oid[:12])
    monkeypatch.setattr(w.cx._client, "head", real_head)

    # M3: Pin carrying coord_a's OID but a tampered semantic_root refuses across read_whole,
    # read_whole_many, sources.list, file, and stub.
    bad_pin = w.coord_a.model_copy(update={"semantic_root": "sha256:" + "0" * 64})
    bad_snap = w.cx.at(bad_pin)
    preview_a = TruncatedText(
        truncated=True,
        preview=w.long_text_a[:120],
        length=len(w.long_text_a),
        read_whole=WholeValueRead(ref=w.long_claim_a, at=w.coord_a.git_oid),
    )
    with pytest.raises(CoreError):
        bad_snap.read_whole(preview_a)
    with pytest.raises(CoreError):
        bad_snap.read_whole_many([preview_a])
    with pytest.raises(CoreError):
        bad_snap.sources.list()
    with pytest.raises(CoreError):
        bad_snap.stub()

    # L1: Mixed previews for the SAME Claim across A and B validate pin BEFORE duplicate grouping,
    # raising the gen-566 pinned-session conflict ValueError instead of WholeValueUnavailable.
    same_claim_at_b = TruncatedText(
        truncated=True,
        preview=w.long_text_a[:120],
        length=len(w.long_text_a),
        read_whole=WholeValueRead(ref=w.long_claim_a, at=w.coord_b.git_oid),
    )
    with pytest.raises(ValueError) as exc_mixed:
        snap.read_whole_many([preview_a, same_claim_at_b])
    _assert_pinned_conflict(exc_mixed.value, pinned=w.coord_a, target_token=w.coord_b.git_oid)


def test_r2_pinned_source_fail_closed_modern_document_and_vocab_export_baseline(
    two_gen_world: _TwoGenWorld,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """R2 H2a/H2b/H1: pinned source resolution fails closed, modern Document mappings cannot
    fabricate historical Source cards, and non-forced pinned vocabulary export refuses foreign
    baselines without reading them."""
    from types import SimpleNamespace

    from cruxible_client.authoring.source_file import (
        SourceFileError,
        resolve_workspace_source_ref,
        resolve_workspace_sources_for_ids,
        resolve_workspace_sources_with_known,
    )

    w = two_gen_world
    ws = tmp_path / "r2_ws"
    (ws / ".cruxible").mkdir(parents=True)
    (ws / "docs").mkdir(parents=True)
    (ws / "docs" / "only_b.md").write_text("only registered at B\n", encoding="utf-8")

    # Modern cruxible-sources-v1 catalog exported at B mapping `only_b` (including a Document id)
    modern_catalog = (
        "tag: cruxible-sources-v1\n"
        f"based_on_git_oid: {w.coord_b.git_oid}\n"
        "sources:\n"
        "  only_b:\n"
        "    kind: workspace\n"
        "    root: default\n"
        "    path: docs/only_b.md\n"
        "    document_id: shared_doc\n"
        "    document_kind: guide\n"
        "    title: Shared Doc\n"
        "    media_type: text/markdown\n"
        "    governance_scope: [waiver.status]\n"
    )
    (ws / ".cruxible" / "files.yaml").write_text(modern_catalog, encoding="utf-8")

    # H2a (1): Registry exception on explicit `at=A` never falls back to modern local catalog
    class _FailingListClient:
        def list_sources(self, *_a: Any, **_kw: Any) -> Any:
            raise RuntimeError("daemon unreachable")

    resolved_map, _known = resolve_workspace_sources_with_known(
        ws, client=_FailingListClient(), instance_id=w.cx._instance_id, at=w.coord_a
    )
    assert "only_b" not in resolved_map
    assert (
        resolve_workspace_sources_for_ids(
            ws,
            ["only_b"],
            client=_FailingListClient(),
            instance_id=w.cx._instance_id,
            at=w.coord_a,
        )
        == {}
    )

    # H2a (2): Keyed lookups validate returned page git_oid against `at=A` and reject B skew
    class _SkewedPageClient:
        def list_sources(self, *_a: Any, **_kw: Any) -> Any:
            return SimpleNamespace(git_oid=w.coord_b.git_oid, items=[], next_cursor=None)

    with pytest.raises(SourceFileError) as exc_skew_ids:
        resolve_workspace_sources_for_ids(
            ws, ["only_b"], client=_SkewedPageClient(), instance_id=w.cx._instance_id, at=w.coord_a
        )
    assert exc_skew_ids.value.error_code == "cruxible.source_file.coordinate_skew"

    with pytest.raises(SourceFileError) as exc_skew_ref:
        resolve_workspace_source_ref(
            ws, "only_b", client=_SkewedPageClient(), instance_id=w.cx._instance_id, at=w.coord_a
        )
    assert exc_skew_ref.value.error_code == "cruxible.source_file.coordinate_skew"

    with pytest.raises(SourceFileError) as exc_skew_all:
        resolve_workspace_sources_with_known(
            ws, client=_SkewedPageClient(), instance_id=w.cx._instance_id, at=w.coord_a
        )
    assert exc_skew_all.value.error_code == "cruxible.source_file.coordinate_skew"

    # H2b: Modern catalog mapping `only_b` -> Document must NOT bypass Source:only_b at A
    cx_ws = Cruxible(
        client=w.cx._client,
        instance_id=w.cx._instance_id,
        workspace=ws,
        access_profile=w.cx._access_profile,
        clock=w.cx._clock,
    )
    snap_a = cx_ws.at(w.coord_a)
    get_targets: list[str] = []
    real_get = snap_a._get

    def _recording_get(target: str, *a: Any, **kw: Any) -> Any:
        get_targets.append(target)
        return real_get(target, *a, **kw)

    monkeypatch.setattr(snap_a, "_get", _recording_get)
    with pytest.raises(CoreError):
        snap_a.get(SourceRef("only_b", w.coord_a))
    assert get_targets == ["Source:only_b"]

    # H1: Non-forced pinned `snap_a.vocabulary.export()` refuses a B-exported vocabulary.yaml
    # BEFORE issuing any accepted-state read at B
    cx_ws.vocabulary.export(force=True)  # writes .cruxible/vocabulary.yaml based on live head B
    orient_ats: list[Any] = []
    real_orient = w.cx._client.orient

    def _recording_orient(instance_id: str, *a: Any, **kw: Any) -> Any:
        orient_ats.append(kw.get("at"))
        return real_orient(instance_id, *a, **kw)

    monkeypatch.setattr(w.cx._client, "orient", _recording_orient)
    with pytest.raises(ValueError) as exc_vocab:
        snap_a.vocabulary.export(force=False)
    _assert_pinned_conflict(exc_vocab.value, pinned=w.coord_a, target_token=w.coord_b.git_oid)
    # Every orient call made before refusal stayed strictly at A (zero reads at B)
    assert orient_ats
    assert all(getattr(seen, "git_oid", seen) == w.coord_a.git_oid for seen in orient_ats), (
        orient_ats
    )


def test_item10_tx_reconcile_reads_pin_coordinate_and_fail_loud(
    two_gen_world: _TwoGenWorld,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item 10: Tx._existing_claims and Tx._resolve_existing_subject_id pin to the Tx read
    coordinate and fail loud on unexpected ReadRefusalError / CruxibleError instead of
    silently caching [] or returning None.
    """
    from cruxible_client.authoring.tx import TxRefusalError
    from cruxible_client.contracts.errors import CruxibleError, ReadRefusalError
    from cruxible_client.contracts.write import CreateKeyPart

    w = two_gen_world

    # 1. Explicit at=coord_a pins BOTH _existing_claims and _resolve_existing_subject_id to coord_a!
    batch_ats: list[Any] = []
    real_batch = w.cx._client.read_claim_batch

    def _spy_batch(instance_id: str, *, request: Any) -> Any:
        batch_ats.append(request.at)
        return real_batch(instance_id, request=request)

    query_ats: list[Any] = []
    real_query = w.cx.query

    def _spy_query(*args: Any, **kwargs: Any) -> Any:
        query_ats.append(kwargs.get("at"))
        return real_query(*args, **kwargs)

    monkeypatch.setattr(w.cx._client, "read_claim_batch", _spy_batch)
    monkeypatch.setattr(w.cx, "query", _spy_query)

    tx_a = w.cx.tx(because="Pinned reconciliation at coord_a", at=w.coord_a, dry_run=True)
    claims_a = tx_a._existing_claims("w4a.advisory", "adv-1")
    status_vals = [c.value for c in claims_a if c.predicate.endswith(".status")]
    assert status_vals == ["affected"]  # coord_a value, NOT coord_b ("resolved")
    assert batch_ats and getattr(batch_ats[-1], "git_oid", batch_ats[-1]) == w.coord_a.git_oid

    # adv-4 only exists at coord_b; querying at coord_a must NOT find it!
    sid_adv4 = tx_a._resolve_existing_subject_id(
        "w4a.advisory",
        None,
        (CreateKeyPart(predicate="w4a.advisory.id", value="adv-4"),),
    )
    assert sid_adv4 is None
    assert query_ats and getattr(query_ats[-1], "git_oid", query_ats[-1]) == w.coord_a.git_oid

    sid_adv1 = tx_a._resolve_existing_subject_id(
        "w4a.advisory",
        None,
        (CreateKeyPart(predicate="w4a.advisory.id", value="adv-1"),),
    )
    assert sid_adv1 == "adv-1"

    # 2. Unexpected ReadRefusalError / CruxibleError MUST fail loud and NEVER poison cache with []!
    tx_err = w.cx.tx(because="Error propagation check", at=w.coord_a, dry_run=True)

    def _deny_batch(*_a: Any, **_kw: Any) -> Any:
        raise ReadRefusalError("cruxible.read.permission_denied", "forbidden")

    monkeypatch.setattr(w.cx._client, "read_claim_batch", _deny_batch)
    with pytest.raises(TxRefusalError) as exc_deny:
        tx_err._existing_claims("w4a.advisory", "adv-1")
    assert exc_deny.value.error_code == "cruxible.read.permission_denied"
    assert "subjects/w4a.advisory/adv-1.json" not in tx_err._existing_claims_cache

    def _boom_batch(*_a: Any, **_kw: Any) -> Any:
        raise CruxibleError("transport down")

    monkeypatch.setattr(w.cx._client, "read_claim_batch", _boom_batch)
    with pytest.raises(CruxibleError, match="transport down"):
        tx_err._existing_claims("w4a.advisory", "adv-1")
    assert "subjects/w4a.advisory/adv-1.json" not in tx_err._existing_claims_cache

    def _deny_query(*_a: Any, **_kw: Any) -> Any:
        raise ReadRefusalError("cruxible.read.permission_denied", "forbidden")

    monkeypatch.setattr(w.cx, "query", _deny_query)
    with pytest.raises(TxRefusalError) as exc_qdeny:
        tx_err._resolve_existing_subject_id(
            "w4a.advisory", None, (CreateKeyPart(predicate="w4a.advisory.id", value="adv-1"),)
        )
    assert exc_qdeny.value.error_code == "cruxible.read.permission_denied"

    def _boom_query(*_a: Any, **_kw: Any) -> Any:
        raise CruxibleError("query transport down")

    monkeypatch.setattr(w.cx, "query", _boom_query)
    with pytest.raises(CruxibleError, match="query transport down"):
        tx_err._resolve_existing_subject_id(
            "w4a.advisory", None, (CreateKeyPart(predicate="w4a.advisory.id", value="adv-1"),)
        )

    # 3. Genuine unknown_kind refusal still resolves cleanly to None (new kind / absent subject).
    def _unknown_kind_query(*_a: Any, **_kw: Any) -> Any:
        raise ReadRefusalError("cruxible.query.unknown_kind", "unknown kind")

    monkeypatch.setattr(w.cx, "query", _unknown_kind_query)
    assert (
        tx_err._resolve_existing_subject_id(
            "w4a.nonexistent",
            None,
            (CreateKeyPart(predicate="w4a.nonexistent.id", value="x"),),
        )
        is None
    )


def test_item12e_tx_commit_after_aborted_with_block_raises_typed_refusal(
    two_gen_world: _TwoGenWorld,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item 12e: Calling tx.commit() after an aborted `with cx.tx(...)` block or failed commit
    raises a clean typed TxRefusalError instead of a bare AssertionError.
    """
    from cruxible_client.authoring.tx import TxRefusalError
    from cruxible_client.contracts.errors import CruxibleError

    w = two_gen_world

    # 1. Aborted `with cx.tx(...)` block -> subsequent tx.commit() raises typed TxRefusalError.
    aborted_tx: Any = None
    with pytest.raises(ValueError, match="user abort"):
        with w.cx.tx(because="Aborted block", dry_run=True) as tx:
            aborted_tx = tx
            raise ValueError("user abort")
    assert aborted_tx is not None
    with pytest.raises(TxRefusalError) as exc_aborted:
        aborted_tx.commit()
    assert exc_aborted.value.error_code == "cruxible.tx.aborted"
    assert exc_aborted.value.repair_line

    # 2. Failed commit -> subsequent tx.commit() raises typed TxRefusalError (never AssertionError).
    failed_tx = w.cx.tx(because="Failing write", dry_run=True)
    failed_tx.update(Advisory, "adv-1", status="clear")
    monkeypatch.setattr(
        w.cx, "_write", lambda _req: (_ for _ in ()).throw(CruxibleError("write boom"))
    )
    with pytest.raises(TxRefusalError):
        failed_tx.commit()
    with pytest.raises(TxRefusalError) as exc_closed:
        failed_tx.commit()
    assert exc_closed.value.error_code == "cruxible.tx.already_closed"

    # 3. Succeeded commit remains idempotent on repeat tx.commit().
    ok_tx = w.cx.tx(because="Empty unchanged commit", dry_run=True)
    r1 = ok_tx.commit()
    r2 = ok_tx.commit()
    assert r1 is r2
    assert r1.status == "unchanged"


def test_r1_tx_put_failure_rolls_back_all_staged_state_atomically(
    two_gen_world: _TwoGenWorld,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Astra R1 #2: a mid-put refusal (e.g. during collection reconciliation) must restore
    all staged changes, labels, docs, and pending refs so a subsequent commit cannot submit
    partial mutations.
    """
    from cruxible_client.authoring.tx import TxRefusalError
    from cruxible_client.contracts.errors import ReadRefusalError

    w = two_gen_world
    tx = w.cx.tx(because="Atomic rollback check on put failure", at=w.coord_a, dry_run=True)

    def _deny_claim_batch(*_a: Any, **_kw: Any) -> Any:
        raise ReadRefusalError("cruxible.read.permission_denied", "forbidden during reconcile")

    monkeypatch.setattr(w.cx._client, "read_claim_batch", _deny_claim_batch)
    with pytest.raises(TxRefusalError) as exc_info:
        tx.put(Advisory(id="adv-1", status="clear", summary="partial", tags=["auth"]))
    assert exc_info.value.error_code == "cruxible.read.permission_denied"
    assert tx._changes == []
    assert tx._docs == []
    assert tx._minted_ref_objects == []
    assert tx._active_labels == set()
    assert tx._created_labels == {}
    assert tx._created_key_labels == {}
    assert tx._existing_label_targets == {}
    assert tx._freshly_created == set()
    assert tx._pending_refs == {}
    assert tx._label_counter == 0

    receipt = tx.commit()
    assert receipt.status == "unchanged"


def test_r1_default_tx_reconciles_single_generation_after_head_moves(
    two_gen_world: _TwoGenWorld,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Astra R1 #3: default cx.tx() (no explicit at=) on a client last at gen A while head
    moved to gen B must read schema, subject query, and existing claims strictly at gen A
    (matching the optimistic write coordinate A) instead of mixing gen A schema with gen B claims.
    """
    from cruxible_client.contracts.write import RetireChange

    w = two_gen_world
    stale_cx = Cruxible._from_client(
        w.cx._client,
        instance_id=w.cx._instance_id,
        workspace=w.workspace,
    )
    # Simulate stale_cx having last observed gen A while daemon head is already at gen B.
    stale_cx._coordinate = w.coord_a

    seen_get_batch_at: list[Any] = []
    seen_query_at: list[Any] = []
    seen_claim_batch_at: list[Any] = []

    orig_get_batch = stale_cx._client.get_batch
    orig_query = stale_cx._client.query
    orig_claim_batch = stale_cx._client.read_claim_batch

    def _spy_get_batch(instance_id: str, *, request: Any, **kw: Any) -> Any:
        seen_get_batch_at.append(request.at)
        return orig_get_batch(instance_id, request=request, **kw)

    def _spy_query(instance_id: str, *, request: Any, **kw: Any) -> Any:
        seen_query_at.append(request.at)
        return orig_query(instance_id, request=request, **kw)

    def _spy_claim_batch(instance_id: str, *, request: Any, **kw: Any) -> Any:
        seen_claim_batch_at.append(request.at)
        return orig_claim_batch(instance_id, request=request, **kw)

    monkeypatch.setattr(stale_cx._client, "get_batch", _spy_get_batch)
    monkeypatch.setattr(stale_cx._client, "query", _spy_query)
    monkeypatch.setattr(stale_cx._client, "read_claim_batch", _spy_claim_batch)

    tx = stale_cx.tx(because="Default tx after head moved A -> B", dry_run=True)
    # Waiver/adv-1 had reviewers=[maint-a, maint-b] at gen A, and only [maint-a] at gen B.
    tx.put(
        Waiver(
            id="adv-1",
            status="active",
            reviewers=[ref(Maintainer, "maint-a")],
        )
    )
    assert seen_get_batch_at and all(
        getattr(at, "git_oid", at) == w.coord_a.git_oid for at in seen_get_batch_at
    ), seen_get_batch_at
    assert seen_query_at and all(
        getattr(at, "git_oid", at) == w.coord_a.git_oid for at in seen_query_at
    ), seen_query_at
    assert seen_claim_batch_at and all(
        getattr(at, "git_oid", at) == w.coord_a.git_oid for at in seen_claim_batch_at
    ), seen_claim_batch_at
    # Reconciling at gen A must see maint-b and stage its retirement (gen B only had maint-a).
    assert any(isinstance(ch, RetireChange) for ch in tx._changes)


def test_stored_coordinate_selectors(
    two_gen_world: _TwoGenWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = two_gen_world
    cx = w.cx
    coord = w.coord_a.model_dump(mode="json")
    short = GetCoordinate(git_oid=w.coord_a.git_oid[:12], generation=w.gen_a)
    for selector in (
        w.coord_a.git_oid,
        coord,
        {"git_oid": w.coord_a.git_oid},
        short,
        short.model_dump(),
    ):
        with cx.at(selector) as historical:
            assert historical.coordinate == w.coord_a
            assert historical.get(Waiver, "adv-1").status == "active"
            assert historical.list(Waiver, at=coord)[0].status == "active"
            with pytest.raises(ValueError, match="pinned"):
                historical.at(w.coord_b.model_dump())
        assert cx.list(Waiver, at=selector)[0].status == "active"
        assert cx.get(Waiver, "adv-1").status == "revoked"
        assert cx.coordinate == w.coord_b

    for invalid in (
        {},
        {"git_oid": ""},
        {"git_oid": w.coord_a.git_oid, "semantic_root": "bad"},
        "bad",
    ):
        with pytest.raises(ValueError, match="git_oid|Git OID|coordinate"):
            cx.at(invalid)
    with pytest.raises(ValueError, match="generation"):
        cx.at(short.model_copy(update={"generation": w.gen_b}))
    with pytest.raises(CoreError):
        cx.at("f" * 40)

    def ambiguous(instance_id: str, *, at: str) -> None:
        assert at == short.git_oid
        raise ValueError("ambiguous Git OID")

    monkeypatch.setattr(cx._client, "head", ambiguous)
    with pytest.raises(ValueError, match="ambiguous"):
        cx.at({"git_oid": short.git_oid})
    with pytest.raises(ValueError, match="ambiguous"):
        cx.list(Waiver, at={"git_oid": short.git_oid})
    assert cx.coordinate == w.coord_b
