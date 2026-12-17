"""Durable append-only protocol state for daemon-owned AuthoringIntents."""

from __future__ import annotations

import base64
import binascii
import errno
import fcntl
import hashlib
import json
import os
import secrets
import shutil
import threading
import time
import zlib
from collections import OrderedDict
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)

from cruxible_client.contracts.authoring.models import (
    AUTHORING_INTENT_ID_RE,
    AuthoringIntent,
    AuthoringPayload,
    AuthoringProgramStamp,
    CandidateStatus,
    ChangeSetClaimIdentity,
    _AuthoringIntentDecodeContext,
    authoring_program_stamp_operation_key,
)
from cruxible_client.contracts.canonical import (
    Sha256Value,
    canonical_bytes,
    normalize_canonical,
    typed_digest,
)
from cruxible_client.contracts.errors import CruxibleError
from cruxible_client.contracts.primitives import canonical_json
from cruxible_client.contracts.projection import AcceptedCoordinate
from cruxible_client.contracts.repairs import RepairOperation
from cruxible_core.authoring.id_prefixes import resolve_id_prefix
from cruxible_core.storage import fsync_directory as _fsync_directory
from cruxible_core.storage.preview_fence import is_previewing

AUTHORING_INTENT_EVENT_DIGEST_DOMAIN = "cruxible-authoring-intent-event-v4"
AUTHORING_FINISHED_RECEIPT_V1_DIGEST_DOMAIN = "cruxible-authoring-finished-receipt-v1"
AUTHORING_FINISHED_RECEIPT_DIGEST_DOMAIN = "cruxible-authoring-finished-receipt-v2"
_TERMINAL_STATES = frozenset({"accepted", "superseded", "terminal"})
_MAX_FINISHED_PAYLOAD_BYTES = 128 * 1024 * 1024

# Local instances keep an authoring intent only while it is in progress; a
# managed deployment sets ``durable`` to retain every intent's full event stream.
AUTHORING_INTENTS_ENV = "CRUXIBLE_AUTHORING_INTENTS"
# Unsubmitted drafts untouched for an hour are pruned while retention is off;
# keeps ample margin for interactive drafting and in-flight previews.
_STALE_DRAFT_SECONDS = 60 * 60
# A finished intent leaves only a compact receipt (metadata, digests, and the
# zlib-compressed payload without preflight diagnostics or earlier stream
# events), so a retried submit or GET read still rehydrates a fully valid
# AuthoringIntent; the newest few are kept on disk.
_FINISHED_RECEIPTS_RETAINED = 16
_FINISHED_RECEIPTS = ".finished"


def authoring_intent_retention() -> Literal["off", "durable"]:
    value = os.environ.get(AUTHORING_INTENTS_ENV, "off").strip().lower()
    if value not in {"off", "durable"}:
        raise AuthoringIntentStoreError(
            f"{AUTHORING_INTENTS_ENV} must be 'off' or 'durable', not {value!r}"
        )
    return cast(Literal["off", "durable"], value)


def _intent_is_pending(intent: AuthoringIntent) -> bool:
    return intent.candidate_status.state not in _TERMINAL_STATES


class AuthoringIntentStoreError(CruxibleError):
    """Durable AuthoringIntent state is missing, corrupt, or concurrently changed."""


class AuthoringIntentRefused(AuthoringIntentStoreError):
    """A caller fault naming an intent: a coded refusal with its repair, never a 500.

    Still an ``AuthoringIntentStoreError``, so a caller that treats a missing
    intent as nothing to do (closing a withdrawn proposal's intent, recompiling
    a stale one) keeps doing so.
    """

    def __init__(
        self,
        error_code: Literal[
            "cruxible.authoring.intent_not_found",
            "cruxible.authoring.intent_other_actor",
            "cruxible.authoring.intent_submitted",
            "cruxible.authoring.intent_kind_changed",
        ],
        message: str,
        *,
        http_status: int,
        repair: RepairOperation,
    ) -> None:
        self.error_code = error_code
        self.http_status = http_status
        self.repair = repair
        super().__init__(f"{error_code}: {message}")


def intent_not_found(detail: str) -> AuthoringIntentRefused:
    """No intent under that id here; listing them is the repair."""

    return AuthoringIntentRefused(
        "cruxible.authoring.intent_not_found",
        f"{detail}; the authoring list names the intents in progress",
        http_status=404,
        repair=RepairOperation(operation="cruxible.write"),
    )


def intent_other_actor() -> AuthoringIntentRefused:
    return AuthoringIntentRefused(
        "cruxible.authoring.intent_other_actor",
        "this AuthoringIntent belongs to another actor; only its author reads or "
        "revises it. The authoring list names your own intents",
        http_status=403,
        repair=RepairOperation(operation="cruxible.write"),
    )


class _StrictStoreModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    @model_validator(mode="before")
    @classmethod
    def _start_decode(cls, value: object, info: ValidationInfo) -> object:
        if type(info.context) is _EventDecodeContext:
            # Even an internal caller reusing a context gets fresh slots. These
            # proofs must never cross event-validation calls or failed parses.
            info.context.reset()
        return value


