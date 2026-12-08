"""Wave 3 F6.3 scale guard: O(delta) steady state for input obligations & baseline invalidation.

Two worlds differ 10x in closed obligation history and unrelated accepted Claims (20 vs 200):

1. ``capture_acquisition_and_obligation_dispatch``:
   Both worlds hold N historical closed Capture obligations in ``LineDispatchStore``.
   The measured delta lands ONE new Capture, runs ``service_match_listening_lines``,
   checks ``line_attention`` (``next``), dispatches the single new obligation, and
   verifies ``line_attention`` clears. Counted work must stay flat in N.

2. ``baseline_waiver_invalidation``:
   Both worlds hold N unrelated accepted Claims plus ONE baseline/waiver Claim
   ``policy-baseline`` with two downstream dependent Claims (``dep-1``, ``dep-2``).
   The measured delta revises ``policy-baseline`` and queries warm ``service_playbill_next``
   for ``claim_dependency_stale`` rows. Only the 2 affected downstream Claims are returned,
   and counted work must stay flat in N.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from cruxible_client.contracts.line_dispatch import LineDispatchRequest
from cruxible_client.contracts.procedures.line_specs import line_identity_digest
from cruxible_client.contracts.triggers import CaptureLandingSchedule
from cruxible_client.contracts.write import WriteRequest
from cruxible_core.consumers.next import NEXT_QUEUE
from cruxible_core.coverage.contracts import CoverageAccessProfile
from cruxible_core.exhaust.line_dispatch import LineDispatchStore
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.service.authoring.write_verbs import service_playbill_write
from cruxible_core.service.discovery.next import (
    NextRequest,
    service_playbill_next,
)
from cruxible_core.service.procedures.line_dispatch import (
    line_attention,
    reconcile_line_obligations,
    service_dispatch_line,
    service_enable_line,
    service_match_listening_lines,
)
from tests.core_support._write_support import KIND, caller, seed_write_surface
from tests.test_procedures.test_line_arming import LOCAL
from tests.test_procedures.test_line_triggers import SELECTOR, capture, line_world
from tests.test_procedures.test_procedure_run_surface import READ_TIME, _actor
from tests.test_scale._counters import counting, trace_sqlite
from tests.test_scale.test_scale_guard import RATIO, SLACK

SIZES = (20, 200)
COUNTED = ("sql_statements", "sql_vm_steps", "claim_parses", "git_blob_reads")


def _drain_next_worker(instance: PlaybillInstance, *, now: datetime) -> None:
    manager = SimpleNamespace(get=lambda _instance_id: instance)
    for _ in range(10):
        NEXT_QUEUE.match(instance, now=now, daemon_id="f63-scale")
        units = tuple(NEXT_QUEUE.due(instance, now=now))
        if not units:
            break
        for work in units:
            NEXT_QUEUE.run(manager, instance.descriptor.instance_id, work, now=now)


def _build_obligations_world(root: Path, history: int) -> tuple[PlaybillInstance, Any, Any, Any]:
    root.mkdir(parents=True, exist_ok=True)
    instance, line, accepted = line_world(root, CaptureLandingSchedule(event=SELECTOR))
    start = READ_TIME + timedelta(seconds=10)
    actor = _actor(instance)
    service_enable_line(
        instance,
        line.identity.name,
        principal=LOCAL,
        actor=actor,
        now=start,
        daemon_id="scale-daemon",
    )
    # Seed `history` closed Capture obligations in batches of 50 so setup is fast.
    cursor_time = start + timedelta(seconds=1)
    for idx in range(history):
        capture(
            instance,
            accepted,
            at=cursor_time,
            partition=f"run:hist-{idx}",
        )
        cursor_time += timedelta(seconds=1)
    match_at = cursor_time + timedelta(seconds=1)
    service_match_listening_lines(
        instance,
        actor=actor,
        now=match_at,
        daemon_id="scale-daemon",
    )
    # Drain all historical obligations in pages of 100 until closed.
    while True:
        batch = service_dispatch_line(
            instance,
            line.identity.name,
            LineDispatchRequest(limit=100),
            actor=actor,
            now=match_at + timedelta(seconds=1),
            caller_rung=3,
        )
        if not batch.items:
            break
    assert line_attention(instance, now=match_at + timedelta(seconds=2)) == ((), ())
    # Seed one held failed obligation and one held open-proposal obligation in BOTH
    # worlds so line_attention per-state counts/oldest samples and listening-tick
    # reconcile_line_obligations are exercised against 10x closed history.
    lid = line_identity_digest(line.identity)
    store = LineDispatchStore(instance)
    held_failed_at = match_at + timedelta(seconds=3)
    held_prop_at = match_at + timedelta(seconds=4)
    with store.locked() as conn:
        for occ_id, occ_at, obl_state, pid, code, repair_msg in (
            (
                "occ-held-failed",
                held_failed_at,
                "failed",
                None,
                "operational_failure",
                "Inspect held failed run.",
            ),
            (
                "occ-held-proposal",
                held_prop_at,
                "proposal_open",
                "prop-held-open-scale",
                "proposal_pending",
                "cruxible proposal review prop-held-open-scale",
            ),
        ):
            store.append(
                conn,
                "pending",
                {
                    "line": line.identity.qualified,
                    "line_identity_digest": lid,
                    "occurrence_epoch": line.occurrence_epoch,
                    "occurrence": {
                        "occurrence_id": occ_id,
                        "eligible_at": occ_at.isoformat().replace("+00:00", "Z"),
                    },
                    "session_id": None,
                    "trigger": "Trigger:scale-held",
                },
                actor=actor,
                now=occ_at,
            )
            store.append(
                conn,
                "admitted",
                {
                    "line_id": lid,
                    "epoch": line.occurrence_epoch,
                    "occurrence_id": occ_id,
                    "run_id": f"run-{occ_id}",
                    "obligation_state": obl_state,
                    "proposal_id": pid,
                    "gate_code": code,
                    "repair": repair_msg,
                },
                actor=actor,
                now=occ_at,
            )
    # Prime the proposal reconciliation watermark once before the measured steady-state delta.
    reconcile_line_obligations(instance, lid, actor=actor, now=match_at + timedelta(seconds=5))
    gaps_seeded, pending_seeded = line_attention(instance, now=match_at + timedelta(seconds=6))
    assert gaps_seeded == () and len(pending_seeded) == 1
    assert pending_seeded[0].failed_count == 1
    assert pending_seeded[0].proposal_open_count == 1
    assert pending_seeded[0].due == 2
    return instance, line, accepted, match_at + timedelta(seconds=10)


def _measure_obligation_delta(
    instance: PlaybillInstance, line: Any, accepted: Any, at: Any, suffix: str
) -> dict[str, Any]:
    actor = _actor(instance)
    capture(instance, accepted, at=at, partition=f"run:delta-{suffix}")
    service_match_listening_lines(
        instance,
        actor=actor,
        now=at + timedelta(seconds=1),
        daemon_id="scale-daemon",
    )
    # Also simulate a restart check (read-only line_attention) + dispatch of the 1 new input.
    dispatched = service_dispatch_line(
        instance,
        line.identity.name,
        LineDispatchRequest(limit=10),
        actor=actor,
        now=at + timedelta(seconds=2),
        caller_rung=3,
    )
    attention_after = line_attention(instance, now=at + timedelta(seconds=3))
    gaps_after, pending_after = attention_after
    return {
        "dispatched": len(dispatched.items),
        "states": [item.obligation_state for item in dispatched.items],
        "gaps_after": len(gaps_after),
        "pending_summary": [
            (w.due, w.pending_count, w.proposal_open_count, w.review_required_count, w.failed_count)
            for w in pending_after
        ],
    }


def _build_invalidation_world(root: Path, unrelated: int) -> tuple[PlaybillInstance, str]:
    root.mkdir(parents=True, exist_ok=True)
    instance, _owner = seed_write_surface(root)
    for start in range(0, unrelated, 50):
        changes: list[dict[str, Any]] = []
        for idx in range(start, min(start + 50, unrelated)):
            label = f"u{idx}"
            changes.append({"op": "create", "label": label, "subject_kind": KIND, "key": label})
            changes.append(
                {
                    "op": "set",
                    "subject": {"created": label},
                    "field": "status",
                    "value": "ready",
                }
            )
        out = service_playbill_write(
            instance,
            request=WriteRequest.model_validate(
                {"because": "Seed unrelated population.", "changes": changes}
            ),
            caller=caller(),
        )
        assert out.status == "accepted", out

    seeded = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": "Seed baseline waiver and two dependent advisories.",
                "changes": [
                    {
                        "op": "create",
                        "label": "base",
                        "subject_kind": KIND,
                        "key": "policy-baseline",
                    },
                    {
                        "op": "set",
                        "subject": {"created": "base"},
                        "field": "status",
                        "value": "ready",
                    },
                    {"op": "create", "label": "d1", "subject_kind": KIND, "key": "dep-1"},
                    {
                        "op": "set",
                        "subject": {"created": "d1"},
                        "field": "status",
                        "value": "ready",
                        "based_on": ["base#status"],
                    },
                    {"op": "create", "label": "d2", "subject_kind": KIND, "key": "dep-2"},
                    {
                        "op": "set",
                        "subject": {"created": "d2"},
                        "field": "status",
                        "value": "ready",
                        "based_on": ["base#status"],
                    },
                ],
            }
        ),
        caller=caller(),
    )
    assert seeded.status == "accepted", seeded
    _drain_next_worker(instance, now=datetime.now(UTC))
    return instance, f"{KIND}/policy-baseline"


def _measure_invalidation_delta(
    instance: PlaybillInstance, baseline_subject: str, new_status: str
) -> list[str]:
    rev = service_playbill_write(
        instance,
        request=WriteRequest.model_validate(
            {
                "because": f"Update baseline waiver to {new_status}.",
                "changes": [
                    {
                        "op": "set",
                        "subject": baseline_subject,
                        "field": "status",
                        "value": new_status,
                    }
                ],
            }
        ),
        caller=caller(),
    )
    assert rev.status == "accepted", rev
    eval_now = datetime.now(UTC)
    _drain_next_worker(instance, now=eval_now)
    page = service_playbill_next(
        instance,
        request=NextRequest(
            evaluation_time=eval_now,
            access_profile=CoverageAccessProfile(
                profile_id="f63-scale",
                permitted_access_classes=("instance", "public"),
            ),
            limit=50,
        ),
    )
    stale = sorted(
        item.subject_identity for item in page.items if item.reason == "claim_dependency_stale"
    )
    return stale


@pytest.fixture(scope="module")
def measured(tmp_path_factory: pytest.TempPathFactory) -> Iterator[list[dict[str, Any]]]:
    root = tmp_path_factory.mktemp("f63-obligations-scale")
    out: list[dict[str, Any]] = []
    with trace_sqlite(root):
        for size in SIZES:
            # Route 1: Capture acquisition + obligation dispatch + next attention
            obl_instance, line, accepted, next_at = _build_obligations_world(
                root / f"obl-{size}", size
            )
            # Warm once so cold-start caches/projections do not skew delta measurement.
            _measure_obligation_delta(obl_instance, line, accepted, next_at, "warm")
            with counting(root) as obl_window:
                obl_answer = _measure_obligation_delta(
                    obl_instance,
                    line,
                    accepted,
                    next_at + timedelta(seconds=10),
                    "measured",
                )
            assert not obl_window.unexplained, obl_window.unexplained

            # Route 2: Baseline/waiver Claim invalidation affecting only downstream Claims
            inv_instance, baseline = _build_invalidation_world(root / f"inv-{size}", size)
            # Warm once with an intermediate revision so next worker and typed index are warm.
            _measure_invalidation_delta(inv_instance, baseline, "blocked")
            with counting(root) as inv_window:
                inv_answer = _measure_invalidation_delta(inv_instance, baseline, "done")
            assert not inv_window.unexplained, inv_window.unexplained

            out.append(
                {
                    "capture_acquisition_and_obligation_dispatch": {
                        "answer": obl_answer,
                        **{c: obl_window.counts[c] for c in COUNTED},
                    },
                    "baseline_waiver_invalidation": {
                        "answer": inv_answer,
                        **{c: inv_window.counts[c] for c in COUNTED},
                    },
                }
            )
    yield out


@pytest.mark.parametrize(
    "route",
    (
        "capture_acquisition_and_obligation_dispatch",
        "baseline_waiver_invalidation",
    ),
)
def test_f63_steady_state_is_o_delta_across_tenfold_history(
    measured: list[dict[str, Any]], route: str
) -> None:
    small, large = (sized[route] for sized in measured)
    if route == "capture_acquisition_and_obligation_dispatch":
        assert small["answer"] == large["answer"]
        assert small["answer"] == {
            "dispatched": 1,
            "states": ["no_changes"],
            "gaps_after": 0,
            "pending_summary": [(2, 0, 1, 0, 1)],
        }
    else:
        assert len(small["answer"]) == 2
        assert len(large["answer"]) == 2
    for counter in COUNTED:
        assert large[counter] <= small[counter] * RATIO + SLACK[counter], (
            route,
            counter,
            small[counter],
            large[counter],
            measured,
        )
