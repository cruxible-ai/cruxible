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


def test_unrelated_inverse_claim_keeps_o1_dispositions_and_enforces_stale_read_check(
    tmp_path: Path,
) -> None:
    """An unrelated inverse Claim never forces whole-slot dispositions or skips at= checks."""
    from cruxible_client.contracts.artifacts import ArtifactRef
    from cruxible_client.contracts.authoring.models import (
        ChangeSetAuthoringPayload,
        ClaimAuthoringPayload,
    )
    from cruxible_client.contracts.claim_types import (
        ClaimEvidenceFreshness,
        ClaimFreshnessDuration,
        ClaimInverse,
        claim_type_path,
        render_claim_type,
    )
    from cruxible_client.contracts.policies import (
        CAPTURE_CONTRACT_REF_ROLE,
        ClaimEvidenceAdmissionPolicy,
        ClaimEvidenceAdmissionRule,
    )
    from cruxible_client.contracts.write import WriteRequest
    from cruxible_core.authoring.coordinator import AuthoringIntentCoordinator
    from cruxible_core.authoring.preflight import authoring_intent_id_for_proposal_ref
    from cruxible_core.proposals.proposals import ProposalAdmissionRequest
    from cruxible_core.service.authoring.documents import service_activate_playbill_proposal
    from cruxible_core.service.authoring.write_verbs import service_playbill_write
    from tests.core_support._write_support import (
        KIND,
        OWNER,
        REPORTS,
        caller,
        report_evidence,
        seed_write_surface,
    )
    from tests.support.claim_types import claim_type as build_claim_type

    instance = seed_write_surface(tmp_path)[0]
    base = instance.accepted_coordinate()
    tree = instance.tree_at(base.git_oid)
    tags_type = build_claim_type(
        predicate=f"{KIND}.tags",
        allowed_subject_kinds=(KIND,),
        value_type={"type": "string"},
        cardinality="many",
        permitted_roles=("observation",),
        evidence_admission_policy=ClaimEvidenceAdmissionPolicy(
            rules=(
                ClaimEvidenceAdmissionRule(
                    rule_id="source",
                    claim_roles=("observation",),
                    capture_contracts=(
                        ArtifactRef(role=CAPTURE_CONTRACT_REF_ROLE, target=REPORTS.identity),
                    ),
                    admission="direct",
                    subject_binding="exact_claim_subject",
                ),
            )
        ),
        evidence_freshness=ClaimEvidenceFreshness(
            stale_after=ClaimFreshnessDuration(microseconds=30 * 24 * 3_600_000_000)
        ),
        revision_evidence="replace",
        inverse=ClaimInverse.model_validate(
            {"key": {"kind": "object"}, "evidence_rules": ["source"]}
        ),
    )
    tree[claim_type_path(tags_type.predicate)] = render_claim_type(tags_type)
    proposed = instance.proposal_service().submit(
        actor=OWNER,
        request=ProposalAdmissionRequest(
            target_ref="refs/proposals/owner/w3a-inv-o1",
            proposed_base_oid=base.git_oid,
        ),
        candidate_tree=tree,
        timestamp="2026-09-29T11:59:40.000000Z",
    )
    assert proposed.candidate is not None
    assert (
        service_activate_playbill_proposal(
            instance, proposal_id=proposed.admission.proposal_id, activated_by="owner"
        ).status
        == "accepted"
    )

    def _seed_slot(subject_ref: str, count: int) -> None:
        ev = report_evidence(tmp_path, f"seed-{subject_ref}")
        changes: list[dict[str, Any]] = [
            {
                "op": "add",
                "subject": subject_ref,
                "field": "tags",
                "value": f"sib-{i:04d}",
                "evidence": ev,
            }
            for i in range(count)
        ]
        changes.append(
            {
                "op": "add",
                "subject": subject_ref,
                "field": "tags",
                "value": {"none": "unrelated-absent-tag"},
                "evidence": ev,
            }
        )
        out = service_playbill_write(
            instance,
            request=WriteRequest.model_validate(
                {"because": f"Seed {count} siblings + 1 unrelated inverse", "changes": changes}
            ),
            caller=caller(),
        )
        assert out.status == "accepted", (out, out.refusal)

    _seed_slot(f"{KIND}/wi-1", 5)
    _seed_slot(f"{KIND}/wi-2", 200)

    def _add_and_count_dispositions(subject_ref: str, value: str) -> int:
        ev = report_evidence(tmp_path, f"add-{subject_ref}-{value}")
        out = service_playbill_write(
            instance,
            request=WriteRequest.model_validate(
                {
                    "because": f"Add {value} beside unrelated inverse",
                    "accept": "never",
                    "changes": [
                        {
                            "op": "add",
                            "subject": subject_ref,
                            "field": "tags",
                            "value": value,
                            "evidence": ev,
                        }
                    ],
                }
            ),
            caller=caller(),
        )
        assert out.status == "awaiting_approval" and out.proposal is not None, (out, out.refusal)
        admission = instance.proposal_evidence().read_admission(out.proposal.proposal_id)
        intent_id = authoring_intent_id_for_proposal_ref(
            admission.target_ref, actor_id=admission.actor_id
        )
        assert intent_id is not None
        intent = AuthoringIntentCoordinator.for_instance(instance).store.get(
            intent_id, actor_id=admission.actor_id
        )
        assert isinstance(intent.payload, ChangeSetAuthoringPayload)
        claim_members = [m for m in intent.payload.members if isinstance(m, ClaimAuthoringPayload)]
        assert len(claim_members) == 1
        disp_count = len(claim_members[0].existing_claim_dispositions)
        act = service_activate_playbill_proposal(
            instance, proposal_id=out.proposal.proposal_id, activated_by="owner"
        )
        assert act.status == "accepted", act
        return disp_count

    small_disps = _add_and_count_dispositions(f"{KIND}/wi-1", "target-tag")
    large_disps = _add_and_count_dispositions(f"{KIND}/wi-2", "target-tag")
    assert small_disps == 0, (
        f"expected 0 sibling dispositions for 5-sibling slot, got {small_disps}"
    )
    assert large_disps == 0, (
        f"expected 0 sibling dispositions for 200-sibling slot, got {large_disps}"
    )

    # Now verify stale read coordinate check is NEVER bypassed when an unrelated inverse Claim
    # sits in the slot: capture read_at while target-tag is live, retire target-tag, then try
    # a stale add of target-tag at read_at -> MUST refuse cruxible.write.slot_changed!
    read_at_oid = instance.accepted_coordinate().git_oid
    retire_out = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Retire target-tag after read_at",
                "changes": [
                    {
                        "op": "retire",
                        "target": {
                            "subject": f"{KIND}/wi-1",
                            "field": "tags",
                            "value": "target-tag",
                        },
                        "reason": "superseded",
                    }
                ],
            }
        ),
        caller=caller(),
    )
    assert retire_out.status == "accepted", (retire_out, retire_out.refusal)

    stale_add = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Stale add after target-tag retired",
                "at": read_at_oid,
                "changes": [
                    {
                        "op": "add",
                        "subject": f"{KIND}/wi-1",
                        "field": "tags",
                        "value": "target-tag",
                        "evidence": report_evidence(tmp_path, "stale-readd"),
                    }
                ],
            }
        ),
        caller=caller(),
    )
    assert stale_add.status == "refused", stale_add
    assert stale_add.refusal is not None
    assert stale_add.refusal.code == "cruxible.write.slot_changed"


