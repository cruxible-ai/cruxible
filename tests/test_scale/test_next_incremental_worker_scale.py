"""Two-size counted regressions for Core 0.8 W0 #4b Part 1 Slice 3 (non-``facts`` workers).

Covers:
- H6: ``PredictionPart._captures`` dispatches newly landed ``produced_capture`` records
  once by ``contract_identity`` instead of waking all ``M`` event contracts with ``M``
  write transactions (``M=10`` vs ``M=100``).
- H12: ``EvidencePart`` diffs Claim revisions against their predecessor, checks newly
  attached ``claim-evidence/`` Captures once, avoids re-checking ``K`` unchanged
  citations on Claim revision (``K=4`` vs ``K=40``), and reads/verifies each envelope
  in a single CAS read while preserving daily ``evidence.sweep`` bit-rot/recovery parity.
- H13: ``HistoryReader.versions_at_under`` filters bulk generations by path prefix so
  ``line_upgrades``, ``line_inputs``, and ``PredictionPart.match`` stay flat across
  ``N=10`` vs ``N=100`` unrelated Claims in one generation.
- H14: ``internal_triggers`` caches ``(sequence, generation_root, triggers)`` and validates
  across unrelated Claim generations via ``history.touched_under("triggers/", ...)``
  with 0 ``git_blob_reads`` and flat ``sql_vm_steps`` across ``T=8`` vs ``T=53`` triggers.
- H15: 0 ``INSERT``/``UPDATE``/``DELETE`` SQL statements on 100% idle
  ``NEXT_QUEUE.match+due`` and caught-up ``service_playbill_next``.
"""

from __future__ import annotations

import re
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from cruxible_client.contracts.artifacts import ArtifactIdentity, ArtifactLifecycle, ArtifactPin
from cruxible_client.contracts.captures import (
    COORDINATOR_SELF_SOURCE_CAPTURE_CONTRACT,
    DIRECT_SELF_ASSERTED_CAPTURE_CONTRACT,
    builtin_contract_for_write,
    capture_contract_digest,
    parse_capture_envelope,
)
from cruxible_client.contracts.cas_contracts import BodyAccessContext
from cruxible_client.contracts.claim_evidence_attachments import (
    ClaimEvidenceAttachment,
    claim_evidence_id,
    claim_evidence_path,
    render_claim_evidence,
)
from cruxible_client.contracts.claims import (
    ClaimBacking,
    build_claim_citation,
    claim_artifact_digest,
    claim_path,
    claim_statement_digest,
    parse_claim,
    render_claim,
)
from cruxible_client.contracts.predictions import (
    PredictionEqualityRule,
    PredictionObservationSelector,
)
from cruxible_client.contracts.procedures.windows import (
    CaptureEventSelector,
    CaptureEventWindow,
    TriggerEventReference,
)
from cruxible_client.contracts.projection import AcceptedCoordinate
from cruxible_client.contracts.resolution_contracts import (
    ResolutionContract,
    render_resolution_contract,
    resolution_contract_path,
)
from cruxible_client.contracts.triggers import (
    ActionTarget,
    CadenceSchedule,
    Trigger,
    render_trigger,
    trigger_digest,
    trigger_path,
)
from cruxible_client.contracts.write import WriteRequest
from cruxible_core.consumers.next import (
    NEXT_QUEUE,
    line_inputs,
    line_upgrades,
    predictions,
)
from cruxible_core.consumers.next.evidence import _PART as EVIDENCE_PART
from cruxible_core.consumers.next.evidence import evidence_findings
from cruxible_core.consumers.next.predictions import _PART as PREDICTION_PART
from cruxible_core.consumers.next.predictions import settleable_windows, unbindable_anchors
from cruxible_core.coverage.contracts import CoverageAccessProfile
from cruxible_core.proposals.proposals import ProposalAdmissionRequest
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.service.authoring.documents import service_activate_playbill_proposal
from cruxible_core.service.authoring.write_verbs import service_playbill_write
from cruxible_core.service.discovery.next import NextRequest, service_playbill_next
from cruxible_core.triggers import journal as trigger_journal
from cruxible_core.triggers.journal import internal_triggers
from tests.core_support._knowledge_loop_support import subject_address
from tests.core_support._support import initialize_local
from tests.core_support._write_support import KIND, OWNER, caller, seed_write_surface
from tests.support.internal_triggers import fire_internal_triggers
from tests.test_claims.test_claim_evidence_attachments import _stage_snapshot
from tests.test_evidence.test_slot_verdict_reuse import _rewrite_in_place
from tests.test_indexes.test_resolution_contracts import _accept_tree
from tests.test_procedures.p2b5 import test_served_predictions as served
from tests.test_scale._counters import counting, trace_sqlite

pytestmark = pytest.mark.usefixtures("_traced")

_NOW = datetime(2026, 9, 5, 12, 0, tzinfo=UTC)
_DML_RE = re.compile(r"^\s*(?:INSERT|UPDATE|DELETE|REPLACE)\b", re.IGNORECASE)
_READ = BodyAccessContext(principal_id="scale-test", can_read_body=True)

_ANCHOR_A = builtin_contract_for_write(COORDINATOR_SELF_SOURCE_CAPTURE_CONTRACT, None)
_SELECTOR_A = CaptureEventSelector(
    capture_contract_identity=_ANCHOR_A.identity,
    capture_contract_digest=capture_contract_digest(_ANCHOR_A).tagged,
)
_ANCHOR_B = DIRECT_SELF_ASSERTED_CAPTURE_CONTRACT
_SELECTOR_B = CaptureEventSelector(
    capture_contract_identity=_ANCHOR_B.identity,
    capture_contract_digest=capture_contract_digest(_ANCHOR_B).tagged,
)


@pytest.fixture
def _traced(tmp_path: Path):
    with trace_sqlite(tmp_path):
        yield


def _dml_statements(statements: dict[str, int]) -> dict[str, int]:
    return {sql: steps for sql, steps in statements.items() if _DML_RE.match(sql)}


def _drain_part(instance: PlaybillInstance, part: Any, *, now: datetime) -> None:
    manager = SimpleNamespace(get=lambda _id: instance)
    for _ in range(32):
        part.match(instance, now=now, daemon_id="daemon")
        units = tuple(part.due(instance, now=now))
        if not units:
            return
        for unit in units:
            part.run(manager, "instance", unit, now=now)
    raise AssertionError("part never ran out of due work")


def _drain_next(instance: PlaybillInstance, *, now: datetime) -> None:
    manager = SimpleNamespace(get=lambda _id: instance)
    for _ in range(32):
        NEXT_QUEUE.match(instance, now=now, daemon_id="daemon")
        units = tuple(NEXT_QUEUE.due(instance, now=now))
        if not units:
            return
        for unit in units:
            NEXT_QUEUE.run(manager, "instance", unit, now=now)
    raise AssertionError("NEXT_QUEUE never ran out of due work")


def _land_produced_capture(
    instance: PlaybillInstance,
    *,
    contract_digest: str,
    at: datetime,
    run: str,
    observed_at: str = "2000-01-01T00:00:00Z",
) -> TriggerEventReference:
    from cruxible_client.contracts.procedures.artifacts import procedure_artifact_digest
    from cruxible_core.exhaust.writer import ProcedureExhaustWriter
    from cruxible_core.service.procedures.procedure_runs import (
        PROCEDURE_RUN_FENCING_TOKEN,
        _activate_writer,
        _journal_for_write,
        _stream,
    )
    from tests.test_procedures.test_procedure_run_surface import _actor, _slotless_procedure

    procedure = _slotless_procedure("capture-anchor").procedure
    journal, _ = _journal_for_write(instance)
    stream = _stream(instance)
    partition = f"run:{run}"
    _activate_writer(journal, stream, partition)
    stored = ProcedureExhaustWriter(
        journal=journal, bodies=instance.body_store(), fencing_token=PROCEDURE_RUN_FENCING_TOKEN
    ).append(
        stream=stream,
        partition_id=partition,
        event_kind="produced_capture",
        accepted_coordinate=AcceptedCoordinate.from_internal(instance.accepted_coordinate()),
        procedure_artifact_digest=procedure_artifact_digest(procedure).tagged,
        definition_digest=procedure.definition_digest,
        actor_context=_actor(instance),
        recorded_at=at,
        run_id=f"RUN-{run}",
        payload={
            "tag": "playbill-procedure-produced-capture-v1",
            "capture_contract_digest": contract_digest,
            "observed_at": observed_at,
        },
    )
    return TriggerEventReference(
        run_id=f"RUN-{run}",
        partition_id=partition,
        sequence=stored.record.sequence,
        record_digest=stored.record_digest,
    )


def _accept_event_contracts(
    instance: PlaybillInstance,
    owner: Any,
    capture: Any,
    *,
    specs: list[tuple[str, CaptureEventSelector]],
    timestamp: str = "2026-09-02T12:01:00.000000Z",
    proposal_name: str = "event-batch",
    hypothesis: Any = None,
) -> tuple[Any, list[ResolutionContract]]:
    if hypothesis is None:
        hypothesis = served._accept_payload(
            instance,
            owner,
            served._payload(capture, qualifier="prediction", value="ready"),
            "2026-09-02T12:00:45.000000Z",
        )
    tree = instance.tree_at(instance.accepted_coordinate().git_oid)
    created: list[ResolutionContract] = []
    for name, selector in specs:
        contract = ResolutionContract(
            identity=ArtifactIdentity(kind="ResolutionContract", name=name),
            hypothesis=hypothesis,
            observation=PredictionObservationSelector(
                subject=subject_address("wi-42"),
                predicate=served.PREDICATE,
                qualifier="prediction-outcome",
            ),
            rule=PredictionEqualityRule(),
            window=CaptureEventWindow(event=selector, duration_seconds=3600),
        )
        tree[resolution_contract_path(name)] = render_resolution_contract(contract)
        created.append(contract)
    _accept_tree(instance, owner, tree, timestamp=timestamp, proposal_name=proposal_name)
    return hypothesis, created


