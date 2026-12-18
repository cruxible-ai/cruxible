"""Line matching, enablement and dispatch.

An enabled Line's daemon matches new evidence for the Triggers aimed at the
Line forward-only and admits the occurrences it matched under the enabling
credential; nothing it did not observe while enabled is ever run implicitly.
A Trigger aimed at a Line that is not enabled does nothing. The enablement is
pinned to the Line version and the exact Trigger versions it was enabled
under: a change to either stops it, never adopted implicitly, and retiring the
Line stops it too. Explicit evaluation and dispatch are the only way to act on
anything else (``line_attention`` names what they owe after a restart).

The dispatch store's records keep their internal ``arm`` names.
"""

from __future__ import annotations

import base64
import json
from collections import OrderedDict
from collections.abc import Callable, Iterable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from types import SimpleNamespace
from typing import Any, Literal, cast
from uuid import uuid4

from cruxible_client.contracts.canonical import canonical_bytes
from cruxible_client.contracts.errors import CruxibleError, ExecutionError
from cruxible_client.contracts.gate_outcome import (
    GateOutcome,
    _format_served_repair,
    gate_outcome_for_procedure_run,
)
from cruxible_client.contracts.line_dispatch import (
    LineDispatchItem,
    LineDispatchRequest,
    LineDispatchResult,
    LineEnablement,
    LineEnablementOutcome,
    LineEnablementPrincipal,
    LineEnablementStopReason,
    LineEvaluateRequest,
    LineEvaluateResult,
    LineObligationState,
    LineTriggerOccurrence,
)
from cruxible_client.contracts.procedures.line_specs import line_identity_digest
from cruxible_client.contracts.procedures.results import (
    ProcedureAdmissionRefusal,
    ProcedureAdmissionRefusalCode,
    ProcedureNodeRefusal,
)
from cruxible_client.contracts.procedures.windows import TIMED_BINDING_KINDS, FixedWindow
from cruxible_client.contracts.projection import AcceptedCoordinate
from cruxible_client.contracts.repairs import ServedRepair, served_repair_for_refusal
from cruxible_client.contracts.temporal import format_datetime, parse_datetime
from cruxible_client.contracts.triggers import (
    AcceptedTrigger,
    GenerationAcceptedSchedule,
    WindowCloseSchedule,
    schedule_is_timed,
)
from cruxible_core.derived.memo import memo_get, memo_put
from cruxible_core.errors import RequestRefusedError
from cruxible_core.exhaust.line_dispatch import LineDispatchStore, dispatch_root
from cruxible_core.governance.actor_context import GovernedActorContext
from cruxible_core.procedures.line_admission import (
    LINE_ARM_ADMISSION_GATE,
    line_admission_guard,
    line_arm_boundary,
)
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.service.change_preview import change_scope
from cruxible_core.service.procedures.line_triggers import (
    TriggerRange,
    service_check_line_trigger,
)
from cruxible_core.service.procedures.procedure_runs import (
    LineNeverEnabled,
    LineRunRequest,
    LineTriggersChanged,
    LineVersionChanged,
    ProcedureRunStateV2,
    TriggerFire,
    _accepted_line_by_reference,
    _journal,
    _line_admissions,
    _stream,
    line_run_target_rung,
    line_trigger_pins,
    line_triggers,
    require_line_mandate,
    require_run_permission,
    service_get_playbill_procedure_run,
    service_run_playbill_line,
)
from cruxible_core.storage.preview_fence import is_previewing

_ARM_FIELDS = (
    "arm_id",
    "line",
    "line_id",
    "line_artifact_digest",
    "occurrence_epoch",
    "trigger_pins",
    "armed_at",
    "armed_by",
)
_EPOCH_CHANGED = "The Line's trigger epoch changed; enable it again to match the new epoch."
_LINE_CHANGED = "The Line changed; enable it again to run its new version automatically."
_TRIGGER_CHANGED = (
    "The Triggers aimed at this Line changed; enable it again to run under the current ones."
)

# Idle polls need not move coverage per tick: time-only progress advances the
# dispatch projection at most this often and is never journaled (nor is a
# run-journal head move that matched nothing), so a restart claims at most this
# interval uncovered beyond it (more only if the projection itself is rebuilt,
# from the last coverage that matched something).
_IDLE_COVERAGE_INTERVAL = timedelta(minutes=1)


def _positions(instance: PlaybillInstance) -> dict[str, Any]:
    root = instance.root / instance.descriptor.storage.exhaust / "procedure-runs"
    if is_previewing() and not root.is_dir():
        # No run was ever journaled, so there is no position to start from, and
        # a preview must not create the journal to read that it is empty.
        return {}
    journal, _ = _journal(instance)
    return journal.index.positions(_stream(instance))


_NEXT_OBLIGATION_SAMPLE_LIMIT = 10


def _proposal_terminal_obligation(
    instance: PlaybillInstance, proposal_id: str
) -> tuple[LineObligationState, str | None, str | None]:
    """Classify one proposal-backed obligation against live proposal state (O(1) read).

    Returns ``(obligation_state, proposal_status, note)``.
    """

    from cruxible_core.service.proposals.proposals import service_playbill_proposal_status

    try:
        entry = service_playbill_proposal_status(instance, proposal_id=proposal_id)
    except (CruxibleError, OSError, ValueError):
        return ("proposal_open", None, None)
    if entry.status == "settled":
        if entry.terminal_reason == "accepted":
            return ("settled", entry.status, None)
        return ("reviewed", entry.status, entry.closed_reason or entry.terminal_reason)
    return ("proposal_open", entry.status, None)


def _inbox_only(state: ProcedureRunStateV2, outcome: GateOutcome | None = None) -> bool:
    counts = state.counts
    gate = outcome if outcome is not None else state.gate_outcome
    return (
        state.status == "succeeded"
        and gate is not None
        and gate.cause == "attention_required"
        and not gate.proposal_id
        and not gate.proposal_ids
        and not gate.written_coordinate
        and counts is not None
        and counts.complete
        and bool(counts.inbox_new)
        and not (counts.refused or counts.held or counts.inbox_unposted or counts.proposed)
        and bool(state.terminal_egress)
        and all(
            e.kind == "post_inbox"
            and e.verdict == "delivered"
            and e.required_authority == "observe"
            for e in state.terminal_egress
        )
    )


def resolve_disposed_inbox_run(
    instance: PlaybillInstance, run_id: str, *, actor: GovernedActorContext, now: datetime
) -> bool:
    """Close only a successful observe run whose sole review reason was its inbox.

    Returns True when this call recorded ``reviewed`` for the run's obligation.
    """
    from cruxible_core.exhaust.line_inbox import LineInboxStore

    if not dispatch_root(instance).exists():
        return False
    store = LineDispatchStore(instance)
    sql = (
        "SELECT line_id,epoch,occurrence_id,gate_code FROM pending WHERE run_id=? "
        "AND disposition='admitted' AND obligation_state='review_required' "
        "AND proposal_id IS NULL AND written_coordinate IS NULL"
    )
    with store.locked() as conn:
        candidate = conn.execute(sql, (run_id,)).fetchone()
    if candidate is None:
        return False
    # Check unread posts AFTER observing disposition='admitted' so the run is
    # finalized and cannot emit further post_inbox terminals concurrently.
    if LineInboxStore(instance).has_unread_posts(run_id):
        return False
    if candidate[3] != "inbox_review":
        # Records written before the explicit classification need one exact run read.
        if candidate[3] is not None:
            return False
        try:
            run_state = service_get_playbill_procedure_run(instance, run_id=run_id)
            outcome = run_state.gate_outcome or gate_outcome_for_procedure_run(run_state)
            if not _inbox_only(run_state, outcome):
                return False
        except (CruxibleError, OSError, ValueError):
            return False
    with store.locked() as conn:
        row = conn.execute(sql, (run_id,)).fetchone()
        if row is None or tuple(row) != tuple(candidate):
            return False
        store.append(
            conn,
            "obligation_updated",
            {
                "line_id": row[0],
                "epoch": row[1],
                "occurrence_id": row[2],
                "run_id": run_id,
                "obligation_state": "reviewed",
                "gate_code": "reviewed",
                "repair": "All inbox items have been disposed.",
            },
            actor=actor,
            now=now,
        )
    return True


def _obligation_from_run(
    instance: PlaybillInstance, run_state: ProcedureRunStateV2
) -> tuple[
    LineObligationState,
    str | None,
    str | None,
    str | None,
    str | None,
    GateOutcome | None,
]:
    """Map one run state to its durable obligation classification."""

    outcome = run_state.gate_outcome or gate_outcome_for_procedure_run(run_state)
    if outcome is None:
        return (
            "failed",
            None,
            "run_not_finalized",
            f"Inspect run {run_state.run_id}.",
            None,
            None,
        )
    if outcome.status == "settled":
        return (
            "settled",
            outcome.proposal_id,
            outcome.code,
            outcome.repair,
            outcome.written_coordinate,
            outcome,
        )
    if outcome.status == "no_changes":
        return ("no_changes", None, outcome.code, outcome.repair, None, outcome)
    if outcome.status == "review_required":
        if outcome.proposal_id is not None:
            state, _status, _note = _proposal_terminal_obligation(instance, outcome.proposal_id)
            return (
                state,
                outcome.proposal_id,
                outcome.code,
                outcome.repair or f"cruxible proposal review {outcome.proposal_id}",
                outcome.written_coordinate,
                outcome,
            )
        return (
            "review_required",
            None,
            "inbox_review" if _inbox_only(run_state, outcome) else outcome.code,
            outcome.repair or outcome.message,
            outcome.written_coordinate,
            outcome,
        )
    return (
        "failed",
        outcome.proposal_id,
        outcome.code,
        outcome.repair or outcome.message,
        outcome.written_coordinate,
        outcome,
    )


def _obligation_from_run_id(
    instance: PlaybillInstance,
    run_id: str,
    *,
    run_state: ProcedureRunStateV2 | None = None,
) -> tuple[
    LineObligationState,
    str | None,
    str | None,
    str | None,
    str | None,
    GateOutcome | None,
]:
    """Reconcile one admitted run's durable obligation state without re-running it."""

    state = run_state
    if state is None:
        try:
            state = service_get_playbill_procedure_run(instance, run_id=run_id)
        except (CruxibleError, OSError, ValueError) as exc:
            return (
                "failed",
                None,
                "run_state_unavailable",
                f"Inspect run {run_id}: {exc}",
                None,
                None,
            )
    return _obligation_from_run(instance, state)


def _withdrawals_dir_stamp(instance: PlaybillInstance) -> str:
    """Cheap O(1) stat stamp of proposal withdrawals directory for crash-recovery detection."""

    directory = instance.proposal_evidence().withdrawals
    try:
        st = directory.stat()
        return f"{st.st_dev}:{st.st_ino}:{st.st_mtime_ns}:{st.st_ctime_ns}"
    except OSError:
        return "absent"


def _current_accepted_sequence(instance: PlaybillInstance) -> int:
    """O(1) lookup of the current accepted generation sequence."""

    coord = AcceptedCoordinate.from_internal(instance.accepted_coordinate())
    with instance.accepted_history_reader(at=coord) as history:
        return int(history.sequence)


def _settled_proposal_ids_in_range(
    instance: PlaybillInstance,
    *,
    after_sequence: int,
    through_sequence: int,
) -> tuple[str, ...]:
    """Return ONLY proposal_ids accepted in ``(after_sequence, through_sequence]`` via index."""

    if through_sequence <= after_sequence:
        return ()
    from cruxible_core.service.proposals.proposals import _bound_inventory

    coord = AcceptedCoordinate.from_internal(instance.accepted_coordinate())
    with _bound_inventory(instance, coord) as bound:
        if bound is None:
            return ()
        connection, _seq = bound
        rows = connection.execute(
            "SELECT proposal_id FROM proposals INDEXED BY proposals_by_acceptance "
            "WHERE accepted_sequence>? AND accepted_sequence<=?",
            (after_sequence, through_sequence),
        ).fetchall()
    return tuple(str(row[0]) for row in rows)


