"""Non-CAS leases closing body-store to journal-append reachability gaps."""

from __future__ import annotations

import fcntl
import json
import os
import stat
import tempfile
import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from cruxible_client.contracts.canonical import Sha256Value, canonical_bytes, typed_digest
from cruxible_client.contracts.content_memo import ValueMemo
from cruxible_client.contracts.errors import ExecutionError
from cruxible_core.exhaust.payloads import UnavailablePayload, read_payload
from cruxible_core.exhaust.records import (
    JournalEventKindV1,
    StoredProcedureJournalRecordV1,
)
from cruxible_core.storage import fsync_directory as _fsync_directory
from cruxible_core.storage.cas import (
    BodyAccessContext,
    CasObjectMetadata,
    ContentAddressedBodyStore,
)

if TYPE_CHECKING:
    from cruxible_core.procedures.execution import ProcedureRunAdmission

PENDING_RESERVATION_DOMAIN = "playbill-pending-admission-material-reservation-v1"
RUN_RESERVATION_DOMAIN = "playbill-run-material-reservation-v1"
RUN_MATERIAL_INVOCATION_DOMAIN = "playbill-run-material-invocation-v1"
_STORE_MARKER_NAME = ".procedure-material-store-v1"
_STORE_MARKER_BYTES = b"playbill-procedure-material-store-v1\n"

_RESERVATION_LOCKS_GUARD = threading.Lock()
_RESERVATION_LOCKS: dict[Path, threading.RLock] = {}
_HELD_RESERVATION_FDS = threading.local()
_OPEN_RESERVATION_FDS: set[int] = set()


def _before_fork_reservation_locks() -> None:
    _RESERVATION_LOCKS_GUARD.acquire()


def _after_fork_in_parent_reservation_locks() -> None:
    _RESERVATION_LOCKS_GUARD.release()


def _reset_reservation_locks_after_fork() -> None:
    """Clear inherited lock ownership and open flock descriptors in a forked child."""

    global _RESERVATION_LOCKS_GUARD, _RESERVATION_LOCKS
    global _HELD_RESERVATION_FDS, _OPEN_RESERVATION_FDS
    fds = tuple(_OPEN_RESERVATION_FDS)
    _RESERVATION_LOCKS_GUARD = threading.Lock()
    _RESERVATION_LOCKS = {}
    _HELD_RESERVATION_FDS = threading.local()
    _OPEN_RESERVATION_FDS = set()
    for fd in fds:
        try:
            os.close(fd)
        except OSError:
            pass


if hasattr(os, "register_at_fork"):
    os.register_at_fork(
        before=_before_fork_reservation_locks,
        after_in_parent=_after_fork_in_parent_reservation_locks,
        after_in_child=_reset_reservation_locks_after_fork,
    )


def _reservation_root_rlock(root: Path) -> threading.RLock:
    with _RESERVATION_LOCKS_GUARD:
        lock = _RESERVATION_LOCKS.get(root)
        if lock is None:
            lock = threading.RLock()
            _RESERVATION_LOCKS[root] = lock
        return lock


class ProcedureMaterialReservationError(ExecutionError):
    """Reservation storage is missing, corrupt, or inconsistent."""


class ProcedureMaterialRecoveryRequired(ProcedureMaterialReservationError):
    code = "run_recovery_required"


class _StrictReservationModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def _sha256(value: str | None) -> str | None:
    if value is not None:
        Sha256Value.from_tagged(value)
    return value


class PendingAdmissionMaterialReservationV1(_StrictReservationModel):
    tag: Literal["playbill-pending-admission-material-reservation-v1"] = (
        "playbill-pending-admission-material-reservation-v1"
    )
    reservation_id: str
    instance_id: str
    run_id: str
    admission_binding_digest: str
    input_name: str
    plane: Literal["landed_capture", "exhaust"]
    body_digest: str
    intended_event_kind: Literal["admission_bound"] = "admission_bound"

    _digests = field_validator("reservation_id", "admission_binding_digest", "body_digest")(_sha256)

    @model_validator(mode="after")
    def _identity(self) -> "PendingAdmissionMaterialReservationV1":
        if self.reservation_id != pending_reservation_id(self):
            raise ValueError("pending-admission reservation id does not reproduce")
        return self


