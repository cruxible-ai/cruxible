"""Structured top-level gate outcome contract for Line and Runbook runs (F6.2).

Every completed Line run (``ProcedureRunState`` / ``ProcedureRunStateV2``) and
Runbook run (``RunbookRunResult``) exposes one top-level ``GateOutcome`` with a
closed four-state verdict (``settled``, ``no_changes``, ``review_required``,
``operational_failure``), exact cause and code, affected identities, written
coordinate or pending proposal IDs, repair hint, and explicit retryability.

Declared domain refusals (provider ``decline(...)``) and policy/mandate/budget
stops classify as ``review_required`` with ``retryable=False``; unknown
exceptions and runtime/operational crashes remain ``operational_failure`` with
``retryable=True``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Literal, TypeAlias

from pydantic import BaseModel, ConfigDict, Field

GateOutcomeStatus: TypeAlias = Literal[
    "settled",
    "no_changes",
    "review_required",
    "operational_failure",
]

GateOutcomeCause: TypeAlias = Literal[
    "settled",
    "no_changes",
    "proposal_pending",
    "outside_mandate_scope",
    "declared_domain_refusal",
    "policy_refusal",
    "attention_required",
    "halted",
    "operational_failure",
]

_SETTLE_OUTSIDE_MANDATE_SCOPE = "cruxible.settle.outside_mandate_scope"
_MAX_AFFECTED_IDENTITIES = 256


class _StrictGateModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class GateOutcome(_StrictGateModel):
    """Single top-level structured outcome for a Line or Runbook gate run."""

    tag: Literal["cruxible-gate-outcome-v1"] = "cruxible-gate-outcome-v1"
    status: GateOutcomeStatus
    cause: GateOutcomeCause
    code: str | None = Field(default=None, exclude_if=lambda value: value is None)
    message: str | None = Field(default=None, exclude_if=lambda value: value is None)
    affected_identities: tuple[str, ...] = Field(default=(), exclude_if=lambda value: not value)
    written_coordinate: str | None = Field(default=None, exclude_if=lambda value: value is None)
    proposal_id: str | None = Field(default=None, exclude_if=lambda value: value is None)
    proposal_ids: tuple[str, ...] = Field(default=(), exclude_if=lambda value: not value)
    repair: str | None = Field(default=None, exclude_if=lambda value: value is None)
    retryable: bool = False
    completed_steps: int | None = Field(default=None, exclude_if=lambda value: value is None)
    stopped_at_step: int | None = Field(default=None, exclude_if=lambda value: value is None)


def _dedupe_strings(
    values: Sequence[object], *, limit: int = _MAX_AFFECTED_IDENTITIES
) -> tuple[str, ...]:
    out: list[str] = []
    seen: set[str] = set()
    for item in values:
        if not isinstance(item, str):
            continue
        cleaned = item.strip()
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        out.append(cleaned)
        if len(out) >= limit:
            break
    return tuple(out)


def _extract_affected_identities(details: object) -> tuple[str, ...]:
    if not isinstance(details, Mapping):
        return ()
    raw = details.get("affected_identities")
    if isinstance(raw, (list, tuple)):
        return _dedupe_strings(raw)
    if isinstance(raw, str) and raw.strip():
        return (raw.strip(),)
    return ()


def _format_served_repair(repair: object) -> str | None:
    if repair is None:
        return None
    if isinstance(repair, str):
        return repair.strip() or None
    command = getattr(repair, "command", None)
    if isinstance(command, str) and command.strip():
        return command.strip()
    operation = getattr(repair, "operation", None)
    if isinstance(operation, str) and operation.strip():
        return operation.strip()
    hand_edit = getattr(repair, "hand_edit", None)
    if hand_edit is not None:
        target = getattr(hand_edit, "target", None)
        required = getattr(hand_edit, "required_change", None)
        if isinstance(required, str) and required.strip():
            return f"{required} ({target})" if isinstance(target, str) and target else required
    return None


def _extract_repair(
    details: object, served_repair: object, *, prefer_detail: bool = False
) -> str | None:
    detail_repair: str | None = None
    if isinstance(details, Mapping):
        raw = details.get("repair")
        if isinstance(raw, str) and raw.strip():
            detail_repair = raw.strip()
    if prefer_detail and detail_repair is not None:
        return detail_repair
    if detail_repair is not None:
        return detail_repair
    return _format_served_repair(served_repair)


def _outside_scope_predicates(egresses: Sequence[Any]) -> tuple[str, ...]:
    predicates: list[str] = []
    for egress in egresses:
        for gap in getattr(egress, "outside_scope", ()) or ():
            ct = getattr(gap, "claim_type", None)
            if isinstance(ct, str) and ct:
                predicates.append(ct.removeprefix("ClaimType:"))
    return tuple(sorted(set(predicates)))


def _egress_affected_identities(egresses: Sequence[Any]) -> tuple[str, ...]:
    found: list[str] = []
    # Surface ClaimType names first so outside-mandate-scope findings always identify
    # the missing ClaimTypes alongside CLM-* target paths even under large batches.
    for egress in egresses:
        for gap in getattr(egress, "outside_scope", ()) or ():
            ct = getattr(gap, "claim_type", None)
            if isinstance(ct, str):
                found.append(ct)
    for egress in egresses:
        for path in getattr(egress, "target_paths", ()) or ():
            if isinstance(path, str):
                found.append(path)
    return _dedupe_strings(found, limit=64)


def _fold_terminal_egresses(
    egresses: Sequence[Any],
) -> tuple[str | None, tuple[str, ...], bool, str | None, Any]:
    settled_oid: str | None = None
    proposal_ids: list[str] = []
    outside_scope_fallback = False
    fallback_reason: str | None = None
    undelivered: Any = None

    for egress in egresses:
        verdict = getattr(egress, "verdict", None)
        if verdict != "delivered":
            if undelivered is None:
                undelivered = egress
            continue
        settle_outcome = getattr(egress, "settle_outcome", None)
        if settle_outcome == "settled":
            oid = getattr(egress, "accepted_git_oid", None)
            if isinstance(oid, str) and oid:
                settled_oid = oid
            continue
        pid = getattr(egress, "proposal_id", None)
        if isinstance(pid, str) and pid:
            proposal_ids.append(pid)
        else:
            kept = getattr(egress, "line_open_proposal", None)
            kept_pid = getattr(kept, "proposal_id", None)
            if isinstance(kept_pid, str) and kept_pid:
                proposal_ids.append(kept_pid)
        reason = getattr(egress, "fallback_reason", None)
        if isinstance(reason, str) and reason:
            if fallback_reason is None:
                fallback_reason = reason
            if reason == _SETTLE_OUTSIDE_MANDATE_SCOPE:
                outside_scope_fallback = True

    return (
        settled_oid,
        tuple(dict.fromkeys(proposal_ids)),
        outside_scope_fallback,
        fallback_reason,
        undelivered,
    )


def gate_outcome_for_procedure_run(state: Any) -> GateOutcome | None:
    """Derive the single top-level ``GateOutcome`` from a Line or Procedure run state.

    Returns ``None`` while the run is still ``running``.
    """

    status = getattr(state, "status", None)
    if status == "running" or status is None:
        return None

    is_withheld = getattr(state, "withheld", None) is not None
    terminal = getattr(state, "terminal", None)
    details = None if is_withheld else getattr(terminal, "details", None)
    egresses = tuple(getattr(state, "terminal_egress", ()) or ())
    (
        settled_oid,
        unique_proposals,
        outside_scope_fallback,
        fallback_reason,
        undelivered,
    ) = _fold_terminal_egresses(egresses)

    if status in {"operational_failed", "internal_failed"}:
        code = getattr(terminal, "code", None) or status
        if unique_proposals:
            primary_proposal = unique_proposals[0]
            outside_preds = () if is_withheld else _outside_scope_predicates(egresses)
            outside_hint = f" (ClaimTypes: {', '.join(outside_preds)})" if outside_preds else ""
            return GateOutcome(
                status="review_required",
                cause="outside_mandate_scope" if outside_scope_fallback else "proposal_pending",
                code=fallback_reason or (str(code) if code is not None else None),
                message=(
                    f"{code}: details withheld (body_restricted)"
                    if is_withheld
                    else (
                        f"Changes fell outside live settle Mandate scope{outside_hint} and opened "
                        f"proposal {primary_proposal}."
                        if outside_scope_fallback
                        else f"Recovered or retained proposal {primary_proposal} awaits review."
                    )
                ),
                affected_identities=() if is_withheld else _egress_affected_identities(egresses),
                written_coordinate=settled_oid,
                proposal_id=primary_proposal,
                proposal_ids=unique_proposals,
                repair=f"cruxible proposal review {primary_proposal}",
                retryable=False,
            )
        if code == "terminal_egress_recovered" and undelivered is None and settled_oid is not None:
            return GateOutcome(
                status="settled",
                cause="settled",
                code=str(code),
                written_coordinate=settled_oid,
                retryable=False,
            )
        if (
            code == "terminal_egress_recovered"
            and undelivered is not None
            and getattr(undelivered, "verdict", None) == "refused"
        ):
            ref_code = getattr(undelivered, "refusal_code", None) or "egress_refused"
            return GateOutcome(
                status="review_required",
                cause="policy_refusal",
                code=str(ref_code),
                message=(
                    f"{ref_code}: details withheld (body_restricted)"
                    if is_withheld
                    else f"Recovered terminal {undelivered.node_id!r} did not deliver "
                    f"({undelivered.verdict})."
                ),
                affected_identities=() if is_withheld else _egress_affected_identities(egresses),
                written_coordinate=settled_oid,
                retryable=False,
            )
        message = getattr(terminal, "message", None)
        if is_withheld:
            message = f"{code}: details withheld (body_restricted)"
            repair = _format_served_repair(getattr(terminal, "repair", None))
        else:
            cause_obj = getattr(terminal, "cause", None)
            cause_msg = getattr(cause_obj, "message", None)
            if isinstance(cause_msg, str) and cause_msg.strip():
                message = (
                    f"{message}: {cause_msg}" if message and cause_msg not in message else cause_msg
                )
            repair = _extract_repair(details, getattr(terminal, "repair", None))
        retryable = False if settled_oid is not None else bool(getattr(terminal, "retryable", True))
        return GateOutcome(
            status="operational_failure",
            cause="operational_failure",
            code=str(code),
            message=str(message) if message is not None else None,
            affected_identities=() if is_withheld else _extract_affected_identities(details),
            written_coordinate=settled_oid,
            repair=repair,
            retryable=retryable,
        )

    if status == "halted":
        reason = getattr(terminal, "reason", None)
        message = (
            "halted: details withheld (body_restricted)"
            if is_withheld
            else getattr(terminal, "message", None)
        )
        return GateOutcome(
            status="review_required",
            cause="halted",
            code=str(reason) if isinstance(reason, str) and reason else "halted",
            message=str(message) if message is not None else None,
            retryable=False,
        )

    if status == "admission_refused":
        code = getattr(terminal, "code", None) or "admission_refused"
        message = (
            f"{code}: details withheld (body_restricted)"
            if is_withheld
            else getattr(terminal, "message", None)
        )
        repair = (
            _format_served_repair(getattr(terminal, "repair", None))
            if is_withheld
            else _extract_repair(details, getattr(terminal, "repair", None), prefer_detail=True)
        )
        return GateOutcome(
            status="review_required",
            cause="policy_refusal",
            code=str(code),
            message=str(message) if message is not None else None,
            affected_identities=() if is_withheld else _extract_affected_identities(details),
            repair=repair,
            retryable=False,
        )

    if status == "node_refused":
        raw_code = getattr(terminal, "code", None) or "node_refused"
        detail_code = getattr(terminal, "detail_code", None)
        is_declared_domain = (
            raw_code == "operation_refused" and isinstance(detail_code, str) and bool(detail_code)
        )
        code = detail_code if is_declared_domain else (detail_code or raw_code)
        if is_withheld:
            message = f"{code}: details withheld (body_restricted)"
            repair = _format_served_repair(getattr(terminal, "repair", None))
        else:
            message = getattr(terminal, "message", None)
            if (not message or message == "Provider invocation refused.") and isinstance(
                details, Mapping
            ):
                reason = details.get("reason")
                if isinstance(reason, str) and reason.strip():
                    message = reason.strip()
            repair = _extract_repair(details, getattr(terminal, "repair", None), prefer_detail=True)
        return GateOutcome(
            status="review_required",
            cause="declared_domain_refusal" if is_declared_domain else "policy_refusal",
            code=str(code),
            message=str(message) if message is not None else None,
            affected_identities=() if is_withheld else _extract_affected_identities(details),
            repair=repair,
            retryable=False,
        )

    if status == "succeeded":
        if undelivered is not None:
            ref_code = getattr(undelivered, "refusal_code", None) or f"egress_{undelivered.verdict}"
            return GateOutcome(
                status="review_required",
                cause="policy_refusal",
                code=str(ref_code),
                message=(
                    f"{ref_code}: details withheld (body_restricted)"
                    if is_withheld
                    else (
                        f"Terminal {undelivered.node_id!r} did not deliver ({undelivered.verdict})."
                    )
                ),
                affected_identities=() if is_withheld else _egress_affected_identities(egresses),
                written_coordinate=settled_oid,
                proposal_id=unique_proposals[0] if unique_proposals else None,
                proposal_ids=unique_proposals,
                retryable=False,
            )

        if unique_proposals:
            primary_proposal = unique_proposals[0]
            outside_preds = () if is_withheld else _outside_scope_predicates(egresses)
            outside_hint = f" (ClaimTypes: {', '.join(outside_preds)})" if outside_preds else ""
            return GateOutcome(
                status="review_required",
                cause="outside_mandate_scope" if outside_scope_fallback else "proposal_pending",
                code=fallback_reason,
                message=(
                    f"Changes fell outside live settle Mandate scope{outside_hint} and opened "
                    f"proposal {primary_proposal}."
                    if outside_scope_fallback
                    else f"Changes await review in proposal {primary_proposal}."
                ),
                affected_identities=() if is_withheld else _egress_affected_identities(egresses),
                written_coordinate=settled_oid,
                proposal_id=primary_proposal,
                proposal_ids=unique_proposals,
                repair=f"cruxible proposal review {primary_proposal}",
                retryable=False,
            )

        counts = getattr(state, "counts", None)
        needs_attention = bool(getattr(counts, "needs_attention", False))

        if settled_oid is not None:
            if needs_attention:
                return GateOutcome(
                    status="review_required",
                    cause="attention_required",
                    message=(
                        f"Settled accepted generation {settled_oid}, but the run also reported "
                        "items needing attention (incomplete input, refused items, or inbox "
                        "findings)."
                    ),
                    affected_identities=()
                    if is_withheld
                    else _egress_affected_identities(egresses),
                    written_coordinate=settled_oid,
                    repair="Inspect run findings with cruxible next or cruxible get.",
                    retryable=False,
                )
            return GateOutcome(
                status="settled",
                cause="settled",
                written_coordinate=settled_oid,
                retryable=False,
            )

        if needs_attention:
            return GateOutcome(
                status="review_required",
                cause="attention_required",
                message=(
                    "Run succeeded without settling writes, with incomplete input, refused items, "
                    "or inbox findings needing attention."
                ),
                affected_identities=() if is_withheld else _egress_affected_identities(egresses),
                repair="Inspect run findings with cruxible next or cruxible get.",
                retryable=False,
            )

        return GateOutcome(
            status="no_changes",
            cause="no_changes",
            retryable=False,
        )

    return GateOutcome(
        status="operational_failure",
        cause="operational_failure",
        code=str(status),
        retryable=True,
    )


def gate_outcome_for_runbook_run(result: Any) -> GateOutcome:
    """Derive the single top-level ``GateOutcome`` from a ``RunbookRunResult``."""

    steps = tuple(getattr(result, "steps", ()) or ())
    completed_steps = 0
    last_written_oid: str | None = None
    all_proposals: list[str] = []

    for step in steps:
        st = getattr(step, "status", None)
        if st in {"succeeded", "fired", "skipped"}:
            completed_steps += 1
        step_oid = getattr(step, "accepted_git_oid", None)
        step_gate = getattr(step, "gate_outcome", None)
        if isinstance(step_oid, str) and step_oid:
            last_written_oid = step_oid
        elif step_gate is not None and isinstance(step_gate.written_coordinate, str):
            last_written_oid = step_gate.written_coordinate
        for pid in getattr(step, "proposal_ids", ()) or ():
            if isinstance(pid, str) and pid:
                all_proposals.append(pid)

    unique_proposals = tuple(dict.fromkeys(all_proposals))
    primary_proposal = unique_proposals[0] if unique_proposals else None
    runbook_status = getattr(result, "status", "completed")
    stopped_at_step = getattr(result, "stopped_at_step", None)
    stop_reason = getattr(result, "stop_reason", None)

    if runbook_status == "stopped":
        stopping_step: Any = None
        for step in steps:
            if (
                getattr(step, "step", None) == stopped_at_step
                and getattr(step, "status", None) != "not_run"
            ):
                stopping_step = step
        step_gate = (
            getattr(stopping_step, "gate_outcome", None) if stopping_step is not None else None
        )
        if step_gate is not None:
            written = step_gate.written_coordinate or last_written_oid
            merged_proposals = tuple(dict.fromkeys((*unique_proposals, *step_gate.proposal_ids)))
            return GateOutcome(
                status=step_gate.status,
                cause=step_gate.cause,
                code=step_gate.code,
                message=step_gate.message,
                affected_identities=step_gate.affected_identities,
                written_coordinate=written,
                proposal_id=merged_proposals[0] if merged_proposals else step_gate.proposal_id,
                proposal_ids=merged_proposals,
                repair=step_gate.repair,
                retryable=step_gate.retryable,
                completed_steps=completed_steps,
                stopped_at_step=stopped_at_step,
            )

        step_status = getattr(stopping_step, "status", None) if stopping_step is not None else None
        step_code = getattr(stopping_step, "code", None) if stopping_step is not None else None
        step_message = (
            getattr(stopping_step, "message", None) if stopping_step is not None else None
        )
        step_affected = (
            tuple(getattr(stopping_step, "affected_identities", ()) or ())
            if stopping_step is not None
            else ()
        )
        step_repair = getattr(stopping_step, "repair", None) if stopping_step is not None else None

        if step_status == "proposed" or stop_reason == "step_proposed":
            return GateOutcome(
                status="review_required",
                cause="proposal_pending",
                code=step_code,
                message=step_message
                or (
                    f"Runbook stopped at step {stopped_at_step} for proposal review "
                    f"({primary_proposal})."
                    if primary_proposal is not None
                    else f"Runbook stopped at step {stopped_at_step} for proposal review."
                ),
                affected_identities=step_affected,
                written_coordinate=last_written_oid,
                proposal_id=primary_proposal,
                proposal_ids=unique_proposals,
                repair=step_repair
                or (f"cruxible proposal review {primary_proposal}" if primary_proposal else None),
                retryable=False,
                completed_steps=completed_steps,
                stopped_at_step=stopped_at_step,
            )

        if step_status in {"not_enabled", "unavailable"} or stop_reason in {
            "line_not_enabled",
            "target_unavailable",
        }:
            return GateOutcome(
                status="review_required",
                cause="policy_refusal",
                code=step_code or stop_reason,
                message=step_message,
                affected_identities=step_affected,
                written_coordinate=last_written_oid,
                proposal_id=primary_proposal,
                proposal_ids=unique_proposals,
                repair=step_repair,
                retryable=False,
                completed_steps=completed_steps,
                stopped_at_step=stopped_at_step,
            )

        return GateOutcome(
            status="operational_failure",
            cause="operational_failure",
            code=step_code or stop_reason or "step_failed",
            message=step_message,
            affected_identities=step_affected,
            written_coordinate=last_written_oid,
            proposal_id=primary_proposal,
            proposal_ids=unique_proposals,
            repair=step_repair,
            retryable=True,
            completed_steps=completed_steps,
            stopped_at_step=stopped_at_step,
        )

    attention_steps = tuple(getattr(result, "attention_steps", ()) or ())
    if attention_steps:
        return GateOutcome(
            status="review_required",
            cause="attention_required",
            message=(
                f"Runbook completed with attention needed on step(s) "
                f"{', '.join(str(s) for s in attention_steps)}."
            ),
            written_coordinate=last_written_oid,
            proposal_id=primary_proposal,
            proposal_ids=unique_proposals,
            repair="Inspect run findings with cruxible next or cruxible get.",
            retryable=False,
            completed_steps=completed_steps,
        )

    if last_written_oid is not None:
        return GateOutcome(
            status="settled",
            cause="settled",
            written_coordinate=last_written_oid,
            proposal_id=primary_proposal,
            proposal_ids=unique_proposals,
            retryable=False,
            completed_steps=completed_steps,
        )

    if unique_proposals:
        return GateOutcome(
            status="review_required",
            cause="proposal_pending",
            proposal_id=primary_proposal,
            proposal_ids=unique_proposals,
            repair=f"cruxible proposal review {primary_proposal}",
            retryable=False,
            completed_steps=completed_steps,
        )

    return GateOutcome(
        status="no_changes",
        cause="no_changes",
        retryable=False,
        completed_steps=completed_steps,
    )


def gate_outcome_summary_line(outcome: GateOutcome) -> str:
    """Concise single-line gate summary suitable for CLI output and wake prompts."""

    parts: list[str] = [f"Gate: {outcome.status} ({outcome.cause})"]
    if outcome.code:
        parts.append(f"code={outcome.code}")
    if outcome.written_coordinate:
        parts.append(f"written={outcome.written_coordinate[:12]}")
    if outcome.proposal_ids:
        parts.append("proposals=" + ",".join(outcome.proposal_ids))
    elif outcome.proposal_id:
        parts.append(f"proposal={outcome.proposal_id}")
    if outcome.affected_identities:
        shown = ", ".join(outcome.affected_identities[:5])
        if len(outcome.affected_identities) > 5:
            shown += f" (+{len(outcome.affected_identities) - 5} more)"
        parts.append(f"affected=[{shown}]")
    parts.append(f"retryable={'true' if outcome.retryable else 'false'}")
    if outcome.repair:
        parts.append(f"repair={outcome.repair}")
    return "  ".join(parts)


__all__ = [
    "GateOutcome",
    "GateOutcomeCause",
    "GateOutcomeStatus",
    "gate_outcome_for_procedure_run",
    "gate_outcome_for_runbook_run",
    "gate_outcome_summary_line",
]