# ---------------------------------------------------------------------------
# H6: PredictionPart._captures dispatch scaling & parity
# ---------------------------------------------------------------------------


def _measure_h6(root: Path, count: int) -> dict[str, int]:
    root.mkdir(parents=True, exist_ok=True)
    instance, owner, capture = served._world(root)
    _accept_event_contracts(
        instance,
        owner,
        capture,
        specs=[(f"event-{idx:03d}", _SELECTOR_A) for idx in range(count)],
    )
    _drain_part(instance, PREDICTION_PART, now=served.PREDICTED_AT + timedelta(minutes=2))
    # Land 1 unrelated produced_capture (contract B, watched by 0 of the M contracts).
    _land_produced_capture(
        instance,
        contract_digest=_SELECTOR_B.capture_contract_digest,
        at=served.PREDICTED_AT + timedelta(minutes=5),
        run="unrelated-1",
    )

    write_opens = 0
    orig_open = predictions._STATE.open

    @contextmanager
    def counted_open(inst: Any, *, create: bool = True, timeout: float | None = None):
        nonlocal write_opens
        if create:
            write_opens += 1
        with orig_open(inst, create=create, timeout=timeout) as conn:
            yield conn

    predictions._STATE.open = counted_open  # type: ignore[method-assign]
    try:
        with counting(instance.root) as window:
            PREDICTION_PART.match(
                instance, now=served.PREDICTED_AT + timedelta(minutes=6), daemon_id="daemon"
            )
            manager = SimpleNamespace(get=lambda _id: instance)
            saw_captures = False
            for _ in range(16):
                units = tuple(
                    PREDICTION_PART.due(instance, now=served.PREDICTED_AT + timedelta(minutes=6))
                )
                if not units:
                    break
                assert [u.key for u in units] == ["captures"]
                saw_captures = True
                for unit in units:
                    PREDICTION_PART.run(
                        manager, "instance", unit, now=served.PREDICTED_AT + timedelta(minutes=6)
                    )
            assert saw_captures
    finally:
        predictions._STATE.open = orig_open  # type: ignore[method-assign]

    assert (
        tuple(PREDICTION_PART.due(instance, now=served.PREDICTED_AT + timedelta(minutes=6))) == ()
    )
    assert (
        settleable_windows(instance, evaluation_time=served.PREDICTED_AT + timedelta(days=1)) == ()
    )
    return {
        "sql_statements": int(window.counts["sql_statements"]),
        "sql_vm_steps": int(window.counts["sql_vm_steps"]),
        "write_opens": write_opens,
    }


def test_h6_prediction_captures_flat_on_unrelated_landing(tmp_path: Path) -> None:
    small = _measure_h6(tmp_path / "m10", 10)
    large = _measure_h6(tmp_path / "m100", 100)

    assert small["write_opens"] <= 4 and large["write_opens"] <= 4, (small, large)
    assert large["write_opens"] == small["write_opens"], (small, large)
    assert large["sql_statements"] <= small["sql_statements"] + 10, (small, large)
    assert large["sql_vm_steps"] <= int(small["sql_vm_steps"] * 1.5) + 500, (small, large)


def test_h6_prediction_dispatch_matching_and_backfill_parity(tmp_path: Path) -> None:
    instance, owner, capture = served._world(tmp_path)
    specs = [
        ("match-a-1", _SELECTOR_A),
        ("match-a-2", _SELECTOR_A),
        *[(f"watch-b-{i}", _SELECTOR_B) for i in range(6)],
    ]
    hypothesis, _ = _accept_event_contracts(instance, owner, capture, specs=specs)
    _drain_part(instance, PREDICTION_PART, now=served.PREDICTED_AT + timedelta(minutes=1))

    # 1. Matching landing for selector A binds ONLY match-a-1 and match-a-2.
    ev_a = _land_produced_capture(
        instance,
        contract_digest=_SELECTOR_A.capture_contract_digest,
        at=served.PREDICTED_AT + timedelta(minutes=2),
        run="match-a",
    )
    _drain_part(instance, PREDICTION_PART, now=served.PREDICTED_AT + timedelta(minutes=3))
    owed = settleable_windows(instance, evaluation_time=served.PREDICTED_AT + timedelta(days=1))
    assert sorted((w.contract.identity.name, w.window.event) for w in owed) == [
        ("match-a-1", ev_a),
        ("match-a-2", ev_a),
    ]

    # 2. A newly added contract watching selector A backfills historical ev_a.
    _accept_event_contracts(
        instance,
        owner,
        capture,
        specs=[("match-a-late", _SELECTOR_A)],
        timestamp="2026-09-02T12:04:00.000000Z",
        proposal_name="late-contract",
        hypothesis=hypothesis,
    )
    _drain_part(instance, PREDICTION_PART, now=served.PREDICTED_AT + timedelta(minutes=5))
    owed_after = settleable_windows(
        instance, evaluation_time=served.PREDICTED_AT + timedelta(days=1)
    )
    assert sorted((w.contract.identity.name, w.window.event) for w in owed_after) == [
        ("match-a-1", ev_a),
        ("match-a-2", ev_a),
        ("match-a-late", ev_a),
    ]
    assert unbindable_anchors(instance) == ()


# ---------------------------------------------------------------------------
# H12: EvidencePart unchanged citations on Claim revision + attachments + sweep
# ---------------------------------------------------------------------------


def _submit_and_activate(
    instance: PlaybillInstance,
    updates: dict[str, bytes],
    *,
    name: str,
    timestamp: str,
) -> None:
    head = instance.accepted_coordinate()
    tree = dict(instance.tree_at(head.git_oid))
    tree.update(updates)
    submitted = instance.proposal_service().submit(
        actor=OWNER,
        request=ProposalAdmissionRequest(
            target_ref=f"refs/proposals/owner/{name}",
            proposed_base_oid=head.git_oid,
        ),
        candidate_tree=tree,
        timestamp=timestamp,
    )
    assert submitted.candidate is not None, submitted.evaluation
    service_activate_playbill_proposal(
        instance,
        proposal_id=submitted.admission.proposal_id,
        activated_by=OWNER.actor_id,
    )


def _seed_claim_with_k_citations(
    root: Path, k: int
) -> tuple[PlaybillInstance, str, list[str], tuple[ArtifactPin, ...]]:
    """Create a live Claim with ``k`` inline snapshot Captures and drain EvidencePart."""
    root.mkdir(parents=True, exist_ok=True)
    instance, _ = seed_write_surface(root)
    # Seed k distinct snapshots on separate subjects so each has a valid accepted
    # Capture + CaptureContract + provenance pin in CAS.
    captures: list[str] = []
    pins_by_key: dict[tuple[str, str], ArtifactPin] = {}
    batch_size = 100
    for start in range(0, k, batch_size):
        chunk = range(start, min(start + batch_size, k))
        sources = []
        changes = []
        for idx in chunk:
            src, ev = _stage_snapshot(
                instance,
                source_id=f"snap.ev{idx:03d}",
                payload=f"snapshot payload {idx:03d}\n".encode(),
            )
            sources.append(src)
            changes.append(
                {
                    "op": "set",
                    "subject": f"{KIND}/seed-{idx:03d}",
                    "field": "status",
                    "value": "ready",
                    "evidence": ev,
                }
            )
        outcome = service_playbill_write(
            instance,
            request=WriteRequest.model_validate(
                {
                    "because": f"Seed snapshots {start}..{start + len(changes) - 1}.",
                    "sources": sources,
                    "changes": changes,
                    "full_ids": True,
                }
            ),
            caller=caller(),
        )
        assert outcome.status == "accepted", outcome
        head = instance.accepted_coordinate()
        for change in outcome.changes:
            assert change.claim is not None
            raw = instance.blob_at(head.git_oid, claim_path(change.claim))
            assert raw is not None
            claim = parse_claim(raw, path=claim_path(change.claim))
            captures.append(claim.backing.capture_digests[0])
            for pin in claim.pins:
                if pin.role in {"capture-contract", "provider", "procedure", "line"}:
                    pins_by_key[(pin.role, pin.target.qualified)] = pin

    # Create target Claim with first snapshot, then revise it once to carry all K inline citations.
    src_base, ev_base = _stage_snapshot(instance, source_id="snap.target", payload=b"target base\n")
    base_out = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Seed target Claim.",
                "sources": [src_base],
                "changes": [
                    {
                        "op": "set",
                        "subject": f"{KIND}/target",
                        "field": "status",
                        "value": "ready",
                        "evidence": ev_base,
                    }
                ],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert base_out.status == "accepted"
    target_claim_id = base_out.changes[0].claim
    assert target_claim_id is not None

    head = instance.accepted_coordinate()
    base_raw = instance.blob_at(head.git_oid, claim_path(target_claim_id))
    assert base_raw is not None
    base_claim = parse_claim(base_raw, path=claim_path(target_claim_id))
    citations = sorted(
        (
            *base_claim.backing.citations,
            *[
                build_claim_citation(
                    base_claim.identity,
                    capture_digest=cap,
                    role="evidence",
                    origin="independent",
                )
                for cap in captures
            ],
        ),
        key=lambda c: c.citation_id,
    )
    all_pins = {(pin.role, pin.target.qualified): pin for pin in base_claim.pins}
    all_pins.update(pins_by_key)
    revised_with_k = base_claim.model_copy(
        update={
            "backing": ClaimBacking(
                referent_context=base_claim.backing.referent_context,
                capture_digests=tuple(sorted({c.capture_digest for c in citations})),
                citations=tuple(citations),
            ),
            "pins": tuple(
                sorted(
                    all_pins.values(),
                    key=lambda p: (p.role, p.target.qualified, p.artifact_digest),
                )
            ),
            "lifecycle": ArtifactLifecycle(
                state="live",
                predecessor_digest=claim_artifact_digest(base_claim).tagged,
            ),
        }
    )
    _submit_and_activate(
        instance,
        {claim_path(target_claim_id): render_claim(revised_with_k)},
        name=f"attach-k-{k}",
        timestamp="2026-09-05T11:55:00.000000Z",
    )

    _drain_part(instance, EVIDENCE_PART, now=_NOW)
    return instance, target_claim_id, captures, tuple(pins_by_key.values())


