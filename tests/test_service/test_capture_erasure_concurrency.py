"""Deterministic concurrency tests serializing Capture erasure with run publication."""

from __future__ import annotations

import base64
import fcntl
import hashlib
import os
import subprocess
import sys
import threading
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from cruxible_client.contracts.artifacts import ArtifactIdentity, ArtifactPin
from cruxible_client.contracts.capture_erasure import CaptureEraseRefusedError
from cruxible_client.contracts.captures import (
    CaptureContract,
    capture_contract_digest,
    capture_contract_path,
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
from cruxible_client.contracts.sources import (
    RemoteSourceSpec,
    SnapshotSourceSpec,
    SourceCaptureAdmissionRequest,
    SourceRegistration,
    source_path,
)
from cruxible_core.errors import RequestRefusedError
from cruxible_core.exhaust.writer import ProcedureExhaustWriter
from cruxible_core.procedures.execution import ProcedureExecutor
from cruxible_core.service.procedures.procedure_runs import (
    ProcedureRunRequest,
    service_run_playbill_procedure,
)
from cruxible_core.service.procedures.source_inputs import service_admit_source_capture
from cruxible_core.storage.cas import ContentAddressedBodyStore
from cruxible_core.storage.material_reservations import ProcedureMaterialReservationStore
from cruxible_core.storage.read_positions import body_present
from tests.core_support._candidate_support import submit_member_candidate
from tests.core_support._knowledge_loop_support import accept_proposal
from tests.core_support._light_capture_support import file_contract
from tests.support.capabilities import head_tree, pinned_slot, workspace_file_capability
from tests.support.capture_erasure_world import READ, ErasureWorld, erasure_world
from tests.support.procedures import (
    contract_pin,
    named,
    procedure_definition,
    procedure_hard_caps,
    revalidated,
)
from tests.test_service.test_capture_erasure import _erase, _records

TIMEOUT = 10.0


def _install_second_procedure(
    world: ErasureWorld,
    *,
    contract_name: str,
    procedure_name: str,
    erasure: bool,
) -> CaptureContract:
    """Install a second workspace.file Procedure reading the exact same file."""

    from tests.test_procedures.test_procedure_source_runs import (
        SOURCE_ALIAS,
        _contracts,
        _source_request,
    )

    contract = file_contract(name=contract_name, erasure=erasure)
    contract_digest = capture_contract_digest(contract).tagged
    input_contract, output_contract = _contracts()
    capture_pin = ArtifactPin(
        role="capture-contract",
        target=contract.identity,
        artifact_digest=contract_digest,
    )
    definition = procedure_definition(
        name=procedure_name,
        description="Read the same file under a second CaptureContract.",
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
            capture_contract_path(contract.identity.name): render_capture_contract(contract),
            procedure_path(procedure_name): render_procedure(proc),
        },
        actor_id="owner",
        proposal_name=f"add-{procedure_name}",
        proposal_family="procedure",
        timestamp="2026-09-12T12:15:00.000000Z",
    )
    accept_proposal(world.instance, world.owner, inspection)
    return contract


def _run_installed_procedure(
    world: ErasureWorld,
    procedure_name: str,
    *,
    offset_minutes: int,
    invoker: Any = None,
) -> Any:
    from tests.test_procedures.test_procedure_source_runs import (
        NOW,
        SOURCE_CAPTURE,
        _actor,
        _Operator,
        _policy,
        _reader,
        _WorkspaceInvoker,
    )

    at = NOW + timedelta(minutes=offset_minutes)
    return service_run_playbill_procedure(
        world.instance,
        name=procedure_name,
        request=ProcedureRunRequest(
            input={},
            evaluation_time=at,
            acquisition={SOURCE_CAPTURE: _policy()},
        ),
        actor_context=_actor(world.instance).model_copy(update={"timestamp": at}),
        provider_runtime_operator=_Operator(invoker or _WorkspaceInvoker()),  # type: ignore[arg-type]
        workspace_file_reader=_reader(world.instance, world.root),
    )


def _install_remote_source_and_contract(
    world: ErasureWorld,
    *,
    source_id: str,
    contract_name: str,
    erasure: bool,
) -> CaptureContract:
    from cruxible_client.contracts.sources import render_source

    contract = file_contract(name=contract_name, erasure=erasure)
    source = SourceRegistration(
        identity=ArtifactIdentity(kind="Source", name=source_id),
        observation="live",
        spec=RemoteSourceSpec(uri="https://example.test/advisory.json"),
    )
    inspection = submit_member_candidate(
        world.instance,
        members={
            capture_contract_path(contract.identity.name): render_capture_contract(contract),
            source_path(source_id): render_source(source),
        },
        actor_id="owner",
        proposal_name=f"add-source-{source_id}",
        proposal_family="claim-type",
        timestamp="2026-09-12T12:20:00.000000Z",
    )
    accept_proposal(world.instance, world.owner, inspection)
    return contract


def _paused_workspace_invoker(
    in_provider: threading.Event, release_provider: threading.Event
) -> Any:
    """A workspace invoker that pauses mid-call (outside any publication lock)."""

    from tests.test_procedures.test_procedure_source_runs import _WorkspaceInvoker

    class _PausedInvoker(_WorkspaceInvoker):
        def invoke_provider(self, *args: Any, **kwargs: Any) -> Any:
            in_provider.set()
            assert release_provider.wait(timeout=TIMEOUT), "timed out waiting in provider call"
            return super().invoke_provider(*args, **kwargs)

    return _PausedInvoker()


