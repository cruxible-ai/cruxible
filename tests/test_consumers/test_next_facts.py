"""Incremental next: facts and rows follow change records and always equal a fresh rebuild.

Each test applies changes one at a time -- a body landing, a generation (a
Claim created in an occupied slot, a revision, a retirement), a door
attestation (examined and new-capture), a re-observation, an erase and a
restore, an expiry fire, an interrupted landing -- lets the worker catch up,
and asserts every Layer 1 table equals a rebuild from nothing at the same
instant (Layer 2's rows included). The work is counted exactly: each Claim the records past the
cursors reach is derived once and no other is, and a (predicate, Subject)
slot is resolved again exactly when one of its members' resolution inputs
moved. The expectation comes from the change records and the stored read
index, never from the worker's own bookkeeping.
"""

from __future__ import annotations

import re
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from cruxible_client.contracts.accepted_attestations import parse_accepted_attestation
from cruxible_client.contracts.claim_evidence_attachments import parse_claim_evidence
from cruxible_client.contracts.claims import claim_statement_digest
from cruxible_client.contracts.errors import CasError
from cruxible_core.consumers.next import facts, rows
from cruxible_core.evidence.claim_reobservations import ClaimReobservationStore
from cruxible_core.indexes.projection import AcceptedCoordinate
from cruxible_core.indexes.typed_state import utc_microseconds
from cruxible_core.service.discovery.claim_status import claim_resolution_statuses
from cruxible_core.service.evidence.evidence import ClaimVerdictReadContext
from cruxible_core.storage.cas import BodyAccessContext
from cruxible_core.storage.landing_log import LandingLog
from cruxible_core.storage.read_positions import reading_at
from cruxible_core.triggers.journal import journal_path
from tests.core_support._claim_authoring_support import (
    ExistingStatementHandoffV1,
    service_propose_playbill_claim,
)
from tests.core_support._knowledge_loop_support import activate, authoring, seed_claims
from tests.core_support._retirement_support import retire_claim
from tests.support.internal_triggers import fire_internal_triggers
from tests.test_authoring.test_authoring_existing_capture import shared_capture_world
from tests.test_integration.test_next_closed_loop import (
    EVALUATION_TIME,
    _current_claim,
    _freshness_world,
    _refresh_claim,
    _revise_claim,
)
from tests.test_integration.test_next_holds import _all_claims, _attest, _capture

PART = facts._PART
_CLAIM_PATH = re.compile(r"claims/[0-9a-f]{2}/(CLM-[0-9a-f]{32})\.json")
_READ = BodyAccessContext(principal_id="facts-test", can_read_body=True)
_STATUS = facts._FACT_COLUMNS.index("status")
_VERDICT = facts._FACT_COLUMNS.index("verdict")
_UPPER = facts._FACT_COLUMNS.index("upper_us")
_LOWER = facts._FACT_COLUMNS.index("lower_us")
_CARDINALITY = facts._FACT_COLUMNS.index("cardinality")
_SLOT_INPUTS = tuple(
    facts._FACT_COLUMNS.index(column)
    for column in (
        "lifecycle",
        "res_slot",
        "artifact_digest",
        "verdict_json",
        "claim_type_digest",
        "error_code",
    )
)


def _catch_up(instance, at: datetime) -> None:  # type: ignore[no-untyped-def]
    PART.match(instance, now=at, daemon_id="test")
    manager = SimpleNamespace(get=lambda _id: instance)
    for work in PART.due(instance, now=at):
        PART.run(manager, "instance", work, now=at)


def _assert_rebuilt(instance, at: datetime) -> dict[str, list[tuple[Any, ...]]]:  # type: ignore[no-untyped-def]
    stored = facts.stored_tables(instance)
    assert stored is not None
    rebuilt = facts.rebuilt_tables(instance, at=at)
    for table in facts.TABLES:
        assert stored[table] == rebuilt[table], table
    return stored


# -- counting the work exactly ----------------------------------------------------


@dataclass
class _Work:
    claims: Counter[str]
    slots: Counter[str]


@contextmanager
def _counted() -> Iterator[_Work]:
    """Every Claim derivation and every slot resolution a catch-up makes."""

    work = _Work(Counter(), Counter())
    derive, resolve = facts._claim_facts, facts._resolve_slot

    def counting_facts(instance, context, claim, **kwargs):  # type: ignore[no-untyped-def]
        work.claims[claim.identity.qualified] += 1
        return derive(instance, context, claim, **kwargs)

    def counting_slots(instance, context, members, *args, **kwargs):  # type: ignore[no-untyped-def]
        work.slots[rows.slot_key(members[0], qualifier=False)] += 1
        return resolve(instance, context, members, *args, **kwargs)

    with (
        patch.object(facts, "_claim_facts", counting_facts),
        patch.object(facts, "_resolve_slot", counting_slots),
    ):
        yield work


@dataclass
class _Snapshot:
    tables: dict[str, list[tuple[Any, ...]]]
    sequence: int
    oid: str
    landing: int
    door: str
    reobs: int


def _snapshot(instance) -> _Snapshot:  # type: ignore[no-untyped-def]
    tables = facts.stored_tables(instance)
    assert tables is not None
    with instance.accepted_history_reader() as history:
        sequence = history.sequence
    return _Snapshot(
        tables=tables,
        sequence=sequence,
        oid=AcceptedCoordinate.from_internal(instance.accepted_coordinate()).git_oid,
        landing=instance.body_store().landings.head().sequence,
        door=instance.claim_attestation_evidence_store().head(),
        reobs=ClaimReobservationStore(instance).head_sequence(),
    )