def _measure_h12(root: Path, k: int) -> dict[str, int]:
    instance, target_claim_id, _captures, _pins = _seed_claim_with_k_citations(root, k)
    # Seed 1 brand-new snapshot Capture to add on Claim revision.
    src_new, ev_new = _stage_snapshot(instance, source_id="snap.added", payload=b"added citation\n")
    seed_new = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Seed one additional Capture.",
                "sources": [src_new],
                "changes": [
                    {
                        "op": "set",
                        "subject": f"{KIND}/extra-cap",
                        "field": "status",
                        "value": "ready",
                        "evidence": ev_new,
                    }
                ],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert seed_new.status == "accepted"
    extra_claim_id = seed_new.changes[0].claim
    assert extra_claim_id is not None
    head = instance.accepted_coordinate()
    extra_raw = instance.blob_at(head.git_oid, claim_path(extra_claim_id))
    assert extra_raw is not None
    extra_claim = parse_claim(extra_raw, path=claim_path(extra_claim_id))
    new_cap_digest = extra_claim.backing.capture_digests[0]
    new_pins = tuple(
        pin
        for pin in extra_claim.pins
        if pin.role in {"capture-contract", "provider", "procedure", "line"}
    )
    _drain_part(instance, EVIDENCE_PART, now=_NOW + timedelta(minutes=1))

    # Revise target Claim: value v1 -> v2, keeping all K existing citations + 1 new citation.
    head = instance.accepted_coordinate()
    cur_raw = instance.blob_at(head.git_oid, claim_path(target_claim_id))
    assert cur_raw is not None
    cur_claim = parse_claim(cur_raw, path=claim_path(target_claim_id))
    all_pins = {(pin.role, pin.target.qualified): pin for pin in cur_claim.pins}
    for pin in new_pins:
        all_pins[(pin.role, pin.target.qualified)] = pin
    new_citations = sorted(
        (
            *cur_claim.backing.citations,
            build_claim_citation(
                cur_claim.identity,
                capture_digest=new_cap_digest,
                role="evidence",
                origin="independent",
            ),
        ),
        key=lambda c: c.citation_id,
    )
    revised = cur_claim.model_copy(
        update={
            "statement": cur_claim.statement.model_copy(
                update={"object": cur_claim.statement.object.model_copy(update={"value": "done"})}
            ),
            "backing": ClaimBacking(
                referent_context=cur_claim.backing.referent_context,
                capture_digests=tuple(sorted({c.capture_digest for c in new_citations})),
                citations=tuple(new_citations),
            ),
            "pins": tuple(
                sorted(
                    all_pins.values(),
                    key=lambda p: (p.role, p.target.qualified, p.artifact_digest),
                )
            ),
            "lifecycle": ArtifactLifecycle(
                state="live",
                predecessor_digest=claim_artifact_digest(cur_claim).tagged,
            ),
        }
    )
    _submit_and_activate(
        instance,
        {claim_path(target_claim_id): render_claim(revised)},
        name=f"revise-k-{k}",
        timestamp="2026-09-05T11:58:00.000000Z",
    )

    with counting(instance.root) as window:
        _drain_part(instance, EVIDENCE_PART, now=_NOW + timedelta(minutes=2))

    assert evidence_findings(instance) == ()
    return {
        "cas_body_reads": int(window.counts["cas_body_reads"]),
        "sql_vm_steps": int(window.counts["sql_vm_steps"]),
        "projection_binds": int(window.counts["projection_binds"]),
    }


def test_h12_evidence_part_skips_unchanged_citations_on_claim_revision(tmp_path: Path) -> None:
    small = _measure_h12(tmp_path / "k4", 4)
    large = _measure_h12(tmp_path / "k40", 40)

    # 1 new Capture => exactly 2 CAS reads (1 envelope via read_availability + 1 body):
    # strictly verifying the newly added digest was actually read (never 0) and unchanged
    # citations were skipped across K=4 vs K=40.
    assert small["cas_body_reads"] == 2, small
    assert large["cas_body_reads"] == 2, (small, large)
    assert large["sql_vm_steps"] <= int(small["sql_vm_steps"] * 1.5) + 500, (small, large)


def test_h6_unsubscribed_unavailable_capture_backfill_cold_parity(tmp_path: Path) -> None:
    """R1 #2: 0 subscribers must not eagerly project unavailable landings into unattributed."""

    from cruxible_core.service.procedures.procedure_runs import _journal, _stream

    instance, owner, capture = served._world(tmp_path)
    # 1. Drain with 0 event contracts.
    _drain_part(instance, PREDICTION_PART, now=served.PREDICTED_AT)

    # 2. Land a Capture matching _SELECTOR_A, then make its payload unavailable.
    ev_a = _land_produced_capture(
        instance,
        contract_digest=_SELECTOR_A.capture_contract_digest,
        at=served.PREDICTED_AT + timedelta(minutes=2),
        run="unsubscribed-unavailable",
    )
    journal, _ = _journal(instance)
    (stored,) = journal.select_records(
        _stream(instance), partition_id=ev_a.partition_id, first_sequence=ev_a.sequence
    )
    payload_path = instance.body_store()._path(stored.record.payload_digest)
    original_payload = payload_path.read_bytes()
    payload_path.unlink()

    # 3. With 0 event contracts, match + due must not eagerly project the unavailable record.
    PREDICTION_PART.match(
        instance, now=served.PREDICTED_AT + timedelta(minutes=3), daemon_id="daemon"
    )
    assert (
        tuple(PREDICTION_PART.due(instance, now=served.PREDICTED_AT + timedelta(minutes=3))) == ()
    )

    # 4. Restore the payload, then add the first matching event contract and drain.
    payload_path.write_bytes(original_payload)
    _accept_event_contracts(
        instance,
        owner,
        capture,
        specs=[("first-subscriber", _SELECTOR_A)],
        timestamp="2026-09-02T12:04:00.000000Z",
        proposal_name="first-subscriber",
    )
    _drain_part(instance, PREDICTION_PART, now=served.PREDICTED_AT + timedelta(minutes=5))
    incremental = settleable_windows(
        instance, evaluation_time=served.PREDICTED_AT + timedelta(days=1)
    )
    assert [(w.contract.identity.name, w.window.event) for w in incremental] == [
        ("first-subscriber", ev_a)
    ]

    # 5. Cold rebuild parity: deleting both predictions state and journal index matches exactly.
    predictions._STATE.path(instance).unlink(missing_ok=True)
    journal.index.path.unlink(missing_ok=True)
    _drain_part(instance, PREDICTION_PART, now=served.PREDICTED_AT + timedelta(minutes=6))
    cold = settleable_windows(instance, evaluation_time=served.PREDICTED_AT + timedelta(days=1))
    assert [(w.contract.identity.name, w.window.event) for w in cold] == [
        (w.contract.identity.name, w.window.event) for w in incremental
    ]


def test_h12_read_availability_propagates_landing_log_cas_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R1 #3: operational CasError from landings.note must propagate, not return 'corrupt'."""

    from cruxible_client.contracts.errors import CasError
    from cruxible_core.storage.landing_log import LandingLog

    instance, _target_claim_id, captures, _pins = _seed_claim_with_k_citations(tmp_path, 2)
    store = instance.body_store()
    valid_digest = captures[0]

    def fail_note(*_args: Any, **_kwargs: Any) -> bool:
        raise CasError("landing log header missing")

    monkeypatch.setattr(LandingLog, "note", fail_note)
    with pytest.raises(CasError, match="landing log header missing"):
        store.read_availability(valid_digest, access=_READ)

    # Through EvidencePart._check, operational failure propagates and writes no false finding.
    with pytest.raises(CasError, match="landing log header missing"):
        EVIDENCE_PART._check(instance, [valid_digest], now=_NOW + timedelta(minutes=5))
    assert evidence_findings(instance) == ()


