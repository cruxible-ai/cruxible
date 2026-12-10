"""Operational reads for ``get`` and ``orient``: Lines, Captures, predictions, mandates.

Every card and row here is built from an index -- the accepted projection, the
Line dispatch projection, the Procedure-run journal index, or a worker's
findings -- and each list is cut to a fixed bound, so a card stays small on an
instance with thousands of occurrences, captures or runs.

Accepted artifacts are read at the requested coordinate. Operational state
(arms, pending occurrences, runs, bound prediction windows, capture
availability) has no history: it is always read as of now at the current head,
whatever coordinate the read names, and every answer that carries it says so
with a ``live`` marker naming that head (``live_view``).
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, cast

from cruxible_client.contracts.capture_erasure import CaptureErasureRecord
from cruxible_client.contracts.claims import (
    ClaimArtifact,
)
from cruxible_client.contracts.errors import CruxibleError
from cruxible_client.contracts.operational_reads import (
    CAPTURE_HANDLE_HEX,
    LINE_CARD_ARMS,
    LINE_CARD_RUNS,
    MANDATE_CARD_INLINE_SCOPE_MAX,
    OPERATIONAL_CARD_LIST_LIMIT,
    GetCaptureCard,
    GetCaptureDerivation,
    GetCaptureErasure,
    GetCaptureReducer,
    GetLineCard,
    GetLineEnablement,
    GetLineOccurrence,
    GetLineTrigger,
    GetMandateCard,
    GetPredictionWindow,
    GetResolutionContractCard,
    LineEnablementState,
    LineTriggersInactive,
    LiveHead,
    LiveView,
    MandateConditionView,
    MandateScope,
    MandateState,
    OrientCapture,
    OrientCaptureContract,
    OrientLine,
    OrientMandate,
    OrientPrediction,
    capture_handle,
)
from cruxible_client.contracts.procedure_mandates import (
    ProcedureMandate,
    mandate_grant,
)
from cruxible_client.contracts.procedures.line_specs import (
    LineSpec,
    line_identity_digest,
    line_requested_rung,
)
from cruxible_client.contracts.procedures.models import RUNG_AUTHORITY
from cruxible_client.contracts.procedures.windows import (
    CaptureEventNameWindow,
    CaptureEventWindow,
    FixedWindow,
)
from cruxible_client.contracts.public_names import public_name
from cruxible_client.contracts.read_values import summary_value, whole_value_read
from cruxible_client.contracts.resolution_contracts import ResolutionContract
from cruxible_client.contracts.temporal import format_datetime, parse_datetime
from cruxible_client.contracts.triggers import (
    CadenceSchedule,
    CaptureLandingSchedule,
    CronSchedule,
    GenerationAcceptedSchedule,
    Trigger,
    TriggerFormatError,
    TriggerSchedule,
    WindowCloseSchedule,
)
from cruxible_core.evidence.capture_erasures import erased_body
from cruxible_core.exhaust.line_dispatch import LineDispatchStore, dispatch_root
from cruxible_core.indexes.projection import AcceptedProjectionCoordinate
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.service.discovery.claim_lines import served_claim_value
from cruxible_core.service.discovery.contract_names import CaptureContractNames
from cruxible_core.service.discovery.operational_viewer import (
    OperationalViewer,
    may_see_arming,
)
from cruxible_core.service.discovery.runs import run_counts, run_rows
from cruxible_core.storage.capture_metadata import capture_envelope
from cruxible_core.storage.cas import BodyAccessContext
from cruxible_core.storage.read_positions import PositionedBodies

_SERVICE_ACCESS = BodyAccessContext(principal_id="playbill-operational-reads", can_read_body=True)
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
#: How far ahead a mandate's expiry reads as ``expiring``: next's default lead time.
MANDATE_EXPIRING_WITHIN = timedelta(days=7)
_CAPTURE_HANDLE = re.compile(rf"^CAP-(?P<hex>[0-9a-f]{{{CAPTURE_HANDLE_HEX},64}})$")
_CAPTURE_DIGEST = re.compile(r"^(?:sha256:)?(?P<hex>[0-9a-f]{12,64})$")
_LINE_DIGEST = re.compile(r"^sha256:[0-9a-f]{12,64}$")

#: A ``get`` call spelled for the caller's surface: (ref, detail) -> call.
RenderGet = Callable[[str, str | None], str]


def live_view(instance: PlaybillInstance, fields: tuple[str, ...]) -> LiveView:
    """The marker an answer carries for the parts of it read live, at the current head."""

    head = instance.accepted_coordinate()
    generation = next(
        item.sequence for item in reversed(instance.accepted_history()) if item.oid == head.git_oid
    )
    return LiveView(
        as_of=LiveHead(git_oid=head.git_oid[:12], generation=generation),
        fields=fields,
    )


#: What each card reads live.
LIVE_CARD_FIELDS: dict[str, tuple[str, ...]] = {
    "line": (
        "triggers_inactive",
        "enablements",
        "enablements_total",
        "due",
        "waiting",
        "occurrences",
        "recent_runs",
        "runs_total",
    ),
    "resolution_contract": ("state", "windows", "windows_total"),
    "runbook": ("recent_runs", "runs_more"),
    "capture": ("status", "status_detail"),
    "procedure_run": ("card",),
}


def _instant(value: str) -> datetime:
    parsed = parse_datetime(value)
    assert parsed is not None
    return parsed


def _from_microseconds(value: int) -> datetime:
    return _EPOCH + timedelta(microseconds=value)


# -- references ------------------------------------------------------------------------


def capture_hex(value: str) -> str | None:
    """The hex digits a Capture reference names (``CAP-<hex>`` or a digest), or ``None``."""

    handle = _CAPTURE_HANDLE.fullmatch(value)
    if handle is not None:
        return handle["hex"]
    digest = _CAPTURE_DIGEST.fullmatch(value)
    return None if digest is None else digest["hex"]


def is_line_digest(value: str) -> bool:
    return _LINE_DIGEST.fullmatch(value) is not None


def lines_with_digest(connection: sqlite3.Connection, value: str, *, limit: int) -> tuple[str, ...]:
    """The accepted Lines whose identity digest is (or starts with) ``value``."""

    return tuple(
        str(row[0])
        for row in connection.execute(
            "SELECT identity FROM lines WHERE identity_digest>=? AND identity_digest<? "
            "ORDER BY identity_digest LIMIT ?",
            (value, value + "￿", limit),
        )
    )


def captures_with_prefix(
    connection: sqlite3.Connection, hex_prefix: str, *, limit: int
) -> tuple[str, ...]:
    """Accepted (cited) Capture digests starting with ``hex_prefix``, in digest order."""

    lower = "sha256:" + hex_prefix
    return tuple(
        str(row[0])
        for row in connection.execute(
            "SELECT capture_digest FROM captures WHERE capture_digest>=? AND capture_digest<? "
            "ORDER BY capture_digest LIMIT ?",
            (lower, lower + "￿", limit),
        )
    )


def uncited_capture_present(instance: PlaybillInstance, digest: str) -> bool:
    """Whether a full Capture digest no accepted Claim cites is retained as a Capture.

    Landing metadata and the envelope index answer it; no envelope is read (C14).
    """

    store = instance.body_store()
    try:
        if not PositionedBodies(store).verify(digest):
            return False
        return digest in store.capture_envelopes.contracts_of((digest,))
    except (CruxibleError, ValueError):
        return False


# -- Lines -----------------------------------------------------------------------------


def trigger_kind(schedule_kinds: Sequence[str]) -> str:
    """The kinds of schedule that set a Line off.

    A Line embeds no trigger: the schedule kinds of the live Triggers aimed at
    it say when it fires, and with none it is ``manual`` (it runs only when run
    explicitly).
    """

    if not schedule_kinds:
        return "manual"
    return "+".join(sorted(set(schedule_kinds)))


@dataclass(frozen=True)
class AimedTriggers:
    """The live Triggers aimed at one Line: how many, their schedule kinds, the first few."""

    total: int = 0
    schedule_kinds: tuple[str, ...] = ()
    #: The first identities in identity order, at most the page's limit.
    identities: tuple[str, ...] = ()


def aimed_trigger_page(
    projection: Any,
    lines: Sequence[str],
    *,
    limit: int,
    target_kind: Literal["line", "runbook"] = "line",
) -> dict[str, AimedTriggers]:
    """Per Line (or Runbook), its live Triggers counted and listed up to ``limit``.

    The total and schedule kinds come from the maintained ``trigger_aim_counts``
    counters (D-R48 F2), never a GROUP BY over the target's retained Trigger
    population. The named page is a direct ``triggers_by_target`` index seek,
    one bounded query per target: a card's cost does not grow with how many
    Triggers are aimed at it.
    """

    if not lines:
        return {}
    marks = ",".join("?" * len(lines))
    connection = projection.typed.connection
    totals: dict[str, int] = {}
    kinds: dict[str, set[str]] = {}
    for target, kind, amount in connection.execute(
        "SELECT target, schedule_kind, amount FROM trigger_aim_counts "
        f"WHERE target_kind=? AND target IN ({marks})",
        (target_kind, *lines),
    ):
        totals[str(target)] = totals.get(str(target), 0) + int(amount)
        kinds.setdefault(str(target), set()).add(str(kind))
    named: dict[str, list[str]] = {}
    if limit > 0:
        for target in lines:
            identities = [
                str(identity)
                for (identity,) in connection.execute(
                    "SELECT identity FROM triggers WHERE target_kind=? "
                    "AND lifecycle='live' AND target=? ORDER BY identity LIMIT ?",
                    (target_kind, target, limit),
                )
            ]
            if identities:
                named[target] = identities
    return {
        line: AimedTriggers(
            total=totals.get(line, 0),
            schedule_kinds=tuple(sorted(kinds.get(line, ()))),
            identities=tuple(named.get(line, ())),
        )
        for line in lines
    }


def line_arm_states(
    instance: PlaybillInstance, digests: Mapping[str, str], *, now: datetime
) -> dict[str, LineEnablementState | None]:
    """Each Line's latest arm state (by Line identity), from one dispatch-store session."""

    if not digests or not dispatch_root(instance).exists():
        return {identity: None for identity in digests}
    store = LineDispatchStore(instance)
    with store.locked() as conn:
        return {
            identity: _line_operations(
                store, conn, digest, now=now, arm_limit=1, occurrence_limit=0
            ).arm_state
            for identity, digest in digests.items()
        }