def _expected_claims(instance, before: _Snapshot, at: datetime) -> Counter[str]:  # type: ignore[no-untyped-def]
    """The Claims the records since ``before`` reach, each once: from records and reads.

    A pass also derives again every stored fact that does not hold at its instant.
    """

    reads: dict[str, set[str]] = defaultdict(set)
    for key, claim_id in before.tables["fact_reads"]:
        reads[key].add(claim_id)
    consulting: dict[str, set[str]] = defaultdict(set)
    for body, capture, _claim_id, _identity in before.tables["capture_bodies"]:
        consulting[body].add(capture)
    claims: set[str] = set()
    keys: set[str] = set()
    with instance.accepted_history_reader() as history:
        paths = history.member_paths_between(before.sequence, history.sequence)
    head_oid = AcceptedCoordinate.from_internal(instance.accepted_coordinate()).git_oid
    for path in paths:
        keys.add(f"path:{path}")
        if (match := _CLAIM_PATH.fullmatch(path)) is not None:
            claims.add(f"Claim:{match.group(1)}")
            keys.add(f"law:{path}")
        elif path.startswith("claim-evidence/") and path.endswith(".json"):
            content = instance.blob_at(head_oid, path) or instance.blob_at(before.oid, path)
            if content is not None:
                claims.add(parse_claim_evidence(content, path=path).claim.qualified)
        elif path.startswith("providers/"):
            keys.add(f"provider:Provider:{path.removeprefix('providers/')[:-5]}")
        elif path.startswith("attestations/"):
            content = instance.blob_at(head_oid, path) or instance.blob_at(before.oid, path)
            claims.add(
                parse_accepted_attestation(content, path=path).statement.claim_identity.qualified
            )
    landed = {row.digest for row in instance.body_store().landings.after(before.landing)}
    keys.update(f"capture:{digest}" for digest in landed)
    keys.update(f"capture:{capture}" for digest in landed for capture in consulting[digest])
    keys.update(f"backing:{digest}" for digest in landed)
    _head, events = instance.claim_attestation_evidence_store().events_after(before.door)
    claims.update(
        payload.attestation.statement.claim_identity.qualified for _p, _e, payload in events
    )
    claims.update(
        f"Claim:{claim_id}"
        for _sequence, claim_id in ClaimReobservationStore(instance).records_after(before.reobs)
    )
    claims.update(claim_id for key in keys for claim_id in reads.get(key, ()))
    at_us = utc_microseconds(at)
    assert at_us is not None
    claims.update(
        str(row[0])
        for row in before.tables["claim_facts"]
        if (row[_UPPER] is not None and row[_UPPER] <= at_us)
        or (row[_LOWER] is not None and row[_LOWER] > at_us)
    )
    return Counter(claims)


def _expected_slots(
    before: dict[str, list[tuple[Any, ...]]], after: dict[str, list[tuple[Any, ...]]]
) -> Counter[str]:
    """Each single-valued slot whose membership or a member's resolution inputs moved, once."""

    def inputs(tables: dict[str, list[tuple[Any, ...]]]) -> dict[str, tuple[Any, ...]]:
        return {
            str(row[0]): (*tuple(row[index] for index in _SLOT_INPUTS), row[_CARDINALITY])
            for row in tables["claim_facts"]
        }

    old, new = inputs(before), inputs(after)
    slots: set[str] = set()
    for claim_id in set(old) | set(new):
        if old.get(claim_id) == new.get(claim_id):
            continue
        for side in (old.get(claim_id), new.get(claim_id)):
            if side is not None and side[0] == "live" and side[-1] != "many":
                slots.add(str(side[1]))
    # A slot left with no live member, or now many-valued, is not resolved via _resolve_slot.
    occupied_single = {
        str(side[1]) for side in new.values() if side[0] == "live" and side[-1] != "many"
    }
    return Counter(slots & occupied_single)


def _step(instance, at: datetime, change, *, expect: Counter[str] | None = None):  # type: ignore[no-untyped-def]
    """Apply one change, catch up, and assert exactly the expected work and a rebuild's tables."""

    before = _snapshot(instance)
    change()
    with _counted() as work:
        _catch_up(instance, at)
    expected = _expected_claims(instance, before, at) if expect is None else expect
    assert work.claims == expected
    after = _assert_rebuilt(instance, at)
    assert work.slots == _expected_slots(before.tables, after)
    return work, after


def _live_counts(instance, at: datetime) -> dict[str, int]:  # type: ignore[no-untyped-def]
    """Claims by status folded live, at the positions a read now records."""

    heads = facts.read_heads(instance)
    context = ClaimVerdictReadContext(instance, heads.coordinate)
    with reading_at(heads.positions):
        statuses = claim_resolution_statuses(
            instance,
            claims=context.claims(),
            at=AcceptedCoordinate.from_internal(heads.coordinate),
            evaluation_time=at,
            read_context=context,
        )
    counts = Counter(statuses.values())
    return {status: counts[status] for status in facts.TALLY_STATUSES[:-1]}


def _statuses(tables: dict[str, list[tuple[Any, ...]]]) -> dict[str, Any]:
    return {str(row[0]): row[_STATUS] for row in tables["claim_facts"]}


def _subject_claim(instance, subject_id: str) -> str:  # type: ignore[no-untyped-def]
    return str(_current_claim(instance, subject_id=subject_id).identity.qualified)


def _tally(instance, at: datetime) -> dict[str, int] | None:  # type: ignore[no-untyped-def]
    return facts.claim_status_tally(
        instance, coordinate=instance.accepted_coordinate(), evaluation_time=at
    )


def _contend(instance, owner, first) -> None:  # type: ignore[no-untyped-def]
    activate(
        instance,
        owner,
        service_propose_playbill_claim(
            instance,
            authoring=authoring("wi-42", "blocked", with_claim_type=False).model_copy(
                update={
                    "existing_statement_handoffs": (
                        ExistingStatementHandoffV1(
                            statement_digest=claim_statement_digest(first.statement).tagged,
                            disposition="contradict",
                        ),
                    ),
                }
            ),
            actor_id="owner",
            proposal_name="facts-conflict",
            timestamp="2026-08-24T17:00:03.000000Z",
        ),
    )


# -- the sequences -------------------------------------------------------------------


def test_layer1_follows_generations_door_and_bodies_and_equals_a_rebuild(tmp_path: Path) -> None:
    instance, owner = seed_claims(tmp_path)
    at = EVALUATION_TIME
    with _counted() as cold:
        _catch_up(instance, at)
    every = Counter(claim.identity.qualified for claim in _all_claims(instance))
    # A cold start derives every Claim exactly once, and resolves each slot once.
    assert cold.claims == every
    tables = _assert_rebuilt(instance, at)
    assert cold.slots == Counter(
        {str(row[facts._FACT_COLUMNS.index("res_slot")]) for row in tables["claim_facts"]}
    )
    assert _tally(instance, at) == _live_counts(instance, at)
    first = _current_claim(instance)
    other = _subject_claim(instance, "wi-43")

    # A body nothing cites lands: no Claim's facts move.
    work, _tables = _step(
        instance, at, lambda: instance.body_store().store(b"a body no Claim consults\n")
    )
    assert work.claims == Counter()

    # A contender joins wi-42's slot: the slot resolves again, once; wi-43 is untouched.
    work, tables = _step(instance, at, lambda: _contend(instance, owner, first))
    contender = next(identity for identity in _statuses(tables) if identity not in every)
    assert work.claims[contender] == 1 and other not in work.claims
    assert work.slots == Counter({rows.slot_key(first, qualifier=False): 1})
    statuses = _statuses(tables)
    assert statuses[first.identity.qualified] == statuses[contender] == "conflicted"
    assert _tally(instance, at) == _live_counts(instance, at)

    # Door events reach their statement's Claim: derived once, and an unchanged
    # result resolves no slot (early cutoff).
    work, tables = _step(
        instance,
        at,
        lambda: _attest(instance, owner, first, tmp_path, at=at - timedelta(minutes=1)),
    )
    assert work.claims == Counter({first.identity.qualified: 1})
    assert work.slots == Counter()
    work, _tables = _step(
        instance,
        at,
        lambda: _attest(
            instance, owner, first, tmp_path, at=at - timedelta(seconds=30), stance="support"
        ),
    )
    assert work.claims == Counter({first.identity.qualified: 1})

    # Retiring the contender resolves the slot again; wi-43 is still untouched.
    work, tables = _step(
        instance, at, lambda: retire_claim(instance, owner, contender.removeprefix("Claim:"))
    )
    assert work.claims[contender] == 1 and other not in work.claims
    statuses = _statuses(tables)
    assert statuses[contender] == "retired"
    assert statuses[first.identity.qualified] == "accepted"
    assert _tally(instance, at) == _live_counts(instance, at)


