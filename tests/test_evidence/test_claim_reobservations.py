"""Recorded re-observations keep cited content fresh (identity-design-1009).

Restating a Claim on a Capture of content it already cites changes nothing --
no revision, no proposal -- but the newer Capture is recorded on the evidence
plane, and the cited content is as fresh as its latest recorded observation.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from cruxible_client.contracts.captures import parse_capture_envelope
from cruxible_client.contracts.claim_verdicts import (
    CaptureReobservationEvidence,
    EvidenceFreshnessExpiration,
    evaluate_claim_verdict,
    verify_claim_verdict_freshness,
)
from cruxible_client.contracts.claims import claim_artifact_digest, claim_citation_references
from cruxible_client.contracts.semantic import ContentSpan
from cruxible_core.evidence.claim_reobservations import (
    ClaimReobservationRefused,
    ClaimReobservationStore,
    reobservation_journal_identity,
)
from cruxible_core.service.claims.verdict_memo import verdict_input_fingerprint
from cruxible_core.service.discovery.query import build_accepted_query_facts
from cruxible_core.service.evidence.evidence import service_evaluate_playbill_claim_verdict
from cruxible_core.storage.cas import BodyAccessContext
from tests.core_support._claim_authoring_support import (
    DirectClaimAuthoringV1,
    service_propose_playbill_claim,
    service_reobserve_playbill_claim,
)
from tests.test_integration.test_next_closed_loop import (
    DirectForeignSourceSelection,
    _current_claim,
    _freshness_world,
)

_HOUR = 3_600_000_000
_START = datetime(2026, 8, 16, 20, 0, tzinfo=UTC)
_ACCESS = BodyAccessContext(principal_id="reobservation-test", can_read_body=True)


def _record(store, at: datetime, **kwargs: Any):  # type: ignore[no-untyped-def]
    """Record with the instance's recording clock reading ``at``."""

    store.instance.recording_clock = lambda: at
    return store.record(**kwargs)


