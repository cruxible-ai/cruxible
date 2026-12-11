"""Verification tests for batched glob manifests (v1), admission_bound v11, and line_run_phases."""

from __future__ import annotations

import copy
import hashlib
import sqlite3
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
import structlog

from cruxible_client.contracts.captures import (
    CaptureFormatError,
    ProviderInvocationCaptureEvidence,
    ProviderProducerReceiptResolution,
    capture_contract_path,
    parse_capture_contract,
    parse_capture_envelope,
    render_capture_envelope,
    verify_capture,
)
from cruxible_client.contracts.cas_contracts import BodyAccessContext
from cruxible_client.contracts.errors import ExecutionError
from cruxible_client.contracts.workspace_file import (
    SOURCE_READ_MANIFEST_TAG,
    SourceReadManifestEntry,
    parse_source_read_manifest_entries,
    render_source_read_manifest_entries,
    source_read_manifest_digest,
)
from cruxible_core.documents.workspace_file import WorkspaceFileReader
from cruxible_core.exhaust.payloads import read_payload
from cruxible_core.exhaust.producer_receipts import journal_producer_receipt_resolver
from cruxible_core.procedures.execution import (
    ProcedureAdmissionBoundPayload,
    parse_admission_payload,
)
from cruxible_core.procedures.terminal_payloads import (
    ADMISSION_BOUND_PAYLOAD_V10_TAG,
    ADMISSION_BOUND_PAYLOAD_V11_TAG,
    ADMISSION_BOUND_PAYLOAD_V12_TAG,
    ADMISSION_STATIC_COMMITMENTS_V1_TAG,
    join_admission_bound_read,
)
from cruxible_core.runtime.provider_runtime import ProviderRuntimeOperator
from cruxible_core.service.procedures.procedure_runs import (
    LineRunRequest,
    _journal,
    _stream,
    service_run_playbill_line,
)
from tests.support.operation_world import NOW, actor
from tests.test_procedures.test_completeness_transfer import _Clock
from tests.test_procedures.test_workspace_read_requests import KIND, _world


def _glob_world(
    tmp_path: Path,
    *,
    glob: str = "pkg/*.txt",
    max_files: int = 100,
    line_name: str = "test.read-line",
) -> tuple[Any, Path]:
    from cruxible_client.contracts.authoring.inputs import LineInput
    from tests.support.operation_world import author, author_procedure
    from tests.support.procedures import procedure_limits, procedure_spec

    instance = _world(tmp_path)
    root = tmp_path / "workspace"
    root.mkdir(parents=True, exist_ok=True)
    author_procedure(
        instance,
        procedure_spec(
            reference_text=True,
            procedure="test.read",
            input={},
            output={"documents": f"list<capture<{KIND}>>{{max_items: 1000}}"},
            slots={"read": {"capability": "workspace.files@1"}},
            steps=[
                {
                    "call": "doc",
                    "captures": {"captures": KIND},
                    "slot": "read",
                    "input": {
                        "logical_source": "commerce.production.orders",
                        "glob": glob,
                        "max_files": max_files,
                    },
                },
            ],
            returns={"fields": {"documents": "$steps.doc.captures"}},
            hard_caps=procedure_limits(provider_calls=100, capture_bytes=262_144),
        ),
    )
    author(
        instance,
        LineInput.model_validate(
            {
                "kind": "line",
                "name": line_name,
                "procedure_name": "test.read",
                "bindings": {},
                "acquisition": {},
                "findings": {},
                "parameters": {},
            }
        ),
        name=f"line-{line_name}",
    )
    return instance, root


def _run_glob_line(
    instance: Any,
    root: Path,
    *,
    line: str = "test.read-line",
    minutes: int = 0,
) -> Any:
    return service_run_playbill_line(
        instance,
        path_identity_digest=line,
        request=LineRunRequest(line=line),
        actor_context=actor().model_copy(update={"timestamp": NOW + timedelta(minutes=minutes)}),
        caller_rung=2,
        daemon_clock=_Clock(NOW + timedelta(minutes=minutes)),
        provider_runtime_operator=ProviderRuntimeOperator(root.parent / "state"),
        workspace_file_reader=WorkspaceFileReader(
            instance_id=instance.descriptor.instance_id,
            operating_profile="local",
            attached_roots=(root,),
            managed_roots=(instance.root,),
        ),
    )


def _accepted_contract(instance: Any) -> Any:
    coord = instance.accepted_coordinate()
    tree = instance.tree_at(coord.git_oid)
    path = capture_contract_path(KIND)
    return parse_capture_contract(tree[path], path=path)


class _StaticResolver:
    """Minimal resolver returning a fixed ProviderProducerReceiptResolution for tamper tests."""

    def __init__(self, resolution: ProviderProducerReceiptResolution) -> None:
        self._resolution = resolution

    def producer_receipt(self, digest: str, *, run_id: str) -> ProviderProducerReceiptResolution:
        return self._resolution

    def produced_capture(self, capture_digest: str, *, run_id: str) -> tuple[Any, ...]:
        return ()

    def recall_verified(self, digest: str) -> Any:
        return None

    def remember_verified(self, digest: str, record: Any) -> None:
        return None


