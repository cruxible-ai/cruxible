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
    batch_size = 20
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

    # 1 new Capture => at most 2 CAS reads (1 envelope via read_availability + 1 body).
    assert small["cas_body_reads"] <= 2, small
    assert large["cas_body_reads"] == small["cas_body_reads"], (small, large)
    assert large["sql_vm_steps"] <= int(small["sql_vm_steps"] * 1.5) + 500, (small, large)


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