def schedule_summary(schedule: TriggerSchedule) -> str:
    """One phrase saying when a Trigger schedule fires."""

    if isinstance(schedule, CadenceSchedule):
        return f"every {schedule.interval_seconds}s"
    if isinstance(schedule, CronSchedule):
        return f"on cron {schedule.expression} (UTC)"
    if isinstance(schedule, CaptureLandingSchedule):
        sources = (
            " from " + ", ".join(schedule.event.logical_sources)
            if schedule.event.logical_sources
            else ""
        )
        return (
            f"when {public_name(schedule.event.capture_contract_identity.qualified)}{sources} lands"
        )
    if isinstance(schedule, WindowCloseSchedule):
        return "when " + window_summary(schedule.window) + " closes"
    if isinstance(schedule, GenerationAcceptedSchedule):
        return "when a new generation is accepted"
    raise TriggerFormatError(f"unsupported Trigger schedule kind {schedule.kind!r}")


def compact_schedule(schedule: TriggerSchedule) -> str:
    """A Trigger schedule as text shows it: ``cron 0 14 * * *``, ``every 3600s``."""

    if isinstance(schedule, CadenceSchedule):
        return f"every {schedule.interval_seconds}s"
    if isinstance(schedule, CronSchedule):
        return f"cron {schedule.expression}"
    return schedule_summary(schedule)