def test_overlap_run_first_blocks_prohibited_shared_body_erasure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Order 1 (deduplicated same bytes): run stores body and pauses before produced_capture.

    Erase starts while the run is mid-publication. Under serialization, erase waits
    for publication to complete, then sees the prohibiting Capture and refuses,
    leaving the shared body intact.
    """

    world = erasure_world(tmp_path, erasure=True)
    _install_second_procedure(
        world,
        contract_name="test.permanent-race",
        procedure_name="osv-permanent-race",
        erasure=False,
    )
    preview = _erase(world)
    assert preview.status == "would_erase"

    run_before_produced = threading.Event()
    allow_run_finish = threading.Event()
    erase_blocked_or_done = threading.Event()
    erase_thread_id: list[int] = []

    orig_append_events = ProcedureExecutor._append_events
    orig_locked = ProcedureMaterialReservationStore.locked

    def hooked_append_events(
        self: ProcedureExecutor,
        admission: Any,
        records: Any,
        events: Any,
    ) -> Any:
        event_list = list(events)
        if any(kind == "produced_capture" for kind, _payload in event_list):
            run_before_produced.set()
            assert allow_run_finish.wait(timeout=TIMEOUT), "timed out waiting to finish run"
        return orig_append_events(self, admission, records, event_list)

    @contextmanager
    def hooked_locked(store_self: ProcedureMaterialReservationStore) -> Any:
        if erase_thread_id and threading.get_ident() == erase_thread_id[0]:
            erase_blocked_or_done.set()
        with orig_locked(store_self):
            yield

    monkeypatch.setattr(ProcedureExecutor, "_append_events", hooked_append_events)
    monkeypatch.setattr(ProcedureMaterialReservationStore, "locked", hooked_locked)

    run_result: dict[str, Any] = {}
    erase_result: dict[str, Any] = {}

    def run_worker() -> None:
        try:
            run_result["state"] = _run_installed_procedure(
                world, "osv-permanent-race", offset_minutes=10
            )
        except BaseException as exc:  # noqa: BLE001
            run_result["exc"] = exc

    def erase_worker() -> None:
        erase_thread_id.append(threading.get_ident())
        try:
            erase_result["out"] = _erase(world, dry_run=False, at=preview.coordinate.digest)
        except BaseException as exc:  # noqa: BLE001
            erase_result["exc"] = exc
        finally:
            erase_blocked_or_done.set()

    t_run = threading.Thread(target=run_worker, daemon=True)
    t_run.start()
    assert run_before_produced.wait(timeout=TIMEOUT), "run did not reach produced_capture hook"

    t_erase = threading.Thread(target=erase_worker, daemon=True)
    t_erase.start()
    assert erase_blocked_or_done.wait(timeout=TIMEOUT), "erase neither blocked on lock nor finished"

    allow_run_finish.set()
    t_run.join(timeout=TIMEOUT)
    t_erase.join(timeout=TIMEOUT)
    assert not t_run.is_alive(), "run thread hung"
    assert not t_erase.is_alive(), "erase thread hung"

    assert "exc" not in run_result, run_result.get("exc")
    state = run_result["state"]
    assert state.status == "succeeded", state.terminal
    cap_digest = state.source_observations[0].capture_digest
    assert cap_digest is not None
    env = parse_capture_envelope(world.instance.body_store().read(cap_digest, access=READ))
    assert env.commitment.digest == world.body

    # Run won publication first: erase MUST refuse and body MUST still exist.
    exc = erase_result.get("exc")
    assert isinstance(exc, CaptureEraseRefusedError), f"expected refusal, got {erase_result}"
    assert exc.error_code == "cruxible.capture.erasure_prohibited"
    assert world.instance.body_store().verify(world.body)
    assert body_present(world.instance.body_store(), world.body) is True
    assert not _records(world)


def _assert_flock_held(lock_path: Path, *, context: str) -> None:
    """Probe the OS flock on ``lock_path``; fails if no holder currently owns it."""

    fd = os.open(lock_path, os.O_RDWR)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        fcntl.flock(fd, fcntl.LOCK_UN)
        pytest.fail(f"expected reachability.lock flock to be held ({context}), but it was free")
    finally:
        os.close(fd)


def test_overlap_erase_first_run_republishes_bytes_without_losing_body(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Order 2 (deduplicated same bytes): run is in-flight while erase pauses before unlink.

    Under serialization, erase holds reachability.lock across check+unlink, the run
    waits until erase completes, and then the run holds one continuous lock span across
    CAS body store through produced_capture append with the body intact on disk.
    """

    world = erasure_world(tmp_path, erasure=True)
    _install_second_procedure(
        world,
        contract_name="test.permanent-race2",
        procedure_name="osv-permanent-race2",
        erasure=False,
    )
    lock_path = world.instance.body_store().reservation_root / "reachability.lock"
    preview = _erase(world)
    assert preview.status == "would_erase"

    run_in_provider = threading.Event()
    release_provider = threading.Event()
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
    erase_thread_id: list[int] = []
    run_thread_id: list[int] = []

    store_observations: list[tuple[int, int, bool]] = []
    append_observations: list[tuple[int, int, bool]] = []

    orig_erase = ContentAddressedBodyStore.erase
    orig_store = ContentAddressedBodyStore.store
    orig_append_events = ProcedureExecutor._append_events
    orig_locked = ProcedureMaterialReservationStore.locked

    def hooked_cas_erase(cas_self: ContentAddressedBodyStore, digest: str) -> bool:
        if digest == world.body:
            erase_before_unlink.set()
            assert allow_erase_unlink.wait(timeout=TIMEOUT), "timed out waiting to unlink"
        erased = orig_erase(cas_self, digest)
        if digest == world.body:
            erase_unlinked.set()
        return erased

    def hooked_cas_store(cas_self: ContentAddressedBodyStore, content: bytes, **kwargs: Any) -> Any:
        if (
            run_thread_id
            and threading.get_ident() == run_thread_id[0]
            and cas_self.digest_bytes(content).tagged == world.body
        ):
            _assert_flock_held(lock_path, context="CallNode body store")
            store_observations.append(
                (run_lock_depth[0], run_lock_epoch[0], erase_unlinked.is_set())
            )
        return orig_store(cas_self, content, **kwargs)

    def hooked_append_events(
        self: ProcedureExecutor, admission: Any, records: Any, events: Any
    ) -> Any:
        event_list = list(events)
        if (
            run_thread_id
            and threading.get_ident() == run_thread_id[0]
            and any(kind == "produced_capture" for kind, _ in event_list)
        ):
            # Probe BEFORE orig_append_events takes its own inner lock: proves the
            # CallNode guard kept reachability.lock held continuously since body store.
            _assert_flock_held(lock_path, context="CallNode produced_capture boundary")
            append_observations.append(
                (run_lock_depth[0], run_lock_epoch[0], erase_unlinked.is_set())
            )
        return orig_append_events(self, admission, records, event_list)

    @contextmanager
    def hooked_locked(store_self: ProcedureMaterialReservationStore) -> Any:
        tid = threading.get_ident()
        is_erase = bool(erase_thread_id) and tid == erase_thread_id[0]
        is_run = bool(run_thread_id) and tid == run_thread_id[0]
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

    monkeypatch.setattr(ContentAddressedBodyStore, "erase", hooked_cas_erase)
    monkeypatch.setattr(ContentAddressedBodyStore, "store", hooked_cas_store)
    monkeypatch.setattr(ProcedureExecutor, "_append_events", hooked_append_events)
    monkeypatch.setattr(ProcedureMaterialReservationStore, "locked", hooked_locked)

    erase_result: dict[str, Any] = {}
    run_result: dict[str, Any] = {}

    def erase_worker() -> None:
        erase_thread_id.append(threading.get_ident())
        try:
            erase_result["out"] = _erase(world, dry_run=False, at=preview.coordinate.digest)
        except BaseException as exc:  # noqa: BLE001
            erase_result["exc"] = exc
        finally:
            erase_finished.set()

    def run_worker() -> None:
        run_thread_id.append(threading.get_ident())
        try:
            run_result["state"] = _run_installed_procedure(
                world,
                "osv-permanent-race2",
                offset_minutes=15,
                invoker=_paused_workspace_invoker(run_in_provider, release_provider),
            )
        except BaseException as exc:  # noqa: BLE001
            run_result["exc"] = exc
        finally:
            run_blocked_or_done.set()

    # 1. Start run and pause inside its provider call (past admission, before publication).
    t_run = threading.Thread(target=run_worker, daemon=True)
    t_run.start()
    assert run_in_provider.wait(timeout=TIMEOUT), "run did not reach provider call"

    # 2. Start erase while run is in provider call; erase holds flock before unlink.
    t_erase = threading.Thread(target=erase_worker, daemon=True)
    t_erase.start()
    assert erase_before_unlink.wait(timeout=TIMEOUT), "erase did not reach unlink hook"
    _assert_flock_held(lock_path, context="erase paused before unlink")

    # 3. Release run from provider call into Capture publication.
    release_provider.set()
    assert run_blocked_or_done.wait(timeout=TIMEOUT), "run neither blocked on lock nor finished"

    allow_erase_unlink.set()
    t_erase.join(timeout=TIMEOUT)
    t_run.join(timeout=TIMEOUT)
    assert not t_erase.is_alive(), "erase thread hung"
    assert not t_run.is_alive(), "run thread hung"

    assert "exc" not in erase_result, erase_result.get("exc")
    assert erase_result["out"].status == "erased"
    assert "exc" not in run_result, run_result.get("exc")
    state = run_result["state"]
    assert state.status == "succeeded", state.terminal
    cap_digest = state.source_observations[0].capture_digest
    assert cap_digest is not None

    # Prove CallNode held one continuous lock span across body store -> produced_capture
    # AFTER erase finished (fails if either the erase guard or the CallNode guard is removed).
    assert len(store_observations) == 1
    assert len(append_observations) == 1
    store_depth, store_epoch, erase_done_at_store = store_observations[0]
    append_depth, append_epoch, erase_done_at_append = append_observations[0]
    assert erase_done_at_store is True
    assert erase_done_at_append is True
    assert store_depth >= 2, f"expected outer CallNode + inner reservation lock, got {store_depth}"
    assert append_depth >= 1, f"expected outer CallNode lock at append boundary, got {append_depth}"
    assert store_epoch == append_epoch, (
        f"lock was released between body store (epoch {store_epoch}) "
        f"and produced_capture (epoch {append_epoch})"
    )

    assert world.instance.body_store().verify(world.body)
    assert body_present(world.instance.body_store(), world.body) is True
    assert len(_records(world)) == 1
    with pytest.raises(CaptureEraseRefusedError) as refused:
        _erase(world)
    assert refused.value.error_code == "cruxible.capture.erasure_prohibited"


