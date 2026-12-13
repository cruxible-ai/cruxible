"""Minimal frozen verifier for v1/v2 Capture landing events, cursors, and replay."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Annotated, Literal, TypeAlias

from pydantic import BaseModel, ConfigDict, Field, field_validator

from cruxible_client.contracts._legacy.captures import (
    CaptureEnvelopeV1,
    CaptureRunCoordinateV1,
)
from cruxible_client.contracts.canonical import Sha256Value, typed_digest
from cruxible_client.contracts.captures import (
    CaptureEnvelope,
    CaptureEnvelopeAny,
    CaptureRunCoordinate,
    capture_digest,
)
from cruxible_client.contracts.errors import FormatError

_RAW_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class CaptureJournalError(FormatError):
    """A frozen Capture landing event or replay chain violates its digest or link law."""


class _StrictJournalModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class CaptureLandingEventV1(_StrictJournalModel):
    """Frozen v1 Capture landing event wire format."""

    tag: Literal["playbill-capture-landing-v1"] = "playbill-capture-landing-v1"
    instance_id: str
    partition_id: str
    sequence: int = Field(ge=0, le=(2**64) - 1)
    event_id: str
    idempotency_key: str
    capture_digest: str
    capture_contract_digest: str
    run_coordinate: CaptureRunCoordinateV1
    run_receipt_digest: str
    producer_binding_digest: str
    previous_event_digest: str | None
    landed_at: datetime

    @field_validator("partition_id", "event_id", "idempotency_key", "previous_event_digest")
    @classmethod
    def _raw_digest(cls, value: str | None) -> str | None:
        if value is not None and not _RAW_SHA256_RE.fullmatch(value):
            raise ValueError("landing journal identifiers must be raw lowercase SHA-256")
        return value

    @field_validator(
        "capture_digest",
        "capture_contract_digest",
        "run_receipt_digest",
        "producer_binding_digest",
    )
    @classmethod
    def _tagged_digest(cls, value: str) -> str:
        Sha256Value.from_tagged(value)
        return value

    @field_validator("landed_at")
    @classmethod
    def _time(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("landing time must be timezone-aware")
        return value

    @property
    def cursor(self) -> str:
        return (
            f"playbill-capture-cursor-v1:{self.partition_id}:{self.sequence:020d}:{self.event_id}"
        )


class CaptureLandingEvent(_StrictJournalModel):
    """Frozen v2 Capture landing event whose sequence reads SETTLEMENT ORDER.

    ``landed_at`` reads EVALUATION INSTANT.
    """

    tag: Literal["playbill-capture-landing-v2"] = "playbill-capture-landing-v2"
    instance_id: str
    partition_id: str
    sequence: int = Field(
        ge=0,
        le=(2**64) - 1,
        description="Reads SETTLEMENT ORDER.",
    )
    event_id: str
    idempotency_key: str
    capture_digest: str
    capture_contract_digest: str
    run_coordinate: CaptureRunCoordinate
    producer_receipt_digest: str
    producer_binding_digest: str
    previous_event_digest: str | None
    landed_at: datetime = Field(description="Reads EVALUATION INSTANT.")

    @field_validator("partition_id", "event_id", "idempotency_key", "previous_event_digest")
    @classmethod
    def _raw_digest(cls, value: str | None) -> str | None:
        if value is not None and not _RAW_SHA256_RE.fullmatch(value):
            raise ValueError("landing journal identifiers must be raw lowercase SHA-256")
        return value

    @field_validator(
        "capture_digest",
        "capture_contract_digest",
        "producer_receipt_digest",
        "producer_binding_digest",
    )
    @classmethod
    def _tagged_digest(cls, value: str) -> str:
        Sha256Value.from_tagged(value)
        return value

    @field_validator("landed_at")
    @classmethod
    def _time(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("landing time must be timezone-aware")
        return value

    @property
    def cursor(self) -> str:
        return (
            f"playbill-capture-cursor-v1:{self.partition_id}:{self.sequence:020d}:{self.event_id}"
        )


CaptureLandingEventAny: TypeAlias = Annotated[
    CaptureLandingEventV1 | CaptureLandingEvent,
    Field(discriminator="tag"),
]


class CaptureCursor(_StrictJournalModel):
    """Frozen v1 Capture landing cursor grammar."""

    tag: Literal["playbill-capture-cursor-v1"] = "playbill-capture-cursor-v1"
    partition_id: str
    sequence: int = Field(ge=0, le=(2**64) - 1)
    event_id: str

    @field_validator("partition_id", "event_id")
    @classmethod
    def _digest(cls, value: str) -> str:
        if not _RAW_SHA256_RE.fullmatch(value):
            raise ValueError("Capture cursor identifiers must be raw lowercase SHA-256")
        return value

    @classmethod
    def parse(cls, value: str) -> CaptureCursor:
        prefix = "playbill-capture-cursor-v1:"
        if not value.startswith(prefix):
            raise CaptureJournalError("Capture cursor has an unsupported version")
        parts = value[len(prefix) :].split(":")
        if len(parts) != 3 or len(parts[1]) != 20 or not parts[1].isdigit():
            raise CaptureJournalError("Capture cursor is malformed")
        return cls(partition_id=parts[0], sequence=int(parts[1]), event_id=parts[2])

    def render(self) -> str:
        return f"{self.tag}:{self.partition_id}:{self.sequence:020d}:{self.event_id}"


def capture_partition_id(*, instance_id: str, envelope: CaptureEnvelopeAny) -> str:
    return typed_digest(
        Sha256Value,
        "playbill-capture-partition-v1",
        {
            "instance_id": instance_id,
            "capture_contract_digest": envelope.capture_contract_digest,
            "producer_binding_digest": envelope.producer_binding_digest,
        },
    ).value


def capture_landing_idempotency_key(
    *,
    instance_id: str,
    envelope: CaptureEnvelopeAny,
) -> str:
    if isinstance(envelope, CaptureEnvelope):
        return typed_digest(
            Sha256Value,
            "playbill-capture-landing-idempotency-v2",
            {
                "instance_id": instance_id,
                "capture_contract_digest": envelope.capture_contract_digest,
                "run_coordinate": envelope.run_coordinate.model_dump(mode="json"),
                "producer_receipt_digest": envelope.producer_receipt_digest,
                "producer_binding_digest": envelope.producer_binding_digest,
                "capture_digest": capture_digest(envelope).tagged,
            },
        ).value
    return typed_digest(
        Sha256Value,
        "playbill-capture-landing-idempotency-v1",
        {
            "instance_id": instance_id,
            "capture_contract_digest": envelope.capture_contract_digest,
            "run_coordinate": envelope.run_coordinate.model_dump(mode="json"),
            "run_receipt_digest": envelope.run_receipt_digest,
            "producer_binding_digest": envelope.producer_binding_digest,
            "capture_digest": capture_digest(envelope).tagged,
        },
    ).value


def capture_landing_event_id(event: CaptureLandingEventAny) -> str:
    payload = event.model_dump(mode="json")
    payload.pop("event_id")
    payload.pop("tag")
    domain = (
        "playbill-capture-landing-v1"
        if isinstance(event, CaptureLandingEventV1)
        else "playbill-capture-landing-v2"
    )
    return typed_digest(Sha256Value, domain, payload).value


def build_capture_landing_event(
    *,
    instance_id: str,
    envelope: CaptureEnvelopeAny,
    sequence: int,
    previous_event_digest: str | None,
    landed_at: datetime,
    idempotency_key: str,
) -> CaptureLandingEventAny:
    """Construct one frozen v1 or v2 Capture landing event matching its envelope."""

    expected_key = capture_landing_idempotency_key(instance_id=instance_id, envelope=envelope)
    if idempotency_key != expected_key:
        raise CaptureJournalError("landing idempotency key does not match its exact preimage")
    partition_id = capture_partition_id(instance_id=instance_id, envelope=envelope)
    common = {
        "instance_id": instance_id,
        "partition_id": partition_id,
        "sequence": sequence,
        "event_id": "0" * 64,
        "idempotency_key": idempotency_key,
        "capture_digest": capture_digest(envelope).tagged,
        "capture_contract_digest": envelope.capture_contract_digest,
        "run_coordinate": envelope.run_coordinate,
        "producer_binding_digest": envelope.producer_binding_digest,
        "previous_event_digest": previous_event_digest,
        "landed_at": landed_at,
    }
    provisional: CaptureLandingEventAny = (
        CaptureLandingEventV1.model_validate(
            {**common, "run_receipt_digest": envelope.run_receipt_digest}
        )
        if isinstance(envelope, CaptureEnvelopeV1)
        else CaptureLandingEvent.model_validate(
            {**common, "producer_receipt_digest": envelope.producer_receipt_digest}
        )
    )
    return provisional.model_copy(update={"event_id": capture_landing_event_id(provisional)})


def _envelope_receipt_digest(envelope: CaptureEnvelopeAny) -> str:
    if isinstance(envelope, CaptureEnvelope):
        return envelope.producer_receipt_digest
    return envelope.run_receipt_digest


def _event_receipt_digest(event: CaptureLandingEventAny) -> str:
    if isinstance(event, CaptureLandingEvent):
        return event.producer_receipt_digest
    return event.run_receipt_digest


def verify_capture_landing_replay(
    events: Sequence[CaptureLandingEventAny],
    *,
    envelopes: Mapping[str, CaptureEnvelopeAny],
) -> tuple[CaptureLandingEventAny, ...]:
    """Verify a mixed v1/v2 Capture landing chain from genesis against its exact envelopes."""

    partitions: dict[str, list[CaptureLandingEventAny]] = {}
    by_idempotency_key: dict[str, CaptureLandingEventAny] = {}
    replayed: list[CaptureLandingEventAny] = []
    for event in events:
        envelope = envelopes.get(event.capture_digest)
        if envelope is None or capture_digest(envelope).tagged != event.capture_digest:
            raise CaptureJournalError("Capture landing replay lacks its exact envelope")
        expected_key = capture_landing_idempotency_key(
            instance_id=event.instance_id,
            envelope=envelope,
        )
        if event.idempotency_key != expected_key:
            raise CaptureJournalError("landing idempotency key does not match its exact preimage")
        existing = by_idempotency_key.get(event.idempotency_key)
        if existing is not None:
            if (
                existing.capture_digest != capture_digest(envelope).tagged
                or existing.run_coordinate != envelope.run_coordinate
                or _event_receipt_digest(existing) != _envelope_receipt_digest(envelope)
                or existing.producer_binding_digest != envelope.producer_binding_digest
            ):
                raise CaptureJournalError("landing retry reuses a key with a different payload")
            if existing != event:
                raise CaptureJournalError("Capture landing replay changed an event object")
            continue
        partition_id = capture_partition_id(instance_id=event.instance_id, envelope=envelope)
        partition = partitions.setdefault(partition_id, [])
        previous = partition[-1].event_id if partition else None
        rebuilt = build_capture_landing_event(
            instance_id=event.instance_id,
            envelope=envelope,
            sequence=len(partition),
            previous_event_digest=previous,
            landed_at=event.landed_at,
            idempotency_key=event.idempotency_key,
        )
        if rebuilt != event:
            raise CaptureJournalError("Capture landing replay changed an event object")
        if (
            capture_landing_event_id(rebuilt.model_copy(update={"event_id": "0" * 64}))
            != rebuilt.event_id
        ):
            raise CaptureJournalError("Capture landing partition chain is corrupt")
        partition.append(rebuilt)
        by_idempotency_key[rebuilt.idempotency_key] = rebuilt
        replayed.append(rebuilt)
    return tuple(replayed)


__all__ = [
    "CaptureCursor",
    "CaptureJournalError",
    "CaptureLandingEvent",
    "CaptureLandingEventAny",
    "CaptureLandingEventV1",
    "build_capture_landing_event",
    "capture_landing_event_id",
    "capture_landing_idempotency_key",
    "capture_partition_id",
    "verify_capture_landing_replay",
]