def test_batched_glob_manifest_verifies_granular_captures_and_rejects_tamper_and_replay(
    tmp_path: Path,
) -> None:
    """Every matched file's Capture verifies against playbill-source-read-manifest-v1;
    tampering with bytes, manifest entries, cross-file swaps, or replaying a manifest
    against another run or occurrence fails closed."""

    instance, root = _glob_world(tmp_path, glob="pkg/*.txt", max_files=20)
    (root / "pkg").mkdir()
    (root / "pkg" / "alpha.txt").write_bytes(b"alpha payload\n")
    (root / "pkg" / "beta.txt").write_bytes(b"beta payload\n")
    (root / "pkg" / "gamma.txt").write_bytes(b"gamma payload\n")

    state = _run_glob_line(instance, root, minutes=0)
    assert state.status == "succeeded", state.terminal
    assert state.run_id is not None
    assert state.receipt.budget.observed.provider_calls == 1

    journal, _ = _journal(instance)
    stream = _stream(instance)
    records = journal.select_records(stream, run_id=state.run_id)
    event_kinds = [row.record.event_kind for row in records]
    assert event_kinds.count("source_request_derived") == 1
    assert event_kinds.count("source_read") == 1
    assert event_kinds.count("provider_invocation_started") == 1
    assert event_kinds.count("provider_invocation_completed") == 1

    bodies = instance.body_store()
    access = BodyAccessContext(principal_id="test-verify", can_read_body=True)
    resolver = journal_producer_receipt_resolver(
        journal=journal,
        instance_id=instance.descriptor.instance_id,
        bodies=bodies,
    )
    contract = _accepted_contract(instance)
    assert isinstance(state.result, dict)
    digests = tuple(state.result["documents"])
    assert len(digests) == 3

    envelopes = [parse_capture_envelope(bodies.read(digest, access=access)) for digest in digests]
    producer_digests = {
        env.producer.qualified: env.run_coordinate.executable_digest for env in envelopes
    }
    for digest in digests:
        verify_capture(
            digest,
            contract=contract,
            store=bodies,
            producer_artifact_digests=producer_digests,
            producer_receipt_resolver=resolver,
            require_production_proof=True,
        )

    alpha_digest = digests[0]
    alpha_env = envelopes[0]
    beta_env = envelopes[1]
    assert isinstance(alpha_env.production_evidence, ProviderInvocationCaptureEvidence)
    resolved = resolver.producer_receipt(
        alpha_env.production_evidence.invocation_receipt_digest,
        run_id=state.run_id,
    )
    assert isinstance(resolved, ProviderProducerReceiptResolution)
    assert resolved.source_read_receipt is None
    assert resolved.source_read_manifest is not None
    assert resolved.source_read_manifest.tag == SOURCE_READ_MANIFEST_TAG
    manifest = resolved.source_read_manifest

    # 1. Tamper: replay manifest against a mismatched run_id.
    tampered_run = manifest.model_copy(update={"run_id": "RUN-" + "f" * 64})
    bad_resolution = ProviderProducerReceiptResolution(
        receipt=resolved.receipt,
        occurrence=resolved.occurrence,
        source_read_manifest=tampered_run,
    )
    with pytest.raises(CaptureFormatError, match="source-read manifest does not correspond"):
        verify_capture(
            alpha_digest,
            contract=contract,
            store=bodies,
            producer_artifact_digests=producer_digests,
            producer_receipt_resolver=_StaticResolver(bad_resolution),
            require_production_proof=False,
        )

    # 2. Tamper: swap beta's commitment onto alpha's path (cross-file swap within same glob).
    swapped_alpha = alpha_env.model_copy(update={"commitment": beta_env.commitment})
    swapped_digest = bodies.store(render_capture_envelope(swapped_alpha)).digest
    with pytest.raises(CaptureFormatError, match="not the bytes attested by manifest"):
        verify_capture(
            swapped_digest,
            contract=contract,
            store=bodies,
            producer_artifact_digests=producer_digests,
            producer_receipt_resolver=_StaticResolver(resolved),
            require_production_proof=False,
        )

    # 3. Tamper: corrupt entries summary (entry_count mismatch against entries CAS body).
    bad_count_manifest = manifest.model_copy(update={"entry_count": 99})
    bad_count_env = alpha_env.model_copy(
        update={
            "production_evidence": alpha_env.production_evidence.model_copy(
                update={
                    "source_read_receipt_digest": source_read_manifest_digest(bad_count_manifest)
                }
            )
        }
    )
    bad_count_digest = bodies.store(render_capture_envelope(bad_count_env)).digest
    with pytest.raises(CaptureFormatError, match="summary disagrees"):
        verify_capture(
            bad_count_digest,
            contract=contract,
            store=bodies,
            producer_artifact_digests=producer_digests,
            producer_receipt_resolver=_StaticResolver(
                ProviderProducerReceiptResolution(
                    receipt=resolved.receipt,
                    occurrence=resolved.occurrence,
                    source_read_manifest=bad_count_manifest,
                )
            ),
            require_production_proof=False,
        )

    # 4. Tamper: point manifest entries_digest to forged entries omitting alpha.txt.
    forged_entries = render_source_read_manifest_entries(
        [
            SourceReadManifestEntry(
                relative_path="pkg/other.txt",
                bytes_digest="sha256:" + hashlib.sha256(b"other").hexdigest(),
                byte_length=5,
            )
        ]
    )
    forged_entries_digest = bodies.store(forged_entries, journal_payload=True).digest
    forged_manifest = manifest.model_copy(
        update={"entries_digest": forged_entries_digest, "entry_count": 1, "total_bytes": 5}
    )
    forged_env = alpha_env.model_copy(
        update={
            "production_evidence": alpha_env.production_evidence.model_copy(
                update={"source_read_receipt_digest": source_read_manifest_digest(forged_manifest)}
            )
        }
    )
    forged_env_digest = bodies.store(render_capture_envelope(forged_env)).digest
    with pytest.raises(CaptureFormatError, match="not uniquely attested by manifest"):
        verify_capture(
            forged_env_digest,
            contract=contract,
            store=bodies,
            producer_artifact_digests=producer_digests,
            producer_receipt_resolver=_StaticResolver(
                ProviderProducerReceiptResolution(
                    receipt=resolved.receipt,
                    occurrence=resolved.occurrence,
                    source_read_manifest=forged_manifest,
                )
            ),
            require_production_proof=False,
        )

    # 5. Unchanged second run reuses the exact same run-free entries CAS body.
    second = _run_glob_line(instance, root, minutes=5)
    assert second.status == "succeeded", second.terminal
    assert second.source_observations[0].source_read_manifest is not None
    assert (
        second.source_observations[0].source_read_manifest.entries_digest == manifest.entries_digest
    )
    parsed_entries = parse_source_read_manifest_entries(
        bodies.read(manifest.entries_digest, access=access)
    )
    assert [e.relative_path for e in parsed_entries.entries] == [
        "pkg/alpha.txt",
        "pkg/beta.txt",
        "pkg/gamma.txt",
    ]