def _triggered_runbooks(projection: Any, line: str, *, limit: int) -> list[str]:
    """The first ``limit`` Runbooks that run ``line`` AND have a live Trigger aimed at them.

    A Runbook with no Trigger never takes a place in the answer, so manual
    Runbooks sorting first cannot hide a scheduled one. One seek of the
    ``runbook_lines_by_line`` index for this Line, each row checked by one key
    seek of the maintained ``trigger_aim_counts`` counters: the work is this
    Line's own Runbook memberships, never the other Runbooks or the Trigger log.
    A Runbook with a Procedure step runs every live Line of that Procedure, so
    the Line's Procedure is sought too (one Line read, one more seek).
    """

    spec = projection.typed.source(line)
    members = [line]
    if isinstance(spec, LineSpec):
        members.append(spec.procedure.target.qualified)
    return [
        str(row[0])
        for row in projection.typed.connection.execute(
            "SELECT DISTINCT runbook.source_identity FROM runbook_lines AS runbook "
            f"WHERE runbook.line IN ({','.join('?' * len(members))}) "
            "AND EXISTS (SELECT 1 FROM trigger_aim_counts AS aim "
            "WHERE aim.target_kind='runbook' AND aim.target=runbook.source_identity) "
            "ORDER BY runbook.source_identity LIMIT ?",
            (*members, limit),
        )
    ]


def runbook_schedules(projection: Any, line: str, *, limit: int) -> tuple[str, ...]:
    """Each Runbook Trigger that runs ``line`` through a Runbook step, compact.

    The Runbooks are the first ``limit`` that run the Line and have a live
    Trigger (``_triggered_runbooks``), each with up to ``limit`` of its
    Triggers. It never reads a Runbook that does not run this Line.
    """

    found: list[str] = []
    for name in _triggered_runbooks(projection, line, limit=limit):
        aimed = aimed_trigger_page(projection, (name,), limit=limit, target_kind="runbook")[name]
        for trigger in aimed.identities:
            schedule = cast(Trigger, projection.typed.source(trigger)).schedule
            found.append(f"{compact_schedule(schedule)} ({trigger} via {name})")
    return tuple(found)


def runbook_trigger_names(projection: Any, line: str, *, limit: int) -> tuple[str, ...]:
    """The Triggers that run ``line`` through a Runbook step, by name, at most ``limit``.

    The same seeks as ``runbook_schedules`` (triggered Runbooks by Line, then
    each one's Triggers), reading no Trigger body.
    """

    names: list[str] = []
    for runbook in _triggered_runbooks(projection, line, limit=limit):
        aimed = aimed_trigger_page(projection, (runbook,), limit=limit, target_kind="runbook")
        names.extend(name for name in aimed[runbook].identities if name not in names)
    return tuple(names[:limit])


def window_summary(window: object) -> str:
    if isinstance(window, FixedWindow):
        return (
            f"the fixed window from {format_datetime(window.starts_at)} "
            f"({window.duration_seconds}s)"
        )
    if isinstance(window, CaptureEventWindow | CaptureEventNameWindow):
        sources = (
            " from " + ", ".join(window.event.logical_sources)
            if window.event.logical_sources
            else ""
        )
        return (
            f"the {window.duration_seconds}s window after each "
            f"{public_name(window.event.capture_contract_identity.qualified)} Capture{sources}"
        )
    return "its window"


def line_authority(line: LineSpec) -> Literal["observe", "propose", "settle"]:
    return RUNG_AUTHORITY[line_requested_rung(line)]


def _line_stall_after() -> timedelta:
    from cruxible_core.consumers.lines import LINE_STALL_AFTER

    return LINE_STALL_AFTER


@dataclass(frozen=True)
class LineOperations:
    """What the Line dispatch projection holds for one Line, as of ``now``."""

    arms: tuple[GetLineEnablement, ...] = ()
    arms_total: int = 0
    due: int = 0
    waiting: int = 0
    occurrences: tuple[GetLineOccurrence, ...] = ()

    @property
    def arm_state(self) -> LineEnablementState | None:
        return self.arms[0].state if self.arms else None


def _arm(
    store: LineDispatchStore,
    conn: sqlite3.Connection,
    data: dict[str, Any],
    *,
    now: datetime,
    viewer: OperationalViewer | None,
) -> GetLineEnablement:
    active = data["stops_at"] is None
    automatic = (
        int(
            conn.execute(
                "SELECT count(*) FROM pending WHERE session_id=? AND disposition='pending'",
                (data["session_id"],),
            ).fetchone()[0]
        )
        if active
        else 0
    )
    total = int(
        conn.execute(
            "SELECT count(*) FROM pending WHERE line_id=? AND disposition='pending'",
            (data["line_id"],),
        ).fetchone()[0]
    )
    view = store.arm_view(data, pending_automatic=automatic, pending_explicit=total - automatic)
    state: LineEnablementState
    if active:
        oldest = conn.execute(
            "SELECT min(eligible_at) FROM pending WHERE session_id=? AND disposition='pending'",
            (data["session_id"],),
        ).fetchone()[0]
        stalled = oldest is not None and _instant(oldest) <= now - _line_stall_after()
        state = "stalled" if stalled else "running"
    else:
        state = "disabled" if view.stop_reason in {None, "disabled"} else "stopped"
    visible = may_see_arming(viewer, view.enabled_by)
    return GetLineEnablement(
        enablement=view.enablement_id,
        state=state,
        principal_kind=view.enabled_by.kind,
        enabled_by=view.enabled_by.label if visible else None,
        credential=view.enabled_by.credential_id if visible else None,
        enabled_by_withheld=not visible,
        enabled_at=view.enabled_at,
        line_artifact_digest=view.line_artifact_digest,
        triggers=view.triggers,
        evaluated_until=view.evaluated_until,
        stopped_at=view.stopped_at,
        stop_reason=view.stop_reason,
        detail=view.detail,
        pending_automatic=view.pending_automatic,
        pending_explicit=view.pending_explicit,
    )