def reconcile_proposal_obligations(
    instance: PlaybillInstance,
    proposal_id: str,
    *,
    actor: GovernedActorContext | None = None,
    now: datetime | None = None,
    known_state: LineObligationState | None = None,
    known_note: str | None = None,
    written_coordinate: str | None = None,
    replacement_proposal_id: str | None = None,
    advance_withdrawals_cursor: bool = True,
) -> int:
    """Reconcile only the obligations linked to one changed ``proposal_id`` (O(1) lookup).

    Called after proposal settlement, withdrawal, rejection, or readmission outside
    all proposal and ledger locks so lock order never nests.
    """

    if is_previewing() or not dispatch_root(instance).exists():
        return 0
    w_stamp = _withdrawals_dir_stamp(instance) if advance_withdrawals_cursor else None
    store = LineDispatchStore(instance)
    with store.locked() as conn:
        rows = conn.execute(
            "SELECT line_id,epoch,occurrence_id,run_id FROM pending "
            "INDEXED BY pending_proposal_by_id "
            "WHERE obligation_state='proposal_open' AND proposal_id=?",
            (proposal_id,),
        ).fetchall()
        if not rows:
            if w_stamp is not None:
                conn.execute("UPDATE reconcile_cursors SET withdrawals_stamp=?", (w_stamp,))
            return 0
    ts = now if now is not None else datetime.now(UTC)
    effective_actor = (
        actor
        if actor is not None
        else GovernedActorContext(
            actor_type="system",
            actor_id="proposal-obligation-reconciler",
            org_id=instance.descriptor.instance_id,
            operation_id=f"reconcile-proposal-{proposal_id}",
            timestamp=ts,
        )
    )
    if replacement_proposal_id is not None:
        new_state: LineObligationState = "proposal_open"
        target_proposal_id = replacement_proposal_id
        gate_code = "proposal_readmitted"
        note: str | None = f"cruxible proposal review {replacement_proposal_id}"
        coord = None
    elif known_state is not None:
        new_state = known_state
        target_proposal_id = proposal_id
        gate_code = known_state
        note = known_note
        coord = written_coordinate
    else:
        live_state, _prop_status, live_note = _proposal_terminal_obligation(instance, proposal_id)
        if live_state == "proposal_open":
            return 0
        new_state = live_state
        target_proposal_id = proposal_id
        gate_code = live_state
        note = live_note
        coord = written_coordinate
    with store.locked() as conn:
        for line_id, epoch, occurrence_id, run_id in rows:
            store.append(
                conn,
                "obligation_updated",
                {
                    "line_id": str(line_id),
                    "epoch": int(epoch),
                    "occurrence_id": str(occurrence_id),
                    "run_id": run_id,
                    "proposal_id": target_proposal_id,
                    "obligation_state": new_state,
                    "gate_code": gate_code,
                    "repair": note,
                    "written_coordinate": coord,
                },
                actor=effective_actor,
                now=ts,
            )
        if w_stamp is not None:
            conn.execute("UPDATE reconcile_cursors SET withdrawals_stamp=?", (w_stamp,))
    return len(rows)


def reconcile_line_obligations(
    instance: PlaybillInstance,
    line_id: str,
    *,
    actor: GovernedActorContext,
    now: datetime,
) -> int:
    """Persist durable closure for open-proposal obligations in strictly O(delta) steady state.

    Normal ticks advance a per-Line ``(accepted_sequence, withdrawals_stamp)`` cursor:
    - When neither moved: returns 0 without reading ``pending``.
    - When only ``accepted_sequence`` advanced (e.g., unrelated Claim writes or direct
      settlements): queries ``proposals_by_acceptance`` for ONLY the proposal IDs settled
      in ``(prior_sequence, current_sequence]`` and probes ``pending_proposal_by_id`` for
      those changed IDs, never scanning the Line's unchanged open-proposal obligations.
    - Only on cold start / rebuild (no cursor yet) or an unhooked withdrawal crash window
      does it perform one bounded repair scan of ``open_proposal_obligations``.
    """

    if not dispatch_root(instance).exists():
        return 0
    store = LineDispatchStore(instance)
    with store.locked() as conn:
        tally = conn.execute(
            "SELECT cnt FROM obligation_tallies "
            "WHERE line_id=? AND obligation_state='proposal_open'",
            (line_id,),
        ).fetchone()
        if tally is None or int(tally[0]) <= 0:
            return 0
        prior = conn.execute(
            "SELECT accepted_sequence, withdrawals_stamp FROM reconcile_cursors WHERE line_id=?",
            (line_id,),
        ).fetchone()
    current_seq = _current_accepted_sequence(instance)
    w_stamp = _withdrawals_dir_stamp(instance)
    if prior is not None:
        prior_seq = int(prior[0])
        prior_w = str(prior[1])
        if prior_seq == current_seq and prior_w == w_stamp:
            return 0
        if prior_w == w_stamp and current_seq > prior_seq:
            settled_pids = _settled_proposal_ids_in_range(
                instance, after_sequence=prior_seq, through_sequence=current_seq
            )
            updated_count = 0
            for pid in settled_pids:
                updated_count += reconcile_proposal_obligations(
                    instance,
                    pid,
                    actor=actor,
                    now=now,
                    known_state="settled",
                    advance_withdrawals_cursor=False,
                )
            with store.locked() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO reconcile_cursors VALUES(?,?,?)",
                    (line_id, current_seq, w_stamp),
                )
            return updated_count
    # Cold start / projection rebuild / unhooked crash-window withdrawal repair pass.
    with store.locked() as conn:
        rows = conn.execute(
            "SELECT epoch,occurrence_id,run_id,proposal_id FROM pending "
            "INDEXED BY open_proposal_obligations "
            "WHERE line_id=? AND obligation_state='proposal_open' AND proposal_id IS NOT NULL",
            (line_id,),
        ).fetchall()
    if not rows:
        with store.locked() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO reconcile_cursors VALUES(?,?,?)",
                (line_id, current_seq, w_stamp),
            )
        return 0
    cache: dict[str, tuple[LineObligationState, str | None, str | None]] = {}
    updates: list[tuple[int, str, str | None, str, LineObligationState, str | None]] = []
    for epoch, occurrence_id, run_id, proposal_id in rows:
        pid = str(proposal_id)
        if pid not in cache:
            cache[pid] = _proposal_terminal_obligation(instance, pid)
        new_state, _prop_status, note = cache[pid]
        if new_state != "proposal_open":
            updates.append((int(epoch), str(occurrence_id), run_id, pid, new_state, note))
    with store.locked() as conn:
        for epoch, occurrence_id, run_id, pid, new_state, note in updates:
            store.append(
                conn,
                "obligation_updated",
                {
                    "line_id": line_id,
                    "epoch": epoch,
                    "occurrence_id": occurrence_id,
                    "run_id": run_id,
                    "proposal_id": pid,
                    "obligation_state": new_state,
                    "gate_code": new_state,
                    "repair": note,
                },
                actor=actor,
                now=now,
            )
        conn.execute(
            "INSERT OR REPLACE INTO reconcile_cursors VALUES(?,?,?)",
            (line_id, current_seq, w_stamp),
        )
    return len(updates)


def _reconcile_admitted_pending(
    instance: PlaybillInstance,
    store: LineDispatchStore,
    reconcile: list[tuple[str, int, str, str]],
    *,
    actor: GovernedActorContext,
    now: datetime,
) -> dict[str, tuple[LineObligationState, str | None]]:
    """Acknowledge already-committed runs that still sit as pending in the dispatch store."""

    resolved: dict[str, tuple[LineObligationState, str | None]] = {}
    if not reconcile:
        return resolved
    transitions: list[dict[str, Any]] = []
    for line_id, epoch, occurrence_id, run_id in reconcile:
        (
            obligation_state,
            proposal_id,
            gate_code,
            repair_text,
            written_coordinate,
            _outcome,
        ) = _obligation_from_run_id(instance, run_id)
        resolved[occurrence_id] = (obligation_state, proposal_id)
        transitions.append(
            dict(
                line_id=line_id,
                epoch=epoch,
                occurrence_id=occurrence_id,
                run_id=run_id,
                obligation_state=obligation_state,
                proposal_id=proposal_id,
                gate_code=gate_code,
                repair=repair_text,
                written_coordinate=written_coordinate,
            )
        )
    with store.locked() as conn:
        for payload in transitions:
            store.append(conn, "admitted", payload, actor=actor, now=now)
    for payload in transitions:
        if payload["gate_code"] == "inbox_review" and resolve_disposed_inbox_run(
            instance, payload["run_id"], actor=actor, now=now
        ):
            resolved[payload["occurrence_id"]] = ("reviewed", None)
    return resolved


def _enqueue(
    store: LineDispatchStore,
    conn: Any,
    result: LineEvaluateResult,
    actor: GovernedActorContext,
    now: datetime,
    *,
    session_id: str | None = None,
    backfill: bool = False,
    reconcile_admitted: list[tuple[str, int, str, str]] | None = None,
) -> LineEvaluateResult:
    occurrences = []
    trigger_digests = {item.trigger: item.artifact_digest for item in result.triggers}
    for occurrence in result.occurrences:
        pending = False
        newly_enqueued = False
        disposition = "admitted"
        obligation_state: LineObligationState | None = occurrence.obligation_state
        proposal_id: str | None = occurrence.proposal_id
        if occurrence.admitted_run_id is None:
            exists = conn.execute(
                "SELECT disposition,payload,obligation_state,proposal_id FROM pending "
                "WHERE line_id=? AND epoch=? AND occurrence_id=?",
                (result.line_identity_digest, result.occurrence_epoch, occurrence.occurrence_id),
            ).fetchone()
            # Named before any mutation below: whether this occurrence was
            # already pending work this evaluation found, rather than work
            # it is itself admitting into the queue.
            already_pending = exists is not None and exists[0] == "pending"
            trigger = None if occurrence.binding is None else occurrence.binding.trigger.qualified
            trigger_digest = trigger_digests.get(trigger or "")
            if exists is not None and exists[0] == "superseded" and trigger is not None:
                stored = json.loads(exists[1])
                if stored.get("trigger_artifact_digest") != trigger_digest:
                    # The occurrence was closed, never admitted, because its Trigger
                    # changed. A current Trigger that derives it again rebinds it;
                    # only an admission is final.
                    reconciled_payload = dict(
                        stored,
                        trigger=trigger,
                        trigger_artifact_digest=trigger_digest,
                        occurrence=occurrence.model_dump(mode="json"),
                        session_id=session_id,
                    )
                    if backfill:
                        reconciled_payload["backfill"] = True
                    store.append(
                        conn,
                        "reconciled",
                        reconciled_payload,
                        actor=actor,
                        now=now,
                    )
                    exists = ("pending", json.dumps(reconciled_payload), "pending", None)
            if exists is None:
                pending_payload: dict[str, Any] = {
                    "line": result.line,
                    "line_identity_digest": result.line_identity_digest,
                    "line_artifact_digest": result.line_artifact_digest,
                    "occurrence_epoch": result.occurrence_epoch,
                    "trigger": trigger,
                    "trigger_artifact_digest": trigger_digest,
                    "coordinate": result.coordinate.model_dump(mode="json"),
                    "occurrence": occurrence.model_dump(mode="json"),
                    "session_id": session_id,
                }
                if backfill:
                    pending_payload["backfill"] = True
                store.append(
                    conn,
                    "pending",
                    pending_payload,
                    actor=actor,
                    now=now,
                )
            pending = exists is None or exists[0] == "pending"
            disposition = exists[0] if exists else "pending"
            obligation_state = (
                "pending" if exists is None else cast(LineObligationState, str(exists[2]))
            )
            proposal_id = None if exists is None else exists[3]
            # This call moved it to pending (fresh, or reconciled back from
            # superseded); an occurrence already pending before this call
            # started is current state, not something this call enqueued.
            newly_enqueued = pending and not already_pending
        else:
            existing = conn.execute(
                "SELECT disposition,obligation_state,proposal_id FROM pending "
                "WHERE line_id=? AND epoch=? AND occurrence_id=?",
                (result.line_identity_digest, result.occurrence_epoch, occurrence.occurrence_id),
            ).fetchone()
            if existing is not None:
                if existing[0] == "pending" and reconcile_admitted is not None:
                    reconcile_admitted.append(
                        (
                            result.line_identity_digest,
                            result.occurrence_epoch,
                            occurrence.occurrence_id,
                            occurrence.admitted_run_id,
                        )
                    )
                else:
                    obligation_state = cast(LineObligationState, str(existing[1]))
                    proposal_id = existing[2]
        occurrences.append(
            occurrence.model_copy(
                update={
                    "pending": pending,
                    "newly_enqueued": newly_enqueued,
                    "dispatch_status": disposition,
                    "obligation_state": obligation_state,
                    "proposal_id": proposal_id,
                }
            )
        )
    return result.model_copy(update={"occurrences": tuple(occurrences)})