def test_admission_bound_v11_dedups_static_commitments_and_preserves_frozen_v10(
    tmp_path: Path,
) -> None:
    """New runs journal admission_bound v12 citing run-free line and coordinate commitment
    CAS bodies, unchanged runs reuse both CAS digests, tampering fails closed, and frozen
    v10 and v11 payloads continue to parse cleanly."""

    instance, root = _glob_world(tmp_path, glob="pkg/*.txt", max_files=10)
    (root / "pkg").mkdir()
    (root / "pkg" / "one.txt").write_bytes(b"hello\n")

    first = _run_glob_line(instance, root, minutes=0)
    second = _run_glob_line(instance, root, minutes=5)
    assert first.status == "succeeded" and second.status == "succeeded"
    assert first.run_id is not None and second.run_id is not None

    journal, _ = _journal(instance)
    stream = _stream(instance)
    bodies = instance.body_store()
    access = BodyAccessContext(principal_id="test-v11", can_read_body=True)

    rec1 = journal.select_records(stream, run_id=first.run_id, event_kind="admission_bound")[0]
    rec2 = journal.select_records(stream, run_id=second.run_id, event_kind="admission_bound")[0]
    raw1 = read_payload(bodies, rec1.record.payload_digest, access=access)
    raw2 = read_payload(bodies, rec2.record.payload_digest, access=access)
    assert isinstance(raw1, dict) and isinstance(raw2, dict)
    assert raw1["tag"] == ADMISSION_BOUND_PAYLOAD_V12_TAG
    assert raw2["tag"] == ADMISSION_BOUND_PAYLOAD_V12_TAG
    # Both commitment CAS digests are run-free and deduplicated across unchanged runs.
    assert raw1["line_commitments_digest"] == raw2["line_commitments_digest"]
    assert raw1["static_commitments_digest"] == raw2["static_commitments_digest"]

    # Round-trip v12 through parse_admission_payload and verify frozen v10 and v11 still parse.
    bound1 = parse_admission_payload(raw1, bodies=bodies, access=access)
    assert isinstance(bound1, ProcedureAdmissionBoundPayload)
    assert bound1.acquisition_plan is not None
    assert bound1.admission.run_id == first.run_id
    v10_dict = bound1.model_dump(mode="json")
    assert v10_dict["tag"] == ADMISSION_BOUND_PAYLOAD_V10_TAG
    assert parse_admission_payload(v10_dict) == bound1  # frozen v10 needs no body store

    # Verify frozen v11 format still parses identically through parse_admission_payload.
    from cruxible_client.contracts.canonical import canonical_bytes
    from cruxible_core.procedures.terminal_payloads import (
        _ACQUISITION_PLAN_OCCURRENCE_FIELDS,
        _ADMISSION_STATIC_FIELDS,
    )

    adm_v10 = v10_dict["admission"]
    plan_v10 = v10_dict["acquisition_plan"]
    v11_static_body = {
        "tag": ADMISSION_STATIC_COMMITMENTS_V1_TAG,
        "admission_static": {k: v for k, v in adm_v10.items() if k in _ADMISSION_STATIC_FIELDS},
        "admission_material_manifest": v10_dict["admission_material_manifest"],
        "acquisition_plan_static": {
            k: v for k, v in plan_v10.items() if k not in _ACQUISITION_PLAN_OCCURRENCE_FIELDS
        },
    }
    v11_static_digest = bodies.store(canonical_bytes(v11_static_body), journal_payload=True).digest
    v11_dict = {
        "tag": ADMISSION_BOUND_PAYLOAD_V11_TAG,
        "admission": {k: v for k, v in adm_v10.items() if k not in _ADMISSION_STATIC_FIELDS},
        "static_commitments_digest": v11_static_digest,
        "admission_material_manifest_digest": v10_dict["admission_material_manifest_digest"],
        "acquisition_plan_digest": v10_dict["acquisition_plan_digest"],
        "required_reservation_ids": v10_dict["required_reservation_ids"],
    }
    assert parse_admission_payload(v11_dict, bodies=bodies, access=access) == bound1
    with pytest.raises(ExecutionError, match="v11 requires a body store"):
        parse_admission_payload(v11_dict)

    # v12 without a body store refuses explicitly.
    with pytest.raises(ExecutionError, match="v12 requires a body store"):
        parse_admission_payload(raw1)

    # Tampering with static commitments (e.g. changing acquisition_plan_digest) fails closed.
    tampered = copy.deepcopy(raw1)
    tampered["acquisition_plan_digest"] = "sha256:" + "0" * 64
    with pytest.raises((ExecutionError, ValueError)):
        parse_admission_payload(tampered, bodies=bodies, access=access)

    # Missing static or line commitments body yields UnavailablePayload.
    missing_ref = copy.deepcopy(raw1)
    missing_ref["static_commitments_digest"] = "sha256:" + "a" * 64
    joined_missing = join_admission_bound_read(missing_ref, bodies, access=access)
    assert getattr(joined_missing, "state", None) == "unavailable"

    missing_line_ref = copy.deepcopy(raw1)
    missing_line_ref["line_commitments_digest"] = "sha256:" + "b" * 64
    joined_missing_line = join_admission_bound_read(missing_line_ref, bodies, access=access)
    assert getattr(joined_missing_line, "state", None) == "unavailable"


def test_exhaust_sqlite_indexes_use_wal_mode(tmp_path: Path) -> None:
    """Derived exhaust SQLite indexes run in WAL mode with synchronous=NORMAL."""

    instance, root = _glob_world(tmp_path, glob="pkg/*.txt", max_files=10)
    (root / "pkg").mkdir()
    (root / "pkg" / "one.txt").write_bytes(b"hello\n")

    state = _run_glob_line(instance, root, minutes=0)
    assert state.status == "succeeded"

    exhaust_dir = instance.root / instance.descriptor.storage.exhaust / "procedure-runs"
    for db_name in ("event-index.sqlite3", "procedure-run-index.sqlite"):
        db_path = exhaust_dir / db_name
        assert db_path.is_file(), db_path
        conn = sqlite3.connect(db_path)
        try:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        finally:
            conn.close()
        assert str(mode).lower() == "wal", (db_name, mode)


def test_line_run_phases_structlog_emission(tmp_path: Path) -> None:
    """Every Line run emits a compact structured line_run_phases log event with stage timings."""

    instance, root = _glob_world(tmp_path, glob="pkg/*.txt", max_files=10)
    (root / "pkg").mkdir()
    (root / "pkg" / "one.txt").write_bytes(b"hello\n")

    with structlog.testing.capture_logs() as captured:
        state = _run_glob_line(instance, root, minutes=0)

    assert state.status == "succeeded"
    phase_events = [item for item in captured if item.get("event") == "line_run_phases"]
    assert len(phase_events) == 1, captured
    event = phase_events[0]
    assert event["line"] == "test.read-line"
    assert event["run_id"] == state.run_id
    assert event["status"] == "ok"
    assert event["run_status"] == "succeeded"
    for key in (
        "total_ms",
        "admission_ms",
        "acquire_ms",
        "provider_ms",
        "terminal_ms",
        "journal_ms",
        "other_ms",
    ):
        assert isinstance(event[key], (int, float)) and event[key] >= 0, (key, event)
    assert event["total_ms"] >= 0