def test_overlap_erase_first_same_contract_does_not_reuse_erased_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Erase finishes first while a same-contract run tries to re-fetch identical bytes.

    The run must wait for erase, hold one continuous lock span across body store,
    held_capture reuse lookup, and produced_capture append, mint a fresh Capture
    instead of reusing the erased one, and leave its body present on disk.
    """

    from cruxible_core.service.procedures.capture_observations import InstanceCaptureObservations
    from tests.test_procedures.test_procedure_source_runs import NOW, _run

    world = erasure_world(tmp_path, erasure=True)
    lock_path = world.instance.body_store().reservation_root / "reachability.lock"
    preview = _erase(world)
    assert preview.status == "would_erase"

    run_in_provider = threading.Event()
    release_provider = threading.Event()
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
    erase_thread_id: list[int] = []
    run_thread_id: list[int] = []

    store_observations: list[tuple[int, int, bool]] = []
    held_observations: list[tuple[int, int, bool]] = []
    append_observations: list[tuple[int, int, bool]] = []

    orig_erase = ContentAddressedBodyStore.erase
    orig_store = ContentAddressedBodyStore.store
    orig_held = InstanceCaptureObservations.held_capture
    orig_append_events = ProcedureExecutor._append_events
    orig_locked = ProcedureMaterialReservationStore.locked

    def hooked_cas_erase(cas_self: ContentAddressedBodyStore, digest: str) -> bool:
        if digest == world.body:
            erase_before_unlink.set()
            assert allow_erase_unlink.wait(timeout=TIMEOUT), "timed out waiting to unlink"
        erased = orig_erase(cas_self, digest)
        if digest == world.body:
            erase_unlinked.set()
        return erased

    def hooked_cas_store(cas_self: ContentAddressedBodyStore, content: bytes, **kwargs: Any) -> Any:
        if (
            run_thread_id
            and threading.get_ident() == run_thread_id[0]
            and cas_self.digest_bytes(content).tagged == world.body
        ):
            _assert_flock_held(lock_path, context="same-contract body store")
            store_observations.append(
                (run_lock_depth[0], run_lock_epoch[0], erase_unlinked.is_set())
            )
        return orig_store(cas_self, content, **kwargs)

    def hooked_held_capture(
        obs_self: InstanceCaptureObservations, content_key: str, *, commitment_digest: str
    ) -> Any:
        if run_thread_id and threading.get_ident() == run_thread_id[0]:
            _assert_flock_held(lock_path, context="same-contract held_capture lookup")
            held_observations.append(
                (run_lock_depth[0], run_lock_epoch[0], erase_unlinked.is_set())
            )
        return orig_held(obs_self, content_key, commitment_digest=commitment_digest)

    def hooked_append_events(
        self: ProcedureExecutor, admission: Any, records: Any, events: Any
    ) -> Any:
        event_list = list(events)
        if (
            run_thread_id
            and threading.get_ident() == run_thread_id[0]
            and any(kind == "produced_capture" for kind, _ in event_list)
        ):
            _assert_flock_held(lock_path, context="same-contract produced_capture boundary")
            append_observations.append(
                (run_lock_depth[0], run_lock_epoch[0], erase_unlinked.is_set())
            )
        return orig_append_events(self, admission, records, event_list)

    @contextmanager
    def hooked_locked(store_self: ProcedureMaterialReservationStore) -> Any:
        tid = threading.get_ident()
        is_erase = bool(erase_thread_id) and tid == erase_thread_id[0]
        is_run = bool(run_thread_id) and tid == run_thread_id[0]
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

    monkeypatch.setattr(ContentAddressedBodyStore, "erase", hooked_cas_erase)
    monkeypatch.setattr(ContentAddressedBodyStore, "store", hooked_cas_store)
    monkeypatch.setattr(InstanceCaptureObservations, "held_capture", hooked_held_capture)
    monkeypatch.setattr(ProcedureExecutor, "_append_events", hooked_append_events)
    monkeypatch.setattr(ProcedureMaterialReservationStore, "locked", hooked_locked)

    erase_result: dict[str, Any] = {}
    run_result: dict[str, Any] = {}

    def erase_worker() -> None:
        erase_thread_id.append(threading.get_ident())
        try:
            erase_result["out"] = _erase(world, dry_run=False, at=preview.coordinate.digest)
        except BaseException as exc:  # noqa: BLE001
            erase_result["exc"] = exc
        finally:
            erase_finished.set()

    def run_worker() -> None:
        run_thread_id.append(threading.get_ident())
        at = NOW + timedelta(minutes=12)
        try:
            state, _inv = _run(
                world.instance,
                world.root,
                invoker=_paused_workspace_invoker(run_in_provider, release_provider),
                evaluation_time=at,
            )
            run_result["state"] = state
        except BaseException as exc:  # noqa: BLE001
            run_result["exc"] = exc
        finally:
            run_blocked_or_done.set()

    t_run = threading.Thread(target=run_worker, daemon=True)
    t_run.start()
    assert run_in_provider.wait(timeout=TIMEOUT)

    t_erase = threading.Thread(target=erase_worker, daemon=True)
    t_erase.start()
    assert erase_before_unlink.wait(timeout=TIMEOUT)
    _assert_flock_held(lock_path, context="same-contract erase paused before unlink")

    release_provider.set()
    assert run_blocked_or_done.wait(timeout=TIMEOUT)

    allow_erase_unlink.set()
    t_erase.join(timeout=TIMEOUT)
    t_run.join(timeout=TIMEOUT)
    assert not t_erase.is_alive()
    assert not t_run.is_alive()

    assert "exc" not in erase_result, erase_result.get("exc")
    assert erase_result["out"].status == "erased"
    assert "exc" not in run_result, run_result.get("exc")
    state = run_result["state"]
    assert state.status == "succeeded", state.terminal
    new_cap = state.source_observations[0].capture_digest
    assert new_cap is not None
    assert new_cap != world.capture, "run must not reuse an erased Capture"

    assert len(store_observations) == 1
    assert len(held_observations) == 1
    assert len(append_observations) == 1
    store_depth, store_epoch, erase_done_at_store = store_observations[0]
    held_depth, held_epoch, erase_done_at_held = held_observations[0]
    append_depth, append_epoch, erase_done_at_append = append_observations[0]
    assert erase_done_at_store is True
    assert erase_done_at_held is True
    assert erase_done_at_append is True
    assert store_depth >= 2
    assert held_depth >= 1
    assert append_depth >= 1
    assert store_epoch == held_epoch == append_epoch

    assert world.instance.body_store().verify(world.body)
    assert body_present(world.instance.body_store(), world.body) is True


def test_overlap_source_capture_admission_admit_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Order 1: service_admit_source_capture stores body and pauses before produced_capture.

    Erase waits for source admission to complete, then sees the prohibiting Capture
    and refuses with ``cruxible.capture.erasure_prohibited``.
    """

    from tests.test_procedures.test_procedure_source_runs import NOW, _actor

    world = erasure_world(tmp_path, erasure=True)
    contract = _install_remote_source_and_contract(
        world,
        source_id="remote-perm-1",
        contract_name="test.remote-perm-1",
        erasure=False,
    )
    body_bytes = world.instance.body_store().read(world.body, access=READ)
    lock_path = world.instance.body_store().reservation_root / "reachability.lock"
    preview = _erase(world)
    assert preview.status == "would_erase"

    admit_paused = threading.Event()
    allow_admit = threading.Event()
    erase_blocked_or_done = threading.Event()
    erase_tid: list[int] = []

    orig_writer_append = ProcedureExhaustWriter.append
    orig_locked = ProcedureMaterialReservationStore.locked

    def hooked_writer_append(writer_self: ProcedureExhaustWriter, **kwargs: Any) -> Any:
        if kwargs.get("event_kind") == "produced_capture":
            _assert_flock_held(lock_path, context="admit_first paused before produced_capture")
            admit_paused.set()
            assert allow_admit.wait(timeout=TIMEOUT)
        return orig_writer_append(writer_self, **kwargs)

    @contextmanager
    def hooked_locked(store_self: ProcedureMaterialReservationStore) -> Any:
        if erase_tid and threading.get_ident() == erase_tid[0]:
            erase_blocked_or_done.set()
        with orig_locked(store_self):
            yield

    monkeypatch.setattr(ProcedureExhaustWriter, "append", hooked_writer_append)
    monkeypatch.setattr(ProcedureMaterialReservationStore, "locked", hooked_locked)

    admit_res: dict[str, Any] = {}
    erase_res: dict[str, Any] = {}

    def admit_worker() -> None:
        at = NOW + timedelta(minutes=25)
        try:
            admit_res["out"] = service_admit_source_capture(
                world.instance,
                "remote-perm-1",
                SourceCaptureAdmissionRequest(
                    capture_contract=contract.identity.name,
                    content_base64=base64.b64encode(body_bytes).decode("ascii"),
                    observed_at=at,
                ),
                actor_context=_actor(world.instance).model_copy(update={"timestamp": at}),
                evaluation_time=at,
            )
        except BaseException as exc:  # noqa: BLE001
            admit_res["exc"] = exc

    def erase_worker() -> None:
        erase_tid.append(threading.get_ident())
        try:
            erase_res["out"] = _erase(world, dry_run=False, at=preview.coordinate.digest)
        except BaseException as exc:  # noqa: BLE001
            erase_res["exc"] = exc
        finally:
            erase_blocked_or_done.set()

    t_admit = threading.Thread(target=admit_worker, daemon=True)
    t_admit.start()
    assert admit_paused.wait(timeout=TIMEOUT)

    t_erase = threading.Thread(target=erase_worker, daemon=True)
    t_erase.start()
    assert erase_blocked_or_done.wait(timeout=TIMEOUT)

    allow_admit.set()
    t_admit.join(timeout=TIMEOUT)
    t_erase.join(timeout=TIMEOUT)
    assert "exc" not in admit_res, admit_res.get("exc")
    assert isinstance(erase_res.get("exc"), CaptureEraseRefusedError), erase_res
    assert erase_res["exc"].error_code == "cruxible.capture.erasure_prohibited"
    assert world.instance.body_store().verify(world.body)