class RunMaterialReservationV1(_StrictReservationModel):
    tag: Literal["playbill-run-material-reservation-v1"] = "playbill-run-material-reservation-v1"
    reservation_id: str
    instance_id: str
    run_id: str | None
    admission_binding_digest: str | None
    invocation_id: str
    body_digest: str
    intended_event_kind: JournalEventKindV1

    _digests = field_validator(
        "reservation_id",
        "admission_binding_digest",
        "invocation_id",
        "body_digest",
    )(_sha256)

    @model_validator(mode="after")
    def _identity(self) -> "RunMaterialReservationV1":
        if self.reservation_id != run_reservation_id(self):
            raise ValueError("run-material reservation id does not reproduce")
        return self


class RunMaterialReservationGroupV1(_StrictReservationModel):
    tag: Literal["playbill-run-material-reservation-group-v1"] = (
        "playbill-run-material-reservation-group-v1"
    )
    reservation_id: str
    members: tuple[RunMaterialReservationV1, ...]

    @model_validator(mode="after")
    def _identity(self) -> "RunMaterialReservationGroupV1":
        if not self.members or len({item.reservation_id for item in self.members}) != len(
            self.members
        ):
            raise ValueError("reservation group must have distinct members")
        expected = typed_digest(
            Sha256Value, self.tag, {"members": [item.reservation_id for item in self.members]}
        ).tagged
        if self.reservation_id != expected:
            raise ValueError("reservation group id does not reproduce")
        return self


MaterialReservationV1 = PendingAdmissionMaterialReservationV1 | RunMaterialReservationV1


def _reservation_preimage(record: MaterialReservationV1) -> dict[str, object]:
    payload = record.model_dump(mode="json")
    payload.pop("tag")
    payload.pop("reservation_id")
    return payload


#: Reservation ids by their exact preimage strings: a reservation is minted and
#: then validated, which reproduces its id, so each id is hashed once.
_RESERVATION_IDS: ValueMemo[str] = ValueMemo(capacity=1024)


def _reservation_id(domain: str, record: MaterialReservationV1) -> str:
    return _reservation_id_fields(domain, _reservation_preimage(record))


def _reservation_id_fields(domain: str, preimage: dict[str, object]) -> str:
    def derive() -> str:
        return typed_digest(Sha256Value, domain, preimage).tagged

    if not all(value is None or type(value) is str for value in preimage.values()):
        return derive()
    # Keyed by the preimage's own strings, never by the record object.
    return _RESERVATION_IDS.derive((domain, tuple(preimage.items())), derive)


def pending_reservation_id(record: PendingAdmissionMaterialReservationV1) -> str:
    return _reservation_id(PENDING_RESERVATION_DOMAIN, record)


def run_reservation_id(record: RunMaterialReservationV1) -> str:
    return _reservation_id(RUN_RESERVATION_DOMAIN, record)


def make_pending_reservation(
    *,
    instance_id: str,
    run_id: str,
    admission_binding_digest: str,
    input_name: str,
    plane: Literal["landed_capture", "exhaust"],
    body_digest: str,
) -> PendingAdmissionMaterialReservationV1:
    provisional = PendingAdmissionMaterialReservationV1.model_construct(
        reservation_id="sha256:" + "0" * 64,
        instance_id=instance_id,
        run_id=run_id,
        admission_binding_digest=admission_binding_digest,
        input_name=input_name,
        plane=plane,
        body_digest=body_digest,
        intended_event_kind="admission_bound",
    )
    return PendingAdmissionMaterialReservationV1.model_validate(
        {
            **provisional.model_dump(mode="json"),
            "reservation_id": pending_reservation_id(provisional),
        }
    )