def service_evaluate_line(
    instance: PlaybillInstance,
    line: str,
    request: LineEvaluateRequest,
    *,
    actor: GovernedActorContext | None,
    now: datetime,
) -> LineEvaluateResult:
    """Evaluate a Line's live Triggers over one range; never runs anything.

    A dry run only reads what the range makes eligible. Otherwise every
    occurrence found is enqueued for explicit dispatch, and a range evaluated
    to its end is recorded, so a restart gap it covers leaves ``next`` -- one
    that finds nothing too ("nothing was due"; status ``not_met``, a success).
    """

    window = TriggerRange(
        since=request.since,
        until=request.until,
        cursor=request.cursor,
        limit=request.limit,
        backfill=request.backfill,
    )
    if request.dry_run:
        return service_check_line_trigger(instance, line, window, now=now, enqueue=False)
    if actor is None:
        raise ExecutionError("evaluation that enqueues requires an actor")
    return service_enqueue_line_range(instance, line, window, actor=actor, now=now)


def service_enqueue_line_range(
    instance: PlaybillInstance,
    line: str,
    window: TriggerRange,
    *,
    actor: GovernedActorContext,
    now: datetime,
) -> LineEvaluateResult:
    """Enqueue what one range of a Line's Triggers makes eligible, and record the range."""

    instance.require_writable()
    result = service_check_line_trigger(instance, line, window, now=now, enqueue=True)
    if result.status == "not_met" and result.detail is None:
        result = result.model_copy(update={"detail": _NOTHING_DUE})
    store = LineDispatchStore(instance)
    reconcile_admitted: list[tuple[str, int, str, str]] = []
    with store.locked() as conn:
        enqueued = _enqueue(
            store,
            conn,
            result,
            actor,
            now,
            backfill=window.backfill,
            reconcile_admitted=reconcile_admitted,
        )
        if result.status != "incomplete" and result.checked_since is not None:
            store.append(
                conn,
                "evaluated",
                dict(
                    line_id=result.line_identity_digest,
                    epoch=result.occurrence_epoch,
                    since=format_datetime(result.checked_since),
                    until=format_datetime(result.checked_until),
                ),
                actor=actor,
                now=now,
            )
    if reconcile_admitted:
        resolved = _reconcile_admitted_pending(
            instance, store, reconcile_admitted, actor=actor, now=now
        )
        enqueued = enqueued.model_copy(
            update={
                "occurrences": tuple(
                    item.model_copy(
                        update={
                            "pending": False,
                            "dispatch_status": "admitted",
                            "obligation_state": resolved[item.occurrence_id][0],
                            "proposal_id": resolved[item.occurrence_id][1],
                        }
                    )
                    if item.occurrence_id in resolved
                    else item
                    for item in enqueued.occurrences
                )
            }
        )
    return enqueued


_NOTHING_DUE = "Nothing was due in this range; it is recorded as evaluated."


