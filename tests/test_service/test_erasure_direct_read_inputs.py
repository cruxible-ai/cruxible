"""Tests for `erasure-protects-directly-read-inputs`: native ReadNode / admission_bound protection.

Verifies both sequential protection (including split v11/v12 admission_bound payloads)
and concurrent serialization between run admission and Capture erasure for workspace
and snapshot governed Sources, plus replay survival after refused erasures.
"""

from __future__ import annotations

import base64
import fcntl
import os
import threading
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from cruxible_client.authoring.procedures import Sequence
from cruxible_client.contracts.artifacts import ArtifactIdentity
from cruxible_client.contracts.canonical import canonical_bytes
from cruxible_client.contracts.capture_erasure import CaptureEraseRefusedError
from cruxible_client.contracts.captures import (
    CaptureContract,
    capture_contract_path,
    render_capture_contract,
)
from cruxible_client.contracts.procedures.authored import ReturnFields
from cruxible_client.contracts.sources import (
    SnapshotSourceSpec,
    SourceRegistration,
    WorkspaceSourceSpec,
    render_source,
    source_path,
)
from cruxible_core.documents.workspace_file import WorkspaceFileReader
from cruxible_core.exhaust.backends import LocalJournalBackend
from cruxible_core.exhaust.payloads import read_payload
from cruxible_core.procedures.execution import ProcedureExecutor
from cruxible_core.procedures.terminal_payloads import (
    ADMISSION_BOUND_PAYLOAD_V11_TAG,
    ADMISSION_BOUND_PAYLOAD_V12_TAG,
    ADMISSION_STATIC_COMMITMENTS_V1_TAG,
)
from cruxible_core.service.discovery.runs import procedure_run_stream
from cruxible_core.service.procedures.procedure_replay import (
    service_playbill_procedure_run_replay_inputs,
)
from cruxible_core.service.procedures.procedure_runs import (
    ProcedureRunRequest,
    service_run_playbill_procedure,
)
from cruxible_core.storage.cas import BodyAccessContext, ContentAddressedBodyStore
from cruxible_core.storage.material_reservations import ProcedureMaterialReservationStore
from cruxible_core.storage.read_positions import body_present
from tests.core_support._candidate_support import submit_member_candidate
from tests.core_support._knowledge_loop_support import accept_proposal
from tests.core_support._light_capture_support import file_contract
from tests.support.capture_erasure_world import READ, ErasureWorld, erasure_world
from tests.test_procedures.test_procedure_source_runs import NOW, _actor
from tests.test_service.test_capture_erasure import _erase, _records
from tests.test_service.test_capture_erasure_concurrency import TIMEOUT, _assert_flock_held

_ACCESS = BodyAccessContext(principal_id="erasure-direct-read-test", can_read_body=True)


def _assert_flock_free(lock_path: Path, *, context: str) -> None:
    """Assert the OS flock on ``lock_path`` is NOT held (if the lock file exists)."""

    if not lock_path.exists():
        return
    fd = os.open(lock_path, os.O_RDWR)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            pytest.fail(f"expected reachability.lock flock to be free ({context}), but it was held")
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _install_native_read_procedure(
    world: ErasureWorld,
    *,
    source_id: str,
    source_spec: WorkspaceSourceSpec | SnapshotSourceSpec,
    contract_name: str,
    procedure_name: str,
    erasure: bool,
) -> CaptureContract:
    """Accept a governed Source, CaptureContract, and native ReadNode Procedure."""

    from cruxible_client.contracts.authoring.inputs import ProcedureInput
    from cruxible_client.contracts.proposal_models import AuthenticatedActor
    from cruxible_core.authoring.coordinator import AuthoringIntentCoordinator
    from cruxible_core.service.authoring.documents import service_inspect_playbill_proposal

    contract = file_contract(name=contract_name, erasure=erasure)
    source = SourceRegistration(
        identity=ArtifactIdentity(kind="Source", name=source_id),
        observation="static" if isinstance(source_spec, SnapshotSourceSpec) else "live",
        spec=source_spec,
    )
    inspection = submit_member_candidate(
        world.instance,
        members={
            capture_contract_path(contract.identity.name): render_capture_contract(contract),
            source_path(source_id): render_source(source),
        },
        actor_id="owner",
        proposal_name=f"add-native-src-{procedure_name}",
        proposal_family="claim-type",
        timestamp="2026-09-12T12:18:00.000000Z",
    )
    accept_proposal(world.instance, world.owner, inspection)

    seq = Sequence(
        procedure_name,
        output={"capture": f"capture<{contract_name}>"},
    )
    step = seq.read_source(
        "feed",
        source_id=source_id,
        source_class="snapshot" if isinstance(source_spec, SnapshotSourceSpec) else None,
        capture_contract=contract_name,
    )
    seq.returns(ReturnFields(fields={"capture": step["capture"]}))
    coordinator = AuthoringIntentCoordinator.for_instance(world.instance)
    submitted = coordinator.submit_input(
        actor=AuthenticatedActor(actor_id="owner"),
        input=ProcedureInput(kind="procedure", spec=seq.spec()),
        canonical_timestamp="2026-09-12T12:18:05.000000Z",
    )
    assert submitted.status.proposal_id is not None, submitted.intent.last_preflight
    accept_proposal(
        world.instance,
        world.owner,
        service_inspect_playbill_proposal(world.instance, proposal_id=submitted.status.proposal_id),
    )
    return contract


def _workspace_reader(world: ErasureWorld) -> WorkspaceFileReader:
    return WorkspaceFileReader(
        instance_id=world.instance.descriptor.instance_id,
        operating_profile="local",
        attached_roots=(world.root.resolve(),),
    )


def _run_native(
    world: ErasureWorld,
    procedure_name: str,
    *,
    offset_minutes: int,
    workspace_file_reader: WorkspaceFileReader | None = None,
) -> Any:
    at = NOW + timedelta(minutes=offset_minutes)
    return service_run_playbill_procedure(
        world.instance,
        name=procedure_name,
        request=ProcedureRunRequest(input={}, evaluation_time=at),
        actor_context=_actor(world.instance).model_copy(update={"timestamp": at}),
        workspace_file_reader=workspace_file_reader,
    )