def line_operations(
    instance: PlaybillInstance,
    line_digest: str,
    *,
    now: datetime,
    arm_limit: int = LINE_CARD_ARMS,
    occurrence_limit: int = OPERATIONAL_CARD_LIST_LIMIT,
    viewer: OperationalViewer | None = None,
) -> LineOperations:
    """One Line's arms (latest first) and pending occurrences, each list bounded.

    Nothing is created: an instance that never evaluated a Line keeps no
    dispatch state and has none to report.
    """

    if not dispatch_root(instance).exists():
        return LineOperations()
    store = LineDispatchStore(instance)
    with store.locked() as conn:
        return _line_operations(
            store,
            conn,
            line_digest,
            now=now,
            arm_limit=arm_limit,
            occurrence_limit=occurrence_limit,
            viewer=viewer,
        )


def _line_operations(
    store: LineDispatchStore,
    conn: sqlite3.Connection,
    line_digest: str,
    *,
    now: datetime,
    arm_limit: int,
    occurrence_limit: int,
    viewer: OperationalViewer | None = None,
) -> LineOperations:
    stamp = str(format_datetime(now))
    arms_total = int(
        conn.execute(
            "SELECT count(DISTINCT json_extract(payload,'$.arm_id')) FROM sessions WHERE line_id=?",
            (line_digest,),
        ).fetchone()[0]
    )
    latest: dict[str, dict[str, Any]] = {}
    for (payload,) in conn.execute(
        "SELECT payload FROM sessions WHERE line_id=? ORDER BY rowid DESC", (line_digest,)
    ):
        data = json.loads(payload)
        latest.setdefault(str(data["arm_id"]), data)
        if len(latest) >= arm_limit:
            break
    arms = tuple(_arm(store, conn, data, now=now, viewer=viewer) for data in latest.values())
    due, pending = conn.execute(
        "SELECT coalesce(sum(eligible_at<=?),0), count(*) FROM pending "
        "WHERE line_id=? AND disposition='pending'",
        (stamp, line_digest),
    ).fetchone()
    occurrences = tuple(
        GetLineOccurrence(
            occurrence=str(occurrence_id),
            eligible_at=_instant(str(eligible_at)),
            state="due" if str(eligible_at) <= stamp else "waiting",
        )
        for occurrence_id, eligible_at in conn.execute(
            "SELECT occurrence_id, eligible_at FROM pending "
            "WHERE line_id=? AND disposition='pending' "
            "ORDER BY eligible_at, occurrence_id LIMIT ?",
            (line_digest, occurrence_limit),
        )
    )
    return LineOperations(
        arms=arms,
        arms_total=arms_total,
        due=int(due),
        waiting=int(pending) - int(due),
        occurrences=occurrences,
    )


def line_card(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    identity: str,
    *,
    evaluation_time: datetime,
    render: RenderGet,
    viewer: OperationalViewer | None = None,
) -> GetLineCard:
    with instance.bind_accepted_projection(coordinate) as projection:
        line = cast(LineSpec, projection.typed.source(identity))
        aimed = aimed_trigger_page(
            projection, (line.identity.qualified,), limit=OPERATIONAL_CARD_LIST_LIMIT
        )[line.identity.qualified]
        triggers = tuple(
            GetLineTrigger(
                trigger=name,
                version=_revision(projection, name),
                fires=schedule_summary(cast(Trigger, projection.typed.source(name)).schedule),
            )
            for name in aimed.identities
        )
        via_runbooks = runbook_schedules(
            projection, line.identity.qualified, limit=OPERATIONAL_CARD_LIST_LIMIT
        )
    digest = line_identity_digest(line.identity)
    trigger = trigger_kind(aimed.schedule_kinds)
    if via_runbooks and trigger == "manual":
        # S3: a Runbook's Trigger runs it, so it is not run only by hand.
        trigger = "runbook"
    procedure = line.procedure.target.qualified
    next_steps = [render(procedure, None)]
    next_steps.extend(render(item.trigger, None) for item in triggers)
    operations = line_operations(instance, digest, now=evaluation_time, viewer=viewer)
    runs, _more = run_rows(instance, limit=LINE_CARD_RUNS, line=line.identity)
    total, _running = run_counts(instance, line=line.identity)
    fields: dict[str, Any] = dict(
        enablements=operations.arms,
        enablements_total=operations.arms_total,
        due=operations.due,
        waiting=operations.waiting,
        occurrences=operations.occurrences,
        recent_runs=runs,
        runs_total=total,
    )
    next_steps.extend(render(f"ProcedureRun:{row.run}", None) for row in runs[:1])
    if total > len(runs):
        # More runs than the card holds: the Line's paged run history.
        next_steps.append(render(line.identity.qualified, "runs"))
    next_steps.append(render(line.identity.qualified, "history"))
    from cruxible_core.service.floor.floor_ontology import line_card_path

    return GetLineCard(
        line=line.identity.qualified,
        identity_digest=digest,
        lifecycle=line.lifecycle.state,
        procedure=procedure,
        authority=line_authority(line),
        trigger=trigger,
        sched="; ".join(via_runbooks) or None,
        triggers=triggers,
        triggers_total=aimed.total,
        triggers_inactive=_triggers_inactive(line, aimed.total, operations.arm_state),
        occurrence_epoch=line.occurrence_epoch,
        floor_path=(
            f".cruxible/floor/{line_card_path(line.identity.name)}"
            if line.lifecycle.state == "live"
            else None
        ),
        next=tuple(next_steps),
        **fields,
    )


def _triggers_inactive(
    line: LineSpec, aimed: int, state: LineEnablementState | None
) -> LineTriggersInactive | None:
    """Triggers aimed at a live Line that is not enabled do nothing: say so."""

    if aimed and line.lifecycle.state == "live" and state not in {"running", "stalled"}:
        return "not enabled"
    return None


def _revision(projection: Any, identity: str) -> int:
    row = projection.typed.envelope(identity)
    return 1 if row is None else int(row.revision)