def test_an_erase_and_a_restore_reach_exactly_the_claims_that_consulted_the_body(
    tmp_path: Path,
) -> None:
    instance, _owner = seed_claims(tmp_path)
    at = EVALUATION_TIME
    _catch_up(instance, at)
    first = _subject_claim(instance, "wi-42")
    store = instance.body_store()
    source = store.digest_bytes(b"status: ready").tagged
    stored = facts.stored_tables(instance)
    assert stored is not None
    assert any(row[0] == source for row in stored["capture_bodies"])

    work, erased = _step(instance, at, lambda: store.erase(source))
    assert work.claims == Counter({first: 1})
    assert (source, None) in {(row[0], row[3]) for row in erased["capture_bodies"]}

    work, restored = _step(instance, at, lambda: store.store(b"status: ready"))
    assert work.claims == Counter({first: 1})
    assert restored["claim_facts"] == stored["claim_facts"]


def test_a_door_only_capture_is_a_read_of_its_claim(tmp_path: Path) -> None:
    """A new-capture door event routes to its Claim, and its cited Capture becomes a read
    of that Claim: a later landing of that Capture reaches it."""

    instance, owner, _actor, _first, claim_id, *_rest = shared_capture_world(tmp_path)
    at = EVALUATION_TIME
    _catch_up(instance, at)
    claim = next(c for c in _all_claims(instance) if c.identity.name == claim_id)
    identity = claim.identity.qualified
    capture = _capture(instance, claim_id, b"a door-only observation")
    envelope = instance.body_store().read(capture, access=_READ)

    work, tables = _step(
        instance,
        at,
        lambda: _attest(
            instance,
            owner,
            claim,
            tmp_path,
            at=at - timedelta(minutes=1),
            basis="new_capture",
            stance="support",
            captures=(capture,),
        ),
    )
    assert work.claims == Counter({identity: 1})
    assert work.slots == Counter()
    assert (f"capture:{capture}", identity) in set(tables["fact_reads"])
    assert any(
        row[:3] == (capture, capture, identity) and row[3] is not None
        for row in tables["capture_bodies"]
    )

    work, tables = _step(instance, at, lambda: instance.body_store().erase(capture))
    assert work.claims == Counter({identity: 1})
    assert any(
        row[:3] == (capture, capture, identity) and row[3] is None
        for row in tables["capture_bodies"]
    )
    work, _tables = _step(instance, at, lambda: instance.body_store().store(envelope))
    assert work.claims == Counter({identity: 1})


def test_expiry_fires_and_reobservations_recompute_only_their_claim(tmp_path: Path) -> None:
    instance, owner = _freshness_world(tmp_path)
    fresh = datetime(2026, 8, 16, 20, 0, 5, tzinfo=UTC)
    _catch_up(instance, fresh)
    stored = _assert_rebuilt(instance, fresh)
    claim = _current_claim(instance).identity.qualified
    row = next(row for row in stored["claim_facts"] if row[0] == claim)
    assert row[_VERDICT] == "supported" and row[_UPPER] is not None

    # The part armed its one deadline at the earliest end of any fact or row; a
    # fire is the only way time reaches them, and it reaches exactly what ended.
    with sqlite3.connect(journal_path(instance)) as connection:
        assert [row[0] for row in connection.execute("SELECT name FROM deadlines")] == [
            facts.NEXT_EXPIRE
        ]
        (due,) = connection.execute(
            "SELECT due_at FROM deadlines WHERE name=?", (facts.NEXT_EXPIRE,)
        ).fetchone()
    expiry = datetime(2026, 8, 16, 20, 0, 10, tzinfo=UTC)
    earliest = min(
        [row[_UPPER] for row in stored["claim_facts"] if row[_UPPER] is not None]
        + [row[3] for row in stored["row_keys"] if row[3] is not None]
    )
    assert datetime.fromisoformat(due.replace("Z", "+00:00")) == datetime(
        1970, 1, 1, tzinfo=UTC
    ) + timedelta(microseconds=earliest)
    ended = Counter(
        str(row[0])
        for row in stored["claim_facts"]
        if row[_UPPER] is not None and row[_UPPER] <= utc_microseconds(expiry)
    )
    assert claim in ended
    with _counted() as work:
        _catch_up(instance, expiry)  # no fire yet: nothing to do
    assert work.claims == Counter() and work.slots == Counter()
    work, stored = _step(
        instance, expiry, lambda: fire_internal_triggers(instance, now=expiry), expect=ended
    )
    row = next(row for row in stored["claim_facts"] if row[0] == claim)
    assert row[_VERDICT] == "stale_evidence"

    # A re-observation reaches its own Claim through the journal cursor.
    work, _stored = _step(
        instance,
        expiry,
        lambda: _refresh_claim(instance, owner, timestamp="2026-08-16T20:00:09.000000Z"),
    )
    assert work.claims == Counter({claim: 1})

    # A revision is a generation: the Claim's path names it.
    work, _stored = _step(
        instance,
        expiry,
        lambda: _revise_claim(instance, owner, timestamp="2026-08-16T20:00:09.500000Z"),
    )
    assert work.claims[claim] == 1


def test_a_reobservation_journal_lost_then_restored_is_followed_without_a_repair(
    tmp_path: Path,
) -> None:
    """Journal-loss findings 1-3: the re-observation journal is lost (its
    projection kept), a record is written to the new journal, then the lost
    journal is put back. No pass fails, so no failed target pins the worker:
    the cursors name another journal, the facts rebuild, and reads serve from
    them again with no manual step."""

    from tests.test_evidence.test_claim_reobservations import _move_journal, _restore_journal

    (tmp_path / "world").mkdir()
    instance, owner = _freshness_world(tmp_path / "world")
    at = datetime(2026, 8, 16, 20, 0, 9, 800000, tzinfo=UTC)
    store = ClaimReobservationStore(instance)

    def followed() -> None:
        _catch_up(instance, at)
        _assert_rebuilt(instance, at)
        with sqlite3.connect(facts._STATE.path(instance)) as connection:
            assert connection.execute("SELECT failed,last_error FROM progress").fetchone() == (
                None,
                None,
            )
        # Served from the stored state: a fold would return None here.
        assert facts._serving(
            instance,
            coordinate=None,
            door_head=None,
            evaluation_time=at,
            read=lambda _connection, _coordinate: True,
        )

    for stamp in ("2026-08-16T20:00:07.000000Z", "2026-08-16T20:00:08.000000Z"):
        _refresh_claim(instance, owner, timestamp=stamp)
    followed()
    assert store.head_sequence() == 2

    _move_journal(store, tmp_path / "aside")
    followed()
    _refresh_claim(instance, owner, timestamp="2026-08-16T20:00:09.000000Z")
    assert store.head_sequence() == 1
    followed()

    _restore_journal(store, tmp_path / "aside")
    assert store.head_sequence() == 2
    followed()
    # The next record continues the restored journal and reaches its Claim.
    _refresh_claim(instance, owner, timestamp="2026-08-16T20:00:09.500000Z")
    followed()


