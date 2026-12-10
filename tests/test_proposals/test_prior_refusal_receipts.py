"""Neutral resurfacing of earlier refusals of the same statement on the same evidence.

A proposed Claim whose statement and cited Captures match a Claim retired (any
reason) or a Claim of a proposal a reviewer rejected carries a typed receipt of
that decision, exactly as recorded. Nothing refuses it; new evidence matches
nothing; the lookup is keyed, so its work does not grow with history.
"""

from __future__ import annotations

import sqlite3
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from cruxible_client.contracts.authoring.models import (
    AuthoringClaimStatement,
    ChangeSetAuthoringPayload,
    ClaimAuthoringPayload,
    ClaimDependencyDrafts,
    ExistingCaptureCitationSource,
)
from cruxible_client.contracts.claims import LiteralClaimObject, claim_path
from cruxible_client.contracts.semantic import ContentSpan
from cruxible_core.authoring.coordinator import AuthoringIntentCoordinator
from cruxible_core.proposals.proposals import AuthenticatedActor
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.service.discovery.next import _prior_refusal_detail
from cruxible_core.service.proposals.proposals import (
    service_reject_playbill_proposal,
    service_withdraw_playbill_proposal,
)
from cruxible_core.service.proposals.review import (
    render_playbill_proposal_review_pointer,
    service_review_playbill_proposal,
)
from cruxible_core.storage.cas import BodyAccessContext, ContentAddressedBodyStore
from tests.core_support._claim_authoring_support import (
    DirectForeignSourceSelection,
    service_propose_playbill_claim,
)
from tests.core_support._knowledge_loop_support import (
    PREDICATE,
    TIMESTAMP,
    activate,
    authoring,
    seed_claims,
    subject_address,
    subject_shell,
)
from tests.core_support._retirement_support import activate_submitted, retirement_member

SOURCE_ID = "fixture.work-items"
REJECTED_AT = "2026-08-16T20:30:00.000000Z"
RETIRED_AT = "2026-08-16T20:40:00.000000Z"
LATER = "2026-08-16T20:50:00.000000Z"
ACCESS = BodyAccessContext(principal_id="reviewer", can_read_body=True)
TIMESTAMP_AT = datetime(2026, 8, 16, 21, 0, tzinfo=UTC)


def _propose(
    instance: PlaybillInstance,
    subject_id: str,
    value: str,
    *,
    body: bytes,
    rationale: str,
    actor_id: str = "owner",
    timestamp: str = TIMESTAMP,
) -> Any:
    stored = instance.body_store().store(body)
    return service_propose_playbill_claim(
        instance,
        authoring=authoring(subject_id, value, with_claim_type=False).model_copy(
            update={
                "rationale": rationale,
                "source_selection": DirectForeignSourceSelection(
                    logical_source_identity=SOURCE_ID,
                    span=ContentSpan(
                        content_digest=stored.digest, start_byte=0, end_byte=len(body)
                    ),
                ),
            }
        ),
        actor_id=actor_id,
        proposal_name=f"{subject_id}-{value}",
        timestamp=timestamp,
    )


class _Cited:
    """A proposal citing an existing Capture, shaped like the fixture's proposals."""

    def __init__(self, proposal_id: str, claim_path: str) -> None:
        self.proposal_id = proposal_id
        self.claim_path = claim_path


def _cite(
    instance: PlaybillInstance,
    subject_id: str,
    value: str,
    *,
    capture_digest: str,
    rationale: str,
    timestamp: str = LATER,
    with_subject: bool = False,
) -> _Cited:
    """Propose one Claim citing an already retained Capture: the same evidence again."""

    coordinator = AuthoringIntentCoordinator.for_instance(instance)
    actor = AuthenticatedActor(actor_id="owner")
    created = coordinator.create(
        actor=actor,
        payload=ChangeSetAuthoringPayload(
            members=(
                ClaimAuthoringPayload(
                    statement=AuthoringClaimStatement(
                        subject=subject_address(subject_id),
                        predicate=PREDICATE,
                        object=LiteralClaimObject(value=value),
                        role="observation",
                    ),
                    rationale=rationale,
                    source=ExistingCaptureCitationSource(capture_digest=capture_digest),
                    citation_role="evidence",
                    dependency_drafts=ClaimDependencyDrafts(
                        subject=subject_shell(subject_id) if with_subject else None
                    ),
                ),
            ),
            rationale=rationale,
        ),
        canonical_timestamp=timestamp,
    )
    submitted = coordinator.submit(created.intent.intent_id, actor=actor)
    proposal_id = submitted.status.proposal_id
    assert proposal_id is not None, submitted.intent.last_preflight
    evidence = instance.proposal_evidence()
    candidate = evidence.read_candidate(evidence.read_evaluation(proposal_id).candidate_digest)  # type: ignore[arg-type]
    (path,) = [item.path for item in candidate.members if item.artifact_kind == "claim"]
    return _Cited(proposal_id, path)