def line_rows(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    *,
    evaluation_time: datetime,
) -> tuple[OrientLine, ...]:
    """Every accepted Line as a compact row, with its live arm state and pending counts."""

    with instance.bind_accepted_projection(coordinate) as projection:
        lines = [
            cast(LineSpec, projection.typed.source(str(identity)))
            for (identity,) in projection.typed.connection.execute(
                "SELECT identity FROM lines ORDER BY identity"
            )
        ]
        triggers = aimed_trigger_page(
            projection, tuple(line.identity.qualified for line in lines), limit=0
        )
        # A Line no Trigger aims at may still be run by a Runbook's Trigger:
        # name that Trigger rather than call the Line manual (coldcli-12).
        via_runbooks = {
            line.identity.qualified: runbook_trigger_names(
                projection, line.identity.qualified, limit=2
            )
            for line in lines
            if not triggers[line.identity.qualified].total
        }
    operations_by_line: dict[str, LineOperations] = {}
    if lines and dispatch_root(instance).exists():
        # One store session for every Line, not one replay per row.
        store = LineDispatchStore(instance)
        with store.locked() as conn:
            for line in lines:
                operations_by_line[line.identity.qualified] = _line_operations(
                    store,
                    conn,
                    line_identity_digest(line.identity),
                    now=evaluation_time,
                    arm_limit=1,
                    occurrence_limit=0,
                )
    rows: list[OrientLine] = []
    for line in lines:
        operations = operations_by_line.get(line.identity.qualified, LineOperations())
        rows.append(
            OrientLine(
                line=line.identity.qualified,
                lifecycle="retired" if line.lifecycle.state == "retired" else "live",
                procedure=line.procedure.target.qualified,
                authority=line_authority(line),
                trigger=(
                    "runbook " + ", ".join(via_runbooks[line.identity.qualified])
                    if via_runbooks.get(line.identity.qualified)
                    else trigger_kind(triggers[line.identity.qualified].schedule_kinds)
                ),
                enablement=operations.arm_state,
                triggers_inactive=_triggers_inactive(
                    line, triggers[line.identity.qualified].total, operations.arm_state
                ),
                due=operations.due,
                waiting=operations.waiting,
            )
        )
    return tuple(rows)


# -- Captures ----------------------------------------------------------------------------


def capture_availability(
    instance: PlaybillInstance,
    digest: str,
    *,
    findings_of: Callable[[str], Sequence[Any]] | None = None,
) -> tuple[Literal["available", "unavailable"], str | None, CaptureErasureRecord | None]:
    """Whether the store can still produce a Capture, as the evidence worker last saw.

    An erased body is no damage: the erasure record says who erased it and why.
    ``findings_of`` reads the worker's findings for one Capture (a page passes a
    keyed read); without it the card reads them all.
    """

    from cruxible_client.contracts.captures import required_capture_bodies
    from cruxible_core.consumers.next.evidence import evidence_findings

    store = instance.body_store()
    try:
        envelope = capture_envelope(store, digest, access=_SERVICE_ACCESS)
        if all(
            PositionedBodies(store).verify(body)
            for body in required_capture_bodies(envelope, digest)
        ):
            return "available", None, None
        erasure = erased_body(instance, envelope)
        if erasure is not None:
            return (
                "unavailable",
                f"body erased {format_datetime(erasure.erased_at)} by {erasure.erased_by}",
                erasure,
            )
    except (CruxibleError, ValueError):
        pass
    found = [
        item
        for item in (evidence_findings(instance) if findings_of is None else findings_of(digest))
        if item.capture_digest == digest
    ]
    if found:
        return (
            "unavailable",
            "; ".join(
                f"{item.part} {item.state} (checked {format_datetime(item.checked_at)})"
                for item in found
            ),
            None,
        )
    return "unavailable", "retained evidence unavailable at the read position", None


def _capture_derivation(
    instance: PlaybillInstance, digest: str, *, provider_named: Callable[[str], str | None]
) -> GetCaptureDerivation | None:
    """A derived Capture's manifest and reducer, read from the store; None if unreadable.

    ``provider_named`` names the accepted Provider build of an artifact digest
    (one keyed lookup); the operation is the invocation's own, from the envelope.
    """

    from cruxible_client.contracts.captures import (
        CaptureEnvelope,
        CaptureFormatError,
        ProviderInvocationCaptureEvidence,
        read_derive_reducer,
        read_input_receipt_set_manifest,
    )

    store = instance.body_store()
    try:
        envelope = capture_envelope(store, digest, access=_SERVICE_ACCESS)
        manifest_digest = envelope.input_receipt_set_manifest_digest
        if manifest_digest is None:
            return None
        manifest = read_input_receipt_set_manifest(store, manifest_digest)
        reducer = None
        if (
            isinstance(envelope, CaptureEnvelope)
            and isinstance(envelope.production_evidence, ProviderInvocationCaptureEvidence)
            and envelope.reducer_digest is not None
        ):
            stored = read_derive_reducer(store, envelope.reducer_digest)
            reducer = GetCaptureReducer(
                digest=envelope.reducer_digest,
                provider=provider_named(stored.provider_artifact_digest),
                operation=envelope.production_evidence.operation,
                provider_build=stored.provider_artifact_digest,
                operation_signature=stored.operation_signature_digest,
                implementation=stored.implementation_digest,
                input_template=stored.input_template_digest,
            )
    except (CruxibleError, CaptureFormatError, ValueError):
        return None
    return GetCaptureDerivation(
        sources=manifest.input_capture_digests,
        reads=manifest.accepted_reads,
        reducer=reducer,
    )


def _provider_named(
    instance: PlaybillInstance, coordinate: AcceptedProjectionCoordinate, artifact_digest: str
) -> str | None:
    """The accepted Provider build whose artifact is ``artifact_digest``: one keyed seek."""

    with instance.bind_accepted_projection(coordinate) as projection:
        row = projection.typed.connection.execute(
            "SELECT identity FROM providers INDEXED BY providers_by_digest "
            "WHERE artifact_digest=? ORDER BY identity LIMIT 1",
            (artifact_digest,),
        ).fetchone()
    return None if row is None else str(row[0])