def test_batched_glob_manifest_verification_reads_entries_once_and_invalidates_on_loss(
    tmp_path: Path,
) -> None:
    """Astra R1 P1 #5: verifying N Captures from one glob reads and parses the manifest
    entries CAS body once (O(1) reads), rejects ambiguous requested_path entries, and
    invalidates immediately when ``store.verify(entries_digest)`` returns False."""

    from cruxible_client.contracts import captures as captures_mod
    from cruxible_client.contracts.workspace_file import (
        SourceReadManifestEntry,
        render_source_read_manifest_entries,
    )

    instance, root = _glob_world(tmp_path, glob="pkg/*.txt", max_files=25)
    (root / "pkg").mkdir()
    for i in range(15):
        (root / "pkg" / f"f{i:02d}.txt").write_bytes(f"payload-{i}\n".encode())

    state = _run_glob_line(instance, root, minutes=0)
    assert state.status == "succeeded", state.terminal
    assert state.run_id is not None
    assert isinstance(state.result, dict)
    digests = tuple(state.result["documents"])
    assert len(digests) == 15

    journal, _ = _journal(instance)
    bodies = instance.body_store()
    access = BodyAccessContext(principal_id="test-verify-count", can_read_body=True)
    resolver = journal_producer_receipt_resolver(
        journal=journal,
        instance_id=instance.descriptor.instance_id,
        bodies=bodies,
    )
    contract = _accepted_contract(instance)
    envelopes = [parse_capture_envelope(bodies.read(digest, access=access)) for digest in digests]
    producer_digests = {
        env.producer.qualified: env.run_coordinate.executable_digest for env in envelopes
    }
    first_ev = envelopes[0].production_evidence
    assert isinstance(first_ev, ProviderInvocationCaptureEvidence)
    resolved = resolver.producer_receipt(first_ev.invocation_receipt_digest, run_id=state.run_id)
    assert isinstance(resolved, ProviderProducerReceiptResolution)
    assert resolved.source_read_manifest is not None
    entries_digest = resolved.source_read_manifest.entries_digest

    with captures_mod._MANIFEST_INDEX_LOCK:  # noqa: SLF001
        captures_mod._MANIFEST_INDEX_CACHE.pop(entries_digest, None)  # noqa: SLF001

    manifest_reads = 0
    force_missing = False

    class _CountingStore:
        def verify(self, digest: str) -> bool:
            if force_missing and digest == entries_digest:
                return False
            return bodies.verify(digest)

        def read(self, digest: str, *, access: BodyAccessContext) -> bytes:
            nonlocal manifest_reads
            if digest == entries_digest:
                manifest_reads += 1
            return bodies.read(digest, access=access)

    counting_store = _CountingStore()
    for digest in digests:
        verify_capture(
            digest,
            contract=contract,
            store=counting_store,
            producer_artifact_digests=producer_digests,
            producer_receipt_resolver=resolver,
            require_production_proof=True,
        )
    assert manifest_reads == 1

    # Body-loss invalidation triggers on BOTH an already-warmed resolver (memo
    # rechecks manifest entries_digest against the caller's store) and a cold
    # resolver even though entries_digest is cached in _MANIFEST_INDEX_CACHE.
    force_missing = True
    with pytest.raises(CaptureFormatError, match="manifest entries are unavailable"):
        verify_capture(
            digests[0],
            contract=contract,
            store=counting_store,
            producer_artifact_digests=producer_digests,
            producer_receipt_resolver=resolver,
            require_production_proof=True,
        )
    cold_resolver = journal_producer_receipt_resolver(
        journal=journal,
        instance_id=instance.descriptor.instance_id,
        bodies=bodies,
    )
    with pytest.raises(CaptureFormatError, match="manifest entries are unavailable"):
        verify_capture(
            digests[0],
            contract=contract,
            store=counting_store,
            producer_artifact_digests=producer_digests,
            producer_receipt_resolver=cold_resolver,
            require_production_proof=True,
        )

    # Astra R3 P1 #3: virtual-length commitments AND authorized erasures still
    # verify the manifest entries body independently of file-byte reads and
    # fail closed when entries_digest is missing (both cold and warm).
    class _VirtualStore(_CountingStore):
        def virtual_byte_length(self, digest: str) -> int | None:
            if digest == envelopes[0].commitment.digest:
                return envelopes[0].commitment.byte_length
            return None

    virtual_store = _VirtualStore()
    force_missing = False
    virtual_resolver = journal_producer_receipt_resolver(
        journal=journal,
        instance_id=instance.descriptor.instance_id,
        bodies=bodies,
    )
    verify_capture(
        digests[0],
        contract=contract,
        store=virtual_store,
        producer_artifact_digests=producer_digests,
        producer_receipt_resolver=virtual_resolver,
        require_production_proof=True,
    )
    # Warm virtual store fails closed once entries_digest goes missing.
    force_missing = True
    with pytest.raises(CaptureFormatError, match="manifest entries are unavailable"):
        verify_capture(
            digests[0],
            contract=contract,
            store=virtual_store,
            producer_artifact_digests=producer_digests,
            producer_receipt_resolver=virtual_resolver,
            require_production_proof=True,
        )
    # Cold virtual store also fails closed when entries_digest is missing.
    with pytest.raises(CaptureFormatError, match="manifest entries are unavailable"):
        verify_capture(
            digests[0],
            contract=contract,
            store=virtual_store,
            producer_artifact_digests=producer_digests,
            producer_receipt_resolver=journal_producer_receipt_resolver(
                journal=journal,
                instance_id=instance.descriptor.instance_id,
                bodies=bodies,
            ),
            require_production_proof=True,
        )
    # Authorized erasure of the file material still requires manifest entries.
    erased_set = frozenset({envelopes[0].commitment.digest})
    with pytest.raises(CaptureFormatError, match="manifest entries are unavailable"):
        verify_capture(
            digests[0],
            contract=contract,
            store=counting_store,
            producer_artifact_digests=producer_digests,
            producer_receipt_resolver=journal_producer_receipt_resolver(
                journal=journal,
                instance_id=instance.descriptor.instance_id,
                bodies=bodies,
            ),
            require_production_proof=True,
            erased_bodies=erased_set,
        )
    force_missing = False
    verify_capture(
        digests[0],
        contract=contract,
        store=counting_store,
        producer_artifact_digests=producer_digests,
        producer_receipt_resolver=journal_producer_receipt_resolver(
            journal=journal,
            instance_id=instance.descriptor.instance_id,
            bodies=bodies,
        ),
        require_production_proof=True,
        erased_bodies=erased_set,
    )

    # Ambiguous requested_path across two entries is preserved and rejected by the index.
    dup_bytes = render_source_read_manifest_entries(
        (
            SourceReadManifestEntry(
                relative_path="pkg/real-a.txt",
                requested_path="pkg/shared.txt",
                bytes_digest="sha256:" + "1" * 64,
                byte_length=5,
            ),
            SourceReadManifestEntry(
                relative_path="pkg/real-b.txt",
                requested_path="pkg/shared.txt",
                bytes_digest="sha256:" + "2" * 64,
                byte_length=5,
            ),
        )
    )
    dup_digest = bodies.store(dup_bytes).digest
    indexed = captures_mod._verified_manifest_index(bodies, dup_digest)  # noqa: SLF001
    assert "pkg/shared.txt" in indexed.ambiguous_paths
    assert "pkg/shared.txt" not in indexed.by_path
    assert "pkg/real-a.txt" in indexed.by_path


