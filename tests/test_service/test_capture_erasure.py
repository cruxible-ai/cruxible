"""Erasing a Capture's retained body: governed by its contract, previewed, recorded, resurfaced."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from cruxible_client.contracts.capture_erasure import (
    CaptureEraseRefusedError,
    CaptureEraseRequest,
    CaptureEraseResult,
    CaptureErasureRecord,
)
from cruxible_client.contracts.capture_reads import CaptureReadRequest
from cruxible_client.contracts.captures import (
    CAPTURE_COMPONENTS,
    authorize_erasure,
    capture_component_pin,
    capture_contract_path,
    evaluate_capture_contract_law,
)
from cruxible_client.contracts.get_reads import GetRequest
from cruxible_client.contracts.repairs import HandEditRepair, RepairOperation
from cruxible_client.contracts.write import capture_handle
from cruxible_core.errors import ChangeRefusedError
from cruxible_core.evidence import capture_erasures
from cruxible_core.evidence.capture_erasures import CaptureErasureStore
from cruxible_core.server.errors import error_to_response
from cruxible_core.service.change_preview import change_entry, state_change_scope
from cruxible_core.service.discovery.get import service_playbill_get
from cruxible_core.service.evidence.capture_erasure import service_erase_capture
from cruxible_core.service.evidence.capture_reads import service_read_playbill_capture
from tests.core_support._pc_c_support import capture_contract
from tests.support.capture_erasure_world import READ, ErasureWorld, erasure_world, write

BECAUSE = "The scan output printed an API key; rotated, so the bytes must go."


def _erase(
    world: ErasureWorld,
    *,
    dry_run: bool | None = None,
    at: str | None = None,
    capture: str | None = None,
) -> CaptureEraseResult:
    """The facade's own scope around the service: preview by default, commit with ``at``."""

    request = CaptureEraseRequest(
        capture_digest=capture or world.capture, because=BECAUSE, dry_run=dry_run, at=at
    )
    with change_entry(request.dry_run, "irreversible"):
        with state_change_scope(
            dry_run=request.dry_run,
            at=request.at,
            kind="irreversible",
            operation="cruxible.capture.erase",
            describe="erasing",
        ) as change:
            return service_erase_capture(
                world.instance,
                request=request,
                actor_id="owner",
                previewing=change.previewing,
                observe=change.observe,
            )


def _records(world: ErasureWorld) -> list[CaptureErasureRecord]:
    """Every erasure record the journal holds, in order."""

    return [record for _, record in CaptureErasureStore(world.instance).records_after(0, limit=9)]


def _evidence(world: ErasureWorld):  # type: ignore[no-untyped-def]
    result = service_playbill_get(
        world.instance, request=GetRequest(ref=world.claim, detail="evidence"), access=READ
    )
    assert result.evidence is not None
    return result.evidence


@pytest.fixture
def world(tmp_path: Path) -> ErasureWorld:
    return erasure_world(tmp_path)


def test_a_preview_names_what_would_go_and_writes_nothing(world: ErasureWorld) -> None:
    store = world.instance.body_store()

    preview = _erase(world)

    assert preview.status == "would_erase"
    assert preview.erasure.body_digests == (world.body,)
    assert preview.erasure.capture_contract == world.contract.identity.qualified
    from cruxible_client.contracts.claim_handles import short_claim_id

    assert tuple(short_claim_id(c) for c in preview.citing_claims) == (world.claim,)
    assert preview.citing_claim_count == 1
    # The only evidence this Claim has: a commit would leave it bare.
    assert tuple(short_claim_id(c) for c in preview.left_without_evidence) == (world.claim,)
    assert store.verify(world.body)
    assert not CaptureErasureStore(world.instance).root.exists()


def test_a_commit_needs_the_previews_coordinate(world: ErasureWorld) -> None:
    with pytest.raises(ChangeRefusedError) as unconfirmed:
        _erase(world, dry_run=False)
    assert unconfirmed.value.error_code == "cruxible.preview.confirmation_required"
    with pytest.raises(ChangeRefusedError) as wrong:
        _erase(world, dry_run=False, at="0" * 64)
    assert wrong.value.error_code == "cruxible.preview.state_moved"
    assert world.instance.body_store().verify(world.body)


def test_erasing_destroys_the_body_and_keeps_the_envelope_and_a_record(
    world: ErasureWorld,
) -> None:
    preview = _erase(world)

    erased = _erase(world, dry_run=False, at=preview.coordinate.digest)

    store = world.instance.body_store()
    assert erased.status == "erased"
    assert erased.erasure.erased_by == "owner" and erased.erasure.because == BECAUSE
    assert not store._path(world.body).exists()
    assert store.verify(world.capture)  # the envelope, the evidence record, stays
    recorded = CaptureErasureStore(world.instance).for_capture(world.capture)
    assert recorded == erased.erasure
    # Again: nothing new is recorded, and the stale preview no longer commits.
    assert _erase(world).status == "already_erased"
    with pytest.raises(ChangeRefusedError) as moved:
        _erase(world, dry_run=False, at=preview.coordinate.digest)
    assert moved.value.error_code == "cruxible.preview.state_moved"


def test_reads_show_the_evidence_as_erased_and_the_verdict_reads_it_unreplayable(
    world: ErasureWorld,
) -> None:
    before = _evidence(world)
    (cited,) = before.captures
    assert cited.erased is None
    card = service_playbill_get(
        world.instance, request=GetRequest(ref=world.claim), access=READ
    ).card
    verdict = card.verdict  # type: ignore[union-attr]

    _erase(world, dry_run=False, at=_erase(world).coordinate.digest)

    (after,) = _evidence(world).captures
    assert after.erased is not None
    assert (after.erased.by, after.erased.because) == ("owner", BECAUSE)
    assert after.status == cited.status  # admission is unchanged: core does not reinterpret
    card = service_playbill_get(
        world.instance, request=GetRequest(ref=world.claim), access=READ
    ).card
    # The field's own rule (require current replay) reads unreplayable evidence as
    # stale; erasure adds no interpretation of its own.
    assert (verdict, card.verdict) == ("supported", "stale")  # type: ignore[union-attr]
    read = service_read_playbill_capture(
        world.instance, request=CaptureReadRequest(capture_digest=world.capture), access=READ
    )
    assert (read.status, read.reason) == ("unavailable", "body_erased")
    assert read.erasure is not None and read.erasure.because == BECAUSE
    capture_card = service_playbill_get(
        world.instance, request=GetRequest(ref=capture_handle(world.capture)), access=READ
    ).card
    assert capture_card.status == "unavailable"  # type: ignore[union-attr]
    assert capture_card.erased is not None  # type: ignore[union-attr]


def test_a_contract_that_does_not_authorize_erasure_refuses_with_the_repair(
    tmp_path: Path,
) -> None:
    world = erasure_world(tmp_path, erasure=False)

    with pytest.raises(CaptureEraseRefusedError) as refused:
        _erase(world)

    error = refused.value
    assert error.error_code == "cruxible.capture.erasure_prohibited"
    # Public names only: the contract and the served input that opts a new one in,
    # never an internal field path or the rule's pin identifier.
    text = str(error)
    assert world.contract.identity.qualified in text and "erasable: true" in text
    assert "retention_erasure_policy" not in text and "playbill." not in text
    assert isinstance(error.repair, HandEditRepair)
    assert error.repair.hand_edit.target == world.contract.identity.qualified
    assert "cruxible write" in error.repair.hand_edit.required_change
    assert "capture-contract propose" not in error.repair.hand_edit.required_change
    status, body = error_to_response(error)
    assert status == 409 and body.error_code == "cruxible.capture.erasure_prohibited"
    assert body.repair == error.repair
    assert body.context["capture_digest"] == world.capture
    assert body.context["repair_line"] == error.repair_line
    assert world.instance.body_store().verify(world.body)