def test_h12_value_only_revision_clears_repaired_stale_negative_finding(tmp_path: Path) -> None:
    """R1 #4: repairing a negative citation + value-only Claim revision clears stale finding."""

    instance, target_claim_id, captures, _pins = _seed_claim_with_k_citations(tmp_path, 4)
    store = instance.body_store()
    target_cap = captures[0]
    env_path = store._path(target_cap)
    original_env = env_path.read_bytes()

    # 1. Record a missing finding via daily sweep.
    env_path.unlink()
    sweep_at = _NOW + timedelta(days=1, minutes=5)
    fire_internal_triggers(instance, now=sweep_at)
    _drain_part(instance, EVIDENCE_PART, now=sweep_at)
    assert {(f.capture_digest, f.part, f.state) for f in evidence_findings(instance)} == {
        (target_cap, "envelope", "missing")
    }

    # 2. Repair the missing envelope on disk, then submit a value-only Claim revision
    #    (all citations unchanged).
    env_path.write_bytes(original_env)
    head = instance.accepted_coordinate()
    cur_claim = parse_claim(
        instance.blob_at(head.git_oid, claim_path(target_claim_id)) or b"",
        path=claim_path(target_claim_id),
    )
    rev_claim = cur_claim.model_copy(
        update={
            "statement": cur_claim.statement.model_copy(
                update={"object": cur_claim.statement.object.model_copy(update={"value": "done"})}
            ),
            "lifecycle": ArtifactLifecycle(
                state="live",
                predecessor_digest=claim_artifact_digest(cur_claim).tagged,
            ),
        }
    )
    _submit_and_activate(
        instance,
        {claim_path(target_claim_id): render_claim(rev_claim)},
        name="revise-after-repair",
        timestamp="2026-09-06T12:10:00.000000Z",
    )

    # 3. Draining EvidencePart (without waiting for another sweep) re-verifies ONLY the
    #    1 previously negative Capture (2 CAS reads: envelope + body) and clears the finding.
    with counting(instance.root) as window:
        _drain_part(instance, EVIDENCE_PART, now=sweep_at + timedelta(minutes=10))
    assert evidence_findings(instance) == ()
    assert window.counts["cas_body_reads"] == 2, window.counts


def test_h12_healthy_claim_attachment_o1_with_unrelated_negative_finding(tmp_path: Path) -> None:
    """R2 #2: healthy Claim attachment stays O(1) with unrelated negative findings."""

    from cruxible_core.consumers.next import evidence

    def _measure_with_unrelated_finding(root: Path, k: int) -> dict[str, int]:
        instance, target_claim_id, _captures, _pins = _seed_claim_with_k_citations(root, k)

        # 1. Seed an UNRELATED Claim with a Capture that will become a negative finding.
        src_bad, ev_bad = _stage_snapshot(
            instance, source_id="snap.unrelated-bad", payload=b"unrelated bad bytes\n"
        )
        out_bad = service_playbill_write(
            instance,
            request=WriteRequest.model_validate(
                {
                    "because": "Seed unrelated Claim for negative finding.",
                    "sources": [src_bad],
                    "changes": [
                        {
                            "op": "set",
                            "subject": f"{KIND}/unrelated-bad",
                            "field": "status",
                            "value": "ready",
                            "evidence": ev_bad,
                        }
                    ],
                    "full_ids": True,
                }
            ),
            caller=caller(),
        )
        assert out_bad.status == "accepted"
        bad_claim_id = out_bad.changes[0].claim
        assert bad_claim_id is not None
        head = instance.accepted_coordinate()
        bad_claim = parse_claim(
            instance.blob_at(head.git_oid, claim_path(bad_claim_id)) or b"",
            path=claim_path(bad_claim_id),
        )
        bad_cap = bad_claim.backing.capture_digests[0]
        _drain_part(instance, EVIDENCE_PART, now=_NOW + timedelta(minutes=1))

        # Unlink the unrelated Capture's envelope and sweep so findings & finding_owners hold it.
        instance.body_store()._path(bad_cap).unlink()
        sweep_at = _NOW + timedelta(days=1, minutes=5)
        fire_internal_triggers(instance, now=sweep_at)
        _drain_part(instance, EVIDENCE_PART, now=sweep_at)
        assert {(f.capture_digest, f.part, f.state) for f in evidence_findings(instance)} == {
            (bad_cap, "envelope", "missing")
        }
        with evidence._STATE.open(instance, create=False) as conn:
            assert conn is not None
            assert conn.execute(
                "SELECT owner_kind,owner_id,capture_digest FROM finding_owners"
            ).fetchall() == [("Claim", bad_claim.identity.qualified, bad_cap)]

        # 2. Seed 1 new healthy Capture and attach it via ClaimEvidenceAttachment to the
        #    healthy K-citation target Claim (while the unrelated negative finding exists).
        src_new, ev_new = _stage_snapshot(
            instance, source_id="snap.healthy-att", payload=b"healthy attachment bytes\n"
        )
        out_new = service_playbill_write(
            instance,
            request=WriteRequest.model_validate(
                {
                    "because": "Seed healthy Capture for attachment.",
                    "sources": [src_new],
                    "changes": [
                        {
                            "op": "set",
                            "subject": f"{KIND}/healthy-holder",
                            "field": "status",
                            "value": "ready",
                            "evidence": ev_new,
                        }
                    ],
                    "full_ids": True,
                }
            ),
            caller=caller(),
        )
        assert out_new.status == "accepted"
        holder_id = out_new.changes[0].claim
        assert holder_id is not None
        head = instance.accepted_coordinate()
        holder_claim = parse_claim(
            instance.blob_at(head.git_oid, claim_path(holder_id)) or b"",
            path=claim_path(holder_id),
        )
        att_cap = holder_claim.backing.capture_digests[0]
        att_pins = tuple(
            pin
            for pin in holder_claim.pins
            if pin.role in {"capture-contract", "provider", "procedure", "line"}
        )
        _drain_part(instance, EVIDENCE_PART, now=sweep_at + timedelta(minutes=1))

        target_claim = parse_claim(
            instance.blob_at(head.git_oid, claim_path(target_claim_id)) or b"",
            path=claim_path(target_claim_id),
        )
        cit = build_claim_citation(
            target_claim.identity, capture_digest=att_cap, role="evidence", origin="independent"
        )
        t_digest = claim_artifact_digest(target_claim).tagged
        t_stmt = claim_statement_digest(target_claim.statement).tagged
        cev_name = claim_evidence_id(
            target_claim.identity,
            claim_artifact_digest=t_digest,
            claim_statement_digest=t_stmt,
            citations=(cit,),
        )
        attachment = ClaimEvidenceAttachment(
            identity=ArtifactIdentity(kind="ClaimEvidence", name=cev_name),
            claim=target_claim.identity,
            claim_artifact_digest=t_digest,
            claim_statement_digest=t_stmt,
            backing=ClaimBacking(
                referent_context=target_claim.backing.referent_context,
                capture_digests=(att_cap,),
                citations=(cit,),
            ),
            pins=tuple(
                sorted(att_pins, key=lambda p: (p.role, p.target.qualified, p.artifact_digest))
            ),
        )
        _submit_and_activate(
            instance,
            {claim_evidence_path(cev_name): render_claim_evidence(attachment)},
            name=f"attach-healthy-{k}",
            timestamp="2026-09-06T12:15:00.000000Z",
        )

        # 3. Measure EvidencePart drain: must stay strictly O(1) on Evidence DB & Citation DB!
        with counting(instance.root) as window:
            _drain_part(instance, EVIDENCE_PART, now=sweep_at + timedelta(minutes=2))

        # Unrelated finding must remain untouched.
        assert {(f.capture_digest, f.part, f.state) for f in evidence_findings(instance)} == {
            (bad_cap, "envelope", "missing")
        }

        evidence_vm = 0
        citation_vm = 0
        for stmt, steps in window.statements.items():
            source = window.sources.get(stmt)
            db_path = "" if source is None else str(source[1])
            if "next/evidence/state.sqlite3" in db_path:
                evidence_vm += int(steps)
            elif "citation_uses" in stmt or (
                "/projections/" in db_path and "history" not in db_path
            ):
                citation_vm += int(steps)

        return {
            "cas_body_reads": int(window.counts["cas_body_reads"]),
            "projection_binds": int(window.counts["projection_binds"]),
            "evidence_vm_steps": evidence_vm,
            "citation_vm_steps": citation_vm,
            "total_vm_steps": int(window.counts["sql_vm_steps"]),
        }

    m4 = _measure_with_unrelated_finding(tmp_path / "k4", 4)
    m40 = _measure_with_unrelated_finding(tmp_path / "k40", 40)
    m400 = _measure_with_unrelated_finding(tmp_path / "k400", 400)

    for sample in (m4, m40, m400):
        assert sample["cas_body_reads"] == 2, (m4, m40, m400)
        assert sample["projection_binds"] == 0, (m4, m40, m400)
        assert sample["evidence_vm_steps"] > 0, (m4, m40, m400)
        assert sample["citation_vm_steps"] == 0, (m4, m40, m400)
    assert m400["evidence_vm_steps"] <= int(m4["evidence_vm_steps"] * 1.3) + 40, (m4, m40, m400)
    assert m400["total_vm_steps"] <= int(m4["total_vm_steps"] * 1.3) + 100, (m4, m40, m400)