def test_overlap_source_capture_admission_erase_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Order 2: erase pauses before unlink while remote source admission is past writer setup.

    Admit is paused after ``_journal_for_write`` and ``_activate_writer`` so only the
    source-admission publication guard can serialize ``bodies.store`` + ``produced_capture``
    against erase. Removing the source-admission guard lets ``bodies.store`` deduplicate
    against the doomed body before unlink and loses the body under the admitted Capture.
    """

    from cruxible_core.service.procedures import procedure_runs as pr_mod
    from tests.test_procedures.test_procedure_source_runs import NOW, _actor

    world = erasure_world(tmp_path, erasure=True)
    contract = _install_remote_source_and_contract(
        world,
        source_id="remote-perm-2",
        contract_name="test.remote-perm-2",
        erasure=False,
    )
    body_bytes = world.instance.body_store().read(world.body, access=READ)
    lock_path = world.instance.body_store().reservation_root / "reachability.lock"
    preview = _erase(world)
    assert preview.status == "would_erase"

    admit_after_activate = threading.Event()
    release_admit = threading.Event()
    erase_before_unlink = threading.Event()
    allow_erase_unlink = threading.Event()
    erase_finished = threading.Event()
    # Set at the unlink, still under the lock: the next holder may run before the erase
    # thread gets to set ``erase_finished``.
    erase_unlinked = threading.Event()
    admit_blocked_or_done = threading.Event()
    erase_lock_depth = [0]
    admit_lock_depth = [0]
    admit_lock_epoch = [0]
    erase_tid: list[int] = []
    admit_tid: list[int] = []

    store_observations: list[tuple[int, int, bool]] = []
    append_observations: list[tuple[int, int, bool]] = []

    orig_activate = pr_mod._activate_writer
    orig_erase = ContentAddressedBodyStore.erase
    orig_store = ContentAddressedBodyStore.store
    orig_writer_append = ProcedureExhaustWriter.append
    orig_locked = ProcedureMaterialReservationStore.locked

    def hooked_activate(journal: Any, stream: Any, partition_id: str) -> None:
        orig_activate(journal, stream, partition_id)
        if admit_tid and threading.get_ident() == admit_tid[0]:
            admit_after_activate.set()
            assert release_admit.wait(timeout=TIMEOUT)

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
            admit_tid
            and threading.get_ident() == admit_tid[0]
            and cas_self.digest_bytes(content).tagged == world.body
        ):
            _assert_flock_held(lock_path, context="remote source admission body store")
            store_observations.append(
                (admit_lock_depth[0], admit_lock_epoch[0], erase_unlinked.is_set())
            )
        return orig_store(cas_self, content, **kwargs)

    def hooked_writer_append(writer_self: ProcedureExhaustWriter, **kwargs: Any) -> Any:
        if (
            admit_tid
            and threading.get_ident() == admit_tid[0]
            and kwargs.get("event_kind") == "produced_capture"
        ):
            _assert_flock_held(lock_path, context="remote source admission append boundary")
            append_observations.append(
                (admit_lock_depth[0], admit_lock_epoch[0], erase_unlinked.is_set())
            )
        return orig_writer_append(writer_self, **kwargs)

    @contextmanager
    def hooked_locked(store_self: ProcedureMaterialReservationStore) -> Any:
        tid = threading.get_ident()
        is_erase = bool(erase_tid) and tid == erase_tid[0]
        is_admit = bool(admit_tid) and tid == admit_tid[0]
        if is_admit and erase_lock_depth[0] > 0:
            admit_blocked_or_done.set()
        with orig_locked(store_self):
            if is_erase:
                erase_lock_depth[0] += 1
            if is_admit:
                if admit_lock_depth[0] == 0:
                    admit_lock_epoch[0] += 1
                admit_lock_depth[0] += 1
            try:
                yield
            finally:
                if is_erase:
                    erase_lock_depth[0] -= 1
                if is_admit:
                    admit_lock_depth[0] -= 1

    monkeypatch.setattr(pr_mod, "_activate_writer", hooked_activate)
    monkeypatch.setattr(ContentAddressedBodyStore, "erase", hooked_cas_erase)
    monkeypatch.setattr(ContentAddressedBodyStore, "store", hooked_cas_store)
    monkeypatch.setattr(ProcedureExhaustWriter, "append", hooked_writer_append)
    monkeypatch.setattr(ProcedureMaterialReservationStore, "locked", hooked_locked)

    erase_res: dict[str, Any] = {}
    admit_res: dict[str, Any] = {}

    def erase_worker() -> None:
        erase_tid.append(threading.get_ident())
        try:
            erase_res["out"] = _erase(world, dry_run=False, at=preview.coordinate.digest)
        except BaseException as exc:  # noqa: BLE001
            erase_res["exc"] = exc
        finally:
            erase_finished.set()

    def admit_worker() -> None:
        admit_tid.append(threading.get_ident())
        at = NOW + timedelta(minutes=30)
        try:
            admit_res["out"] = service_admit_source_capture(
                world.instance,
                "remote-perm-2",
                SourceCaptureAdmissionRequest(
                    capture_contract=contract.identity.name,
                    content_base64=base64.b64encode(body_bytes).decode("ascii"),
                    observed_at=at,
                ),
                actor_context=_actor(world.instance).model_copy(update={"timestamp": at}),
                evaluation_time=at,
            )
        except BaseException as exc:  # noqa: BLE001
            admit_res["exc"] = exc
        finally:
            admit_blocked_or_done.set()

    # 1. Start admit and pause AFTER _journal_for_write and _activate_writer.
    t_admit = threading.Thread(target=admit_worker, daemon=True)
    t_admit.start()
    assert admit_after_activate.wait(timeout=TIMEOUT)

    # 2. Start erase; it passes checks, holds flock, and pauses before unlink.
    t_erase = threading.Thread(target=erase_worker, daemon=True)
    t_erase.start()
    assert erase_before_unlink.wait(timeout=TIMEOUT)
    _assert_flock_held(lock_path, context="remote admit erase paused before unlink")

    # 3. Release admit into the publication critical section.
    release_admit.set()
    assert admit_blocked_or_done.wait(timeout=TIMEOUT)

    allow_erase_unlink.set()
    t_erase.join(timeout=TIMEOUT)
    t_admit.join(timeout=TIMEOUT)
    assert "exc" not in erase_res, erase_res.get("exc")
    assert erase_res["out"].status == "erased"
    assert "exc" not in admit_res, admit_res.get("exc")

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
    assert not isinstance(admit_res.get("exc"), RequestRefusedError)


def test_overlap_snapshot_source_admission_erase_first_refuses_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Erase finishes first while snapshot source admission is past writer setup.

    Admit is paused AFTER ``_journal_for_write`` and ``_activate_writer`` so only the
    source-admission publication guard prevents ``bodies.read`` from succeeding before
    erase unlinks the body.
    """

    from cruxible_client.contracts.sources import render_source
    from cruxible_core.service.procedures import procedure_runs as pr_mod
    from tests.test_procedures.test_procedure_source_runs import NOW, _actor

    world = erasure_world(tmp_path, erasure=True)
    raw = world.instance.body_store().read(world.body, access=READ)
    contract = file_contract(name="test.snap-perm", erasure=False)
    snap_source = SourceRegistration(
        identity=ArtifactIdentity(kind="Source", name="snap-perm"),
        observation="static",
        spec=SnapshotSourceSpec(
            body_digest=world.body,
            byte_length=len(raw),
            label="advisory.json",
        ),
    )
    inspection = submit_member_candidate(
        world.instance,
        members={
            capture_contract_path(contract.identity.name): render_capture_contract(contract),
            source_path("snap-perm"): render_source(snap_source),
        },
        actor_id="owner",
        proposal_name="add-snap-perm",
        proposal_family="claim-type",
        timestamp="2026-09-12T12:25:00.000000Z",
    )
    accept_proposal(world.instance, world.owner, inspection)

    lock_path = world.instance.body_store().reservation_root / "reachability.lock"
    preview = _erase(world)
    assert preview.status == "would_erase"

    admit_after_activate = threading.Event()
    release_admit = threading.Event()
    erase_before_unlink = threading.Event()
    allow_erase_unlink = threading.Event()
    erase_finished = threading.Event()
    admit_blocked_or_done = threading.Event()
    erase_lock_depth = [0]
    erase_tid: list[int] = []
    admit_tid: list[int] = []

    orig_activate = pr_mod._activate_writer
    orig_erase = ContentAddressedBodyStore.erase
    orig_locked = ProcedureMaterialReservationStore.locked

    def hooked_activate(journal: Any, stream: Any, partition_id: str) -> None:
        orig_activate(journal, stream, partition_id)
        if admit_tid and threading.get_ident() == admit_tid[0]:
            admit_after_activate.set()
            assert release_admit.wait(timeout=TIMEOUT)

    def hooked_cas_erase(cas_self: ContentAddressedBodyStore, digest: str) -> bool:
        if digest == world.body:
            erase_before_unlink.set()
            assert allow_erase_unlink.wait(timeout=TIMEOUT)
        return orig_erase(cas_self, digest)

    @contextmanager
    def hooked_locked(store_self: ProcedureMaterialReservationStore) -> Any:
        tid = threading.get_ident()
        is_erase = bool(erase_tid) and tid == erase_tid[0]
        is_admit = bool(admit_tid) and tid == admit_tid[0]
        if is_admit and erase_lock_depth[0] > 0:
            admit_blocked_or_done.set()
        with orig_locked(store_self):
            if is_erase:
                erase_lock_depth[0] += 1
            try:
                yield
            finally:
                if is_erase:
                    erase_lock_depth[0] -= 1

    monkeypatch.setattr(pr_mod, "_activate_writer", hooked_activate)
    monkeypatch.setattr(ContentAddressedBodyStore, "erase", hooked_cas_erase)
    monkeypatch.setattr(ProcedureMaterialReservationStore, "locked", hooked_locked)

    erase_res: dict[str, Any] = {}
    admit_res: dict[str, Any] = {}

    def erase_worker() -> None:
        erase_tid.append(threading.get_ident())
        try:
            erase_res["out"] = _erase(world, dry_run=False, at=preview.coordinate.digest)
        except BaseException as exc:  # noqa: BLE001
            erase_res["exc"] = exc
        finally:
            erase_finished.set()

    def admit_worker() -> None:
        admit_tid.append(threading.get_ident())
        at = NOW + timedelta(minutes=35)
        try:
            admit_res["out"] = service_admit_source_capture(
                world.instance,
                "snap-perm",
                SourceCaptureAdmissionRequest(capture_contract=contract.identity.name),
                actor_context=_actor(world.instance).model_copy(update={"timestamp": at}),
                evaluation_time=at,
            )
        except BaseException as exc:  # noqa: BLE001
            admit_res["exc"] = exc
        finally:
            admit_blocked_or_done.set()

    # 1. Start snapshot admission and pause AFTER _journal_for_write and _activate_writer.
    t_admit = threading.Thread(target=admit_worker, daemon=True)
    t_admit.start()
    assert admit_after_activate.wait(timeout=TIMEOUT)

    # 2. Start erase; it pauses right before unlinking world.body while holding the lock.
    t_erase = threading.Thread(target=erase_worker, daemon=True)
    t_erase.start()
    assert erase_before_unlink.wait(timeout=TIMEOUT)
    _assert_flock_held(lock_path, context="snapshot admit erase paused before unlink")

    # 3. Release snapshot admission into the publication critical section.
    release_admit.set()
    assert admit_blocked_or_done.wait(timeout=TIMEOUT)

    allow_erase_unlink.set()
    t_erase.join(timeout=TIMEOUT)
    t_admit.join(timeout=TIMEOUT)

    assert "exc" not in erase_res, erase_res.get("exc")
    assert erase_res["out"].status == "erased"
    assert erase_finished.is_set()
    exc = admit_res.get("exc")
    assert isinstance(exc, RequestRefusedError), f"expected snapshot_unavailable, got {admit_res}"
    assert exc.error_code == "cruxible.source.snapshot_unavailable"
    assert not world.instance.body_store().verify(world.body)