class LineArmAuthorityLost(ExecutionError):
    """The arming credential, scope or permission no longer holds; the arm stops."""

    def __init__(self, reason: LineEnablementStopReason, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason
        self.detail = detail


class LineArmSegmentEnded(ExecutionError):
    """The arm segment was disarmed, rearmed or stopped after its work was scheduled."""


def require_active_segment(instance: PlaybillInstance, session_id: str) -> None:
    """Refuse an automatic admission for a segment that is no longer the active arm."""

    store = LineDispatchStore(instance)
    with store.locked() as conn:
        row = conn.execute(
            "SELECT active FROM sessions WHERE session_id=?", (session_id,)
        ).fetchone()
    if row is None or not row[0]:
        raise LineArmSegmentEnded("the enablement that matched this work is no longer active")


@contextmanager
def _segment_gate(instance: PlaybillInstance, line_id: str, session_id: str) -> Iterator[None]:
    """Hold the arm boundary while the admission is recorded, if the arm still stands."""

    with line_arm_boundary(instance.root, line_id):
        require_active_segment(instance, session_id)
        yield


def active_line_arm(instance: PlaybillInstance, line_id: str) -> dict[str, Any] | None:
    """The Line's active enablement segment, or None: one keyed read."""

    if not dispatch_root(instance).exists():
        return None
    store = LineDispatchStore(instance)
    with store.locked() as conn:
        return _active_session(conn, line_id)


def arm_admission_gate(
    instance: PlaybillInstance, line_id: str, session_id: str
) -> AbstractContextManager[None]:
    """The arm boundary an automatic admission is recorded inside (``LINE_ARM_ADMISSION_GATE``).

    Raises :class:`LineArmSegmentEnded` at admission when the segment is no
    longer the Line's active enablement.
    """

    return _segment_gate(instance, line_id, session_id)


def _open_segment(
    store: LineDispatchStore,
    conn: Any,
    arm: dict[str, Any],
    *,
    instance: PlaybillInstance,
    actor: GovernedActorContext,
    now: datetime,
    daemon_id: str,
) -> dict[str, Any]:
    """Start one forward-only matching segment of an arm at `now`."""

    data = _segment(arm, instance=instance, now=now, daemon_id=daemon_id)
    store.append(conn, "session", data, actor=actor, now=now)
    return data


def _accepted_sequence(instance: PlaybillInstance) -> int:
    with instance.accepted_history_reader() as history:
        return history.sequence


def _segment(
    arm: dict[str, Any], *, instance: PlaybillInstance, now: datetime, daemon_id: str
) -> dict[str, Any]:
    return dict(
        arm,
        session_id=uuid4().hex,
        starts_at=format_datetime(now),
        stops_at=None,
        stop_reason=None,
        evaluated_until=format_datetime(now),
        positions=_positions(instance),
        generation_start=_accepted_sequence(instance),
        daemon_id=daemon_id,
        detail=None,
        scan=None,
    )


def _roll_over(
    store: LineDispatchStore,
    conn: Any,
    current: dict[str, Any],
    *,
    instance: PlaybillInstance,
    actor: GovernedActorContext,
    now: datetime,
    daemon_id: str,
    timed: Iterable[str],
) -> tuple[str, str]:
    """End a segment and open its successor in one transition; return the gap between them.

    Two transitions could be interrupted between them, leaving an arm with no
    active segment that still reports itself armed. One record either lands
    whole or not at all.

    The segment stops where all its matching had reached: a timed Trigger
    (`timed`) whose own matching lags the segment's coverage (its tick held
    pending, or ticks it still owed) is behind it, so the restart's gap names
    those ticks too. One with no recorded reach is read from the segment's
    start, as its matching is (`_segment_request`).
    """

    reached = current.get("trigger_until", {})
    stops_at = min(
        (
            current["evaluated_until"],
            *(reached.get(name, current["starts_at"]) for name in timed),
        ),
        key=_instant,
    )
    stopped = dict(
        current,
        stops_at=stops_at,
        stop_reason=None,
        detail="Daemon restarted; uncovered ranges require explicit evaluation.",
    )
    opened = _segment(
        {key: current[key] for key in _ARM_FIELDS}, instance=instance, now=now, daemon_id=daemon_id
    )
    store.append(conn, "rollover", {"stopped": stopped, "opened": opened}, actor=actor, now=now)
    return stops_at, opened["starts_at"]


def _cover_gap_with_nothing_due(
    instance: PlaybillInstance,
    store: LineDispatchStore,
    line: str,
    gap: tuple[str, str],
    *,
    actor: GovernedActorContext,
    now: datetime,
) -> None:
    """Record a restart gap as evaluated when the Line's live Triggers had nothing due in it.

    A downtime range owes explicit evaluation only if a Trigger would have
    fired in it: a cadence or cron tick, a generation accepted, a Capture
    landed or a window closed there. One dry-run check of exactly that range
    (a page of one occurrence: whatever it finds, it stops) decides it once, at
    the restart, so ``next`` never lists a range that evaluating would find
    empty. A range with an occurrence, or a check that cannot conclude (an
    index still catching up, or accepted generations out of acceptance-time
    order, which a bounded lookup does not scan), stays a gap until ``line
    evaluate`` covers it.

    The check is bounded by the gap, not by history: a generation Trigger's
    acceptance in the range is found by bisection and its delivery by the
    occurrence's exact identity, so retained history outside the gap is
    never read.
    """

    from cruxible_core.triggers.journal import bounded_generation_lookups

    since, until = _instant(gap[0]), _instant(gap[1])
    if since >= until:
        return
    try:
        with bounded_generation_lookups():
            result = service_check_line_trigger(
                instance, line, TriggerRange(since=since, until=until, limit=1), now=now
            )
    except (CruxibleError, OSError, ValueError):
        return  # unreadable now: the gap stays for an explicit evaluation
    if result.status != "not_met" or result.checked_since is None:
        return
    with store.locked() as conn:
        store.append(
            conn,
            "evaluated",
            dict(
                line_id=result.line_identity_digest,
                epoch=result.occurrence_epoch,
                since=format_datetime(result.checked_since),
                until=format_datetime(result.checked_until),
            ),
            actor=actor,
            now=now,
        )


def _lapse_cadence_backlog(
    store: LineDispatchStore,
    conn: Any,
    accepted: Any,
    *,
    actor: GovernedActorContext,
    now: datetime,
) -> None:
    """Lapse a Line's pending cadence and cron ticks as a new arm segment opens.

    A tick is not an event but "the Trigger is due", and the evaluator
    re-offers the first undispatched one, so a tick left pending by a restart,
    a disarm or explicit evaluation would hold every later tick of its Trigger
    back. The new segment's own ticks supersede it: it closes as `lapsed`,
    retained and still runnable with an explicit retry, and is never run
    implicitly.
    """

    line_id = line_identity_digest(accepted.line.identity)
    for occurrence_id, payload in conn.execute(
        "SELECT occurrence_id,payload FROM pending WHERE line_id=? AND epoch=? "
        "AND disposition='pending'",
        (line_id, accepted.line.occurrence_epoch),
    ).fetchall():
        binding = json.loads(payload)["occurrence"].get("binding")
        if binding is None or binding.get("kind") not in TIMED_BINDING_KINDS:
            continue
        store.append(
            conn,
            "closed",
            dict(
                line_id=line_id,
                epoch=accepted.line.occurrence_epoch,
                occurrence_id=occurrence_id,
                detail=("A tick due before this enablement lapsed; retry it explicitly to run it."),
                status="lapsed",
                refusal=None,
            ),
            actor=actor,
            now=now,
        )


def _stop(
    store: LineDispatchStore,
    conn: Any,
    session: dict[str, Any],
    *,
    reason: LineEnablementStopReason | None,
    detail: str,
    actor: GovernedActorContext,
    now: datetime,
) -> dict[str, Any]:
    """End a segment. With a reason the arm stops; without one a new segment follows."""

    session.update(stops_at=session["evaluated_until"], stop_reason=reason, detail=detail)
    store.append(conn, "stop", session, actor=actor, now=now)
    return session


def _active_session(conn: Any, line_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT payload FROM sessions WHERE line_id=? AND active=1", (line_id,)
    ).fetchone()
    return None if row is None else json.loads(row[0])


def _arm_view(
    store: LineDispatchStore,
    conn: Any,
    data: dict[str, Any],
    *,
    outcome: LineEnablementOutcome | None = None,
    coordinate: AcceptedCoordinate | None = None,
) -> LineEnablement:
    active = data["stops_at"] is None
    automatic = (
        conn.execute(
            "SELECT count(*) FROM pending WHERE session_id=? AND disposition='pending'",
            (data["session_id"],),
        ).fetchone()[0]
        if active
        else 0
    )
    total = conn.execute(
        "SELECT count(*) FROM pending WHERE line_id=? AND disposition='pending'",
        (data["line_id"],),
    ).fetchone()[0]
    view = store.arm_view(data, pending_automatic=automatic, pending_explicit=total - automatic)
    if outcome is None:
        return view
    return view.model_copy(update={"outcome": outcome, "coordinate": coordinate})


def service_enable_line(
    instance: PlaybillInstance,
    line: str,
    *,
    principal: LineEnablementPrincipal,
    actor: GovernedActorContext,
    now: datetime,
    daemon_id: str,
    dry_run: bool | None = None,
    at: str | None = None,
) -> LineEnablement:
    """Arm the current Line version forward-only under the caller's credential.

    ``dry_run`` previews the arm on this same path and records nothing; its
    outcome reads ``would_enable`` or ``would_reenable`` (R12).

    The arm matches the live Triggers aimed at the Line now, pinned to their
    exact versions. Arming never catches up: matching starts at `now`, and any
    work already pending stays for explicit dispatch. A Line that can propose
    or settle refuses to arm (`cruxible.line.mandate_required`) while no
    current mandate covers its Procedure. Arming a Line already armed by this
    caller, at the current version, epoch and Triggers, on this daemon changes
    nothing and reports `already_enabled`. Rearming with any of those different
    rebinds it to this caller and the current versions, again from `now`.
    """

    instance.require_writable()
    with change_scope(
        instance,
        dry_run=dry_run,
        at=at,
        kind="direct",
        operation="cruxible.line.enable",
        describe=f"enabling Line {line}",
    ) as mode:
        return _previewed(
            mode.previewing,
            _arm_line(
                instance,
                line,
                principal=principal,
                actor=actor,
                now=now,
                daemon_id=daemon_id,
                committing=mode.committing,
            ),
        )


def _previewed(previewing: bool, view: LineEnablement) -> LineEnablement:
    """A preview's arm view: the state the commit would leave, outcome ``would_*``."""

    if not previewing or view.outcome not in _WOULD_OUTCOMES:
        return view
    return view.model_copy(update={"outcome": _WOULD_OUTCOMES[view.outcome]})


_WOULD_OUTCOMES: dict[str | None, LineEnablementOutcome] = {
    "enabled": "would_enable",
    "reenabled": "would_reenable",
    "disabled": "would_disable",
}


def _arm_line(
    instance: PlaybillInstance,
    line: str,
    *,
    principal: LineEnablementPrincipal,
    actor: GovernedActorContext,
    now: datetime,
    daemon_id: str,
    committing: Callable[[], AbstractContextManager[None]],
) -> LineEnablement:
    coordinate = instance.accepted_coordinate()
    accepted = _accepted_line_by_reference(instance, coordinate=coordinate, reference=line)
    evaluated = AcceptedCoordinate.from_internal(coordinate)
    # An arm admits on its own; one whose every admission would refuse for want
    # of a mandate is a silent stall, so it refuses here instead.
    require_line_mandate(instance, accepted, coordinate=coordinate, now=now)
    trigger_pins = line_trigger_pins(line_triggers(instance, accepted, coordinate=coordinate))
    identity = line_identity_digest(accepted.line.identity)
    store = LineDispatchStore(instance)
    # The Line was read at `coordinate`. A commit pinned to a preview's
    # coordinate confirms the LIVE accepted head under the activation lock and
    # arms while holding it, so no Line revision can be accepted in between.
    # Lock order: the Line's arm boundary, then the activation lock, then the
    # dispatch store -- the order an automatic admission nests them in.
    with line_arm_boundary(instance.root, identity), committing(), store.locked() as conn:
        current = _active_session(conn, identity)
        if current is not None and (
            current["armed_by"] == principal.model_dump(mode="json")
            and current["line_artifact_digest"] == accepted.artifact_digest
            and current["occurrence_epoch"] == accepted.line.occurrence_epoch
            and current.get("trigger_pins") == trigger_pins
            and current["daemon_id"] == daemon_id
        ):
            return _arm_view(store, conn, current, outcome="already_enabled", coordinate=evaluated)
        if current is not None:
            _stop(
                store,
                conn,
                current,
                reason="disabled",
                detail="Enabled again; the new enablement matches forward from its own start.",
                actor=actor,
                now=now,
            )
        _lapse_cadence_backlog(store, conn, accepted, actor=actor, now=now)
        arm = dict(
            arm_id=uuid4().hex,
            line=accepted.line.identity.qualified,
            line_id=identity,
            line_artifact_digest=accepted.artifact_digest,
            occurrence_epoch=accepted.line.occurrence_epoch,
            trigger_pins=trigger_pins,
            armed_at=format_datetime(now),
            armed_by=principal.model_dump(mode="json"),
        )
        data = _open_segment(
            store, conn, arm, instance=instance, actor=actor, now=now, daemon_id=daemon_id
        )
        return _arm_view(
            store,
            conn,
            data,
            outcome="enabled" if current is None else "reenabled",
            coordinate=evaluated,
        )


def service_disable_line(
    instance: PlaybillInstance,
    line: str,
    *,
    actor: GovernedActorContext,
    now: datetime,
    dry_run: bool | None = None,
    at: str | None = None,
) -> LineEnablement:
    """Stop admitting new work; a run already admitted is not cancelled.

    Disarming a Line whose arm already stopped changes nothing and returns that
    arm with `already_disabled`. A Line never armed has no arm to return.
    ``dry_run`` previews it and records nothing (outcome ``would_disable``).
    """

    instance.require_writable()
    with change_scope(
        instance,
        dry_run=dry_run,
        at=at,
        kind="direct",
        operation="cruxible.line.disable",
        describe=f"disabling Line {line}",
    ) as mode:
        return _previewed(
            mode.previewing,
            _disarm_line(instance, line, actor=actor, now=now, committing=mode.committing),
        )


def _disarm_line(
    instance: PlaybillInstance,
    line: str,
    *,
    actor: GovernedActorContext,
    now: datetime,
    committing: Callable[[], AbstractContextManager[None]],
) -> LineEnablement:
    coordinate = instance.accepted_coordinate()
    # A retired Line can still be disabled: its enablement may not have been
    # stopped by the listener yet.
    accepted = _accepted_line_by_reference(
        instance, coordinate=coordinate, reference=line, allow_retired=True
    )
    evaluated = AcceptedCoordinate.from_internal(coordinate)
    identity = line_identity_digest(accepted.line.identity)
    store = LineDispatchStore(instance)
    with line_arm_boundary(instance.root, identity), committing(), store.locked() as conn:
        current = _active_session(conn, identity)
        if current is None:
            last = conn.execute(
                "SELECT payload FROM latest_sessions WHERE line_id=?",
                (identity,),
            ).fetchone()
            if last is None:
                raise LineNeverEnabled(accepted.line.identity.name)
            return _arm_view(
                store,
                conn,
                json.loads(last[0]),
                outcome="already_disabled",
                coordinate=evaluated,
            )
        data = _stop(
            store, conn, current, reason="disabled", detail="Disabled.", actor=actor, now=now
        )
        return _arm_view(store, conn, data, outcome="disabled", coordinate=evaluated)


def service_stop_line_arm(
    instance: PlaybillInstance,
    session_id: str,
    *,
    reason: LineEnablementStopReason,
    detail: str,
    actor: GovernedActorContext,
    now: datetime,
) -> None:
    """Stop one arm segment the daemon found no longer authorized."""

    instance.require_writable()
    store = LineDispatchStore(instance)
    with store.locked() as conn:
        found = conn.execute(
            "SELECT line_id FROM sessions WHERE session_id=?", (session_id,)
        ).fetchone()
    if found is None:
        return
    with line_arm_boundary(instance.root, found[0]), store.locked() as conn:
        row = conn.execute(
            "SELECT active,payload FROM sessions WHERE session_id=?", (session_id,)
        ).fetchone()
        if row is not None and row[0]:
            _stop(
                store, conn, json.loads(row[1]), reason=reason, detail=detail, actor=actor, now=now
            )


def line_arm_health(
    instance: PlaybillInstance, *, now: datetime, stall_after: timedelta
) -> tuple[tuple[Literal["running", "stalled", "stopped"], LineEnablement], ...]:
    """Every Line's latest arm segment, and whether its automation is doing its job.

    An arm that stopped for any reason but a deliberate disarm is `stopped`; an
    armed Line whose own due work has waited longer than `stall_after` is
    `stalled`; any other armed Line is `running`. A disarmed Line, or one never
    armed, is not reported.
    """

    if not dispatch_root(instance).exists():
        return ()
    store = LineDispatchStore(instance)
    arms: list[tuple[Literal["running", "stalled", "stopped"], LineEnablement]] = []
    with store.locked() as conn:
        latest = conn.execute("SELECT payload FROM latest_sessions").fetchall()
        for (payload,) in latest:
            data = json.loads(payload)
            if data["stops_at"] is not None:
                if data.get("stop_reason") not in {None, "disabled"}:
                    arms.append(("stopped", _arm_view(store, conn, data)))
                continue
            oldest = conn.execute(
                "SELECT min(eligible_at) FROM pending WHERE session_id=? AND disposition='pending'",
                (data["session_id"],),
            ).fetchone()[0]
            due = None if oldest is None else parse_datetime(oldest)
            stalled = due is not None and due <= now - stall_after
            arms.append(("stalled" if stalled else "running", _arm_view(store, conn, data)))
    return tuple(sorted(arms, key=lambda item: item[1].line.encode("utf-8")))


def armed_work(instance: PlaybillInstance, *, now: datetime) -> tuple[dict[str, Any], ...]:
    """Active arm segments with work they matched themselves that is now due."""

    if not dispatch_root(instance).exists():
        return ()
    store = LineDispatchStore(instance)
    with store.locked() as conn:
        return tuple(
            json.loads(row[0])
            for row in conn.execute(
                "SELECT s.payload FROM sessions s WHERE s.active=1 AND EXISTS ("
                "SELECT 1 FROM pending p WHERE p.session_id=s.session_id "
                "AND p.disposition='pending' AND p.eligible_at<=?)",
                (format_datetime(now),),
            ).fetchall()
        )


def _arm_stop(
    session: dict[str, Any],
    *,
    occurrence_epoch: int,
    line_artifact_digest: str,
    trigger_pins: dict[str, str],
) -> tuple[LineEnablementStopReason, str] | None:
    """Why an arm no longer matches what is accepted, or None while it still does."""

    if occurrence_epoch != session["occurrence_epoch"]:
        return ("epoch_changed", _EPOCH_CHANGED)
    if line_artifact_digest != session["line_artifact_digest"]:
        # The arm is pinned to the version it was armed under: a changed
        # Line is never adopted implicitly, even within the same epoch.
        return ("line_changed", _LINE_CHANGED)
    if trigger_pins != session.get("trigger_pins"):
        # A Trigger added, changed or retired is held to the same rule as the
        # Line: what the arm runs on is never adopted implicitly.
        return ("trigger_changed", _TRIGGER_CHANGED)
    return None


#: Mandate revisions walked back to find the one a build move carried.
_CARRY_CHAIN_LIMIT = 16


def _observation_carried(
    instance: PlaybillInstance,
    coordinate: Any,
    accepted: Any,
    *,
    pinned_digest: str,
    occurrence_epoch: int,
) -> bool:
    """Whether accepted state carries an arm from ``pinned_digest`` to ``accepted``.

    One change does (maintainer ruling 2): a pure, non-widening provider build
    move that kept an observation settle grant on the Line (compiler revision
    74). Proved from accepted state, never from the proposal: the Line's
    predecessor is the pinned version, in the same epoch, and among the live
    Mandates on this version, each one carried from the pinned version kept its
    grant and at least one kept ``settle`` unsuspended. The pair law admits a
    Mandate retargeted only with its Line's successor, and a carried settle
    grant only for that move, so nothing else satisfies this. Cost: the
    Line's live Mandates and their recent revisions.
    """

    from cruxible_client.contracts.procedure_mandates import (
        ProcedureMandate,
        parse_procedure_mandate_any,
    )
    from cruxible_core.compiler.compiler import admits_revision_74

    if (
        accepted.line.occurrence_epoch != occurrence_epoch
        or accepted.line.lifecycle.predecessor_digest != pinned_digest
        or not admits_revision_74(coordinate.compiler)
    ):
        return False
    with instance.bind_accepted_projection(coordinate) as projection:
        mandates = [
            projection.typed.source(str(row[0]))
            for row in projection.typed.connection.execute(
                "SELECT identity FROM procedure_mandates WHERE line_identity=? "
                "AND line_digest=? AND lifecycle='live' ORDER BY identity",
                (accepted.line.identity.qualified, accepted.artifact_digest),
            )
        ]
    public = AcceptedCoordinate.from_internal(coordinate)
    retained = False
    for mandate in mandates:
        if not isinstance(mandate, ProcedureMandate):
            return False
        current = mandate
        for _step in range(_CARRY_CHAIN_LIMIT):
            digest = current.lifecycle.predecessor_digest
            found = (
                None
                if digest is None
                else instance.accepted_artifact_version(
                    public, digest, family="procedure-mandates/"
                )
            )
            if found is None:
                break
            previous = parse_procedure_mandate_any(found[1], path=found[0])
            if previous.line.artifact_digest == pinned_digest:
                if previous.grants != current.grants:
                    return False  # demoted by the same move: the arm stops
                if mandate.grants == "settle" and not mandate.suspended:
                    retained = True
                break
            if previous.line.artifact_digest != accepted.artifact_digest:
                break
            current = previous
    return retained


def _carry_arm(
    instance: PlaybillInstance,
    store: LineDispatchStore,
    session: dict[str, Any],
    accepted: Any,
    *,
    actor: GovernedActorContext,
    now: datetime,
) -> dict[str, Any] | None:
    """Carry an enabled arm to its Line's successor after an observation build move.

    The enablement keeps who enabled it, its Triggers and its coverage; its
    pending work matched under the old version is rebound to the new one.
    Anything else that changed the Line leaves it to ``_arm_stop``.
    """

    pinned = str(session["line_artifact_digest"])
    coordinate = instance.accepted_coordinate()
    if not _observation_carried(
        instance,
        coordinate,
        accepted,
        pinned_digest=pinned,
        occurrence_epoch=int(session["occurrence_epoch"]),
    ):
        return None
    evaluated = AcceptedCoordinate.from_internal(coordinate).model_dump(mode="json")
    with line_arm_boundary(instance.root, session["line_id"]), store.locked() as conn:
        current = _active_session(conn, session["line_id"])
        if (
            current is None
            or current["session_id"] != session["session_id"]
            or current["line_artifact_digest"] != pinned
        ):
            return current
        current["line_artifact_digest"] = accepted.artifact_digest
        current["carried_from"] = [*current.get("carried_from", ()), pinned]
        store.append(conn, "coverage", current, actor=actor, now=now)
        for (payload,) in conn.execute(
            "SELECT payload FROM pending WHERE session_id=? AND disposition='pending'",
            (current["session_id"],),
        ).fetchall():
            data = json.loads(payload)
            if data.get("line_artifact_digest") != pinned:
                continue
            data.update(line_artifact_digest=accepted.artifact_digest, coordinate=evaluated)
            store.append(conn, "reconciled", data, actor=actor, now=now)
        return current


def service_carry_line_arm(
    instance: PlaybillInstance,
    arm: dict[str, Any],
    *,
    actor: GovernedActorContext,
    now: datetime,
) -> bool:
    """Carry an arm a dispatch found on a superseded Line, when the move carries it."""

    if not dispatch_root(instance).exists():
        return False
    coordinate = instance.accepted_coordinate()
    try:
        accepted = _accepted_line_by_reference(
            instance, coordinate=coordinate, reference=arm["line"]
        )
    except (CruxibleError, OSError, ValueError):
        return False
    if accepted.artifact_digest == arm["line_artifact_digest"]:
        return False
    store = LineDispatchStore(instance)
    carried = _carry_arm(instance, store, arm, accepted, actor=actor, now=now)
    return carried is not None and carried["line_artifact_digest"] == accepted.artifact_digest


def _timed(trigger: AcceptedTrigger) -> bool:
    """Whether a Trigger fires by time (ticks, fixed windows) rather than on events."""

    schedule = trigger.trigger.schedule
    return (
        schedule_is_timed(schedule)
        or isinstance(schedule, GenerationAcceptedSchedule)
        or (isinstance(schedule, WindowCloseSchedule) and isinstance(schedule.window, FixedWindow))
    )


def _segment_request(
    trigger: AcceptedTrigger, session: dict[str, Any], scan: dict[str, Any]
) -> TriggerRange:
    """One Trigger's forward-only range: ticks and fixed windows by time, events by position.

    A timed Trigger resumes from the instant its own matching last covered, so a
    cadence tick held pending keeps its chain where it was while event Triggers
    on the same Line move on.
    """

    name = trigger.trigger.identity.qualified
    return TriggerRange(
        since=(
            parse_datetime(session["starts_at"])
            if isinstance(trigger.trigger.schedule, GenerationAcceptedSchedule)
            else (
                parse_datetime(session.get("trigger_until", {}).get(name, session["starts_at"]))
                if _timed(trigger)
                and not isinstance(trigger.trigger.schedule, GenerationAcceptedSchedule)
                else None
            )
        ),
        until=parse_datetime(scan["until"]),
        cursor=None
        if isinstance(trigger.trigger.schedule, GenerationAcceptedSchedule)
        else scan["cursors"].get(name),
        limit=256,
    )


def service_match_listening_lines(
    instance: PlaybillInstance, *, actor: GovernedActorContext, now: datetime, daemon_id: str
) -> None:
    instance.require_writable()
    if not dispatch_root(instance).exists():
        return
    store = LineDispatchStore(instance)
    with store.locked() as conn:
        sessions = [
            json.loads(row[0])
            for row in conn.execute("SELECT payload FROM sessions WHERE active=1").fetchall()
        ]
    for session in sessions:
        reconcile_line_obligations(instance, session["line_id"], actor=actor, now=now)
        try:
            coordinate = instance.accepted_coordinate()
            accepted = _accepted_line_by_reference(
                instance, coordinate=coordinate, reference=session["line"], allow_retired=True
            )
            if accepted.line.lifecycle.state == "retired":
                _stop_retired(instance, store, session, actor=actor, now=now)
                continue
            triggers = line_triggers(instance, accepted, coordinate=coordinate)
        except (CruxibleError, OSError, ValueError) as exc:
            # One unavailable Line cannot starve the other subscriptions. No
            # progress is claimed; the retained status explains the uncovered range.
            with store.locked() as conn:
                current = conn.execute(
                    "SELECT active,payload FROM sessions WHERE session_id=?",
                    (session["session_id"],),
                ).fetchone()
                if current is not None and current[0]:
                    session = json.loads(current[1])
                    if session.get("detail") != str(exc):
                        session["detail"] = str(exc)
                        store.append(conn, "coverage", session, actor=actor, now=now)
            continue
        pins = line_trigger_pins(triggers)
        if accepted.artifact_digest != session["line_artifact_digest"]:
            carried = _carry_arm(instance, store, session, accepted, actor=actor, now=now)
            if carried is not None:
                session = carried
        stop: tuple[LineEnablementStopReason, str] | None
        stop = _arm_stop(
            session,
            occurrence_epoch=accepted.line.occurrence_epoch,
            line_artifact_digest=accepted.artifact_digest,
            trigger_pins=pins,
        )
        if stop is not None:
            with line_arm_boundary(instance.root, session["line_id"]), store.locked() as conn:
                current = _active_session(conn, session["line_id"])
                if current is not None and current["session_id"] == session["session_id"]:
                    _stop(
                        store, conn, current, reason=stop[0], detail=stop[1], actor=actor, now=now
                    )
            continue
        if (
            session["daemon_id"] != daemon_id
            or session["positions"]["generation"] != _positions(instance)["generation"]
        ):
            # The arm survives a restart forward-only: a new segment starts now,
            # and what this segment matched stays pending for explicit dispatch
            # (a cadence tick lapses instead; see `_lapse_cadence_backlog`).
            with line_arm_boundary(instance.root, session["line_id"]), store.locked() as conn:
                current = _active_session(conn, session["line_id"])
                if current is None or current["session_id"] != session["session_id"]:
                    continue
                # Lapsing first leaves nothing to recover: interrupted here, the
                # old segment still stands and the next pass rolls it over.
                _lapse_cadence_backlog(store, conn, accepted, actor=actor, now=now)
                gap = _roll_over(
                    store,
                    conn,
                    current,
                    instance=instance,
                    actor=actor,
                    now=now,
                    daemon_id=daemon_id,
                    timed=(
                        trigger.trigger.identity.qualified
                        for trigger in triggers
                        if _timed(trigger)
                    ),
                )
            # Interrupted before this lands, the gap only stays listed: its
            # explicit evaluation still covers it.
            _cover_gap_with_nothing_due(instance, store, session["line"], gap, actor=actor, now=now)
            continue
        with line_arm_boundary(instance.root, session["line_id"]), store.locked() as conn:
            current = conn.execute(
                "SELECT active,payload FROM sessions WHERE session_id=?", (session["session_id"],)
            ).fetchone()
            if current is None or not current[0]:
                continue
            session = json.loads(current[1])
            stop = _arm_stop(
                session,
                occurrence_epoch=accepted.line.occurrence_epoch,
                line_artifact_digest=accepted.artifact_digest,
                trigger_pins=pins,
            )
            if stop is not None:
                _stop(store, conn, session, reason=stop[0], detail=stop[1], actor=actor, now=now)
                continue
            evaluated_until = parse_datetime(session["evaluated_until"])
            assert evaluated_until is not None
            if now <= evaluated_until:
                continue
            previous_scan = session.get("scan")
            previous_cursors = {} if previous_scan is None else previous_scan["cursors"]
            continuing_scan = previous_scan is not None and "until" in previous_scan
            scan = (
                previous_scan
                if continuing_scan
                else {
                    "until": format_datetime(now + timedelta(microseconds=1)),
                    "through": _positions(instance),
                    "cursors": dict(previous_cursors),
                    "done": [],
                    "timed": {},
                }
            )
            details: list[str] = []
            stopped = False
            matched = False
            for trigger in triggers:
                name = trigger.trigger.identity.qualified
                if name in scan["done"]:
                    continue
                # One outstanding tick per timed Trigger per arm segment: work
                # explicit evaluation recorded, or an earlier segment left, never
                # holds the arm's own ticks back.
                if (
                    schedule_is_timed(trigger.trigger.schedule)
                    or isinstance(trigger.trigger.schedule, GenerationAcceptedSchedule)
                ) and conn.execute(
                    "SELECT 1 FROM pending WHERE session_id=? AND trigger_id=? "
                    "AND disposition='pending' LIMIT 1",
                    (session["session_id"], name),
                ).fetchone():
                    scan["done"].append(name)
                    continue
                request = _segment_request(trigger, session, scan)
                result = service_check_line_trigger(
                    instance,
                    session["line"],
                    request,
                    now=now,
                    after=session["positions"],
                    through=scan["through"],
                    include_future_windows=request.since is None,
                    pending_scope=session["session_id"],
                    only_trigger=name,
                    generation_after=session.get("generation_start"),
                    generation_cursors=scan["cursors"],
                    enqueue=True,
                )
                stop = _arm_stop(
                    session,
                    occurrence_epoch=result.occurrence_epoch,
                    line_artifact_digest=result.line_artifact_digest,
                    # A check reads only this Trigger; the rest of the pinned set
                    # stands unless the check saw this one change or go.
                    trigger_pins={
                        **{key: value for key, value in pins.items() if key != name},
                        **{item.trigger: item.artifact_digest for item in result.triggers},
                    },
                )
                if stop is not None:
                    # Acceptance may advance while the evaluator opens its
                    # snapshot: what it matched belongs to versions the arm is
                    # not bound to.
                    _stop(
                        store, conn, session, reason=stop[0], detail=stop[1], actor=actor, now=now
                    )
                    stopped = True
                    break
                enqueued = _enqueue(
                    store, conn, result, actor, now, session_id=session["session_id"]
                )
                matched = matched or any(item.newly_enqueued for item in enqueued.occurrences)
                if result.detail is not None:
                    details.append(result.detail)
                if result.status == "incomplete":
                    if not isinstance(trigger.trigger.schedule, GenerationAcceptedSchedule):
                        scan["cursors"][name] = result.cursor
                else:
                    if not isinstance(trigger.trigger.schedule, GenerationAcceptedSchedule):
                        scan["cursors"].pop(name, None)
                    scan["done"].append(name)
                    if _timed(trigger):
                        # How far this Trigger's own matching reached: short of
                        # the scan for a cadence or cron Trigger that still owes
                        # a tick there, which it never passes undelivered.
                        scan["timed"][name] = format_datetime(result.checked_until)
            if stopped:
                continue
            complete = all(
                trigger.trigger.identity.qualified in scan["done"] for trigger in triggers
            )
            detail = details[0] if details else None
            # Pending transitions have already landed independently. Coverage
            # that matched nothing is never journaled: neither time-only
            # progress nor a run-journal head move with no new occurrence. A
            # projection rebuilt from the journal reads such a segment from its
            # last journaled coverage, so its positions and recorded reaches
            # only lag (a re-scan pages from there and re-finds nothing new;
            # a restart rolls over from the head and asks the time gap to be
            # evaluated). A match, a cursor change, a partial scan, a changed
            # detail and a timed Trigger's first reach are journaled.
            unjournaled = (
                complete
                and not matched
                and not continuing_scan
                and scan["cursors"] == previous_cursors
                and detail == session.get("detail")
                and scan["timed"].keys() <= session.get("trigger_until", {}).keys()
            )
            # A head move advances positions on every tick (one projection
            # row), so the next scan never re-reads the same run records; pure
            # time progress waits for the idle interval.
            if (
                unjournaled
                and scan["through"] == session["positions"]
                and now - evaluated_until < _IDLE_COVERAGE_INTERVAL
            ):
                continue
            session["detail"] = detail
            if complete:
                session.update(
                    evaluated_until=scan["until"],
                    positions=scan["through"],
                    trigger_until={
                        **session.get("trigger_until", {}),
                        **scan["timed"],
                    },
                    # Completed scans keep generation coverage across ticks;
                    # pagination cursors have already been cleared above.
                    scan={"cursors": scan["cursors"]} if scan["cursors"] else None,
                )
            else:
                session["scan"] = scan
            if unjournaled:
                store.advance_coverage(conn, session)
            else:
                store.append(conn, "coverage", session, actor=actor, now=now)


_LINE_RETIRED = "The Line was retired; its enablement stopped and its pending work closed."


def _stop_retired(
    instance: PlaybillInstance,
    store: LineDispatchStore,
    session: dict[str, Any],
    *,
    actor: GovernedActorContext,
    now: datetime,
) -> None:
    """Stop a retired Line's enablement and close every occurrence still pending for it."""

    with line_arm_boundary(instance.root, session["line_id"]), store.locked() as conn:
        current = _active_session(conn, session["line_id"])
        if current is None or current["session_id"] != session["session_id"]:
            return
        for epoch, occurrence_id in conn.execute(
            "SELECT epoch,occurrence_id FROM pending WHERE line_id=? AND disposition='pending'",
            (session["line_id"],),
        ).fetchall():
            store.append(
                conn,
                "closed",
                dict(
                    line_id=session["line_id"],
                    epoch=epoch,
                    occurrence_id=occurrence_id,
                    detail=_LINE_RETIRED,
                    status="superseded",
                    refusal=None,
                ),
                actor=actor,
                now=now,
            )
        _stop(
            store, conn, current, reason="line_retired", detail=_LINE_RETIRED, actor=actor, now=now
        )


@dataclass(frozen=True)
class LineCoverageGap:
    """A range an enabled Line's daemon never matched: it was down, and nothing evaluated it."""

    line: str
    line_id: str
    since: datetime
    until: datetime
    #: Each cadence or cron Trigger aimed at the Line with instants in the range:
    #: (Trigger identity, first instant, last instant, how many).
    missed: tuple[tuple[str, datetime, datetime, int], ...] = ()


@dataclass(frozen=True)
class LineOutstandingObligation:
    """One bounded outstanding obligation sample for ``next``."""

    occurrence_id: str
    eligible_at: datetime
    obligation_state: LineObligationState
    run_id: str | None = None
    proposal_id: str | None = None
    proposal_status: str | None = None
    code: str | None = None
    repair: str | None = None


@dataclass(frozen=True)
class LinePendingWork:
    """Outstanding obligations for a Line that need dispatch, review, or resolution."""

    line: str
    line_id: str
    due: int
    oldest_eligible_at: datetime
    pending_count: int = 0
    proposal_open_count: int = 0
    review_required_count: int = 0
    failed_count: int = 0
    oldest_obligations: tuple[LineOutstandingObligation, ...] = ()


def _instant(text: str) -> datetime:
    value = parse_datetime(text)
    assert value is not None
    return value


def _uncovered(
    since: datetime, until: datetime, covered: list[tuple[datetime, datetime]]
) -> list[tuple[datetime, datetime]]:
    """The parts of [since, until) no evaluated range covers."""

    remaining = [(since, until)]
    for start, end in covered:
        remaining = [
            part
            for low, high in remaining
            for part in ((low, min(high, start)), (max(low, end), high))
            if part[0] < part[1]
        ]
    return remaining


# Per instance root, Trigger version and range: its instants in the range.
_TimerGap = tuple[datetime, datetime, int] | tuple[()]
_TIMER_MISSES: OrderedDict[tuple[str, str, str, str], _TimerGap] = OrderedDict()
_TIMER_MISSES_CAPACITY = 1024


def _timer_misses(
    instance: PlaybillInstance, line: str, ranges: list[tuple[datetime, datetime]]
) -> list[tuple[tuple[str, datetime, datetime, int], ...]]:
    """Per range, the instants each cadence or cron Trigger aimed at ``line`` had in it.

    Read when a gap is listed: one Line and its Triggers from the projection,
    then each count memoized by Trigger version and range, so a later ``next``
    reads none of it again. Ranges are evaluation ranges, ``[since, until)``. A
    Line or Trigger that cannot be read gives no counts (its gap stays a
    ``line_coverage_gap``).
    """

    from cruxible_core.service.procedures.procedure_runs import trigger_accepted_at
    from cruxible_core.triggers.cadence import timer_gap

    try:
        coordinate = instance.accepted_coordinate()
        accepted = _accepted_line_by_reference(instance, coordinate=coordinate, reference=line)
        timers = [
            (trigger, trigger_accepted_at(instance, trigger))
            for trigger in line_triggers(instance, accepted, coordinate=coordinate)
            if schedule_is_timed(trigger.trigger.schedule)
            and not isinstance(trigger.trigger.schedule, GenerationAcceptedSchedule)
        ]
    except (CruxibleError, OSError, ValueError):
        return [() for _ in ranges]
    found = []
    root = str(instance.root)
    tick = timedelta(microseconds=1)
    for since, until in ranges:
        misses = []
        for trigger, accepted_at in timers:
            key = (
                root,
                trigger.artifact_digest,
                str(format_datetime(since)),
                str(format_datetime(until)),
            )
            cached: _TimerGap | None = memo_get(_TIMER_MISSES, key)
            if cached is None:
                # () records "no instant in the range", so it is not counted again.
                cached = (
                    timer_gap(
                        trigger.trigger.schedule,
                        accepted_at=accepted_at,
                        after=since - tick,
                        through=until - tick,
                    )
                    or ()
                )
                memo_put(_TIMER_MISSES, key, cached, capacity=_TIMER_MISSES_CAPACITY)
            if cached:
                first, last, count = cached
                misses.append((trigger.trigger.identity.qualified, first, last, count))
        found.append(tuple(misses))
    return found


def line_attention(
    instance: PlaybillInstance, *, now: datetime
) -> tuple[tuple[LineCoverageGap, ...], tuple[LinePendingWork, ...]]:
    """What Lines owe explicit work (coverage gaps and outstanding obligations), for ``next``.

    A restart rolls an enabled Line forward-only: the range between the last
    instant its daemon matched and the restart is a coverage gap until an
    explicit ``line evaluate`` covers it (only enabled Lines owe coverage gaps).
    Outstanding obligations use the ``outstanding_by_line`` partial index (so
    cost stays O(outstanding), independent of closed history):
    - ``pending`` occurrences due now that were explicitly evaluated/backfilled
      (``session_id IS NULL``) or matched before a restart (``session_id != active``)
    - ``proposal_open`` occurrences whose proposal is still unsettled
    - ``review_required`` and ``failed`` occurrences awaiting explicit disposition
    """

    if not dispatch_root(instance).exists():
        return (), ()
    gaps: list[LineCoverageGap] = []
    now_iso = format_datetime(now)
    raw_pending_lines: list[
        tuple[
            str,
            str,
            int,
            datetime | None,
            int,
            datetime | None,
            int,
            datetime | None,
            int,
            list[LineOutstandingObligation],
            list[tuple[str, datetime, str | None, str | None, str | None, str | None]],
        ]
    ] = []
    store = LineDispatchStore(instance)
    with store.locked() as conn:
        active = [
            json.loads(row[0])
            for row in conn.execute("SELECT payload FROM sessions WHERE active=1").fetchall()
        ]
        active_by_line = {session["line_id"]: session for session in active}
        for session in sorted(active, key=lambda item: item["line"].encode("utf-8")):
            # Uncovered restart gaps for every enablement of this Line in this
            # epoch are maintained incrementally in ``coverage_gaps`` (one
            # indexed seek per active Line instead of re-parsing historical
            # session/evaluated rows).
            line_gaps = [
                LineCoverageGap(
                    session["line"], session["line_id"], _instant(since), _instant(until)
                )
                for since, until in conn.execute(
                    "SELECT since,until FROM coverage_gaps INDEXED BY coverage_gaps_by_line "
                    "WHERE line_id=? AND epoch=?",
                    (session["line_id"], session["occurrence_epoch"]),
                ).fetchall()
            ]
            gaps.extend(sorted(line_gaps, key=lambda gap: (gap.since, gap.until)))
        # Strictly O(outstanding Lines): read trigger-maintained tallies without scanning pending.
        tallies_by_line: dict[str, dict[str, int]] = {}
        for lid_raw, state_raw, cnt_raw in conn.execute(
            "SELECT line_id, obligation_state, cnt FROM obligation_tallies"
        ).fetchall():
            cnt_int = int(cnt_raw)
            if cnt_int > 0:
                tallies_by_line.setdefault(str(lid_raw), {})[str(state_raw)] = cnt_int
        line_entries: list[tuple[str, str]] = []
        for lid in tallies_by_line:
            active_session = active_by_line.get(lid)
            resolved_name: str | None = (
                str(active_session["line"]) if active_session is not None else None
            )
            if resolved_name is None:
                name_row = conn.execute(
                    "SELECT line_name FROM line_names WHERE line_id=?", (lid,)
                ).fetchone()
                if name_row is not None and name_row[0]:
                    resolved_name = str(name_row[0])
            if resolved_name is None:
                row = conn.execute(
                    "SELECT payload FROM latest_sessions WHERE line_id=?",
                    (lid,),
                ).fetchone()
                if row is not None:
                    resolved_name = str(json.loads(row[0])["line"])
            if resolved_name is not None:
                line_entries.append((resolved_name, lid))
        line_entries.sort(key=lambda item: item[0].encode("utf-8"))
        for line_name, lid in line_entries:
            tallies = tallies_by_line[lid]
            p_tally = tallies.get("pending", 0)
            r_count = tallies.get("review_required", 0)
            f_count = tallies.get("failed", 0)
            prop_tally = tallies.get("proposal_open", 0)
            active_session = active_by_line.get(lid)
            p_count = 0
            p_oldest_raw: str | None = None
            p_sample_rows: Any = ()
            if p_tally:
                if active_session is not None:
                    p_count, p_oldest_raw = conn.execute(
                        "SELECT count(*),min(eligible_at) FROM pending "
                        "INDEXED BY pending_state_pending "
                        "WHERE line_id=? AND obligation_state='pending' AND eligible_at<=? "
                        "AND (session_id IS NULL OR session_id!=?)",
                        (lid, now_iso, active_session["session_id"]),
                    ).fetchone()
                    p_sample_rows = (
                        conn.execute(
                            "SELECT occurrence_id,eligible_at,run_id,gate_code,repair "
                            "FROM pending INDEXED BY pending_state_pending "
                            "WHERE line_id=? AND obligation_state='pending' AND eligible_at<=? "
                            "AND (session_id IS NULL OR session_id!=?) "
                            "ORDER BY eligible_at,occurrence_id LIMIT ?",
                            (
                                lid,
                                now_iso,
                                active_session["session_id"],
                                _NEXT_OBLIGATION_SAMPLE_LIMIT,
                            ),
                        ).fetchall()
                        if p_count
                        else ()
                    )
                else:
                    p_count, p_oldest_raw = conn.execute(
                        "SELECT count(*),min(eligible_at) FROM pending "
                        "INDEXED BY pending_state_pending "
                        "WHERE line_id=? AND obligation_state='pending' AND eligible_at<=? "
                        "AND session_id IS NULL",
                        (lid, now_iso),
                    ).fetchone()
                    p_sample_rows = (
                        conn.execute(
                            "SELECT occurrence_id,eligible_at,run_id,gate_code,repair "
                            "FROM pending INDEXED BY pending_state_pending "
                            "WHERE line_id=? AND obligation_state='pending' AND eligible_at<=? "
                            "AND session_id IS NULL ORDER BY eligible_at,occurrence_id LIMIT ?",
                            (lid, now_iso, _NEXT_OBLIGATION_SAMPLE_LIMIT),
                        ).fetchall()
                        if p_count
                        else ()
                    )
            non_proposal_samples: list[LineOutstandingObligation] = [
                LineOutstandingObligation(
                    occurrence_id=str(row[0]),
                    eligible_at=_instant(str(row[1])),
                    obligation_state="pending",
                    run_id=row[2],
                    code=row[3],
                    repair=row[4],
                )
                for row in p_sample_rows
            ]
            r_oldest: datetime | None = None
            if r_count:
                r_rows = conn.execute(
                    "SELECT occurrence_id,eligible_at,run_id,gate_code,repair FROM pending "
                    "INDEXED BY pending_state_review "
                    "WHERE line_id=? AND obligation_state='review_required' "
                    "ORDER BY eligible_at,occurrence_id LIMIT ?",
                    (lid, _NEXT_OBLIGATION_SAMPLE_LIMIT),
                ).fetchall()
                if r_rows:
                    r_oldest = _instant(str(r_rows[0][1]))
                for row in r_rows:
                    non_proposal_samples.append(
                        LineOutstandingObligation(
                            occurrence_id=str(row[0]),
                            eligible_at=_instant(str(row[1])),
                            obligation_state="review_required",
                            run_id=row[2],
                            code=row[3],
                            repair=row[4],
                        )
                    )
            f_oldest: datetime | None = None
            if f_count:
                f_rows = conn.execute(
                    "SELECT occurrence_id,eligible_at,run_id,gate_code,repair FROM pending "
                    "INDEXED BY pending_state_failed "
                    "WHERE line_id=? AND obligation_state='failed' "
                    "ORDER BY eligible_at,occurrence_id LIMIT ?",
                    (lid, _NEXT_OBLIGATION_SAMPLE_LIMIT),
                ).fetchall()
                if f_rows:
                    f_oldest = _instant(str(f_rows[0][1]))
                for row in f_rows:
                    non_proposal_samples.append(
                        LineOutstandingObligation(
                            occurrence_id=str(row[0]),
                            eligible_at=_instant(str(row[1])),
                            obligation_state="failed",
                            run_id=row[2],
                            code=row[3],
                            repair=row[4],
                        )
                    )
            proposal_rows: list[
                tuple[str, datetime, str | None, str | None, str | None, str | None]
            ] = []
            if prop_tally:
                proposal_rows = [
                    (
                        str(row[0]),
                        _instant(str(row[1])),
                        row[2],
                        row[3],
                        row[4],
                        row[5],
                    )
                    for row in conn.execute(
                        "SELECT occurrence_id,eligible_at,run_id,proposal_id,gate_code,repair "
                        "FROM pending INDEXED BY pending_state_proposal "
                        "WHERE line_id=? AND obligation_state='proposal_open' "
                        "ORDER BY eligible_at,occurrence_id LIMIT ?",
                        (lid, _NEXT_OBLIGATION_SAMPLE_LIMIT),
                    ).fetchall()
                ]
            if p_count or r_count or f_count or prop_tally:
                raw_pending_lines.append(
                    (
                        line_name,
                        lid,
                        int(p_count),
                        None if p_oldest_raw is None else _instant(str(p_oldest_raw)),
                        int(r_count),
                        r_oldest,
                        int(f_count),
                        f_oldest,
                        int(prop_tally),
                        non_proposal_samples,
                        proposal_rows,
                    )
                )
    # Verify sampled open-proposal obligations outside store.locked() (O(1) steady state).
    proposal_cache: dict[str, tuple[LineObligationState, str | None, str | None]] = {}
    pending: list[LinePendingWork] = []
    for (
        line_name,
        lid,
        p_count,
        p_oldest,
        r_count,
        r_oldest,
        f_count,
        f_oldest,
        prop_tally,
        samples,
        proposal_rows,
    ) in raw_pending_lines:
        live_proposal_count = 0
        prop_oldest: datetime | None = None
        all_samples = list(samples)
        saw_stale_terminal = False
        for occ_id, eligible_at, run_id, pid, gate_code, repair in proposal_rows:
            prop_status: str | None = None
            if pid is not None:
                if pid not in proposal_cache:
                    proposal_cache[pid] = _proposal_terminal_obligation(instance, pid)
                live_state, prop_status, _note = proposal_cache[pid]
                if live_state != "proposal_open":
                    saw_stale_terminal = True
                    continue
            live_proposal_count += 1
            if prop_oldest is None or eligible_at < prop_oldest:
                prop_oldest = eligible_at
            all_samples.append(
                LineOutstandingObligation(
                    occurrence_id=occ_id,
                    eligible_at=eligible_at,
                    obligation_state="proposal_open",
                    run_id=run_id,
                    proposal_id=pid,
                    proposal_status=prop_status,
                    code=gate_code,
                    repair=repair,
                )
            )
        if not saw_stale_terminal:
            # All sampled open proposals remain live; use the maintained O(1) tally.
            live_proposal_count = prop_tally
        elif prop_tally > len(proposal_rows):
            # Crash-recovery fallback: a sampled proposal closed without immediate
            # reconciliation; filter remaining indexed proposal_open rows accurately.
            with store.locked() as conn:
                full_rows = [
                    (
                        str(row[0]),
                        _instant(str(row[1])),
                        row[2],
                        row[3],
                        row[4],
                        row[5],
                    )
                    for row in conn.execute(
                        "SELECT occurrence_id,eligible_at,run_id,proposal_id,gate_code,repair "
                        "FROM pending INDEXED BY pending_state_proposal "
                        "WHERE line_id=? AND obligation_state='proposal_open' "
                        "ORDER BY eligible_at,occurrence_id",
                        (lid,),
                    ).fetchall()
                ]
            live_proposal_count = 0
            prop_oldest = None
            all_samples = list(samples)
            for occ_id, eligible_at, run_id, pid, gate_code, repair in full_rows:
                prop_status = None
                if pid is not None:
                    if pid not in proposal_cache:
                        proposal_cache[pid] = _proposal_terminal_obligation(instance, pid)
                    live_state, prop_status, _note = proposal_cache[pid]
                    if live_state != "proposal_open":
                        continue
                live_proposal_count += 1
                if prop_oldest is None or eligible_at < prop_oldest:
                    prop_oldest = eligible_at
                if len(all_samples) < _NEXT_OBLIGATION_SAMPLE_LIMIT * 4:
                    all_samples.append(
                        LineOutstandingObligation(
                            occurrence_id=occ_id,
                            eligible_at=eligible_at,
                            obligation_state="proposal_open",
                            run_id=run_id,
                            proposal_id=pid,
                            proposal_status=prop_status,
                            code=gate_code,
                            repair=repair,
                        )
                    )
        total_due = p_count + live_proposal_count + r_count + f_count
        if total_due <= 0:
            continue
        oldest_candidates = [
            dt for dt in (p_oldest, prop_oldest, r_oldest, f_oldest) if dt is not None
        ]
        assert oldest_candidates
        all_samples.sort(key=lambda item: (item.eligible_at, item.occurrence_id))
        pending.append(
            LinePendingWork(
                line=line_name,
                line_id=lid,
                due=total_due,
                oldest_eligible_at=min(oldest_candidates),
                pending_count=p_count,
                proposal_open_count=live_proposal_count,
                review_required_count=r_count,
                failed_count=f_count,
                oldest_obligations=tuple(all_samples[:_NEXT_OBLIGATION_SAMPLE_LIMIT]),
            )
        )
    # Each listed gap's missed timer instants, read after the store lock is released.
    by_line: dict[str, list[LineCoverageGap]] = {}
    for gap in gaps:
        by_line.setdefault(gap.line, []).append(gap)
    counted = {
        id(gap): missed
        for line, held in by_line.items()
        for gap, missed in zip(
            held,
            _timer_misses(instance, line, [(gap.since, gap.until) for gap in held]),
            strict=True,
        )
    }
    return tuple(replace(gap, missed=counted[id(gap)]) for gap in gaps), tuple(pending)


def service_dispatch_line(
    instance: PlaybillInstance,
    line: str,
    request: LineDispatchRequest,
    *,
    actor: GovernedActorContext,
    now: datetime,
    caller_rung: int,
    provider_runtime_operator: Any = None,
    workspace_file_reader: Any = None,
    session_id: str | None = None,
    pinned_line_artifact_digest: str | None = None,
    pinned_trigger_pins: dict[str, str] | None = None,
    before_admission: Callable[[], tuple[GovernedActorContext, int]] | None = None,
) -> LineDispatchResult:
    """Admit pending occurrences, explicitly or for one armed segment.

    `session_id` limits dispatch to the work that armed segment matched itself,
    under the Line and Trigger versions it is pinned to. An occurrence whose
    Trigger changed or no longer aims at the Line is superseded: it was matched
    under a schedule that no longer holds. `before_admission` runs immediately
    before each admission and returns the actor and caller rung that admission
    uses -- authority is re-resolved every time, never carried over -- or
    raises :class:`LineArmAuthorityLost`, leaving the occurrence pending. The
    admission record itself is ordered against a disarm.
    """

    instance.require_writable()
    coordinate = instance.accepted_coordinate()
    accepted = _accepted_line_by_reference(instance, coordinate=coordinate, reference=line)
    # Dispatch runs what the Line can do, so it needs the tier those runs need.
    require_run_permission(
        "cruxible_line_dispatch",
        target_rung=line_run_target_rung(instance, line),
        caller_rung=caller_rung,
    )
    identity, epoch = line_identity_digest(accepted.line.identity), accepted.line.occurrence_epoch
    if not dispatch_root(instance).exists():
        return LineDispatchResult()
    reconcile_line_obligations(instance, identity, actor=actor, now=now)
    store = LineDispatchStore(instance)
    if request.resolve:
        assert request.occurrence_id is not None and request.resolution_note is not None
        note = request.resolution_note.strip()
        with line_admission_guard(instance.root, identity):
            with store.locked() as conn:
                resolved_row = conn.execute(
                    "SELECT epoch,disposition,run_id,obligation_state,proposal_id FROM pending "
                    "WHERE line_id=? AND occurrence_id=? ORDER BY epoch DESC LIMIT 1",
                    (identity, request.occurrence_id),
                ).fetchone()
            if resolved_row is None:
                raise ExecutionError(
                    f"no recorded obligation for occurrence {request.occurrence_id!r} on {line}"
                )
            row_epoch = int(resolved_row[0])
            row_disp = str(resolved_row[1])
            row_run_id = resolved_row[2]
            row_obl = str(resolved_row[3])
            row_pid = resolved_row[4]
            if row_obl == "proposal_open" and row_pid is not None:
                live_state, _status, _note = _proposal_terminal_obligation(instance, str(row_pid))
                if live_state == "proposal_open":
                    raise ExecutionError(
                        f"obligation {request.occurrence_id!r} has open proposal {row_pid}; "
                        "approve, reject, or withdraw the proposal instead of resolving"
                    )
                row_obl = live_state
            if row_obl == "pending":
                raise ExecutionError(
                    f"occurrence {request.occurrence_id!r} is still pending; dispatch it first"
                )
            if row_obl in {"settled", "no_changes", "reviewed", "closed"}:
                return LineDispatchResult(
                    items=(
                        LineDispatchItem(
                            occurrence_id=request.occurrence_id,
                            status="admitted" if row_disp == "admitted" else "rejected",
                            run_id=row_run_id,
                            obligation_state=cast(LineObligationState, row_obl),
                            proposal_id=row_pid,
                            detail=f"Obligation is already closed ({row_obl}).",
                        ),
                    )
                )
            with store.locked() as conn:
                store.append(
                    conn,
                    "obligation_updated",
                    {
                        "line_id": identity,
                        "epoch": row_epoch,
                        "occurrence_id": request.occurrence_id,
                        "run_id": row_run_id,
                        "proposal_id": row_pid,
                        "obligation_state": "reviewed",
                        "gate_code": "reviewed",
                        "repair": note,
                    },
                    actor=actor,
                    now=now,
                )
        return LineDispatchResult(
            items=(
                LineDispatchItem(
                    occurrence_id=request.occurrence_id,
                    status="admitted" if row_disp == "admitted" else "rejected",
                    run_id=row_run_id,
                    obligation_state="reviewed",
                    proposal_id=row_pid,
                    detail=note,
                ),
            )
        )
    with store.locked() as conn:
        sql = "SELECT payload FROM pending WHERE line_id=?"
        args: list[Any] = [identity]
        if session_id is not None:
            sql += " AND session_id=?"
            args.append(session_id)
        if not request.retry:
            sql += " AND disposition='pending'"
        if request.occurrence_id:
            sql += " AND occurrence_id=?"
            args.append(request.occurrence_id)
        if request.cursor is not None:
            after = _dispatch_cursor_key(request.cursor)
            sql += " AND (eligible_at>? OR (eligible_at=? AND occurrence_id>?))"
            args.extend((after[0], after[0], after[1]))
        rows = conn.execute(
            sql + " ORDER BY eligible_at,occurrence_id LIMIT ?", (*args, request.limit)
        ).fetchall()
    # Keyset over (eligible_at, occurrence_id): a page continues past every row
    # it attempted, so a row that stays blocked is reported once per drain.
    page_cursor = None
    if len(rows) == request.limit and rows:
        last = json.loads(rows[-1][0])
        page_cursor = _dispatch_cursor(
            str(format_datetime(_instant(last["occurrence"]["eligible_at"]))),
            last["occurrence"]["occurrence_id"],
        )
    results = []
    for row in rows:
        data = json.loads(row[0])
        epoch = data["occurrence_epoch"]
        occurrence = LineTriggerOccurrence.model_validate(data["occurrence"])
        if occurrence.eligible_at > now:
            results.append(
                LineDispatchItem(
                    occurrence_id=occurrence.occurrence_id,
                    status="pending",
                    detail="The bound window has not closed.",
                )
            )
            continue
        with line_admission_guard(instance.root, identity):
            # Another dispatcher may have closed this row after our initial selection.
            with store.locked() as conn:
                latest = conn.execute(
                    "SELECT disposition,payload FROM pending WHERE line_id=? AND epoch=? "
                    "AND occurrence_id=?",
                    (identity, epoch, occurrence.occurrence_id),
                ).fetchone()
                disposition, data = latest[0], json.loads(latest[1])
            if disposition != "pending" and not request.retry:
                continue
            refusal: ProcedureAdmissionRefusal | ProcedureNodeRefusal | None = None
            status: Literal["blocked", "rejected", "superseded"] = "blocked"
            prior = next(
                iter(_line_admissions(instance, accepted, occurrence_id=occurrence.occurrence_id)),
                None,
            )
            run_id, detail = (prior.run_id if prior else None), None
            executed_state: ProcedureRunStateV2 | None = None
            if prior is None:
                current_coordinate = instance.accepted_coordinate()
                current = _accepted_line_by_reference(
                    instance, coordinate=current_coordinate, reference=line
                )
                current_triggers = line_triggers(instance, current, coordinate=current_coordinate)
                trigger = next(
                    (
                        item
                        for item in current_triggers
                        if item.trigger.identity.qualified == data.get("trigger")
                    ),
                    None,
                )
                if request.retry and current.line.occurrence_epoch == epoch:
                    # The exact event/window is unchanged. Only an explicit retry
                    # may bind a successor Line; retain that decision before admission.
                    data.update(
                        line_artifact_digest=current.artifact_digest,
                        coordinate=AcceptedCoordinate.from_internal(
                            instance.accepted_coordinate()
                        ).model_dump(mode="json"),
                    )
                    with store.locked() as conn:
                        store.append(conn, "reconciled", data, actor=actor, now=now)
                if pinned_line_artifact_digest is not None and (
                    current.artifact_digest != pinned_line_artifact_digest
                    or data["line_artifact_digest"] != pinned_line_artifact_digest
                ):
                    # Automatic dispatch runs only the version it was armed under;
                    # the occurrence stays pending for an explicit decision.
                    raise LineArmAuthorityLost("line_changed", _LINE_CHANGED)
                if (
                    pinned_trigger_pins is not None
                    and line_trigger_pins(current_triggers) != pinned_trigger_pins
                ):
                    raise LineArmAuthorityLost("trigger_changed", _TRIGGER_CHANGED)
                if data.get("trigger") is not None and (
                    trigger is None or trigger.artifact_digest != data["trigger_artifact_digest"]
                ):
                    refusal = ProcedureAdmissionRefusal(
                        code="line_binding_superseded",
                        repair=served_repair_for_refusal("line_binding_superseded"),
                        message=(
                            "The pending occurrence was matched by a Trigger that has since "
                            "changed or no longer aims at this Line; evaluate the Line's "
                            "current Triggers."
                        ),
                    )
                    status = "superseded"
                    detail = refusal.message
                elif current.artifact_digest != data["line_artifact_digest"]:
                    refusal = ProcedureAdmissionRefusal(
                        code="line_binding_superseded",
                        repair=served_repair_for_refusal("line_binding_superseded"),
                        message=(
                            "The pending occurrence binds a superseded Line. Explicit "
                            "retry is required within the same epoch; evaluate a changed "
                            "epoch separately."
                        ),
                    )
                    status = "superseded"
                    detail = refusal.message
                else:
                    binding = occurrence.binding
                    run_actor, run_rung = (
                        (actor, caller_rung) if before_admission is None else before_admission()
                    )
                    gate = (
                        None
                        if session_id is None
                        else LINE_ARM_ADMISSION_GATE.set(
                            partial(_segment_gate, instance, identity, session_id)
                        )
                    )
                    try:
                        result = service_run_playbill_line(
                            instance,
                            path_identity_digest=line,
                            request=LineRunRequest(
                                line=line, occurrence_id=occurrence.occurrence_id
                            ),
                            trigger_fire=None
                            if binding is None
                            else TriggerFire(
                                trigger=binding.trigger.name,
                                event=binding.event,
                                generation=binding.generation,
                            ),
                            actor_context=run_actor,
                            caller_rung=run_rung,
                            provider_runtime_operator=provider_runtime_operator,
                            workspace_file_reader=workspace_file_reader,
                            daemon_clock=SimpleNamespace(now=lambda: now),
                            occurrence_basis_time=occurrence.eligible_at,
                            expected_line_artifact_digest=data["line_artifact_digest"],
                            expected_trigger_artifact_digest=data.get("trigger_artifact_digest"),
                            expected_trigger_pins=pinned_trigger_pins,
                            allow_backfill=bool(data.get("backfill", False)),
                        )
                        executed_state = result
                        # The journal, not the execution response, establishes admission.
                        admitted = next(
                            iter(
                                _line_admissions(
                                    instance, current, occurrence_id=occurrence.occurrence_id
                                )
                            ),
                            None,
                        )
                        run_id = admitted.run_id if admitted else None
                        if run_id is None:
                            if isinstance(
                                result.terminal,
                                (ProcedureAdmissionRefusal, ProcedureNodeRefusal),
                            ):
                                refusal = result.terminal
                                detail = refusal.message
                                if refusal.code in {
                                    "trigger_event_precedes_acceptance",
                                    "trigger_capture_stale",
                                    "trigger_capture_over_budget",
                                    "trigger_capture_unavailable",
                                    "trigger_capture_forbidden",
                                    "trigger_capture_invalid",
                                }:
                                    status = "rejected"
                                elif refusal.code == "line_binding_superseded":
                                    status = "superseded"
                            else:
                                detail = "No durable admission was produced."
                    except LineArmSegmentEnded:
                        raise
                    except LineTriggersChanged as exc:
                        raise LineArmAuthorityLost("trigger_changed", _TRIGGER_CHANGED) from exc
                    except LineVersionChanged as exc:
                        if pinned_line_artifact_digest is None:
                            # An explicit dispatch keeps the occurrence pending; the
                            # next pass reconciles it against the current Line.
                            detail = str(exc)
                        else:
                            raise LineArmAuthorityLost("line_changed", _LINE_CHANGED) from exc
                    except RequestRefusedError as exc:
                        refusal = ProcedureAdmissionRefusal(
                            code=cast(ProcedureAdmissionRefusalCode, exc.error_code),
                            message=str(exc),
                            repair=cast(ServedRepair, exc.repair),
                        )
                        detail = refusal.message
                    except ExecutionError as exc:
                        detail = str(exc)
                    finally:
                        if gate is not None:
                            LINE_ARM_ADMISSION_GATE.reset(gate)
            obligation_state: LineObligationState | None = None
            proposal_id: str | None = None
            gate_code: str | None = None
            repair_text: str | None = None
            written_coordinate: str | None = None
            gate_outcome: GateOutcome | None = None
            if run_id is not None:
                (
                    obligation_state,
                    proposal_id,
                    gate_code,
                    repair_text,
                    written_coordinate,
                    gate_outcome,
                ) = _obligation_from_run_id(
                    instance,
                    run_id,
                    run_state=(
                        executed_state
                        if executed_state is not None and executed_state.run_id == run_id
                        else None
                    ),
                )
            elif status == "rejected":
                obligation_state = "review_required"
                gate_code = refusal.code if refusal is not None else "dispatch_rejected"
                served_repair = (
                    _format_served_repair(refusal.repair) if refusal is not None else None
                )
                repair_text = (
                    served_repair or detail or (refusal.message if refusal is not None else None)
                )
                gate_outcome = GateOutcome(
                    status="review_required",
                    cause="policy_refusal",
                    code=gate_code,
                    message=detail,
                    repair=repair_text,
                    retryable=False,
                )
            elif status == "superseded":
                obligation_state = "closed"
            else:
                obligation_state = "pending"
            with store.locked() as conn:
                if run_id is not None:
                    store.append(
                        conn,
                        "admitted",
                        dict(
                            line_id=identity,
                            epoch=epoch,
                            occurrence_id=occurrence.occurrence_id,
                            run_id=run_id,
                            obligation_state=obligation_state or "settled",
                            proposal_id=proposal_id,
                            gate_code=gate_code,
                            repair=repair_text,
                            written_coordinate=written_coordinate,
                        ),
                        actor=actor,
                        now=now,
                    )
                else:
                    store.append(
                        conn,
                        "closed" if status in {"rejected", "superseded"} else "dispatch_refused",
                        dict(
                            line_id=identity,
                            epoch=epoch,
                            occurrence_id=occurrence.occurrence_id,
                            detail=detail,
                            status=status,
                            gate_code=gate_code,
                            repair=repair_text,
                            refusal=refusal.model_dump(mode="json") if refusal else None,
                        ),
                        actor=actor,
                        now=now,
                    )
            if run_id is not None and gate_code == "inbox_review":
                # A disposition can race the gap between posting and admission.
                if resolve_disposed_inbox_run(instance, run_id, actor=actor, now=now):
                    obligation_state = "reviewed"
            results.append(
                LineDispatchItem(
                    occurrence_id=occurrence.occurrence_id,
                    status="admitted" if run_id else status,
                    run_id=run_id,
                    detail=detail,
                    refusal=refusal,
                    obligation_state=obligation_state,
                    proposal_id=proposal_id,
                    written_coordinate=written_coordinate,
                    gate_outcome=gate_outcome,
                )
            )
    return LineDispatchResult(items=tuple(results), cursor=page_cursor)


def _dispatch_cursor(eligible_at: str, occurrence_id: str) -> str:
    return base64.urlsafe_b64encode(
        canonical_bytes({"eligible_at": eligible_at, "occurrence_id": occurrence_id})
    ).decode("ascii")


def _dispatch_cursor_key(cursor: str) -> tuple[str, str]:
    try:
        decoded = json.loads(base64.urlsafe_b64decode(cursor.encode("ascii")))
        key = (decoded["eligible_at"], decoded["occurrence_id"])
        if not all(isinstance(part, str) for part in key) or set(decoded) != {
            "eligible_at",
            "occurrence_id",
        }:
            raise ValueError("cursor fields")
    except (ValueError, KeyError, TypeError) as exc:
        raise ExecutionError("dispatch cursor must be one a previous dispatch returned") from exc
    return key