def _row_map_world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    """A Claim whose extracted record is row X of its cited Capture, observed
    again recently: ``observe(minute, capture, row, typing)`` records a row map,
    and ``observe.conflict()`` records a second typing mapping the record to row
    Y, so the Capture's maps disagree and the row evidence is withdrawn."""

    from cruxible_core.evidence import claim_reobservations
    from cruxible_core.evidence.claim_reobservations import ReobservationKey, RowMap
    from tests.test_evidence.test_content_observations import _OTHER, _cited
    from tests.test_evidence.test_content_observations import (
        _freshness_world as _hour_world,
    )

    instance, _owner = _hour_world(tmp_path, stale_after=3_600_000_000)
    claim, cited, key = _cited(instance)
    store = ClaimReobservationStore(instance)
    spec = "sha256:" + "5" * 64
    row_x, row_y = "sha256:" + "6" * 64, "sha256:" + "7" * 64
    start = datetime(2026, 8, 16, 21, 0, tzinfo=UTC)

    def observe(minute: int, capture: str, row: str, typing: str) -> None:
        instance.recording_clock = lambda: start + timedelta(minutes=minute)
        store.observe_rows(
            (RowMap(capture, spec, key.contract_digest, (("/0", row),), extraction=typing),),
            earliest=start + timedelta(minutes=minute),
            latest=start + timedelta(minutes=minute),
            run_id=f"RUN-{minute}",
            node_id="extract",
            actor_id="o",
        )

    # The Claim depends on its extracted record's row, as ``claim_keys_on``
    # names it for a Claim produced from an extracted record.
    depends = (ReobservationKey(cited, key.contract_digest, "", row_record=(cited, spec, "/0")),)
    real_keys = claim_reobservations.claim_reobservation_keys
    monkeypatch.setattr(
        claim_reobservations,
        "claim_reobservation_keys",
        lambda instance, **kwargs: (
            depends if kwargs["claim"].identity == claim.identity else real_keys(instance, **kwargs)
        ),
    )
    observe(1, cited, row_x, "t1")
    observe(20, _OTHER, row_x, "t1")
    observe.conflict = lambda minute=30: observe(minute, cited, row_y, "t2")  # type: ignore[attr-defined]
    return instance, claim, cited, observe, start + timedelta(minutes=40)


def test_a_typing_map_recorded_after_a_claims_facts_derives_the_claim_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review finding 1: the worker stores a supported, current Claim's facts
    (its extracted record is row X, observed again recently). A second typing
    of the cited Capture then maps the record to row Y: the maps disagree, the
    direct reader withdraws the row evidence, and the worker derives the
    Claim again, so next serves what a rebuild does."""

    instance, claim, cited, observe, at = _row_map_world(tmp_path, monkeypatch)
    identity = claim.identity.qualified

    def stored_verdict() -> str:
        _catch_up(instance, at)
        tables = _assert_rebuilt(instance, at)
        return str(next(row for row in tables["claim_facts"] if row[0] == identity)[_VERDICT])

    assert stored_verdict() == "supported"
    # The worker is caught up; only now is the conflicting map recorded.
    observe.conflict()
    with _counted() as work:
        _catch_up(instance, at)
    # Reached through the Capture: the Claims citing it, each once.
    assert work.claims[identity] == 1
    citing = {
        item.identity.qualified
        for item in _all_claims(instance)
        if cited in item.backing.capture_digests
    }
    assert set(work.claims) <= citing
    assert stored_verdict() != "supported"
    # The same maps again are no new map: nothing is derived.
    observe.conflict(35)
    with _counted() as work:
        _catch_up(instance, at)
    assert identity not in work.claims


def test_facts_stored_before_typing_maps_were_followed_rebuild_once_after_an_upgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review round 2: a format-19 worker did not follow new row maps, so it
    could store a Claim as supported and move its cursor past the conflicting
    map. Records past the cursor never name that map again: only a rebuild
    corrects the fact. A format-19 state is therefore not this format: reads
    fold until the worker has rebuilt it, and both agree with the direct
    freshness verdict."""

    from tests.test_evidence.test_content_observations import _verdict

    instance, claim, _cited, observe, at = _row_map_world(tmp_path, monkeypatch)
    identity = claim.identity.qualified
    stored = "SELECT verdict FROM claim_facts WHERE claim_id=?"

    def served() -> Any:
        """The verdict a read takes from the stored facts; None when it folds."""

        answer = facts._serving(
            instance,
            coordinate=None,
            door_head=None,
            evaluation_time=at,
            read=lambda connection, _coordinate: connection.execute(stored, (identity,)).fetchone(),
        )
        return None if answer is None else answer[0][0]

    _catch_up(instance, at)
    assert served() == "supported"
    # The format-19 worker: the conflicting map lands and the cursor passes it
    # with no Claim derived, as that build's change selection did.
    observe.conflict()
    with (
        patch.object(ClaimReobservationStore, "maps_after", lambda *_a, **_k: frozenset()),
        _counted() as work,
    ):
        _catch_up(instance, at)
    assert identity not in work.claims
    path = facts._STATE.path(instance)
    with sqlite3.connect(path) as connection:
        assert connection.execute(stored, (identity,)).fetchone() == ("supported",)
        cursors = connection.execute("SELECT * FROM cursors").fetchall()
    assert ClaimReobservationStore(instance).maps_after(0)
    direct = _verdict(instance, at).verdict
    assert direct != "supported"

    # The same rows and cursors under the format-19 schema text, as that build left them.
    current = path.with_suffix(".current")
    path.rename(current)
    prior = sqlite3.connect(path)
    prior.executescript(
        facts._SCHEMA.replace(f"v={facts.FORMAT}", "v=19").replace(
            f"VALUES ({facts.FORMAT})", "VALUES (19)"
        )
    )
    prior.execute("ATTACH DATABASE ? AS cur", (str(current),))
    for (table,) in prior.execute(
        "SELECT name FROM cur.sqlite_master WHERE type='table' AND name!='format'"
    ).fetchall():
        prior.execute(f"DELETE FROM main.{table}")
        prior.execute(f"INSERT INTO main.{table} SELECT * FROM cur.{table}")
    prior.commit()
    prior.execute("DETACH DATABASE cur")
    prior.close()
    current.unlink()
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT v FROM format").fetchone() == (19,)
        assert connection.execute("SELECT * FROM cursors").fetchall() == cursors
        assert connection.execute(stored, (identity,)).fetchone() == ("supported",)

    # The first read after the upgrade does not serve the stored fact: it folds.
    assert served() is None
    # The worker rebuilds with no new record, and then serves the direct verdict.
    _catch_up(instance, at)
    _assert_rebuilt(instance, at)
    assert served() == direct
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT v FROM format").fetchone() == (facts.FORMAT,)