def _proposal_id(proposed: Any) -> str:
    if isinstance(proposed, _Cited):
        return proposed.proposal_id
    return str(proposed.proposal.proposal.admission.proposal_id)


def _receipts(instance: PlaybillInstance, proposed: Any) -> tuple[Any, ...]:
    review = service_review_playbill_proposal(
        instance, proposal_id=_proposal_id(proposed), access=ACCESS, detail=True
    )
    (member,) = [item for item in review.members if item.path == proposed.claim_path]
    return member.prior_refusals


def _reject(instance: PlaybillInstance, proposed: Any, reason: str) -> None:
    result = service_reject_playbill_proposal(
        instance,
        proposal_id=_proposal_id(proposed),
        actor_id="reviewer",
        reason=reason,
        rejected_at=REJECTED_AT,
    )
    assert result.status == "rejected"


def _claim_id(proposed: Any) -> str:
    return str(proposed.claim_path.rsplit("/", 1)[1].removesuffix(".json"))


def _retire(instance: PlaybillInstance, owner: Any, claim_id: str, reason: str) -> str:
    """Retire one accepted Claim with a recorded rationale; return the retiring proposal."""

    coordinator = AuthoringIntentCoordinator.for_instance(instance)
    actor = AuthenticatedActor(actor_id="owner")
    created = coordinator.create(
        actor=actor,
        payload=ChangeSetAuthoringPayload(
            members=(retirement_member(instance, claim_id, reason=reason),),  # type: ignore[arg-type]
            rationale="The upstream feed misreported this item.",
        ),
        canonical_timestamp=RETIRED_AT,
    )
    retired = coordinator.submit(created.intent.intent_id, actor=actor)
    activate_submitted(instance, owner, retired)
    assert retired.status.proposal_id is not None
    return retired.status.proposal_id


def test_a_rejected_statement_on_the_same_evidence_resurfaces_neutrally(tmp_path: Path) -> None:
    instance, _owner = seed_claims(tmp_path)
    first = _propose(
        instance, "wi-44", "ready", body=b"status: ready (44)", rationale="First read."
    )
    _reject(instance, first, "the feed was stale that day")
    record = instance.proposal_evidence().read_withdrawal(_proposal_id(first))
    assert record is not None and record.kind == "rejected"
    (refused,) = record.refused_claims
    assert refused.path == first.claim_path

    again = _cite(
        instance,
        "wi-44",
        "ready",
        capture_digest=first.capture_digest,
        rationale="Read again.",
        with_subject=True,
    )

    (receipt,) = _receipts(instance, again)
    assert receipt.kind == "proposal_rejected"
    assert receipt.proposal_id == _proposal_id(first)
    assert receipt.claim_id == _claim_id(first)
    assert (receipt.decided_by, receipt.decided_at) == ("reviewer", REJECTED_AT)
    assert receipt.rationale == "the feed was stale that day"
    assert receipt.reason_code is None and receipt.producer is None
    # The new proposal is ordinary -- nothing refused it -- and its review names
    # the receipt as recorded, without interpreting it.
    review = service_review_playbill_proposal(
        instance, proposal_id=_proposal_id(again), access=ACCESS, detail=True
    )
    rendered = render_playbill_proposal_review_pointer(review)
    assert "Earlier refusals of the same statement on the same evidence:" in rendered
    assert "rejected by reviewer" in rendered and "the feed was stale that day" in rendered
    # The queue row counts it; the rejected proposal never matches itself.
    assert _prior_refusal_detail(instance, _proposal_id(again)) == {"prior_refusal_count": 1}
    assert _prior_refusal_detail(instance, _proposal_id(first)) == {}


