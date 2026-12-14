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
    pairs: list[list[str]] = []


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

        # Nested list element validation: list[list[str]] validates element types.
        with pytest.raises(TypeError, match="expected str"):
            tx.add_member(adv, "pairs", ["ok", 123])
        with pytest.raises(TypeError, match="got set"):
            tx.add_member(adv, "pairs", {"a", "b"})

        # cite= on remove_member is explicitly refused (never silently discarded!).
        with pytest.raises(TypeError, match="does not accept cite="):
            tx.remove_member(waiver, "labels", "sec", cite="policy.md:1")  # type: ignore[call-overload]


def test_collection_member_nested_list_add_and_remove(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
) -> None:
    """Nested-list collection members (list[list[str]]) add and remove via literal_digest."""
    client, instance_id, _key = playbill_http
    cx = _make_sdk(client, instance_id, tmp_path / "ws")

    with cx.tx(because="Define schema with nested-list collection field") as tx:
        tx.schema(Advisory)
    with cx.tx(because="Seed advisory with two nested-list pair members") as tx:
        adv = tx.put(Advisory(id="adv-nested", status="affected"))
        tx.add_member(adv, "pairs", ["cve", "2026-0001"], expect_absent=True)
        tx.add_member(adv, "pairs", ["ghsa", "xxxx-yyyy"], expect_absent=True)
    assert tx.receipt is not None and tx.receipt.status == "accepted"

    got = cx.get(Advisory, "adv-nested")
    assert sorted(got.pairs) == [["cve", "2026-0001"], ["ghsa", "xxxx-yyyy"]]

    with cx.tx(because="Remove one nested-list pair member") as tx:
        tx.remove_member(Ref(Advisory, "adv-nested"), "pairs", ["cve", "2026-0001"])
    assert tx.receipt is not None and tx.receipt.status == "accepted"
    assert cx.get(Advisory, "adv-nested").pairs == [["ghsa", "xxxx-yyyy"]]


def _install_race_hook(
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
    trigger: Any,
) -> list[bool]:
    """Install a one-shot concurrent writer hook at one of the 4 write-verb stages."""
    from cruxible_core.authoring.coordinator import AuthoringIntentCoordinator
    from cruxible_core.proposals.proposals import ProposalService
    from cruxible_core.service.authoring import documents, write_verbs

    landed: list[bool] = []
    if stage == "before_create":
        real = write_verbs._coordinator  # noqa: SLF001

        def _hook_coord(target: Any, claim_ids: Any, **kwargs: Any) -> Any:
            if not landed:
                landed.append(True)
                trigger()
            return real(target, claim_ids, **kwargs)

        monkeypatch.setattr(write_verbs, "_coordinator", _hook_coord)
    elif stage == "before_submit":
        real_submit = AuthoringIntentCoordinator.submit

        def _hook_submit(self: Any, *args: Any, **kwargs: Any) -> Any:
            if not landed:
                landed.append(True)
                trigger()
            return real_submit(self, *args, **kwargs)

        monkeypatch.setattr(AuthoringIntentCoordinator, "submit", _hook_submit)
    elif stage == "between_preflight_and_admission":
        real_psubmit = ProposalService.submit

        def _hook_psubmit(self: Any, **kwargs: Any) -> Any:
            if not landed and str(kwargs["request"].target_ref).split("/")[-1].startswith(
                "intent-"
            ):
                landed.append(True)
                trigger()
            return real_psubmit(self, **kwargs)

        monkeypatch.setattr(ProposalService, "submit", _hook_psubmit)
    elif stage == "after_admission":
        real_activate = documents.service_activate_playbill_proposal

        def _hook_activate(target: Any, **kwargs: Any) -> Any:
            if not landed:
                landed.append(True)
                trigger()
            return real_activate(target, **kwargs)

        monkeypatch.setattr(documents, "service_activate_playbill_proposal", _hook_activate)
    else:
        raise ValueError(f"unknown stage: {stage}")
    return landed


@pytest.mark.parametrize(
    "stage",
    ["before_create", "before_submit", "between_preflight_and_admission", "after_admission"],
)
@pytest.mark.parametrize("race_kind", ["revise_target", "duplicate_role", "retire_target"])
def test_remove_member_concurrent_target_mutation_refuses_slot_changed(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
    race_kind: str,
) -> None:
    """Two-writer concurrency: target mutation, duplication, or retire refuses slot_changed."""
    client, instance_id, _key = playbill_http
    cx = _make_sdk(client, instance_id, tmp_path / "ws")
    with cx.tx(because="Define schema for concurrency test") as tx:
        tx.schema(Maintainer, Advisory, Waiver)
    with cx.tx(because="Seed waiver with labels") as tx:
        w = tx.put(Waiver(id="adv-race", status="active"))
        tx.add_member(w, "labels", "alpha", role="normative")
        tx.add_member(w, "labels", "beta", role="normative")

    def _concurrent_writer() -> None:
        if race_kind == "revise_target":
            with cx.tx(because="Writer B attaches fresh evidence to alpha") as tx_b:
                tx_b.add_member(Ref(Waiver, "adv-race"), "labels", "alpha", role="normative")
            assert tx_b.receipt is not None and tx_b.receipt.status == "accepted"
        elif race_kind == "duplicate_role":
            with cx.tx(because="Writer B adds competing observation alpha") as tx_b:
                tx_b.add_member(Ref(Waiver, "adv-race"), "labels", "alpha", role="observation")
            assert tx_b.receipt is not None and tx_b.receipt.status == "accepted"
        else:
            with cx.tx(because="Writer B retires alpha first") as tx_b:
                tx_b.remove_member(Ref(Waiver, "adv-race"), "labels", "alpha", reason="superseded")
            assert tx_b.receipt is not None and tx_b.receipt.status == "accepted"

    landed = _install_race_hook(monkeypatch, stage, _concurrent_writer)
    with pytest.raises(TxRefusalError) as exc:
        with cx.tx(because="Writer A retires alpha concurrently") as tx_a:
            tx_a.remove_member(Ref(Waiver, "adv-race"), "labels", "alpha", reason="superseded")
    assert landed
    assert exc.value.code == "cruxible.write.slot_changed"
    got = cx.get(Waiver, "adv-race")
    assert "beta" in got.labels
    if race_kind in {"revise_target", "duplicate_role"}:
        assert "alpha" in got.labels
    else:
        assert "alpha" not in got.labels