def _raw_admission_payload_for_run(world: ErasureWorld, run_id: str) -> dict[str, Any]:
    exhaust_root = world.instance._validated_paths(
        world.instance.root, world.instance.descriptor.storage
    )["exhaust"]
    journal = LocalJournalBackend(exhaust_root / "procedure-runs")
    stream = procedure_run_stream(world.instance)
    recs = journal.select_records(stream, run_id=run_id, event_kind="admission_bound")
    assert len(recs) == 1
    payload = read_payload(
        world.instance.body_store(), recs[0].record.payload_digest, access=_ACCESS
    )
    assert isinstance(payload, dict)
    return payload


def test_sequential_workspace_read_node_blocks_erasure_of_shared_body_and_replays(
    tmp_path: Path,
) -> None:
    """Sequential (no race): native workspace ReadNode protects shared bytes from erasure."""

    world = erasure_world(tmp_path, erasure=True)
    expected_bytes = world.instance.body_store().read(world.body, access=READ)
    _install_native_read_procedure(
        world,
        source_id="ws-orders-perm",
        source_spec=WorkspaceSourceSpec(path="data/osv-advisory.json"),
        contract_name="test.ws-native-perm",
        procedure_name="native-ws-perm",
        erasure=False,
    )

    state = _run_native(
        world,
        "native-ws-perm",
        offset_minutes=20,
        workspace_file_reader=_workspace_reader(world),
    )
    assert state.status == "succeeded", state.terminal
    assert state.run_id is not None

    # Confirm the landed admission_bound payload is stored in split v12 form on disk.
    raw_adm = _raw_admission_payload_for_run(world, state.run_id)
    assert raw_adm.get("tag") == ADMISSION_BOUND_PAYLOAD_V12_TAG

    # Erasing the erasable Capture that shares the exact same body bytes MUST refuse.
    with pytest.raises(CaptureEraseRefusedError) as refused:
        preview = _erase(world)
        _erase(world, dry_run=False, at=preview.coordinate.digest)
    assert refused.value.error_code == "cruxible.capture.erasure_prohibited"
    assert world.instance.body_store().verify(world.body)
    assert body_present(world.instance.body_store(), world.body) is True
    assert not _records(world)

    # After the refused erase, replay input loading succeeds and returns the exact bytes.
    replay_inputs = service_playbill_procedure_run_replay_inputs(
        world.instance, run_id=state.run_id, access=READ
    )
    assert replay_inputs.run_id == state.run_id
    feed_input = replay_inputs.inputs["feed"]
    assert feed_input.kind == "file" and feed_input.file is not None
    assert feed_input.file.capture_digest == state.result["capture"]
    assert feed_input.file.bytes_digest == world.body
    assert base64.b64decode(feed_input.file.content_base64) == expected_bytes


def test_sequential_snapshot_read_node_blocks_erasure_of_shared_body_and_replays(
    tmp_path: Path,
) -> None:
    """Sequential (no race): native snapshot ReadNode under non-erasable contract protects bytes."""

    world = erasure_world(tmp_path, erasure=True)
    expected_bytes = world.instance.body_store().read(world.body, access=READ)
    _install_native_read_procedure(
        world,
        source_id="snap-orders-perm",
        source_spec=SnapshotSourceSpec(
            body_digest=world.body,
            byte_length=len(expected_bytes),
            label="orders.json",
        ),
        contract_name="test.snap-native-perm",
        procedure_name="native-snap-perm",
        erasure=False,
    )

    state = _run_native(world, "native-snap-perm", offset_minutes=20)
    assert state.status == "succeeded", state.terminal
    assert state.run_id is not None

    with pytest.raises(CaptureEraseRefusedError) as refused:
        preview = _erase(world)
        _erase(world, dry_run=False, at=preview.coordinate.digest)
    assert refused.value.error_code == "cruxible.capture.erasure_prohibited"
    assert world.instance.body_store().verify(world.body)
    assert not _records(world)

    replay_inputs = service_playbill_procedure_run_replay_inputs(
        world.instance, run_id=state.run_id, access=READ
    )
    assert replay_inputs.run_id == state.run_id
    feed_input = replay_inputs.inputs["feed"]
    assert feed_input.kind == "file" and feed_input.file is not None
    assert feed_input.file.capture_digest == state.result["capture"]
    assert feed_input.file.bytes_digest == world.body
    assert base64.b64decode(feed_input.file.content_base64) == expected_bytes


def test_sequential_read_node_with_same_erasure_rule_still_allows_erasure(
    tmp_path: Path,
) -> None:
    """An erase allowed by existing rules (same erasure rule on ReadNode contract) still works."""

    world = erasure_world(tmp_path, erasure=True)
    _install_native_read_procedure(
        world,
        source_id="ws-orders-erasable",
        source_spec=WorkspaceSourceSpec(path="data/osv-advisory.json"),
        contract_name="test.ws-native-erasable",
        procedure_name="native-ws-erasable",
        erasure=True,
    )

    state = _run_native(
        world,
        "native-ws-erasable",
        offset_minutes=20,
        workspace_file_reader=_workspace_reader(world),
    )
    assert state.status == "succeeded", state.terminal

    preview = _erase(world)
    assert preview.status == "would_erase"
    erased = _erase(world, dry_run=False, at=preview.coordinate.digest)
    assert erased.status == "erased"
    assert not world.instance.body_store().verify(world.body)