class AuthoringIntentEvent(_StrictStoreModel):
    """One appended state of an AuthoringIntent.

    ``program_stamp`` is present exactly when the event records the SDK program
    that produced the intent's payload, and omitted otherwise.
    """

    tag: Literal["cruxible-authoring-intent-event-v4"] = "cruxible-authoring-intent-event-v4"
    sequence: int = Field(ge=0)
    previous_event_digest: str | None
    operation_key: str
    intent: AuthoringIntent
    program_stamp: AuthoringProgramStamp | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    coexisting_many_members: tuple[str, ...] = Field(default=(), exclude_if=lambda value: not value)
    event_digest: str

    @field_validator("coexisting_many_members")
    @classmethod
    def _coexisting_many_members(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if not value:
            return ()
        return tuple(sorted(set(value), key=lambda item: item.encode("ascii")))

    @field_validator("previous_event_digest", "operation_key", "event_digest")
    @classmethod
    def _digests(cls, value: str | None) -> str | None:
        if value is not None:
            Sha256Value.from_tagged(value)
        return value

    @model_validator(mode="after")
    def _reproduces(self, info: ValidationInfo) -> "AuthoringIntentEvent":
        _verify_authoring_event_digest(self, info.context)
        return self


def _compress_authoring_payload(payload: AuthoringPayload) -> str:
    """Compress canonical payload bytes for compact finished-receipt storage."""

    raw = canonical_bytes(payload.model_dump(mode="json"))
    return base64.b64encode(zlib.compress(raw, level=9)).decode("ascii")


def _decompress_authoring_payload(compressed_base64: str) -> dict[str, object]:
    """Decode and bounded-decompress a compact finished receipt's payload."""

    try:
        compressed = base64.b64decode(compressed_base64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("finished AuthoringIntent receipt payload encoding is invalid") from exc
    if base64.b64encode(compressed).decode("ascii") != compressed_base64:
        raise ValueError("finished AuthoringIntent receipt payload encoding is not canonical")
    try:
        decompressor = zlib.decompressobj()
        raw = decompressor.decompress(compressed, _MAX_FINISHED_PAYLOAD_BYTES + 1)
        if (
            not decompressor.eof
            or decompressor.unconsumed_tail
            or len(raw) > _MAX_FINISHED_PAYLOAD_BYTES
        ):
            raise ValueError("finished AuthoringIntent receipt payload exceeds size limit")
        decoded = json.loads(raw)
    except (zlib.error, ValueError) as exc:
        raise ValueError("finished AuthoringIntent receipt payload could not be decoded") from exc
    if not isinstance(decoded, dict):
        raise ValueError("finished AuthoringIntent receipt payload must be an object")
    return decoded


def _finished_receipt_digest_preimage(values: dict[str, object]) -> dict[str, object]:
    preimage = dict(values)
    preimage.pop("tag", None)
    preimage.pop("receipt_digest", None)
    return preimage


class FinishedAuthoringIntentReceiptV1(_StrictStoreModel):
    """Frozen pre-release compact receipt (v1); verified on read, never written."""

    tag: Literal["cruxible-authoring-finished-receipt-v1"] = (
        "cruxible-authoring-finished-receipt-v1"
    )
    intent_id: str
    instance_id: str
    actor_id: str
    canonical_timestamp: str
    base_coordinate: AcceptedCoordinate
    semantic_identity: str
    payload_tag: str
    payload_digest: str
    create_fingerprint: str
    intent_revision: int = Field(ge=0)
    candidate_status: CandidateStatus
    sequence: int = Field(ge=0)
    operation_key: str
    event_digest: str
    receipt_digest: str

    @field_validator("intent_id")
    @classmethod
    def _intent_id(cls, value: str) -> str:
        if not AUTHORING_INTENT_ID_RE.fullmatch(value):
            raise ValueError("AuthoringIntent receipt id is invalid")
        return value

    @field_validator(
        "payload_digest",
        "create_fingerprint",
        "operation_key",
        "event_digest",
        "receipt_digest",
    )
    @classmethod
    def _digests(cls, value: str) -> str:
        Sha256Value.from_tagged(value)
        return value

    @model_validator(mode="after")
    def _reproduces(self) -> "FinishedAuthoringIntentReceiptV1":
        if self.candidate_status.state not in _TERMINAL_STATES:
            raise ValueError("finished AuthoringIntent receipt must have a terminal status")
        expected = typed_digest(
            Sha256Value,
            AUTHORING_FINISHED_RECEIPT_V1_DIGEST_DOMAIN,
            _finished_receipt_digest_preimage(self.model_dump(mode="json")),
        ).tagged
        if self.receipt_digest != expected:
            raise ValueError("finished AuthoringIntent receipt digest does not reproduce")
        return self


class FinishedAuthoringIntentReceipt(_StrictStoreModel):
    """Compact terminal receipt written under ``.finished/`` when retention is ``off``."""

    tag: Literal["cruxible-authoring-finished-receipt-v2"] = (
        "cruxible-authoring-finished-receipt-v2"
    )
    intent_id: str
    instance_id: str
    actor_id: str
    canonical_timestamp: str
    base_coordinate: AcceptedCoordinate
    semantic_identity: str
    payload_tag: str
    payload_digest: str
    compressed_payload_base64: str
    change_set_claim_identities: tuple[ChangeSetClaimIdentity, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )
    create_fingerprint: str
    intent_revision: int = Field(ge=0)
    candidate_status: CandidateStatus
    sequence: int = Field(ge=0)
    operation_key: str
    event_digest: str
    receipt_digest: str

    @field_validator("intent_id")
    @classmethod
    def _intent_id(cls, value: str) -> str:
        if not AUTHORING_INTENT_ID_RE.fullmatch(value):
            raise ValueError("AuthoringIntent receipt id is invalid")
        return value

    @field_validator(
        "payload_digest",
        "create_fingerprint",
        "operation_key",
        "event_digest",
        "receipt_digest",
    )
    @classmethod
    def _digests(cls, value: str) -> str:
        Sha256Value.from_tagged(value)
        return value

    @model_validator(mode="after")
    def _reproduces(self) -> "FinishedAuthoringIntentReceipt":
        if self.candidate_status.state not in _TERMINAL_STATES:
            raise ValueError("finished AuthoringIntent receipt must have a terminal status")
        expected = typed_digest(
            Sha256Value,
            AUTHORING_FINISHED_RECEIPT_DIGEST_DOMAIN,
            _finished_receipt_digest_preimage(self.model_dump(mode="json")),
        ).tagged
        if self.receipt_digest != expected:
            raise ValueError("finished AuthoringIntent receipt digest does not reproduce")
        self.to_intent()
        return self

    def to_intent(self) -> AuthoringIntent:
        """Rehydrate a fully valid terminal AuthoringIntent from the compact receipt."""

        decoded_payload = _decompress_authoring_payload(self.compressed_payload_base64)
        if decoded_payload.get("tag") != self.payload_tag:
            raise ValueError("finished AuthoringIntent receipt payload tag mismatch")
        return AuthoringIntent.model_validate(
            {
                "tag": "cruxible-authoring-intent-v3",
                "intent_id": self.intent_id,
                "instance_id": self.instance_id,
                "actor_id": self.actor_id,
                "canonical_timestamp": self.canonical_timestamp,
                "base_coordinate": self.base_coordinate.model_dump(mode="json"),
                "semantic_identity": self.semantic_identity,
                "payload": decoded_payload,
                "payload_digest": self.payload_digest,
                "create_fingerprint": self.create_fingerprint,
                "intent_revision": self.intent_revision,
                "last_preflight": None,
                "candidate_status": self.candidate_status.model_dump(mode="json"),
                "change_set_claim_identities": [
                    item.model_dump(mode="json") for item in self.change_set_claim_identities
                ],
            }
        )


def build_finished_authoring_receipt(
    event: AuthoringIntentEvent,
) -> FinishedAuthoringIntentReceipt:
    """Build a compact canonical receipt from a terminal AuthoringIntentEvent."""

    intent = event.intent
    body: dict[str, object] = {
        "intent_id": intent.intent_id,
        "instance_id": intent.instance_id,
        "actor_id": intent.actor_id,
        "canonical_timestamp": intent.canonical_timestamp,
        "base_coordinate": intent.base_coordinate.model_dump(mode="json"),
        "semantic_identity": intent.semantic_identity,
        "payload_tag": str(intent.payload.tag),
        "payload_digest": intent.payload_digest,
        "compressed_payload_base64": _compress_authoring_payload(intent.payload),
        **(
            {
                "change_set_claim_identities": [
                    item.model_dump(mode="json") for item in intent.change_set_claim_identities
                ]
            }
            if intent.change_set_claim_identities
            else {}
        ),
        "create_fingerprint": intent.create_fingerprint,
        "intent_revision": intent.intent_revision,
        "candidate_status": intent.candidate_status.model_dump(mode="json"),
        "sequence": event.sequence,
        "operation_key": event.operation_key,
        "event_digest": event.event_digest,
    }
    digest = typed_digest(
        Sha256Value,
        AUTHORING_FINISHED_RECEIPT_DIGEST_DOMAIN,
        body,
    ).tagged
    return FinishedAuthoringIntentReceipt.model_validate({**body, "receipt_digest": digest})


class _EventDecodeContext(_AuthoringIntentDecodeContext):
    """One decoder's output slot, never populated from the wire or retained."""

    def reset(self) -> None:
        super().reset()
        self.rendered: bytes | None = None


def _verify_authoring_event_digest(event: AuthoringIntentEvent, context: object) -> None:
    if type(context) is not _EventDecodeContext:
        if event.event_digest != authoring_intent_event_digest(event):
            raise ValueError("AuthoringIntent event digest does not reproduce")
        return
    # Nested models have completed their full validation. Their own serializers
    # select the frozen source-presence and preflight-certificate wire shapes.
    bound_payload = context.payload
    normalized_payload = context.normalized_payload
    # Consume before verification, including failure. Pydantic may skip before
    # validators when handed an existing model, so reset-on-entry alone cannot
    # prevent a later call from reusing a mutated model's old normalized value.
    context.reset()
    dumped = event.model_dump(mode="json")
    if bound_payload is event.intent.payload and normalized_payload is not None:
        # Binding just normalized this exact payload during this decode. Reuse
        # that ephemeral value; all other event fields still get normalized.
        dumped["intent"].pop("payload")
        normalized = normalize_canonical(dumped)
        assert isinstance(normalized, dict)
        normalized_intent = normalized["intent"]
        assert isinstance(normalized_intent, dict)
        normalized_intent["payload"] = normalized_payload
    else:
        normalized = normalize_canonical(dumped)
    assert isinstance(normalized, dict)
    preimage = dict(normalized)
    preimage.pop("tag")
    preimage.pop("event_digest")
    # Every runtime value was normalized above; the selected domain is frozen
    # ASCII. This is the public digest preimage with no second normalization.
    expected = (
        "sha256:"
        + hashlib.sha256(
            canonical_json({"tag": AUTHORING_INTENT_EVENT_DIGEST_DOMAIN, **preimage}).encode(
                "utf-8"
            )
        ).hexdigest()
    )
    if event.event_digest != expected:
        raise ValueError("AuthoringIntent event digest does not reproduce")
    # Publish only after digest reproduction; a caller still has to compare the
    # supplied raw bytes before treating this representation as canonical.
    context.rendered = canonical_json(normalized).encode("utf-8") + b"\n"


@dataclass(frozen=True)
class _ValidatedEvent:
    raw_digest: bytes
    raw_size: int
    event: AuthoringIntentEvent


@dataclass(frozen=True)
class _FingerprintState:
    actor_id: str
    fingerprint: str
    pending: bool


@dataclass(frozen=True)
class _ValidatedFingerprintState:
    event_count: int
    stream_digest: bytes
    state: _FingerprintState


# Unlike the full parsed-history memo, this retains no payloads or event models.
# A fixed-size stream proof lets a scan exceed the 128 full-history slots without
# reparsing every stream on every scan. All event bytes are still checked.
_FINGERPRINT_MEMO_MAX_STREAMS = 4096
_FINGERPRINT_MEMO: OrderedDict[Path, _ValidatedFingerprintState] = OrderedDict()
_FINGERPRINT_MEMO_LOCK = threading.Lock()


# Serialized byte weight bounds retained input size, not Python heap usage.
# Entries are private: frozen contract models still contain mutable containers.
# Within the daemon's memory budget: parsed models weigh several times their
# raw bytes, and with retention off an intent's stream lives only while it runs.
_HISTORY_MEMO_MAX_BYTES = 32 * 1024 * 1024
_HISTORY_MEMO_MAX_STREAMS = 128
_HISTORY_MEMO: OrderedDict[Path, tuple[_ValidatedEvent, ...]] = OrderedDict()
_HISTORY_MEMO_BYTES = 0
_HISTORY_MEMO_LOCK = threading.Lock()


def _reset_authoring_history_memo() -> None:
    global _HISTORY_MEMO_BYTES
    with _HISTORY_MEMO_LOCK:
        _HISTORY_MEMO.clear()
        _HISTORY_MEMO_BYTES = 0
    with _FINGERPRINT_MEMO_LOCK:
        _FINGERPRINT_MEMO.clear()


def _fingerprint_state(intent: AuthoringIntent) -> _FingerprintState:
    return _FingerprintState(
        actor_id=intent.actor_id,
        fingerprint=intent.create_fingerprint,
        pending=_intent_is_pending(intent),
    )


def _fingerprint_memo_put(directory: Path, events: tuple[_ValidatedEvent, ...]) -> None:
    digest = hashlib.sha256()
    for event in events:
        # Length framing and fixed-length SHA256 values commit to the exact
        # ordered byte sequence, including truncation and event boundaries.
        digest.update(event.raw_size.to_bytes(8, "big"))
        digest.update(event.raw_digest)
    value = _ValidatedFingerprintState(
        len(events), digest.digest(), _fingerprint_state(events[-1].event.intent)
    )
    with _FINGERPRINT_MEMO_LOCK:
        _FINGERPRINT_MEMO[directory] = value
        _FINGERPRINT_MEMO.move_to_end(directory)
        while len(_FINGERPRINT_MEMO) > _FINGERPRINT_MEMO_MAX_STREAMS:
            _FINGERPRINT_MEMO.popitem(last=False)


def _history_memo_get(directory: Path) -> tuple[_ValidatedEvent, ...]:
    with _HISTORY_MEMO_LOCK:
        cached = _HISTORY_MEMO.get(directory, ())
        if cached:
            _HISTORY_MEMO.move_to_end(directory)
        return cached


def _history_memo_put(directory: Path, events: tuple[_ValidatedEvent, ...]) -> None:
    global _HISTORY_MEMO_BYTES
    with _HISTORY_MEMO_LOCK:
        previous = _HISTORY_MEMO.pop(directory, ())
        _HISTORY_MEMO_BYTES -= sum(item.raw_size for item in previous)
        weight = sum(item.raw_size for item in events)
        if weight <= _HISTORY_MEMO_MAX_BYTES:
            _HISTORY_MEMO[directory] = events
            _HISTORY_MEMO_BYTES += weight
        while _HISTORY_MEMO and (
            _HISTORY_MEMO_BYTES > _HISTORY_MEMO_MAX_BYTES
            or len(_HISTORY_MEMO) > _HISTORY_MEMO_MAX_STREAMS
        ):
            _, evicted = _HISTORY_MEMO.popitem(last=False)
            _HISTORY_MEMO_BYTES -= sum(item.raw_size for item in evicted)


def authoring_intent_event_digest(event: AuthoringIntentEvent) -> str:
    payload = event.model_dump(mode="json")
    payload.pop("tag")
    payload.pop("event_digest")
    return typed_digest(Sha256Value, AUTHORING_INTENT_EVENT_DIGEST_DOMAIN, payload).tagged


def build_authoring_intent_event(
    *,
    sequence: int,
    previous_event_digest: str | None,
    operation_key: str,
    intent: AuthoringIntent,
    program_stamp: AuthoringProgramStamp | None = None,
    coexisting_many_members: tuple[str, ...] = (),
) -> AuthoringIntentEvent:
    canonical_coexisting = tuple(
        sorted(set(coexisting_many_members), key=lambda item: item.encode("ascii"))
    )
    placeholder = AuthoringIntentEvent.model_construct(
        tag="cruxible-authoring-intent-event-v4",
        sequence=sequence,
        previous_event_digest=previous_event_digest,
        operation_key=operation_key,
        intent=intent,
        program_stamp=program_stamp,
        coexisting_many_members=canonical_coexisting,
        event_digest="sha256:" + "0" * 64,
    )
    return AuthoringIntentEvent(
        sequence=sequence,
        previous_event_digest=previous_event_digest,
        operation_key=operation_key,
        intent=intent,
        program_stamp=program_stamp,
        coexisting_many_members=canonical_coexisting,
        event_digest=authoring_intent_event_digest(placeholder),
    )


def _authoring_event_input(
    raw: bytes,
) -> tuple[type[AuthoringIntentEvent], dict[str, object]]:
    payload = json.loads(raw)
    if not isinstance(payload, dict):
        raise ValueError("AuthoringIntent event must be an object")
    tag = payload.get("tag")
    if isinstance(tag, str) and tag != AuthoringIntentEvent.model_fields["tag"].default:
        raise AuthoringIntentStoreError(
            f"AuthoringIntent event format {payload.get('tag')!r} is not read by this build; "
            "discard the intent (remove its entry under authoring-intents) and author it again"
        )
    return AuthoringIntentEvent, payload


def _parse_authoring_intent_event(raw: bytes) -> AuthoringIntentEvent:
    model, payload = _authoring_event_input(raw)
    return model.model_validate(payload)


def _decode_authoring_intent_event(raw: bytes) -> tuple[AuthoringIntentEvent, bytes]:
    """Fully validate a fresh event and return its model-derived canonical bytes."""

    model, payload = _authoring_event_input(raw)
    context = _EventDecodeContext()
    event = model.model_validate(payload, context=context)
    assert context.rendered is not None
    return event, context.rendered


def _write_temporary(path: Path, content: bytes) -> None:
    """Write ``content`` whole to a new private file and flush it to disk."""

    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        view = memoryview(content)
        while view:
            written = os.write(descriptor, view)
            if written <= 0:  # pragma: no cover - defensive OS contract
                raise AuthoringIntentStoreError("AuthoringIntent write made no progress")
            view = view[written:]
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _exclusive_write(path: Path, content: bytes) -> None:
    """Publish ``content`` at ``path`` whole, or not at all; refuse an occupied name.

    The bytes go to a private temporary name in the same directory first and
    reach disk there; only then is the final name made, by one hard link (an
    atomic publish that, unlike a rename, never replaces an existing event).
    A reader therefore sees no file or the complete one, never a partial
    event (review F-003). A temporary name never ends in ``.json``, so a stream
    listing never includes one left behind by a crash.
    """

    temporary = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    try:
        _write_temporary(temporary, content)
        try:
            os.link(temporary, path)
        except FileExistsError:
            raise
        except OSError as exc:
            if exc.errno not in {errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EMLINK}:
                raise
            # No hard links here: a rename publishes atomically too, once the
            # name is known to be free (the store lock excludes other writers).
            if path.exists():
                raise FileExistsError(str(path)) from exc
            os.rename(temporary, path)
    except FileExistsError as exc:
        raise AuthoringIntentStoreError("AuthoringIntent event path is occupied") from exc
    except OSError as exc:
        raise AuthoringIntentStoreError("AuthoringIntent event could not be persisted") from exc
    finally:
        temporary.unlink(missing_ok=True)
    _fsync_directory(path.parent)


class AuthoringIntentStore:
    """An immutable event stream whose latest canonical snapshot is the intent."""

    def __init__(
        self,
        exhaust_root: Path,
        *,
        crash_hook: Callable[[str], None] | None = None,
        token_factory: Callable[[], str] | None = None,
        read_only: bool = False,
    ) -> None:
        if exhaust_root.is_symlink() or not exhaust_root.is_dir():
            raise AuthoringIntentStoreError("AuthoringIntent exhaust root is not trustworthy")
        self.root = exhaust_root.resolve(strict=True) / "authoring-intents"
        # A preview writes nothing (R12): a store no intent has been written to
        # yet holds nothing to read, so its root is not made for one.
        previewing = is_previewing() and not self.root.exists()
        if not read_only and not previewing:
            self.root.mkdir(mode=0o700, exist_ok=True)
        if self.root.is_symlink() or (not previewing and not self.root.is_dir()):
            raise AuthoringIntentStoreError("AuthoringIntent root is not trustworthy")
        if not read_only and not previewing and not is_previewing():
            os.chmod(self.root, 0o700)
        self._lock_path = self.root / ".lock"
        self._crash_hook = crash_hook
        self._token_factory = token_factory or (lambda: secrets.token_hex(16))
        self._read_only = read_only
        self._retention = authoring_intent_retention()

    def _crash(self, boundary: str) -> None:
        if self._crash_hook is not None:
            self._crash_hook(boundary)

    @contextmanager
    def _locked(self):  # type: ignore[no-untyped-def]
        descriptor = os.open(self._lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)

    def mint_intent_id(self) -> str:
        return f"AIT-{self._token_factory()}"

    def create(
        self,
        intent: AuthoringIntent,
        *,
        operation_key: str,
        coexisting_many_members: tuple[str, ...] = (),
    ) -> AuthoringIntent:
        with self._locked():
            self._recover_creating_directories()
            existing = self._active_by_fingerprint(
                intent.create_fingerprint,
                actor_id=intent.actor_id,
            )
            if existing is not None:
                return existing
            directory = self.root / intent.intent_id
            if directory.exists():
                current = self._validated_events(directory)[-1].intent
                if current == intent:
                    return current.model_copy(deep=True)
                raise AuthoringIntentStoreError("minted AuthoringIntent path is occupied")
            temporary = self.root / f".creating-{intent.intent_id}-{secrets.token_hex(8)}"
            events = temporary / "events"
            events.mkdir(mode=0o700, parents=True)
            event = build_authoring_intent_event(
                sequence=0,
                previous_event_digest=None,
                operation_key=operation_key,
                intent=intent,
                coexisting_many_members=coexisting_many_members,
            )
            _exclusive_write(events / "00000000000000000000.json", self._render_event(event))
            self._crash("after_create_event_sync")
            os.replace(temporary, directory)
            _fsync_directory(self.root)
            self._crash("after_create_publish")
            self._prune_unretained()
            return intent

    def _recover_creating_directories(self) -> None:
        """Publish any fully synced create event left before the atomic rename."""

        for temporary in sorted(self.root.glob(".creating-AIT-*"), key=lambda item: item.name):
            if temporary.is_symlink() or not temporary.is_dir():
                raise AuthoringIntentStoreError("AuthoringIntent create staging is invalid")
            paths = tuple((temporary / "events").glob("*.json"))
            if len(paths) != 1 or paths[0].name != "00000000000000000000.json":
                raise AuthoringIntentStoreError("AuthoringIntent create staging is incomplete")
            try:
                raw = paths[0].read_bytes()
                event = _parse_authoring_intent_event(raw)
            except (OSError, ValidationError, ValueError) as exc:
                raise AuthoringIntentStoreError(
                    "AuthoringIntent create staging is malformed"
                ) from exc
            if (
                raw != self._render_event(event)
                or event.sequence != 0
                or event.previous_event_digest is not None
                or not temporary.name.startswith(f".creating-{event.intent.intent_id}-")
            ):
                raise AuthoringIntentStoreError("AuthoringIntent create staging does not reproduce")
            final = self.root / event.intent.intent_id
            if final.exists():
                continue
            os.replace(temporary, final)
            _fsync_directory(self.root)

    def resolve_intent_id(self, intent_id: str) -> str:
        """Accept a unique AIT- prefix where a full intent id is expected."""

        if AUTHORING_INTENT_ID_RE.fullmatch(intent_id):
            return intent_id
        return resolve_id_prefix(
            intent_id,
            tuple(path.name for path in self._intent_directories())
            + tuple(path.stem for path in self._finished_receipts()),
            marker="AIT-",
            label="AuthoringIntent",
        )

    def get(self, intent_id: str, *, actor_id: str) -> AuthoringIntent:
        with self._locked():
            intent_id = self.resolve_intent_id(intent_id)
            directory = self.root / intent_id
            receipt = self._finished_receipt(intent_id) if not directory.exists() else None
            intent = (
                receipt if receipt is not None else self._validated_events(directory)[-1].intent
            )
            if intent.actor_id != actor_id:
                raise intent_other_actor()
            return intent.model_copy(deep=True)

    def coexisting_many_members(self, intent_id: str, *, actor_id: str) -> tuple[str, ...]:
        """Return operational coexisting ``many``-slot member IDs persisted for an intent."""
        with self._locked():
            intent_id = self.resolve_intent_id(intent_id)
            directory = self.root / intent_id
            if not directory.exists():
                receipt = self._finished_receipt(intent_id)
                if receipt is not None:
                    if receipt.actor_id != actor_id:
                        raise intent_other_actor()
                    return ()
            latest_event = self._validated_events(directory)[-1]
            if latest_event.intent.actor_id != actor_id:
                raise intent_other_actor()
            return latest_event.coexisting_many_members

    @property
    def finishes_completed(self) -> bool:
        """Whether a completed intent is compacted to a receipt when it finishes."""
        return self._retention == "off"

    def submitted_candidates(self) -> tuple[tuple[str, str, str], ...]:
        """(intent id, actor id, candidate digest) of every submitted, unfinished intent.

        Read from each stream's last event only: this selects what to check,
        and every intent acted on is loaded and validated through ``get`` and
        ``complete``.
        """
        found: list[tuple[str, str, str]] = []
        with self._locked():
            for directory in self._intent_directories():
                events = sorted((directory / "events").glob("*.json"), key=lambda item: item.name)
                if not events:
                    continue
                try:
                    intent = json.loads(events[-1].read_bytes()).get("intent", {})
                except (OSError, ValueError, AttributeError):
                    continue
                status = intent.get("candidate_status") or {}
                digest = status.get("candidate_digest")
                if (
                    status.get("proposal_id") is not None
                    and isinstance(digest, str)
                    and status.get("state") not in _TERMINAL_STATES
                ):
                    found.append((directory.name, str(intent.get("actor_id")), digest))
        return tuple(found)

    def list_pending(self, *, actor_id: str) -> tuple[AuthoringIntent, ...]:
        with self._locked():
            pending: list[AuthoringIntent] = []
            for directory in self._intent_directories():
                intent = self._validated_events(directory)[-1].intent
                if intent.actor_id == actor_id and _intent_is_pending(intent):
                    pending.append(intent.model_copy(deep=True))
            return tuple(sorted(pending, key=lambda item: item.intent_id.encode("ascii")))

    def events(self) -> tuple[AuthoringIntentEvent, ...]:
        """Return every durable intent transition in canonical stream order.

        Curation consumes these records as immutable attempt evidence.  It does
        not infer from mutable intent snapshots or inspect the filesystem
        outside this validated store boundary.
        """

        if self._read_only:
            return tuple(
                event.model_copy(deep=True)
                for directory in self._intent_directories()
                for event in self._validated_events(directory)
            )
        with self._locked():
            self._recover_creating_directories()
            return tuple(
                event.model_copy(deep=True)
                for directory in self._intent_directories()
                for event in self._validated_events(directory)
            )

    def latest_transition(
        self,
        intent_id: str,
        *,
        actor_id: str,
    ) -> tuple[AuthoringIntent | None, AuthoringIntentEvent]:
        """Return the exact predecessor and latest event for protocol retry checks."""

        with self._locked():
            intent_id = self.resolve_intent_id(intent_id)
            events = self._validated_events(self.root / intent_id)
            latest = events[-1]
            if latest.intent.actor_id != actor_id:
                raise intent_other_actor()
            predecessor = None if len(events) == 1 else events[-2].intent.model_copy(deep=True)
            return predecessor, latest.model_copy(deep=True)

    def transition(
        self,
        intent_id: str,
        *,
        actor_id: str,
        operation_key: str,
        transform: Callable[[AuthoringIntent], AuthoringIntent],
        allow_rebase: bool = False,
        recover_creates: bool = True,
        program_stamp: AuthoringProgramStamp | None = None,
    ) -> AuthoringIntent:
        """Append one idempotent state transition under the store-wide CAS lock.

        Recompilation of an already-published stream sets ``recover_creates``
        false: its keyed read proved that stream exists, and there is no need
        to scan staging directories belonging to unrelated operations.
        """

        with self._locked():
            return self._transition_locked(
                intent_id,
                actor_id=actor_id,
                operation_key=operation_key,
                transform=transform,
                allow_rebase=allow_rebase,
                recover_creates=recover_creates,
                program_stamp=program_stamp,
            )

    def complete(
        self,
        intent_id: str,
        *,
        actor_id: str,
        operation_key: str,
        status: CandidateStatus,
    ) -> AuthoringIntent:
        """Record a finished candidate status, once, however many callers race.

        An intent another caller already finished with this same candidate is
        the answer, not an error: its receipt is returned. Anything else --
        another actor, another candidate, a still-pending receipt -- takes the
        ordinary transition and its refusals.
        """

        with self._locked():
            intent_id = self.resolve_intent_id(intent_id)
            if self._retention == "off" and not (self.root / intent_id).exists():
                receipt = self._finished_receipt(intent_id)
                if (
                    receipt is not None
                    and receipt.actor_id == actor_id
                    and receipt.candidate_status.state == status.state
                    and receipt.candidate_status.candidate_digest == status.candidate_digest
                ):
                    return receipt.model_copy(deep=True)
            return self._transition_locked(
                intent_id,
                actor_id=actor_id,
                operation_key=operation_key,
                transform=lambda current: current.model_copy(update={"candidate_status": status}),
            )

    def _transition_locked(
        self,
        intent_id: str,
        *,
        actor_id: str,
        operation_key: str,
        transform: Callable[[AuthoringIntent], AuthoringIntent],
        allow_rebase: bool = False,
        recover_creates: bool = True,
        program_stamp: AuthoringProgramStamp | None = None,
    ) -> AuthoringIntent:
        if recover_creates:
            self._recover_creating_directories()
        intent_id = self.resolve_intent_id(intent_id)
        directory = self.root / intent_id
        events = self._validated_events(directory)
        for event in events:
            if event.operation_key == operation_key:
                return event.intent.model_copy(deep=True)
        current = events[-1].intent
        if current.actor_id != actor_id:
            raise intent_other_actor()
        updated = transform(current.model_copy(deep=True))
        self._validate_transition(current, updated, allow_rebase=allow_rebase)
        event = build_authoring_intent_event(
            sequence=len(events),
            previous_event_digest=events[-1].event_digest,
            operation_key=operation_key,
            intent=updated,
            program_stamp=program_stamp,
            coexisting_many_members=events[-1].coexisting_many_members,
        )
        path = directory / "events" / f"{event.sequence:020d}.json"
        _exclusive_write(path, self._render_event(event))
        self._crash("after_transition_event_sync")
        if not _intent_is_pending(updated) and self._retention == "off":
            self._finish(directory, event)
        return updated

    def record_program_stamp(
        self,
        intent_id: str,
        *,
        actor_id: str,
        program_stamp: AuthoringProgramStamp,
    ) -> AuthoringIntent:
        current = self.get(intent_id, actor_id=actor_id)
        resolved_id = current.intent_id
        operation_key = authoring_program_stamp_operation_key(
            intent_id=resolved_id,
            intent_revision=current.intent_revision,
            program_stamp=program_stamp,
        )
        return self.transition(
            resolved_id,
            actor_id=actor_id,
            operation_key=operation_key,
            transform=lambda intent: intent,
            program_stamp=program_stamp,
        )

    def _active_by_fingerprint(
        self,
        fingerprint: str,
        *,
        actor_id: str,
    ) -> AuthoringIntent | None:
        matches: list[AuthoringIntent] = []
        for directory in self._intent_directories():
            state = self._validated_fingerprint_state(directory)
            if state.actor_id == actor_id and state.fingerprint == fingerprint and state.pending:
                # Only matches need a full snapshot. Recheck the returned
                # snapshot too: an out-of-band writer could replace event bytes
                # between this scan and the normal loader despite our lock.
                intent = self._validated_events(directory)[-1].intent
                if (
                    intent.actor_id == actor_id
                    and intent.create_fingerprint == fingerprint
                    and _intent_is_pending(intent)
                ):
                    matches.append(intent)
        if len(matches) > 1:
            raise AuthoringIntentStoreError("active AuthoringIntent fingerprint is not unique")
        return None if not matches else matches[0].model_copy(deep=True)

    def _prune_unretained(self) -> None:
        """Delete finished and abandoned intents; the caller holds the store lock.

        With retention off an intent lives only while it is in progress: a
        finished one is reduced to a receipt of its final event when it
        finishes. This sweep completes that for any finished stream a crash
        left behind (the newest few become receipts, older ones are dropped),
        and drops unsubmitted drafts untouched for a day. A submitted intent is
        kept until it finishes. The decision reads only each stream's last
        event; only a stream that becomes a receipt is validated.
        """

        if self._retention != "off":
            return
        now = time.time()
        finished: list[tuple[float, Path]] = []
        for directory in self._intent_directories():
            events = sorted((directory / "events").glob("*.json"), key=lambda item: item.name)
            if not events:
                continue
            last = events[-1]
            try:
                modified = last.stat().st_mtime
                intent = json.loads(last.read_bytes()).get("intent", {})
            except (OSError, ValueError, AttributeError):
                continue
            status = intent.get("candidate_status") or {}
            if status.get("state") in _TERMINAL_STATES:
                finished.append((modified, directory))
            elif status.get("proposal_id") is None and now - modified > _STALE_DRAFT_SECONDS:
                self._delete_intent_directory(directory)
        finished.sort(reverse=True)
        for position, (_modified, directory) in enumerate(finished):
            if position >= _FINISHED_RECEIPTS_RETAINED:
                self._delete_intent_directory(directory)
                continue
            try:
                final = self._validated_events(directory)[-1]
            except AuthoringIntentStoreError:
                self._delete_intent_directory(directory)
                continue
            self._finish(directory, final)

    def _finish(self, directory: Path, event: AuthoringIntentEvent) -> None:
        """Replace a finished intent's stream with a compact receipt; the lock is held."""

        receipts = self.root / _FINISHED_RECEIPTS
        receipts.mkdir(mode=0o700, exist_ok=True)
        receipt = build_finished_authoring_receipt(event)
        temporary = receipts / f".{event.intent.intent_id}-{secrets.token_hex(8)}"
        _exclusive_write(temporary, self._render_receipt(receipt))
        os.replace(temporary, receipts / f"{event.intent.intent_id}.json")
        _fsync_directory(receipts)
        self._delete_intent_directory(directory)
        for stale in self._finished_receipts()[:-_FINISHED_RECEIPTS_RETAINED]:
            stale.unlink(missing_ok=True)

    @staticmethod
    def _render_receipt(
        receipt: FinishedAuthoringIntentReceipt | FinishedAuthoringIntentReceiptV1,
    ) -> bytes:
        return canonical_bytes(receipt.model_dump(mode="json")) + b"\n"

    def _finished_receipts(self) -> tuple[Path, ...]:
        """Finished-intent receipts, oldest first."""

        receipts = self.root / _FINISHED_RECEIPTS
        if self._retention != "off" or not receipts.is_dir() or receipts.is_symlink():
            return ()
        found: list[tuple[float, Path]] = []
        for path in receipts.glob("AIT-*.json"):
            try:
                found.append((path.stat().st_mtime, path))
            except OSError:
                continue
        return tuple(path for _modified, path in sorted(found))

    def read_finished_receipt(
        self, intent_id: str
    ) -> FinishedAuthoringIntentReceipt | FinishedAuthoringIntentReceiptV1 | None:
        """Read and verify a compact finished receipt by exact id, if present."""

        if self._retention != "off":
            return None
        path = self.root / _FINISHED_RECEIPTS / f"{intent_id}.json"
        if path.is_symlink() or not path.is_file():
            return None
        try:
            raw = path.read_bytes()
            decoded = json.loads(raw)
        except (OSError, ValueError) as exc:
            raise AuthoringIntentStoreError(
                "finished AuthoringIntent receipt is malformed"
            ) from exc
        if not isinstance(decoded, dict):
            return None
        tag = decoded.get("tag")
        receipt: FinishedAuthoringIntentReceipt | FinishedAuthoringIntentReceiptV1
        if tag == "cruxible-authoring-finished-receipt-v2":
            try:
                receipt = FinishedAuthoringIntentReceipt.model_validate(decoded)
            except (ValidationError, ValueError) as exc:
                raise AuthoringIntentStoreError(
                    "finished AuthoringIntent receipt is malformed"
                ) from exc
        elif tag == "cruxible-authoring-finished-receipt-v1":
            try:
                receipt = FinishedAuthoringIntentReceiptV1.model_validate(decoded)
            except (ValidationError, ValueError) as exc:
                raise AuthoringIntentStoreError(
                    "finished AuthoringIntent receipt is malformed"
                ) from exc
        else:
            return None
        if raw != self._render_receipt(receipt) or receipt.intent_id != intent_id:
            raise AuthoringIntentStoreError("finished AuthoringIntent receipt does not reproduce")
        return receipt

    def _finished_receipt(self, intent_id: str) -> AuthoringIntent | None:
        if self._retention != "off":
            return None
        path = self.root / _FINISHED_RECEIPTS / f"{intent_id}.json"
        if path.is_symlink() or not path.is_file():
            return None
        try:
            raw = path.read_bytes()
            decoded = json.loads(raw)
        except (OSError, ValueError) as exc:
            raise AuthoringIntentStoreError(
                "finished AuthoringIntent receipt is malformed"
            ) from exc
        tag = decoded.get("tag") if isinstance(decoded, dict) else None
        if tag == "cruxible-authoring-finished-receipt-v2":
            try:
                receipt = FinishedAuthoringIntentReceipt.model_validate(decoded)
            except (ValidationError, ValueError) as exc:
                raise AuthoringIntentStoreError(
                    "finished AuthoringIntent receipt is malformed"
                ) from exc
            if raw != self._render_receipt(receipt) or receipt.intent_id != intent_id:
                raise AuthoringIntentStoreError(
                    "finished AuthoringIntent receipt does not reproduce"
                )
            return receipt.to_intent()
        if tag == "cruxible-authoring-finished-receipt-v1":
            try:
                legacy = FinishedAuthoringIntentReceiptV1.model_validate(decoded)
            except (ValidationError, ValueError) as exc:
                raise AuthoringIntentStoreError(
                    "finished AuthoringIntent receipt is malformed"
                ) from exc
            if raw != self._render_receipt(legacy) or legacy.intent_id != intent_id:
                raise AuthoringIntentStoreError(
                    "finished AuthoringIntent receipt does not reproduce"
                )
            # Pre-release v1 receipts omitted payload bytes and cannot rehydrate a
            # wire-valid AuthoringIntent; treat them as expired rather than corrupt.
            return None
        try:
            event = _parse_authoring_intent_event(raw)
        except (ValidationError, ValueError) as exc:
            raise AuthoringIntentStoreError(
                "finished AuthoringIntent receipt is malformed"
            ) from exc
        if (
            raw != self._render_event(event)
            or event.intent.intent_id != intent_id
            or _intent_is_pending(event.intent)
        ):
            raise AuthoringIntentStoreError("finished AuthoringIntent receipt does not reproduce")
        return event.intent

    def _delete_intent_directory(self, directory: Path) -> None:
        global _HISTORY_MEMO_BYTES
        shutil.rmtree(directory, ignore_errors=True)
        with _HISTORY_MEMO_LOCK:
            _HISTORY_MEMO_BYTES -= sum(item.raw_size for item in _HISTORY_MEMO.pop(directory, ()))
        with _FINGERPRINT_MEMO_LOCK:
            _FINGERPRINT_MEMO.pop(directory, None)

    def _intent_directories(self) -> tuple[Path, ...]:
        return tuple(
            path
            for path in sorted(self.root.glob("AIT-*"), key=lambda item: item.name)
            if path.is_dir() and not path.is_symlink()
        )

    def _event_paths(self, directory: Path) -> tuple[Path, ...]:
        if (
            not AUTHORING_INTENT_ID_RE.fullmatch(directory.name)
            or directory.is_symlink()
            or not directory.is_dir()
        ):
            if self._retention == "off":
                raise intent_not_found(
                    f"AuthoringIntent {directory.name!r} does not exist; this instance keeps "
                    "an intent only while it is in progress, so read a finished write's "
                    "result from accepted state"
                )
            raise intent_not_found(f"AuthoringIntent {directory.name!r} does not exist")
        events_directory = directory / "events"
        if events_directory.is_symlink() or not events_directory.is_dir():
            raise AuthoringIntentStoreError("AuthoringIntent event directory is invalid")
        paths = tuple(sorted(events_directory.glob("*.json"), key=lambda item: item.name))
        if not paths:
            raise AuthoringIntentStoreError("AuthoringIntent event stream is empty")
        return paths

    def _validated_fingerprint_state(self, directory: Path) -> _FingerprintState:
        with _FINGERPRINT_MEMO_LOCK:
            cached = _FINGERPRINT_MEMO.get(directory)
            if cached is not None:
                _FINGERPRINT_MEMO.move_to_end(directory)
        if cached is not None:
            paths = self._event_paths(directory)
            if len(paths) == cached.event_count:
                digest = hashlib.sha256()
                for sequence, path in enumerate(paths):
                    if (
                        path.name != f"{sequence:020d}.json"
                        or path.is_symlink()
                        or not path.is_file()
                    ):
                        break
                    try:
                        raw = path.read_bytes()
                    except OSError:
                        break
                    digest.update(len(raw).to_bytes(8, "big"))
                    digest.update(hashlib.sha256(raw).digest())
                else:
                    if digest.digest() == cached.stream_digest:
                        return cached.state
        # A changed stream, eviction or restart always takes the ordinary full
        # canonical/model/chain validation path. It alone publishes a new proof.
        # Suspicious paths/read failures also go there, preserving the first
        # refusal even when an earlier event's bytes have changed too.
        return _fingerprint_state(self._validated_events(directory)[-1].intent)

    def _validated_events(self, directory: Path) -> tuple[AuthoringIntentEvent, ...]:
        """Private parsed events, reused only after checking exact persisted bytes.

        Every invocation still checks paths, content hashes and stream links.
        Only JSON/model/canonical validation of identical bytes is elided. A
        valid shorter prefix retains the cold loader's semantics; no cached
        suffix is resurrected. Cache publication happens after complete success.
        """
        paths = self._event_paths(directory)
        cached = _history_memo_get(directory)
        validated: list[_ValidatedEvent] = []
        # Most transitions repeat a large immutable payload. Share it only
        # inside private validated state and only under its verified commitment.
        # Outward copies remain independent, including the transform input.
        # The commitment is the CREATE FINGERPRINT, never the payload digest: a
        # change set's payload digest deliberately drops its rationale, so two
        # revisions that differ only in prose share one payload digest and are
        # not one payload. The fingerprint digests the whole payload, so equal
        # fingerprints on one reproduced event mean equal payloads.
        payloads: dict[tuple[type[object], str], AuthoringPayload] = {
            (
                type(item.event.intent.payload),
                item.event.intent.create_fingerprint,
            ): item.event.intent.payload
            for item in cached
        }
        events: list[AuthoringIntentEvent] = []
        previous: str | None = None
        operation_keys: set[str] = set()
        for sequence, path in enumerate(paths):
            if path.name != f"{sequence:020d}.json" or path.is_symlink() or not path.is_file():
                raise AuthoringIntentStoreError("AuthoringIntent event sequence is not contiguous")
            try:
                raw = path.read_bytes()
                raw_digest = hashlib.sha256(raw).digest()
                old = cached[sequence] if sequence < len(cached) else None
                if old is not None and old.raw_size == len(raw) and old.raw_digest == raw_digest:
                    validated_event = old
                else:
                    event, rendered = _decode_authoring_intent_event(raw)
                    if raw != rendered:
                        raise AuthoringIntentStoreError("AuthoringIntent event is not canonical")
                    key = (type(event.intent.payload), event.intent.create_fingerprint)
                    payload = payloads.setdefault(key, event.intent.payload)
                    if payload is not event.intent.payload:
                        event = event.model_copy(
                            update={"intent": event.intent.model_copy(update={"payload": payload})}
                        )
                    validated_event = _ValidatedEvent(raw_digest, len(raw), event)
                event = validated_event.event
            except (OSError, ValidationError, ValueError) as exc:
                raise AuthoringIntentStoreError("AuthoringIntent event is malformed") from exc
            if event.sequence != sequence or event.previous_event_digest != previous:
                raise AuthoringIntentStoreError("AuthoringIntent event chain is broken")
            if event.operation_key in operation_keys:
                raise AuthoringIntentStoreError("AuthoringIntent operation key was replayed")
            if event.intent.intent_id != directory.name:
                raise AuthoringIntentStoreError("AuthoringIntent event names another stream")
            events.append(event)
            validated.append(validated_event)
            operation_keys.add(event.operation_key)
            previous = event.event_digest
        _history_memo_put(directory, tuple(validated))
        _fingerprint_memo_put(directory, tuple(validated))
        return tuple(events)

    @staticmethod
    def _render_event(event: AuthoringIntentEvent) -> bytes:
        return canonical_bytes(event.model_dump(mode="json")) + b"\n"

    @staticmethod
    def _validate_transition(
        current: AuthoringIntent,
        updated: AuthoringIntent,
        *,
        allow_rebase: bool = False,
    ) -> None:
        immutable = (
            "intent_id",
            "instance_id",
            "actor_id",
            "canonical_timestamp",
        )
        if any(getattr(current, name) != getattr(updated, name) for name in immutable):
            raise AuthoringIntentStoreError("AuthoringIntent transition changed immutable identity")
        if current.base_coordinate != updated.base_coordinate:
            if not allow_rebase:
                raise AuthoringIntentStoreError(
                    "AuthoringIntent transition changed immutable base coordinate"
                )
            if (
                current.semantic_identity != updated.semantic_identity
                or current.payload != updated.payload
                or current.payload_digest != updated.payload_digest
                or current.create_fingerprint != updated.create_fingerprint
                or current.change_set_claim_identities != updated.change_set_claim_identities
                or updated.intent_revision != current.intent_revision + 1
                or updated.last_preflight is not None
                or updated.candidate_status.state != "draft"
            ):
                raise AuthoringIntentStoreError(
                    "AuthoringIntent rebase changed more than its checked protocol fields"
                )
        if updated.intent_revision < current.intent_revision:
            raise AuthoringIntentStoreError("AuthoringIntent revision regressed")


__all__ = [
    "AUTHORING_FINISHED_RECEIPT_DIGEST_DOMAIN",
    "AUTHORING_INTENT_EVENT_DIGEST_DOMAIN",
    "AuthoringIntentEvent",
    "AuthoringIntentStore",
    "AuthoringIntentStoreError",
    "FinishedAuthoringIntentReceipt",
    "authoring_intent_event_digest",
    "build_authoring_intent_event",
    "build_finished_authoring_receipt",
]