def _tree_digest(root: Path) -> dict[str, tuple[int, str]]:
    """Snapshot every file under ``root`` by relative path -> (size, sha256)."""

    snapshot: dict[str, tuple[int, str]] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            data = path.read_bytes()
            snapshot[path.relative_to(root).as_posix()] = (
                len(data),
                hashlib.sha256(data).hexdigest(),
            )
    return snapshot


def test_erase_preview_changes_nothing_and_does_not_create_reservation_store(
    tmp_path: Path,
) -> None:
    """Erase preview writes nothing to disk, even when leases/procedure-material is absent."""

    from cruxible_client.contracts.capture_erasure import CaptureEraseRequest
    from cruxible_client.contracts.write import (
        SetChange,
        SnapshotEvidence,
        WriteRequest,
        WriteSourceRegistration,
    )
    from cruxible_core.service.authoring.write_verbs import service_playbill_write
    from cruxible_core.service.change_preview import change_entry, state_change_scope
    from cruxible_core.service.evidence.capture_erasure import service_erase_capture
    from tests.core_support._write_support import KIND, caller, cited_captures
    from tests.test_sources.test_snapshot_evidence_and_uploads import _seed_family_admitting_world

    # 1. Snapshot-backed Capture on an instance without leases/procedure-material.
    snap_dir = tmp_path / "snap"
    snap_dir.mkdir()
    instance, _keys = _seed_family_admitting_world(snap_dir)
    body = b"secret snapshot bytes for preview check\n"
    stored = instance.body_store().store(body)
    out = service_playbill_write(
        instance,
        request=WriteRequest(
            because="Cite snapshot for preview test",
            sources=(
                WriteSourceRegistration(
                    source_id="preview-snap",
                    spec=SnapshotSourceSpec(
                        body_digest=stored.digest,
                        byte_length=len(body),
                        label="secret.txt",
                    ),
                ),
            ),
            changes=(
                SetChange(
                    subject=f"{KIND}/wi-1",
                    field="title",
                    value="Preview Test",
                    evidence=SnapshotEvidence(source_id="preview-snap", whole=True),
                ),
            ),
        ),
        caller=caller(),
    )
    assert out.status == "accepted", out
    cap = next(iter(cited_captures(instance, out.changes[0].claim)))
    res_root = instance.body_store().reservation_root
    assert not res_root.exists()

    # The setup's writes refresh workspace refs on a background thread, which adds packs.
    instance.settled_workspace_advertisement()
    before = _tree_digest(instance.root)
    req = CaptureEraseRequest(capture_digest=cap, because="Preview only.", dry_run=True)
    with change_entry(req.dry_run, "irreversible"):
        with state_change_scope(
            dry_run=req.dry_run,
            at=None,
            kind="irreversible",
            operation="cruxible.capture.erase",
            describe="erasing",
        ) as change:
            preview = service_erase_capture(
                instance,
                request=req,
                actor_id="owner",
                previewing=change.previewing,
                observe=change.observe,
            )
    assert preview.status == "would_erase"
    assert not res_root.exists(), "preview must not create leases/procedure-material"
    assert _tree_digest(instance.root) == before
    assert instance.body_store().verify(stored.digest)

    # 2. Run-backed Capture preview also mutates zero files on disk.
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    world = erasure_world(run_dir, erasure=True)
    world.instance.settled_workspace_advertisement()
    before_run = _tree_digest(world.instance.root)
    preview2 = _erase(world)
    assert preview2.status == "would_erase"
    assert _tree_digest(world.instance.root) == before_run
    assert world.instance.body_store().verify(world.body)
    assert not _records(world)