def test_h12_evidence_part_attachment_and_sweep_damage_recovery_parity(tmp_path: Path) -> None:
    instance, target_claim_id, captures, _pins = _seed_claim_with_k_citations(tmp_path, 4)

    # 1. Seed a new Capture and attach it via ClaimEvidenceAttachment.
    src_att, ev_att = _stage_snapshot(instance, source_id="snap.att", payload=b"attached bytes\n")
    out_att = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Seed Capture for attachment.",
                "sources": [src_att],
                "changes": [
                    {
                        "op": "set",
                        "subject": f"{KIND}/att-holder",
                        "field": "status",
                        "value": "ready",
                        "evidence": ev_att,
                    }
                ],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert out_att.status == "accepted"
    holder_id = out_att.changes[0].claim
    assert holder_id is not None
    head = instance.accepted_coordinate()
    holder_claim = parse_claim(
        instance.blob_at(head.git_oid, claim_path(holder_id)) or b"", path=claim_path(holder_id)
    )
    att_cap = holder_claim.backing.capture_digests[0]
    att_pins = tuple(
        pin
        for pin in holder_claim.pins
        if pin.role in {"capture-contract", "provider", "procedure", "line"}
    )
    _drain_part(instance, EVIDENCE_PART, now=_NOW + timedelta(minutes=1))

    target_claim = parse_claim(
        instance.blob_at(head.git_oid, claim_path(target_claim_id)) or b"",
        path=claim_path(target_claim_id),
    )
    cit = build_claim_citation(
        target_claim.identity, capture_digest=att_cap, role="evidence", origin="independent"
    )
    t_digest = claim_artifact_digest(target_claim).tagged
    t_stmt = claim_statement_digest(target_claim.statement).tagged
    cev_name = claim_evidence_id(
        target_claim.identity,
        claim_artifact_digest=t_digest,
        claim_statement_digest=t_stmt,
        citations=(cit,),
    )
    attachment = ClaimEvidenceAttachment(
        identity=ArtifactIdentity(kind="ClaimEvidence", name=cev_name),
        claim=target_claim.identity,
        claim_artifact_digest=t_digest,
        claim_statement_digest=t_stmt,
        backing=ClaimBacking(
            referent_context=target_claim.backing.referent_context,
            capture_digests=(att_cap,),
            citations=(cit,),
        ),
        pins=tuple(sorted(att_pins, key=lambda p: (p.role, p.target.qualified, p.artifact_digest))),
    )
    _submit_and_activate(
        instance,
        {claim_evidence_path(cev_name): render_claim_evidence(attachment)},
        name="attach-evidence",
        timestamp="2026-09-05T11:57:00.000000Z",
    )

    # Newly attached Capture is checked once immediately (<= 2 CAS reads: envelope + body).
    with counting(instance.root) as att_window:
        _drain_part(instance, EVIDENCE_PART, now=_NOW + timedelta(minutes=2))
    assert att_window.counts["cas_body_reads"] <= 2, att_window.counts

    # Revising the Claim without adding citations does NOT re-hash attached or unchanged Captures.
    head = instance.accepted_coordinate()
    cur_claim = parse_claim(
        instance.blob_at(head.git_oid, claim_path(target_claim_id)) or b"",
        path=claim_path(target_claim_id),
    )
    rev_claim = cur_claim.model_copy(
        update={
            "statement": cur_claim.statement.model_copy(
                update={
                    "object": cur_claim.statement.object.model_copy(update={"value": "blocked"})
                }
            ),
            "lifecycle": ArtifactLifecycle(
                state="live",
                predecessor_digest=claim_artifact_digest(cur_claim).tagged,
            ),
        }
    )
    _submit_and_activate(
        instance,
        {claim_path(target_claim_id): render_claim(rev_claim)},
        name="revise-value-only",
        timestamp="2026-09-05T11:59:00.000000Z",
    )
    with counting(instance.root) as rev_window:
        _drain_part(instance, EVIDENCE_PART, now=_NOW + timedelta(minutes=3))
    assert rev_window.counts["cas_body_reads"] == 0, rev_window.counts

    # 2. Daily evidence.sweep still catches in-place envelope bit-rot
    #    (keep_mtime=True) and clears the finding once restored.
    store = instance.body_store()
    rotten_cap = captures[0]
    env_path = store._path(rotten_cap)
    original_env = env_path.read_bytes()
    envelope = parse_capture_envelope(original_env)
    assert envelope.commitment.materialization == "cas"
    body_path = store._path(envelope.commitment.digest)
    original_body = body_path.read_bytes()

    _rewrite_in_place(env_path, keep_mtime=True)
    sweep_1 = _NOW + timedelta(days=1, minutes=5)
    fire_internal_triggers(instance, now=sweep_1)
    _drain_part(instance, EVIDENCE_PART, now=sweep_1)
    assert {(f.capture_digest, f.part, f.state) for f in evidence_findings(instance)} == {
        (rotten_cap, "envelope", "corrupt")
    }

    env_path.write_bytes(original_env)
    sweep_2 = _NOW + timedelta(days=2, minutes=5)
    fire_internal_triggers(instance, now=sweep_2)
    _drain_part(instance, EVIDENCE_PART, now=sweep_2)
    assert evidence_findings(instance) == ()

    # Body bit-rot + recovery parity.
    _rewrite_in_place(body_path, keep_mtime=True)
    sweep_3 = _NOW + timedelta(days=3, minutes=5)
    fire_internal_triggers(instance, now=sweep_3)
    _drain_part(instance, EVIDENCE_PART, now=sweep_3)
    assert {(f.capture_digest, f.part, f.state) for f in evidence_findings(instance)} == {
        (rotten_cap, "body", "corrupt")
    }

    body_path.write_bytes(original_body)
    sweep_4 = _NOW + timedelta(days=4, minutes=5)
    fire_internal_triggers(instance, now=sweep_4)
    _drain_part(instance, EVIDENCE_PART, now=sweep_4)
    assert evidence_findings(instance) == ()


# ---------------------------------------------------------------------------
# H13: Bulk generation versions_at_under in line_upgrades / line_inputs / predictions
# ---------------------------------------------------------------------------


def _measure_h13(root: Path, n_claims: int) -> dict[str, int]:
    root.mkdir(parents=True, exist_ok=True)
    instance, _ = seed_write_surface(root)
    # Catch all 3 parts up before the bulk generation.
    line_upgrades.catch_up(instance)
    line_inputs.catch_up(instance)
    _drain_part(instance, PREDICTION_PART, now=_NOW)

    # Accept N Claims in ONE single bulk generation.
    outcome = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": f"Bulk generation with {n_claims} unrelated Claims.",
                "changes": [
                    {
                        "op": "set",
                        "subject": f"{KIND}/bulk-{idx:03d}",
                        "field": "status",
                        "value": "ready",
                    }
                    for idx in range(n_claims)
                ],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert outcome.status == "accepted", outcome

    with counting(instance.root) as w_up:
        line_upgrades.catch_up(instance)
    with counting(instance.root) as w_in:
        line_inputs.catch_up(instance)
    with counting(instance.root) as w_pr:
        PREDICTION_PART.match(instance, now=_NOW + timedelta(minutes=1), daemon_id="daemon")

    return {
        "line_upgrades_vm": int(w_up.counts["sql_vm_steps"]),
        "line_inputs_vm": int(w_in.counts["sql_vm_steps"]),
        "predictions_vm": int(w_pr.counts["sql_vm_steps"]),
    }


def test_h13_bulk_claim_generation_flat_in_unrelated_parts(tmp_path: Path) -> None:
    small = _measure_h13(tmp_path / "n10", 10)
    large = _measure_h13(tmp_path / "n100", 100)

    for key in ("line_upgrades_vm", "line_inputs_vm", "predictions_vm"):
        assert large[key] <= int(small[key] * 1.5) + 300, (key, small, large)


def test_h13_versions_at_under_oracle_parity(tmp_path: Path) -> None:
    instance, owner, capture = served._world(tmp_path)
    _accept_event_contracts(
        instance,
        owner,
        capture,
        specs=[("parity-rc", _SELECTOR_A)],
    )
    with instance.accepted_history_reader() as history:
        for seq in range(history.sequence + 1):
            all_versions = history.versions_at(seq)
            for prefixes in (
                ("lines/",),
                ("lines/", "runbooks/", "sources/"),
                ("resolution-contracts/",),
                ("claims/", "claim-evidence/"),
                ("triggers/",),
                ("claims/", "claims/"),
                (),
            ):
                expected = tuple(v for v in all_versions if v.path.startswith(prefixes))
                actual = history.versions_at_under(seq, prefixes)
                assert actual == expected, (seq, prefixes, actual, expected)


# ---------------------------------------------------------------------------
# H14: internal_triggers cache validation across unrelated Claim generations
# ---------------------------------------------------------------------------


def _action_trigger(name: str, *, interval_seconds: int = 3600) -> Trigger:
    return Trigger(
        identity=ArtifactIdentity(kind="Trigger", name=name),
        target=ActionTarget(action="evidence.sweep"),
        schedule=CadenceSchedule(interval_seconds=interval_seconds),
        lifecycle=ArtifactLifecycle(state="live"),
    )