def test_sequential_v11_split_admission_bound_protects_shared_body(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Split v11 admission_bound protects landed inputs and fails closed if split body is lost."""

    world = erasure_world(tmp_path, erasure=True)
    _install_native_read_procedure(
        world,
        source_id="ws-orders-v11",
        source_spec=WorkspaceSourceSpec(path="data/osv-advisory.json"),
        contract_name="test.ws-native-v11",
        procedure_name="native-ws-v11",
        erasure=False,
    )

    # Intercept split_admission_bound_payload to write a v11 split payload instead of v12.
    import cruxible_core.procedures.execution as exec_mod

    orig_split = exec_mod.split_admission_bound_payload
    v11_static_digests: list[str] = []

    def split_as_v11(payload: dict[str, Any], *, store: Any) -> dict[str, Any]:
        admission = payload["admission"]
        static_fields = (
            "full_pins",
            "node_pin_sets",
            "budget",
            "hard_caps",
            "resolved_provider_bindings",
            "selection_decision",
            "accepted_state_inputs",
            "landed_capture_inputs",
            "exhaust_inputs",
        )
        adm_static = {k: admission[k] for k in static_fields if k in admission}
        adm_inline = {k: v for k, v in admission.items() if k not in static_fields}
        plan = payload.get("acquisition_plan")
        plan_static = (
            {
                k: v
                for k, v in plan.items()
                if k not in ("occurrence_id", "occurrence_evaluation_time")
            }
            if isinstance(plan, dict)
            else None
        )
        static_body = {
            "tag": ADMISSION_STATIC_COMMITMENTS_V1_TAG,
            "admission_static": adm_static,
            "admission_material_manifest": payload["admission_material_manifest"],
            "acquisition_plan_static": plan_static,
        }
        static_digest = store(canonical_bytes(static_body))
        v11_static_digests.append(static_digest)
        return {
            "tag": ADMISSION_BOUND_PAYLOAD_V11_TAG,
            "admission": adm_inline,
            "admission_material_manifest_digest": payload["admission_material_manifest_digest"],
            "acquisition_plan_digest": payload.get("acquisition_plan_digest"),
            "required_reservation_ids": payload.get("required_reservation_ids", []),
            "static_commitments_digest": static_digest,
        }

    assert callable(orig_split)
    monkeypatch.setattr(exec_mod, "split_admission_bound_payload", split_as_v11)
    state = _run_native(
        world,
        "native-ws-v11",
        offset_minutes=20,
        workspace_file_reader=_workspace_reader(world),
    )
    monkeypatch.undo()
    assert state.status == "succeeded", state.terminal
    assert state.run_id is not None
    assert len(v11_static_digests) == 1
    raw_adm = _raw_admission_payload_for_run(world, state.run_id)
    assert raw_adm.get("tag") == ADMISSION_BOUND_PAYLOAD_V11_TAG

    # 1. With intact v11 split payload, erase MUST refuse as prohibited.
    with pytest.raises(CaptureEraseRefusedError) as refused:
        _erase(world)
    assert refused.value.error_code == "cruxible.capture.erasure_prohibited"
    assert world.instance.body_store().verify(world.body)

    # 2. If the split static_commitments body is lost, erase MUST fail closed as unavailable.
    world.instance.body_store().erase(v11_static_digests[0])
    with pytest.raises(CaptureEraseRefusedError) as unavail:
        _erase(world)
    assert unavail.value.error_code == "cruxible.capture.erasure_unavailable"
    assert world.instance.body_store().verify(world.body)


def test_overlap_workspace_read_node_admission_first_blocks_erasure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Order 1: workspace ReadNode enters admission lock and pauses before admission_bound.

    Erase waits for admission to finish, sees admission_bound.landed_capture_inputs,
    and refuses with ``cruxible.capture.erasure_prohibited``. Replay then loads the input.
    """

    world = erasure_world(tmp_path, erasure=True)
    _install_native_read_procedure(
        world,
        source_id="ws-overlap-1",
        source_spec=WorkspaceSourceSpec(path="data/osv-advisory.json"),
        contract_name="test.ws-overlap-1",
        procedure_name="native-ws-overlap-1",
        erasure=False,
    )
    lock_path = world.instance.body_store().reservation_root / "reachability.lock"
    preview = _erase(world)
    assert preview.status == "would_erase"

    admit_paused = threading.Event()
    allow_admit = threading.Event()
    erase_started_or_done = threading.Event()
    erase_tid: list[int] = []
    run_tid: list[int] = []

    orig_append_events = ProcedureExecutor._append_events
    orig_locked = ProcedureMaterialReservationStore.locked

    def hooked_append_events(
        self: ProcedureExecutor, admission: Any, records: Any, events: Any
    ) -> Any:
        event_list = list(events)
        if (
            run_tid
            and threading.get_ident() == run_tid[0]
            and any(kind == "admission_bound" for kind, _ in event_list)
        ):
            # Probe BEFORE orig_append_events acquires its inner lock: proves the
            # outer admission guard already holds reachability.lock across input
            # commit/verify + admission_bound append.
            _assert_flock_held(
                lock_path, context="workspace ReadNode paused before admission_bound"
            )
            admit_paused.set()
            assert allow_admit.wait(timeout=TIMEOUT)
        return orig_append_events(self, admission, records, event_list)

    @contextmanager
    def hooked_locked(store_self: ProcedureMaterialReservationStore) -> Any:
        if erase_tid and threading.get_ident() == erase_tid[0]:
            erase_started_or_done.set()
        with orig_locked(store_self):
            yield

    monkeypatch.setattr(ProcedureExecutor, "_append_events", hooked_append_events)
    monkeypatch.setattr(ProcedureMaterialReservationStore, "locked", hooked_locked)

    run_res: dict[str, Any] = {}
    erase_res: dict[str, Any] = {}

    def run_worker() -> None:
        run_tid.append(threading.get_ident())
        try:
            run_res["state"] = _run_native(
                world,
                "native-ws-overlap-1",
                offset_minutes=25,
                workspace_file_reader=_workspace_reader(world),
            )
        except BaseException as exc:  # noqa: BLE001
            run_res["exc"] = exc
        finally:
            admit_paused.set()

    def erase_worker() -> None:
        erase_tid.append(threading.get_ident())
        try:
            erase_res["out"] = _erase(world, dry_run=False, at=preview.coordinate.digest)
        except BaseException as exc:  # noqa: BLE001
            erase_res["exc"] = exc
        finally:
            erase_started_or_done.set()

    t_run = threading.Thread(target=run_worker, daemon=True)
    t_run.start()
    assert admit_paused.wait(timeout=TIMEOUT)
    assert "exc" not in run_res, run_res.get("exc")

    t_erase = threading.Thread(target=erase_worker, daemon=True)
    t_erase.start()
    assert erase_started_or_done.wait(timeout=TIMEOUT)

    allow_admit.set()
    t_run.join(timeout=TIMEOUT)
    t_erase.join(timeout=TIMEOUT)

    assert "exc" not in run_res, run_res.get("exc")
    assert run_res["state"].status == "succeeded", run_res["state"].terminal
    assert isinstance(erase_res.get("exc"), CaptureEraseRefusedError), erase_res
    assert erase_res["exc"].error_code == "cruxible.capture.erasure_prohibited"
    assert world.instance.body_store().verify(world.body)

    replay_inputs = service_playbill_procedure_run_replay_inputs(
        world.instance, run_id=run_res["state"].run_id, access=READ
    )
    assert replay_inputs.inputs["feed"].file is not None
    assert replay_inputs.inputs["feed"].file.bytes_digest == world.body


def test_overlap_workspace_read_node_erase_first_republishes_without_losing_body(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Order 2: workspace file read finishes outside lock, erase unlinks, admission republishes.

    Asserts:
    - reachability.lock is NOT held during WorkspaceFileReader.read;
    - erase holds reachability.lock across check+unlink;
    - admission waits until erase finishes, then holds one continuous lock epoch across
      body store and admission_bound append;
    - body stays intact on disk, replay loads its input, and a subsequent erase refuses.
    """

    world = erasure_world(tmp_path, erasure=True)
    _install_native_read_procedure(
        world,
        source_id="ws-overlap-2",
        source_spec=WorkspaceSourceSpec(path="data/osv-advisory.json"),
        contract_name="test.ws-overlap-2",
        procedure_name="native-ws-overlap-2",
        erasure=False,
    )
    lock_path = world.instance.body_store().reservation_root / "reachability.lock"
    preview = _erase(world)
    assert preview.status == "would_erase"

    read_done = threading.Event()
    release_run = threading.Event()
    erase_before_unlink = threading.Event()
    allow_erase_unlink = threading.Event()
    erase_finished = threading.Event()
    # Set at the unlink, still under the lock: the next holder may run before the erase
    # thread gets to set ``erase_finished``.
    erase_unlinked = threading.Event()
    run_blocked_or_done = threading.Event()

    erase_lock_depth = [0]
    run_lock_depth = [0]
    run_lock_epoch = [0]
    erase_tid: list[int] = []
    run_tid: list[int] = []
    store_observations: list[tuple[int, int, bool]] = []
    append_observations: list[tuple[int, int, bool]] = []

    orig_ws_read = WorkspaceFileReader.read
    orig_active = ProcedureMaterialReservationStore.active
    orig_erase = ContentAddressedBodyStore.erase
    orig_store = ContentAddressedBodyStore.store
    orig_append_events = ProcedureExecutor._append_events
    orig_locked = ProcedureMaterialReservationStore.locked

    def hooked_ws_read(reader_self: WorkspaceFileReader, *args: Any, **kwargs: Any) -> Any:
        if run_tid and threading.get_ident() == run_tid[0]:
            _assert_flock_free(lock_path, context="during WorkspaceFileReader.read")
        return orig_ws_read(reader_self, *args, **kwargs)

    def hooked_active(store_self: ProcedureMaterialReservationStore) -> Any:
        res = orig_active(store_self)
        if run_tid and threading.get_ident() == run_tid[0]:
            # Pause AFTER material_reservations.active() in ProcedureExecutor.execute
            # (past every pre-admission lock) so ONLY admission_lock serializes
            # body store + admission_bound against erase.
            read_done.set()
            assert release_run.wait(timeout=TIMEOUT)
        return res

    def hooked_cas_erase(cas_self: ContentAddressedBodyStore, digest: str) -> bool:
        if digest == world.body:
            erase_before_unlink.set()
            assert allow_erase_unlink.wait(timeout=TIMEOUT)
        erased = orig_erase(cas_self, digest)
        if digest == world.body:
            erase_unlinked.set()
        return erased

    def hooked_cas_store(cas_self: ContentAddressedBodyStore, content: bytes, **kwargs: Any) -> Any:
        if (
            run_tid
            and threading.get_ident() == run_tid[0]
            and cas_self.digest_bytes(content).tagged == world.body
        ):
            _assert_flock_held(lock_path, context="workspace ReadNode body store at admission")
            store_observations.append(
                (run_lock_depth[0], run_lock_epoch[0], erase_unlinked.is_set())
            )
        return orig_store(cas_self, content, **kwargs)

    def hooked_append_events(
        self: ProcedureExecutor, admission: Any, records: Any, events: Any
    ) -> Any:
        event_list = list(events)
        if (
            run_tid
            and threading.get_ident() == run_tid[0]
            and any(kind == "admission_bound" for kind, _ in event_list)
        ):
            _assert_flock_held(lock_path, context="workspace ReadNode admission_bound boundary")
            append_observations.append(
                (run_lock_depth[0], run_lock_epoch[0], erase_unlinked.is_set())
            )
        return orig_append_events(self, admission, records, event_list)

    @contextmanager
    def hooked_locked(store_self: ProcedureMaterialReservationStore) -> Any:
        tid = threading.get_ident()
        is_erase = bool(erase_tid) and tid == erase_tid[0]
        is_run = bool(run_tid) and tid == run_tid[0]
        if is_run and erase_lock_depth[0] > 0:
            run_blocked_or_done.set()
        with orig_locked(store_self):
            if is_erase:
                erase_lock_depth[0] += 1
            if is_run:
                if run_lock_depth[0] == 0:
                    run_lock_epoch[0] += 1
                run_lock_depth[0] += 1
            try:
                yield
            finally:
                if is_erase:
                    erase_lock_depth[0] -= 1
                if is_run:
                    run_lock_depth[0] -= 1

    monkeypatch.setattr(WorkspaceFileReader, "read", hooked_ws_read)
    monkeypatch.setattr(ProcedureMaterialReservationStore, "active", hooked_active)
    monkeypatch.setattr(ContentAddressedBodyStore, "erase", hooked_cas_erase)
    monkeypatch.setattr(ContentAddressedBodyStore, "store", hooked_cas_store)
    monkeypatch.setattr(ProcedureExecutor, "_append_events", hooked_append_events)
    monkeypatch.setattr(ProcedureMaterialReservationStore, "locked", hooked_locked)

    run_res: dict[str, Any] = {}
    erase_res: dict[str, Any] = {}

    def run_worker() -> None:
        run_tid.append(threading.get_ident())
        try:
            run_res["state"] = _run_native(
                world,
                "native-ws-overlap-2",
                offset_minutes=30,
                workspace_file_reader=_workspace_reader(world),
            )
        except BaseException as exc:  # noqa: BLE001
            run_res["exc"] = exc
        finally:
            read_done.set()
            run_blocked_or_done.set()

    def erase_worker() -> None:
        erase_tid.append(threading.get_ident())
        try:
            erase_res["out"] = _erase(world, dry_run=False, at=preview.coordinate.digest)
        except BaseException as exc:  # noqa: BLE001
            erase_res["exc"] = exc
        finally:
            erase_finished.set()

    t_run = threading.Thread(target=run_worker, daemon=True)
    t_run.start()
    assert read_done.wait(timeout=TIMEOUT)
    assert "exc" not in run_res, run_res.get("exc")

    t_erase = threading.Thread(target=erase_worker, daemon=True)
    t_erase.start()
    assert erase_before_unlink.wait(timeout=TIMEOUT)
    _assert_flock_held(lock_path, context="workspace ReadNode erase paused before unlink")

    release_run.set()
    assert run_blocked_or_done.wait(timeout=TIMEOUT)

    allow_erase_unlink.set()
    t_erase.join(timeout=TIMEOUT)
    t_run.join(timeout=TIMEOUT)

    assert "exc" not in erase_res, erase_res.get("exc")
    assert erase_res["out"].status == "erased"
    assert "exc" not in run_res, run_res.get("exc")
    state = run_res["state"]
    assert state.status == "succeeded", state.terminal

    # Prove admission held one continuous lock span across body store -> admission_bound
    # AFTER erase completed.
    assert len(store_observations) == 1
    assert len(append_observations) == 1
    store_depth, store_epoch, erase_done_at_store = store_observations[0]
    append_depth, append_epoch, erase_done_at_append = append_observations[0]
    assert erase_done_at_store is True
    assert erase_done_at_append is True
    assert store_depth >= 1
    assert append_depth >= 1
    assert store_epoch == append_epoch

    assert world.instance.body_store().verify(world.body)
    assert body_present(world.instance.body_store(), world.body) is True
    replay_inputs = service_playbill_procedure_run_replay_inputs(
        world.instance, run_id=state.run_id, access=READ
    )
    assert replay_inputs.inputs["feed"].file is not None
    assert replay_inputs.inputs["feed"].file.bytes_digest == world.body
    with pytest.raises(CaptureEraseRefusedError) as refused:
        _erase(world)
    assert refused.value.error_code == "cruxible.capture.erasure_prohibited"


def test_overlap_snapshot_read_node_admission_first_blocks_erasure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Order 1 for snapshot ReadNode: admission holds lock before admission_bound; erase refuses."""

    world = erasure_world(tmp_path, erasure=True)
    raw = world.instance.body_store().read(world.body, access=READ)
    _install_native_read_procedure(
        world,
        source_id="snap-overlap-1",
        source_spec=SnapshotSourceSpec(
            body_digest=world.body,
            byte_length=len(raw),
            label="orders.json",
        ),
        contract_name="test.snap-overlap-1",
        procedure_name="native-snap-overlap-1",
        erasure=False,
    )
    lock_path = world.instance.body_store().reservation_root / "reachability.lock"
    preview = _erase(world)
    assert preview.status == "would_erase"

    admit_paused = threading.Event()
    allow_admit = threading.Event()
    erase_started_or_done = threading.Event()
    erase_tid: list[int] = []
    run_tid: list[int] = []

    orig_append_events = ProcedureExecutor._append_events
    orig_locked = ProcedureMaterialReservationStore.locked

    def hooked_append_events(
        self: ProcedureExecutor, admission: Any, records: Any, events: Any
    ) -> Any:
        event_list = list(events)
        if (
            run_tid
            and threading.get_ident() == run_tid[0]
            and any(kind == "admission_bound" for kind, _ in event_list)
        ):
            _assert_flock_held(lock_path, context="snapshot ReadNode paused before admission_bound")
            admit_paused.set()
            assert allow_admit.wait(timeout=TIMEOUT)
        return orig_append_events(self, admission, records, event_list)

    @contextmanager
    def hooked_locked(store_self: ProcedureMaterialReservationStore) -> Any:
        if erase_tid and threading.get_ident() == erase_tid[0]:
            erase_started_or_done.set()
        with orig_locked(store_self):
            yield

    monkeypatch.setattr(ProcedureExecutor, "_append_events", hooked_append_events)
    monkeypatch.setattr(ProcedureMaterialReservationStore, "locked", hooked_locked)

    run_res: dict[str, Any] = {}
    erase_res: dict[str, Any] = {}

    def run_worker() -> None:
        run_tid.append(threading.get_ident())
        try:
            run_res["state"] = _run_native(world, "native-snap-overlap-1", offset_minutes=35)
        except BaseException as exc:  # noqa: BLE001
            run_res["exc"] = exc
        finally:
            admit_paused.set()

    def erase_worker() -> None:
        erase_tid.append(threading.get_ident())
        try:
            erase_res["out"] = _erase(world, dry_run=False, at=preview.coordinate.digest)
        except BaseException as exc:  # noqa: BLE001
            erase_res["exc"] = exc
        finally:
            erase_started_or_done.set()

    t_run = threading.Thread(target=run_worker, daemon=True)
    t_run.start()
    assert admit_paused.wait(timeout=TIMEOUT)
    assert "exc" not in run_res, run_res.get("exc")

    t_erase = threading.Thread(target=erase_worker, daemon=True)
    t_erase.start()
    assert erase_started_or_done.wait(timeout=TIMEOUT)

    allow_admit.set()
    t_run.join(timeout=TIMEOUT)
    t_erase.join(timeout=TIMEOUT)

    assert "exc" not in run_res, run_res.get("exc")
    assert run_res["state"].status == "succeeded", run_res["state"].terminal
    assert isinstance(erase_res.get("exc"), CaptureEraseRefusedError), erase_res
    assert erase_res["exc"].error_code == "cruxible.capture.erasure_prohibited"
    assert world.instance.body_store().verify(world.body)

    replay_inputs = service_playbill_procedure_run_replay_inputs(
        world.instance, run_id=run_res["state"].run_id, access=READ
    )
    assert replay_inputs.inputs["feed"].file is not None
    assert replay_inputs.inputs["feed"].file.bytes_digest == world.body


def test_overlap_snapshot_read_node_erase_first_refuses_admission_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Order 2 for snapshot ReadNode: erase unlinks snapshot body -> admission refuses unavailable.

    Snapshot bytes come only from CAS and MUST NEVER be resurrected from memory after erase.
    """

    world = erasure_world(tmp_path, erasure=True)
    raw = world.instance.body_store().read(world.body, access=READ)
    _install_native_read_procedure(
        world,
        source_id="snap-overlap-2",
        source_spec=SnapshotSourceSpec(
            body_digest=world.body,
            byte_length=len(raw),
            label="orders.json",
        ),
        contract_name="test.snap-overlap-2",
        procedure_name="native-snap-overlap-2",
        erasure=False,
    )
    lock_path = world.instance.body_store().reservation_root / "reachability.lock"
    preview = _erase(world)
    assert preview.status == "would_erase"

    run_after_activate = threading.Event()
    release_run = threading.Event()
    erase_before_unlink = threading.Event()
    allow_erase_unlink = threading.Event()
    erase_finished = threading.Event()
    # Set at the unlink, still under the lock: the next holder may run before the erase
    # thread gets to set ``erase_finished``.
    erase_unlinked = threading.Event()
    run_blocked_or_done = threading.Event()

    erase_lock_depth = [0]
    erase_tid: list[int] = []
    run_tid: list[int] = []

    orig_active = ProcedureMaterialReservationStore.active
    orig_present = ProcedureExecutor._admission_body_present
    orig_erase = ContentAddressedBodyStore.erase
    orig_locked = ProcedureMaterialReservationStore.locked
    present_saw_erase_done: list[bool] = []

    def hooked_active(store_self: ProcedureMaterialReservationStore) -> Any:
        res = orig_active(store_self)
        if run_tid and threading.get_ident() == run_tid[0]:
            # Pause AFTER material_reservations.active() in ProcedureExecutor.execute
            # (past every pre-admission lock) so ONLY admission_lock prevents
            # _admission_body_present from succeeding before erase unlinks world.body.
            run_after_activate.set()
            assert release_run.wait(timeout=TIMEOUT)
        return res

    def hooked_present(exec_self: ProcedureExecutor, digest: str) -> bool:
        if run_tid and threading.get_ident() == run_tid[0] and digest == world.body:
            present_saw_erase_done.append(erase_unlinked.is_set())
        return orig_present(exec_self, digest)

    def hooked_cas_erase(cas_self: ContentAddressedBodyStore, digest: str) -> bool:
        if digest == world.body:
            erase_before_unlink.set()
            assert allow_erase_unlink.wait(timeout=TIMEOUT)
        erased = orig_erase(cas_self, digest)
        if digest == world.body:
            erase_unlinked.set()
        return erased

    @contextmanager
    def hooked_locked(store_self: ProcedureMaterialReservationStore) -> Any:
        tid = threading.get_ident()
        is_erase = bool(erase_tid) and tid == erase_tid[0]
        is_run = bool(run_tid) and tid == run_tid[0]
        if is_run and erase_lock_depth[0] > 0:
            run_blocked_or_done.set()
        with orig_locked(store_self):
            if is_erase:
                erase_lock_depth[0] += 1
            try:
                yield
            finally:
                if is_erase:
                    erase_lock_depth[0] -= 1

    monkeypatch.setattr(ProcedureMaterialReservationStore, "active", hooked_active)
    monkeypatch.setattr(ProcedureExecutor, "_admission_body_present", hooked_present)
    monkeypatch.setattr(ContentAddressedBodyStore, "erase", hooked_cas_erase)
    monkeypatch.setattr(ProcedureMaterialReservationStore, "locked", hooked_locked)

    run_res: dict[str, Any] = {}
    erase_res: dict[str, Any] = {}

    def run_worker() -> None:
        run_tid.append(threading.get_ident())
        try:
            run_res["state"] = _run_native(world, "native-snap-overlap-2", offset_minutes=40)
        except BaseException as exc:  # noqa: BLE001
            run_res["exc"] = exc
        finally:
            run_after_activate.set()
            run_blocked_or_done.set()

    def erase_worker() -> None:
        erase_tid.append(threading.get_ident())
        try:
            erase_res["out"] = _erase(world, dry_run=False, at=preview.coordinate.digest)
        except BaseException as exc:  # noqa: BLE001
            erase_res["exc"] = exc
        finally:
            erase_finished.set()

    t_run = threading.Thread(target=run_worker, daemon=True)
    t_run.start()
    assert run_after_activate.wait(timeout=TIMEOUT)

    t_erase = threading.Thread(target=erase_worker, daemon=True)
    t_erase.start()
    assert erase_before_unlink.wait(timeout=TIMEOUT)
    _assert_flock_held(lock_path, context="snapshot ReadNode erase paused before unlink")

    release_run.set()
    assert run_blocked_or_done.wait(timeout=TIMEOUT)

    allow_erase_unlink.set()
    t_erase.join(timeout=TIMEOUT)
    t_run.join(timeout=TIMEOUT)

    assert "exc" not in erase_res, erase_res.get("exc")
    assert erase_res["out"].status == "erased"
    assert erase_finished.is_set()
    assert "exc" not in run_res, run_res.get("exc")
    state = run_res["state"]
    assert state.status == "admission_refused", state.terminal
    assert state.terminal is not None
    assert state.terminal.code == "trigger_capture_unavailable"
    assert state.run_id is None
    assert present_saw_erase_done == [True]
    assert not world.instance.body_store().verify(world.body)


def _install_mixed_native_read_procedure(
    world: ErasureWorld,
    *,
    procedure_name: str,
    snapshot_first: bool,
    erasure: bool = False,
) -> tuple[str, str]:
    """Install a Procedure with one snapshot ReadNode and one workspace ReadNode on shared bytes.

    Returns ``(snapshot_alias, workspace_alias)``. Step aliases are chosen so
    ``snapshot_first=True`` puts the snapshot input first both in node order and in
    ``input_name`` lexicographical order (``a_snap`` before ``z_ws``), while
    ``snapshot_first=False`` puts the workspace input first (``a_ws`` before ``z_snap``).
    """

    from cruxible_client.contracts.authoring.inputs import ProcedureInput
    from cruxible_client.contracts.proposal_models import AuthenticatedActor
    from cruxible_core.authoring.coordinator import AuthoringIntentCoordinator
    from cruxible_core.service.authoring.documents import service_inspect_playbill_proposal

    raw = world.instance.body_store().read(world.body, access=READ)
    snap_alias = "a_snap" if snapshot_first else "z_snap"
    ws_alias = "z_ws" if snapshot_first else "a_ws"
    snap_source_id = f"{procedure_name}-snap-src"
    ws_source_id = f"{procedure_name}-ws-src"
    snap_contract_name = f"test.{procedure_name}-snap"
    ws_contract_name = f"test.{procedure_name}-ws"

    snap_contract = file_contract(name=snap_contract_name, erasure=erasure)
    ws_contract = file_contract(name=ws_contract_name, erasure=erasure)
    snap_source = SourceRegistration(
        identity=ArtifactIdentity(kind="Source", name=snap_source_id),
        observation="static",
        spec=SnapshotSourceSpec(
            body_digest=world.body,
            byte_length=len(raw),
            label="orders.json",
        ),
    )
    ws_source = SourceRegistration(
        identity=ArtifactIdentity(kind="Source", name=ws_source_id),
        observation="live",
        spec=WorkspaceSourceSpec(path="data/osv-advisory.json"),
    )
    inspection = submit_member_candidate(
        world.instance,
        members={
            capture_contract_path(snap_contract.identity.name): render_capture_contract(
                snap_contract
            ),
            capture_contract_path(ws_contract.identity.name): render_capture_contract(ws_contract),
            source_path(snap_source_id): render_source(snap_source),
            source_path(ws_source_id): render_source(ws_source),
        },
        actor_id="owner",
        proposal_name=f"add-mixed-src-{procedure_name}",
        proposal_family="claim-type",
        timestamp="2026-09-12T12:18:00.000000Z",
    )
    accept_proposal(world.instance, world.owner, inspection)

    seq = Sequence(
        procedure_name,
        output={
            snap_alias: f"capture<{snap_contract_name}>",
            ws_alias: f"capture<{ws_contract_name}>",
        },
    )
    if snapshot_first:
        snap_step = seq.read_source(
            snap_alias,
            source_id=snap_source_id,
            source_class="snapshot",
            capture_contract=snap_contract_name,
        )
        ws_step = seq.read_source(
            ws_alias,
            source_id=ws_source_id,
            capture_contract=ws_contract_name,
        )
    else:
        ws_step = seq.read_source(
            ws_alias,
            source_id=ws_source_id,
            capture_contract=ws_contract_name,
        )
        snap_step = seq.read_source(
            snap_alias,
            source_id=snap_source_id,
            source_class="snapshot",
            capture_contract=snap_contract_name,
        )
    seq.returns(
        ReturnFields(
            fields={
                snap_alias: snap_step["capture"],
                ws_alias: ws_step["capture"],
            }
        )
    )
    coordinator = AuthoringIntentCoordinator.for_instance(world.instance)
    submitted = coordinator.submit_input(
        actor=AuthenticatedActor(actor_id="owner"),
        input=ProcedureInput(kind="procedure", spec=seq.spec()),
        canonical_timestamp="2026-09-12T12:18:05.000000Z",
    )
    assert submitted.status.proposal_id is not None, submitted.intent.last_preflight
    accept_proposal(
        world.instance,
        world.owner,
        service_inspect_playbill_proposal(world.instance, proposal_id=submitted.status.proposal_id),
    )
    return snap_alias, ws_alias


@pytest.mark.parametrize("snapshot_first", [True, False], ids=["snapshot_first", "workspace_first"])
def test_mixed_snapshot_and_workspace_read_nodes_refuse_after_erase_before_admission(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    snapshot_first: bool,
) -> None:
    """Mixed snapshot + workspace ReadNodes on identical bytes must refuse if erase finishes first.

    A freshly read workspace input with the same digest MUST NOT exempt a snapshot input from
    the live CAS presence check, and MUST NOT resurrect the erased body when admission refuses.
    """

    world = erasure_world(tmp_path, erasure=True)
    proc_name = f"mixed-erase-{'snap-first' if snapshot_first else 'ws-first'}"
    _install_mixed_native_read_procedure(
        world,
        procedure_name=proc_name,
        snapshot_first=snapshot_first,
        erasure=False,
    )
    preview = _erase(world)
    assert preview.status == "would_erase"

    run_after_active = threading.Event()
    release_run = threading.Event()
    run_tid: list[int] = []
    orig_active = ProcedureMaterialReservationStore.active

    def hooked_active(store_self: ProcedureMaterialReservationStore) -> Any:
        res = orig_active(store_self)
        if run_tid and threading.get_ident() == run_tid[0]:
            run_after_active.set()
            assert release_run.wait(timeout=TIMEOUT)
        return res

    monkeypatch.setattr(ProcedureMaterialReservationStore, "active", hooked_active)

    run_res: dict[str, Any] = {}

    def run_worker() -> None:
        run_tid.append(threading.get_ident())
        try:
            run_res["state"] = _run_native(
                world,
                proc_name,
                offset_minutes=45,
                workspace_file_reader=_workspace_reader(world),
            )
        except BaseException as exc:  # noqa: BLE001
            run_res["exc"] = exc
        finally:
            run_after_active.set()

    t_run = threading.Thread(target=run_worker, daemon=True)
    t_run.start()
    assert run_after_active.wait(timeout=TIMEOUT)
    assert "exc" not in run_res, run_res.get("exc")

    # Complete erasure while the run is paused right before admission_lock.
    erased = _erase(world, dry_run=False, at=preview.coordinate.digest)
    assert erased.status == "erased"
    assert not world.instance.body_store().verify(world.body)

    release_run.set()
    t_run.join(timeout=TIMEOUT)

    assert "exc" not in run_res, run_res.get("exc")
    state = run_res["state"]
    assert state.status == "admission_refused", state.terminal
    assert state.terminal is not None
    assert state.terminal.code == "trigger_capture_unavailable"
    assert state.run_id is None
    # Workspace bytes must NOT have been written to CAS when admission refused.
    assert not world.instance.body_store().verify(world.body)
    assert body_present(world.instance.body_store(), world.body) is False


@pytest.mark.parametrize("snapshot_first", [True, False], ids=["snapshot_first", "workspace_first"])
def test_mixed_snapshot_and_workspace_read_nodes_succeed_without_erase(
    tmp_path: Path,
    snapshot_first: bool,
) -> None:
    """Mixed snapshot + workspace ReadNodes on identical bytes succeed cleanly with no erase."""

    world = erasure_world(tmp_path, erasure=True)
    expected_bytes = world.instance.body_store().read(world.body, access=READ)
    proc_name = f"mixed-ok-{'snap-first' if snapshot_first else 'ws-first'}"
    snap_alias, ws_alias = _install_mixed_native_read_procedure(
        world,
        procedure_name=proc_name,
        snapshot_first=snapshot_first,
        erasure=False,
    )

    state = _run_native(
        world,
        proc_name,
        offset_minutes=50,
        workspace_file_reader=_workspace_reader(world),
    )
    assert state.status == "succeeded", state.terminal
    assert state.run_id is not None
    assert state.result[snap_alias] != state.result[ws_alias]
    assert world.instance.body_store().verify(world.body)

    replay_inputs = service_playbill_procedure_run_replay_inputs(
        world.instance, run_id=state.run_id, access=READ
    )
    for alias in (snap_alias, ws_alias):
        entry = replay_inputs.inputs[alias]
        assert entry.kind == "file" and entry.file is not None
        assert entry.file.capture_digest == state.result[alias]
        assert entry.file.bytes_digest == world.body
        assert base64.b64decode(entry.file.content_base64) == expected_bytes


def test_pending_admission_bodies_released_immediately_after_admission(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pending workspace bytes are cleared as soon as admission_bound publishes (and on refusal)."""

    import cruxible_core.service.procedures.source_inputs as source_inputs_mod

    world = erasure_world(tmp_path, erasure=True)
    _install_native_read_procedure(
        world,
        source_id="ws-release-test",
        source_spec=WorkspaceSourceSpec(path="data/osv-advisory.json"),
        contract_name="test.ws-release-test",
        procedure_name="native-ws-release-test",
        erasure=False,
    )

    caller_dicts: list[dict[Any, bytes]] = []
    seen_during_commit: list[int] = []
    seen_during_walk: list[tuple[int, int]] = []

    orig_bind = source_inputs_mod.bind_governed_source_captures
    orig_commit = ProcedureExecutor._commit_and_verify_admission_inputs
    orig_walk = ProcedureExecutor._walk

    def hooked_bind(*args: Any, **kwargs: Any) -> Any:
        pending = kwargs.get("pending_bodies")
        if isinstance(pending, dict):
            caller_dicts.append(pending)
        return orig_bind(*args, **kwargs)

    def hooked_commit(exec_self: ProcedureExecutor, prepared: Any) -> Any:
        seen_during_commit.append(len(exec_self.pending_admission_bodies))
        return orig_commit(exec_self, prepared)

    def hooked_walk(exec_self: ProcedureExecutor, *args: Any, **kwargs: Any) -> Any:
        seen_during_walk.append((len(exec_self.pending_admission_bodies), len(caller_dicts[-1])))
        return orig_walk(exec_self, *args, **kwargs)

    monkeypatch.setattr(source_inputs_mod, "bind_governed_source_captures", hooked_bind)
    monkeypatch.setattr(ProcedureExecutor, "_commit_and_verify_admission_inputs", hooked_commit)
    monkeypatch.setattr(ProcedureExecutor, "_walk", hooked_walk)

    state = _run_native(
        world,
        "native-ws-release-test",
        offset_minutes=55,
        workspace_file_reader=_workspace_reader(world),
    )
    assert state.status == "succeeded", state.terminal
    assert len(caller_dicts) == 1
    assert seen_during_commit == [2]
    assert seen_during_walk == [(0, 0)]
    assert len(caller_dicts[0]) == 0

    # Also verify pending bytes are cleared on refused admission (mixed snapshot + workspace).
    refused_dir = tmp_path / "refused"
    refused_dir.mkdir()
    world2 = erasure_world(refused_dir, erasure=True)
    _install_mixed_native_read_procedure(
        world2,
        procedure_name="mixed-release-refused",
        snapshot_first=True,
        erasure=False,
    )
    caller_dicts.clear()
    seen_during_commit.clear()
    preview = _erase(world2)
    run_after_active = threading.Event()
    release_run = threading.Event()
    run_tid: list[int] = []
    orig_active = ProcedureMaterialReservationStore.active

    def hooked_active(store_self: ProcedureMaterialReservationStore) -> Any:
        res = orig_active(store_self)
        if run_tid and threading.get_ident() == run_tid[0]:
            run_after_active.set()
            assert release_run.wait(timeout=TIMEOUT)
        return res

    monkeypatch.setattr(ProcedureMaterialReservationStore, "active", hooked_active)

    run_res: dict[str, Any] = {}

    def run_worker() -> None:
        run_tid.append(threading.get_ident())
        try:
            run_res["state"] = _run_native(
                world2,
                "mixed-release-refused",
                offset_minutes=60,
                workspace_file_reader=_workspace_reader(world2),
            )
        except BaseException as exc:  # noqa: BLE001
            run_res["exc"] = exc
        finally:
            run_after_active.set()

    t_run = threading.Thread(target=run_worker, daemon=True)
    t_run.start()
    assert run_after_active.wait(timeout=TIMEOUT)
    erased = _erase(world2, dry_run=False, at=preview.coordinate.digest)
    assert erased.status == "erased"
    release_run.set()
    t_run.join(timeout=TIMEOUT)

    assert "exc" not in run_res, run_res.get("exc")
    assert run_res["state"].status == "admission_refused"
    assert len(caller_dicts) == 1
    assert seen_during_commit == [3]
    assert len(caller_dicts[0]) == 0
