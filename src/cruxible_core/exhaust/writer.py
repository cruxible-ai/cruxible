"""Shared durable appender for fenced operational journal records.

The record shape is per-kind: Procedure exhaust events name their exact
Procedure artifact, while a query execution receipt names only its accepted
QueryDefinition. Both take the same fence, the same hash chain, and the same
CAS-addressed payload, so there is exactly one durable append path.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import structlog

from cruxible_client.contracts.errors import ExecutionError
from cruxible_core.exhaust.backends import LocalJournalBackend
from cruxible_core.exhaust.journal_index import PROOF_LOCATOR_KINDS, proof_locators
from cruxible_core.exhaust.records import (
    JournalEventKindV1,
    JournalPartitionHeadV1,
    JournalStreamIdentityV1,
    ProcedureJournalRecordDraftV1,
    StoredProcedureJournalRecordV1,
    journal_payload_bytes,
)
from cruxible_core.governance.actor_context import GovernedActorContext
from cruxible_core.indexes.projection import AcceptedCoordinate
from cruxible_core.storage.cas import ContentAddressedBodyStore
from cruxible_core.storage.material_reservations import (
    ProcedureMaterialReservationStore,
    make_run_reservation,
    run_material_invocation_id,
)


class ProcedureExhaustWriter:
    """Append one CAS-backed record under the active local writer fence."""

    def __init__(
        self,
        *,
        journal: LocalJournalBackend,
        bodies: ContentAddressedBodyStore,
        fencing_token: str,
    ) -> None:
        self.journal = journal
        self.bodies = bodies
        self.fencing_token = fencing_token
        self.material_reservations = ProcedureMaterialReservationStore(bodies.reservation_root)

    def append(
        self,
        *,
        stream: JournalStreamIdentityV1,
        partition_id: str,
        event_kind: JournalEventKindV1,
        accepted_coordinate: AcceptedCoordinate,
        definition_digest: str,
        actor_context: GovernedActorContext,
        recorded_at: datetime,
        payload: object,
        procedure_artifact_digest: str | None = None,
        run_id: str | None = None,
        admission_binding_digest: str | None = None,
        line_spec_digest: str | None = None,
        occurrence_id: str | None = None,
        attempt: int | None = None,
        expected_head: JournalPartitionHeadV1 | None = None,
    ) -> StoredProcedureJournalRecordV1:
        """Append one record; ``expected_head`` makes the append a compare-and-set.

        A caller that decided what to append by reading the partition passes
        the head it read, so a record another writer landed in between refuses
        this append as a conflict instead of being silently appended after.
        """

        payload_bytes = journal_payload_bytes(payload)
        body_digest = self.bodies.digest_bytes(payload_bytes).tagged
        reservation = make_run_reservation(
            instance_id=stream.instance_id,
            partition_id=partition_id,
            event_kind=event_kind,
            run_id=run_id,
            admission_binding_digest=admission_binding_digest,
            body_digest=body_digest,
        )
        with self.material_reservations.locked():
            self.material_reservations.reserve_locked(reservation)
            metadata = self.bodies.store(payload_bytes, journal_payload=True)
            head = (
                self.journal.read_head(stream, partition_id)
                if expected_head is None
                else expected_head
            )
            stored = self.journal.append(
                ProcedureJournalRecordDraftV1(
                    stream=stream,
                    partition_id=partition_id,
                    event_kind=event_kind,
                    accepted_coordinate=accepted_coordinate,
                    procedure_artifact_digest=procedure_artifact_digest,
                    definition_digest=definition_digest,
                    run_id=run_id,
                    line_spec_digest=line_spec_digest,
                    occurrence_id=occurrence_id,
                    attempt=attempt,
                    admission_binding_digest=admission_binding_digest,
                    payload_digest=metadata.digest,
                    actor_context=actor_context,
                    recorded_at=recorded_at,
                ),
                expected_head=head,
                fencing_token=self.fencing_token,
            )
            if (
                stored.record.payload_digest != reservation.body_digest
                or stored.record.event_kind != reservation.intended_event_kind
                or stored.record.run_id != reservation.run_id
                or stored.record.admission_binding_digest != reservation.admission_binding_digest
                or reservation.invocation_id
                != run_material_invocation_id(
                    instance_id=stored.record.stream.instance_id,
                    partition_id=stored.record.partition_id,
                    event_kind=stored.record.event_kind,
                    run_id=stored.record.run_id,
                    admission_binding_digest=stored.record.admission_binding_digest,
                    body_digest=stored.record.payload_digest,
                )
            ):
                raise ExecutionError("journal append did not reproduce its material reservation")
            self.material_reservations.release_locked(reservation.reservation_id)
        if event_kind == "provider_invocation_started":
            note_invocation_start(self.journal, stored, payload)
        elif event_kind in PROOF_LOCATOR_KINDS:
            note_proof_record(self.journal, stored, payload)
        return stored


_log = structlog.get_logger("cruxible.exhaust")


def note_invocation_start(
    journal: Any, stored: StoredProcedureJournalRecordV1, payload: object
) -> None:
    """Give a just-appended Provider start its locator, when the journal keeps an index.

    Locator maintenance is best effort: journal, SQLite and filesystem failures
    leave the durable start available for later projection. Nothing here can
    fail the append it follows.
    """

    index = getattr(journal, "index", None)
    invocation_id = payload.get("invocation_id") if isinstance(payload, dict) else None
    if index is None or not isinstance(invocation_id, str):
        return
    try:
        index.note_invocation(
            stored.record.stream,
            partition_id=stored.record.partition_id,
            sequence=stored.record.sequence,
            invocation_id=invocation_id,
        )
    except Exception as exc:  # noqa: BLE001 -- the append already succeeded
        # Locator maintenance is best effort: journal, SQLite and filesystem
        # failures leave the durable start pending, and the next lookup
        # projects it from its payload.
        _log.warning(
            "invocation_locator_note_failed",
            partition_id=stored.record.partition_id,
            sequence=stored.record.sequence,
            reason=f"{type(exc).__name__}: {exc}",
        )


def note_proof_record(
    journal: Any, stored: StoredProcedureJournalRecordV1, payload: object
) -> None:
    """Give a just-appended proof record its locators, when the journal keeps an index.

    Best effort, as for an invocation start: a failure leaves the record
    pending, and the first lookup of its run projects it from its payload.
    """

    index = getattr(journal, "index", None)
    if index is None:
        return
    try:
        index.note_proof_locators(
            stored.record.stream,
            partition_id=stored.record.partition_id,
            sequence=stored.record.sequence,
            locators=proof_locators(stored.record.event_kind, payload),
        )
    except Exception as exc:  # noqa: BLE001 -- the append already succeeded
        _log.warning(
            "proof_locator_note_failed",
            partition_id=stored.record.partition_id,
            sequence=stored.record.sequence,
            reason=f"{type(exc).__name__}: {exc}",
        )


def note_proof_records(
    journal: Any,
    items: tuple[tuple[StoredProcedureJournalRecordV1, object], ...]
    | list[tuple[StoredProcedureJournalRecordV1, object]],
) -> None:
    """Record locators for a batch of just-appended proof records in one transaction."""

    if not items:
        return
    index = getattr(journal, "index", None)
    if index is None:
        return
    batch_fn = getattr(index, "note_proof_locators_batch", None)
    if callable(batch_fn):
        stream = items[0][0].record.stream
        try:
            batch_fn(
                stream,
                items=[
                    (
                        stored.record.partition_id,
                        stored.record.sequence,
                        proof_locators(stored.record.event_kind, payload),
                    )
                    for stored, payload in items
                ],
            )
            return
        except Exception as exc:  # noqa: BLE001 -- the append already succeeded
            _log.warning(
                "proof_locator_note_failed",
                partition_id=items[0][0].record.partition_id,
                sequence=items[0][0].record.sequence,
                reason=f"{type(exc).__name__}: {exc}",
            )
            return
    for stored, payload in items:
        note_proof_record(journal, stored, payload)


__all__ = [
    "ProcedureExhaustWriter",
    "note_invocation_start",
    "note_proof_record",
    "note_proof_records",
]