def _stamp(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _restating(instance, *, body: bytes, start: int, end: int) -> DirectClaimAuthoringV1:  # type: ignore[no-untyped-def]
    current = _current_claim(instance)
    stored = instance.body_store().store(body)
    return DirectClaimAuthoringV1(
        statement=current.statement,
        rationale="Observe the still-standing statement again.",
        claim_id=current.identity.name,
        predecessor_artifact_digest=claim_artifact_digest(current).tagged,
        source_selection=DirectForeignSourceSelection(
            logical_source_identity="fixture.freshness",
            span=ContentSpan(content_digest=stored.digest, start_byte=start, end_byte=end),
        ),
    )


def _reobserve(instance, at: datetime, *, recorded_at: datetime | None = None) -> None:  # type: ignore[no-untyped-def]
    service_reobserve_playbill_claim(
        instance,
        authoring=_restating(instance, body=b"status: ready\n", start=8, end=13),
        actor_id="owner",
        timestamp=_stamp(at),
        recorded_at=None if recorded_at is None else _stamp(recorded_at),
    )


def _verdict(instance, at: datetime):  # type: ignore[no-untyped-def]
    return service_evaluate_playbill_claim_verdict(
        instance,
        claim_identity=_current_claim(instance).identity.qualified,
        evaluation_time=at,
    ).verdict


def test_hourly_reobservation_keeps_a_claim_fresh_past_its_captures_expiry(
    tmp_path: Path,
) -> None:
    instance, _owner = _freshness_world(tmp_path, stale_after=_HOUR)
    before = _current_claim(instance)
    assert _verdict(instance, _START + timedelta(hours=3)).verdict == "stale_evidence"

    for hours in (0.9, 1.8, 2.7):
        _reobserve(instance, _START + timedelta(hours=hours))

    # Nothing about the Claim changed: no revision, no new citation.
    assert _current_claim(instance) == before
    verdict = _verdict(instance, _START + timedelta(hours=3))
    assert (verdict.verdict, verdict.currency) == ("supported", "current")
    (expiration,) = verdict.freshness_expirations
    assert expiration.observed_at == _START
    assert expiration.reobserved_at == _START + timedelta(hours=2.7)
    assert expiration.expires_at == _START + timedelta(hours=3.7)
    latest = ClaimReobservationStore(instance).history(before.identity.name)
    assert expiration.reobserved_by == max(latest, key=lambda item: item.observed_at).capture_digest
    # Past the latest re-observation's horizon the content is stale again.
    assert _verdict(instance, _START + timedelta(hours=3.7)).verdict == "stale_evidence"


def test_a_capture_of_different_content_does_not_refresh(tmp_path: Path) -> None:
    instance, _owner = _freshness_world(tmp_path, stale_after=_HOUR)
    current = _current_claim(instance)
    # Same statement, other observed bytes ("status"): a new-content revision is
    # proposed, never a re-observation of the cited content.
    proposed = service_propose_playbill_claim(
        instance,
        authoring=_restating(instance, body=b"status: ready\n", start=0, end=6),
        actor_id="owner",
        proposal_name="other-content",
        timestamp=_stamp(_START + timedelta(minutes=50)),
    )
    cited = {item.capture_digest for item in claim_citation_references(current)}
    (other,) = set(proposed.capture_digests) - cited
    store = ClaimReobservationStore(instance)
    with pytest.raises(ClaimReobservationRefused, match="observed no content"):
        _record(
            store,
            _START + timedelta(minutes=50),
            claim_id=current.identity.name,
            capture_digest=other,
            actor_id="owner",
        )
    assert store.history(current.identity.name) == ()
    assert _verdict(instance, _START + timedelta(hours=1)).verdict == "stale_evidence"


def test_a_reobservation_recorded_after_the_evaluation_instant_does_not_count(
    tmp_path: Path,
) -> None:
    instance, _owner = _freshness_world(tmp_path, stale_after=_HOUR)
    # Observed at 1:30 but recorded only at 2:00.
    _reobserve(
        instance,
        _START + timedelta(hours=1.5),
        recorded_at=_START + timedelta(hours=2),
    )
    assert _verdict(instance, _START + timedelta(hours=1.75)).verdict == "stale_evidence"
    later = _verdict(instance, _START + timedelta(hours=2))
    assert (later.verdict, later.currency) == ("supported", "current")


def test_a_forged_or_unadmitted_capture_is_refused(tmp_path: Path) -> None:
    instance, _owner = _freshness_world(tmp_path, stale_after=_HOUR)
    current = _current_claim(instance)
    cited = claim_citation_references(current)[0].capture_digest
    envelope = json.loads(instance.body_store().read(cited, access=_ACCESS))
    # The same envelope re-dated: no daemon produced it.
    envelope["observed_at"] = _stamp(_START + timedelta(minutes=50)).replace(".000000", "")
    forged = instance.body_store().store(json.dumps(envelope).encode("utf-8")).digest
    not_a_capture = instance.body_store().store(b"status: ready").digest
    store = ClaimReobservationStore(instance)
    for digest in (forged, not_a_capture, "sha256:" + "0" * 64):
        with pytest.raises(ClaimReobservationRefused):
            _record(
                store,
                _START + timedelta(minutes=50),
                claim_id=current.identity.name,
                capture_digest=digest,
                actor_id="owner",
            )
    assert store.history(current.identity.name) == ()
    # The cited Capture itself observed nothing new: it is not a re-observation.
    assert parse_capture_envelope(instance.body_store().read(cited, access=_ACCESS))


def _apply_synthetic(  # type: ignore[no-untyped-def]
    store, rows: list[tuple[str, str, str, datetime, datetime]], first_sequence: int
) -> None:
    """Project synthetic records as catch-up would, in recorded order."""

    with store._locked() as conn:
        for offset, (claim_id, capture, content, observed, recorded) in enumerate(rows):
            store._apply(
                conn,
                {
                    "claim_id": claim_id,
                    "capture_digest": capture,
                    "contract_digest": store.contract_for_tests,
                    "observed_content_digest": content,
                    "observed_at": _stamp(observed),
                    # Every admitted record names the Claim version it checked.
                    "claim_artifact_digest": getattr(store, "version_for_tests", ""),
                },
                first_sequence + offset,
                recorded,
            )


def _vm_steps(reader, read) -> int:  # type: ignore[no-untyped-def]
    """SQLite virtual-machine instructions one read executes."""

    steps = [0]

    def count() -> int:
        steps[0] += 1
        return 0

    conn = reader._connection()
    conn.set_progress_handler(count, 1)
    try:
        read()
    finally:
        conn.set_progress_handler(None, 0)
    return steps[0]


def test_the_freshness_lookup_is_bounded_by_cited_contents_not_history(tmp_path: Path) -> None:
    """One lineage observed thousands of times costs two seeks per cited content."""

    from cruxible_core.evidence.claim_reobservations import ReobservationKey, ReobservationReader

    instance, _owner = _freshness_world(tmp_path, stale_after=_HOUR)
    current = _current_claim(instance)
    _reobserve(instance, _START + timedelta(minutes=50))
    # A record is a verdict input outside the body store: remembered verdict
    # derivations key on its journal.
    assert "|reobservation:" in str(verdict_input_fingerprint(instance))
    store = ClaimReobservationStore(instance)
    (real,) = store.history(current.identity.name)
    store.contract_for_tests = real.contract_digest  # type: ignore[attr-defined]
    version = claim_artifact_digest(current).tagged
    store.version_for_tests = version  # type: ignore[attr-defined]
    replaced = "sha256:" + "2" * 64  # content a later revision no longer cites
    hourly = [
        (
            current.identity.name,
            "sha256:" + f"{i:060x}" + content[-4:],
            content,
            _START + timedelta(minutes=50, seconds=3 * i),
            _START + timedelta(minutes=50, seconds=3 * i + 30),
        )
        for i in range(1, 3000)
        for content in (real.observed_content_digest, replaced)
    ]
    _apply_synthetic(store, hourly, first_sequence=100)
    # The full history stays for audit.
    assert len(store.history(current.identity.name)) == 1 + 2 * 2999

    reader = ReobservationReader.of(instance)
    reader.probes = reader.rows_read = 0
    at = _START + timedelta(hours=2)
    from cruxible_core.storage.read_positions import ReadPositions, read_positions, reading_at

    positions = read_positions(instance)
    with reading_at(ReadPositions(positions.landing_log, positions.landing, 100 + len(hourly))):
        verdict = _verdict(instance, at)
    # Recorded by 2:00 means observed by 1:59:30 (the record at 50 min + 3 * 1390 s).
    (expiration,) = verdict.freshness_expirations
    assert expiration.reobserved_at == _START + timedelta(minutes=50, seconds=3 * 1390)
    assert verdict.verdict == "supported"
    # Whether the lineage was re-observed, then two seeks for the one cited content.
    assert reader.probes == 4
    assert reader.rows_read == 1
    key = ReobservationKey(
        "sha256:" + "f" * 64, real.contract_digest, real.observed_content_digest, version=version
    )
    current_read = _vm_steps(reader, lambda: reader.latest(current.identity.name, (key,), at))
    assert current_read < 400, current_read


@pytest.mark.parametrize("backfills", [100, 10_000])
def test_historical_reads_do_not_walk_late_backfills(tmp_path: Path, backfills: int) -> None:
    """Review F-016: records observed early but recorded late cost a read nothing."""

    from cruxible_core.evidence.claim_reobservations import ReobservationKey, ReobservationReader

    instance, _owner = _freshness_world(tmp_path, stale_after=_HOUR)
    claim = _current_claim(instance)
    _reobserve(instance, _START + timedelta(minutes=10))
    store = ClaimReobservationStore(instance)
    (real,) = store.history(claim.identity.name)
    store.contract_for_tests = real.contract_digest  # type: ignore[attr-defined]
    version = claim_artifact_digest(claim).tagged
    store.version_for_tests = version  # type: ignore[attr-defined]
    # Observed at +30 min, recorded at +2 h: valid backfills for a later instant.
    _apply_synthetic(
        store,
        [
            (
                claim.identity.name,
                "sha256:" + f"{i:064x}",
                real.observed_content_digest,
                _START + timedelta(minutes=30),
                _START + timedelta(hours=2),
            )
            for i in range(backfills)
        ],
        first_sequence=100,
    )
    reader = ReobservationReader.of(instance)
    key = ReobservationKey(
        "sha256:" + "f" * 64, real.contract_digest, real.observed_content_digest, version=version
    )
    at = _START + timedelta(minutes=40)
    reading = reader.latest(claim.identity.name, (key,), at)
    (selected,) = reading.evidence
    assert selected.observed_at == _START + timedelta(minutes=10)
    assert _START + timedelta(hours=2) in reading.boundaries
    later = reader.latest(claim.identity.name, (key,), _START + timedelta(hours=3))
    assert later.evidence[0].observed_at == _START + timedelta(minutes=30)
    steps = _vm_steps(reader, lambda: reader.latest(claim.identity.name, (key,), at))
    # Flat: the same handful of seeks with 100 backfills as with 10,000.
    print(f"late backfills={backfills} sqlite_vm_steps={steps}")
    assert steps < 400, (backfills, steps)


def test_old_verdict_and_receipt_bytes_are_unchanged(tmp_path: Path) -> None:
    instance, _owner = _freshness_world(tmp_path, stale_after=_HOUR)
    at = _START + timedelta(minutes=30)
    before = _verdict(instance, at)
    dumped = before.model_dump_json()
    assert "reobserved" not in dumped
    _reobserve(instance, _START + timedelta(minutes=50))
    # A verdict at an instant before any re-observation was recorded reproduces
    # byte for byte, and its committed expirations still verify.
    assert _verdict(instance, at).model_dump_json() == dumped
    (record,) = ClaimReobservationStore(instance).history(_current_claim(instance).identity.name)
    expiration = EvidenceFreshnessExpiration(
        capture_digest=before.freshness_expirations[0].capture_digest,
        observed_at=_START,
        expires_at=_START + timedelta(hours=1),
    )
    assert set(json.loads(expiration.model_dump_json())) == {
        "tag",
        "capture_digest",
        "observed_at",
        "expires_at",
    }
    reobservation = CaptureReobservationEvidence(
        cited_capture_digest=expiration.capture_digest,
        reobserving_capture_digest=record.capture_digest,
        observed_at=record.observed_at,
        recorded_at=record.recorded_at,
    )
    rule_and_captures = _verdict_inputs(instance)
    verify_claim_verdict_freshness(
        before,
        rule=rule_and_captures[0],
        captures=rule_and_captures[1],
        reobservations=(reobservation,),
    )
    recomputed = evaluate_claim_verdict(
        claim_statement_digest=before.claim_statement_digest,
        rule=rule_and_captures[0],
        evaluation_time=at,
        captures=rule_and_captures[1],
        attestations=(),
        providers={},
        reobservations=(reobservation,),
    )
    assert recomputed.freshness_expirations == before.freshness_expirations


def _fact_row(instance):  # type: ignore[no-untyped-def]
    facts = build_accepted_query_facts(instance, coordinate=instance.accepted_coordinate())
    # The work item's key Claim (its slug) is not the Claim under test.
    (row,) = [
        item
        for item in facts.claims
        if not item.accepted.claim.statement.predicate.endswith(".slug")
    ]
    return row


def _verdict_inputs(instance):  # type: ignore[no-untyped-def]
    row = _fact_row(instance)
    return row.rule, row.captures


def test_query_fact_rows_read_reobservations_at_the_evaluation_instant(tmp_path: Path) -> None:
    instance, _owner = _freshness_world(tmp_path, stale_after=_HOUR)
    at = _START + timedelta(hours=1)
    assert _fact_row(instance).reobservations_at(at) == ()
    _reobserve(instance, _START + timedelta(minutes=50))
    row = _fact_row(instance)
    # How a row reads freshness is not part of its bytes or its equality.
    assert "reobservation" not in row.model_dump_json()
    (item,) = row.reobservations_at(at)
    assert item.cited_capture_digest == row.captures[0].capture_digest
    assert item.observed_at == _START + timedelta(minutes=50)
    # Before the record was made it does not count.
    assert row.reobservations_at(_START + timedelta(minutes=40)) == ()


# -- interrupted appends (review F-010) ---------------------------------------


def _pending_same_content(instance, at: datetime) -> str:  # type: ignore[no-untyped-def]
    """Land a same-content Capture through submit without recording it."""

    saved: list[str] = []
    with pytest.MonkeyPatch.context() as patch:

        def stop_before_record(self, **kwargs):  # type: ignore[no-untyped-def]
            saved.append(kwargs["capture_digest"])

        patch.setattr(ClaimReobservationStore, "record", stop_before_record)
        _reobserve(instance, at)
    (digest,) = saved
    return digest


def _statuses(instance, claim, at: datetime) -> str:  # type: ignore[no-untyped-def]
    from cruxible_client.contracts.projection import AcceptedCoordinate
    from cruxible_core.service.discovery.claim_status import claim_resolution_statuses

    verdicts: dict[str, Any] = {}
    claim_resolution_statuses(
        instance,
        claims=(claim,),
        at=AcceptedCoordinate.from_internal(instance.accepted_coordinate()),
        evaluation_time=at,
        verdicts_by_identity=verdicts,
    )
    return str(verdicts[claim.identity.qualified].verdict)


@pytest.mark.parametrize("crash", ["after_append", "after_projection_commit"])
def test_an_interrupted_append_never_leaves_a_remembered_verdict_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, crash: str
) -> None:
    from cruxible_core.service.discovery.claim_status import reset_claim_resolution_memo

    instance, _owner = _freshness_world(tmp_path, stale_after=_HOUR)
    claim = _current_claim(instance)
    digest = _pending_same_content(instance, _START + timedelta(minutes=50))
    at = _START + timedelta(minutes=70)
    reset_claim_resolution_memo()
    # Warm the remembered derivation while the newer Capture is not yet recorded.
    assert _statuses(instance, claim, at) == "stale_evidence"
    before = verdict_input_fingerprint(instance)
    real_apply = ClaimReobservationStore._apply

    def interrupted(conn, payload, sequence, recorded_at):  # type: ignore[no-untyped-def]
        if crash == "after_projection_commit":
            real_apply(conn, payload, sequence, recorded_at)
            conn.commit()
        raise OSError(f"crash {crash}")

    store = ClaimReobservationStore(instance)
    with monkeypatch.context() as local:
        local.setattr(ClaimReobservationStore, "_apply", staticmethod(interrupted))
        with pytest.raises(OSError, match="crash"):
            _record(
                store,
                _START + timedelta(minutes=50),
                claim_id=claim.identity.name,
                capture_digest=digest,
                actor_id="owner",
            )
    # The journal is the authority: the fingerprint moved with the append itself,
    # so no remembered verdict is served before (or without) any recovery.
    assert verdict_input_fingerprint(instance) != before
    assert _statuses(instance, claim, at) == "supported"
    # Catch-up and a retry are the same record.
    assert len(store.history(claim.identity.name)) == 1
    _record(
        store,
        _START + timedelta(minutes=50),
        claim_id=claim.identity.name,
        capture_digest=digest,
        actor_id="owner",
    )
    assert len(store.history(claim.identity.name)) == 1
    assert _verdict(instance, at).verdict == "supported"
    assert _statuses(instance, claim, at) == "supported"