def _measure_h14(root: Path, extra_triggers: int) -> dict[str, int]:
    root.mkdir(parents=True, exist_ok=True)
    instance, owner = seed_write_surface(root)
    tree = instance.tree_at(instance.accepted_coordinate().git_oid)
    for idx in range(extra_triggers):
        trig = _action_trigger(f"extra-sweep-{idx:03d}", interval_seconds=3600 + idx)
        tree[trigger_path(trig.identity.name)] = render_trigger(trig)
    _accept_tree(
        instance,
        owner,
        tree,
        timestamp="2026-09-02T12:00:00.000000Z",
        proposal_name="seed-triggers",
    )

    trigger_journal._TRIGGERS.clear()
    warmed = internal_triggers(instance)
    assert len(warmed) == 3 + extra_triggers

    # Accept 1 unrelated Claim write (moves generation_root, does not touch triggers/).
    outcome = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "One unrelated Claim write.",
                "changes": [
                    {
                        "op": "set",
                        "subject": f"{KIND}/wi-unrelated",
                        "field": "status",
                        "value": "ready",
                    }
                ],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert outcome.status == "accepted"

    with counting(instance.root) as window:
        cached_result = internal_triggers(instance)

    # Oracle parity against cold uncached read.
    trigger_journal._TRIGGERS.clear()
    oracle = internal_triggers(instance)
    assert cached_result == oracle

    return {
        "git_blob_reads": int(window.counts["git_blob_reads"]),
        "projection_binds": int(window.counts["projection_binds"]),
        "sql_vm_steps": int(window.counts["sql_vm_steps"]),
    }


def test_h14_internal_triggers_cache_flat_across_trigger_population(tmp_path: Path) -> None:
    small = _measure_h14(tmp_path / "t8", 5)  # 3 default + 5 = 8 live triggers
    large = _measure_h14(tmp_path / "t53", 50)  # 3 default + 50 = 53 live triggers

    assert small["git_blob_reads"] == 0 and large["git_blob_reads"] == 0, (small, large)
    assert small["projection_binds"] == 0 and large["projection_binds"] == 0, (small, large)
    assert large["sql_vm_steps"] <= int(small["sql_vm_steps"] * 1.5) + 200, (small, large)


def test_h14_internal_triggers_invalidation_on_add_retire_and_reset(tmp_path: Path) -> None:
    inst_dir = tmp_path / "resettable"
    inst_dir.mkdir(parents=True, exist_ok=True)
    instance, owner = initialize_local(inst_dir)
    trigger_journal._TRIGGERS.clear()
    initial = {t.trigger for t in internal_triggers(instance)}
    assert "Trigger:extra-hourly" not in initial

    # Add a Trigger -> cache invalidates immediately.
    added = _action_trigger("extra-hourly", interval_seconds=1800)
    tree = instance.tree_at(instance.accepted_coordinate().git_oid)
    tree[trigger_path("extra-hourly")] = render_trigger(added)
    _accept_tree(
        instance,
        owner,
        tree,
        timestamp="2026-09-02T12:01:00.000000Z",
        proposal_name="add-trigger",
    )
    after_add = {t.trigger for t in internal_triggers(instance)}
    assert "Trigger:extra-hourly" in after_add

    # Retire the Trigger -> cache invalidates immediately.
    retired = added.model_copy(
        update={
            "lifecycle": ArtifactLifecycle(
                state="retired",
                predecessor_digest=trigger_digest(added).tagged,
            )
        }
    )
    tree = instance.tree_at(instance.accepted_coordinate().git_oid)
    tree[trigger_path("extra-hourly")] = render_trigger(retired)
    _accept_tree(
        instance,
        owner,
        tree,
        timestamp="2026-09-02T12:02:00.000000Z",
        proposal_name="retire-trigger",
    )
    after_retire = {t.trigger for t in internal_triggers(instance)}
    assert "Trigger:extra-hourly" not in after_retire

    # Reset: recreate a brand-new instance at the exact same root path (non-monotonic seq).
    import shutil

    shutil.rmtree(inst_dir)
    inst_dir.mkdir(parents=True, exist_ok=True)
    rebuilt, owner2 = initialize_local(inst_dir)
    added2 = _action_trigger("rebuilt-only", interval_seconds=900)
    tree2 = rebuilt.tree_at(rebuilt.accepted_coordinate().git_oid)
    tree2[trigger_path("rebuilt-only")] = render_trigger(added2)
    _accept_tree(
        rebuilt,
        owner2,
        tree2,
        timestamp="2026-09-02T12:05:00.000000Z",
        proposal_name="rebuilt-add",
    )
    after_reset = {t.trigger for t in internal_triggers(rebuilt)}
    assert "Trigger:rebuilt-only" in after_reset and "Trigger:extra-hourly" not in after_reset


# ---------------------------------------------------------------------------
# H15: Zero DML statements on idle NEXT_QUEUE.match+due & caught-up next read
# ---------------------------------------------------------------------------


def test_h15_zero_dml_on_idle_match_due_and_caught_up_next_read(tmp_path: Path) -> None:
    instance, _ = seed_write_surface(tmp_path)
    out = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Seed one Claim for idle-write check.",
                "changes": [
                    {
                        "op": "set",
                        "subject": f"{KIND}/idle-1",
                        "field": "status",
                        "value": "ready",
                    }
                ],
                "full_ids": True,
            }
        ),
        caller=caller(),
    )
    assert out.status == "accepted"

    # Warm & drain every next part + run one caught-up service_playbill_next.
    _drain_next(instance, now=_NOW)
    _drain_next(instance, now=_NOW)
    req = NextRequest(
        access_profile=CoverageAccessProfile(profile_id="workspace-reader"),
        evaluation_time=_NOW + timedelta(seconds=1),
    )
    service_playbill_next(instance, request=req, caller_principal_id=OWNER.actor_id)
    # Second warm call ensures any one-time lazy cursor initialization has completed.
    service_playbill_next(instance, request=req, caller_principal_id=OWNER.actor_id)

    # 1. Measure 100% idle NEXT_QUEUE.match + NEXT_QUEUE.due.
    with counting(instance.root) as idle_window:
        NEXT_QUEUE.match(instance, now=_NOW + timedelta(seconds=2), daemon_id="daemon")
        due_units = tuple(NEXT_QUEUE.due(instance, now=_NOW + timedelta(seconds=2)))
    assert due_units == ()
    idle_dml = _dml_statements(idle_window.statements)
    assert idle_dml == {}, f"Unexpected DML on idle NEXT_QUEUE.match+due: {idle_dml}"

    # 2. Measure caught-up service_playbill_next.
    with counting(instance.root) as next_window:
        service_playbill_next(
            instance,
            request=NextRequest(
                access_profile=CoverageAccessProfile(profile_id="workspace-reader"),
                evaluation_time=_NOW + timedelta(seconds=2),
            ),
            caller_principal_id=OWNER.actor_id,
        )
    next_dml = _dml_statements(next_window.statements)
    assert next_dml == {}, f"Unexpected DML on caught-up service_playbill_next: {next_dml}"


def test_h14_recreated_instance_identical_trigger_bytes_refreshes_accepted_at(
    tmp_path: Path,
) -> None:
    """R1 #6a: recreating at the same root with identical Trigger bytes uses the new timestamp."""

    import shutil

    from cruxible_client.contracts.triggers import AcceptedTrigger
    from cruxible_core.service.procedures.procedure_runs import trigger_accepted_at

    inst_dir = tmp_path / "same-root-trigger"
    inst_dir.mkdir(parents=True, exist_ok=True)
    trig = _action_trigger("identical-bytes-trigger", interval_seconds=1800)
    trig_bytes = render_trigger(trig)
    accepted_trig = AcceptedTrigger(
        path=trigger_path(trig.identity.name),
        trigger=trig,
        artifact_digest=trigger_digest(trig).tagged,
    )

    # Instance 1: accept Trigger at t1.
    inst1, owner1 = initialize_local(inst_dir)
    tree1 = inst1.tree_at(inst1.accepted_coordinate().git_oid)
    tree1[trigger_path(trig.identity.name)] = trig_bytes
    _accept_tree(
        inst1,
        owner1,
        tree1,
        timestamp="2026-09-02T12:01:00.000000Z",
        proposal_name="accept-t1",
    )
    t1 = datetime(2026, 9, 2, 12, 1, tzinfo=UTC)
    found1 = {t.trigger: t.accepted_at for t in internal_triggers(inst1)}
    assert found1[trig.identity.qualified] == t1
    assert trigger_accepted_at(inst1, accepted_trig) == t1

    # Recreate brand-new instance at the EXACT same directory with IDENTICAL Trigger bytes at t2.
    shutil.rmtree(inst_dir)
    inst_dir.mkdir(parents=True, exist_ok=True)
    inst2, owner2 = initialize_local(inst_dir)
    tree2 = inst2.tree_at(inst2.accepted_coordinate().git_oid)
    tree2[trigger_path(trig.identity.name)] = trig_bytes
    _accept_tree(
        inst2,
        owner2,
        tree2,
        timestamp="2026-09-03T18:30:00.000000Z",
        proposal_name="accept-t2",
    )
    t2 = datetime(2026, 9, 3, 18, 30, tzinfo=UTC)
    # Without clearing _TRIGGERS or _TRIGGER_ACCEPTED_AT, both must report t2!
    found2 = {t.trigger: t.accepted_at for t in internal_triggers(inst2)}
    assert found2[trig.identity.qualified] == t2
    assert trigger_accepted_at(inst2, accepted_trig) == t2


