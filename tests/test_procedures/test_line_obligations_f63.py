"""Wave 3 F6.3: Input obligations backlog, bounded backfill, crash gates, and closure laws."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from cruxible_client.contracts.artifacts import ArtifactPin
from cruxible_client.contracts.captures import (
    COORDINATOR_SELF_SOURCE_CAPTURE_CONTRACT,
    builtin_contract_for_write,
    capture_contract_digest,
    capture_contract_path,
    render_capture_contract,
)
from cruxible_client.contracts.claim_types import (
    claim_type_digest,
    claim_type_path,
    parse_claim_type,
)
from cruxible_client.contracts.errors import ExecutionError
from cruxible_client.contracts.line_dispatch import (
    LineDispatchRequest,
    LineEvaluateRequest,
)
from cruxible_client.contracts.procedure_mandates import (
    MandateClaimScope,
    procedure_mandate_path,
    render_procedure_mandate,
)
from cruxible_client.contracts.procedures.line_specs import (
    line_identity_digest,
    line_spec_digest,
)
from cruxible_client.contracts.procedures.windows import CaptureEventNameSelector
from cruxible_client.contracts.projection import AcceptedCoordinate
from cruxible_client.contracts.temporal import format_datetime
from cruxible_client.contracts.triggers import CaptureLandingSchedule
from cruxible_core.coverage.contracts import CoverageAccessProfile
from cruxible_core.exhaust import ProcedureExhaustWriter
from cruxible_core.exhaust.line_dispatch import LineDispatchStore
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.service.authoring.documents import service_inspect_playbill_proposal
from cruxible_core.service.discovery.next import (
    NextRequest,
    service_playbill_next,
)
from cruxible_core.service.procedures.line_dispatch import (
    line_attention,
    reconcile_line_obligations,
    service_dispatch_line,
    service_enable_line,
    service_evaluate_line,
    service_match_listening_lines,
)
from cruxible_core.service.procedures.procedure_runs import (
    PROCEDURE_RUN_FENCING_TOKEN,
    _activate_writer,
    _journal,
    _stream,
)
from cruxible_core.service.proposals.proposals import (
    service_withdraw_playbill_proposal,
)
from tests.core_support._knowledge_loop_support import accept_proposal
from tests.support.lines import line_trigger, trigger_members
from tests.support.mandates import procedure_mandate, scope_changes
from tests.test_procedures import test_procedure_source_runs as fixtures
from tests.test_procedures.test_line_arming import LOCAL, _admissions, _match
from tests.test_procedures.test_line_triggers import (
    SELECTOR,
    TRIGGER_CONTRACT,
    capture,
    line_world,
)
from tests.test_procedures.test_procedure_proposal_delivery import (
    NOW,
    PREDICATE,
    proposal_world,
)
from tests.test_procedures.test_procedure_run_surface import READ_TIME, _actor

_TRIGGER_NAME = "f63-capture-trigger"


def _next_items(
    instance: PlaybillInstance, *, now: datetime, reason: str | None = None
) -> list[Any]:
    page = service_playbill_next(
        instance,
        request=NextRequest(
            at=AcceptedCoordinate.from_internal(instance.accepted_coordinate()),
            evaluation_time=now,
            access_profile=CoverageAccessProfile(
                profile_id="f63-obligations",
                permitted_access_classes=("instance", "public"),
            ),
            limit=100,
        ),
    )
    if reason is None:
        return list(page.items)
    return [item for item in page.items if item.reason == reason]


def _land_trigger_capture(
    instance: PlaybillInstance,
    procedure_artifact_digest: str,
    definition_digest: str,
    *,
    at: datetime,
    partition: str,
) -> Any:
    digest = capture_contract_digest(TRIGGER_CONTRACT).tagged
    journal, _ = _journal(instance)
    stream = _stream(instance)
    _activate_writer(journal, stream, partition)
    return ProcedureExhaustWriter(
        journal=journal,
        bodies=instance.body_store(),
        fencing_token=PROCEDURE_RUN_FENCING_TOKEN,
    ).append(
        stream=stream,
        partition_id=partition,
        event_kind="produced_capture",
        accepted_coordinate=AcceptedCoordinate.from_internal(instance.accepted_coordinate()),
        procedure_artifact_digest=procedure_artifact_digest,
        definition_digest=definition_digest,
        actor_context=_actor(instance),
        recorded_at=at,
        run_id="RUN-" + partition,
        payload={
            "tag": "playbill-procedure-produced-capture-v1",
            "capture_contract_digest": digest,
            "observed_at": "2000-01-01T00:00:00Z",
        },
    )


def _triggered_proposal_world(
    tmp_path: Path,
    *,
    grants: str = "propose",
) -> tuple[PlaybillInstance, Any, Path, Any, Any]:
    """Build a pure in-process Line with a CaptureLandingSchedule Trigger and Claims terminal."""

    contract = builtin_contract_for_write(COORDINATOR_SELF_SOURCE_CAPTURE_CONTRACT, None)
    selector = CaptureEventNameSelector(capture_contract_identity=contract.identity)
    extra = {
        capture_contract_path(contract.identity.name): render_capture_contract(contract),
    }
    if grants == "settle":
        instance, owner, root, line, procedure = proposal_world(
            tmp_path,
            requested_terminal_rung=3,
            mandate=False,
            document=True,
            additional_members=extra,
        )
        trigger = line_trigger(
            _TRIGGER_NAME,
            line=line.identity.name,
            schedule=CaptureLandingSchedule(event=selector),
        )
        ct_bytes = instance.blob_at(
            instance.accepted_coordinate().git_oid, claim_type_path(PREDICATE)
        )
        ct = parse_claim_type(ct_bytes, path=claim_type_path(PREDICATE))
        mandate = procedure_mandate(
            "f63-settle-mandate",
            grants="settle",
            namespace=("claims",),
            line=ArtifactPin(
                role="line",
                target=line.identity,
                artifact_digest=line_spec_digest(line).tagged,
            ),
            valid_from=datetime(2020, 1, 1, tzinfo=UTC),
            expires_at=datetime(2099, 1, 1, tzinfo=UTC),
            scope=(
                MandateClaimScope(
                    claim_type=ArtifactPin(
                        role="claim-type",
                        target=ct.identity,
                        artifact_digest=claim_type_digest(ct).tagged,
                    ),
                    changes=scope_changes("create", "revise"),
                ),
            ),
        )
        fixtures._accept_more(
            instance,
            owner,
            {
                **trigger_members(trigger),
                procedure_mandate_path(mandate.identity.name): render_procedure_mandate(mandate),
            },
            name="f63-settle-trigger-and-mandate",
        )
        return instance, owner, root, line, procedure
    instance, owner, root, line, procedure = proposal_world(tmp_path, additional_members=extra)
    trigger = line_trigger(
        _TRIGGER_NAME,
        line=line.identity.name,
        schedule=CaptureLandingSchedule(event=selector),
    )
    fixtures._accept_more(
        instance,
        owner,
        trigger_members(trigger),
        name="f63-propose-trigger",
    )
    return instance, owner, root, line, procedure


def _dispatch_proposal_line(
    instance: PlaybillInstance,
    root: Path,
    line: Any,
    *,
    now: datetime,
    request: LineDispatchRequest | None = None,
    invoker: Any = None,
    caller_rung: int = 3,
) -> Any:
    spawned = fixtures._WorkspaceInvoker() if invoker is None else invoker
    return service_dispatch_line(
        instance,
        line.identity.name,
        request or LineDispatchRequest(),
        actor=fixtures._actor(instance).model_copy(update={"timestamp": now}),
        now=now,
        caller_rung=caller_rung,
        provider_runtime_operator=fixtures._Operator(spawned),
        workspace_file_reader=fixtures._reader(instance, root),
    )


def test_bounded_backfill_closes_pre_line_arrival_gap_without_retroactive_auto_run(
    tmp_path: Path,
) -> None:
    """Captures landed before Trigger acceptance are never auto-run on enable, are skipped
    by default evaluate, and are imported cleanly in bounded pages with backfill=True."""

    instance, line, accepted = line_world(tmp_path, CaptureLandingSchedule(event=SELECTOR))
    # Trigger was accepted at 2026-08-24T15:00:00Z; land two Captures BEFORE acceptance.
    pre_1 = datetime(2026, 8, 24, 14, 10, 0, tzinfo=READ_TIME.tzinfo)
    pre_2 = datetime(2026, 8, 24, 14, 20, 0, tzinfo=READ_TIME.tzinfo)
    capture(instance, accepted, at=pre_1, partition="run:pre-1")
    capture(instance, accepted, at=pre_2, partition="run:pre-2")

    # Forward-only enablement must NOT retroactively match or enqueue pre-Line Captures.
    enable_at = READ_TIME + timedelta(seconds=10)
    service_enable_line(
        instance,
        line.identity.name,
        principal=LOCAL,
        actor=_actor(instance),
        now=enable_at,
        daemon_id="daemon-1",
    )
    _match(instance, enable_at + timedelta(seconds=5), daemon_id="daemon-1")
    assert line_attention(instance, now=enable_at + timedelta(seconds=5)) == ((), ())
    assert _admissions(instance) == 0

    # Ordinary non-backfill evaluate over the historical range also skips pre-acceptance arrivals.
    since = pre_1 - timedelta(minutes=1)
    until = enable_at + timedelta(seconds=10)
    normal = service_evaluate_line(
        instance,
        line.identity.name,
        LineEvaluateRequest(since=since, until=until, dry_run=True),
        actor=None,
        now=until,
    )
    assert normal.status == "not_met" and normal.occurrences == ()

    # Bounded explicit backfill imports in pages of limit=1 without running anything yet.
    page1 = service_evaluate_line(
        instance,
        line.identity.name,
        LineEvaluateRequest(since=since, until=until, limit=1, backfill=True),
        actor=_actor(instance),
        now=until,
    )
    assert page1.status == "incomplete" and page1.cursor is not None
    assert len(page1.occurrences) == 1
    assert page1.occurrences[0].newly_enqueued is True
    assert page1.occurrences[0].obligation_state == "pending"

    page2 = service_evaluate_line(
        instance,
        line.identity.name,
        LineEvaluateRequest(since=since, until=until, limit=1, cursor=page1.cursor, backfill=True),
        actor=_actor(instance),
        now=until,
    )
    assert page2.status == "met" and page2.cursor is None
    assert len(page2.occurrences) == 1
    assert page2.occurrences[0].newly_enqueued is True

    # next surfaces bounded backlog counts, oldest obligations, and exact dispatch repair.
    pending_items = _next_items(instance, now=until, reason="line_work_pending")
    assert len(pending_items) == 1
    row = pending_items[0]
    assert row.detail["due"] == 2
    assert row.detail["counts"] == {
        "pending": 2,
        "proposal_open": 0,
        "review_required": 0,
        "failed": 0,
    }
    assert len(row.detail["oldest_obligations"]) == 2
    assert row.repair.command == f"cruxible line dispatch {line.identity.name}"

    # Dispatch admits both backfilled arrivals with allow_backfill=True and closes them cleanly.
    dispatched = service_dispatch_line(
        instance,
        line.identity.name,
        LineDispatchRequest(),
        actor=_actor(instance),
        now=until + timedelta(seconds=1),
        caller_rung=3,
    )
    assert len(dispatched.items) == 2
    assert all(item.status == "admitted" for item in dispatched.items)
    assert all(item.obligation_state == "no_changes" for item in dispatched.items)
    assert _admissions(instance) == 2
    assert _next_items(instance, now=until + timedelta(seconds=2), reason="line_work_pending") == []


def test_open_proposal_obligation_stays_outstanding_while_ingestion_advances_independently(
    tmp_path: Path,
) -> None:
    """An open proposal keeps Input 1 outstanding in next until accepted or closed, while
    ingestion discovers Input 2 independently without being blocked."""

    instance, owner, root, line, procedure = _triggered_proposal_world(tmp_path, grants="propose")
    from cruxible_client.contracts.procedures.artifacts import procedure_artifact_digest

    proc_digest = procedure_artifact_digest(procedure).tagged
    def_digest = procedure.definition_digest
    start = NOW + timedelta(minutes=1)
    service_enable_line(
        instance,
        line.identity.name,
        principal=LOCAL,
        actor=_actor(instance),
        now=start,
        daemon_id="daemon-1",
    )

    # Input 1 arrives and is matched by the listening daemon.
    t1 = start + timedelta(seconds=10)
    _land_trigger_capture(instance, proc_digest, def_digest, at=t1, partition="run:in-1")
    service_match_listening_lines(
        instance,
        actor=_actor(instance),
        now=t1 + timedelta(seconds=5),
        daemon_id="daemon-1",
    )

    # Dispatch Input 1 -> opens a governed proposal -> stays outstanding as proposal_open.
    first = _dispatch_proposal_line(instance, root, line, now=t1 + timedelta(seconds=6))
    assert len(first.items) == 1
    occ1 = first.items[0]
    assert occ1.status == "admitted"
    assert occ1.obligation_state == "proposal_open"
    assert occ1.proposal_id is not None
    assert occ1.gate_outcome is not None and occ1.gate_outcome.status == "review_required"

    # next STILL surfaces Input 1 as outstanding while the proposal is open.
    pending_rows = _next_items(instance, now=t1 + timedelta(seconds=7), reason="line_work_pending")
    assert len(pending_rows) == 1
    assert pending_rows[0].detail["due"] == 1
    assert pending_rows[0].detail["counts"]["proposal_open"] == 1
    assert pending_rows[0].detail["oldest_obligations"][0]["proposal_id"] == occ1.proposal_id

    # Resolving an obligation with a still-open proposal MUST refuse.
    with pytest.raises(ExecutionError, match="open proposal"):
        _dispatch_proposal_line(
            instance,
            root,
            line,
            now=t1 + timedelta(seconds=8),
            request=LineDispatchRequest(
                occurrence_id=occ1.occurrence_id,
                resolve=True,
                resolution_note="Should not bypass open proposal.",
            ),
        )

    # Input 2 arrives while Input 1's proposal is STILL open: ingestion advances independently!
    t2 = start + timedelta(seconds=30)
    (root / fixtures.RELATIVE_PATH).write_bytes(fixtures.canonical_bytes({"severity": "critical"}))
    _land_trigger_capture(instance, proc_digest, def_digest, at=t2, partition="run:in-2")
    service_match_listening_lines(
        instance,
        actor=_actor(instance),
        now=t2 + timedelta(seconds=5),
        daemon_id="daemon-1",
    )

    # Dispatching drains Input 2 (superseding P1 with P2) cleanly without being blocked by Input 1!
    second = _dispatch_proposal_line(instance, root, line, now=t2 + timedelta(seconds=6))
    assert len(second.items) == 1
    occ2 = second.items[0]
    assert occ2.occurrence_id != occ1.occurrence_id
    assert occ2.status == "admitted"
    assert occ2.obligation_state == "proposal_open"
    assert occ2.proposal_id is not None and occ2.proposal_id != occ1.proposal_id

    # Input 1's proposal P1 was superseded by P2 -> only P2 remains live in next!
    after_supersede = _next_items(
        instance, now=t2 + timedelta(seconds=7), reason="line_work_pending"
    )
    assert len(after_supersede) == 1
    assert after_supersede[0].detail["due"] == 1
    assert after_supersede[0].detail["oldest_obligations"][0]["proposal_id"] == occ2.proposal_id

    # Accept P2 -> next immediately clears ALL obligations (read-only), and durable
    # reconciliation persists closure across SQLite projection rebuilds!
    accept_proposal(
        instance,
        owner,
        service_inspect_playbill_proposal(instance, proposal_id=occ2.proposal_id),
    )
    assert _next_items(instance, now=t2 + timedelta(seconds=8), reason="line_work_pending") == []
    reconciled = reconcile_line_obligations(
        instance,
        line_identity_digest(line.identity),
        actor=_actor(instance),
        now=t2 + timedelta(seconds=9),
    )
    assert reconciled >= 1
    # Delete disposable projection and verify durable journal replay keeps everything closed.
    LineDispatchStore(instance).path.unlink()
    assert line_attention(instance, now=t2 + timedelta(seconds=10)) == ((), ())

    # Also test withdrawal closure on a fresh proposal-backed obligation.
    t3 = start + timedelta(seconds=60)
    (root / fixtures.RELATIVE_PATH).write_bytes(fixtures.canonical_bytes({"severity": "low"}))
    _land_trigger_capture(instance, proc_digest, def_digest, at=t3, partition="run:in-3")
    service_match_listening_lines(
        instance,
        actor=_actor(instance),
        now=t3 + timedelta(seconds=5),
        daemon_id="daemon-1",
    )
    third = _dispatch_proposal_line(instance, root, line, now=t3 + timedelta(seconds=6))
    occ3 = third.items[0]
    assert occ3.obligation_state == "proposal_open" and occ3.proposal_id is not None
    service_withdraw_playbill_proposal(
        instance,
        proposal_id=occ3.proposal_id,
        actor_id=fixtures._actor(instance).actor_id,
        reason="Withdrawn during review.",
        withdrawn_at=format_datetime(t3 + timedelta(seconds=6)),
    )
    assert _next_items(instance, now=t3 + timedelta(seconds=7), reason="line_work_pending") == []


def test_declared_refusal_and_operational_failure_stay_outstanding_until_resolved(
    tmp_path: Path,
) -> None:
    """Declared domain refusals (review_required) and operational failures (failed) stay
    outstanding in next across restarts until explicitly closed as reviewed."""

    instance, _owner, root, line, procedure = _triggered_proposal_world(tmp_path, grants="propose")
    from cruxible_client.contracts.procedures.artifacts import procedure_artifact_digest

    proc_digest = procedure_artifact_digest(procedure).tagged
    def_digest = procedure.definition_digest
    t1 = NOW + timedelta(minutes=2)
    t2 = NOW + timedelta(minutes=3)
    _land_trigger_capture(instance, proc_digest, def_digest, at=t1, partition="run:refused")
    _land_trigger_capture(instance, proc_digest, def_digest, at=t2, partition="run:failed")
    evaluated = service_evaluate_line(
        instance,
        line.identity.name,
        LineEvaluateRequest(since=t1 - timedelta(seconds=5), until=t2 + timedelta(seconds=5)),
        actor=_actor(instance),
        now=t2 + timedelta(seconds=10),
    )
    assert len(evaluated.occurrences) == 2
    occ_refused = min(evaluated.occurrences, key=lambda item: item.eligible_at)
    occ_failed = max(evaluated.occurrences, key=lambda item: item.eligible_at)

    from cruxible_client.contracts.provider_execution import ProviderEgressObservation
    from cruxible_core.providers.provider_local_runtime import ProviderDriverOutcomeV1
    from cruxible_core.providers.provider_runtime_contract import (
        ProviderRuntimeProviderErrorPayload,
        ProviderRuntimeRefusal,
        ProviderRuntimeResultEnvelope,
    )

    class _RefusalInvoker(fixtures._WorkspaceInvoker):
        def invoke_provider(
            self, *, occurrence: Any, context: Any, bound: Any, **kwargs: Any
        ) -> Any:
            self.spawn_calls += 1
            return ProviderDriverOutcomeV1(
                envelope=ProviderRuntimeResultEnvelope(
                    protocol_version="2.0",
                    run_id=context.run_id,
                    status="refused",
                    refusal=ProviderRuntimeRefusal(
                        code="provider_declined",
                        message="Conflicting active waivers for advisory.",
                    ),
                ),
                stderr="",
                duration_seconds=0.001,
                egress=ProviderEgressObservation(
                    observer_backend="test-attribution",
                    observer_grade="attribution",
                ),
                verified_binding=bound.binding,
            )

    class _CrashInvoker(fixtures._WorkspaceInvoker):
        def invoke_provider(
            self, *, occurrence: Any, context: Any, bound: Any, **kwargs: Any
        ) -> Any:
            self.spawn_calls += 1
            return ProviderDriverOutcomeV1(
                envelope=ProviderRuntimeResultEnvelope(
                    protocol_version="2.0",
                    run_id=context.run_id,
                    status="error",
                    error=ProviderRuntimeProviderErrorPayload(
                        kind="TimeoutError",
                        message="transient upstream timeout",
                    ),
                ),
                stderr="",
                duration_seconds=0.001,
                egress=ProviderEgressObservation(
                    observer_backend="test-attribution",
                    observer_grade="attribution",
                ),
                verified_binding=bound.binding,
            )

    res_refused = _dispatch_proposal_line(
        instance,
        root,
        line,
        now=t2 + timedelta(seconds=11),
        request=LineDispatchRequest(occurrence_id=occ_refused.occurrence_id),
        invoker=_RefusalInvoker(),
    )
    assert len(res_refused.items) == 1
    item_refused = res_refused.items[0]
    assert item_refused.status == "admitted", item_refused
    assert item_refused.obligation_state == "review_required"
    assert item_refused.gate_outcome is not None
    assert item_refused.gate_outcome.status == "review_required"
    assert item_refused.gate_outcome.code == "provider_declined"
    assert item_refused.gate_outcome.retryable is False

    res_failed = _dispatch_proposal_line(
        instance,
        root,
        line,
        now=t2 + timedelta(seconds=12),
        request=LineDispatchRequest(occurrence_id=occ_failed.occurrence_id),
        invoker=_CrashInvoker(),
    )
    assert len(res_failed.items) == 1
    item_failed = res_failed.items[0]
    assert item_failed.status == "admitted"
    assert item_failed.obligation_state == "failed"
    assert item_failed.gate_outcome is not None
    assert item_failed.gate_outcome.status == "operational_failure"
    assert item_failed.gate_outcome.retryable is True

    # Rebuild disposable projection to prove both outstanding states survive restart.
    LineDispatchStore(instance).path.unlink()
    pending_rows = _next_items(instance, now=t2 + timedelta(seconds=13), reason="line_work_pending")
    assert len(pending_rows) == 1
    detail = pending_rows[0].detail
    assert detail["due"] == 2
    assert detail["counts"] == {
        "pending": 0,
        "proposal_open": 0,
        "review_required": 1,
        "failed": 1,
    }
    by_occ = {entry["occurrence_id"]: entry for entry in detail["oldest_obligations"]}
    assert by_occ[occ_refused.occurrence_id]["obligation_state"] == "review_required"
    assert by_occ[occ_refused.occurrence_id]["code"] == "provider_declined"
    assert by_occ[occ_failed.occurrence_id]["obligation_state"] == "failed"

    # Explicitly close both obligations with reviewed dispositions.
    resolved_1 = _dispatch_proposal_line(
        instance,
        root,
        line,
        now=t2 + timedelta(seconds=14),
        request=LineDispatchRequest(
            occurrence_id=occ_refused.occurrence_id,
            resolve=True,
            resolution_note="Waiver conflict resolved out-of-band.",
        ),
    )
    assert resolved_1.items[0].obligation_state == "reviewed"
    resolved_2 = _dispatch_proposal_line(
        instance,
        root,
        line,
        now=t2 + timedelta(seconds=15),
        request=LineDispatchRequest(
            occurrence_id=occ_failed.occurrence_id,
            resolve=True,
            resolution_note="Failure investigated and superseded.",
        ),
    )
    assert resolved_2.items[0].obligation_state == "reviewed"

    LineDispatchStore(instance).path.unlink()
    assert _next_items(instance, now=t2 + timedelta(seconds=16), reason="line_work_pending") == []


def test_crash_gate_1_durable_arrival_before_processing_survives_restart(tmp_path: Path) -> None:
    """Crash Gate 1: durable arrival recorded -> daemon restarts before processing ->
    next discovers the exact input -> dispatch reaches one authorized outcome and clears it."""

    instance, _owner, root, line, procedure = _triggered_proposal_world(tmp_path, grants="settle")
    from cruxible_client.contracts.procedures.artifacts import procedure_artifact_digest

    proc_digest = procedure_artifact_digest(procedure).tagged
    def_digest = procedure.definition_digest
    start = NOW + timedelta(minutes=1)
    service_enable_line(
        instance,
        line.identity.name,
        principal=LOCAL,
        actor=_actor(instance),
        now=start,
        daemon_id="daemon-before-crash",
    )

    t1 = start + timedelta(seconds=10)
    _land_trigger_capture(instance, proc_digest, def_digest, at=t1, partition="run:gate1")
    service_match_listening_lines(
        instance,
        actor=_actor(instance),
        now=t1 + timedelta(seconds=5),
        daemon_id="daemon-before-crash",
    )

    # Crash BEFORE dispatch; simulate restart by deleting disposable projection + new daemon_id.
    LineDispatchStore(instance).path.unlink()
    restarted = t1 + timedelta(seconds=20)
    service_match_listening_lines(
        instance,
        actor=_actor(instance),
        now=restarted,
        daemon_id="daemon-after-crash",
    )

    pending_rows = _next_items(
        instance, now=restarted + timedelta(seconds=1), reason="line_work_pending"
    )
    assert len(pending_rows) == 1
    assert pending_rows[0].detail["due"] == 1
    assert pending_rows[0].detail["counts"]["pending"] == 1
    expected_occ = pending_rows[0].detail["oldest_obligations"][0]["occurrence_id"]
    assert pending_rows[0].repair.command == f"cruxible line dispatch {line.identity.name}"

    before_head = instance.accepted_coordinate().git_oid
    dispatched = _dispatch_proposal_line(instance, root, line, now=restarted + timedelta(seconds=2))
    assert len(dispatched.items) == 1
    item = dispatched.items[0]
    assert item.occurrence_id == expected_occ
    assert item.status == "admitted"
    assert item.obligation_state == "settled", item
    assert item.written_coordinate is not None and item.written_coordinate != before_head
    assert (
        _next_items(instance, now=restarted + timedelta(seconds=3), reason="line_work_pending")
        == []
    )


def test_crash_gate_2_commit_before_acknowledgment_reconciles_with_zero_duplicate_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Crash Gate 2: accepted generation commits -> crash BEFORE dispatch acknowledgment ->
    restart & redeliver exact occurrence -> recovery finds original receipt, creates ZERO
    second write or proposal, and clears the obligation."""

    instance, _owner, root, line, procedure = _triggered_proposal_world(tmp_path, grants="settle")
    from cruxible_client.contracts.procedures.artifacts import procedure_artifact_digest

    proc_digest = procedure_artifact_digest(procedure).tagged
    def_digest = procedure.definition_digest
    t1 = NOW + timedelta(minutes=1)
    _land_trigger_capture(instance, proc_digest, def_digest, at=t1, partition="run:gate2")
    evaluated = service_evaluate_line(
        instance,
        line.identity.name,
        LineEvaluateRequest(since=t1 - timedelta(seconds=5), until=t1 + timedelta(seconds=5)),
        actor=_actor(instance),
        now=t1 + timedelta(seconds=6),
    )
    assert len(evaluated.occurrences) == 1
    occ_id = evaluated.occurrences[0].occurrence_id

    with instance.accepted_history_reader() as history:
        before_seq = history.sequence
    original_append = LineDispatchStore.append

    def crash_on_ack(
        self: LineDispatchStore, conn: Any, kind: str, *args: Any, **kwargs: Any
    ) -> Any:
        if kind == "admitted":
            raise RuntimeError("simulated crash after commit before dispatch acknowledgment")
        return original_append(self, conn, kind, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(LineDispatchStore, "append", crash_on_ack)
        with pytest.raises(RuntimeError, match="simulated crash after commit"):
            _dispatch_proposal_line(instance, root, line, now=t1 + timedelta(seconds=7))

    # The governed write DID commit in the ledger, while the dispatch store never acknowledged it!
    committed_coord = instance.accepted_coordinate()
    with instance.accepted_history_reader() as history:
        committed_seq = history.sequence
    assert committed_seq == before_seq + 1
    journal, _ = _journal(instance)
    admissions_before = journal.select_records(_stream(instance), event_kind="admission_bound")
    assert len(admissions_before) == 1

    # Simulate restart by wiping disposable SQLite projection; obligation is still unacknowledged.
    LineDispatchStore(instance).path.unlink()
    pending_before = _next_items(
        instance, now=t1 + timedelta(seconds=8), reason="line_work_pending"
    )
    assert len(pending_before) == 1
    assert pending_before[0].detail["oldest_obligations"][0]["occurrence_id"] == occ_id

    # Redeliver exact occurrence on recovery: MUST find original receipt, create ZERO second
    # write/proposal, reconcile settled state, and clear the obligation!
    recovered = _dispatch_proposal_line(instance, root, line, now=t1 + timedelta(seconds=10))
    assert len(recovered.items) == 1
    item = recovered.items[0]
    assert item.occurrence_id == occ_id
    assert item.status == "admitted"
    assert item.obligation_state == "settled", item
    assert item.written_coordinate == committed_coord.git_oid
    assert item.gate_outcome is not None and item.gate_outcome.status == "settled"

    # Verify ZERO second commit and ZERO second admission!
    with instance.accepted_history_reader() as history:
        assert history.sequence == committed_seq
    assert instance.accepted_coordinate().git_oid == committed_coord.git_oid
    admissions_after = journal.select_records(_stream(instance), event_kind="admission_bound")
    assert len(admissions_after) == 1
    assert _next_items(instance, now=t1 + timedelta(seconds=11), reason="line_work_pending") == []
    # Re-dispatching again produces zero items.
    assert _dispatch_proposal_line(instance, root, line, now=t1 + timedelta(seconds=12)).items == ()