# -- admission at the live head (review F-011) --------------------------------


def test_a_record_for_a_retired_lineage_is_refused(tmp_path: Path) -> None:
    from cruxible_client.contracts.claims import claim_path, parse_claim
    from tests.core_support._published_world import retire_claim

    instance, owner = _freshness_world(tmp_path, stale_after=_HOUR)
    claim = _current_claim(instance)
    digest = _pending_same_content(instance, _START + timedelta(minutes=50))
    retire_claim(instance, owner, claim.identity.name)
    path = claim_path(claim.identity.name)
    head = instance.blob_at(instance.accepted_coordinate().git_oid, path)
    assert head is not None and parse_claim(head, path=path).lifecycle.state == "retired"
    store = ClaimReobservationStore(instance)
    with pytest.raises(ClaimReobservationRefused, match="retired"):
        _record(
            store,
            _START + timedelta(minutes=50),
            claim_id=claim.identity.name,
            capture_digest=digest,
            actor_id="owner",
        )
    assert store.history(claim.identity.name) == ()


def test_the_cited_capture_itself_and_a_capture_observed_later_are_refused(
    tmp_path: Path,
) -> None:
    instance, _owner = _freshness_world(tmp_path, stale_after=_HOUR)
    claim = _current_claim(instance)
    store = ClaimReobservationStore(instance)
    with pytest.raises(ClaimReobservationRefused, match="already cites"):
        _record(
            store,
            _START + timedelta(hours=1),
            claim_id=claim.identity.name,
            capture_digest=claim_citation_references(claim)[0].capture_digest,
            actor_id="owner",
        )
    digest = _pending_same_content(instance, _START + timedelta(minutes=50))
    with pytest.raises(ClaimReobservationRefused, match="after the re-observation"):
        _record(
            store,
            _START + timedelta(minutes=10),
            claim_id=claim.identity.name,
            capture_digest=digest,
            actor_id="owner",
        )
    assert store.history(claim.identity.name) == ()