def test_h15_line_projections_rebuild_on_history_rewind(tmp_path: Path) -> None:
    """R1 #6b: history rewind 3 -> 1 -> 2 rebuilds line_upgrades & line_inputs cleanly."""

    import shutil

    from cruxible_client.contracts.procedures.line_specs import line_spec_path, render_line_spec
    from cruxible_client.contracts.triggers import GenerationAcceptedSchedule
    from cruxible_core.consumers.next.line_upgrades import unenabled_lines
    from tests.test_procedures.test_line_arming import line_world

    # 1. Seed a base Line world (seq >= 1), snapshot a clean copy at that sequence,
    #    then accept two additional Line generations (+1, +2) on top.
    dir_a = tmp_path / "inst"
    dir_a.mkdir(parents=True, exist_ok=True)
    inst_a, base_line, _accepted, owner_a = line_world(
        dir_a, GenerationAcceptedSchedule(), with_owner=True
    )
    base_name = base_line.identity.qualified
    with inst_a.accepted_history_reader() as h:
        seq_base = h.sequence
    snap_dir = tmp_path / "snap-base"
    shutil.copytree(dir_a, snap_dir)

    def _add_line(inst: PlaybillInstance, name: str, *, ts: str, proposal: str) -> None:
        spec = base_line.model_copy(update={"identity": ArtifactIdentity(kind="Line", name=name)})
        tree = inst.tree_at(inst.accepted_coordinate().git_oid)
        tree[line_spec_path(name)] = render_line_spec(spec)
        _accept_tree(inst, owner_a, tree, timestamp=ts, proposal_name=proposal)

    _add_line(inst_a, "line-gen2-old", ts="2026-09-02T12:10:00.000000Z", proposal="gen2-old")
    _add_line(inst_a, "line-gen3-old", ts="2026-09-02T12:11:00.000000Z", proposal="gen3-old")
    with inst_a.accepted_history_reader() as h:
        seq3 = h.sequence
        assert seq3 == seq_base + 2

    line_upgrades.catch_up(inst_a)
    line_inputs.catch_up(inst_a)
    assert set(unenabled_lines(inst_a)) == {
        base_name,
        "Line:line-gen2-old",
        "Line:line-gen3-old",
    }

    # Explicit bounded through < head on the SAME lineage must NOT wipe derived state.
    line_upgrades.catch_up(inst_a, through=seq_base)
    line_inputs.catch_up(inst_a, through=seq_base)
    assert set(unenabled_lines(inst_a)) == {
        base_name,
        "Line:line-gen2-old",
        "Line:line-gen3-old",
    }

    # 2. Simulate history rewind (seq_base+2 -> seq_base -> new seq_base+1) while retaining
    #    disposable next/line-upgrades and next/line-inputs SQLite projections from seq_base+2!
    upgrades_db = line_upgrades._STATE.path(inst_a).read_bytes()
    inputs_db = line_inputs._STATE.path(inst_a).read_bytes()
    rel_root = inst_a.root.relative_to(dir_a)
    rewound = PlaybillInstance.open(snap_dir / rel_root, trust_root=inst_a.trust_root)
    up_dst = line_upgrades._STATE.path(rewound)
    up_dst.parent.mkdir(parents=True, exist_ok=True)
    up_dst.write_bytes(upgrades_db)
    in_dst = line_inputs._STATE.path(rewound)
    in_dst.parent.mkdir(parents=True, exist_ok=True)
    in_dst.write_bytes(inputs_db)

    # Accept a brand-new Line at seq_base+1 on the rewound lineage.
    _add_line(
        rewound, "line-gen2-rewound", ts="2026-09-02T12:12:00.000000Z", proposal="gen2-rewound"
    )
    with rewound.accepted_history_reader() as h:
        seq2_rewound = h.sequence
        assert seq2_rewound == seq_base + 1 < seq3

    # Catch-up must detect cursor > head, wipe stale seq3 rows, and fold new seq2_rewound!
    line_upgrades.catch_up(rewound)
    line_inputs.catch_up(rewound)
    assert set(unenabled_lines(rewound)) == {base_name, "Line:line-gen2-rewound"}
    with line_inputs._STATE.open(rewound, create=False) as conn:
        assert conn is not None
        assert conn.execute("SELECT generation FROM progress").fetchone() == (seq2_rewound,)


def test_h15_stale_history_reader_preserves_newer_line_projection_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R2 #1: a stale HistoryReader snapshot must NOT wipe a newer projection as a rewind."""

    from contextlib import contextmanager

    from cruxible_client.contracts.procedures.line_specs import line_spec_path, render_line_spec
    from cruxible_client.contracts.triggers import GenerationAcceptedSchedule
    from cruxible_core.consumers.next.line_upgrades import unenabled_lines
    from tests.test_procedures.test_line_arming import line_world

    work_dir = tmp_path / "stale-reader"
    work_dir.mkdir(parents=True, exist_ok=True)
    inst, base_line, _accepted, owner = line_world(
        work_dir, GenerationAcceptedSchedule(), with_owner=True
    )
    base_name = base_line.identity.qualified

    def _add_line(name: str, *, ts: str, proposal: str) -> tuple[int, str]:
        spec = base_line.model_copy(update={"identity": ArtifactIdentity(kind="Line", name=name)})
        tree = inst.tree_at(inst.accepted_coordinate().git_oid)
        tree[line_spec_path(name)] = render_line_spec(spec)
        _accept_tree(inst, owner, tree, timestamp=ts, proposal_name=proposal)
        with inst.accepted_history_reader() as h:
            return h.sequence, h.generation(h.sequence).git_oid

    seq2, _oid2 = _add_line("line-gen2", ts="2026-09-02T12:10:00.000000Z", proposal="gen2")
    line_upgrades.catch_up(inst)
    line_inputs.catch_up(inst)

    # --- Case A: Stale reader detected during RO check (create=False) ---
    # Reader A acquires HistoryReader at seq2; BEFORE Reader A opens _STATE(create=False),
    # Worker B commits line-gen3 (seq3) and catches up BOTH projections to seq3.
    seq3_holder: list[tuple[int, str]] = []

    for mod, line_name, ts, prop in (
        (line_upgrades, "line-gen3-up", "2026-09-02T12:11:00.000000Z", "gen3-up"),
        (line_inputs, "line-gen3-in", "2026-09-02T12:12:00.000000Z", "gen3-in"),
    ):
        orig_open = mod._STATE.open
        injected = False

        @contextmanager
        def _interleave_ro(
            target: Any,
            *,
            create: bool = True,
            timeout: float | None = None,
            _orig: Any = orig_open,
            _mod: Any = mod,
            _line_name: str = line_name,
            _ts: str = ts,
            _prop: str = prop,
        ) -> Any:
            nonlocal injected
            if not injected and not create:
                injected = True
                # Worker B commits newer generation and advances projection to it.
                seq_new, oid_new = _add_line(_line_name, ts=_ts, proposal=_prop)
                seq3_holder.append((seq_new, oid_new))
                monkeypatch.setattr(_mod._STATE, "open", _orig)
                _mod.catch_up(target)
                monkeypatch.setattr(_mod._STATE, "open", _interleave_ro)
            with _orig(target, create=create, timeout=timeout) as conn:
                yield conn

        monkeypatch.setattr(mod._STATE, "open", _interleave_ro)
        try:
            mod.catch_up(inst)
        finally:
            monkeypatch.setattr(mod._STATE, "open", orig_open)

        assert injected
        expected_seq, expected_oid = seq3_holder[-1]
        with mod._STATE.open(inst, create=False) as conn:
            assert conn is not None
            assert conn.execute("SELECT generation,git_oid FROM progress").fetchone() == (
                expected_seq,
                expected_oid,
            )

    # Catch up line_upgrades once more so both projections see all lines through latest,
    # and assert the newer Line survived untouched!
    line_upgrades.catch_up(inst)
    line_inputs.catch_up(inst)
    assert set(unenabled_lines(inst)) == {
        base_name,
        "Line:line-gen2",
        "Line:line-gen3-up",
        "Line:line-gen3-in",
    }

    # --- Case B: Stale reader passes RO check, then Worker B advances before write lock ---
    # Accept a pending generation (seq_a) without catching up yet so Reader A passes RO check,
    # then right before Reader A acquires _STATE.open(create=True), Worker B accepts seq_b and
    # catches up to seq_b.
    for mod, name_a, name_b, ts_a, ts_b in (
        (
            line_upgrades,
            "line-gen4-up",
            "line-gen5-up",
            "2026-09-02T12:13:00.000000Z",
            "2026-09-02T12:14:00.000000Z",
        ),
        (
            line_inputs,
            "line-gen4-in",
            "line-gen5-in",
            "2026-09-02T12:15:00.000000Z",
            "2026-09-02T12:16:00.000000Z",
        ),
    ):
        _add_line(name_a, ts=ts_a, proposal=name_a)
        orig_open = mod._STATE.open
        injected = False
        newest: list[tuple[int, str]] = []

        @contextmanager
        def _interleave_rw(
            target: Any,
            *,
            create: bool = True,
            timeout: float | None = None,
            _orig: Any = orig_open,
            _mod: Any = mod,
            _name_b: str = name_b,
            _ts_b: str = ts_b,
        ) -> Any:
            nonlocal injected
            if not injected and create:
                injected = True
                seq_b, oid_b = _add_line(_name_b, ts=_ts_b, proposal=_name_b)
                newest.append((seq_b, oid_b))
                monkeypatch.setattr(_mod._STATE, "open", _orig)
                _mod.catch_up(target)
                monkeypatch.setattr(_mod._STATE, "open", _interleave_rw)
            with _orig(target, create=create, timeout=timeout) as conn:
                yield conn

        monkeypatch.setattr(mod._STATE, "open", _interleave_rw)
        try:
            mod.catch_up(inst)
        finally:
            monkeypatch.setattr(mod._STATE, "open", orig_open)

        assert injected
        expected_seq, expected_oid = newest[-1]
        with mod._STATE.open(inst, create=False) as conn:
            assert conn is not None
            assert conn.execute("SELECT generation,git_oid FROM progress").fetchone() == (
                expected_seq,
                expected_oid,
            )

    line_upgrades.catch_up(inst)
    line_inputs.catch_up(inst)
    assert "Line:line-gen5-up" in set(unenabled_lines(inst))
    assert "Line:line-gen5-in" in set(unenabled_lines(inst))
    with line_upgrades._STATE.open(inst, create=False) as conn:
        assert conn is not None
        rows = {str(r[0]) for r in conn.execute("SELECT identity FROM lines").fetchall()}
        assert {"Line:line-gen3-up", "Line:line-gen5-up", "Line:line-gen5-in"} <= rows