def test_identical_bytes_captured_again_are_the_same_evidence(tmp_path: Path) -> None:
    """A fresh Capture of identical bytes (another envelope, another time) matches."""

    instance, owner = seed_claims(tmp_path)
    accepted = _propose(instance, "wi-44", "ready", body=b"status: ready (44)", rationale="A.")
    activate(instance, owner, accepted)
    _retire(instance, owner, _claim_id(accepted), "was-wrong")

    again = _propose(
        instance,
        "wi-44",
        "ready",
        body=b"status: ready (44)",
        rationale="Captured again.",
        timestamp=LATER,
    )

    assert again.capture_digests != accepted.capture_digests
    (receipt,) = _receipts(instance, again)
    assert (receipt.kind, receipt.claim_id, receipt.reason_code) == (
        "claim_retired",
        _claim_id(accepted),
        "was-wrong",
    )


def test_new_evidence_another_value_or_an_earlier_proposal_matches_nothing(
    tmp_path: Path,
) -> None:
    instance, _owner = seed_claims(tmp_path)
    first = _propose(instance, "wi-44", "ready", body=b"status: ready (44)", rationale="One.")
    _reject(instance, first, "not yet")

    new_evidence = _propose(
        instance,
        "wi-44",
        "ready",
        body=b"status: ready (44, re-read)",
        rationale="Two.",
        timestamp=LATER,
    )
    other_value = _cite(
        instance,
        "wi-44",
        "blocked",
        capture_digest=first.capture_digest,
        rationale="Three.",
        with_subject=True,
    )
    # Admitted before the rejection was recorded: not a prior refusal.
    earlier = _cite(
        instance,
        "wi-44",
        "ready",
        capture_digest=first.capture_digest,
        rationale="Four.",
        timestamp="2026-08-16T20:10:00.000000Z",
        with_subject=True,
    )

    assert _receipts(instance, new_evidence) == ()
    assert _receipts(instance, other_value) == ()
    assert _receipts(instance, earlier) == ()


def test_a_withdrawal_is_not_a_refusal(tmp_path: Path) -> None:
    instance, _owner = seed_claims(tmp_path)
    first = _propose(instance, "wi-44", "ready", body=b"status: ready (44)", rationale="One.")
    service_withdraw_playbill_proposal(
        instance,
        proposal_id=_proposal_id(first),
        actor_id="owner",
        reason="superseded by my own edit",
        withdrawn_at=REJECTED_AT,
    )
    again = _cite(
        instance,
        "wi-44",
        "ready",
        capture_digest=first.capture_digest,
        rationale="Two.",
        with_subject=True,
    )
    assert _receipts(instance, again) == ()


@pytest.mark.parametrize("reason", ["was-wrong", "superseded"])
def test_a_retired_claim_resurfaces_with_its_recorded_reason(tmp_path: Path, reason: str) -> None:
    instance, owner = seed_claims(tmp_path)
    accepted = _propose(
        instance, "wi-44", "ready", body=b"status: ready (44)", rationale="Accepted read."
    )
    activate(instance, owner, accepted)
    retiring = _retire(instance, owner, _claim_id(accepted), reason)

    again = _cite(
        instance, "wi-44", "ready", capture_digest=accepted.capture_digest, rationale="Again."
    )

    (receipt,) = _receipts(instance, again)
    assert receipt.kind == "claim_retired"
    assert receipt.claim_id == _claim_id(accepted)
    assert receipt.reason_code == reason
    assert (receipt.decided_by, receipt.decided_at) == ("owner", RETIRED_AT)
    assert receipt.rationale == "The upstream feed misreported this item."
    assert receipt.proposal_id == retiring
    assert _prior_refusal_detail(instance, _proposal_id(again)) == {"prior_refusal_count": 1}


def _counted_lookup(instance: PlaybillInstance, proposal_id: str) -> Counter[str]:
    index = instance.refusal_index()
    # Warm: key the proposal and catch the index up to the head.
    index.prior_refusals(instance, proposal_id)
    blobs = PlaybillInstance.blobs_at
    proposal_blobs = PlaybillInstance.proposal_blobs
    work: Counter[str] = Counter()

    def counted(self: Any, oid: str, paths: Any) -> Any:
        paths = tuple(paths)
        work["blobs"] += len(paths)
        return blobs(self, oid, paths)

    def counted_proposal(self: Any, oid: str, paths: Any, **kwargs: Any) -> Any:
        paths = tuple(paths)
        work["blobs"] += len(paths)
        return proposal_blobs(self, oid, paths, **kwargs)

    read = ContentAddressedBodyStore.read

    def counted_read(self: Any, digest: str, **kwargs: Any) -> bytes:
        work["cas_reads"] += 1
        return read(self, digest, **kwargs)

    before = (index.generations_indexed, index.key_probes, index.rows_read, index.rebuilds)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(PlaybillInstance, "blobs_at", counted)
        patch.setattr(PlaybillInstance, "proposal_blobs", counted_proposal)
        patch.setattr(ContentAddressedBodyStore, "read", counted_read)
        index.prior_refusals(instance, proposal_id)
    after = (index.generations_indexed, index.key_probes, index.rows_read, index.rebuilds)
    work.update(
        dict(
            zip(
                ("generations", "probes", "rows", "rebuilds"),
                (b - a for a, b in zip(before, after, strict=True)),
                strict=True,
            )
        )
    )
    return work