def test_same_size_crash_tail_recovery_invalidates_a_remembered_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review F-013 probe: a recovered shorter frame filling the torn tail exactly."""

    import os

    from cruxible_core.exhaust.backends import journal_log_path
    from cruxible_core.service.discovery.claim_status import reset_claim_resolution_memo

    instance, _owner = _freshness_world(tmp_path, stale_after=_HOUR)
    claim = _current_claim(instance)
    digest = _pending_same_content(instance, _START + timedelta(minutes=50))
    store = ClaimReobservationStore(instance)
    log = journal_log_path(store.root, store.stream, "reobservations")
    write = os.write

    def partial(fd: int, content: bytes) -> int:
        if log.exists() and os.fstat(fd).st_ino == log.stat().st_ino:
            # Tear a longer frame at exactly the length a shorter actor's
            # otherwise identical record will occupy.
            write(fd, content[:-1000])
            raise OSError("interrupted journal frame")
        return write(fd, content)

    with monkeypatch.context() as local:
        local.setattr(os, "write", partial)
        with pytest.raises(OSError, match="interrupted journal frame"):
            _record(
                store,
                _START + timedelta(minutes=50),
                claim_id=claim.identity.name,
                capture_digest=digest,
                actor_id="x" * 1005,
            )
    assert store.history(claim.identity.name) == ()
    reset_claim_resolution_memo()
    at = _START + timedelta(minutes=70)
    assert _statuses(instance, claim, at) == "stale_evidence"
    torn_size = log.stat().st_size
    _record(
        store,
        _START + timedelta(minutes=50),
        claim_id=claim.identity.name,
        capture_digest=digest,
        actor_id="owner",
    )
    assert len(store.history(claim.identity.name)) == 1
    assert log.stat().st_size == torn_size  # the recovered log is the same size
    assert _verdict(instance, at).verdict == "supported"
    assert _statuses(instance, claim, at) == "supported"


# -- the accepted head held through admission and append (review F-014) ------


@pytest.mark.parametrize("change", ["retirement", "citation_replacement"])
def test_an_acceptance_cannot_land_between_admission_and_append(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """An acceptance started mid-admission waits until the record is durable."""

    from concurrent.futures import ThreadPoolExecutor

    from cruxible_client.contracts.claims import claim_path, parse_claim
    from tests.core_support._published_world import retire_claim
    from tests.test_integration.test_next_closed_loop import _revise_claim

    instance, owner = _freshness_world(
        tmp_path,
        stale_after=_HOUR,
        revision_evidence="replace" if change == "citation_replacement" else None,
    )
    claim = _current_claim(instance)
    digest = _pending_same_content(instance, _START + timedelta(minutes=50))
    head_before = instance.accepted_coordinate().git_oid
    admitted = ClaimReobservationStore._admissible
    seen: dict[str, Any] = {}

    def accept() -> None:
        if change == "retirement":
            retire_claim(instance, owner, claim.identity.name)
        else:
            _revise_claim(instance, owner, timestamp="2026-08-16T20:55:00.000000Z", value="done")

    with ThreadPoolExecutor(max_workers=1) as pool:

        def interleave(self, **kwargs):  # type: ignore[no-untyped-def]
            result = admitted(self, **kwargs)
            seen["future"] = future = pool.submit(accept)
            # The acceptance cannot finish while the head is held.
            try:
                future.result(timeout=1.0)
            except TimeoutError:
                seen["blocked"] = True
            seen["head_at_append"] = instance.accepted_coordinate().git_oid
            return result

        monkeypatch.setattr(ClaimReobservationStore, "_admissible", interleave)
        store = ClaimReobservationStore(instance)
        _record(
            store,
            _START + timedelta(minutes=50),
            claim_id=claim.identity.name,
            capture_digest=digest,
            actor_id="owner",
        )
        seen["future"].result(timeout=60)
    assert seen.get("blocked") is True
    assert seen["head_at_append"] == head_before
    # The record was made against the head it was admitted at; the change landed after.
    assert len(store.history(claim.identity.name)) == 1
    assert instance.accepted_coordinate().git_oid != head_before
    path = claim_path(claim.identity.name)
    after = parse_claim(
        instance.blob_at(instance.accepted_coordinate().git_oid, path) or b"", path=path
    )
    if change == "retirement":
        assert after.lifecycle.state == "retired"
    else:
        assert after.backing.capture_digests != claim.backing.capture_digests


def test_a_head_moved_by_another_process_is_judged_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    instance, _owner = _freshness_world(tmp_path, stale_after=_HOUR)
    claim = _current_claim(instance)
    digest = _pending_same_content(instance, _START + timedelta(minutes=50))
    real = type(instance).holding_accepted_head
    from contextlib import contextmanager

    @contextmanager
    def moved(self):  # type: ignore[no-untyped-def]
        with real(self):
            yield "0" * 64  # the ledger's main is not the verified coordinate

    monkeypatch.setattr(type(instance), "holding_accepted_head", moved)
    store = ClaimReobservationStore(instance)
    with pytest.raises(ClaimReobservationRefused, match="moved"):
        _record(
            store,
            _START + timedelta(minutes=50),
            claim_id=claim.identity.name,
            capture_digest=digest,
            actor_id="owner",
        )
    assert store.history(claim.identity.name) == ()


# -- the reader follows its projection file (review F-015) --------------------


@pytest.mark.parametrize("how", ["deleted", "replaced"])
def test_a_warmed_reader_follows_a_rebuilt_projection(tmp_path: Path, how: str) -> None:
    from cruxible_core.evidence.claim_reobservations import ReobservationReader

    instance, _owner = _freshness_world(tmp_path, stale_after=_HOUR)
    claim = _current_claim(instance)
    _reobserve(instance, _START + timedelta(minutes=50))
    assert _verdict(instance, _START + timedelta(minutes=70)).verdict == "supported"
    reader = ReobservationReader.of(instance)
    assert reader.sequence(claim.identity.name) == 1
    store = ClaimReobservationStore(instance)
    if how == "deleted":
        store.path.unlink()
        # Rebuilt from the journal by the next store open.
        assert len(store.history(claim.identity.name)) == 1
    else:
        staged = store.path.with_name("replacement.sqlite3")
        store.path.rename(staged)
        assert len(store.history(claim.identity.name)) == 1  # rebuilt in place
        store.path.unlink()
        staged.rename(store.path)  # an older copy put back: a different file
    _reobserve(instance, _START + timedelta(minutes=100))
    assert len(store.history(claim.identity.name)) == 2
    assert reader.sequence(claim.identity.name) == 2
    verdict = _verdict(instance, _START + timedelta(minutes=130))
    assert verdict.verdict == "supported", verdict
    (expiration,) = verdict.freshness_expirations
    assert expiration.reobserved_at == _START + timedelta(minutes=100)


def _quiesce_background_threads(instance) -> None:  # type: ignore[no-untyped-def]
    """Drain the write path's background git refresh before forking.

    Each write above (``_freshness_world``, ``_reobserve``) queues a refresh
    on a named ``workspace-advertiser-*`` thread that shells out to git (CI
    round 9: a child forked while that thread is mid-refresh can copy a lock
    it holds into the child in a state no thread there will ever release).
    These fork probes only care about the reader's own lock, so every other
    background thread a write started must be gone -- not merely scheduled --
    before ``os.fork()`` runs.
    """

    import threading

    instance.settled_workspace_advertisement()
    for thread in threading.enumerate():
        if thread is threading.current_thread():
            continue
        if thread.name.startswith("workspace-advertiser-"):
            thread.join(timeout=10)
            assert not thread.is_alive(), f"{thread.name} still running before fork"


def _wait_for_forked_child(pid: int, *, timeout: float = 10.0) -> int:
    """Reap ``pid`` within ``timeout`` seconds; kill and fail cleanly if it hangs.

    A forked child stuck on an inherited lock must never again turn into a
    900s pytest-timeout hang that blocks the whole CI job (round 10): poll
    instead of blocking on ``os.waitpid``, and kill the child once the bound
    is up so the test fails fast with a clear message.
    """

    import os
    import signal
    import time

    deadline = time.monotonic() + timeout
    while True:
        reaped_pid, status = os.waitpid(pid, os.WNOHANG)
        if reaped_pid == pid:
            return status
        if time.monotonic() >= deadline:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
            pytest.fail(f"forked child {pid} did not exit within {timeout}s; killed it")
        time.sleep(0.05)


def test_a_forked_child_does_not_inherit_the_reader_lock(tmp_path: Path) -> None:
    """Reviewer fork probe: the parent holds the reader's lock at fork time."""

    import os
    import signal
    import warnings

    from cruxible_core.evidence.claim_reobservations import ReobservationReader

    if not hasattr(os, "fork"):
        pytest.skip("no fork on this platform")
    instance, _owner = _freshness_world(tmp_path, stale_after=_HOUR)
    claim = _current_claim(instance)
    _reobserve(instance, _START + timedelta(minutes=50))
    reader = ReobservationReader.of(instance)
    assert reader.sequence(claim.identity.name) == 1
    _quiesce_background_threads(instance)
    reader._lock.acquire()
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            pid = os.fork()
        if pid == 0:
            signal.signal(signal.SIGALRM, lambda *args: os._exit(42))
            signal.alarm(5)
            code = 0 if reader.sequence(claim.identity.name) == 1 else 3
            os._exit(code)
    finally:
        reader._lock.release()
    status = _wait_for_forked_child(pid)
    assert os.waitstatus_to_exitcode(status) == 0