def run_material_invocation_id(
    *,
    instance_id: str,
    partition_id: str,
    event_kind: JournalEventKindV1,
    run_id: str | None,
    admission_binding_digest: str | None,
    body_digest: str,
) -> str:
    return typed_digest(
        Sha256Value,
        RUN_MATERIAL_INVOCATION_DOMAIN,
        {
            "instance_id": instance_id,
            "partition_id": partition_id,
            "event_kind": event_kind,
            "run_id": run_id,
            "admission_binding_digest": admission_binding_digest,
            "body_digest": body_digest,
        },
    ).tagged


def make_run_reservation(
    *,
    instance_id: str,
    partition_id: str,
    event_kind: JournalEventKindV1,
    run_id: str | None,
    admission_binding_digest: str | None,
    body_digest: str,
) -> RunMaterialReservationV1:
    invocation_id = run_material_invocation_id(
        instance_id=instance_id,
        partition_id=partition_id,
        event_kind=event_kind,
        run_id=run_id,
        admission_binding_digest=admission_binding_digest,
        body_digest=body_digest,
    )
    preimage: dict[str, object] = {
        "instance_id": instance_id,
        "run_id": run_id,
        "admission_binding_digest": admission_binding_digest,
        "invocation_id": invocation_id,
        "body_digest": body_digest,
        "intended_event_kind": event_kind,
    }
    # The digest preimage does not need a provisional, unchecked model. Build
    # the final contract once; its validator still reproduces the same digest.
    return RunMaterialReservationV1.model_validate(
        {
            **preimage,
            "reservation_id": _reservation_id_fields(RUN_RESERVATION_DOMAIN, preimage),
        }
    )


def reserve_admission_material_body(
    *,
    bodies: ContentAddressedBodyStore,
    instance_id: str,
    run_id: str,
    admission_binding_digest: str,
    input_name: str,
    plane: Literal["landed_capture", "exhaust"],
    content: bytes,
) -> PendingAdmissionMaterialReservationV1:
    """Reserve before CAS visibility and leave the lease for admission-bound promotion."""

    body_digest = bodies.digest_bytes(content).tagged
    reservation = make_pending_reservation(
        instance_id=instance_id,
        run_id=run_id,
        admission_binding_digest=admission_binding_digest,
        input_name=input_name,
        plane=plane,
        body_digest=body_digest,
    )
    store = ProcedureMaterialReservationStore(bodies.reservation_root)
    with store.locked():
        existing = store._path(reservation.reservation_id).exists()
        store.reserve_locked(reservation)
        try:
            metadata = bodies.store(content, best_effort=True)
            if metadata.digest != reservation.body_digest:
                raise ProcedureMaterialReservationError(
                    "CAS store did not reproduce its pending material reservation"
                )
        except Exception:
            # A failed call cannot hand its new lease to the admission owner.
            # Preserve an existing lease, and leave process-crash recovery unchanged.
            if not existing:
                store.release_locked(reservation.reservation_id)
            raise
    return reservation