def _grown(tmp_path: Path, size: int) -> tuple[PlaybillInstance, Any]:
    """The seeded world plus ``size`` unrelated Claims accepted and then retired."""

    tmp_path.mkdir(parents=True, exist_ok=True)
    instance, owner = seed_claims(tmp_path)
    for index in range(size):
        other = _propose(
            instance,
            f"wi-{100 + index}",
            "ready",
            body=f"status: ready ({index})".encode(),
            rationale=f"Other {index}.",
        )
        activate(instance, owner, other)
        _retire(instance, owner, _claim_id(other), "was-wrong")
    return instance, owner


def test_the_lookup_does_not_grow_with_history(tmp_path: Path) -> None:
    """The same lookup costs the same after 2 and 8 unrelated retirements."""

    counts = []
    for size in (2, 8):
        instance, owner = _grown(tmp_path / f"h{size}", size)
        accepted = _propose(
            instance, "wi-44", "ready", body=b"status: ready (44)", rationale="Accepted."
        )
        activate(instance, owner, accepted)
        _retire(instance, owner, _claim_id(accepted), "was-wrong")
        again = _cite(
            instance, "wi-44", "ready", capture_digest=accepted.capture_digest, rationale="Again."
        )
        assert len(_receipts(instance, again)) == 1
        counts.append(_counted_lookup(instance, _proposal_id(again)))
    assert counts[0] == counts[1]
    assert counts[0]["generations"] == 0 and counts[0]["rebuilds"] == 0
    assert counts[0]["probes"] == 1 and counts[0]["rows"] == 1 and counts[0]["blobs"] == 0
    assert counts[0]["cas_reads"] == 0


def test_a_read_after_an_acceptance_indexes_only_its_new_generation(tmp_path: Path) -> None:
    """Acceptance does nothing for the index; the next read indexes just what landed."""

    instance, owner = _grown(tmp_path, 2)
    accepted = _propose(instance, "wi-44", "ready", body=b"status: ready (44)", rationale="A.")
    activate(instance, owner, accepted)
    index = instance.refusal_index()
    index.catch_up(instance)
    built = index.generations_indexed
    _retire(instance, owner, _claim_id(accepted), "was-wrong")
    assert index.generations_indexed == built  # activation left the index alone
    index.catch_up(instance)
    assert index.generations_indexed - built == 1
    with sqlite3.connect(f"file:{index.path}?mode=ro", uri=True) as connection:
        rows = connection.execute(
            "SELECT kind, claim_id FROM refusals WHERE kind='claim_retired' AND claim_id=?",
            (_claim_id(accepted),),
        ).fetchall()
    assert rows == [("claim_retired", _claim_id(accepted))]
    index.catch_up(instance)
    assert index.generations_indexed - built == 1


def test_a_deleted_index_is_rebuilt_from_history_and_rejection_records(tmp_path: Path) -> None:
    instance, owner = seed_claims(tmp_path)
    first = _propose(instance, "wi-44", "ready", body=b"status: ready (44)", rationale="One.")
    _reject(instance, first, "the feed was stale that day")
    again = _cite(
        instance,
        "wi-44",
        "ready",
        capture_digest=first.capture_digest,
        rationale="Two.",
        with_subject=True,
    )
    assert len(_receipts(instance, again)) == 1

    index = instance.refusal_index()
    index.close()
    for suffix in ("", "-wal", "-shm"):
        Path(str(index.path) + suffix).unlink(missing_ok=True)

    (receipt,) = _receipts(instance, again)
    assert receipt.kind == "proposal_rejected"
    assert receipt.rationale == "the feed was stale that day"
    assert claim_path(receipt.claim_id) == first.claim_path