def capture_card(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    digest: str,
    *,
    render: RenderGet,
    read_capture: Callable[[str], str],
    access: BodyAccessContext | None = None,
) -> GetCaptureCard:
    """One Capture: cited ones from the accepted index, an uncited one from its envelope.

    Its access is its exact kind version's, resolved before anything is read
    (C14); an uncited Capture withheld from ``access`` is described from the
    envelope index and landing metadata alone, with a ``withheld`` notice.
    """

    from cruxible_core.service.evidence.body_access import (
        NO_RESTRICTED_ACCESS,
        body_restricted_notice,
        capture_access_resolver,
    )

    kind = capture_access_resolver(instance, coordinate).capture(digest)
    withheld = kind.withheld_from(access or NO_RESTRICTED_ACCESS)
    with instance.bind_accepted_projection(coordinate) as projection:
        connection = projection.typed.connection
        names = CaptureContractNames(instance, coordinate, connection=connection)
        row = connection.execute(
            "SELECT contract_digest, commitment_byte_length_decimal, logical_source_id, "
            "observed_at_us FROM captures WHERE capture_digest=?",
            (digest,),
        ).fetchone()
        citing_total = int(
            connection.execute(
                "SELECT count(DISTINCT u.owner_key) FROM citation_uses u "
                "JOIN claims c ON c.identity=u.owner_key "
                "WHERE u.owner_kind='Claim' AND u.capture_digest=? AND c.lifecycle='live'",
                (digest,),
            ).fetchone()[0]
        )
        citing = tuple(
            str(owner).removeprefix("Claim:")
            for (owner,) in connection.execute(
                "SELECT DISTINCT u.owner_key FROM citation_uses u "
                "JOIN claims c ON c.identity=u.owner_key "
                "WHERE u.owner_kind='Claim' AND u.capture_digest=? AND c.lifecycle='live' "
                "ORDER BY u.owner_key LIMIT ?",
                (digest, OPERATIONAL_CARD_LIST_LIMIT),
            )
        )
        subjects = tuple(
            _subject_ref(str(path))
            for (path,) in connection.execute(
                "SELECT DISTINCT c.subject_path FROM citation_uses u "
                "JOIN claims c ON c.identity=u.owner_key "
                "WHERE u.owner_kind='Claim' AND u.capture_digest=? AND c.lifecycle='live' "
                "ORDER BY c.subject_path LIMIT ?",
                (digest, OPERATIONAL_CARD_LIST_LIMIT),
            )
        )
        observed_at: datetime | None
        if row is not None:
            contract_digest, length, source, observed_us = row
            observed_at = _from_microseconds(int(observed_us))
            size = None if length is None else int(length)
        elif withheld:
            contract_digest, source, observed_at, size = kind.contract_digest, None, None, None
        else:
            envelope = capture_envelope(instance.body_store(), digest, access=_SERVICE_ACCESS)
            contract_digest = envelope.capture_contract_digest
            source = getattr(envelope.source, "source_identity", None)
            observed_at = envelope.observed_at
            size = None
        if contract_digest is None:
            contract, version = "unresolved:unknown", None
        else:
            contract = names.name(contract_digest, qualified=True)
            version = (
                None
                if contract.startswith("unresolved:")
                else names.version_number(contract, contract_digest)
            )
    access_class = "restricted" if kind.restricted else "instance"
    if withheld:
        # Presence from landing metadata only: no envelope is read for this reader.
        present = PositionedBodies(instance.body_store()).verify(digest)
        status: Literal["available", "unavailable"] = "available" if present else "unavailable"
        status_detail, erasure = None, None
    else:
        status, status_detail, erasure = capture_availability(instance, digest)
    derivation = (
        _capture_derivation(
            instance,
            digest,
            provider_named=lambda artifact: _provider_named(instance, coordinate, artifact),
        )
        if not withheld and kind.kind is not None and kind.kind.epistemic_grade == "derived"
        else None
    )
    next_steps = [render(claim, None) for claim in citing[:1]]
    next_steps.append(read_capture(digest))
    return GetCaptureCard(
        capture=capture_handle(digest),
        digest=digest,
        contract=contract,
        version=version,
        source=None if source is None else str(source),
        observed_at=observed_at,
        size=size,
        access=access_class,
        status=status,
        status_detail=status_detail,
        erased=None
        if erasure is None
        else GetCaptureErasure(by=erasure.erased_by, at=erasure.erased_at, because=erasure.because),
        derivation=derivation,
        subjects=subjects,
        citing=citing,
        citing_total=citing_total,
        withheld=body_restricted_notice((kind,)) if withheld else None,
        next=tuple(next_steps),
    )


def _subject_ref(path: str) -> str:
    if path.startswith("subjects/") and path.endswith(".json"):
        return path[len("subjects/") : -len(".json")]
    return path


CaptureKey = tuple[str, str]


def capture_rows(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    *,
    limit: int,
    after: CaptureKey | None,
) -> tuple[tuple[OrientCapture, ...], CaptureKey | None]:
    """Cited Captures, newest observation first, one keyset page and where it stopped."""

    with instance.bind_accepted_projection(coordinate) as projection:
        connection = projection.typed.connection
        names = CaptureContractNames(instance, coordinate, connection=connection)
        where, args = "", list[object]([limit + 1])
        if after is not None:
            where = (
                " WHERE (c.observed_at_us < ? OR (c.observed_at_us = ? AND c.capture_digest > ?))"
            )
            args = [int(after[0]), int(after[0]), after[1], limit + 1]
        rows = connection.execute(
            "SELECT c.capture_digest, c.contract_digest, c.observed_at_us, "
            "(SELECT count(DISTINCT u.owner_key) FROM citation_uses u "
            "JOIN claims cl ON cl.identity=u.owner_key WHERE u.owner_kind='Claim' "
            "AND u.capture_digest=c.capture_digest AND cl.lifecycle='live') "
            "FROM captures c" + where + " ORDER BY c.observed_at_us DESC, c.capture_digest ASC "
            "LIMIT ?",
            args,
        ).fetchall()
        page = [
            OrientCapture(
                capture=capture_handle(str(digest)),
                contract=names.name(str(contract_digest), qualified=True),
                observed_at=_from_microseconds(int(observed_us)),
                citing=int(citing),
            )
            for digest, contract_digest, observed_us, citing in rows[:limit]
        ]
    more = len(rows) > limit
    last = rows[limit - 1] if more and limit else None
    return tuple(page), (None if last is None else (str(last[2]), str(last[0])))