# -- one recording instant per record (review F-017) --------------------------


def _dump(store) -> list[str]:  # type: ignore[no-untyped-def]
    with store._locked() as conn:
        return list(conn.iterdump())


def test_the_recording_instant_is_the_daemon_clock_at_append_raised_monotone(
    tmp_path: Path,
) -> None:
    from cruxible_core.exhaust.backends import LocalJournalBackend

    instance, _owner = _freshness_world(tmp_path, stale_after=_HOUR)
    claim = _current_claim(instance)
    captures = [
        _pending_same_content(instance, _START + timedelta(minutes=minute))
        for minute in (30, 35, 45)
    ]
    store = ClaimReobservationStore(instance)
    # The daemon's clock regresses after the first record.
    stamps = []
    for capture, minute in zip(captures, (120, 50, 130), strict=True):
        made = _record(
            store,
            _START + timedelta(minutes=minute),
            claim_id=claim.identity.name,
            capture_digest=capture,
            actor_id="owner",
        )
        assert made is not None
        stamps.append(made.recorded_at)
    assert stamps == [
        _START + timedelta(minutes=120),
        _START + timedelta(minutes=120),
        _START + timedelta(minutes=130),
    ]
    # That one instant is the journal record's own recorded_at, and the audit's.
    journal = LocalJournalBackend(store.root)
    recorded = [
        stored.record.recorded_at
        for stored in journal.select_records(store.stream, partition_id="reobservations")
    ]
    assert recorded == stamps
    assert sorted(item.recorded_at for item in store.history(claim.identity.name)) == stamps
    # The incremental projection and one rebuilt from the journal are the same bytes.
    incremental = _dump(store)
    store.path.unlink()
    assert _dump(store) == incremental


def test_a_journal_out_of_recorded_order_is_refused_as_corrupt(tmp_path: Path) -> None:
    from cruxible_core.evidence.claim_reobservations import ClaimReobservationJournalCorrupt

    instance, _owner = _freshness_world(tmp_path, stale_after=_HOUR)
    claim = _current_claim(instance)
    later = _pending_same_content(instance, _START + timedelta(minutes=50))
    earlier = _pending_same_content(instance, _START + timedelta(minutes=30))
    store = ClaimReobservationStore(instance)
    _record(
        store,
        _START + timedelta(hours=2),
        claim_id=claim.identity.name,
        capture_digest=later,
        actor_id="owner",
    )
    # A writer that is not this store's: an append stamped before the last record.
    with store._locked() as conn:
        conn.execute("UPDATE progress SET recorded_us=0")
    _record(
        store,
        _START + timedelta(minutes=40),
        claim_id=claim.identity.name,
        capture_digest=earlier,
        actor_id="owner",
    )
    store.path.unlink()
    with pytest.raises(ClaimReobservationJournalCorrupt, match="before"):
        store.history(claim.identity.name)