def test_exception_in_run_publication_releases_shared_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An exception on produced_capture preserves the fetch observation and releases locks."""

    from cruxible_core.evidence.claim_reobservations import (
        ClaimReobservationStore,
        ReobservationReader,
    )

    world = erasure_world(tmp_path, erasure=True)
    boom_contract = _install_second_procedure(
        world,
        contract_name="test.boom-run",
        procedure_name="osv-boom-run",
        erasure=False,
    )
    boom_contract_digest = capture_contract_digest(boom_contract).tagged
    preview = _erase(world)
    assert preview.status == "would_erase"

    orig_observe = ClaimReobservationStore.observe
    observed_calls: list[tuple[tuple[str, str, str], ...]] = []

    def tracking_observe(
        store_self: ClaimReobservationStore,
        contents: Any,
        **kwargs: Any,
    ) -> Any:
        observed_calls.append(
            tuple(
                (c.contract_digest, c.observed_content_digest, c.capture_digest) for c in contents
            )
        )
        return orig_observe(store_self, contents, **kwargs)

    orig_append_events = ProcedureExecutor._append_events
    injected = [False]

    def exploding_append_events(
        self: ProcedureExecutor, admission: Any, records: Any, events: Any
    ) -> Any:
        event_list = list(events)
        if not injected[0] and any(kind == "produced_capture" for kind, _ in event_list):
            injected[0] = True
            raise RuntimeError("injected crash inside publication critical section")
        return orig_append_events(self, admission, records, event_list)

    monkeypatch.setattr(ClaimReobservationStore, "observe", tracking_observe)
    monkeypatch.setattr(ProcedureExecutor, "_append_events", exploding_append_events)

    state = _run_installed_procedure(world, "osv-boom-run", offset_minutes=40)
    assert injected[0]
    assert state.status == "internal_failed", state.terminal

    # Content observation MUST have been recorded before produced_capture failed.
    assert len(observed_calls) == 1
    obs_contract_digest, obs_content_digest, _obs_cap_digest = observed_calls[0][0]
    assert obs_contract_digest == boom_contract_digest
    recorded_at = ReobservationReader.of(world.instance).latest_observation(
        boom_contract_digest, obs_content_digest
    )
    assert recorded_at is not None, (
        "fetch content observation must survive produced_capture failure"
    )

    # Both observation and reachability locks must be released: another thread can
    # acquire ClaimReobservationStore.publication_lock() and complete an erase commit.
    done = threading.Event()
    result: dict[str, Any] = {}

    def erase_after() -> None:
        try:
            with ClaimReobservationStore.publication_lock():
                pass
            result["out"] = _erase(world, dry_run=False, at=preview.coordinate.digest)
        except BaseException as exc:  # noqa: BLE001
            result["exc"] = exc
        finally:
            done.set()

    t = threading.Thread(target=erase_after, daemon=True)
    t.start()
    assert done.wait(timeout=TIMEOUT), "erase deadlocked after exception in run publication"
    t.join(timeout=TIMEOUT)
    assert "exc" not in result, result.get("exc")
    assert result["out"].status == "erased"
    assert not world.instance.body_store().verify(world.body)


def test_exception_in_erase_commit_releases_shared_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An exception raised inside erase commit releases the lock cleanly."""

    world = erasure_world(tmp_path, erasure=True)
    preview = _erase(world)
    assert preview.status == "would_erase"

    orig_erase = ContentAddressedBodyStore.erase
    injected = [False]

    def exploding_erase(cas_self: ContentAddressedBodyStore, digest: str) -> bool:
        if not injected[0] and digest == world.body:
            injected[0] = True
            raise RuntimeError("injected crash inside erase critical section")
        return orig_erase(cas_self, digest)

    monkeypatch.setattr(ContentAddressedBodyStore, "erase", exploding_erase)

    with pytest.raises(RuntimeError, match="injected crash inside erase critical section"):
        _erase(world, dry_run=False, at=preview.coordinate.digest)
    assert injected[0]

    # Lock must be released: retrying erase from another thread completes cleanly.
    retry_preview = _erase(world)
    assert retry_preview.status == "would_erase"
    done = threading.Event()
    result: dict[str, Any] = {}

    def retry_erase() -> None:
        try:
            result["out"] = _erase(world, dry_run=False, at=retry_preview.coordinate.digest)
        except BaseException as exc:  # noqa: BLE001
            result["exc"] = exc
        finally:
            done.set()

    t = threading.Thread(target=retry_erase, daemon=True)
    t.start()
    assert done.wait(timeout=TIMEOUT), "retry erase deadlocked after exception in erase commit"
    t.join(timeout=TIMEOUT)
    assert "exc" not in result, result.get("exc")
    assert result["out"].status == "erased"
    assert not world.instance.body_store().verify(world.body)