def capture_contract_rows(
    instance: PlaybillInstance, coordinate: AcceptedProjectionCoordinate
) -> tuple[OrientCaptureContract, ...]:
    """Every accepted CaptureContract, with its version and how many ClaimTypes admit it."""

    from cruxible_client.contracts.captures import CaptureContractAny as CaptureContract
    from cruxible_client.contracts.claim_types import ClaimType

    with instance.bind_accepted_projection(coordinate) as projection:
        connection = projection.typed.connection
        names = CaptureContractNames(instance, coordinate, connection=connection)
        contracts = [
            (str(identity), str(digest), projection.typed.source(str(identity)))
            for identity, digest in connection.execute(
                "SELECT identity, artifact_digest FROM capture_contracts ORDER BY identity"
            )
        ]
        claim_types = [
            cast(ClaimType, projection.typed.source(str(identity)))
            for (identity,) in connection.execute(
                "SELECT identity FROM claim_types WHERE lifecycle='live' ORDER BY identity"
            )
        ]
        admitted = [set(names.admitted(item, qualified=True)) for item in claim_types]
    rows: list[OrientCaptureContract] = []
    for identity, digest, contract in contracts:
        if not isinstance(contract, CaptureContract):
            continue
        rows.append(
            OrientCaptureContract(
                contract=identity,
                version=names.version_number(identity, digest),
                lifecycle=contract.lifecycle.state,
                grade=contract.epistemic_grade,
                admitted_by=sum(identity in names_ for names_ in admitted),
            )
        )
    return tuple(rows)


# -- ResolutionContracts and their windows -------------------------------------------------


def _claim_value(claim: ClaimArtifact) -> object:
    return served_claim_value(claim.statement.object)


def _prediction_state(
    counts: dict[str, int] | None,
) -> Literal["open", "settleable", "resolved", "unbound", "not_observed"]:
    if counts is None:
        return "not_observed"
    if not any(counts.values()):
        return "unbound"
    if counts.get("settleable"):
        return "settleable"
    if counts.get("open"):
        return "open"
    return "resolved"


def resolution_contract_card(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    identity: str,
    *,
    evaluation_time: datetime,
    render: RenderGet,
) -> GetResolutionContractCard:
    from cruxible_core.consumers.next.predictions import contract_windows

    with instance.bind_accepted_projection(coordinate) as projection:
        contract = cast(ResolutionContract, projection.typed.source(identity))
        (rule_kind,) = projection.typed.connection.execute(
            "SELECT rule_kind FROM resolution_contracts WHERE identity=?", (identity,)
        ).fetchone()
        hypothesis = projection.typed.source(contract.hypothesis.identity.qualified)
    claim_id = contract.hypothesis.identity.name
    fields: dict[str, Any] = {}
    counts: dict[str, int] | None = None
    found = contract_windows(
        instance, identity, limit=OPERATIONAL_CARD_LIST_LIMIT, evaluation_time=evaluation_time
    )
    if found is not None:
        windows, counts = found
        fields["windows"] = tuple(
            GetPredictionWindow(
                window=window_id,
                starts_at=window.starts_at,
                ends_at=window.ends_at,
                status=cast(Any, status),
            )
            for window_id, window, status in windows
        )
        fields["windows_total"] = sum(counts.values())
    return GetResolutionContractCard(
        contract=identity,
        lifecycle=contract.lifecycle.state,
        hypothesis=claim_id,
        hypothesis_value=(
            None
            if hypothesis is None
            else summary_value(
                _claim_value(cast(ClaimArtifact, hypothesis)),
                read_whole=whole_value_read(claim_id, coordinate.git_oid),
            )
        ),
        window=window_summary(contract.window),
        rule=str(rule_kind),
        state=_prediction_state(counts),
        next=(render(claim_id, None), render(identity, "history")),
        **fields,
    )


def prediction_rows(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    *,
    evaluation_time: datetime,
) -> tuple[OrientPrediction, ...]:
    """Every live ResolutionContract with its bound windows counted by status."""

    from cruxible_core.consumers.next.predictions import window_tallies

    with instance.bind_accepted_projection(coordinate) as projection:
        contracts = [
            cast(ResolutionContract, projection.typed.source(str(identity)))
            for (identity,) in projection.typed.connection.execute(
                "SELECT identity FROM resolution_contracts WHERE lifecycle='live' ORDER BY identity"
            )
        ]
    tallies = window_tallies(
        instance,
        [item.identity.qualified for item in contracts],
        evaluation_time=evaluation_time,
    )
    rows: list[OrientPrediction] = []
    for contract in contracts:
        tally = tallies.get(contract.identity.qualified)
        rows.append(
            OrientPrediction(
                contract=contract.identity.qualified,
                hypothesis=contract.hypothesis.identity.name,
                window=contract.window.kind,
                open=0 if tally is None else tally.open,
                settleable=0 if tally is None else tally.settleable,
                resolved=0 if tally is None else tally.resolved,
                next_close=None if tally is None else tally.next_close,
            )
        )
    return tuple(rows)


# -- mandates ----------------------------------------------------------------------------


def mandate_expiring_lead(
    mandate: ProcedureMandate,
    *,
    within: timedelta = MANDATE_EXPIRING_WITHIN,
) -> timedelta:
    """Lead time before ``mandate.expires_at`` that warns ``expiring``: at most ttl / 4.

    Clamps ``within`` (default 7 days) to a quarter of the mandate's validity
    window so short-lived mandates (e.g. 1-hour or 1-day grants) do not warn
    immediately after creation.
    """

    return min(within, (mandate.expires_at - mandate.valid_from) / 4)


def mandate_state(mandate: ProcedureMandate, *, now: datetime) -> MandateState:
    if mandate.lifecycle.state == "retired":
        return "retired"
    if isinstance(mandate, ProcedureMandate) and mandate.suspended:
        return "suspended"
    if now < mandate.valid_from:
        return "not_yet_valid"
    if now >= mandate.expires_at:
        return "expired"
    if mandate.expires_at <= now + mandate_expiring_lead(mandate):
        return "expiring"
    return "active"