def test_preview_and_commit_agree_after_the_clock_goes_back(tmp_path: Path) -> None:
    """Review F-018 probe: a later stamp never relaxes the observed-after-now check."""

    from cruxible_core.evidence.claim_reobservations import ReobservationReader
    from cruxible_core.storage.preview_fence import previewing

    instance, _owner = _freshness_world(tmp_path, stale_after=_HOUR)
    claim = _current_claim(instance)
    first = _pending_same_content(instance, _START + timedelta(minutes=30))
    future = _pending_same_content(instance, _START + timedelta(minutes=45))
    store = ClaimReobservationStore(instance)
    _record(
        store,
        _START + timedelta(hours=2),
        claim_id=claim.identity.name,
        capture_digest=first,
        actor_id="owner",
    )
    # The clock has gone back to +40: the Capture observed at +45 is in its future.
    attempt: dict[str, Any] = {
        "claim_id": claim.identity.name,
        "capture_digest": future,
        "actor_id": "owner",
    }
    instance.recording_clock = lambda: _START + timedelta(minutes=40)
    with previewing():
        with pytest.raises(ClaimReobservationRefused, match="after"):
            store.record(**attempt)
    with pytest.raises(ClaimReobservationRefused, match="after"):
        store.record(**attempt)
    # After a restart (a fresh store and reader over a rebuilt projection) too.
    store.path.unlink()
    ReobservationReader._cache.clear()
    restarted = ClaimReobservationStore(instance)
    with pytest.raises(ClaimReobservationRefused, match="after"):
        restarted.record(**attempt)
    assert len(restarted.history(claim.identity.name)) == 1
    # Within the clock's actual instant it is admitted, stamped at the last record's.
    made = _record(restarted, _START + timedelta(minutes=50), **attempt)
    assert made is not None and made.recorded_at == _START + timedelta(hours=2)


def test_a_reader_outside_the_cache_resets_before_its_inherited_lock(tmp_path: Path) -> None:
    """Review F-019 probe: a directly constructed reader, forked with its lock held."""

    import os
    import signal
    import warnings

    from cruxible_core.evidence.claim_reobservations import ReobservationReader

    if not hasattr(os, "fork"):
        pytest.skip("no fork on this platform")
    instance, _owner = _freshness_world(tmp_path, stale_after=_HOUR)
    claim = _current_claim(instance)
    _reobserve(instance, _START + timedelta(minutes=50))
    reader = ReobservationReader(instance)
    assert reader.sequence(claim.identity.name) == 1
    assert reader not in ReobservationReader._cache.values()
    _quiesce_background_threads(instance)
    reader._lock.acquire()
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            pid = os.fork()
        if pid == 0:
            signal.signal(signal.SIGALRM, lambda *args: os._exit(42))
            signal.alarm(5)
            code = 0 if reader.sequence(claim.identity.name) == 1 else 3
            os._exit(code)
    finally:
        reader._lock.release()
    status = _wait_for_forked_child(pid)
    assert os.waitstatus_to_exitcode(status) == 0


# -- the clock read at the append boundary (review F-020) ---------------------