def test_cross_process_lock_serializes_and_releases_on_process_crash(tmp_path: Path) -> None:
    """reachability.lock excludes another OS process and releases immediately on abrupt crash."""

    world = erasure_world(tmp_path, erasure=True)
    res_root = world.instance.body_store().reservation_root
    store = ProcedureMaterialReservationStore(res_root)
    lock_path = res_root / "reachability.lock"

    # Reentrant acquisition on the same thread must not self-deadlock and must release cleanly.
    with store.locked():
        with store.locked():
            pass

    # Spawn a child process that acquires the lock, signals readiness, and then crashes abruptly
    # with os._exit(1) (bypassing Python finally blocks) once stdin closes.
    helper = (
        "import os, sys; from pathlib import Path; "
        "import cruxible_core.exhaust; "
        "from cruxible_core.storage.material_reservations import "
        "ProcedureMaterialReservationStore; "
        "store = ProcedureMaterialReservationStore(Path(sys.argv[1])); "
        "ctx = store.locked(); ctx.__enter__(); "
        "print('LOCKED', flush=True); "
        "sys.stdin.readline(); "
        "os._exit(1)"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", helper, str(res_root)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None and proc.stdin is not None
        line = proc.stdout.readline().strip()
        if line != "LOCKED":
            stderr_text = proc.stderr.read() if proc.stderr else ""
            pytest.fail(f"child failed to lock: {line!r} {stderr_text}")

        # While child holds the lock, a non-blocking flock from this process MUST fail.
        fd = os.open(lock_path, os.O_RDWR)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)

        # Trigger abrupt child crash (os._exit(1)) -> OS kernel releases flock immediately.
        proc.stdin.write("crash\n")
        proc.stdin.flush()
        assert proc.wait(timeout=TIMEOUT) == 1
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=TIMEOUT)

    # Parent immediately acquires the lock and completes an erasure commit.
    preview = _erase(world)
    assert preview.status == "would_erase"
    erased = _erase(world, dry_run=False, at=preview.coordinate.digest)
    assert erased.status == "erased"
    assert not world.instance.body_store().verify(world.body)