def test_an_unknown_digest_refuses(world: ErasureWorld) -> None:
    with pytest.raises(CaptureEraseRefusedError) as refused:
        _erase(world, capture="sha256:" + "e" * 64)
    assert refused.value.error_code == "cruxible.capture.erasure_unavailable"
    assert refused.value.repair == RepairOperation(
        operation="cruxible.get", arguments={"ref": "sha256:" + "e" * 64}
    )


def test_authorize_erasure_sets_the_policy_and_the_pin_together() -> None:
    prohibited = capture_contract()
    authorized = authorize_erasure(prohibited)

    policy = authorized.retention_erasure_policy
    assert policy.erasure == "authorized_by_rule"
    (rule,) = (pin for pin in authorized.pins if pin.role == "erasure-rule")
    assert policy.erasure_rule_digest == rule.artifact_digest
    assert CAPTURE_COMPONENTS.resolves(rule)
    # Everything else is the contract as written, and applying it twice is a no-op.
    assert (
        authorized.model_copy(
            update={
                "retention_erasure_policy": prohibited.retention_erasure_policy,
                "pins": prohibited.pins,
            }
        )
        == prohibited
    )
    assert authorize_erasure(authorized) == authorized
    assert (
        evaluate_capture_contract_law(
            authorized, path=capture_contract_path("test.orders-v1"), predecessor=None
        ).verdict
        == "accepted"
    )


def test_a_policy_without_its_pin_refuses_naming_authorize_erasure() -> None:
    rule = capture_component_pin("erasure-rule", "playbill.capture-erasure-authority-v1")
    contract = capture_contract()
    unpinned = contract.model_copy(
        update={
            "retention_erasure_policy": contract.retention_erasure_policy.model_copy(
                update={
                    "erasure": "authorized_by_rule",
                    "erasure_rule_digest": rule.artifact_digest,
                }
            )
        }
    )

    result = evaluate_capture_contract_law(
        unpinned, path=capture_contract_path("test.orders-v1"), predecessor=None
    )

    assert result.verdict == "refused"
    (diagnostic,) = result.diagnostics
    assert diagnostic.code == "cruxible.capture_contract.erasure_rule_unresolved"
    assert "authorize_erasure(contract)" in diagnostic.message