def test_a_rebuild_finds_retirements_from_the_projection_not_a_history_walk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    instance, owner = seed_claims(tmp_path)
    accepted = _propose(instance, "wi-44", "ready", body=b"status: ready (44)", rationale="A.")
    activate(instance, owner, accepted)
    _retire(instance, owner, _claim_id(accepted), "was-wrong")
    again = _cite(
        instance, "wi-44", "ready", capture_digest=accepted.capture_digest, rationale="Again."
    )
    index = instance.refusal_index()
    assert index.path.exists() is False

    def no_walk(self: PlaybillInstance) -> Any:
        raise AssertionError("the refusal index walked accepted history")

    monkeypatch.setattr(PlaybillInstance, "accepted_history", no_walk)
    (receipt,) = index.prior_refusals(instance, _proposal_id(again))[again.claim_path]

    assert index.rebuilds == 1 and index.generations_indexed == 0
    assert (receipt.kind, receipt.reason_code, receipt.decided_at) == (
        "claim_retired",
        "was-wrong",
        RETIRED_AT,
    )


def test_an_index_from_an_earlier_layout_or_key_is_rebuilt(tmp_path: Path) -> None:
    """Rows keyed or laid out by an earlier build are never read: the file rebuilds."""

    instance, owner = seed_claims(tmp_path)
    accepted = _propose(instance, "wi-44", "ready", body=b"status: ready (44)", rationale="A.")
    activate(instance, owner, accepted)
    _retire(instance, owner, _claim_id(accepted), "was-wrong")
    again = _cite(
        instance, "wi-44", "ready", capture_digest=accepted.capture_digest, rationale="Again."
    )
    index = instance.refusal_index()
    assert len(index.prior_refusals(instance, _proposal_id(again))) == 1

    # Another match-key domain recorded in progress: rebuilt in place.
    with sqlite3.connect(index.path) as connection:
        connection.execute(
            "UPDATE refusal_progress SET key_domain='cruxible-claim-refusal-match-v1'"
        )
    rebuilds = index.rebuilds
    assert len(index.prior_refusals(instance, _proposal_id(again))) == 1
    assert index.rebuilds == rebuilds + 1

    # The pre-domain layout (progress without key_domain): dropped and rebuilt.
    index.close()
    with sqlite3.connect(index.path) as connection:
        connection.execute("DROP TABLE refusal_progress")
        connection.execute(
            "CREATE TABLE refusal_progress (singleton INTEGER PRIMARY KEY CHECK(singleton=1), "
            "instance_id TEXT NOT NULL, sequence INTEGER NOT NULL CHECK(sequence>=0), "
            "generation_root TEXT NOT NULL) STRICT"
        )
    (receipt,) = index.prior_refusals(instance, _proposal_id(again))[again.claim_path]
    assert (receipt.kind, receipt.reason_code) == ("claim_retired", "was-wrong")


# --- review findings F-001..F-003: the cache never blocks, races, or forgets ----


def test_a_damaged_index_file_is_rebuilt_and_review_still_works(tmp_path: Path) -> None:
    """F-001: torn bytes in the derived file rebuild it; review and approval prep work."""

    from cruxible_core.service.proposals.review import render_playbill_proposal_review

    instance, _owner = seed_claims(tmp_path)
    first = _propose(instance, "wi-44", "ready", body=b"status: ready (44)", rationale="One.")
    _reject(instance, first, "the feed was stale that day")
    again = _cite(
        instance,
        "wi-44",
        "ready",
        capture_digest=first.capture_digest,
        rationale="Two.",
        with_subject=True,
    )
    assert len(_receipts(instance, again)) == 1
    index = instance.refusal_index()
    index.close()
    for suffix in ("", "-wal", "-shm"):
        Path(str(index.path) + suffix).unlink(missing_ok=True)
    index.path.write_bytes(b"torn derived SQLite projection")

    (receipt,) = _receipts(instance, again)
    assert receipt.rationale == "the feed was stale that day"
    review = service_review_playbill_proposal(
        instance, proposal_id=_proposal_id(again), access=ACCESS, detail=True
    )
    assert "the feed was stale that day" in render_playbill_proposal_review(review)