@pytest.mark.parametrize("drift", ["advances", "regresses"])
def test_the_clock_is_read_after_admission_work_at_the_append(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, drift: str
) -> None:
    """Review F-020 probe: the stamp is the clock at the append, not before admission."""

    from cruxible_core.exhaust.backends import LocalJournalBackend
    from cruxible_core.storage.material_reservations import ProcedureMaterialReservationStore

    instance, _owner = _freshness_world(tmp_path, stale_after=_HOUR)
    claim = _current_claim(instance)
    capture = _pending_same_content(instance, _START + timedelta(minutes=50))
    start, end = (
        (_START + timedelta(minutes=50), _START + timedelta(minutes=90))
        if drift == "advances"
        else (_START + timedelta(minutes=90), _START + timedelta(minutes=55))
    )
    actual = {"now": start}
    instance.recording_clock = lambda: actual["now"]
    at = _START + timedelta(minutes=70)
    before = _verdict(instance, at)
    verify = ClaimReobservationStore._admissible
    recover = ProcedureMaterialReservationStore.recover_run_material

    def slow_verify(self, **kwargs):  # type: ignore[no-untyped-def]
        result = verify(self, **kwargs)
        actual["now"] = start + (end - start) / 2
        return result

    def slow_recover(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        result = recover(self, *args, **kwargs)
        actual["now"] = end
        return result

    monkeypatch.setattr(ClaimReobservationStore, "_admissible", slow_verify)
    monkeypatch.setattr(ProcedureMaterialReservationStore, "recover_run_material", slow_recover)
    store = ClaimReobservationStore(instance)
    made = store.record(claim_id=claim.identity.name, capture_digest=capture, actor_id="owner")
    assert made is not None and made.recorded_at == end
    (journaled,) = LocalJournalBackend(store.root).select_records(
        store.stream, partition_id="reobservations"
    )
    assert journaled.record.recorded_at == end
    (audited,) = store.history(claim.identity.name)
    assert audited.recorded_at == end
    after = _verdict(instance, at)
    if drift == "advances":
        # Durable only at +90: a verdict at +70 is what it was before.
        assert after.model_dump(mode="json") == before.model_dump(mode="json")
    else:
        assert after.verdict == "supported"


def test_a_follower_reads_only_the_records_past_its_cursor(tmp_path: Path) -> None:
    instance, _owner = _freshness_world(tmp_path, stale_after=_HOUR)
    claim_id = _current_claim(instance).identity.name
    store = ClaimReobservationStore(instance)
    root, exhaust = instance.root, instance.descriptor.storage.exhaust
    instance_id = instance.descriptor.instance_id
    assert store.records_after(0) == ()
    assert reobservation_journal_identity(root, exhaust=exhaust, instance_id=instance_id) is None

    _reobserve(instance, _START + timedelta(hours=0.5))
    first = reobservation_journal_identity(root, exhaust=exhaust, instance_id=instance_id)
    assert first is not None
    assert store.records_after(0) == ((1, claim_id),)
    _reobserve(instance, _START + timedelta(hours=1))
    second = reobservation_journal_identity(root, exhaust=exhaust, instance_id=instance_id)
    assert second is not None
    # The same log file; every append moves its signature.
    assert second[0] == first[0] and second[1] != first[1]
    assert store.records_after(1) == ((2, claim_id),)
    assert store.records_after(2) == ()


# -- a batch's absence set keeps every admitted call (review 2g F-001) ---------


def _append_batch(store, recorded: datetime, groups: list[dict[str, Any]]) -> None:  # type: ignore[no-untyped-def]
    """Append one batch record stamped ``recorded`` and project it, as ``record_many`` does."""

    payload = {"tag": "cruxible-claim-reobservation-batch-v1", "groups": groups}
    with store._locked(create=True) as conn:
        journal, bodies, head = store._writer_head()
        stored = store._append(
            journal,
            bodies,
            head,
            payload,
            accepted=store.instance.accepted_coordinate(),
            actor_id="owner",
            now=recorded,
        )
        store._apply_batch(conn, payload, stored.record.sequence, stored.record.recorded_at)
        store._mark_applied(conn, stored)


def test_a_delayed_older_absence_call_keeps_its_history_repeat_and_settlement(
    tmp_path: Path,
) -> None:
    """Codex round 7 F-001: a call observed at 20 (ending 40) is recorded at 50,
    then a delayed call observed at 10 (ending 15) at 60. The set projection
    answers as the per-Claim projection of the same records does: both calls in
    history, the delayed one recognized as a repeat and found for a deadline of
    15, and live freshness still the observation at 20."""

    from cruxible_core.evidence.claim_reobservations import ReobservationKey, ReobservationReader

    instance, _owner = _freshness_world(tmp_path, stale_after=_HOUR)
    store = ClaimReobservationStore(instance)
    contract, content = "sha256:" + "1" * 64, "sha256:" + "2" * 64
    version = "sha256:" + "3" * 64
    newer, older = "sha256:" + "a" * 64, "sha256:" + "b" * 64

    def minutes(value: int) -> datetime:
        return _START + timedelta(minutes=value)

    def groups(capture: str, observed: int, ended: int) -> list[dict[str, Any]]:
        shared = {
            "capture_digest": capture,
            "contract_digest": contract,
            "observed_content_digest": content,
            "capture_content_digest": content,
            "observed_at": _stamp(minutes(observed)),
            "latest": _stamp(minutes(ended)),
        }
        return [
            # Without an absence extraction a group projects per Claim; with
            # one, as a set and a point.
            {**shared, "claims": [["CLM-individual", version]]},
            {**shared, "extraction": {"absence": {}}, "claims": [["CLM-batched", version]]},
        ]

    _append_batch(store, minutes(50), groups(newer, 20, 40))
    _append_batch(store, minutes(60), groups(older, 10, 15))
    reader = ReobservationReader(instance)
    key = (ReobservationKey(newer, contract, content, shared=False, version=version),)

    def answers(claim_id: str) -> dict[str, Any]:
        with store._locked() as conn:
            repeat = store._known(conn, claim_id, version, older, (minutes(10), minutes(15)))
        settled = reader.latest_version_record(claim_id, version, observed_by=minutes(15))
        assert settled is not None
        return {
            "history": sorted(
                (item.capture_digest, item.observed_at, item.recorded_at)
                for item in store.history(claim_id)
            ),
            "repeat": repeat,
            "settled": (settled.record.capture_digest, settled.record.observed_at),
            "settled_sequence": settled.sequence,
            "none_before": reader.latest_version_record(claim_id, version, observed_by=minutes(9)),
            "fresh": [
                [
                    (item.reobserving_capture_digest, item.observed_at, item.recorded_at)
                    for item in reader.latest(claim_id, key, minutes(at)).evidence
                ]
                for at in (45, 55, 65)
            ],
            "sequence": reader.sequence(claim_id),
        }

    individual, batched = answers("CLM-individual"), answers("CLM-batched")
    assert batched == individual
    assert [observed for _capture, observed, _recorded in batched["history"]] == [
        minutes(20),
        minutes(10),
    ]
    assert batched["repeat"] is not None
    assert batched["settled"] == (older, minutes(10)) and batched["settled_sequence"] == 2
    # The older call recorded later never moves live freshness back.
    step = [(newer, minutes(20), minutes(50))]
    assert batched["fresh"] == [[], step, step]
    # Rebuilt from the journal, the projection is the same bytes.
    incremental = _dump(store)
    store.path.unlink()
    assert _dump(store) == incremental


# -- a journal lost or replaced under a kept projection (journal-loss P1s) -----


def _move_journal(store, aside: Path) -> None:  # type: ignore[no-untyped-def]
    """Move the journal (its log and its locator index) out of the store's
    directory; the projection stays."""

    aside.mkdir()
    for entry in list(store.root.iterdir()):
        if not entry.name.startswith(store.path.name):
            entry.rename(aside / entry.name)


def _restore_journal(store, aside: Path) -> None:  # type: ignore[no-untyped-def]
    import shutil

    for entry in list(aside.iterdir()):
        current = store.root / entry.name
        if current.is_dir():
            shutil.rmtree(current)
        elif current.exists():
            current.unlink()
        entry.rename(current)


def test_a_journal_lost_then_restored_under_a_kept_projection_rebuilds_it(
    tmp_path: Path,
) -> None:
    """The projection is disposable: a journal behind what it applied, or one
    that does not continue it, rebuilds it from the journal. New records are
    never applied under sequences the lost journal's records held, and the
    restored journal is read again without a refusal."""

    from cruxible_core.evidence.claim_reobservations import ReobservationReader

    (tmp_path / "world").mkdir()
    instance, _owner = _freshness_world(tmp_path / "world", stale_after=_HOUR)
    claim_id = _current_claim(instance).identity.name
    store = ClaimReobservationStore(instance)
    reader = ReobservationReader.of(instance)
    for minute in (20, 40, 50):
        _reobserve(instance, _START + timedelta(minutes=minute))
    original = _dump(store)
    assert reader.sequence(claim_id) == 3
    assert _verdict(instance, _START + timedelta(minutes=100)).verdict == "supported"

    # The journal is lost and the projection kept: nothing is recorded any more.
    _move_journal(store, tmp_path / "aside")
    assert reader.sequence(claim_id) == 0
    assert _verdict(instance, _START + timedelta(minutes=100)).verdict == "stale_evidence"
    assert store.history(claim_id) == ()

    # A new record starts the new journal at sequence 1: it is the only record
    # the projection holds, exactly as a projection built from that journal.
    _reobserve(instance, _START + timedelta(minutes=110))
    (only,) = store.history(claim_id)
    assert only.observed_at == _START + timedelta(minutes=110)
    assert reader.sequence(claim_id) == 1
    verdict = _verdict(instance, _START + timedelta(minutes=130))
    assert verdict.verdict == "supported", verdict
    replaced = _dump(store)
    store.path.unlink()
    assert _dump(store) == replaced

    # The lost journal is put back over the new one: its three records are not
    # a continuation of the one applied. Reads rebuild, and never refuse.
    _restore_journal(store, tmp_path / "aside")
    assert reader.sequence(claim_id) == 3
    assert _verdict(instance, _START + timedelta(minutes=100)).verdict == "supported"
    assert sorted(item.observed_at for item in store.history(claim_id)) == [
        _START + timedelta(minutes=minute) for minute in (20, 40, 50)
    ]
    assert _dump(store) == original
    # And the store appends to it again.
    _reobserve(instance, _START + timedelta(minutes=140))
    assert reader.sequence(claim_id) == 4
    assert len(store.history(claim_id)) == 4


def test_a_warmed_reader_rereads_a_journal_that_went_away_and_came_back(tmp_path: Path) -> None:
    """The reader last read the journal that is restored: it still catches up,
    because the projection was rebuilt for another journal while it was gone."""

    from cruxible_core.evidence.claim_reobservations import ReobservationReader

    (tmp_path / "world").mkdir()
    instance, _owner = _freshness_world(tmp_path / "world", stale_after=_HOUR)
    claim_id = _current_claim(instance).identity.name
    store = ClaimReobservationStore(instance)
    reader = ReobservationReader.of(instance)
    for minute in (20, 40, 50):
        _reobserve(instance, _START + timedelta(minutes=minute))
    assert reader.sequence(claim_id) == 3
    _move_journal(store, tmp_path / "aside")
    assert reader.sequence(claim_id) == 0
    _reobserve(instance, _START + timedelta(minutes=110))  # the projection now holds 1 record
    _restore_journal(store, tmp_path / "aside")
    assert reader.sequence(claim_id) == 3


def test_a_locator_index_that_outlived_its_log_is_an_empty_journal(tmp_path: Path) -> None:
    """Review finding 2: a crash can keep the journal's locator index and lose
    the log it locates (a first append commits the locator without the log
    being durable). The log is the authority: the journal is then empty, the
    kept projection is rebuilt to nothing, and the next record is sequence 1."""

    from cruxible_core.evidence.claim_reobservations import _PARTITION, ReobservationReader
    from cruxible_core.exhaust.backends import journal_log_path

    (tmp_path / "world").mkdir()
    instance, _owner = _freshness_world(tmp_path / "world", stale_after=_HOUR)
    claim_id = _current_claim(instance).identity.name
    store = ClaimReobservationStore(instance)
    reader = ReobservationReader.of(instance)
    for minute in (20, 40, 50):
        _reobserve(instance, _START + timedelta(minutes=minute))
    assert store.head_sequence() == 3

    # Only the log is lost: its locator index and the projection survive.
    journal_log_path(store.root, store.stream, _PARTITION).unlink()
    assert (store.root / "event-index.sqlite3").exists() and store.path.exists()
    assert store.head_sequence() == 0
    assert store.history(claim_id) == ()
    assert store.records_after(0) == ()
    assert reader.sequence(claim_id) == 0
    assert _verdict(instance, _START + timedelta(minutes=100)).verdict == "stale_evidence"

    _reobserve(instance, _START + timedelta(minutes=110))
    assert store.head_sequence() == 1
    (only,) = store.history(claim_id)
    assert only.observed_at == _START + timedelta(minutes=110)
    assert reader.sequence(claim_id) == 1
    replaced = _dump(store)
    store.path.unlink()
    assert _dump(store) == replaced


def test_an_interrupted_projection_reset_never_mixes_two_journals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review finding 3: the reset on divergence is interrupted after the
    progress and applied marks are dropped. The next open still sees the old
    projection whole, resets again, and holds only the journal's records."""

    import shutil
    import sqlite3

    (tmp_path / "world").mkdir()
    instance, _owner = _freshness_world(tmp_path / "world", stale_after=_HOUR)
    claim_id = _current_claim(instance).identity.name
    store = ClaimReobservationStore(instance)
    for minute in (20, 40, 50):
        _reobserve(instance, _START + timedelta(minutes=minute))
    assert len(store.history(claim_id)) == 3
    kept = tmp_path / "kept.sqlite3"
    shutil.copy(store.path, kept)

    # Another journal, of one record, and the projection built from it.
    _move_journal(store, tmp_path / "aside")
    _reobserve(instance, _START + timedelta(minutes=110))
    expected = _dump(store)
    # The first journal's projection is kept over the second journal.
    shutil.copy(kept, store.path)

    class Interrupted(sqlite3.Connection):
        def execute(self, sql, *parameters):  # type: ignore[no-untyped-def]
            if sql == "DROP TABLE IF EXISTS reobservations":
                raise KeyboardInterrupt
            return super().execute(sql, *parameters)

    connect = sqlite3.connect

    def interrupted(database, *args, **kwargs):  # type: ignore[no-untyped-def]
        if str(database) == str(store.path):
            kwargs["factory"] = Interrupted
        return connect(database, *args, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(sqlite3, "connect", interrupted)
        with pytest.raises(KeyboardInterrupt):
            store.history(claim_id)

    (only,) = store.history(claim_id)
    assert only.observed_at == _START + timedelta(minutes=110)
    assert _dump(store) == expected


def test_a_retained_record_whose_payload_is_gone_is_skipped_not_a_failed_open(
    tmp_path: Path,
) -> None:
    """Review finding 5: a journal frame outlives its CAS payload (best-effort
    exhaust), and the projection is rebuilt (here by a schema upgrade). The
    record projects nothing and is named unavailable; every other record is
    served, and the followers read past it."""

    import sqlite3

    from cruxible_core.evidence.claim_reobservations import _PARTITION, ReobservationReader
    from cruxible_core.exhaust.backends import LocalJournalBackend

    (tmp_path / "world").mkdir()
    instance, _owner = _freshness_world(tmp_path / "world", stale_after=_HOUR)
    claim_id = _current_claim(instance).identity.name
    store = ClaimReobservationStore(instance)
    for minute in (20, 40, 50):
        _reobserve(instance, _START + timedelta(minutes=minute))
    records = LocalJournalBackend(store.root).select_records(store.stream, partition_id=_PARTITION)
    lost = records[1].record.payload_digest
    instance.body_store()._path(lost).unlink()
    # An earlier build's projection: the open drops it and replays the journal.
    with sqlite3.connect(store.path) as conn:
        conn.execute("PRAGMA user_version=19")

    assert sorted(item.observed_at for item in store.history(claim_id)) == [
        _START + timedelta(minutes=20),
        _START + timedelta(minutes=50),
    ]
    assert store.unavailable() == ((2, lost),)
    assert ReobservationReader.of(instance).sequence(claim_id) == 3
    assert _verdict(instance, _START + timedelta(minutes=100)).verdict == "supported"
    assert [sequence for sequence, _claim in store.records_after(0)] == [1, 3]
    store.observed_after(0)
    # The next open applies nothing again, and the store still appends.
    assert store.unavailable() == ((2, lost),)
    _reobserve(instance, _START + timedelta(minutes=110))
    assert len(store.history(claim_id)) == 3


def test_record_preserves_non_utc_clock_offset_on_returned_observed_at(tmp_path: Path) -> None:
    """Single-record return preserves the recording clock's offset when clamped by call."""

    instance, _owner = _freshness_world(tmp_path, stale_after=_HOUR)
    claim_id = _current_claim(instance).identity.name
    fresh_capture = _pending_same_content(instance, _START + timedelta(minutes=20))
    ist = timezone(timedelta(hours=5, minutes=30))
    clock_at = datetime(2026, 8, 17, 22, 12, 10, 987654, tzinfo=ist)
    call_start = clock_at + timedelta(seconds=1)
    call_end = clock_at + timedelta(seconds=2)
    store = ClaimReobservationStore(instance)

    recorded = _record(
        store,
        clock_at,
        claim_id=claim_id,
        capture_digest=fresh_capture,
        actor_id="owner",
        call=(call_start, call_end),
    )

    assert recorded is not None
    assert recorded.observed_at == clock_at
    assert recorded.observed_at.utcoffset() == timedelta(hours=5, minutes=30)
    assert recorded.recorded_at == clock_at
    assert recorded.recorded_at.utcoffset() == timedelta(hours=5, minutes=30)
