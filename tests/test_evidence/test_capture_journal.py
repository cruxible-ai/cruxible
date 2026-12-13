"""Frozen verifier tests for retired Capture landing cursors, partitions, and replay."""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from cruxible_client.contracts._legacy.capture_landing import (
    CaptureCursor,
    CaptureJournalError,
    build_capture_landing_event,
    capture_landing_idempotency_key,
    capture_partition_id,
    verify_capture_landing_replay,
)
from cruxible_client.contracts.captures import build_cas_capture
from tests.core_support._pc_c_support import (
    NOW,
    body_store,
    capture_contract,
    digest,
    provider,
    provider_run,
)


def _capture(tmp_path: Path, run_id: str = "provider-run-1"):
    contract = capture_contract()
    provider_artifact = provider(contract)
    result = build_cas_capture(
        store=body_store(tmp_path),
        contract=contract,
        source_body=b'{"order_id":"ord-482"}',
        run_coordinate=provider_run(provider_artifact, run_id=run_id),
        run_receipt_digest=digest("test-receipt", run_id),
        producer=provider_artifact.identity,
        producer_binding_digest=digest("test-binding", "orders"),
        observed_at=NOW,
    )
    return result.envelope


def test_frozen_landing_event_cursor_round_trips_and_replays() -> None:
    with TemporaryDirectory() as directory:
        envelope = _capture(Path(directory))
        key = capture_landing_idempotency_key(
            instance_id="inst-journal",
            envelope=envelope,
        )
        event = build_capture_landing_event(
            instance_id="inst-journal",
            envelope=envelope,
            sequence=0,
            previous_event_digest=None,
            landed_at=NOW,
            idempotency_key=key,
        )
        assert capture_landing_idempotency_key(instance_id="inst-journal", envelope=envelope) == key
        assert CaptureCursor.parse(event.cursor).render() == event.cursor
        assert verify_capture_landing_replay(
            (event,), envelopes={event.capture_digest: envelope}
        ) == (event,)
        with pytest.raises(CaptureJournalError):
            verify_capture_landing_replay(
                (event.model_copy(update={"event_id": "1" * 64}),),
                envelopes={event.capture_digest: envelope},
            )


def test_partitions_have_independent_sequences(tmp_path: Path) -> None:
    first_envelope = _capture(tmp_path / "one", run_id="run-one")
    second_envelope = first_envelope.model_copy(
        update={"producer_binding_digest": digest("test-binding", "other")}
    )
    assert capture_partition_id(
        instance_id="inst-journal", envelope=first_envelope
    ) != capture_partition_id(instance_id="inst-journal", envelope=second_envelope)
    events = tuple(
        build_capture_landing_event(
            instance_id="inst-journal",
            envelope=envelope,
            sequence=0,
            previous_event_digest=None,
            landed_at=NOW,
            idempotency_key=capture_landing_idempotency_key(
                instance_id="inst-journal",
                envelope=envelope,
            ),
        )
        for envelope in (first_envelope, second_envelope)
    )
    assert [event.sequence for event in events] == [0, 0]
    assert events[0].partition_id != events[1].partition_id
    assert (
        verify_capture_landing_replay(
            events,
            envelopes={
                events[0].capture_digest: first_envelope,
                events[1].capture_digest: second_envelope,
            },
        )
        == events
    )


def test_replay_deduplicates_exact_retries_and_refuses_fresh_sequence_key_reuse(
    tmp_path: Path,
) -> None:
    envelope = _capture(tmp_path)
    key = capture_landing_idempotency_key(
        instance_id="inst-journal",
        envelope=envelope,
    )
    first = build_capture_landing_event(
        instance_id="inst-journal",
        envelope=envelope,
        sequence=0,
        previous_event_digest=None,
        landed_at=NOW,
        idempotency_key=key,
    )
    envelopes = {first.capture_digest: envelope}

    # Exact duplicate event in the replay stream deduplicates cleanly.
    assert verify_capture_landing_replay((first, first), envelopes=envelopes) == (first,)

    # Reusing the same idempotency key at a fresh sequence with a valid chain digest refuses.
    repeated_fresh = build_capture_landing_event(
        instance_id="inst-journal",
        envelope=envelope,
        sequence=1,
        previous_event_digest=first.event_id,
        landed_at=NOW,
        idempotency_key=key,
    )
    with pytest.raises(CaptureJournalError, match="changed an event object"):
        verify_capture_landing_replay((first, repeated_fresh), envelopes=envelopes)