@pytest.mark.parametrize(
    "stage",
    ["before_create", "before_submit", "between_preflight_and_admission", "after_admission"],
)
def test_add_member_concurrent_same_value_refuses_while_unrelated_sibling_coexists(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
) -> None:
    """Two-writer concurrency: same-value add refuses while unrelated sibling coexists."""
    client, instance_id, _key = playbill_http
    cx = _make_sdk(client, instance_id, tmp_path / "ws")
    with cx.tx(because="Define schema for add_member concurrency test") as tx:
        tx.schema(Maintainer, Advisory, Waiver)
    with cx.tx(because="Seed waiver with labels") as tx:
        w = tx.put(Waiver(id="adv-add-race", status="active"))
        tx.add_member(w, "labels", "alpha", role="normative")

    # 1. Concurrent writer adds the SAME value "gamma" -> Writer A (expect_absent=True) refuses.
    def _writer_b_same() -> None:
        with cx.tx(because="Writer B adds gamma first") as tx_b:
            tx_b.add_member(Ref(Waiver, "adv-add-race"), "labels", "gamma", role="normative")
        assert tx_b.receipt is not None and tx_b.receipt.status == "accepted"

    landed = _install_race_hook(monkeypatch, stage, _writer_b_same)
    with pytest.raises(TxRefusalError) as exc:
        with cx.tx(because="Writer A adds gamma with expect_absent") as tx_a:
            tx_a.add_member(
                Ref(Waiver, "adv-add-race"),
                "labels",
                "gamma",
                role="normative",
                expect_absent=True,
            )
    assert landed
    assert exc.value.code == "cruxible.write.slot_changed"
    # Only one live Claim for "gamma" exists (zero duplicates).
    gamma_claims = [
        c for c in cx.get(Waiver, "adv-add-race").claims("labels") if c.value == "gamma"
    ]
    assert len(gamma_claims) == 1

    # 2. Concurrent writer adds an UNRELATED sibling "delta" -> Writer A adding "epsilon" succeeds!
    def _writer_b_unrelated() -> None:
        with cx.tx(because="Writer B adds unrelated delta") as tx_b:
            tx_b.add_member(Ref(Waiver, "adv-add-race"), "labels", "delta", role="normative")
        assert tx_b.receipt is not None and tx_b.receipt.status == "accepted"

    landed2 = _install_race_hook(monkeypatch, stage, _writer_b_unrelated)
    with cx.tx(because="Writer A adds epsilon concurrently") as tx_a2:
        tx_a2.add_member(
            Ref(Waiver, "adv-add-race"),
            "labels",
            "epsilon",
            role="normative",
            expect_absent=True,
        )
    assert landed2
    assert tx_a2.receipt is not None and tx_a2.receipt.status == "accepted"
    assert set(cx.get(Waiver, "adv-add-race").labels) == {"alpha", "gamma", "delta", "epsilon"}


@pytest.mark.parametrize("stage", ["before_submit", "between_preflight_and_admission"])
def test_single_valued_value_targeted_retire_preserves_full_slot_pin(
    playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
) -> None:
    """Single-valued slot value-targeted retire keeps full slot pin against contenders."""
    from cruxible_client.contracts.write import RetireChange, SetChange, SlotRef, WriteRequest
    from cruxible_core.runtime import playbill_api

    client, instance_id, _key = playbill_http
    cx = _make_sdk(client, instance_id, tmp_path / "ws")
    with cx.tx(because="Define schema for single-valued slot pin test") as tx:
        tx.schema(Maintainer, Advisory, Waiver)
    with cx.tx(because="Seed single-valued status") as tx:
        tx.put(Waiver(id="adv-single", status="active"))

    def _contend_status() -> None:
        res = playbill_api.playbill_write(
            instance_id,
            request=WriteRequest(
                because="Writer B contends single-valued status",
                changes=(
                    SetChange(
                        subject="w3a_cm.waiver/adv-single",
                        field="status",
                        value="revoked",
                        contend=True,
                    ),
                ),
                surface="sdk",
            ),
        )
        assert res.status == "accepted", res

    landed = _install_race_hook(monkeypatch, stage, _contend_status)
    outcome = playbill_api.playbill_write(
        instance_id,
        request=WriteRequest(
            because="Writer A retires status=active by value",
            changes=(
                RetireChange(
                    target=SlotRef(
                        subject="w3a_cm.waiver/adv-single",
                        field="status",
                        value="active",
                    ),
                ),
            ),
            surface="sdk",
        ),
    )
    assert landed
    assert outcome.status == "refused", outcome
    assert outcome.refusal is not None
    assert outcome.refusal.code == "cruxible.write.slot_changed"