def test_deferred_remove_member_recompile_refuses_target_mutation_and_allows_unrelated_sibling(
    tmp_path: Path,
) -> None:
    """Deferred remove_member recompilation preserves targeted guards across head movement."""
    from cruxible_client.contracts.errors import ProposalStale
    from cruxible_client.contracts.write import WriteRequest
    from cruxible_core.authoring.coordinator import AuthoringIntentCoordinator
    from cruxible_core.proposals.proposals import AuthenticatedActor
    from cruxible_core.service.authoring.documents import service_activate_playbill_proposal
    from cruxible_core.service.authoring.write_verbs import service_playbill_write
    from cruxible_core.service.discovery.query_values import read_live_values
    from cruxible_core.service.proposals.proposals import service_readmit_playbill_proposal
    from tests.core_support._write_support import KIND, caller, report_evidence, seed_write_surface

    instance = seed_write_surface(tmp_path)[0]
    wi1 = f"{KIND}/wi-1"

    def _w(
        *changes: dict[str, Any], accept: str = "if_allowed", because: str = "Recompile guard test."
    ) -> Any:
        out = service_playbill_write(
            instance,
            request=WriteRequest.model_validate(
                {"because": because, "accept": accept, "changes": list(changes)}
            ),
            caller=caller(),
        )
        return out

    # Seed labels with three members (urgent, later, blocked).
    seed = _w(
        {"op": "add", "subject": wi1, "field": "labels", "value": "urgent"},
        {"op": "add", "subject": wi1, "field": "labels", "value": "later"},
        {"op": "add", "subject": wi1, "field": "labels", "value": "blocked"},
    )
    assert seed.status == "accepted", (seed, seed.refusal)

    def _live_labels() -> set[str]:
        vals = read_live_values(
            instance,
            instance.accepted_coordinate(),
            subject_paths=(f"subjects/{wi1}.json",),
            predicates=(f"{KIND}.labels",),
        )
        return {str(v.value) for v in vals}

    # Case A: Deferred remove_member("blocked") succeeds when only an unrelated sibling changes.
    deferred_ok = _w(
        {
            "op": "retire",
            "target": {"subject": wi1, "field": "labels", "value": "blocked"},
            "reason": "superseded",
        },
        accept="never",
    )
    assert deferred_ok.status == "awaiting_approval" and deferred_ok.proposal is not None
    unrelated = _w(
        {
            "op": "retire",
            "target": {"subject": wi1, "field": "labels", "value": "later"},
            "reason": "superseded",
        }
    )
    assert unrelated.status == "accepted", (unrelated, unrelated.refusal)
    act_ok = service_activate_playbill_proposal(
        instance, proposal_id=deferred_ok.proposal.proposal_id, activated_by="owner"
    )
    assert act_ok.status == "accepted", act_ok
    assert _live_labels() == {"urgent"}

    # Re-seed later + blocked for failure-mode checks.
    reseed = _w(
        {"op": "add", "subject": wi1, "field": "labels", "value": "later"},
        {"op": "add", "subject": wi1, "field": "labels", "value": "blocked"},
    )
    assert reseed.status == "accepted"

    # Case B: Concurrent retirement of the targeted member refuses recompilation/activation.
    deferred_retired = _w(
        {
            "op": "retire",
            "target": {"subject": wi1, "field": "labels", "value": "blocked"},
            "reason": "superseded",
        },
        accept="never",
    )
    assert deferred_retired.status == "awaiting_approval" and deferred_retired.proposal is not None
    assert (
        _w(
            {
                "op": "retire",
                "target": {"subject": wi1, "field": "labels", "value": "blocked"},
                "reason": "was-rescinded",
            },
            because="Concurrent writer B retired blocked first.",
        ).status
        == "accepted"
    )
    with pytest.raises(ProposalStale) as exc_ret:
        service_activate_playbill_proposal(
            instance, proposal_id=deferred_retired.proposal.proposal_id, activated_by="owner"
        )
    assert exc_ret.value.reason == "changed_since_base"
    with pytest.raises(ProposalStale) as exc_readmit:
        service_readmit_playbill_proposal(
            instance, proposal_id=deferred_retired.proposal.proposal_id, actor_id="owner"
        )
    assert exc_readmit.value.reason == "changed_since_base"

    # Case C: Concurrent ClaimEvidenceAttachment on target refuses recompilation/activation.
    deferred_att = _w(
        {
            "op": "retire",
            "target": {"subject": wi1, "field": "labels", "value": "later"},
            "reason": "superseded",
        },
        accept="never",
    )
    assert deferred_att.status == "awaiting_approval" and deferred_att.proposal is not None
    # Attach additional evidence to the live "later" Claim (same value + new report capture).
    attach_res = _w(
        {
            "op": "add",
            "subject": wi1,
            "field": "labels",
            "value": "later",
            "evidence": report_evidence(tmp_path, "extra-evidence-for-later"),
        }
    )
    assert attach_res.status == "accepted", (attach_res, attach_res.refusal)
    # Explicit recompilation (readmit) refuses immediately due to live evidence change.
    with pytest.raises(ProposalStale) as exc_att_readmit:
        service_readmit_playbill_proposal(
            instance, proposal_id=deferred_att.proposal.proposal_id, actor_id="owner"
        )
    assert exc_att_readmit.value.reason == "changed_since_base"
    # When a slot change also triggers activation recompilation, activation refuses too.
    assert (
        _w(
            {"op": "add", "subject": wi1, "field": "labels", "value": "other-sibling"},
            because="Move slot so activation enters recompilation.",
        ).status
        == "accepted"
    )
    with pytest.raises(ProposalStale) as exc_att:
        service_activate_playbill_proposal(
            instance, proposal_id=deferred_att.proposal.proposal_id, activated_by="owner"
        )
    assert exc_att.value.reason == "changed_since_base"

    # Case D: Concurrent duplicate Claim with the same value refuses recompilation/activation.
    deferred_dup = _w(
        {
            "op": "retire",
            "target": {"subject": wi1, "field": "labels", "value": "urgent"},
            "reason": "superseded",
        },
        accept="never",
    )
    assert deferred_dup.status == "awaiting_approval" and deferred_dup.proposal is not None
    # Author a second live Claim with the identical value "urgent" in the same slot.
    import base64

    from cruxible_client.contracts.authoring.models import (
        AuthoringClaimStatement,
        AuthoringExistingClaimDisposition,
        ChangeSetAuthoringPayload,
        ClaimAuthoringPayload,
        SelfSourceBody,
    )
    from cruxible_client.contracts.claims import LiteralClaimObject
    from cruxible_client.contracts.semantic import SemanticAddress

    existing_vals = read_live_values(
        instance,
        instance.accepted_coordinate(),
        subject_paths=(f"subjects/{wi1}.json",),
        predicates=(f"{KIND}.labels",),
    )
    disps = tuple(
        AuthoringExistingClaimDisposition(
            claim_id=v.identity.removeprefix("Claim:"),
            disposition="not_tested",
        )
        for v in existing_vals
    )
    coord_auth = AuthoringIntentCoordinator.for_instance(instance)
    actor = AuthenticatedActor(actor_id="owner")
    dup_view = coord_auth.create(
        actor=actor,
        payload=ChangeSetAuthoringPayload(
            rationale="Add competing duplicate Claim for same value",
            members=(
                ClaimAuthoringPayload(
                    statement=AuthoringClaimStatement(
                        subject=SemanticAddress.whole_artifact(f"subjects/{wi1}.json"),
                        predicate=f"{KIND}.labels",
                        object=LiteralClaimObject(value="urgent"),
                        role="observation",
                    ),
                    rationale="Duplicate urgent label",
                    source=SelfSourceBody(
                        content_base64=base64.b64encode(b"duplicate urgent").decode("ascii")
                    ),
                    existing_claim_dispositions=disps,
                ),
            ),
        ),
        canonical_timestamp="2026-09-29T12:15:00.000000Z",
    )
    dup_sub = coord_auth.submit(dup_view.intent.intent_id, actor=actor)
    assert dup_sub.status.proposal_id is not None
    assert (
        service_activate_playbill_proposal(
            instance, proposal_id=dup_sub.status.proposal_id, activated_by="owner"
        ).status
        == "accepted"
    )
    with pytest.raises(ProposalStale) as exc_dup:
        service_activate_playbill_proposal(
            instance, proposal_id=deferred_dup.proposal.proposal_id, activated_by="owner"
        )
    assert exc_dup.value.reason == "changed_since_base"


