"""Functional tests for W3A-1 tx.add_member and tx.remove_member collection edits."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal

import pytest
from fastapi.testclient import TestClient

from cruxible_client import (
    Cruxible,
    CruxibleClient,
    Field,
    Ref,
    Subject,
    TxRefusalError,
    cite,
)
from tests.test_server.conftest import playbill_http  # noqa: F401


class Maintainer(Subject):
    kind: ClassVar[str] = "w3a_cm.maintainer"
    handle: Annotated[str, Field(key=True)]


class Advisory(Subject):
    kind: ClassVar[str] = "w3a_cm.advisory"
    status: Literal["affected", "clear"] | None = None
    tags: list[str] = []
    aliases: Annotated[list[str], Field(list_value=True)] = []


class Waiver(Subject):
    kind: ClassVar[str] = "w3a_cm.waiver"
    status: Literal["active", "revoked"] | None = None
    reviewers: list[Ref[Maintainer]] = []
    labels: Annotated[
        list[str],
        Field(permitted_roles=("normative", "observation"), role="normative"),
    ] = []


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


def test_collection_member_add_remove_preserves_siblings_evidence_and_zero_client_fetches(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
) -> None:
    """End-to-end tx.add_member & tx.remove_member with zero hidden client fetches."""
    client, instance_id, _key = playbill_http
    workspace = tmp_path / "ws"
    cx = _make_sdk(client, instance_id, workspace)
    doc = workspace / "policy.md"
    doc.write_text(
        "Line 1: Alice reviewed waiver adv-1.\n"
        "Line 2: Bob reviewed waiver adv-1.\n"
        "Line 3: Charlie reviewed waiver adv-1.\n",
        encoding="utf-8",
    )

    with cx.tx(because="Define collection member test schema") as tx:
        tx.schema(Maintainer, Advisory, Waiver)
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    # 1. Pending identities from tx.put(...) work for BOTH target and member value in add_member.
    with cx.tx(because="Seed waiver and reviewers with per-member citations") as tx:
        alice = tx.put(Maintainer(handle="alice"))
        bob = tx.put(Maintainer(handle="bob"))
        charlie = tx.put(Maintainer(handle="charlie"))
        waiver = tx.put(Waiver(id="adv-1", status="active"))
        adv_empty = tx.put(Advisory(id="adv-empty", status="clear"))
        assert waiver.pending and alice.pending

        r_add1 = tx.add_member(
            waiver,
            "reviewers",
            alice,
            cite=cite(doc, lines=(1, 1)),
            expect_absent=True,
        )
        r_add2 = tx.add_member(
            waiver,
            "reviewers",
            bob,
            cite=cite(doc, lines=(2, 2)),
        )
        tx.add_member(waiver, "labels", "security", role="normative")
        assert r_add1._model is Waiver and r_add2._model is Waiver  # noqa: SLF001
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    initial_waiver = cx.get(Waiver, "adv-1")
    assert set(initial_waiver.reviewers) == {alice, bob}
    assert initial_waiver.labels == ["security"]
    alice_claim_before = next(
        c for c in initial_waiver.claims("reviewers") if c.value == alice.subject_path
    )
    alice_evidence_before = cx.get(alice_claim_before.claim_id, detail="evidence").value

    # Instrument HTTP transport to prove add_member and remove_member make ZERO client pre-fetches.
    recorded_routes: list[tuple[str, str]] = []
    orig_send = client.send

    def _recording_send(request: Any, *args: Any, **kwargs: Any) -> Any:
        recorded_routes.append((request.method, request.url.path))
        return orig_send(request, *args, **kwargs)

    client.send = _recording_send  # type: ignore[method-assign]

    # 2. Add one member via (Model, id, field, value) + remove one via (typed_ref, field, value)
    # in the same transaction alongside tx.update().
    recorded_routes.clear()
    with cx.tx(because="Rotate reviewer bob -> charlie and add label") as tx:
        tx.add_member(
            Waiver,
            "adv-1",
            "reviewers",
            Ref(Maintainer, "charlie"),
            cite=cite(doc, lines=(3, 3)),
            expect_absent=True,
        )
        tx.remove_member(
            Ref(Waiver, "adv-1"),
            "reviewers",
            Ref(Maintainer, "bob"),
            reason="superseded",
            because="Bob rotated off release duty",
        )
        tx.update(Ref(Waiver, "adv-1"), status="revoked")
    assert tx.receipt is not None and tx.receipt.status == "accepted"
    # Zero hidden Claim/Subject fetches: only optional /sources for cite(doc) and the single /write.
    assert [r for r in recorded_routes if not r[1].endswith("/sources")] == [
        ("POST", f"/api/v1/{instance_id}/write")
    ], recorded_routes

    # Verify Alice's Claim ID, digest, and citation are 100% untouched!
    after_rotate = cx.get(Waiver, "adv-1")
    assert after_rotate.status == "revoked"
    assert set(after_rotate.reviewers) == {alice, charlie}
    alice_claim_after = next(
        c for c in after_rotate.claims("reviewers") if c.value == alice.subject_path
    )
    assert alice_claim_after.claim_id == alice_claim_before.claim_id
    assert alice_claim_after.revision == alice_claim_before.revision
    assert [c.capture_digest for c in alice_claim_after.captures] == [
        c.capture_digest for c in alice_claim_before.captures
    ]
    assert cx.get(alice_claim_after.claim_id, detail="evidence").value == alice_evidence_before

    # 3. Duplicate add semantics:
    # - Repeating the same member with identical evidence is an exact no-op (unchanged).
    # - Repeating with new evidence revises/accumulates onto the existing Claim without duplicating.
    # - expect_absent=True refuses with value_already_present.
    recorded_routes.clear()
    with cx.tx(because="Seed waiver and reviewers with per-member citations") as tx:
        tx.add_member(Ref(Waiver, "adv-1"), "labels", "security", role="normative")
    assert tx.receipt is not None and tx.receipt.status == "unchanged"
    assert recorded_routes == [("POST", f"/api/v1/{instance_id}/write")], recorded_routes

    label_claim_before = cx.get(Waiver, "adv-1").claims("labels")[0].claim_id
    recorded_routes.clear()
    with cx.tx(because="Re-affirm existing label with new rationale") as tx:
        tx.add_member(Ref(Waiver, "adv-1"), "labels", "security", role="normative")
    assert tx.receipt is not None and tx.receipt.status == "accepted"
    assert recorded_routes == [("POST", f"/api/v1/{instance_id}/write")], recorded_routes
    assert cx.get(Waiver, "adv-1").labels == ["security"]
    assert cx.get(Waiver, "adv-1").claims("labels")[0].claim_id == label_claim_before

    with pytest.raises(TxRefusalError) as already_err:
        with cx.tx(because="Strict add refuses duplicate") as tx:
            tx.add_member(
                Ref(Waiver, "adv-1"),
                "labels",
                "security",
                role="normative",
                expect_absent=True,
            )
    assert already_err.value.code == "cruxible.write.value_already_present"

    # 4. Strict removal by default: refuses absent target on non-empty AND empty collections
    # with ZERO hidden client fetches.
    recorded_routes.clear()
    with pytest.raises(TxRefusalError) as absent_err:
        with cx.tx(because="Remove absent reviewer") as tx:
            tx.remove_member(Waiver, "adv-1", "reviewers", Ref(Maintainer, "bob"))
    assert absent_err.value.code == "cruxible.write.value_not_present"
    assert recorded_routes == [("POST", f"/api/v1/{instance_id}/write")], recorded_routes

    recorded_routes.clear()
    with pytest.raises(TxRefusalError) as empty_err:
        with cx.tx(because="Remove from empty collection") as tx:
            tx.remove_member(adv_empty, "tags", "nonexistent")
    assert empty_err.value.code == "cruxible.write.slot_empty"
    assert recorded_routes == [("POST", f"/api/v1/{instance_id}/write")], recorded_routes

    # 5. dry_run=True previews cleanly without mutating accepted state.
    with cx.tx(because="Dry-run add and remove", dry_run=True) as preview:
        preview.add_member(Ref(Waiver, "adv-1"), "labels", "audit-only")
        preview.remove_member(Ref(Waiver, "adv-1"), "reviewers", charlie, reason="was-rescinded")
    assert preview.receipt is not None and preview.receipt.status == "would_accept"
    unchanged = cx.get(Waiver, "adv-1")
    assert unchanged.labels == ["security"]
    assert set(unchanged.reviewers) == {alice, charlie}

    # 6. tx.update(...) still performs explicit whole-collection replacement.
    with cx.tx(because="Whole-collection replacement via tx.update") as tx:
        tx.update(Ref(Waiver, "adv-1"), reviewers=[bob])
    assert tx.receipt is not None and tx.receipt.status == "accepted"
    assert cx.get(Waiver, "adv-1").reviewers == [bob]


def test_collection_member_validation_errors(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
) -> None:
    """Validate field existence, collection cardinality, member type, and pending-ref guards."""
    client, instance_id, _key = playbill_http
    cx = _make_sdk(client, instance_id, tmp_path / "ws")

    with cx.tx(because="Validation checks", dry_run=True) as tx:
        waiver = Ref(Waiver, "adv-1")
        adv = Ref(Advisory, "adv-1")

        # Unknown field
        with pytest.raises(TypeError, match="Waiver has no field 'nope'"):
            tx.add_member(waiver, "nope", "x")
        with pytest.raises(TypeError, match="Waiver has no field 'nope'"):
            tx.remove_member(waiver, "nope", "x")

        # Scalar field refused
        with pytest.raises(TypeError, match="single-valued field"):
            tx.add_member(waiver, "status", "active")
        with pytest.raises(TypeError, match="single-valued field"):
            tx.remove_member(waiver, "status", "active")

        # Single list-valued Claim field (list_value=True) refused
        with pytest.raises(TypeError, match="Field\\(list_value=True\\)"):
            tx.add_member(adv, "aliases", "a1")
        with pytest.raises(TypeError, match="Field\\(list_value=True\\)"):
            tx.remove_member(adv, "aliases", "a1")

        # Wrong member type (list instead of single item, None, wrong primitive, wrong Ref kind)
        with pytest.raises(TypeError, match="single member value"):
            tx.add_member(adv, "tags", ["t1", "t2"])
        with pytest.raises(TypeError, match="cannot be None"):
            tx.add_member(adv, "tags", None)
        with pytest.raises(TypeError, match="expected str"):
            tx.add_member(adv, "tags", 123)
        with pytest.raises(TypeError, match="expected Ref\\[w3a_cm.maintainer\\]"):
            tx.add_member(waiver, "reviewers", Ref(Advisory, "adv-1"))
        with pytest.raises(TypeError, match="expected Ref\\[w3a_cm.maintainer\\]"):
            tx.remove_member(waiver, "reviewers", Ref(Advisory, "adv-1"))

        # Untyped Ref in 3-arg form refused
        with pytest.raises(TypeError, match="requires a typed Ref"):
            tx.add_member(Ref("w3a_cm.waiver", "adv-1"), "labels", "sec")
        with pytest.raises(TypeError, match="requires a typed Ref"):
            tx.remove_member(Ref("w3a_cm.waiver", "adv-1"), "labels", "sec")

        # Mismatched model and Ref in 4-arg form refused
        with pytest.raises(TypeError, match="expected Ref\\[w3a_cm.advisory\\]"):
            tx.add_member(Advisory, waiver, "tags", "x")

        # Pending Ref from tx.put() refused on remove_member (both target and value)
        tx.schema(Maintainer, Advisory, Waiver)
        pending_w = tx.put(Waiver(id="brand-new"))
        pending_m = tx.put(Maintainer(handle="new-person"))
        with pytest.raises(ValueError, match="pending uncommitted"):
            tx.remove_member(pending_w, "labels", "x")
        with pytest.raises(ValueError, match="pending uncommitted"):
            tx.remove_member(waiver, "reviewers", pending_m)