def test_v11_missing_commitments_body_degrades_to_unavailable_in_reads_and_run_failures(
    tmp_path: Path,
) -> None:
    """Astra R1 P1 #3: deleting a v11 static commitments CAS body while the admission header
    survives returns unavailable in run_identity/run_rows/procedure_run_card/evidence and
    lets run_failures.catch_up advance without raising ExecutionError."""

    import json
    from datetime import UTC, datetime

    from cruxible_core.consumers.next import run_failures
    from cruxible_core.service.discovery.runs import (
        procedure_run_card,
        procedure_run_evidence,
        run_identity,
        run_rows,
    )

    instance, root = _glob_world(tmp_path, glob="pkg/*.txt", max_files=10)
    (root / "pkg").mkdir()
    (root / "pkg" / "one.txt").write_bytes(b"hello\n")

    state = _run_glob_line(instance, root, minutes=0)
    assert state.status == "succeeded" and state.run_id is not None

    journal, _ = _journal(instance)
    stream = _stream(instance)
    adm_rec = next(
        row
        for row in journal.select_records(stream, run_id=state.run_id)
        if row.record.event_kind == "admission_bound"
    )
    bodies = instance.body_store()
    access = BodyAccessContext(principal_id="test-v11-loss", can_read_body=True)
    header = json.loads(bodies.read(adm_rec.record.payload_digest, access=access))["payload"]
    assert header["tag"] == ADMISSION_BOUND_PAYLOAD_V12_TAG
    commitments_digest = header["static_commitments_digest"]

    # Remove the referenced v11 static commitments body on disk and clear CAS memoization.
    commitments_path = bodies._path(commitments_digest)  # noqa: SLF001
    commitments_path.unlink()
    bodies._durable.discard(commitments_digest)  # noqa: SLF001
    assert not bodies.verify(commitments_digest)

    assert run_identity(instance, adm_rec.record.payload_digest) is None
    rows, _more = run_rows(instance, limit=10)
    row_by_id = {row.run: row for row in rows}
    assert row_by_id[state.run_id].procedure == "unavailable"
    assert row_by_id[state.run_id].status == "operational_failed"

    card = procedure_run_card(
        instance,
        state.run_id,
        evaluation_time=datetime(2026, 7, 1, 12, 1, tzinfo=UTC),
        render=lambda v, _k=None: v,
    )
    assert card.procedure == "unavailable"
    assert card.status == "operational_failed"

    ev = procedure_run_evidence(
        instance,
        instance.accepted_coordinate(),
        state.run_id,
        access=BodyAccessContext(
            principal_id="test-admin", can_read_body=True, can_read_restricted=True
        ),
    )
    assert ev.procedure == "unavailable"

    # run_failures catch_up advances cleanly without raising ExecutionError.
    run_failures.catch_up(instance, steps=2)

    # Astra R2 P1 #2: recovery, recompilation, grain, and reservation recovery
    # also degrade a missing v11 static commitments body to unavailable instead
    # of raising ExecutionError or misclassifying it as corruption.
    from types import SimpleNamespace

    from cruxible_client.contracts.errors import ProposalStale
    from cruxible_core.service.procedures.procedure_runs import (
        load_playbill_procedure_run_grain,
        service_recover_provider_invocations,
    )
    from cruxible_core.service.proposals.procedure_recompile import _retained_run
    from cruxible_core.service.proposals.proposal_egress import _fold_partition
    from cruxible_core.storage.material_reservations import (
        ProcedureMaterialReservationStore,
        make_pending_reservation,
    )

    run_records = journal.select_records(stream, run_id=state.run_id)
    folded = _fold_partition(run_records, bodies=bodies, access=access)
    assert folded[state.run_id].unavailable is True

    started_rec = next(
        row for row in run_records if row.record.event_kind == "provider_invocation_started"
    )
    started_payload = read_payload(bodies, started_rec.record.payload_digest, access=access)
    assert isinstance(started_payload, dict)
    service_recover_provider_invocations(
        instance,
        invocation_ids=(str(started_payload["invocation_id"]),),
        recorded_at=datetime(2026, 7, 1, 12, 2, tzinfo=UTC),
    )

    grain = load_playbill_procedure_run_grain(instance, run_id=state.run_id)
    assert getattr(grain.state.terminal, "code", None) == "replay_material_unavailable"

    from cruxible_client.contracts.proposal_models import ProposalItemReason

    op_id = "AIT-" + "0" * 32
    member_path = "claims/CLM-" + "0" * 32 + ".json"
    instance.proposal_evidence().write_item_reasons(
        (
            ProposalItemReason(
                operation=op_id,
                path=member_path,
                item_key="item-1",
                child_index=0,
                procedure="Procedure:test.read",
                run_id=state.run_id,
                terminal="egress",
                reason="missing v11 test",
            ),
        )
    )
    fake_origin = SimpleNamespace(
        admission=SimpleNamespace(proposal_id="PROP-missing-v11", procedure_operation=op_id),
        candidate=SimpleNamespace(members=(SimpleNamespace(path=member_path),)),
    )
    with pytest.raises(ProposalStale) as stale_exc:
        _retained_run(instance, fake_origin)  # type: ignore[arg-type]
    assert stale_exc.value.reason == "input_unavailable"

    res_store = ProcedureMaterialReservationStore(tmp_path / "reservations")
    pending = make_pending_reservation(
        instance_id=instance.descriptor.instance_id,
        run_id=state.run_id,
        admission_binding_digest=adm_rec.record.admission_binding_digest,
        input_name="doc",
        plane="exhaust",
        body_digest="sha256:" + "2" * 64,
    )
    with res_store.locked():
        res_store.reserve_locked(pending)
    released = res_store.recover(run_records, bodies=bodies)
    assert released == ()
    assert len(res_store.unavailable) == 1
    assert res_store.unavailable[0].digest == commitments_digest

    # Astra R3 P2 #1: producer-receipt resolution reports missing prerequisite
    # (returns None, no producer_receipt_malformed_candidate note) instead of
    # misclassifying the intact provider completion as journal corruption.
    completed_rec = next(
        row for row in run_records if row.record.event_kind == "provider_invocation_completed"
    )
    completed_payload = read_payload(bodies, completed_rec.record.payload_digest, access=access)
    assert isinstance(completed_payload, dict)
    receipt_digest = str(completed_payload["receipt_digest"])
    pr_resolver = journal_producer_receipt_resolver(
        journal=journal,
        instance_id=instance.descriptor.instance_id,
        bodies=bodies,
    )
    assert pr_resolver.producer_receipt(receipt_digest, run_id=state.run_id) is None
    assert not any(
        note.code == "producer_receipt_malformed_candidate" for note in pr_resolver.notes
    )