def test_an_interrupted_erase_erased_again_appends_another_record(
    world: ErasureWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cruxible_core.storage.cas import ContentAddressedBodyStore

    preview = _erase(world)
    original = ContentAddressedBodyStore.erase

    def crash(self, digest):  # type: ignore[no-untyped-def]
        raise OSError("power cut")

    monkeypatch.setattr(ContentAddressedBodyStore, "erase", crash)
    with pytest.raises(OSError):
        _erase(world, dry_run=False, at=preview.coordinate.digest)
    first = CaptureErasureStore(world.instance).for_capture(world.capture)
    assert first is not None and world.instance.body_store().verify(world.body)
    monkeypatch.setattr(ContentAddressedBodyStore, "erase", original)

    retried = _erase(world, dry_run=False, at=_erase(world).coordinate.digest)

    assert retried.status == "erased"
    assert _records(world) == [first, retried.erasure]
    assert not world.instance.body_store()._path(world.body).exists()


def test_the_cost_is_the_capture_and_the_claims_citing_it(
    world: ErasureWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Unrelated Claims grow the instance, not the erase.
    for index in range(2, 4):
        assert (
            write(
                world.instance,
                {
                    "op": "set",
                    "subject": f"project.work_item/wi-{index}",
                    "field": "title",
                    "value": f"item {index}",
                },
                because="Unrelated.",
            ).refusal
            is None
        )
    looked_up: list[str] = []
    original = capture_erasures.evidence_captures

    def counting(connection, claim):  # type: ignore[no-untyped-def]
        looked_up.append(claim)
        return original(connection, claim)

    monkeypatch.setattr(capture_erasures, "evidence_captures", counting)

    _erase(world, dry_run=False, at=_erase(world).coordinate.digest)

    from cruxible_client.contracts.claim_handles import short_claim_id

    # One citation lookup per citing Claim, per call (the preview and the commit).
    assert [short_claim_id(item) for item in looked_up] == [f"Claim:{world.claim}"] * 2


def test_the_worker_resurfaces_a_claim_left_bare_and_clears_it_when_rebound(
    world: ErasureWorld,
) -> None:
    from cruxible_core.consumers.next.evidence import erased_claims, evidence_findings
    from tests.support.capture_erasure_world import rebind, rescan
    from tests.test_consumers.test_evidence_availability import NOW, _drain

    instance = world.instance
    _drain(instance, now=NOW)
    _erase(world, dry_run=False, at=_erase(world).coordinate.digest)
    _drain(instance, now=NOW + timedelta(minutes=1))

    from cruxible_client.contracts.claim_handles import short_claim_id

    (bare,) = erased_claims(instance)
    assert short_claim_id(bare.claim_identity) == f"Claim:{world.claim}"
    assert bare.capture_digests == (world.capture,)
    assert evidence_findings(instance) == ()  # an erased body is no damage

    # Re-bound onto a fresh observation: the row follows the Claim away.
    outcome = rebind(instance, world.claim, rescan(world))
    assert outcome.refusal is None, outcome
    _drain(instance, now=NOW + timedelta(minutes=2))
    assert erased_claims(instance) == ()
    (cited,) = _evidence(world).captures
    assert cited.erased is None and cited.capture != capture_handle(world.capture)


def test_a_claim_left_bare_can_still_be_retired(world: ErasureWorld) -> None:
    _erase(world, dry_run=False, at=_erase(world).coordinate.digest)

    # The retirement inherits the erased Capture: it verifies on its envelope and
    # the erasure record, so the Claim is not stranded (compiler revision 35).
    retired = write(world.instance, {"op": "retire", "target": world.claim}, because="Erased.")

    assert retired.refusal is None, retired.refusal


def test_a_claim_left_bare_can_still_be_revised_onto_new_evidence(world: ErasureWorld) -> None:
    from tests.support.capture_erasure_world import cite, rescan

    _erase(world, dry_run=False, at=_erase(world).coordinate.digest)
    fresh = rescan(world)

    # The type accumulates evidence, so the revision inherits the erased Capture too.
    revised = cite(world.instance, fresh, "low")

    assert revised.refusal is None, revised.refusal
    assert revised.changes[0].claim == world.claim
    erased, current = sorted(_evidence(world).captures, key=lambda item: item.erased is None)
    assert erased.erased is not None and current.erased is None


def test_citing_an_erased_capture_anew_still_needs_its_body(world: ErasureWorld) -> None:
    _erase(world, dry_run=False, at=_erase(world).coordinate.digest)

    outcome = write(
        world.instance,
        {
            "op": "set",
            "subject": "project.work_item/wi-2",
            "field": "severity",
            "value": "high",
            "evidence": {"kind": "capture", "capture": world.capture},
        },
        because="Cites the erased scan.",
    )

    assert outcome.refusal is not None


def test_an_erasure_record_that_is_not_the_contracts_own_does_not_verify(
    world: ErasureWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cruxible_core.exhaust.producer_receipts import LocalProducerReceiptResolver

    erased = _erase(world, dry_run=False, at=_erase(world).coordinate.digest).erasure
    forged = erased.model_copy(update={"erasure_rule_digest": "sha256:" + "0" * 64})
    recorded = CaptureErasureStore(world.instance).for_bodies(erased.body_digests)[world.body]
    monkeypatch.setattr(
        LocalProducerReceiptResolver,
        "body_erasures",
        lambda self, bodies: {world.body: recorded.model_copy(update={"record": forged})},
    )

    retired = write(world.instance, {"op": "retire", "target": world.claim}, because="Erased.")

    assert retired.refusal is not None
    assert retired.refusal.code == "cruxible.claim.capture_unverified"


def test_a_body_missing_with_no_erasure_record_stays_a_defect(world: ErasureWorld) -> None:
    # The bytes go from the store (its landing log records it) with no erasure record.
    world.instance.body_store().erase(world.body)

    retired = write(world.instance, {"op": "retire", "target": world.claim}, because="Gone.")

    assert retired.refusal is not None
    assert retired.refusal.code == "cruxible.claim.capture_unverified"
    (cited,) = _evidence(world).captures
    assert cited.erased is None


def _full_recovery(world: ErasureWorld) -> object:
    """Recover from genesis: no checkpoint and no publication, so every generation replays."""

    import shutil

    from cruxible_core.runtime.instance import PlaybillInstance

    instance = world.instance
    before = instance.accepted_coordinate()
    instance.settled_workspace_advertisement()
    shutil.rmtree(instance.root / "projections")
    (instance.root / "projections").mkdir()
    shutil.rmtree(instance._checkpoint_directory(instance.root), ignore_errors=True)
    reopened = PlaybillInstance.open(instance.root, trust_root=instance.trust_root)
    assert reopened.accepted_coordinate() == before
    return reopened


def test_a_history_written_after_an_erasure_recovers_exactly(world: ErasureWorld) -> None:
    from tests.support.capture_erasure_world import cite, rescan

    _erase(world, dry_run=False, at=_erase(world).coordinate.digest)
    revised = cite(world.instance, rescan(world), "low")
    assert revised.refusal is None, revised.refusal
    retired = write(world.instance, {"op": "retire", "target": world.claim}, because="Done.")
    assert retired.refusal is None, retired.refusal
    # A Subject created by its key: its key Claim is covered by the creation, so
    # under revision 10 it is judged with adjudication rule v3.
    created = write(
        world.instance,
        {"op": "set", "subject": "project.work_item/wi-77", "field": "title", "value": "New."},
        because="A new work item.",
    )
    assert created.refusal is None, created.refusal
    from cruxible_client.contracts.claim_types import (
        claim_type_digest,
        claim_type_path,
        parse_claim_type,
    )
    from cruxible_client.contracts.claim_verdicts import (
        claim_adjudication_rule,
        claim_adjudication_rule_digest,
    )

    path = claim_type_path("project.work_item.slug")
    head = world.instance.accepted_coordinate()
    slug = parse_claim_type(world.instance.tree_at(head.git_oid)[path], path=path)
    v3 = claim_adjudication_rule_digest(
        claim_adjudication_rule(
            slug,
            claim_type_digest=claim_type_digest(slug).tagged,
            origin_supports=True,
            origin_replay_exempt=True,
        )
    )
    assert v3 in repr(world.instance.accepted_history()[-1].record)

    # Genesis-rooted replay of every generation, under compiler 35 and Claim law
    # v2 revision 10: the one that first cited the Capture (before its erasure),
    # the revision and the retirement (after it) all reproduce their law evidence.
    _full_recovery(world)


def test_bytes_stored_again_after_an_erasure_do_not_change_a_recorded_verdict(
    world: ErasureWorld,
) -> None:
    from tests.support.capture_erasure_world import cite, rescan

    original = world.instance.body_store().read(world.body, access=READ)
    _erase(world, dry_run=False, at=_erase(world).coordinate.digest)
    revised = cite(world.instance, rescan(world), "low")
    assert revised.refusal is None, revised.refusal
    # The same bytes land again (a body is content-addressed: any Capture of them).
    world.instance.body_store().store(original)
    assert world.instance.body_store().verify(world.body)

    # The revision was judged with the Capture erased; an erasure never enters a
    # verdict, so replay with the bytes back reproduces the same evidence.
    _full_recovery(world)


def test_a_judgment_under_the_erasures_own_head_recovers(world: ErasureWorld) -> None:
    """Erased under head H, then judged against H: the judgment replays exactly."""

    head = world.instance.accepted_coordinate()
    _erase(world, dry_run=False, at=_erase(world).coordinate.digest)
    assert world.instance.accepted_coordinate() == head
    retired = write(world.instance, {"op": "retire", "target": world.claim}, because="Erased.")
    assert retired.refusal is None, retired.refusal
    _full_recovery(world)


def test_erasing_bytes_stored_again_records_another_erasure_and_recovers(
    world: ErasureWorld,
) -> None:
    """A second destruction after the bytes landed again appends a second record."""

    from tests.support.capture_erasure_world import cite, run_source

    original = world.instance.body_store().read(world.body, access=READ)
    _erase(world, dry_run=False, at=_erase(world).coordinate.digest)
    # The same bytes land again, and another Capture observes them.
    world.instance.body_store().store(original)
    again = run_source(world.instance, world.root)
    assert again != world.capture and world.instance.body_store().verify(world.body)
    revised = cite(world.instance, again, "low")
    assert revised.refusal is None, revised.refusal

    second = _erase(world, dry_run=False, at=_erase(world).coordinate.digest)

    assert second.status == "erased"
    first, latest = _records(world)
    assert first.capture_digest == latest.capture_digest == world.capture
    assert latest == second.erasure and first != latest
    assert not world.instance.body_store()._path(world.body).exists()
    # Every generation still replays exactly.
    _full_recovery(world)


def test_get_of_an_erased_capture_no_claim_cites_resolves_to_its_erasure(
    world: ErasureWorld,
) -> None:
    """S5: a handle to an erased, uncited Capture answers its erasure, never not-found."""

    _erase(world, dry_run=False, at=_erase(world).coordinate.digest)
    retired = write(world.instance, {"op": "retire", "target": world.claim}, because="Erased.")
    assert retired.refusal is None, retired.refusal

    for ref in (capture_handle(world.capture), f"Capture:{world.capture}"):
        card = service_playbill_get(world.instance, request=GetRequest(ref=ref), access=READ).card
        assert card.erased is not None, ref  # type: ignore[union-attr]
        assert (card.erased.by, card.erased.because) == ("owner", BECAUSE)  # type: ignore[union-attr]
        assert card.erased.at is not None  # type: ignore[union-attr]


def test_get_of_an_erased_capture_never_cited_resolves_to_its_erasure(
    world: ErasureWorld,
) -> None:
    """S5: an uncited Capture's handle still opens once its body is erased."""

    from tests.support.capture_erasure_world import rescan

    fresh = rescan(world)
    _erase(world, dry_run=False, at=_erase(world, capture=fresh).coordinate.digest, capture=fresh)

    for ref in (capture_handle(fresh), f"Capture:{fresh}"):
        card = service_playbill_get(world.instance, request=GetRequest(ref=ref), access=READ).card
        assert card.erased is not None, ref  # type: ignore[union-attr]
        assert (card.erased.by, card.erased.because) == ("owner", BECAUSE)  # type: ignore[union-attr]


def test_item9_preview_sees_caught_up_erasure_journal_without_writing_disk(
    world: ErasureWorld,
) -> None:
    """Item 9: CaptureErasureStore._locked() keeps caught-up journal rows visible during
    previewing() without creating or modifying erasures.sqlite3 on disk (when missing,
    behind the journal, or on an older schema version).
    """
    import sqlite3

    from cruxible_core.storage.preview_fence import previewing

    erased = _erase(world, dry_run=False, at=_erase(world).coordinate.digest)
    assert erased.erasure is not None
    store = CaptureErasureStore(world.instance)
    assert store.path.is_file()
    hex_prefix = world.capture.removeprefix("sha256:")[:12]

    # Case A: SQLite cache missing on disk during preview -> sees journal rows, leaves disk clean.
    store.path.unlink()
    assert not store.path.exists()
    with previewing():
        rec_a = store.for_capture(world.capture)
        bodies_a = store.for_bodies((world.body,))
        prefix_a = store.captures_with_prefix(hex_prefix, limit=10)
    assert rec_a == erased.erasure
    assert world.body in bodies_a and bodies_a[world.body].record == erased.erasure
    assert prefix_a == (world.capture,)
    assert not store.path.exists()
    assert (
        sorted(p.name for p in store.root.iterdir() if p.name.startswith("erasures.sqlite3")) == []
    )

    # Case B: SQLite cache exists on disk BEHIND the erasure journal -> sees caught-up rows,
    # leaves SQLite bytes untouched on disk.
    assert store.for_capture(world.capture) == erased.erasure
    assert store.path.is_file()
    with sqlite3.connect(store.path) as raw_conn:
        raw_conn.execute("DELETE FROM erasures")
        raw_conn.execute("DELETE FROM erased_bodies")
        raw_conn.execute("UPDATE progress SET sequence=0 WHERE singleton=1")
        raw_conn.commit()
    behind_bytes = store.path.read_bytes()
    with previewing():
        rec_b = store.for_capture(world.capture)
        bodies_b = store.for_bodies((world.body,))
        prefix_b = store.captures_with_prefix(hex_prefix, limit=10)
    assert rec_b == erased.erasure
    assert world.body in bodies_b and bodies_b[world.body].record == erased.erasure
    assert prefix_b == (world.capture,)
    assert store.path.read_bytes() == behind_bytes

    # Case C: SQLite cache on an outdated user_version -> preview catches up in memory
    # without upgrading or mutating the disk file.
    with sqlite3.connect(store.path) as raw_conn:
        raw_conn.execute("PRAGMA user_version=1")
        raw_conn.commit()
    old_ver_bytes = store.path.read_bytes()
    with previewing():
        rec_c = store.for_capture(world.capture)
    assert rec_c == erased.erasure
    assert store.path.read_bytes() == old_ver_bytes

    # Non-preview read still catches up and persists the SQLite projection normally.
    assert store.for_capture(world.capture) == erased.erasure
    with sqlite3.connect(store.path) as raw_conn:
        assert raw_conn.execute("SELECT COUNT(*) FROM erasures").fetchone()[0] == 1


def test_r1_erasure_preview_is_o1_and_creates_no_wal_shm_sidecars(
    world: ErasureWorld,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Astra R1 #1 & #5: preview lookups stay O(1) across 10 vs 1,000 rows without calling
    sqlite3.Connection.backup, and never create -wal/-shm sidecars on closed WAL databases
    (while still reading active uncheckpointed WAL frames without mutating self.root).
    """
    import hashlib
    import sqlite3

    from cruxible_client.contracts.projection import AcceptedCoordinate
    from cruxible_core.evidence import capture_erasures as ce_mod
    from cruxible_core.indexes.resident import close_idle_connections
    from cruxible_core.storage.preview_fence import previewing

    erased = _erase(world, dry_run=False, at=_erase(world).coordinate.digest)
    assert erased.erasure is not None
    store = CaptureErasureStore(world.instance)
    assert store.for_capture(world.capture) == erased.erasure
    assert store.path.is_file()

    def _root_snapshot() -> dict[str, tuple[int, str]]:
        return {
            p.name: (p.stat().st_size, hashlib.sha256(p.read_bytes()).hexdigest())
            for p in sorted(store.root.iterdir())
            if p.is_file()
        }

    # --- Finding #5a: closed WAL-mode erasures.sqlite3 creates ZERO -wal/-shm sidecars ---
    raw_conn = sqlite3.connect(store.path)
    try:
        assert str(raw_conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]).lower() == "wal"
        raw_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        raw_conn.close()
    close_idle_connections()
    assert not Path(f"{store.path}-wal").exists()
    assert not Path(f"{store.path}-shm").exists()
    snap_closed_wal = _root_snapshot()
    with previewing():
        assert store.for_capture(world.capture) == erased.erasure
        assert world.body in store.for_bodies((world.body,))
        assert store.captures_with_prefix(world.capture.removeprefix("sha256:")[:12], limit=5) == (
            world.capture,
        )
    assert _root_snapshot() == snap_closed_wal
    assert not Path(f"{store.path}-wal").exists()
    assert not Path(f"{store.path}-shm").exists()

    # --- Finding #5b: active uncheckpointed WAL frame is visible without mutating store.root ---
    extra_cap = "sha256:" + "ab" * 32
    extra_body = "sha256:" + "cd" * 32
    extra_rec = erased.erasure.model_copy(
        update={
            "capture_digest": extra_cap,
            "body_digests": (extra_body,),
            "because": "uncheckpointed wal row",
        }
    )
    coord_json = AcceptedCoordinate.from_internal(
        world.instance.accepted_coordinate()
    ).model_dump_json()
    wal_writer = sqlite3.connect(store.path)
    try:
        wal_writer.execute("PRAGMA wal_autocheckpoint=0")
        wal_writer.execute(
            "INSERT INTO erasures VALUES (?,?,?,?)",
            (999_999, extra_cap, extra_rec.model_dump_json(), coord_json),
        )
        wal_writer.execute(
            "INSERT INTO erased_bodies VALUES (?,?,?)",
            (extra_body, 999_999, extra_cap),
        )
        wal_writer.execute("INSERT OR REPLACE INTO progress VALUES (1,?)", (999_999,))
        wal_writer.commit()
        assert Path(f"{store.path}-wal").stat().st_size > 0
        snap_active_wal = _root_snapshot()
        with previewing():
            assert store.for_capture(extra_cap) == extra_rec
            assert extra_body in store.for_bodies((extra_body,))
        assert _root_snapshot() == snap_active_wal
    finally:
        wal_writer.execute("DELETE FROM erasures WHERE sequence=999999")
        wal_writer.execute("DELETE FROM erased_bodies WHERE sequence=999999")
        wal_writer.execute("INSERT OR REPLACE INTO progress VALUES (1,1)")
        wal_writer.commit()
        wal_writer.execute("PRAGMA journal_mode=DELETE")
        wal_writer.close()

    # --- Finding #1: two-size O(1) cost check (10 rows vs 1,000 rows, 0 journal delta) ---
    def _seed_rows(total: int) -> tuple[str, str]:
        raw_conn = sqlite3.connect(store.path)
        try:
            existing = int(
                raw_conn.execute("SELECT MAX(sequence) FROM erasures").fetchone()[0] or 1
            )
            last_cap = world.capture
            last_body = world.body
            for seq in range(existing + 1, total + 1):
                cap = f"sha256:{seq:08x}" + "0" * 56
                body = f"sha256:{(seq + 1_000_000):08x}" + "0" * 56
                rec = erased.erasure.model_copy(
                    update={
                        "capture_digest": cap,
                        "body_digests": (body,),
                        "because": f"scale row {seq}",
                    }
                )
                raw_conn.execute(
                    "INSERT INTO erasures VALUES (?,?,?,?)",
                    (seq, cap, rec.model_dump_json(), coord_json),
                )
                raw_conn.execute("INSERT INTO erased_bodies VALUES (?,?,?)", (body, seq, cap))
                last_cap, last_body = cap, body
            raw_conn.execute("INSERT OR REPLACE INTO progress VALUES (1,?)", (total,))
            raw_conn.commit()
        finally:
            raw_conn.close()
        return last_cap, last_body

    def _measure_preview_work(target_cap: str, target_body: str, *, clear_cache: bool) -> int:
        if clear_cache:
            ce_mod._LAST_SYNCED_LOG.clear()  # noqa: SLF001
            close_idle_connections()
        steps = 0
        orig_connect = sqlite3.connect

        class _CountingConnection(sqlite3.Connection):
            def backup(self, *args: Any, **kwargs: Any) -> Any:  # type: ignore[override]
                raise AssertionError("preview must not call sqlite3.Connection.backup")

        def _traced_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
            kwargs.setdefault("factory", _CountingConnection)
            conn = orig_connect(*args, **kwargs)

            def _tick() -> int:
                nonlocal steps
                steps += 1
                return 0

            conn.set_progress_handler(_tick, 1)
            return conn

        with monkeypatch.context() as mp:
            mp.setattr(sqlite3, "connect", _traced_connect)
            with previewing():
                got_cap = store.for_capture(target_cap)
                got_bodies = store.for_bodies((target_body,))
                got_prefix = store.captures_with_prefix(
                    target_cap.removeprefix("sha256:")[:16], limit=5
                )
        assert got_cap is not None and got_cap.capture_digest == target_cap
        assert target_body in got_bodies
        assert target_cap in got_prefix
        return steps

    cap_10, body_10 = _seed_rows(10)
    steps_10_cold = _measure_preview_work(cap_10, body_10, clear_cache=True)
    steps_10_warm = _measure_preview_work(cap_10, body_10, clear_cache=False)

    cap_1000, body_1000 = _seed_rows(1000)
    steps_1000_cold = _measure_preview_work(cap_1000, body_1000, clear_cache=True)
    steps_1000_warm = _measure_preview_work(cap_1000, body_1000, clear_cache=False)

    assert steps_1000_warm <= int(steps_10_warm * 1.5) + 64, (
        f"preview warm VM steps grew: 10={steps_10_warm}, 1000={steps_1000_warm}"
    )
    assert steps_1000_cold <= int(steps_10_cold * 1.5) + 64, (
        f"preview cold VM steps grew: 10={steps_10_cold}, 1000={steps_1000_cold}"
    )


def test_r2_captures_with_prefix_stays_bounded_under_repeated_erasures(
    world: ErasureWorld,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Astra R2 #2: repeated erasure rows for the exact same Capture digest must NOT make
    captures_with_prefix(limit=2) linear in preview or non-preview mode.
    """
    import sqlite3

    from cruxible_client.contracts.projection import AcceptedCoordinate
    from cruxible_core.storage.preview_fence import previewing

    erased = _erase(world, dry_run=False, at=_erase(world).coordinate.digest)
    assert erased.erasure is not None
    store = CaptureErasureStore(world.instance)
    assert store.for_capture(world.capture) == erased.erasure
    coord_json = AcceptedCoordinate.from_internal(
        world.instance.accepted_coordinate()
    ).model_dump_json()

    repeated_cap = "sha256:" + "a" * 64
    second_cap = "sha256:" + "a" * 12 + "b" * 52
    prefix = "a" * 12

    def _seed_repeated(count: int, *, include_second: bool) -> None:
        raw_conn = sqlite3.connect(store.path)
        try:
            raw_conn.execute("DELETE FROM erasures WHERE sequence > 1")
            raw_conn.execute("DELETE FROM erased_bodies WHERE sequence > 1")
            for seq in range(2, count + 2):
                rec = erased.erasure.model_copy(
                    update={"capture_digest": repeated_cap, "because": f"repeat {seq}"}
                )
                raw_conn.execute(
                    "INSERT INTO erasures VALUES (?,?,?,?)",
                    (seq, repeated_cap, rec.model_dump_json(), coord_json),
                )
            max_seq = count + 1
            if include_second:
                max_seq += 1
                rec2 = erased.erasure.model_copy(
                    update={"capture_digest": second_cap, "because": "second distinct"}
                )
                raw_conn.execute(
                    "INSERT INTO erasures VALUES (?,?,?,?)",
                    (max_seq, second_cap, rec2.model_dump_json(), coord_json),
                )
            raw_conn.execute("INSERT OR REPLACE INTO progress VALUES (1,?)", (max_seq,))
            raw_conn.commit()
        finally:
            raw_conn.close()

    def _measure_prefix_steps(*, preview: bool) -> tuple[tuple[str, ...], int]:
        steps = 0
        orig_connect = sqlite3.connect

        def _traced_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
            conn = orig_connect(*args, **kwargs)

            def _tick() -> int:
                nonlocal steps
                steps += 1
                return 0

            conn.set_progress_handler(_tick, 1)
            return conn

        with monkeypatch.context() as mp:
            mp.setattr(sqlite3, "connect", _traced_connect)
            if preview:
                with previewing():
                    res = store.captures_with_prefix(prefix, limit=2)
            else:
                res = store.captures_with_prefix(prefix, limit=2)
        return res, steps

    # Single repeated digest (10 vs 1,000 duplicates): both preview and non-preview stay O(log N)!
    _seed_repeated(10, include_second=False)
    res_p10, steps_p10 = _measure_prefix_steps(preview=True)
    res_n10, steps_n10 = _measure_prefix_steps(preview=False)
    assert res_p10 == res_n10 == (repeated_cap,)

    _seed_repeated(1000, include_second=False)
    res_p1000, steps_p1000 = _measure_prefix_steps(preview=True)
    res_n1000, steps_n1000 = _measure_prefix_steps(preview=False)
    assert res_p1000 == res_n1000 == (repeated_cap,)

    assert steps_p1000 <= int(steps_p10 * 1.5) + 64, (
        f"preview repeated-erasure prefix steps grew: 10={steps_p10}, 1000={steps_p1000}"
    )
    assert steps_n1000 <= int(steps_n10 * 1.5) + 64, (
        f"non-preview repeated-erasure prefix steps grew: 10={steps_n10}, 1000={steps_n1000}"
    )

    # Also verify exact multi-digest results when a second distinct digest follows 1,000 repeats.
    _seed_repeated(1000, include_second=True)
    res_both_p, _ = _measure_prefix_steps(preview=True)
    res_both_n, _ = _measure_prefix_steps(preview=False)
    assert res_both_p == res_both_n == (repeated_cap, second_cap)


def test_uncited_capture_needs_exact_daemon_production(
    world: ErasureWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cruxible_core.exhaust.journal_index import JournalIndex
    from tests.support.capture_erasure_world import rescan

    fresh = rescan(world)
    monkeypatch.setattr(
        JournalIndex, "_open_preview_memory", lambda *a: pytest.fail("copied the journal")
    )
    assert _erase(world, capture=fresh).status == "would_erase"
    monkeypatch.setattr(JournalIndex, "indexed_capture_proof", lambda *a, **kw: ())
    with pytest.raises(CaptureEraseRefusedError) as refused:
        _erase(world, capture=fresh)
    assert refused.value.error_code == "cruxible.capture.erasure_unavailable"
    assert not _records(world)


def test_non_snapshot_capture_cannot_erase_a_document(world: ErasureWorld) -> None:
    from cruxible_client.contracts.documents import (
        DocumentLifecycle,
        DocumentShell,
        document_path,
        render_document,
    )
    from tests.core_support._candidate_support import submit_member_candidate
    from tests.core_support._knowledge_loop_support import accept_proposal

    doc = DocumentShell(
        identity="document:shared-doc",
        document_kind="policy",
        title="Retained record",
        media_type="text/plain",
        body_digest=world.body,
        governance_scope=("project.work_item",),
        lifecycle=DocumentLifecycle(revision=1),
    )
    inspection = submit_member_candidate(
        world.instance,
        members={document_path("shared-doc"): render_document(doc)},
        actor_id="owner",
        proposal_name="shared-doc",
        proposal_family="document",
        timestamp="2026-12-02T12:00:00.000000Z",
    )
    accept_proposal(world.instance, world.owner, inspection)
    with pytest.raises(CaptureEraseRefusedError, match="Document") as refused:
        _erase(world)
    assert refused.value.error_code == "cruxible.capture.erasure_prohibited"
    assert world.instance.body_store().verify(world.body)


def _replay_records() -> list[tuple[str, bytes]]:
    from cruxible_client.contracts.canonical import canonical_bytes
    from cruxible_client.contracts.captures import (
        INPUT_MANIFEST_V2,
        DeriveReducer,
        InputReceiptSetManifest,
        render_derive_reducer,
        render_input_receipt_set_manifest,
    )
    from cruxible_client.contracts.workspace_file import (
        SourceReadManifestEntry,
        render_source_read_manifest_entries,
    )
    from cruxible_core.exhaust.promotions import ExhaustReceiptSetManifestV1
    from cruxible_core.exhaust.records import journal_payload_bytes

    digest = "sha256:" + "a" * 64
    inputs = InputReceiptSetManifest(input_capture_digests=(digest,))
    reads = InputReceiptSetManifest(tag=INPUT_MANIFEST_V2, input_accepted_read_digests=(digest,))
    reducer = DeriveReducer(
        provider_artifact_digest=digest,
        operation_signature_digest=digest,
        implementation_digest=digest,
        input_template_digest=digest,
    )
    entry = SourceReadManifestEntry(relative_path="data/a", bytes_digest=digest, byte_length=1)
    exhaust = ExhaustReceiptSetManifestV1(
        stream_id="test",
        partition_id="main",
        first_sequence=1,
        last_sequence=1,
        record_digests=(digest,),
        payload_digests=(digest,),
    )
    return [
        ("journal payload", journal_payload_bytes({"record": "retained"})),
        ("input receipt-set manifest", render_input_receipt_set_manifest(inputs)),
        ("input receipt-set manifest", render_input_receipt_set_manifest(reads)),
        ("derive reducer", render_derive_reducer(reducer)),
        ("source-read manifest entries", render_source_read_manifest_entries([entry])),
        ("exhaust receipt-set manifest", canonical_bytes(exhaust.model_dump(mode="json"))),
    ]


@pytest.mark.parametrize(
    ("label", "content"),
    [("Capture envelope", None), *_replay_records()],
    ids=["envelope", "journal", "inputs-v1", "inputs-v2", "reducer", "entries", "exhaust"],
)
def test_erasure_preserves_immutable_records(
    world: ErasureWorld, label: str, content: bytes | None
) -> None:
    from tests.support.capture_erasure_world import run_source

    store = world.instance.body_store()
    data = store.read(world.capture, access=READ) if content is None else content
    (world.root / "data/osv-advisory.json").write_bytes(data)
    capture = run_source(world.instance, world.root)
    with pytest.raises(CaptureEraseRefusedError, match=label) as refused:
        _erase(world, capture=capture)
    assert refused.value.error_code == "cruxible.capture.erasure_prohibited"
    assert store.verify(store.digest_bytes(data).tagged)
    assert not _records(world)


def test_immutable_record_prefix_alone_does_not_protect_an_ordinary_body(world: ErasureWorld):
    from cruxible_core.service.evidence.capture_erasure import _protected_record

    store = world.instance.body_store()
    for _, data in _replay_records():
        # A noncanonical spelling and a truncated lookalike share the real prefix.
        for ordinary in (data + b"\n", data[:-1]):
            assert _protected_record(world.instance, store.store(ordinary).digest) is None


def test_erasure_preserves_split_journal_and_compressed_replay_bodies(
    world: ErasureWorld,
) -> None:
    import zlib
    from datetime import timedelta

    from cruxible_client.contracts.canonical import canonical_bytes
    from cruxible_client.contracts.captures import parse_capture_envelope
    from cruxible_core.evidence.claim_reobservations import OBSERVED_CONTENTS_BODY
    from cruxible_core.exhaust.line_inbox import POSTING_ITEMS_BODY
    from cruxible_core.procedures.terminal_dependencies import TERMINAL_ITEM_CHUNK_V2
    from cruxible_core.procedures.terminal_payloads import (
        ADMISSION_LINE_COMMITMENTS_V1_TAG,
        DERIVED_SOURCE_REQUEST_BODY_V2,
    )
    from cruxible_core.service.evidence.capture_erasure import _protected_record
    from tests.test_procedures.test_procedure_source_runs import NOW, _run

    line_commitments = canonical_bytes(
        {
            "acquisition_plan_line": {"sources": []},
            "tag": ADMISSION_LINE_COMMITMENTS_V1_TAG,
        }
    )
    compressed_line_commitments = b"cruxible-z1\n" + zlib.compress(line_commitments, level=6)
    derived_request = canonical_bytes(
        {"request": {"path": "data/a"}, "tag": DERIVED_SOURCE_REQUEST_BODY_V2}
    )
    compressed_derived_request = b"cruxible-z1\n" + zlib.compress(derived_request, level=6)
    # Starts with {"entries": (same prefix as SourceReadManifestEntries) so it
    # must fall through model validation to the tagged-record check.
    terminal_chunk = canonical_bytes({"entries": [["k", "v"]], "tag": TERMINAL_ITEM_CHUNK_V2})
    inbox_body = canonical_bytes({"items": [], "tag": POSTING_ITEMS_BODY})
    reobs_body = canonical_bytes({"contents": [], "tag": OBSERVED_CONTENTS_BODY})
    state_tap_v3 = canonical_bytes(
        {"result_body_digest": "sha256:" + "a" * 64, "tag": "playbill-state-tap-material-v3"}
    )
    legacy_attestation = canonical_bytes({"claim": "c", "tag": "playbill-claim-attestation-v1"})

    store = world.instance.body_store()
    # End-to-end erasure refusal on plain, compressed, and {"entries":...} replay bodies.
    for index, sample in enumerate(
        (line_commitments, compressed_line_commitments, terminal_chunk), start=1
    ):
        (world.root / "data/osv-advisory.json").write_bytes(sample)
        state, _ = _run(
            world.instance,
            world.root,
            evaluation_time=NOW + timedelta(hours=2 * index),
        )
        assert state.status == "succeeded", state.terminal
        capture = state.source_observations[0].capture_digest
        assert capture is not None
        envelope = parse_capture_envelope(store.read(capture, access=READ))
        expected_digest = store.digest_bytes(sample).tagged
        assert envelope.commitment.digest == expected_digest
        with pytest.raises(CaptureEraseRefusedError, match="journal replay body") as refused:
            _erase(world, capture=capture)
        assert refused.value.error_code == "cruxible.capture.erasure_prohibited"
        assert store.verify(expected_digest)
    assert not _records(world)

    for sample in (
        derived_request,
        compressed_derived_request,
        inbox_body,
        reobs_body,
        state_tap_v3,
        legacy_attestation,
    ):
        protected = _protected_record(world.instance, store.store(sample).digest)
        assert protected == "journal replay body"

    # Noncanonical, unknown-tag, corrupt, or trailing-byte compressed payloads stay erasable.
    ordinary_samples = (
        b'{"tag": "' + ADMISSION_LINE_COMMITMENTS_V1_TAG.encode() + b'"}',
        canonical_bytes({"tag": "playbill-user-custom-v1", "value": 1}),
        line_commitments + b"\n",
        b"cruxible-z1\nnot-valid-zlib",
        compressed_line_commitments + b"trailing",
        b"cruxible-z1\n" + zlib.compress(line_commitments + b"\n", level=6),
    )
    for ordinary in ordinary_samples:
        assert _protected_record(world.instance, store.store(ordinary).digest) is None


def test_erasure_respects_provider_ownership(
    world: ErasureWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cruxible_core.service.evidence import capture_erasure

    monkeypatch.setattr(
        capture_erasure,
        "accepted_provider_paths_for_cas_digests",
        lambda instance, head, bodies: {world.body: frozenset({"providers/sample.json"})},
    )
    with pytest.raises(CaptureEraseRefusedError, match="Provider code"):
        _erase(world)
    assert not _records(world)


def test_shared_body_replay_needs_the_verified_captures_own_authority(
    world: ErasureWorld,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cruxible_client.contracts.captures import (
        AcceptedCaptureContract,
        capture_contract_digest,
        parse_capture_envelope,
    )
    from cruxible_client.contracts.claims import _governed_erasures
    from tests.core_support._light_capture_support import file_contract
    from tests.test_procedures.test_procedure_source_runs import world_layout

    def accepted(contract):
        return AcceptedCaptureContract(
            path=capture_contract_path(contract.identity.name),
            contract=contract,
            artifact_digest=capture_contract_digest(contract).tagged,
        )

    authorized = accepted(world_layout(world.contract))
    prohibited = accepted(file_contract(name="test.permanent"))
    contracts = {item.artifact_digest: [item] for item in (authorized, prohibited)}
    envelope = parse_capture_envelope(world.instance.body_store().read(world.capture, access=READ))
    _erase(world, dry_run=False, at=_erase(world).coordinate.digest)
    recorded = CaptureErasureStore(world.instance).for_bodies
    for owner, expected in ((authorized, {world.body}), (prohibited, set())):
        assert (
            _governed_erasures(
                envelope.model_copy(update={"capture_contract_digest": owner.artifact_digest}),
                records=recorded,
                contracts_for_digest=contracts.__getitem__,
                erasure_contract=None,
            )
            == expected
        )

    resolver = world.instance.capture_verification_context()
    actual = recorded((world.body,))[world.body]
    assert resolver.body_erasures((world.body,)) == {world.body: actual}
    wrong = actual.model_copy(
        update={
            "record": actual.record.model_copy(
                update={"capture_contract_digest": prohibited.artifact_digest}
            )
        }
    )
    monkeypatch.setattr(CaptureErasureStore, "for_bodies", lambda *_: {world.body: wrong})
    assert resolver.body_erasures((world.body,)) == {}


def _land_uncited_run_capture(
    world: ErasureWorld,
    *,
    contract_name: str,
    procedure_name: str,
    erasure: bool,
    evaluation_time: Any,
) -> tuple[str, Any]:
    """Accept a second contract + Procedure reading the same file and run it uncited."""
    from cruxible_client.contracts.artifacts import ArtifactIdentity, ArtifactPin
    from cruxible_client.contracts.captures import (
        capture_contract_digest,
        parse_capture_envelope,
        render_capture_contract,
    )
    from cruxible_client.contracts.procedures.artifacts import (
        ProcedureArtifact,
        compute_procedure_definition_digest,
        procedure_path,
        render_procedure,
    )
    from cruxible_client.contracts.procedures.models import CallNode, ProjectNode
    from cruxible_core.service.procedures.procedure_runs import (
        ProcedureRunRequest,
        service_run_playbill_procedure,
    )
    from tests.core_support._candidate_support import submit_member_candidate
    from tests.core_support._knowledge_loop_support import accept_proposal
    from tests.core_support._light_capture_support import file_contract
    from tests.support.capabilities import head_tree, pinned_slot, workspace_file_capability
    from tests.support.procedures import (
        contract_pin,
        named,
        procedure_definition,
        procedure_hard_caps,
        revalidated,
    )
    from tests.test_procedures.test_procedure_source_runs import (
        SOURCE_ALIAS,
        SOURCE_CAPTURE,
        _actor,
        _contracts,
        _Operator,
        _policy,
        _reader,
        _source_request,
        _WorkspaceInvoker,
    )

    extra_contract = file_contract(name=contract_name, erasure=erasure)
    extra_contract_digest = capture_contract_digest(extra_contract).tagged
    input_contract, output_contract = _contracts()
    capture_pin = ArtifactPin(
        role="capture-contract",
        target=extra_contract.identity,
        artifact_digest=extra_contract_digest,
    )
    definition = procedure_definition(
        name=procedure_name,
        description="Read the same advisory file under a second CaptureContract.",
        contract_in=named(contract_pin("contract-in", input_contract)),
        contract_out=named(contract_pin("contract-out", output_contract)),
        slots={"read": pinned_slot(workspace_file_capability(head_tree(world.instance)))},
        nodes=(
            CallNode(
                node_id="read",
                captures={"capture": named(capture_pin)},
                slot="read",
                input=_source_request(world.instance, world.root).model_dump(mode="json"),
                as_=SOURCE_ALIAS,
                next="shape",
            ),
            ProjectNode(
                node_id="shape",
                fields={"severity": f"$steps.{SOURCE_ALIAS}.capture"},
                as_="result",
            ),
        ),
        hard_caps=procedure_hard_caps(preset="source"),
    )
    proc = revalidated(
        ProcedureArtifact(
            identity=ArtifactIdentity(kind="Procedure", name=procedure_name),
            definition=definition,
            definition_digest=compute_procedure_definition_digest(definition).tagged,
            activation_policy="drain",
        )
    )
    inspection = submit_member_candidate(
        world.instance,
        members={
            capture_contract_path(extra_contract.identity.name): render_capture_contract(
                extra_contract
            ),
            procedure_path(procedure_name): render_procedure(proc),
        },
        actor_id="owner",
        proposal_name=f"add-{procedure_name}",
        proposal_family="procedure",
        timestamp="2026-09-12T12:15:00.000000Z",
    )
    accept_proposal(world.instance, world.owner, inspection)
    state = service_run_playbill_procedure(
        world.instance,
        name=procedure_name,
        request=ProcedureRunRequest(
            input={},
            evaluation_time=evaluation_time,
            acquisition={SOURCE_CAPTURE: _policy()},
        ),
        actor_context=_actor(world.instance).model_copy(update={"timestamp": evaluation_time}),
        provider_runtime_operator=_Operator(_WorkspaceInvoker()),  # type: ignore[arg-type]
        workspace_file_reader=_reader(world.instance, world.root),
    )
    assert state.status == "succeeded", state.terminal
    cap_digest = state.source_observations[0].capture_digest
    assert cap_digest is not None
    env = parse_capture_envelope(world.instance.body_store().read(cap_digest, access=READ))
    assert env.commitment.digest == world.body
    return cap_digest, extra_contract


def test_uncited_run_capture_under_prohibiting_contract_blocks_shared_body_erasure(
    world: ErasureWorld,
) -> None:
    """An uncited run Capture sharing a body under a prohibiting contract blocks erasure."""
    from tests.test_procedures.test_procedure_source_runs import NOW

    # Same erasure rule on an uncited run Capture must NOT block erasure preview.
    same_rule_cap, _ = _land_uncited_run_capture(
        world,
        contract_name="test.also-erasable",
        procedure_name="osv-also-erasable",
        erasure=True,
        evaluation_time=NOW + timedelta(minutes=10),
    )
    assert same_rule_cap != world.capture
    assert _erase(world).status == "would_erase"

    # Now land an uncited run Capture under a prohibiting contract sharing the exact same body.
    perm_cap, _perm_contract = _land_uncited_run_capture(
        world,
        contract_name="test.permanent",
        procedure_name="osv-permanent",
        erasure=False,
        evaluation_time=NOW + timedelta(minutes=20),
    )
    assert perm_cap != world.capture
    with world.instance.bind_accepted_projection(world.instance.accepted_coordinate()) as proj:
        cited_row = proj.typed.connection.execute(
            "SELECT 1 FROM captures WHERE capture_digest=?", (perm_cap,)
        ).fetchone()
    assert cited_row is None  # genuinely uncited

    with pytest.raises(CaptureEraseRefusedError) as refused:
        _erase(world)
    assert refused.value.error_code == "cruxible.capture.erasure_prohibited"
    assert world.instance.body_store().verify(world.body)
    assert not _records(world)


def test_already_erased_uncited_capture_does_not_block_erasure(
    world: ErasureWorld,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An already-erased uncited Capture does not block erasing a later Capture of those bytes."""
    from cruxible_client.contracts.captures import capture_contract_digest
    from cruxible_client.contracts.projection import AcceptedCoordinate
    from cruxible_core.service.evidence import capture_erasure as ce_mod
    from tests.test_procedures.test_procedure_source_runs import NOW

    other_cap, other_contract = _land_uncited_run_capture(
        world,
        contract_name="test.other-rule",
        procedure_name="osv-other-rule",
        erasure=True,
        evaluation_time=NOW + timedelta(minutes=10),
    )
    other_contract_digest = capture_contract_digest(other_contract).tagged
    real_rule = ce_mod._erasure_rule

    # Give the other contract a distinct erasure rule so it would block unless already erased.
    def distinct_rule(c: Any) -> str | None:
        if c.identity.name == "test.other-rule":
            return "sha256:" + "d" * 64
        return real_rule(c)

    monkeypatch.setattr(ce_mod, "_erasure_rule", distinct_rule)
    with pytest.raises(CaptureEraseRefusedError) as blocked:
        _erase(world)
    assert blocked.value.error_code == "cruxible.capture.erasure_prohibited"

    # Once other_cap is recorded as already erased for world.body, it must no longer block.
    CaptureErasureStore(world.instance).record(
        CaptureErasureRecord(
            capture_digest=other_cap,
            capture_contract=other_contract.identity.qualified,
            capture_contract_digest=other_contract_digest,
            erasure_rule_digest="sha256:" + "d" * 64,
            body_digests=(world.body,),
            erased_by="owner",
            erased_at=world.instance.recording_clock(),
            because="Already erased earlier.",
        ),
        actor_id="owner",
        coordinate=AcceptedCoordinate.from_internal(world.instance.accepted_coordinate()),
    )
    preview = _erase(world)
    assert preview.status == "would_erase"
    erased = _erase(world, dry_run=False, at=preview.coordinate.digest)
    assert erased.status == "erased"


def test_erasure_fails_closed_when_landed_capture_completeness_unverifiable(
    world: ErasureWorld,
) -> None:
    """Missing or incomplete procedure-run index fails closed instead of erasing blindly."""
    journal_root = (
        world.instance.root / world.instance.descriptor.storage.exhaust / "procedure-runs"
    )
    index_path = journal_root / "event-index.sqlite3"
    assert index_path.is_file()
    assert _erase(world).status == "would_erase"

    # Removing the journal index makes preview unable to establish completeness -> fail closed.
    index_path.unlink()
    for suffix in ("-wal", "-shm"):
        (journal_root / f"event-index.sqlite3{suffix}").unlink(missing_ok=True)
    with pytest.raises(CaptureEraseRefusedError) as refused:
        _erase(world)
    assert refused.value.error_code == "cruxible.capture.erasure_unavailable"
    assert world.instance.body_store().verify(world.body)
    assert not _records(world)


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("damage", ["log", "short_log", "empty_log", "partitions", "journal"])
def test_erasure_refuses_when_run_history_is_lost(
    world: ErasureWorld, damage: str, dry_run: bool
) -> None:
    """A lost journal is not an empty one: what it recorded may still need the bytes."""
    import shutil

    preview = _erase(world)
    assert preview.status == "would_erase"
    journal_root = (
        world.instance.root / world.instance.descriptor.storage.exhaust / "procedure-runs"
    )
    (log,) = journal_root.glob("streams/*/*/records.log")
    if damage == "log":
        log.unlink()
    elif damage == "short_log":
        log.write_bytes(log.read_bytes()[: log.stat().st_size // 2])
    elif damage == "empty_log":
        log.write_bytes(b"")
    elif damage == "partitions":
        shutil.rmtree(log.parent)
    else:
        shutil.rmtree(journal_root)

    with pytest.raises(CaptureEraseRefusedError) as refused:
        _erase(world, dry_run=dry_run, **({} if dry_run else {"at": preview.coordinate.digest}))
    assert refused.value.error_code == "cruxible.capture.erasure_unavailable"
    assert world.instance.body_store().verify(world.body)
    assert not _records(world)


def test_lost_history_check_accepts_empty_and_grown_journals(world: ErasureWorld) -> None:
    """Only missing records refuse: an unused stream and an unindexed append both read."""
    import json

    from cruxible_core.exhaust.backends import LocalJournalBackend
    from cruxible_core.service.discovery.runs import procedure_run_stream
    from cruxible_core.storage.preview_fence import previewing

    journal_root = (
        world.instance.root / world.instance.descriptor.storage.exhaust / "procedure-runs"
    )
    index = LocalJournalBackend(journal_root).index
    stream = procedure_run_stream(world.instance)
    unused = stream.model_copy(update={"stream_id": "unused"})
    landed = index.indexed_landed_capture_payloads(stream, has_records=True)
    assert landed
    assert index.indexed_landed_capture_payloads(unused) == ()

    # An append whose index entry is still pending: a write catches up, a preview refuses.
    (identity,) = journal_root.glob("streams/*/*/identity.json")
    index.mark_dirty(stream, json.loads(identity.read_bytes())["partition_id"])
    with previewing(), pytest.raises(Exception, match="unindexed dirty partitions"):
        index.indexed_landed_capture_payloads(stream, has_records=True)
    assert index.indexed_landed_capture_payloads(stream, has_records=True) == landed