def test_an_index_that_cannot_be_rebuilt_reports_no_receipts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F-001: if even the rebuilt file fails, reads report no receipts, never an error."""

    from cruxible_core.proposals.refusal_index import RefusalIndex

    instance, _owner = seed_claims(tmp_path)
    first = _propose(instance, "wi-44", "ready", body=b"status: ready (44)", rationale="One.")
    _reject(instance, first, "not yet")
    again = _cite(
        instance,
        "wi-44",
        "ready",
        capture_digest=first.capture_digest,
        rationale="Two.",
        with_subject=True,
    )

    def broken(self: RefusalIndex, connection: Any, instance: Any) -> None:
        raise sqlite3.DatabaseError("database disk image is malformed")

    monkeypatch.setattr(RefusalIndex, "_catch_up", broken)
    assert _receipts(instance, again) == ()
    assert _prior_refusal_detail(instance, _proposal_id(again)) == {}


def test_a_losing_concurrent_rejection_never_sets_the_lookup_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F-002: two reviewers reject at once; only the close that won is indexed.

    The 20:30 rejection indexes its row and pauses; the competing 20:59 one is
    let run before it may publish. Whatever the interleaving, a proposal admitted
    at 20:50 sees the rejection that actually landed, at 20:30.
    """

    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from cruxible_core.proposals import refusal_index

    instance, _owner = seed_claims(tmp_path)
    first = _propose(instance, "wi-44", "ready", body=b"status: ready (44)", rationale="One.")
    winner_indexed, loser_indexed, winner_go, loser_go = Event(), Event(), Event(), Event()
    original = refusal_index.RefusalIndex.record_rejection

    def ordered(self: Any, instance: Any, record: Any) -> None:
        original(self, instance, record)
        if record.reason == "winner":
            winner_indexed.set()
            winner_go.wait(10)
        else:
            loser_indexed.set()
            loser_go.wait(10)

    monkeypatch.setattr(refusal_index.RefusalIndex, "record_rejection", ordered)

    def reject(reason: str, at: str) -> Any:
        return service_reject_playbill_proposal(
            instance,
            proposal_id=_proposal_id(first),
            actor_id="reviewer",
            reason=reason,
            rejected_at=at,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        winner = pool.submit(reject, "winner", REJECTED_AT)
        assert winner_indexed.wait(10)
        loser = pool.submit(reject, "loser", "2026-08-16T20:59:00.000000Z")
        loser_indexed.wait(2)  # serialized closes never get here before the winner lands
        winner_go.set()
        assert winner.result(10).status == "rejected"
        loser_go.set()
        try:
            loser.result(10)
        except Exception:  # noqa: BLE001 - a loser may refuse; the index must not care
            pass

    record = instance.proposal_evidence().read_withdrawal(_proposal_id(first))
    assert record is not None and record.withdrawn_at == REJECTED_AT
    between = _cite(
        instance,
        "wi-44",
        "ready",
        capture_digest=first.capture_digest,
        rationale="Between.",
        timestamp="2026-08-16T20:50:00.000000Z",
        with_subject=True,
    )
    (receipt,) = _receipts(instance, between)
    assert (receipt.decided_at, receipt.rationale) == (REJECTED_AT, "winner")
    index = instance.refusal_index()
    with sqlite3.connect(f"file:{index.path}?mode=ro", uri=True) as connection:
        times = connection.execute(
            "SELECT DISTINCT decided_at FROM refusals WHERE kind='proposal_rejected'"
        ).fetchall()
    assert times == [(REJECTED_AT,)]


def _v1_key(claim: Any) -> str:
    """The first key: statement plus Capture envelope digests, domain v1."""

    from cruxible_client.contracts.canonical import Sha256Value, typed_digest

    statement = claim.statement
    return typed_digest(
        Sha256Value,
        "cruxible-claim-refusal-match-v1",
        {
            "subject": statement.subject.model_dump(mode="json"),
            "predicate": statement.predicate,
            "qualifier": statement.qualifier,
            "object": statement.object.model_dump(mode="json"),
            "evidence": sorted(set(claim.backing.capture_digests)),
        },
    ).tagged


def test_a_rejection_recorded_under_an_earlier_domain_is_rekeyed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F-003: rows and progress from an earlier key domain rebuild with current keys."""

    from cruxible_core.proposals import refusal_index

    instance, _owner = seed_claims(tmp_path)
    first = _propose(instance, "wi-44", "ready", body=b"status: ready (44)", rationale="One.")
    with monkeypatch.context() as patch:
        patch.setattr(refusal_index, "claim_refusal_key", lambda _i, claim: _v1_key(claim))
        patch.setattr(
            refusal_index, "CLAIM_REFUSAL_MATCH_KEY_DOMAIN", "cruxible-claim-refusal-match-v1"
        )
        _reject(instance, first, "the feed was stale that day")
    again = _cite(
        instance,
        "wi-44",
        "ready",
        capture_digest=first.capture_digest,
        rationale="Again.",
        with_subject=True,
    )
    (receipt,) = _receipts(instance, again)
    assert receipt.rationale == "the feed was stale that day"


# --- F-009 / F-010: bounded maintenance on reads; non-waiting steps never repair ---


def test_a_read_indexes_one_bounded_page_and_says_how_far(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A retirement backlog is indexed a page per read; until current, reads say so."""

    from cruxible_core.proposals import refusal_index as module
    from cruxible_core.service.procedures.settled_refusals import count_settled_refusals_step

    monkeypatch.setattr(module, "RETIREMENT_PAGE", 3)
    instance, owner = seed_claims(tmp_path)
    accepted = _propose(instance, "wi-44", "ready", body=b"status: ready (44)", rationale="A.")
    activate(instance, owner, accepted)
    index = instance.refusal_index()
    index.catch_up(instance)  # built and current
    # A backlog: the matching retirement first, then unrelated generations.
    _retire(instance, owner, _claim_id(accepted), "was-wrong")
    for number in range(7):
        other = _propose(
            instance,
            f"wi-{200 + number}",
            "ready",
            body=f"status: ready ({200 + number})".encode(),
            rationale=f"Other {number}.",
        )
        activate(instance, owner, other)
    head = instance.accepted_history()[-1].sequence
    again = _cite(
        instance, "wi-44", "ready", capture_digest=accepted.capture_digest, rationale="Again."
    )

    before = index.generations_indexed
    receipts, coverage = index.prior_refusals_with_coverage(instance, _proposal_id(again))
    # One read: at most one page, and a typed note of how far it reaches.
    assert index.generations_indexed - before <= 3
    assert coverage is not None and coverage.accepted_generation >= head
    assert coverage.indexed_through_generation < coverage.accepted_generation
    review = service_review_playbill_proposal(
        instance, proposal_id=_proposal_id(again), access=ACCESS, detail=True
    )
    assert "Earlier refusals are being indexed" in render_playbill_proposal_review_pointer(review)
    # While retirements lag, a counting step spends itself on a page and counts nothing.
    step = count_settled_refusals_step(instance, wait=True)
    assert (step.ran, step.records, step.more) in {(True, 0, True), (True, 0, False)}

    # Later reads resume a page at a time until current.
    reads = 0
    while coverage is not None:
        before = index.generations_indexed
        receipts, coverage = index.prior_refusals_with_coverage(instance, _proposal_id(again))
        assert index.generations_indexed - before <= 3
        reads += 1
        assert reads < 10
    ((receipt,),) = receipts.values()
    assert (receipt.kind, receipt.reason_code) == ("claim_retired", "was-wrong")
    review = service_review_playbill_proposal(
        instance, proposal_id=_proposal_id(again), access=ACCESS, detail=True
    )
    assert review.prior_refusal_coverage is None


def test_a_cold_incompatible_busy_index_skips_a_post_step_without_repair(
    tmp_path: Path,
) -> None:
    """F-010: a non-waiting step opens without waiting and never repairs the layout."""

    import time

    from cruxible_core.consumers.next import settled_refusals as part
    from cruxible_core.service.procedures.settled_refusals import count_settled_refusals_step

    instance, _owner = seed_claims(tmp_path)
    index = instance.refusal_index()
    index.catch_up(instance)
    index.close()
    del instance.__dict__["_refusal_index"]  # a restart: no warm connection
    with sqlite3.connect(index.path) as connection:
        connection.execute("CREATE TABLE stray (x INTEGER)")
    other = sqlite3.connect(index.path, isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    try:
        started = time.monotonic()
        step = count_settled_refusals_step(instance)
        assert part._PART.due(instance, now=TIMESTAMP_AT) == ()
        (health,) = part._PART.health(instance, now=TIMESTAMP_AT)
        assert time.monotonic() - started < 1.0
        assert step.ran is False and health.state == "running"
    finally:
        other.execute("ROLLBACK")
        other.close()
    with sqlite3.connect(f"file:{index.path}?mode=ro", uri=True) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master")}
    assert "stray" in tables  # nothing repaired, dropped or created by the step
    # A read allowed to wait repairs it.
    instance.refusal_index().catch_up(instance)
    with sqlite3.connect(f"file:{index.path}?mode=ro", uri=True) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master")}
    assert "stray" not in tables


def test_legacy_closing_record_bytes_and_reason_code_validation() -> None:
    from pydantic import ValidationError

    from cruxible_client.contracts.canonical import canonical_bytes
    from cruxible_client.contracts.proposal_models import ProposalWithdrawalRecord
    from cruxible_core.server.playbill_request_models import (
        ProposalRejectRequest,
        ProposalWithdrawRequest,
    )

    legacy = {
        "tag": "playbill-proposal-withdrawal-v1",
        "actor_id": "owner",
        "proposal_id": "sha256:" + "a" * 64,
        "reason": "Use the successor.",
        "withdrawn_at": REJECTED_AT,
    }
    for fields in (legacy, {**legacy, "reason_code": None}, {**legacy, "kind": "rejected"}):
        record = ProposalWithdrawalRecord.model_validate(fields)
        expected = {k: v for k, v in fields.items() if k != "reason_code"}
        assert canonical_bytes(record.model_dump(mode="json")) == canonical_bytes(expected)
    for code in ("Stale-evidence", "9bad", "bad_code", "a" * 65):
        with pytest.raises(ValidationError):
            ProposalWithdrawalRecord.model_validate({**legacy, "reason_code": code})
        for model in (ProposalRejectRequest, ProposalWithdrawRequest):
            with pytest.raises(ValidationError):
                model(reason="Bad code.", reason_code=code)


def test_coded_closes_count_one_proposal_and_survive_index_loss(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    instance, _owner = seed_claims(tmp_path)
    first = _propose(instance, "wi-44", "ready", body=b"report", rationale="Initial report.")
    pid = _proposal_id(first)

    def reject(code: str, *, preview: bool = False) -> Any:
        return service_reject_playbill_proposal(
            instance,
            proposal_id=pid,
            actor_id="reviewer",
            reason="Old report.",
            reason_code=code,
            rejected_at=REJECTED_AT,
            dry_run=preview,
        )

    index = instance.refusal_index()
    assert reject("duplicate", preview=True).status == "would_reject"
    assert index.rejection_reason_counts(instance) == {}
    # Simulate a restart between publishing the immutable record and updating totals.
    with monkeypatch.context() as patch:
        patch.setattr(type(index), "settle_close", lambda *args: None)
        assert reject("stale-evidence").reason_code == "stale-evidence"
    index.close()
    assert index.rejection_reason_counts(instance) == {"stale-evidence": 1}
    assert reject("duplicate").reason_code == "stale-evidence"
    again = _cite(
        instance,
        "wi-44",
        "ready",
        capture_digest=first.capture_digest,
        rationale="Recheck report.",
        with_subject=True,
    )
    (prior,) = _receipts(instance, again)
    assert prior.reason_code == "stale-evidence"
    for detail in (True, False):
        review = service_review_playbill_proposal(
            instance, proposal_id=_proposal_id(again), access=ACCESS, detail=detail
        )
        assert review.rejection_reason_counts == {"stale-evidence": 1}
    withdrawn = service_withdraw_playbill_proposal(
        instance,
        proposal_id=_proposal_id(again),
        actor_id="owner",
        reason="Duplicate.",
        reason_code="duplicate",
        withdrawn_at=LATER,
    )
    assert withdrawn.reason_code == "duplicate"
    counts = {"duplicate": 1, "stale-evidence": 1}
    # A warm count reads the aggregate and never opens prior closing records.
    with monkeypatch.context() as patch:

        def no_record_read(*args: Any) -> None:
            pytest.fail("warm counts read an old closing record")

        patch.setattr(type(instance.proposal_evidence()), "read_withdrawal", no_record_read)
        assert index.rejection_reason_counts(instance) == counts
    index.close()
    index.path.unlink()
    assert index.rejection_reason_counts(instance) == counts


def test_count_lookup_cost_at_two_rejection_populations(tmp_path: Path) -> None:
    """Growing one code from 2 rejections to 12 does not add VM steps to its warm read."""
    instance, _ = seed_claims(tmp_path)
    index = instance.refusal_index()
    reads = []
    for n in range(1, 13):
        proposed = _propose(instance, f"wi-{n}", "ready", body=b"report", rationale="Report.")
        service_reject_playbill_proposal(
            instance,
            proposal_id=_proposal_id(proposed),
            actor_id="reviewer",
            reason="Duplicate report.",
            reason_code="duplicate",
            rejected_at=REJECTED_AT,
        )
        if n not in (2, 12):
            continue
        with index.current(instance) as connection:
            steps = 0

            def step() -> int:
                nonlocal steps
                steps += 1
                return 0

            connection.set_progress_handler(step, 1)
            try:
                assert index.rejection_reason_counts(instance) == {"duplicate": n}
            finally:
                connection.set_progress_handler(None, 0)
            reads.append(steps)
    assert reads[0] == reads[1]