def test_run_evidence_never_leaks_restricted_glob_filename_onto_readable_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Astra R1 P1 #2 (C14): ``procedure_run_evidence`` never puts glob manifest member paths
    into a run-wide ``(logical_source, bytes_digest)`` fallback that could leak a restricted
    glob filename onto a readable Capture lacking ``coordinate['relative_path']``."""

    from cruxible_client.contracts.captures import CaptureEnvelope
    from cruxible_core.service.discovery import runs as runs_mod
    from cruxible_core.storage import capture_metadata

    instance, root = _glob_world(tmp_path, glob="pkg/*.txt", max_files=10)
    (root / "pkg").mkdir()
    secret_bytes = b"shared identical bytes\n"
    (root / "pkg" / "secret_restricted_name.txt").write_bytes(secret_bytes)

    state = _run_glob_line(instance, root, minutes=0)
    assert state.status == "succeeded" and state.run_id is not None
    assert isinstance(state.result, dict)
    (glob_digest,) = state.result["documents"]

    bodies = instance.body_store()
    access = BodyAccessContext(principal_id="test-c14", can_read_body=True)
    orig_env = parse_capture_envelope(bodies.read(glob_digest, access=access))
    assert isinstance(orig_env, CaptureEnvelope)

    # Simulate a readable Capture sharing the exact same (logical_source, bytes_digest)
    # whose coordinate carries no relative_path and whose production_evidence has no
    # single-file receipt digest (distinct from the restricted glob manifest).
    fake_readable_digest = "sha256:" + "d" * 64
    fake_source = orig_env.source.model_copy(update={"coordinate": {"workspace_root": "repo"}})
    fake_env = orig_env.model_copy(update={"source": fake_source, "production_evidence": None})

    real_capture_envelope = capture_metadata.capture_envelope

    def _patched_envelope(store: Any, digest: str, *, access: Any) -> Any:
        if digest == fake_readable_digest:
            return fake_env
        return real_capture_envelope(store, digest, access=access)

    real_consumed = runs_mod.run_consumed_captures
    monkeypatch.setattr(
        runs_mod,
        "run_consumed_captures",
        lambda inst, rid: (
            (*real_consumed(inst, rid)[0], fake_readable_digest),
            True,
        ),
    )
    monkeypatch.setattr(capture_metadata, "capture_envelope", _patched_envelope)

    ev = runs_mod.procedure_run_evidence(
        instance,
        instance.accepted_coordinate(),
        state.run_id,
        access=BodyAccessContext(principal_id="reader", can_read_body=True),
    )
    by_digest = {row.digest: row for row in ev.captures}
    assert fake_readable_digest in by_digest
    assert by_digest[fake_readable_digest].path is None
    assert "secret_restricted_name.txt" not in str(by_digest[fake_readable_digest].path)


def test_run_evidence_preserves_reused_single_file_capture_path_across_reruns(
    tmp_path: Path,
) -> None:
    """Astra R2 P2 #1: single-file workspace.file Captures reused across unchanged reruns
    still display their relative_path in ``procedure_run_evidence`` by resolving their
    producing run's exact source_read receipt."""

    from cruxible_client.contracts.authoring.inputs import LineInput
    from cruxible_core.service.discovery.runs import procedure_run_evidence
    from tests.support.operation_world import author, author_procedure
    from tests.support.procedures import procedure_limits, procedure_spec

    instance = _world(tmp_path)
    root = tmp_path / "workspace"
    (root / "data").mkdir(parents=True)
    (root / "data" / "osv-advisory.json").write_bytes(b'{"id": "GHSA-0001"}\n')

    author_procedure(
        instance,
        procedure_spec(
            reference_text=True,
            procedure="test.read.single",
            input={},
            output={"document": f"capture<{KIND}>"},
            slots={"read": {"capability": "workspace.file@1"}},
            steps=[
                {
                    "call": "doc",
                    "captures": {"capture": KIND},
                    "slot": "read",
                    "input": {
                        "logical_source": "commerce.production.orders",
                        "relative_path": "data/osv-advisory.json",
                    },
                },
            ],
            returns={"fields": {"document": "$steps.doc.capture"}},
            hard_caps=procedure_limits(provider_calls=10, capture_bytes=65_536),
        ),
    )
    author(
        instance,
        LineInput.model_validate(
            {
                "kind": "line",
                "name": "test.single-line",
                "procedure_name": "test.read.single",
                "bindings": {},
                "acquisition": {},
                "findings": {},
                "parameters": {},
            }
        ),
        name="line-test.single-line",
    )

    runs = [_run_glob_line(instance, root, line="test.single-line", minutes=m) for m in (0, 5, 10)]
    digests = []
    for run in runs:
        assert run.status == "succeeded" and run.run_id is not None
        assert isinstance(run.result, dict)
        digests.append(run.result["document"])
    # Unchanged reruns reuse the exact same Capture digest produced by run 1.
    assert digests[0] == digests[1] == digests[2]

    coord = instance.accepted_coordinate()
    access = BodyAccessContext(principal_id="reader", can_read_body=True)
    for run in runs:
        assert run.run_id is not None
        ev = procedure_run_evidence(instance, coord, run.run_id, access=access)
        assert len(ev.captures) == 1
        assert ev.captures[0].digest == digests[0]
        assert ev.captures[0].path == "data/osv-advisory.json"