def test_reservation_lock_closes_descriptor_when_fstat_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An OSError from os.fstat after opening reachability.lock leaks neither fd nor tracking."""

    import errno

    from cruxible_core.storage import material_reservations as mr_mod

    store = ProcedureMaterialReservationStore(tmp_path / "leases" / "procedure-material")
    opened_fds: list[int] = []
    flock_calls: list[tuple[int, int]] = []

    orig_open = os.open
    orig_fstat = os.fstat
    orig_flock = fcntl.flock

    def tracking_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        fd = orig_open(path, flags, *args, **kwargs)
        if Path(path) == store._lock_path:
            opened_fds.append(fd)
        return fd

    def failing_fstat(fd: int) -> os.stat_result:
        if opened_fds and fd == opened_fds[-1]:
            raise OSError(errno.EIO, "simulated fstat failure")
        return orig_fstat(fd)

    def tracking_flock(fd: int, op: int) -> None:
        if opened_fds and fd == opened_fds[-1]:
            flock_calls.append((fd, op))
        orig_flock(fd, op)

    monkeypatch.setattr(mr_mod.os, "open", tracking_open)
    monkeypatch.setattr(mr_mod.os, "fstat", failing_fstat)
    monkeypatch.setattr(mr_mod.fcntl, "flock", tracking_flock)

    before_tracked = set(mr_mod._OPEN_RESERVATION_FDS)
    with pytest.raises(mr_mod.ProcedureMaterialRecoveryRequired):
        with store.locked():
            pass  # pragma: no cover

    assert len(opened_fds) == 1
    leaked_fd = opened_fds[0]
    assert leaked_fd not in mr_mod._OPEN_RESERVATION_FDS
    assert set(mr_mod._OPEN_RESERVATION_FDS) == before_tracked
    assert flock_calls == [], "must not call flock(LOCK_UN) when lock was never acquired"
    with pytest.raises(OSError) as closed_err:
        orig_fstat(leaked_fd)
    assert closed_err.value.errno == errno.EBADF

    # Restore os.fstat and confirm subsequent lock acquisition works normally.
    monkeypatch.undo()
    with store.locked():
        pass


def test_erasure_shared_body_check_opens_erasure_projection_once_across_many_captures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Once erasures exist, shared-body check does O(1) erasure-projection opens, not O(N)."""

    from cruxible_core.evidence.capture_erasures import CaptureErasureStore
    from tests.test_procedures.test_procedure_source_runs import NOW, _actor

    world = erasure_world(tmp_path, erasure=True)
    target_bytes = world.instance.body_store().read(world.body, access=READ)
    contract = _install_remote_source_and_contract(
        world,
        source_id="remote-batch-check",
        contract_name="test.remote-batch-check",
        erasure=False,
    )
    actor = _actor(world.instance)
    for i in range(25):
        at = NOW + timedelta(minutes=20, seconds=i)
        service_admit_source_capture(
            world.instance,
            "remote-batch-check",
            SourceCaptureAdmissionRequest(
                capture_contract=contract.identity.name,
                content_base64=base64.b64encode(f"unrelated-body-{i}\n".encode()).decode("ascii"),
                observed_at=at,
            ),
            actor_context=actor.model_copy(update={"timestamp": at}),
            evaluation_time=at,
        )

    # First erase establishes the erasure journal (has_erasures=True), then re-store target bytes.
    first_preview = _erase(world)
    assert first_preview.status == "would_erase"
    assert _erase(world, dry_run=False, at=first_preview.coordinate.digest).status == "erased"
    world.instance.body_store().store(target_bytes)

    orig_locked = CaptureErasureStore._locked
    orig_preview_view = CaptureErasureStore._preview_view
    locked_opens = [0]
    preview_opens = [0]

    @contextmanager
    def count_locked(store_self: CaptureErasureStore, *, create: bool = False) -> Any:
        locked_opens[0] += 1
        with orig_locked(store_self, create=create) as conn:
            yield conn

    @contextmanager
    def count_preview_view(store_self: CaptureErasureStore) -> Any:
        preview_opens[0] += 1
        with orig_preview_view(store_self) as view:
            yield view

    monkeypatch.setattr(CaptureErasureStore, "_locked", count_locked)
    monkeypatch.setattr(CaptureErasureStore, "_preview_view", count_preview_view)

    # Preview: 1 open for captures_erased_for_bodies + 1 open for store.for_capture(target) = 2.
    # Before batching, this opened the erasure projection 27+ times for 25 differing-rule Captures.
    second_preview = _erase(world)
    assert second_preview.status == "would_erase"
    assert locked_opens[0] == 0
    assert preview_opens[0] <= 2

    # Commit: 1 open for captures_erased_for_bodies + 1 for for_capture(target) + 1 for record = 3.
    preview_opens[0] = 0
    locked_opens[0] = 0
    second_erased = _erase(world, dry_run=False, at=second_preview.coordinate.digest)
    assert second_erased.status == "erased"
    assert preview_opens[0] == 0
    assert locked_opens[0] <= 3
    assert not world.instance.body_store().verify(world.body)