def _scope(mandate: ProcedureMandate) -> tuple[MandateScope, ...]:
    if not isinstance(mandate, ProcedureMandate):
        return ()
    return tuple(
        MandateScope(
            claim_type=item.claim_type.target.qualified,
            changes=item.changes,
            value=item.value,
            binds=item.binding_subject_role,
        )
        for item in mandate.scope
    )


def _condition(mandate: ProcedureMandate) -> MandateConditionView | None:
    if not isinstance(mandate, ProcedureMandate) or mandate.condition is None:
        return None
    condition = mandate.condition
    return MandateConditionView(
        query=condition.query.target.qualified,
        binding_parameter=condition.binding_parameter,
        value_parameter=condition.value_parameter,
        before_parameter=condition.before_parameter,
        fixed_parameters=cast(dict[str, Any], condition.fixed_parameters),
        required_fields=condition.required_fields,
        fallback=condition.fallback,
    )


def _mandate_scope_summary(
    mandate: ProcedureMandate,
) -> tuple[tuple[MandateScope, ...], int, str | None, tuple[MandateScope, ...], bool]:
    """Return ``(inline_scope, scope_count, scope_defaults, scope_overrides, truncated)``.

    Small mandates (``<= MANDATE_CARD_INLINE_SCOPE_MAX`` claim types) keep ``scope``
    inline alongside ``scope_count`` and ``scope_defaults``. Large mandates omit
    the full ``scope`` list on summary reads so cards stay compact; the complete
    scope stays in ``detail="proof"`` and on ``.cruxible/floor/ontology/mandates/<name>.yaml``.
    """

    full = _scope(mandate)
    total = len(full)
    if total == 0:
        return (), 0, None, (), False
    from cruxible_core.service.floor.floor_ontology import _mandate_scope_lines

    default_rule, rows = _mandate_scope_lines(mandate)
    override_preds = {pred for pred, override in rows if override is not None}
    overrides = tuple(
        item for item in full if item.claim_type.removeprefix("ClaimType:") in override_preds
    )
    if total <= MANDATE_CARD_INLINE_SCOPE_MAX:
        return full, total, default_rule, (), False
    return (), total, default_rule, overrides[:MANDATE_CARD_INLINE_SCOPE_MAX], True


def mandate_card(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    identity: str,
    *,
    evaluation_time: datetime,
    render: RenderGet,
) -> GetMandateCard:
    from cruxible_core.service.floor.floor_ontology import mandate_card_path

    with instance.bind_accepted_projection(coordinate) as projection:
        mandate = cast(ProcedureMandate, projection.typed.source(identity))
    line = mandate.line.target.qualified
    inline_scope, scope_count, scope_defaults, scope_overrides, scope_truncated = (
        _mandate_scope_summary(mandate)
    )
    return GetMandateCard(
        mandate=identity,
        line=f"{line}@{mandate.line.artifact_digest}",
        grants=mandate_grant(mandate),
        lifecycle=mandate.lifecycle.state,
        state=mandate_state(mandate, now=evaluation_time),
        valid_from=mandate.valid_from,
        expires_at=mandate.expires_at,
        namespace=mandate.namespace,
        scope=inline_scope,
        scope_count=scope_count,
        scope_defaults=scope_defaults,
        scope_overrides=scope_overrides,
        scope_truncated=scope_truncated,
        subject_scope=(
            tuple(item.artifact_path for item in mandate.subject_scope)
            if isinstance(mandate, ProcedureMandate) and mandate.subject_scope is not None
            else None
        ),
        subjects=mandate.subjects if isinstance(mandate, ProcedureMandate) else None,
        condition=_condition(mandate),
        subject_creation=(
            mandate.subject_creation if isinstance(mandate, ProcedureMandate) else ()
        ),
        suspended=isinstance(mandate, ProcedureMandate) and mandate.suspended,
        floor_path=(
            f".cruxible/floor/{mandate_card_path(mandate.identity.name)}"
            if mandate.lifecycle.state == "live"
            else None
        ),
        next=(render(line, None), render(identity, "history")),
    )


def mandate_rows(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    *,
    evaluation_time: datetime,
) -> tuple[OrientMandate, ...]:
    with instance.bind_accepted_projection(coordinate) as projection:
        mandates = [
            cast(ProcedureMandate, projection.typed.source(str(identity)))
            for (identity,) in projection.typed.connection.execute(
                "SELECT identity FROM procedure_mandates ORDER BY identity"
            )
        ]
    rows: list[OrientMandate] = []
    for mandate in mandates:
        inline_scope, scope_count, scope_defaults, _overrides, scope_truncated = (
            _mandate_scope_summary(mandate)
        )
        rows.append(
            OrientMandate(
                mandate=mandate.identity.qualified,
                line=mandate.line.target.qualified,
                grants=mandate_grant(mandate),
                state=mandate_state(mandate, now=evaluation_time),
                expires_at=mandate.expires_at,
                scope=inline_scope,
                scope_count=scope_count,
                scope_defaults=scope_defaults,
                scope_truncated=scope_truncated,
                condition_query=(
                    None if (condition := _condition(mandate)) is None else condition.query
                ),
                subject_creation=(
                    mandate.subject_creation if isinstance(mandate, ProcedureMandate) else ()
                ),
                suspended=isinstance(mandate, ProcedureMandate) and mandate.suspended,
            )
        )
    return tuple(rows)


__all__ = [
    "LIVE_CARD_FIELDS",
    "LineOperations",
    "OperationalViewer",
    "AimedTriggers",
    "aimed_trigger_page",
    "line_arm_states",
    "capture_card",
    "capture_contract_rows",
    "capture_hex",
    "capture_rows",
    "captures_with_prefix",
    "is_line_digest",
    "line_card",
    "line_operations",
    "line_rows",
    "live_view",
    "lines_with_digest",
    "mandate_card",
    "mandate_expiring_lead",
    "mandate_rows",
    "mandate_state",
    "may_see_arming",
    "prediction_rows",
    "resolution_contract_card",
    "schedule_summary",
    "trigger_kind",
    "uncited_capture_present",
    "window_summary",
]