def test_facts_stored_at_format_35_with_stale_attachment_door_row_rebuild_on_upgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A persisted format-35 state with an unresolved attachment-cited door row
    cannot be served as current after door resolution began folding active
    ``ClaimEvidenceAttachment``s: reads fall back to cold fold until the worker
    rebuilds once with no new writes, after which persisted and cold match."""

    from cruxible_client.contracts.authoring.models import (
        ClaimAuthoringPayload,
        ClaimDependencyDrafts,
        ExistingCaptureCitationSource,
    )
    from cruxible_client.contracts.captures import build_working_selection_capture
    from cruxible_core.authoring.coordinator import AuthoringIntentCoordinator
    from cruxible_core.authoring.store import AuthoringIntentStore
    from cruxible_core.coverage.contracts import CoverageAccessProfile
    from cruxible_core.indexes.projection import AcceptedCoordinate
    from cruxible_core.proposals.proposals import AuthenticatedActor
    from cruxible_core.service.discovery import next as next_module
    from cruxible_core.service.discovery.next import NextRequest
    from cruxible_core.service.evidence.attachments import active_claim_evidence_attachments
    from cruxible_core.service.evidence.claim_attestations import service_append_claim_attestation
    from tests.core_support._next_support import unfolded_next
    from tests.test_authoring.test_authoring_existing_capture import _activate, shared_capture_world
    from tests.test_claims.test_claim_attestation_service import RECORDED_AT, _request

    (
        instance,
        owner,
        _actor,
        _first_claim_id,
        claim_id,
        _coordinator,
        shared_payload,
    ) = shared_capture_world(tmp_path)
    coordinate = AcceptedCoordinate.from_internal(instance.accepted_coordinate())
    payload_bytes = b"attested evidence resolved via attachment"
    source = instance.body_store().store(payload_bytes)
    cap_attested = build_working_selection_capture(
        store=instance.body_store(),
        actor_id="owner",
        claim_id=claim_id,
        rationale="Independent observation for format-35 upgrade test.",
        observed_at=RECORDED_AT,
        accepted_coordinate=coordinate,
        source_id="repo.work-items",
        coordinate={
            "source_byte_length": len(payload_bytes),
            "source_content_digest": source.digest,
        },
        selector={"anchor": "attested evidence", "start_byte": 0, "end_byte": len(payload_bytes)},
        selected_content=payload_bytes,
    )
    service_append_claim_attestation(
        instance,
        request=_request(
            instance,
            owner,
            claim_id,
            tmp_path,
            basis="new_capture",
            stance="contradict",
            captures=(cap_attested.capture_digest,),
        ),
        actor_id="owner",
        recorded_at=RECORDED_AT,
    )
    coordinator = AuthoringIntentCoordinator(
        instance=instance,
        store=AuthoringIntentStore(instance.root / instance.descriptor.storage.exhaust),
    )
    actor = AuthenticatedActor(actor_id="owner")
    intent = coordinator.create(
        actor=actor,
        payload=ClaimAuthoringPayload(
            statement=shared_payload.statement,
            rationale="Cite attested capture via attachment.",
            source=ExistingCaptureCitationSource(capture_digest=cap_attested.capture_digest),
            citation_role="copy",
            revises=claim_id,
            dependency_drafts=ClaimDependencyDrafts(),
        ),
        canonical_timestamp="2026-08-28T15:01:00.000000Z",
    ).intent
    submitted = coordinator.submit(intent.intent_id, actor=actor)
    assert submitted.status.proposal_id is not None
    _activate(instance, submitted)
    instance.refresh()
    head = instance.accepted_coordinate()
    assert len(active_claim_evidence_attachments(instance, head, claim_id)) == 1

    access = CoverageAccessProfile(
        profile_id="format-35-upgrade-parity",
        permitted_access_classes=("instance", "public"),
    )
    req = NextRequest(evaluation_time=RECORDED_AT, access_profile=access)

    # Simulate a format-35 worker caught up at the post-attachment heads without
    # folding active attachments into door lineage accounts.
    with monkeypatch.context() as patched:
        patched.setattr(
            "cruxible_core.service.evidence.attachments.claim_with_active_attachments",
            lambda _inst, _coord, claim, **_kw: claim,
        )
        _catch_up(instance, RECORDED_AT)

    path = facts._STATE.path(instance)
    with sqlite3.connect(path) as connection:
        stale_door_rows = [
            str(row[0])
            for row in connection.execute(
                "SELECT row_json FROM claim_rows WHERE family='door'"
            ).fetchall()
        ]
        cursors = connection.execute("SELECT * FROM cursors").fetchall()
    assert any("claim_contradicting_evidence_available" in row for row in stale_door_rows)

    # Rewrite the persisted state under the format-35 schema version at the exact
    # same cursors and stale unresolved door row.
    current = path.with_suffix(".current")
    path.rename(current)
    prior = sqlite3.connect(path)
    prior.executescript(
        facts._SCHEMA.replace(f"v={facts.FORMAT}", "v=35").replace(
            f"VALUES ({facts.FORMAT})", "VALUES (35)"
        )
    )
    prior.execute("ATTACH DATABASE ? AS cur", (str(current),))
    for (table,) in prior.execute(
        "SELECT name FROM cur.sqlite_master WHERE type='table' AND name!='format'"
    ).fetchall():
        prior.execute(f"DELETE FROM main.{table}")
        prior.execute(f"INSERT INTO main.{table} SELECT * FROM cur.{table}")
    prior.commit()
    prior.execute("DETACH DATABASE cur")
    prior.close()
    current.unlink()
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT v FROM format").fetchone() == (35,)
        assert connection.execute("SELECT * FROM cursors").fetchall() == cursors
        assert any(
            "claim_contradicting_evidence_available" in str(row[0])
            for row in connection.execute(
                "SELECT row_json FROM claim_rows WHERE family='door'"
            ).fetchall()
        )

    # Before catch-up rebuilds, served_claim_rows refuses format-35 state and
    # reads fall back to cold fold (resolving the attachment-cited door row).
    assert (
        facts.served_claim_rows(
            instance,
            coordinate=head,
            door_head=None,
            evaluation_time=RECORDED_AT,
            expiring_within=req.expiring_within,
        )
        is None
    )
    with patch.object(facts, "served_claim_rows", return_value=None):
        cold = unfolded_next(instance, request=req)
    assert [
        item for item in cold.items if item.reason == "claim_contradicting_evidence_available"
    ] == []
    fallback = unfolded_next(instance, request=req)
    assert [item.model_dump(mode="json") for item in fallback.items] == [
        item.model_dump(mode="json") for item in cold.items
    ]

    # The worker rebuilds cleanly on upgrade with zero new writes and serves the
    # resolved door state directly at facts.FORMAT.
    _catch_up(instance, RECORDED_AT)
    _assert_rebuilt(instance, RECORDED_AT)
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT v FROM format").fetchone() == (facts.FORMAT,)
        assert not any(
            "claim_contradicting_evidence_available" in str(row[0])
            for row in connection.execute(
                "SELECT row_json FROM claim_rows WHERE family='door'"
            ).fetchall()
        )
    assert (
        facts.served_claim_rows(
            instance,
            coordinate=head,
            door_head=None,
            evaluation_time=RECORDED_AT,
            expiring_within=req.expiring_within,
        )
        is not None
    )
    with patch.object(next_module, "_oracle_claim_rows", side_effect=AssertionError("folded")):
        served = unfolded_next(instance, request=req)
    assert [item.model_dump(mode="json") for item in served.items] == [
        item.model_dump(mode="json") for item in cold.items
    ]


def test_a_journal_tail_lost_in_place_and_regrown_before_a_pass_rebuilds_the_facts(
    tmp_path: Path,
) -> None:
    """Review finding 4: the log loses its last record in place (same file) and
    another record takes that sequence before the worker samples the journal.
    The cursor's file and sequence still match; the projection's recovery
    renamed the journal, so the facts are rebuilt, never kept from the lost
    record."""

    import os

    from cruxible_core.evidence.claim_reobservations import _PARTITION
    from cruxible_core.exhaust.backends import journal_log_path

    instance, owner = _freshness_world(tmp_path)
    at = datetime(2026, 8, 16, 20, 0, 9, 800000, tzinfo=UTC)
    store = ClaimReobservationStore(instance)
    log = journal_log_path(store.root, store.stream, _PARTITION)
    for stamp in ("2026-08-16T20:00:07.000000Z", "2026-08-16T20:00:08.000000Z"):
        _refresh_claim(instance, owner, timestamp=stamp)
    kept = log.stat().st_size
    _refresh_claim(instance, owner, timestamp="2026-08-16T20:00:09.500000Z")
    _catch_up(instance, at)
    before = _assert_rebuilt(instance, at)
    file = (log.stat().st_dev, log.stat().st_ino)

    os.truncate(log, kept)
    _refresh_claim(instance, owner, timestamp="2026-08-16T20:00:08.500000Z")
    assert store.head_sequence() == 3
    assert (log.stat().st_dev, log.stat().st_ino) == file

    _catch_up(instance, at)
    after = _assert_rebuilt(instance, at)
    assert after["claim_facts"] != before["claim_facts"]
    with sqlite3.connect(facts._STATE.path(instance)) as connection:
        assert connection.execute("SELECT failed,last_error FROM progress").fetchone() == (
            None,
            None,
        )


def test_a_target_that_failed_under_an_earlier_process_is_tried_once_more(
    tmp_path: Path,
) -> None:
    """Review finding 6: a pass failed and pinned its target; what failed it is
    repaired without any head moving (an upgrade). The same process leaves the
    target alone; the next process tries it once and stores the facts."""

    instance, owner = _freshness_world(tmp_path)
    at = datetime(2026, 8, 16, 20, 0, 9, 800000, tzinfo=UTC)
    _catch_up(instance, at)
    _refresh_claim(instance, owner, timestamp="2026-08-16T20:00:07.000000Z")
    PART.match(instance, now=at, daemon_id="test")
    with sqlite3.connect(facts._STATE.path(instance)) as connection:
        connection.execute("UPDATE progress SET failed=target,last_error='CasError: gone'")
    assert tuple(PART.due(instance, now=at)) == ()
    PART.match(instance, now=at, daemon_id="test")
    assert tuple(PART.due(instance, now=at)) == ()

    facts._RETRIED.clear()  # another daemon process
    _catch_up(instance, at)
    _assert_rebuilt(instance, at)
    with sqlite3.connect(facts._STATE.path(instance)) as connection:
        assert connection.execute(
            "SELECT failed,last_error,target=(SELECT heads FROM cursors) FROM progress"
        ).fetchone() == (None, None, 1)


def test_invalid_cursors_and_a_new_format_rebuild_from_nothing(tmp_path: Path) -> None:
    instance, _owner = seed_claims(tmp_path)
    at = EVALUATION_TIME
    _catch_up(instance, at)
    every = Counter(claim.identity.qualified for claim in _all_claims(instance))
    path = facts._STATE.path(instance)

    landings = iter(range(1, 100))

    def rebuilt(break_cursors) -> None:  # type: ignore[no-untyped-def]
        with sqlite3.connect(path) as connection:
            break_cursors(connection)
        instance.body_store().store(f"something to catch up on {next(landings)}\n".encode())
        with _counted() as work:
            _catch_up(instance, at)
        assert work.claims == every  # each Claim exactly once
        _assert_rebuilt(instance, at)

    # A generation the cursor names but history no longer holds (a reseed, a rollback).
    rebuilt(lambda connection: connection.execute("UPDATE cursors SET generation_oid='0'"))
    # A replaced landing log is a different log: its sequence means nothing here.
    rebuilt(lambda connection: connection.execute("UPDATE cursors SET landing_log='another'"))
    # A door root the chain does not hold.
    rebuilt(
        lambda connection: connection.execute(
            "UPDATE cursors SET door_root=?", ("sha256:" + "9" * 64,)
        )
    )

    # A different derivation format is a different schema: the state starts over.
    with sqlite3.connect(path) as connection:
        connection.execute("DROP TABLE format")
        connection.execute("CREATE TABLE format (v INTEGER NOT NULL CHECK(v=0)) STRICT")
    with _counted() as work:
        _catch_up(instance, at)
    assert work.claims == every
    _assert_rebuilt(instance, at)

    # An idle pass derives nothing.
    with _counted() as work:
        _catch_up(instance, at)
    assert work.claims == Counter() and work.slots == Counter()


def test_an_interrupted_landing_is_followed_once_it_is_settled(tmp_path: Path) -> None:
    """A follower that read an intent whose completion failed has changed nothing: a
    body's presence is its last completion. The retry's completion reaches the Claims:
    facts and tally stay true at every position."""

    instance, _owner = seed_claims(tmp_path)
    at = EVALUATION_TIME
    _catch_up(instance, at)
    first = _subject_claim(instance, "wi-42")
    store = instance.body_store()
    source = store.digest_bytes(b"status: ready").tagged
    store.erase(source)
    _catch_up(instance, at)
    original = LandingLog._append

    def failing(log, kind, digest, *, sync):  # type: ignore[no-untyped-def]
        if kind == "stored" and digest == source:
            # The follower reads the intent while the object is final but unpublished.
            _catch_up(instance, at)
            raise CasError("the completion row could not be written")
        return original(log, kind, digest, sync=sync)

    with patch.object(LandingLog, "_append", failing):
        with pytest.raises(CasError, match="completion row"):
            store.store(b"status: ready")
    assert store.landings.unfinished()
    # A read answers as of the log: no completion yet, so the body is still absent
    # to it, as to the fold at the same position. It settles nothing.
    assert _tally(instance, at) == _live_counts(instance, at)
    assert store.landings.unfinished()
    # The retry finds the object present and publishes its completion.
    store.store(b"status: ready")
    assert not store.landings.unfinished()
    with _counted() as work:
        _catch_up(instance, at)
    assert work.claims == Counter({first: 1})
    _assert_rebuilt(instance, at)
    assert _tally(instance, at) == _live_counts(instance, at)


def test_a_landing_whose_writer_died_is_settled_on_the_next_pass(tmp_path: Path) -> None:
    instance, _owner = seed_claims(tmp_path)
    at = EVALUATION_TIME
    _catch_up(instance, at)
    first = _subject_claim(instance, "wi-42")
    store = instance.body_store()
    source = store.digest_bytes(b"status: ready").tagged

    def dies(log, kind, digest, *, sync):  # type: ignore[no-untyped-def]
        if kind == "erased":
            raise SystemExit("the writer died before its completion")
        return original(log, kind, digest, sync=sync)

    original = LandingLog._append
    with patch.object(LandingLog, "_append", dies), pytest.raises(SystemExit):
        store.erase(source)
    assert store.landings.unfinished()
    # The next pass settles it before reading the log, then follows the completion.
    with _counted() as work:
        _catch_up(instance, at)
    assert not store.landings.unfinished()
    assert work.claims == Counter({first: 1})
    _assert_rebuilt(instance, at)
    assert _tally(instance, at) == _live_counts(instance, at)


# -- the mutation guard --------------------------------------------------------------


@pytest.mark.parametrize("mutation", ("extra", "missing"))
def test_the_exact_work_assertion_rejects_extra_and_missing_derivations(
    tmp_path: Path, mutation: str
) -> None:
    instance, owner = seed_claims(tmp_path)
    at = EVALUATION_TIME
    _catch_up(instance, at)
    first = _current_claim(instance)
    original = facts._derive

    def mutated(instance, context, claim_ids, stored, **kwargs):  # type: ignore[no-untyped-def]
        claims = set(claim_ids)
        if not kwargs["every_slot"]:
            if mutation == "extra":
                claims.add(_subject_claim(instance, "wi-43"))
            else:
                claims.discard(first.identity.qualified)
        return original(instance, context, claims, stored, **kwargs)

    with patch.object(facts, "_derive", mutated), pytest.raises(AssertionError):
        _step(
            instance,
            at,
            lambda: _attest(instance, owner, first, tmp_path, at=at - timedelta(minutes=1)),
        )


# -- bounded probes -------------------------------------------------------------------


def _sized_state(size: int) -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    connection.executescript(facts._SCHEMA)
    connection.execute("INSERT INTO intern_slots(id,slot) VALUES (1,'x')")
    connection.execute(
        "INSERT INTO intern_digests(id,digest) VALUES (1,?)", (facts._pack_digest("x"),)
    )
    required = [
        (str(row[1]), str(row[2]))
        for row in connection.execute("PRAGMA table_info(claim_facts)")
        if row[3] and row[1] not in {"claim_id", "lower_us", "upper_us"}
    ]
    req_cols = ",".join(name for name, _ in required)
    connection.executemany(
        f"INSERT INTO claim_facts(claim_id,{req_cols},lower_us,upper_us) "
        f"VALUES ({','.join('?' for _ in range(len(required) + 3))})",
        (
            (
                f"Claim:{index}",
                *(1 if col_type == "INTEGER" else "x" for _name, col_type in required),
                index,
                index + 100,
            )
            for index in range(size)
        ),
    )
    return connection


def _steps(connection: sqlite3.Connection, sql: str, parameters: tuple[Any, ...] = ()) -> int:
    count = [0]

    def tick() -> int:
        count[0] += 1
        return 0

    connection.set_progress_handler(tick, 1)
    try:
        connection.execute(sql, parameters).fetchall()
    finally:
        connection.set_progress_handler(None, 0)
    return count[0]


@pytest.mark.parametrize(
    ("sql", "parameters", "index"),
    (
        (facts._EARLIEST_END, (), "claim_facts_by_upper"),
        (
            "SELECT claim_id FROM claim_facts WHERE upper_us IS NOT NULL AND upper_us<=?",
            (5,),
            "claim_facts_by_upper",
        ),
    ),
)
def test_the_interval_probes_seek_their_index_whatever_the_claim_count(
    sql: str, parameters: tuple[Any, ...], index: str
) -> None:
    small, large = _sized_state(100), _sized_state(10_000)
    for connection in (small, large):
        plan = " ".join(
            str(row[3]) for row in connection.execute("EXPLAIN QUERY PLAN " + sql, parameters)
        )
        assert index in plan
    # The same work at a hundred Claims and at ten thousand.
    assert _steps(small, sql, parameters) == _steps(large, sql, parameters)


def _current_state(size: int) -> sqlite3.Connection:
    """Facts and keys as a live state holds them: almost all current, four about to end."""

    connection = sqlite3.connect(":memory:")
    connection.executescript(facts._SCHEMA)
    connection.execute("INSERT INTO intern_slots(id,slot) VALUES (1,'x')")
    connection.execute(
        "INSERT INTO intern_digests(id,digest) VALUES (1,?)", (facts._pack_digest("x"),)
    )
    required = [
        (str(row[1]), str(row[2]))
        for row in connection.execute("PRAGMA table_info(claim_facts)")
        if row[3] and row[1] != "claim_id"
    ]
    req_cols = ",".join(name for name, _ in required)
    connection.executemany(
        f"INSERT INTO claim_facts(claim_id,{req_cols},lower_us,upper_us,"
        f"max_support_expiry_us) VALUES "
        f"({','.join('?' for _ in range(len(required) + 4))})",
        (
            (
                f"Claim:{index}",
                *(
                    "live" if column == "lifecycle" else (1 if col_type == "INTEGER" else "x")
                    for column, col_type in required
                ),
                index % 7,
                1000 + index,
                1000 + index,
            )
            for index in range(size)
        ),
    )
    connection.executemany(
        "INSERT INTO row_keys VALUES (?,?,?,?,NULL,NULL)",
        (("slot", f"key-{index}", index % 7, 1000 + index) for index in range(size)),
    )
    connection.executemany(
        "INSERT INTO subject_shells VALUES (?,?)",
        ((f"subjects/k{index % 3}/s{index}.json", f"k{index % 3}") for index in range(size)),
    )
    connection.executemany(
        "INSERT INTO mandate_expiries VALUES (?,?,?)",
        (
            (f"procedure-mandates/m{index}.json", f"ProcedureMandate:m{index}", 1000 + index)
            for index in range(size)
        ),
    )
    return connection


@pytest.mark.parametrize(
    ("sql", "parameters", "indexes"),
    (
        (facts._KEYS_EARLIEST_END, (), ("row_keys_by_upper",)),
        (facts._EXPIRED_FACTS, (1003, 1003), ("claim_facts_by_upper", "claim_facts_by_lower")),
        (facts._EXPIRED_KEYS, (1003, 1003), ("row_keys_by_upper", "row_keys_by_lower")),
        (facts._CITATION_ERROR, (), ("claim_facts_citation_errors",)),
        (facts._BROKEN_KEYS, (), ("row_keys_with_errors",)),
        # A read of a few keys seeks each one (F-012), whatever else is broken.
        (
            facts._BROKEN_OF_KEYS.format(marks="?"),
            ("slot", "key-3"),
            ("sqlite_autoindex_row_keys_1",),
        ),
        (facts._BROKEN_FACTS, (), ("claim_facts_with_errors",)),
        (facts._BROKEN_RETIRED, (), ("claim_facts_with_errors",)),
        (facts._EXPIRING_SLOTS, (998, 1003), ("claim_facts_by_support_expiry",)),
        (facts._FIRST_OF_KIND, ("k1",), ("subject_shells_by_kind",)),
        (facts._EXPIRING_MANDATES, (998, 1003), ("mandate_expiries_by_expiry",)),
        # One row per kind, kept by triggers: the same three rows at either size.
        (facts._KIND_COUNTS, (), ()),
    ),
)
def test_every_pass_and_read_probe_is_bounded_by_its_answer(
    sql: str, parameters: tuple[Any, ...], indexes: tuple[str, ...]
) -> None:
    small, large = _current_state(100), _current_state(10_000)
    for connection in (small, large):
        plan = " ".join(
            str(row[3]) for row in connection.execute("EXPLAIN QUERY PLAN " + sql, parameters)
        )
        assert all(index in plan for index in indexes), plan
        # A partial index holding only the answer may be walked whole; a table never is.
        assert not re.search(
            r"SCAN (claim_facts|row_keys|subject_shells|mandate_expiries)(?! USING)", plan
        ), plan
    # The same answer and the same work at a hundred Claims and at ten thousand.
    # The same answer (its first column: counts grow with the state) and the same work.
    assert [row[0] for row in small.execute(sql, parameters)] == [
        row[0] for row in large.execute(sql, parameters)
    ]
    assert _steps(small, sql, parameters) == _steps(large, sql, parameters)


def test_the_tally_answers_through_the_overlay_and_folds_only_cold_or_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cruxible_core.service.discovery import orient
    from cruxible_core.service.discovery.claim_status import reset_claim_resolution_memo

    instance, _owner = _freshness_world(tmp_path)
    fresh = datetime(2026, 8, 16, 20, 0, 5, tzinfo=UTC)
    coordinate = instance.accepted_coordinate()
    assert facts.claim_status_tally(instance, coordinate=coordinate, evaluation_time=fresh) is None
    _catch_up(instance, fresh)
    tally = facts.claim_status_tally(instance, coordinate=coordinate, evaluation_time=fresh)
    assert tally == _live_counts(instance, fresh)

    def derived(*_args, **_kwargs):  # type: ignore[no-untyped-def]
        raise AssertionError("orient derived statuses the tally holds")

    def counts_without_a_fold(at: datetime) -> dict[str, int]:
        reset_claim_resolution_memo()
        with monkeypatch.context() as patched:
            patched.setattr(
                "cruxible_core.service.discovery.claim_status.claim_resolution_statuses", derived
            )
            patched.setattr(
                "cruxible_core.service.discovery.claim_status.remembered_resolution_statuses",
                derived,
            )
            return orient._claim_counts(instance, coordinate, evaluation_time=at).model_dump()

    assert counts_without_a_fold(fresh) == tally
    # Past a fact's interval and behind an unfollowed landing, the counts come from
    # the overlay, as next's rows do, never from a population fold (F-008).
    past = datetime(2026, 8, 16, 20, 0, 10, tzinfo=UTC)
    assert counts_without_a_fold(past) == _live_counts(instance, past)
    instance.body_store().store(b"a landing the facts have not followed\n")
    assert counts_without_a_fold(fresh) == tally
    stored = facts.stored_tables(instance)
    assert facts.claim_status_tally(instance, coordinate=coordinate, evaluation_time=fresh) == tally
    assert facts.stored_tables(instance) == stored
    # Disabled: derive live.
    monkeypatch.setenv("CRUXIBLE_DISABLED_CONSUMERS", "next")
    assert facts.claim_status_tally(instance, coordinate=coordinate, evaluation_time=fresh) is None
    monkeypatch.delenv("CRUXIBLE_DISABLED_CONSUMERS")
    _catch_up(instance, fresh)
    assert facts.claim_status_tally(instance, coordinate=coordinate, evaluation_time=fresh) == tally


def test_a_catch_up_binds_the_accepted_projection_once_however_many_claims_it_derives(
    tmp_path: Path,
) -> None:
    """Each derived Claim and resolved slot reads the head; one catch-up binds it once.

    Unscoped, every read bound and verified the piece afresh: about eight binds
    per derived Claim, 17 s per 1k generation on a 20k instance.
    """

    from cruxible_client.contracts.write import WriteRequest
    from cruxible_core.runtime.instance import PlaybillInstance
    from cruxible_core.service.authoring.write_verbs import service_playbill_write
    from tests.core_support._write_support import KIND, caller, seed_write_surface

    binds = Counter()
    bind = PlaybillInstance._bind_accepted_projection

    def counted(self, coordinate, **kwargs):  # type: ignore[no-untyped-def]
        binds["binds"] += 1
        return bind(self, coordinate, **kwargs)

    measured = {}
    with patch.object(PlaybillInstance, "_bind_accepted_projection", counted):
        for size in (5, 40):
            (tmp_path / f"world-{size}").mkdir()
            instance, _owner = seed_write_surface(tmp_path / f"world-{size}")
            for step, tag in enumerate(("cold", "incremental")):
                request = WriteRequest.model_validate(
                    {
                        "because": "next facts binds",
                        "changes": [
                            {"op": "set", "subject": f"{KIND}/{tag}-{i:03d}", "field": "title"}
                            | {"value": f"{tag} {i}"}
                            for i in range(size)
                        ],
                    }
                )
                outcome = service_playbill_write(instance, request=request, caller=caller())
                assert outcome.status == "accepted", outcome.refusal
                binds.clear()
                with _counted() as work:
                    _catch_up(instance, datetime.now(UTC))
                # Every new Claim (title and key) was derived: the catch-up did its work.
                assert len(work.claims) >= 2 * size, (size, tag, len(work.claims))
                measured[(size, step)] = binds["binds"]
    assert max(measured.values()) <= 2, measured