def test_deferred_add_member_recompile_refuses_same_value_and_allows_unrelated_sibling(
    tmp_path: Path,
) -> None:
    """Deferred add_member recompilation allows unrelated siblings and refuses same-value races."""
    from cruxible_client.contracts.errors import ProposalStale
    from cruxible_client.contracts.write import WriteRequest
    from cruxible_core.service.authoring.documents import service_activate_playbill_proposal
    from cruxible_core.service.authoring.write_verbs import service_playbill_write
    from cruxible_core.service.discovery.query_values import read_live_values
    from tests.core_support._write_support import KIND, caller, seed_write_surface

    instance = seed_write_surface(tmp_path)[0]
    wi1 = f"{KIND}/wi-1"

    def _w(
        *changes: dict[str, Any],
        accept: str = "if_allowed",
        because: str = "Deferred add test.",
    ) -> Any:
        return service_playbill_write(
            instance,
            request=WriteRequest.model_validate(
                {"because": because, "accept": accept, "changes": list(changes)}
            ),
            caller=caller(),
        )

    assert _w({"op": "add", "subject": wi1, "field": "labels", "value": "urgent"}).status == (
        "accepted"
    )

    # Case A: Deferred add("later") succeeds when unrelated sibling "blocked" is concurrently added.
    deferred_ok = _w(
        {"op": "add", "subject": wi1, "field": "labels", "value": "later"},
        accept="never",
    )
    assert deferred_ok.status == "awaiting_approval" and deferred_ok.proposal is not None
    assert _w({"op": "add", "subject": wi1, "field": "labels", "value": "blocked"}).status == (
        "accepted"
    )
    from cruxible_core.service.proposals.proposals import _proposal_result
    from cruxible_core.service.proposals.staleness import stale_paths_at_head

    assert not stale_paths_at_head(
        instance, _proposal_result(instance, deferred_ok.proposal.proposal_id)
    )
    act_ok = service_activate_playbill_proposal(
        instance, proposal_id=deferred_ok.proposal.proposal_id, activated_by="owner"
    )
    assert act_ok.status == "accepted", act_ok
    live = {
        str(v.value)
        for v in read_live_values(
            instance,
            instance.accepted_coordinate(),
            subject_paths=(f"subjects/{wi1}.json",),
            predicates=(f"{KIND}.labels",),
        )
    }
    assert live == {"urgent", "later", "blocked"}

    # Case B: Deferred add("later") after retiring "later" refuses when "later" is re-added first.
    assert (
        _w(
            {
                "op": "retire",
                "target": {"subject": wi1, "field": "labels", "value": "later"},
                "reason": "superseded",
            }
        ).status
        == "accepted"
    )
    deferred_conflict = _w(
        {"op": "add", "subject": wi1, "field": "labels", "value": "later"},
        accept="never",
    )
    assert (
        deferred_conflict.status == "awaiting_approval" and deferred_conflict.proposal is not None
    )
    assert (
        _w(
            {"op": "add", "subject": wi1, "field": "labels", "value": "later"},
            because="Concurrent writer B added later first.",
        ).status
        == "accepted"
    )
    assert stale_paths_at_head(
        instance, _proposal_result(instance, deferred_conflict.proposal.proposal_id)
    )
    with pytest.raises(ProposalStale) as exc_same:
        service_activate_playbill_proposal(
            instance, proposal_id=deferred_conflict.proposal.proposal_id, activated_by="owner"
        )
    assert exc_same.value.reason == "changed_since_base"

    # Case C: targeted_slot_recompile_guard verifies a slot only when every member
    # touching that slot passed value-level verification (not if one member is unverified).
    from cruxible_core.authoring.coordinator import AuthoringIntentCoordinator
    from cruxible_core.authoring.preflight import authoring_intent_id_for_proposal_ref
    from cruxible_core.service.authoring.write_verbs import targeted_slot_recompile_guard

    deferred_two = _w(
        {"op": "add", "subject": wi1, "field": "labels", "value": "coexist-a"},
        {"op": "add", "subject": wi1, "field": "labels", "value": "coexist-b"},
        accept="never",
    )
    assert deferred_two.status == "awaiting_approval" and deferred_two.proposal is not None
    assert (
        _w(
            {"op": "add", "subject": wi1, "field": "labels", "value": "unrelated-sibling"},
            because="Concurrent writer C added an unrelated sibling.",
        ).status
        == "accepted"
    )
    adm = instance.proposal_evidence().read_admission(deferred_two.proposal.proposal_id)
    intent_id = authoring_intent_id_for_proposal_ref(adm.target_ref, actor_id=adm.actor_id)
    assert intent_id is not None
    store = AuthoringIntentCoordinator.for_instance(instance).store
    intent = store.get(intent_id, actor_id=adm.actor_id)
    all_members = tuple(store.coexisting_many_members(intent_id, actor_id=adm.actor_id))
    assert len(all_members) == 2
    full_verified: set[tuple[str, str, str | None]] = set()
    stale_full, _ = targeted_slot_recompile_guard(
        instance,
        intent=intent,
        base=instance.coordinate_for_oid(intent.base_coordinate.git_oid),
        head=instance.accepted_coordinate(),
        coexisting_many_members=frozenset(all_members),
        verified_slots=full_verified,
    )
    assert stale_full is None
    assert full_verified == {(f"subjects/{wi1}.json", f"{KIND}.labels", None)}
    partial_verified: set[tuple[str, str, str | None]] = set()
    stale_detail, _ = targeted_slot_recompile_guard(
        instance,
        intent=intent,
        base=instance.coordinate_for_oid(intent.base_coordinate.git_oid),
        head=instance.accepted_coordinate(),
        coexisting_many_members=frozenset((all_members[0],)),
        verified_slots=partial_verified,
    )
    assert stale_detail is None
    assert partial_verified == set()