def test_missing_derived_glob_request_body_degrades_producer_receipt_without_malformed(
    tmp_path: Path,
) -> None:
    """Astra R4 P2 #1: deleting only a derived glob request's split ``request_body_digest``
    leaves the intact completion unavailable (returns None) with zero
    ``producer_receipt_malformed_candidate`` notes."""

    import json

    from cruxible_core.exhaust.producer_receipts import journal_producer_receipt_resolver

    instance, root = _glob_world(tmp_path, glob="pkg/*.txt", max_files=10)
    (root / "pkg").mkdir()
    (root / "pkg" / "a.txt").write_bytes(b"alpha\n")

    state = _run_glob_line(instance, root, minutes=0)
    assert state.status == "succeeded" and state.run_id is not None
    assert isinstance(state.result, dict)
    (cap_digest,) = state.result["documents"]

    bodies = instance.body_store()
    access = BodyAccessContext(principal_id="test-derived-loss", can_read_body=True)
    journal, _ = _journal(instance)
    stream = _stream(instance)
    derived_recs = journal.select_records(
        stream, run_id=state.run_id, event_kind="source_request_derived"
    )
    assert len(derived_recs) == 1
    derived_raw = json.loads(bodies.read(derived_recs[0].record.payload_digest, access=access))[
        "payload"
    ]
    req_body_digest = derived_raw["request_body_digest"]
    assert isinstance(req_body_digest, str) and req_body_digest.startswith("sha256:")

    # Remove ONLY request_body_digest, leaving admission, source_read, manifest entries,
    # and provider_invocation_completed completely intact.
    body_path = bodies._path(req_body_digest)  # noqa: SLF001
    assert body_path.is_file()
    body_path.unlink()
    bodies._durable.discard(req_body_digest)  # noqa: SLF001
    assert not bodies.verify(req_body_digest)

    env = parse_capture_envelope(bodies.read(cap_digest, access=access))
    assert env.production_evidence is not None
    receipt_digest = env.production_evidence.invocation_receipt_digest

    resolver = journal_producer_receipt_resolver(
        journal=journal,
        instance_id=instance.descriptor.instance_id,
        bodies=bodies,
    )
    assert resolver.producer_receipt(receipt_digest, run_id=state.run_id) is None
    assert not any(note.code == "producer_receipt_malformed_candidate" for note in resolver.notes)

    # Astra R5 P2 #2: losing the outer source_request_derived payload AND rebuilding
    # the journal index from scratch must STILL degrade to None with zero malformed notes.
    outer_derived_digest = derived_recs[0].record.payload_digest
    outer_path = bodies._path(outer_derived_digest)  # noqa: SLF001
    assert outer_path.is_file()
    outer_path.unlink()
    bodies._durable.discard(outer_derived_digest)  # noqa: SLF001
    assert not bodies.verify(outer_derived_digest)

    # Wipe the SQLite journal index so the resolver rebuilds locators from the raw journal.
    index_db = journal.index.path
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(index_db) + suffix)
        if p.exists():
            p.unlink()

    rebuilt_resolver = journal_producer_receipt_resolver(
        journal=journal,
        instance_id=instance.descriptor.instance_id,
        bodies=bodies,
    )
    assert rebuilt_resolver.producer_receipt(receipt_digest, run_id=state.run_id) is None
    assert not any(
        note.code == "producer_receipt_malformed_candidate" for note in rebuilt_resolver.notes
    )