class ProcedureMaterialReservationStore:
    """Canonical sidecars and their process-shared reachability lock."""

    def __init__(self, root: Path) -> None:
        parent = root.parent
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if parent.is_symlink() or not parent.is_dir():
            raise ProcedureMaterialReservationError("reservation parent is not trustworthy")
        marker = parent / _STORE_MARKER_NAME
        if marker.exists() or marker.is_symlink():
            if marker.is_symlink() or not marker.is_file():
                raise ProcedureMaterialRecoveryRequired(
                    "run_recovery_required: reservation store marker is corrupt"
                )
            try:
                marker_bytes = marker.read_bytes()
            except OSError as exc:
                raise ProcedureMaterialRecoveryRequired(
                    "run_recovery_required: reservation store marker is unreadable"
                ) from exc
            if marker_bytes != _STORE_MARKER_BYTES:
                raise ProcedureMaterialRecoveryRequired(
                    "run_recovery_required: reservation store marker is corrupt"
                )
            if not root.exists() or root.is_symlink() or not root.is_dir():
                raise ProcedureMaterialRecoveryRequired(
                    "run_recovery_required: reservation root is missing or corrupt"
                )
        else:
            try:
                root.mkdir(mode=0o700, exist_ok=True)
            except OSError as exc:
                raise ProcedureMaterialReservationError(
                    "reservation root cannot be initialized"
                ) from exc
            if root.is_symlink() or not root.is_dir():
                raise ProcedureMaterialReservationError("reservation root is not trustworthy")
            descriptor, temp_name = tempfile.mkstemp(prefix=".store-marker-", dir=parent)
            temp = Path(temp_name)
            try:
                os.fchmod(descriptor, 0o600)
                with os.fdopen(descriptor, "wb", closefd=True) as handle:
                    handle.write(_STORE_MARKER_BYTES)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temp, marker)
                _fsync_directory(parent)
            finally:
                if temp.exists():
                    temp.unlink()
        os.chmod(root, 0o700)
        self.root = root.resolve(strict=True)
        self._marker_path = self.root.parent / marker.name
        self._lock_path = self.root / "reachability.lock"
        try:
            descriptor = os.open(
                self._lock_path,
                os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
            try:
                if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                    raise ProcedureMaterialReservationError(
                        "reservation reachability lock is not a regular file"
                    )
                os.fchmod(descriptor, 0o600)
            finally:
                os.close(descriptor)
        except OSError as exc:
            raise ProcedureMaterialReservationError(
                "reservation reachability lock is not trustworthy"
            ) from exc
        _fsync_directory(self.root)

    @contextmanager
    def locked(self) -> Iterator[None]:
        """Serialize reservation, Capture publication, and Capture erasure on this instance.

        Thread-reentrant and cross-process via per-root ``RLock`` plus exclusive
        ``flock`` on ``leases/procedure-material/reachability.lock``. Fork-safe
        via ``os.register_at_fork(...)``.

        Canonical lock order:
        ``holding_accepted_head()`` (``_state_lock`` -> ``activation_lock``)
        -> ``claim_reobservations._LOCK`` (and ``line_dispatch._LOCK`` /
           ``line_inbox._LOCK``)
        -> ``ProcedureMaterialReservationStore.locked()``
        -> ``capture_erasures._LOCK``
        -> ``journal_index._LOCK`` / ``ContentAddressedBodyStore._durability_lock``
           / ``LandingLog.operation``.
        """

        resolved = self.root
        owner_pid = os.getpid()
        rlock = _reservation_root_rlock(resolved)
        with rlock:
            held: dict[Path, int] | None = getattr(_HELD_RESERVATION_FDS, "counts", None)
            if held is None:
                held = {}
                _HELD_RESERVATION_FDS.counts = held
            depth = held.get(resolved, 0)
            if depth > 0:
                held[resolved] = depth + 1
                try:
                    yield
                finally:
                    if os.getpid() == owner_pid:
                        held[resolved] -= 1
                        if held[resolved] == 0:
                            del held[resolved]
                return
            if (
                not self.root.is_dir()
                or self.root.is_symlink()
                or not self._marker_path.is_file()
                or self._marker_path.is_symlink()
            ):
                raise ProcedureMaterialRecoveryRequired(
                    "run_recovery_required: reservation root is missing or corrupt"
                )
            flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
            try:
                if self._marker_path.read_bytes() != _STORE_MARKER_BYTES:
                    raise ProcedureMaterialRecoveryRequired(
                        "run_recovery_required: reservation store marker is corrupt"
                    )
                with _RESERVATION_LOCKS_GUARD:
                    descriptor = os.open(self._lock_path, flags)
                    _OPEN_RESERVATION_FDS.add(descriptor)
            except ProcedureMaterialRecoveryRequired:
                raise
            except OSError as exc:
                raise ProcedureMaterialRecoveryRequired(
                    "run_recovery_required: reservation reachability lock is missing or corrupt"
                ) from exc
            acquired = False
            try:
                try:
                    if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                        raise ProcedureMaterialRecoveryRequired(
                            "run_recovery_required: reservation reachability lock is corrupt"
                        )
                except ProcedureMaterialRecoveryRequired:
                    raise
                except OSError as exc:
                    raise ProcedureMaterialRecoveryRequired(
                        "run_recovery_required: reservation reachability lock is missing or corrupt"
                    ) from exc
                fcntl.flock(descriptor, fcntl.LOCK_EX)
                acquired = True
                held[resolved] = 1
                yield
            finally:
                if os.getpid() == owner_pid:
                    if acquired:
                        held.pop(resolved, None)
                        try:
                            fcntl.flock(descriptor, fcntl.LOCK_UN)
                        except OSError:
                            pass
                    with _RESERVATION_LOCKS_GUARD:
                        _OPEN_RESERVATION_FDS.discard(descriptor)
                        os.close(descriptor)

    def _path(self, reservation_id: str) -> Path:
        digest = Sha256Value.from_tagged(reservation_id)
        return self.root / f"{digest.value}.json"

    def reserve_many_locked(self, records: Sequence[RunMaterialReservationV1]) -> str:
        """One best-effort sidecar, published before any of the group's bodies."""
        members = tuple(records)
        reservation_id = typed_digest(
            Sha256Value,
            "playbill-run-material-reservation-group-v1",
            {"members": [item.reservation_id for item in members]},
        ).tagged
        group = RunMaterialReservationGroupV1(reservation_id=reservation_id, members=members)
        self.reserve_locked(group)
        return reservation_id

    def reserve_locked(
        self,
        record: MaterialReservationV1 | RunMaterialReservationGroupV1,
    ) -> None:
        path = self._path(record.reservation_id)
        content = canonical_bytes(record.model_dump(mode="json")) + b"\n"
        if path.exists() or path.is_symlink():
            if path.is_symlink() or not path.is_file() or path.read_bytes() != content:
                raise ProcedureMaterialReservationError(
                    "reservation identity collides with different bytes"
                )
            return
        descriptor, temp_name = tempfile.mkstemp(prefix=".reservation-", dir=self.root)
        temp = Path(temp_name)
        try:
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "wb", closefd=True) as handle:
                handle.write(content)
                handle.flush()
            os.replace(temp, path)
        finally:
            if temp.exists():
                temp.unlink()

    def release_locked(self, reservation_id: str) -> None:
        path = self._path(reservation_id)
        if not path.exists() and not path.is_symlink():
            return
        if path.is_symlink() or not path.is_file():
            raise ProcedureMaterialReservationError("reservation file is not trustworthy")
        path.unlink()

    def release(self, reservation_id: str) -> None:
        with self.locked():
            self.release_locked(reservation_id)

    def active_locked(self) -> tuple[MaterialReservationV1, ...]:
        records: list[MaterialReservationV1] = []
        self._active_groups: dict[str, tuple[str, ...]] = {}
        for path in sorted(self.root.glob("*.json"), key=lambda item: item.name):
            try:
                if path.is_symlink() or not path.is_file():
                    raise ValueError("reservation path is not a regular file")
                raw = path.read_bytes()
                payload = json.loads(raw)
                tag = payload.get("tag") if isinstance(payload, dict) else None
                model = (
                    PendingAdmissionMaterialReservationV1
                    if tag == "playbill-pending-admission-material-reservation-v1"
                    else RunMaterialReservationV1
                    if tag == "playbill-run-material-reservation-v1"
                    else RunMaterialReservationGroupV1
                    if tag == "playbill-run-material-reservation-group-v1"
                    else None
                )
                if model is None:
                    raise ValueError("unknown reservation tag")
                record = model.model_validate(payload)
                expected = canonical_bytes(record.model_dump(mode="json")) + b"\n"
                if raw != expected or path != self._path(record.reservation_id):
                    raise ValueError("reservation bytes/path are not canonical")
            except Exception as exc:
                raise ProcedureMaterialRecoveryRequired(
                    "run_recovery_required: reservation sidecar is corrupt"
                ) from exc
            if isinstance(record, RunMaterialReservationGroupV1):
                self._active_groups[record.reservation_id] = tuple(
                    member.reservation_id for member in record.members
                )
                records.extend(record.members)
            else:
                records.append(record)
        return tuple(records)

    def active(self) -> tuple[MaterialReservationV1, ...]:
        with self.locked():
            return self.active_locked()

    def recover(
        self,
        records: Sequence[StoredProcedureJournalRecordV1]
        | Callable[[MaterialReservationV1], Sequence[StoredProcedureJournalRecordV1]],
        *,
        bodies: ContentAddressedBodyStore,
    ) -> tuple[str, ...]:
        """Release leases after an authenticated, complete journal scan.

        ``records`` must contain the complete authenticated scan for this instance;
        a partial scan cannot prove that a pre-append reservation is unreferenced.
        """

        return self._recover(records, bodies=bodies, include_pending_admission=True)

    def recover_run_material(
        self,
        records: Sequence[StoredProcedureJournalRecordV1]
        | Callable[[MaterialReservationV1], Sequence[StoredProcedureJournalRecordV1]],
        *,
        bodies: ContentAddressedBodyStore,
        intended_event_kinds: frozenset[JournalEventKindV1] | None = None,
    ) -> tuple[str, ...]:
        """Recover append-window leases without racing pending Line admission material.

        ``intended_event_kinds`` scopes recovery to the leases the scan can speak
        for: a writer whose complete scan covers only the journals carrying those
        event kinds must not release a lease another journal's records reference.
        """

        return self._recover(
            records,
            bodies=bodies,
            include_pending_admission=False,
            intended_event_kinds=intended_event_kinds,
        )

    def _recover(
        self,
        records: Sequence[StoredProcedureJournalRecordV1]
        | Callable[[MaterialReservationV1], Sequence[StoredProcedureJournalRecordV1]],
        *,
        bodies: ContentAddressedBodyStore,
        include_pending_admission: bool,
        intended_event_kinds: frozenset[JournalEventKindV1] | None = None,
    ) -> tuple[str, ...]:

        released: list[str] = []
        self.unavailable: list[UnavailablePayload] = []
        unavailable_reservations: set[str] = set()
        access = BodyAccessContext(principal_id="procedure-material-recovery", can_read_body=True)
        with self.locked():
            for reservation in self.active_locked():
                if (
                    isinstance(reservation, PendingAdmissionMaterialReservationV1)
                    and not include_pending_admission
                ):
                    continue
                if (
                    intended_event_kinds is not None
                    and reservation.intended_event_kind not in intended_event_kinds
                ):
                    continue
                matches: list[StoredProcedureJournalRecordV1] = []
                for stored in records(reservation) if callable(records) else records:
                    record = stored.record
                    if record.stream.instance_id != reservation.instance_id:
                        continue
                    if record.event_kind != reservation.intended_event_kind:
                        continue
                    if record.run_id != reservation.run_id:
                        continue
                    if record.admission_binding_digest != reservation.admission_binding_digest:
                        continue
                    if isinstance(reservation, RunMaterialReservationV1):
                        expected_invocation = run_material_invocation_id(
                            instance_id=record.stream.instance_id,
                            partition_id=record.partition_id,
                            event_kind=record.event_kind,
                            run_id=record.run_id,
                            admission_binding_digest=record.admission_binding_digest,
                            body_digest=record.payload_digest,
                        )
                        if (
                            record.payload_digest == reservation.body_digest
                            and reservation.invocation_id == expected_invocation
                        ):
                            matches.append(stored)
                        continue
                    try:
                        from cruxible_core.procedures.terminal_payloads import (
                            join_admission_bound_read,
                        )

                        payload = read_payload(bodies, record.payload_digest, access=access)
                        payload = join_admission_bound_read(payload, bodies, access=access)
                        if isinstance(payload, UnavailablePayload):
                            self.unavailable.append(payload)
                            unavailable_reservations.add(reservation.reservation_id)
                            break
                    except Exception as exc:
                        raise ProcedureMaterialRecoveryRequired(
                            "run_recovery_required: admission reference cannot be authenticated"
                        ) from exc
                    members = _validated_admission_material_members(
                        payload, bodies=bodies, access=access
                    )
                    if any(
                        member.input_name == reservation.input_name
                        and member.plane == reservation.plane
                        and member.body_digest == reservation.body_digest
                        for member in members
                    ):
                        matches.append(stored)
                if len(matches) > 1:
                    raise ProcedureMaterialRecoveryRequired(
                        "run_recovery_required: reservation has multiple authenticated references"
                    )
                if reservation.reservation_id not in unavailable_reservations:
                    released.append(reservation.reservation_id)
            # Validate the complete scan before removing a group lease. A failure
            # on a later member must leave every earlier member reachable.
            remaining = set(released)
            withheld: set[str] = set()
            for group_id, members in self._active_groups.items():
                if unavailable_reservations.intersection(members):
                    remaining.difference_update(members)
                    withheld.update(members)
                    continue
                selected = remaining.intersection(members)
                if selected:
                    if len(selected) != len(members):
                        raise ProcedureMaterialRecoveryRequired(
                            "run_recovery_required: recovery covers only part "
                            "of a reservation group"
                        )
                    self.release_locked(group_id)
                    remaining.difference_update(members)
            for reservation_id in remaining:
                self.release_locked(reservation_id)
        return tuple(item for item in released if item not in withheld)