def test_h14_touched_under_o1_across_unrelated_members_in_generation() -> None:
    """R1 #7: HistoryReader.touched_under stays O(1) across 10/100/1000 unrelated members."""

    import sqlite3

    from cruxible_core.indexes.history.history_index import _SCHEMA, HistoryReader

    def _measure(member_count: int) -> tuple[int, list[str]]:
        conn = sqlite3.connect(":memory:")
        conn.executescript(_SCHEMA)
        conn.execute(
            "INSERT INTO accepted_generations VALUES "
            "(0,'g0','s0','r0','c0',1,NULL,NULL,NULL,NULL,NULL)"
        )
        conn.execute(
            "INSERT INTO accepted_generations VALUES "
            "(1,'g1','s1','r1','c0',1,0,'cand1','owner','changesets/cs-1.json','d1')"
        )
        members = [
            (1, idx, f"claims/{idx % 256:02x}/CLM-{idx:032x}.json", "claim", None, None, 0)
            for idx in range(member_count)
        ]
        revs = [(1, m[2], 1) for m in members]
        conn.executemany("INSERT INTO accepted_member_locations VALUES (?,?,?,?,?,?,?)", members)
        conn.executemany("INSERT INTO member_revision_counts VALUES (?,?,?)", revs)
        conn.execute("ANALYZE")

        reader = HistoryReader(conn, sequence=1)
        plan = [
            str(r[3])
            for r in conn.execute(
                "EXPLAIN QUERY PLAN "
                "SELECT 1 FROM member_revision_counts "
                "WHERE sequence=? AND path>=? AND path<? LIMIT 1",
                (1, "triggers/", "triggers0"),
            ).fetchall()
        ]
        steps = [0]

        def tick() -> int:
            steps[0] += 1
            return 0

        conn.set_progress_handler(tick, 1)
        try:
            assert reader.touched_under("triggers/", 0, 1) is False
        finally:
            conn.set_progress_handler(None, 0)

        # Positive parity: adding a trigger path makes touched_under return True.
        conn.execute(
            "INSERT INTO accepted_member_locations VALUES "
            "(1,?,'triggers/sweep.json','trigger',NULL,NULL,0)",
            (member_count,),
        )
        conn.execute("INSERT INTO member_revision_counts VALUES (1,'triggers/sweep.json',1)")
        assert reader.touched_under("triggers/", 0, 1) is True
        conn.close()
        return steps[0], plan

    s10, plan = _measure(10)
    s100, _ = _measure(100)
    s1000, _ = _measure(1000)

    assert any("member_revision_counts" in line for line in plan), plan
    assert s1000 <= s10 * 1.5 + 30, (s10, s100, s1000)


def test_h14_touched_under_wide_span_o1_across_historical_matching_paths() -> None:
    """R2 #3: wide >16-gen touched_under stays O(1) across 10/100/1000 historical matching paths."""

    import sqlite3

    from cruxible_core.indexes.history.history_index import _SCHEMA, HistoryReader

    def _measure(historical_triggers: int) -> tuple[int, list[str]]:
        conn = sqlite3.connect(":memory:")
        conn.executescript(_SCHEMA)
        conn.execute(
            "INSERT INTO accepted_generations VALUES "
            "(0,'g0','s0','r0','c0',1,NULL,NULL,NULL,NULL,NULL)"
        )
        for seq in range(1, 19):
            conn.execute(
                "INSERT INTO accepted_generations VALUES (?,?,?,?,?,1,?,?,?,?,?)",
                (
                    seq,
                    f"g{seq}",
                    f"s{seq}",
                    f"r{seq}",
                    "c0",
                    seq - 1,
                    f"cand{seq}",
                    "owner",
                    f"changesets/cs-{seq}.json",
                    f"d{seq}",
                ),
            )
        # Generation 1 holds 10/100/1000 historical Trigger entries under "triggers/".
        hist_members = [
            (1, idx, f"triggers/hist-{idx:04d}.json", "trigger", None, None, 0)
            for idx in range(historical_triggers)
        ]
        hist_revs = [(1, m[2], 1) for m in hist_members]
        conn.executemany(
            "INSERT INTO accepted_member_locations VALUES (?,?,?,?,?,?,?)", hist_members
        )
        conn.executemany("INSERT INTO member_revision_counts VALUES (?,?,?)", hist_revs)
        # Generations 2..18 (17 generations > old 16 threshold) each touch 1 unrelated Claim.
        claim_members = [
            (seq, 0, f"claims/00/CLM-{seq:032x}.json", "claim", None, None, 0)
            for seq in range(2, 19)
        ]
        claim_revs = [(m[0], m[2], 1) for m in claim_members]
        conn.executemany(
            "INSERT INTO accepted_member_locations VALUES (?,?,?,?,?,?,?)", claim_members
        )
        conn.executemany("INSERT INTO member_revision_counts VALUES (?,?,?)", claim_revs)
        conn.execute("ANALYZE")

        reader = HistoryReader(conn, sequence=18)
        plan = [
            str(r[3])
            for r in conn.execute(
                "EXPLAIN QUERY PLAN "
                "SELECT 1 FROM member_revision_counts "
                "WHERE sequence=? AND path>=? AND path<? LIMIT 1",
                (2, "triggers/", "triggers0"),
            ).fetchall()
        ]
        steps = [0]

        def tick() -> int:
            steps[0] += 1
            return 0

        conn.set_progress_handler(tick, 1)
        try:
            assert reader.touched_under("triggers/", 1, 18) is False
        finally:
            conn.set_progress_handler(None, 0)

        # Positive parity: a trigger added in generation 18 flips touched_under to True.
        conn.execute(
            "INSERT INTO accepted_member_locations VALUES "
            "(18,1,'triggers/late.json','trigger',NULL,NULL,0)"
        )
        conn.execute("INSERT INTO member_revision_counts VALUES (18,'triggers/late.json',1)")
        assert reader.touched_under("triggers/", 1, 18) is True
        conn.close()
        return steps[0], plan

    s10, plan = _measure(10)
    s100, _ = _measure(100)
    s1000, _ = _measure(1000)

    assert any("member_revision_counts USING PRIMARY KEY" in line for line in plan), plan
    assert s1000 <= s10 * 1.2 + 20, (s10, s100, s1000)


def test_h13_prefix_upper_bound_unicode_edge_cases() -> None:
    """R1 #8: _prefix_upper_bound carries across U+10FFFF and skips UTF-16 surrogates."""

    import sqlite3

    from cruxible_core.indexes.history.history_index import _prefix_upper_bound

    assert _prefix_upper_bound("triggers/") == "triggers0"
    assert _prefix_upper_bound("a\U0010ffff") == "b"
    assert _prefix_upper_bound("ab\U0010ffff\U0010ffff") == "ac"
    assert _prefix_upper_bound("\U0010ffff") is None
    assert _prefix_upper_bound("\U0010ffff\U0010ffff") is None
    assert _prefix_upper_bound("a\ud7ff") == "a\ue000"
    assert _prefix_upper_bound("\ud7ff\U0010ffff") == "\ue000"

    # Verify SQLite UTF-8 range queries accept every generated bound and exclude non-matches.
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE t (p TEXT PRIMARY KEY) WITHOUT ROWID")
    samples = [
        "a\U0010ffff",
        "a\U0010ffff/sub",
        "b",
        "a\ud7ff",
        "a\ud7ff/sub",
        "a\ue000",
        "\U0010ffff/end",
    ]
    conn.executemany("INSERT INTO t VALUES (?)", ((s,) for s in samples))
    for prefix in ("a\U0010ffff", "a\ud7ff", "\U0010ffff"):
        upper = _prefix_upper_bound(prefix)
        if upper is not None:
            got = [
                r[0]
                for r in conn.execute(
                    "SELECT p FROM t WHERE p>=? AND p<? ORDER BY p", (prefix, upper)
                )
            ]
        else:
            got = [r[0] for r in conn.execute("SELECT p FROM t WHERE p>=? ORDER BY p", (prefix,))]
        expected = sorted(s for s in samples if s.startswith(prefix))
        assert got == expected, (prefix, upper, got, expected)
    conn.close()