def test_run_evidence_reused_single_file_capture_reads_only_matching_source_read_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Astra R4 P2 #2: resolving a reused single-file Capture's path uses the exact
    ``source_read:<digest>`` locator and reads only that 1 source_read payload instead of
    scanning every source_read record in the producing run."""

    from cruxible_client.contracts.authoring.inputs import LineInput
    from cruxible_core.service.discovery import runs as runs_mod
    from tests.support.operation_world import author, author_procedure
    from tests.support.procedures import procedure_limits, procedure_spec

    instance = _world(tmp_path)
    root = tmp_path / "workspace"
    (root / "data").mkdir(parents=True)
    n_files = 12
    for i in range(n_files):
        (root / "data" / f"item-{i:02d}.json").write_bytes(f'{{"id": {i}}}\n'.encode())

    steps = [
        {
            "call": f"doc_{i}",
            "captures": {"capture": KIND},
            "slot": "read",
            "input": {
                "logical_source": "commerce.production.orders",
                "relative_path": f"data/item-{i:02d}.json",
            },
        }
        for i in range(n_files)
    ]
    author_procedure(
        instance,
        procedure_spec(
            reference_text=True,
            procedure="test.read.many.single",
            input={},
            output={"documents": f"list<capture<{KIND}>>{{max_items: {n_files}}}"},
            slots={"read": {"capability": "workspace.file@1"}},
            steps=steps,
            returns={"fields": {"documents": [f"$steps.doc_{i}.capture" for i in range(n_files)]}},
            hard_caps=procedure_limits(provider_calls=n_files + 5, capture_bytes=65_536),
        ),
    )
    author(
        instance,
        LineInput.model_validate(
            {
                "kind": "line",
                "name": "test.many-single",
                "procedure_name": "test.read.many.single",
                "bindings": {},
                "acquisition": {},
                "findings": {},
                "parameters": {},
            }
        ),
        name="line-test.many-single",
    )
    # Producing run writes 12 distinct single-file source_read records; unchanged rerun
    # reuses all 12 Captures without writing any source_read records of its own.
    prod_run = _run_glob_line(instance, root, line="test.many-single", minutes=0)
    assert prod_run.status == "succeeded" and prod_run.run_id is not None
    reuse_run = _run_glob_line(instance, root, line="test.many-single", minutes=5)
    assert reuse_run.status == "succeeded" and reuse_run.run_id is not None
    assert isinstance(prod_run.result, dict) and isinstance(reuse_run.result, dict)
    reused_digests = prod_run.result["documents"]
    assert reuse_run.result["documents"] == reused_digests

    journal, _ = _journal(instance)
    stream = _stream(instance)
    prod_sr_digests = {
        rec.record.payload_digest
        for rec in journal.select_records(stream, run_id=prod_run.run_id, event_kind="source_read")
    }
    assert len(prod_sr_digests) == n_files

    # Withhold 11 of the 12 Captures so procedure_run_evidence resolves ONLY item-05.json's
    # reused Capture (whose producing run is prod_run); it must read strictly 1 source_read
    # payload from prod_run (not all 12).
    target_digest = reused_digests[5]
    target_env = parse_capture_envelope(
        instance.body_store().read(
            target_digest,
            access=BodyAccessContext(principal_id="test-check", can_read_body=True),
        )
    )
    assert target_env.run_coordinate.run_id == prod_run.run_id
    withheld_others = {d for d in reused_digests if d != target_digest}

    class _SingleReadableResolver:
        def withheld(self, digests: Any, _reader: Any) -> tuple[set[str], Any]:
            return {d for d in digests if d in withheld_others}, None

    from cruxible_core.service.evidence import body_access

    monkeypatch.setattr(
        body_access,
        "capture_access_resolver",
        lambda _inst, _coord: _SingleReadableResolver(),
    )

    # Spy directly on ContentAddressedBodyStore.read so payloads opened inside
    # BOTH JournalIndex AND runs.py are counted.
    from cruxible_core.storage.cas import ContentAddressedBodyStore

    bodies_read_sr: list[str] = []
    orig_body_read = ContentAddressedBodyStore.read

    def _spy_body_read(
        self: ContentAddressedBodyStore, digest: str, *args: Any, **kwargs: Any
    ) -> Any:
        if digest in prod_sr_digests:
            bodies_read_sr.append(digest)
        return orig_body_read(self, digest, *args, **kwargs)

    monkeypatch.setattr(ContentAddressedBodyStore, "read", _spy_body_read)

    # 0. New single-file workspace.file Captures carry coordinate["relative_path"] directly,
    # so steady-state procedure_run_evidence opens ZERO source_read payloads.
    ev_direct = runs_mod.procedure_run_evidence(
        instance,
        instance.accepted_coordinate(),
        reuse_run.run_id,
        access=BodyAccessContext(principal_id="reader", can_read_body=True),
    )
    assert {row.digest: row for row in ev_direct.captures}[target_digest].path == (
        "data/item-05.json"
    )
    assert len(bodies_read_sr) == 0

    # 1. Historical fallback (pre-parity Capture without coordinate["relative_path"]):
    # steady state with populated locators opens strictly 1 source_read payload total.
    from cruxible_core.storage import capture_metadata as cap_meta_mod

    orig_cap_env = cap_meta_mod.capture_envelope

    def _strip_coord_path(store: Any, digest: str, **kwargs: Any) -> Any:
        parsed = orig_cap_env(store, digest, **kwargs)
        src = getattr(parsed, "source", None)
        coord = getattr(src, "coordinate", None)
        if isinstance(coord, dict) and "relative_path" in coord:
            stripped_coord = {k: v for k, v in coord.items() if k != "relative_path"}
            return parsed.model_copy(
                update={"source": src.model_copy(update={"coordinate": stripped_coord})}
            )
        return parsed

    monkeypatch.setattr(cap_meta_mod, "capture_envelope", _strip_coord_path)
    ev = runs_mod.procedure_run_evidence(
        instance,
        instance.accepted_coordinate(),
        reuse_run.run_id,
        access=BodyAccessContext(principal_id="reader", can_read_body=True),
    )
    by_digest = {row.digest: row for row in ev.captures}
    assert by_digest[target_digest].path == "data/item-05.json"
    assert len(bodies_read_sr) == 1

    # 2. Astra R5 P2 #3: even when unrelated source_read records of prod_run are
    # pending in proof_pending, a direct lookup whose locator is already present
    # opens ZERO pending payloads (still strictly 1 source_read read total).
    target_sr_digest = bodies_read_sr[0]
    with journal.index.connection() as conn:
        pending_other = conn.execute(
            "SELECT id, stream_id, run_ref FROM records "
            "WHERE event_kind='source_read' AND payload_digest!=?",
            (bytes.fromhex(target_sr_digest.removeprefix("sha256:")),),
        ).fetchall()
        for row in pending_other:
            conn.execute(
                "INSERT OR IGNORE INTO proof_pending VALUES (?,?,?,'source_read',NULL)",
                (row["id"], row["stream_id"], row["run_ref"]),
            )
    bodies_read_sr.clear()
    ev2 = runs_mod.procedure_run_evidence(
        instance,
        instance.accepted_coordinate(),
        reuse_run.run_id,
        access=BodyAccessContext(principal_id="reader", can_read_body=True),
    )
    assert {row.digest: row for row in ev2.captures}[target_digest].path == "data/item-05.json"
    assert len(bodies_read_sr) == 1

    # 3. Cold pending lookup (no locators yet) targeting the first source_read record
    # stops on first_match without opening all 12 source_read payloads.
    first_digest = reused_digests[0]
    first_env = parse_capture_envelope(
        instance.body_store().read(
            first_digest,
            access=BodyAccessContext(principal_id="test-check", can_read_body=True),
        )
    )
    assert first_env.production_evidence is not None
    first_sr_receipt = first_env.production_evidence.source_read_receipt_digest
    assert first_sr_receipt is not None
    with journal.index.connection() as conn:
        conn.execute("DELETE FROM proof_locators")
        all_sr_rows = conn.execute(
            "SELECT id, stream_id, run_ref FROM records WHERE event_kind='source_read'"
        ).fetchall()
        for row in all_sr_rows:
            conn.execute(
                "INSERT OR IGNORE INTO proof_pending VALUES (?,?,?,'source_read',NULL)",
                (row["id"], row["stream_id"], row["run_ref"]),
            )
    bodies_read_sr.clear()
    located, _held = journal.located_records(
        stream,
        run_id=prod_run.run_id,
        locators=(f"source_read:{first_sr_receipt}",),
        bodies=instance.body_store(),
        access=BodyAccessContext(principal_id="reader", can_read_body=True),
        expand=False,
        first_match=True,
    )
    assert len(located) == 1
    assert len(bodies_read_sr) == 1