def _validated_admission_material_members(
    payload: object, *, bodies: Any = None, access: BodyAccessContext | None = None
) -> tuple[Any, ...]:
    """Parse a V3 admission manifest without creating a module import cycle."""

    if not isinstance(payload, dict):
        raise ProcedureMaterialRecoveryRequired(
            "run_recovery_required: admission payload is not an object"
        )
    try:
        from cruxible_core.procedures.execution import parse_admission_payload

        bound = parse_admission_payload(payload, bodies=bodies, access=access)
    except Exception as exc:
        raise ProcedureMaterialRecoveryRequired(
            "run_recovery_required: admission material manifest is corrupt"
        ) from exc
    return tuple(bound.admission_material_manifest.members)


__all__ = [
    "PendingAdmissionMaterialReservationV1",
    "ProcedureMaterialRecoveryRequired",
    "ProcedureMaterialReservationError",
    "ProcedureMaterialReservationStore",
    "RunMaterialReservationV1",
    "ReservedCaptureStore",
    "make_pending_reservation",
    "make_run_reservation",
    "pending_reservation_id",
    "run_material_invocation_id",
    "run_reservation_id",
    "reserve_admission_material_body",
]


class ReservedCaptureStore:
    """Keep produced Capture objects GC-reachable until their event is durable."""

    def __init__(
        self,
        *,
        bodies: ContentAddressedBodyStore,
        reservations: ProcedureMaterialReservationStore,
        admission: ProcedureRunAdmission,
        event_kind: JournalEventKindV1 = "produced_capture",
    ) -> None:
        self._bodies = bodies
        self._reservations = reservations
        self._admission = admission
        self._event_kind = event_kind
        self.pending: list[RunMaterialReservationV1] = []

    def store(self, content: bytes) -> CasObjectMetadata:
        body_digest = self._bodies.digest_bytes(content).tagged
        reservation = make_run_reservation(
            instance_id=self._admission.instance_id,
            partition_id=self._admission.journal_partition_id,
            event_kind=self._event_kind,
            run_id=self._admission.run_id,
            admission_binding_digest=self._admission.admission_binding_digest,
            body_digest=body_digest,
        )
        with self._reservations.locked():
            self._reservations.reserve_locked(reservation)
            metadata = self._bodies.store(content, best_effort=True)
        if metadata.digest != reservation.body_digest:
            raise ExecutionError("reserved Capture material digest did not reproduce")
        if all(item.reservation_id != reservation.reservation_id for item in self.pending):
            self.pending.append(reservation)
        return metadata

    def verify(self, digest: str) -> bool:
        return self._bodies.verify(digest)

    def read(self, digest: str, *, access: BodyAccessContext) -> bytes:
        return self._bodies.read(digest, access=access)

    def release(self) -> None:
        with self._reservations.locked():
            for reservation in self.pending:
                self._reservations.release_locked(reservation.reservation_id)
        self.pending.clear()
