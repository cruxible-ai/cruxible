"""Operational reads: Lines, Runbooks, Captures, predictions, mandates and Procedure runs.

``get`` resolves each of these by a stable reference -- ``Line:<name>`` (or the
Line identity digest ``next`` names a due Line by), ``Runbook:<name>``,
``CAP-<12+ hex>`` or ``Capture:<digest>``, ``ResolutionContract:<name>``,
``Mandate:<name>`` (or the ``ProcedureMandate:<name>`` form ``next`` emits) and
``ProcedureRun:<run_id>`` -- and answers a values-first card. ``orient(section=...)`` pages the same
families as compact rows.

An accepted artifact (a Line, a ResolutionContract, a mandate) is read at the
requested coordinate. What happens to it operationally -- arms, pending
occurrences, runs, bound prediction windows, capture availability -- has no
history: it is read as of now at the current head, whatever coordinate the read
names, and the answer says so with ``live`` (``LiveView``), which
names that head and the fields read live. No answer mixes the two unannounced.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Literal, TypeAlias

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from cruxible_client.contracts.capture_reads import BodyRestricted
from cruxible_client.contracts.claim_evidence import RunCompleteness
from cruxible_client.contracts.line_dispatch import LineTriggerVersion
from cruxible_client.contracts.mandate_scope import MandateChanges, MandateValueCondition
from cruxible_client.contracts.procedures.node_summary import NodeRunSummary, RunCounts
from cruxible_client.contracts.procedures.results import (
    ProcedureTerminal,
    ProcedureTerminalEgress,
)
from cruxible_client.contracts.procedures.windows import TriggerEventReference
from cruxible_client.contracts.read_values import ShownValue
from cruxible_client.contracts.runbooks import RunbookRunResult

#: A Capture handle is ``CAP-`` plus at least this many hex digits of its digest.
CAPTURE_HANDLE_HEX = 12
#: Arms, occurrences, runs, windows, citing Claims and per-node rows a card lists at most.
OPERATIONAL_CARD_LIST_LIMIT = 10
#: Arms and recent runs a Line card lists at most.
LINE_CARD_ARMS = 5
LINE_CARD_RUNS = 5
#: Recent runs a Runbook card lists at most (newest first).
RUNBOOK_CARD_RUNS = 5
#: Serialized character budget for ``result`` previews on run summaries.
RUN_SUMMARY_RESULT_MAX_CHARS = 512
#: Maximum MandateScope entries listed inline on summary cards before summarizing.
MANDATE_CARD_INLINE_SCOPE_MAX = 10

RunStatus: TypeAlias = Literal[
    "running",
    "succeeded",
    "admission_refused",
    "node_refused",
    "operational_failed",
    "internal_failed",
    "halted",
]
#: What a Line arm's automation is doing, as the Line consumer reports it.
LineEnablementState: TypeAlias = Literal["running", "stalled", "stopped", "disabled"]
#: Why a Line's Triggers run nothing: a Trigger aimed at a Line that is not
#: enabled does nothing.
LineTriggersInactive: TypeAlias = Literal["not enabled"]
MandateState: TypeAlias = Literal["active", "expired", "not_yet_valid", "suspended", "retired"]
PredictionWindowStatus: TypeAlias = Literal["open", "settleable", "resolved"]


def _omit_none(value: object) -> bool:
    return value is None


class _StrictOperationalModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def capture_handle(digest: str) -> str:
    """``CAP-<12 hex>``: the short handle a card prints for a Capture digest."""

    return "CAP-" + digest.removeprefix("sha256:")[:CAPTURE_HANDLE_HEX]


class LiveHead(_StrictOperationalModel):
    """The accepted head a live read was taken at: its git oid's 12-hex prefix and sequence."""

    git_oid: str = Field(pattern=r"^[0-9a-f]{12}$")
    generation: int = Field(ge=0)


class LiveView(_StrictOperationalModel):
    """Marks the parts of an answer read live: operational state has no history.

    ``as_of`` is the current head those parts were read at, which differs from
    the answer's own coordinate when the read named an older ``at``; ``fields``
    names what was read live (``card`` when the whole card is).
    """

    tag: Literal["playbill-live-view-v1"] = "playbill-live-view-v1"
    as_of: LiveHead
    fields: tuple[str, ...]


class RunRow(_StrictOperationalModel):
    """One Procedure run as a list row, newest admission first; ``status`` never orders."""

    run: str
    procedure: str
    status: RunStatus
    # The run's admission: its evaluation instant.
    started_at: datetime
    line: str | None = Field(default=None, exclude_if=_omit_none)
    nodes_done: int = Field(ge=0)


#: Who armed a Line, as a card shows it.
EnablementPrincipalKind: TypeAlias = Literal[
    "runtime_credential", "principal_claim", "local_operator"
]


class GetLineEnablement(_StrictOperationalModel):
    """One enablement of a Line: who enabled it, and what its automation is doing."""

    enablement: str
    state: LineEnablementState
    principal_kind: EnablementPrincipalKind
    # Who enabled it: the local operator, a claimed principal, or a runtime
    # credential's label and id. A runtime credential's are shown only to an
    # admin, that credential, or another credential bound to its principal;
    # anyone else reads ``enabled_by_withheld``.
    enabled_by: str | None = Field(default=None, exclude_if=_omit_none)
    credential: str | None = Field(default=None, exclude_if=_omit_none)
    enabled_by_withheld: bool = Field(default=False, exclude_if=lambda value: not value)
    enabled_at: datetime
    #: The Line version and the exact Trigger versions this enablement is pinned
    #: to; any change to them stops it until the Line is enabled again.
    line_artifact_digest: str
    triggers: tuple[LineTriggerVersion, ...] = ()
    #: The instant through which the daemon matched this enablement's Triggers.
    evaluated_until: datetime
    stopped_at: datetime | None = Field(default=None, exclude_if=_omit_none)
    stop_reason: str | None = Field(default=None, exclude_if=_omit_none)
    detail: str | None = Field(default=None, exclude_if=_omit_none)
    pending_automatic: int = Field(default=0, ge=0)
    pending_explicit: int = Field(default=0, ge=0)


class GetLineOccurrence(_StrictOperationalModel):
    """One pending occurrence: ``due`` once its window has closed, else ``waiting``."""

    occurrence: str
    eligible_at: datetime
    state: Literal["due", "waiting"]


class GetLineTrigger(_StrictOperationalModel):
    """One live Trigger aimed at a Line: its name, accepted version and when it fires."""

    trigger: str
    version: int = Field(ge=1)
    fires: str


class GetLineCard(_StrictOperationalModel):
    line: str
    identity_digest: str
    lifecycle: str
    procedure: str
    authority: Literal["observe", "propose", "settle"]
    #: The kinds of schedule that set this Line off (``manual`` with none);
    #: a Line a Runbook step runs counts its Runbook's Triggers.
    trigger: str
    #: When a Runbook's Trigger runs this Line: each such schedule, compact, with
    #: the Trigger and Runbook, e.g. ``cron 0 14 * * * (Trigger:t via Runbook:r)``.
    sched: str | None = Field(default=None, exclude_if=_omit_none)
    #: The first live Triggers aimed at this Line, in identity order;
    #: ``get Trigger:<name>`` reads one, ``query Trigger --where target=...`` lists all.
    triggers: tuple[GetLineTrigger, ...] = ()
    triggers_total: int = Field(default=0, ge=0)
    #: Set while Triggers aim at this live Line but it is not enabled.
    triggers_inactive: LineTriggersInactive | None = Field(default=None, exclude_if=_omit_none)
    occurrence_epoch: int = Field(ge=1)
    enablements: tuple[GetLineEnablement, ...] = ()
    enablements_total: int = Field(default=0, ge=0)
    due: int = Field(default=0, ge=0)
    waiting: int = Field(default=0, ge=0)
    occurrences: tuple[GetLineOccurrence, ...] = ()
    recent_runs: tuple[RunRow, ...] = ()
    runs_total: int = Field(default=0, ge=0)
    floor_path: str | None = Field(default=None, exclude_if=_omit_none)
    next: tuple[str, ...] = ()


#: Whether a Runbook step can run now: its Line is live and runs without an
#: event, its Procedure is live and has a live Line (``no_lines_bound``: the
#: run skips the step), or its action is registered (D-R36). Read from
#: definitions only.
RunbookStepAvailability: TypeAlias = Literal[
    "available",
    "line_missing",
    "line_retired",
    "line_takes_event",
    "procedure_missing",
    "procedure_retired",
    "no_lines_bound",
    "action_unregistered",
]


class GetRunbookStep(_StrictOperationalModel):
    """One step of a Runbook: its target and whether it can run now."""

    step: int = Field(ge=1)
    #: ``Line:<name>``, ``Procedure:<name>`` for a fan-out step, or
    #: ``action:<name>`` for a registered internal action.
    target: str
    availability: RunbookStepAvailability
    #: A Procedure step's live Lines at the read coordinate (``Line:<name>``, in
    #: name order): the Lines the step runs.
    lines: tuple[str, ...] = Field(default=(), exclude_if=lambda value: not value)
    #: A Procedure step's live Lines the step leaves out (``Line:<name>``, in name
    #: order): each takes an event, which no Runbook step hands it
    #: (``cruxible.runbook.line_takes_event``).
    excluded_lines: tuple[str, ...] = Field(default=(), exclude_if=lambda value: not value)


class GetRunbookCard(_StrictOperationalModel):
    """One Runbook (D-R36): its steps, the Triggers aimed at it and its recent runs.

    Steps and Triggers are definitions at the read coordinate; the runs are its
    retained run records, read live, newest first, each with every step's outcome.
    """

    #: ``Runbook:<name>``
    runbook: str
    description: str | None = Field(default=None, exclude_if=_omit_none)
    lifecycle: str
    steps: tuple[GetRunbookStep, ...]
    #: The first live Triggers aimed at this Runbook, in identity order.
    triggers: tuple[GetLineTrigger, ...] = ()
    triggers_total: int = Field(default=0, ge=0)
    recent_runs: tuple[RunbookRunResult, ...] = ()
    #: Older runs are retained beyond the ones listed.
    runs_more: bool = False
    next: tuple[str, ...] = ()


class GetCaptureErasure(_StrictOperationalModel):
    """Who erased a Capture's retained body, when and why."""

    by: str
    at: datetime
    because: str


class GetCaptureReducer(_StrictOperationalModel):
    """What computed a derived Capture: the provider build, operation and its node's input.

    ``provider`` and ``operation`` name what the digests pin: the build's
    ``Provider:NAME/BUILD`` reference (absent when no accepted Provider has
    that artifact) and the operation the Capture's invocation called.
    """

    digest: str
    provider: str | None = Field(default=None, exclude_if=_omit_none)
    operation: str | None = Field(default=None, exclude_if=_omit_none)
    provider_build: str
    operation_signature: str
    implementation: str
    input_template: str


class GetCaptureDerivation(_StrictOperationalModel):
    """A derived Capture's recorded inputs (D-R37 d5): the Captures and state reads it
    was computed from, and its reducer. ``get`` each source to follow the chain."""

    sources: tuple[str, ...] = ()
    reads: tuple[str, ...] = ()
    reducer: GetCaptureReducer | None = Field(default=None, exclude_if=_omit_none)


class GetCaptureCard(_StrictOperationalModel):
    """A retained Capture: its contract, when it was observed, and who cites it.

    ``status`` is whether the store can still produce it, as the evidence
    worker last saw (``status_detail`` names the defect); ``read_capture``
    verifies and reads its material, behind body-read permission.
    """

    capture: str
    digest: str
    contract: str
    version: int | None = Field(default=None, exclude_if=_omit_none)
    source: str | None = Field(default=None, exclude_if=_omit_none)
    #: Absent only for an uncited Capture withheld from this reader (C14): its
    #: envelope is not read for it.
    observed_at: datetime | None = Field(default=None, exclude_if=_omit_none)
    size: int | None = Field(default=None, exclude_if=_omit_none)
    #: ``restricted`` or ``instance``: its exact kind version's access (C14).
    access: str | None = Field(default=None, exclude_if=_omit_none)
    status: Literal["available", "unavailable"]
    status_detail: str | None = Field(default=None, exclude_if=_omit_none)
    erased: GetCaptureErasure | None = Field(default=None, exclude_if=_omit_none)
    #: A derived Capture's sources, reads and reducer; absent for an observation.
    derivation: GetCaptureDerivation | None = Field(default=None, exclude_if=_omit_none)
    subjects: tuple[str, ...] = ()
    citing: tuple[str, ...] = ()
    citing_total: int = Field(default=0, ge=0)
    withheld: BodyRestricted | None = Field(default=None, exclude_if=_omit_none)
    next: tuple[str, ...] = ()


class GetPredictionWindow(_StrictOperationalModel):
    """One bound window of a ResolutionContract, as the settlement worker holds it."""

    window: str
    starts_at: datetime
    ends_at: datetime
    status: PredictionWindowStatus


class GetResolutionContractCard(_StrictOperationalModel):
    contract: str
    lifecycle: str
    hypothesis: str
    # The hypothesis Claim's value as a summary shows it (TruncatedText when long).
    hypothesis_value: ShownValue = None
    window: str
    rule: str
    state: Literal["open", "settleable", "resolved", "unbound", "not_observed"]
    windows: tuple[GetPredictionWindow, ...] = ()
    windows_total: int = Field(default=0, ge=0)
    next: tuple[str, ...] = ()


def _omit_false(value: object) -> bool:
    return value is False


class MandateScope(_StrictOperationalModel):
    """One ClaimType a settle grant covers.

    ``claim_type`` is its ``ClaimType:<predicate>`` ref, ``changes`` the
    change kinds the grant may settle on it with the evidence bases each
    settles on, ``value`` an enum or bool ClaimType's allowed moves, and
    ``binds`` which referent of the changed Claim (its ``subject`` or its
    ``object``) binds the condition query's parameter.
    """

    claim_type: str
    changes: MandateChanges
    value: MandateValueCondition | None = Field(default=None, exclude_if=_omit_none)
    binds: Literal["subject", "object"]


class MandateConditionView(_StrictOperationalModel):
    """The accepted query that is a settle grant's settlement predicate.

    Core binds ``binding_parameter`` from each target's binding referent; every
    other parameter is fixed in ``fixed_parameters``. A target settles only on
    one complete, conflict-free row with every ``required_fields`` value
    present; otherwise the grant does what ``fallback`` says.
    """

    query: str
    binding_parameter: str
    value_parameter: str | None = Field(default=None, exclude_if=_omit_none)
    before_parameter: str | None = Field(default=None, exclude_if=_omit_none)
    fixed_parameters: dict[str, JsonValue] = Field(
        default_factory=dict, exclude_if=lambda value: not value
    )
    required_fields: tuple[str, ...]
    fallback: Literal["refuse", "propose"]


class GetMandateCard(_StrictOperationalModel):
    """One mandate: what it grants, to which exact Line, over what, and until when.

    ``scope`` lists the ClaimTypes a settle grant covers; ``subject_scope`` the
    Subjects it is limited to (artifact paths), absent when it reaches every
    Subject its namespace does; ``condition`` the settlement predicate;
    ``subject_creation`` the Subject kinds a settle may create. ``suspended``
    appears only when the mandate's kill switch is on. ``line`` is the Line it
    grants, at the exact version it pins (``Line:<name>@<digest>``).
    """

    mandate: str
    line: str
    grants: Literal["propose", "settle"]
    lifecycle: str
    state: MandateState
    valid_from: datetime
    expires_at: datetime
    namespace: tuple[str, ...] = ()
    scope: tuple[MandateScope, ...] = Field(default=(), exclude_if=lambda value: not value)
    scope_count: int = Field(default=0, ge=0, exclude_if=lambda value: value == 0)
    scope_defaults: str | None = Field(default=None, exclude_if=_omit_none)
    scope_overrides: tuple[MandateScope, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )
    scope_truncated: bool = Field(default=False, exclude_if=_omit_false)
    subject_scope: tuple[str, ...] | None = Field(default=None, exclude_if=_omit_none)
    subjects: Literal["expected"] | None = Field(default=None, exclude_if=_omit_none)
    condition: MandateConditionView | None = Field(default=None, exclude_if=_omit_none)
    subject_creation: tuple[str, ...] = Field(default=(), exclude_if=lambda value: not value)
    suspended: bool = Field(default=False, exclude_if=_omit_false)
    floor_path: str | None = Field(default=None, exclude_if=_omit_none)
    next: tuple[str, ...] = ()


#: List members a run card shows across its call nodes, at most.
RUN_CARD_LIST_MEMBERS_MAX = 64


class GetRunListMember(_StrictOperationalModel):
    """One member of a call's ``list<capture>`` output, as the run journaled it (D-R37 a).

    ``index`` orders the list; ``request`` is the member's identity (the request
    digest its coordinate carries). ``status`` is core's acquisition decision:
    ``selected`` (committed), ``omitted`` (dropped; the list is then
    incomplete) or ``refused``; ``reason`` is its first reason code.
    """

    field: str
    index: int = Field(ge=0)
    capture: str | None = Field(default=None, exclude_if=_omit_none)
    request: str | None = Field(default=None, exclude_if=_omit_none)
    status: Literal["selected", "omitted", "defaulted", "refused"]
    reason: str | None = Field(default=None, exclude_if=_omit_none)


class GetRunNode(_StrictOperationalModel):
    """One node that finished, in journal order.

    ``duration_us`` is absent: the journal records every event of a run at the
    run's evaluation instant (the deterministic clock), so per-node durations
    are not derivable from it. ``summary`` is what flowed through a node that
    succeeded (its records, rows, Captures, branch or Claim counts), by kind;
    it is absent for a node that refused or failed, and for a kind that keeps
    none (``project``, ``select``, ``invoke``).
    """

    node: str
    kind: str | None = Field(default=None, exclude_if=_omit_none)
    verdict: str | None = Field(default=None, exclude_if=_omit_none)
    sequence: int = Field(ge=1)
    duration_us: int | None = Field(default=None, ge=0, exclude_if=_omit_none)
    summary: NodeRunSummary | None = Field(default=None, exclude_if=_omit_none)
    #: A call with a ``list<capture>`` output: its members in order (the card's
    #: first ``RUN_CARD_LIST_MEMBERS_MAX`` across nodes; ``members_truncated``
    #: when more were journaled).
    members: tuple[GetRunListMember, ...] = Field(default=(), exclude_if=lambda value: not value)
    members_truncated: bool = Field(default=False, exclude_if=lambda value: not value)
    #: The list fields this call ended incomplete: a member was dropped, or the
    #: provider said so (``incomplete_captures``).
    incomplete_captures: tuple[str, ...] = Field(default=(), exclude_if=lambda value: not value)


class GetRunCurrentNode(_StrictOperationalModel):
    node: str
    kind: str
    # The journal time of the event before it: the run's evaluation instant.
    started_at: datetime


class GetRunTrigger(_StrictOperationalModel):
    """What admitted a Line run: the Line, its occurrence, and the enablement that dispatched it."""

    line: str
    occurrence: str | None = Field(default=None, exclude_if=_omit_none)
    enablement: str | None = Field(default=None, exclude_if=_omit_none)
    principal_kind: EnablementPrincipalKind | None = Field(default=None, exclude_if=_omit_none)
    # Withheld, as on a Line card, unless the reader is the enabling credential or an admin.
    enabled_by: str | None = Field(default=None, exclude_if=_omit_none)
    enabled_by_withheld: bool = Field(default=False, exclude_if=lambda value: not value)


class GetPendingInput(_StrictOperationalModel):
    name: str
    waiting_since: datetime


class GetRunOutcome(_StrictOperationalModel):
    """One durable outcome a finished run recorded."""

    sequence: int = Field(ge=1)
    event_kind: str
    node_id: str | None = Field(default=None, exclude_if=_omit_none)
    payload_digest: str
    capture_event: TriggerEventReference | None = Field(default=None, exclude_if=_omit_none)


class GetRunTerminalSummary(_StrictOperationalModel):
    """Compact summary of one terminal node's egress; ``detail="proof"`` holds full children."""

    node_id: str
    kind: Literal["claims", "emit_capture", "post_inbox"]
    verdict: str
    required_authority: str
    settle_outcome: Literal["settled", "proposed"] | None = Field(
        default=None, exclude_if=_omit_none
    )
    accepted_git_oid: str | None = Field(default=None, exclude_if=_omit_none)
    proposal_id: str | None = Field(default=None, exclude_if=_omit_none)
    refusal_code: str | None = Field(default=None, exclude_if=_omit_none)
    children_count: int = Field(default=0, ge=0, exclude_if=lambda value: not value)
    target_paths_count: int = Field(default=0, ge=0, exclude_if=lambda value: not value)
    claims_same_count: int = Field(default=0, ge=0, exclude_if=lambda value: not value)
    claims_diagnostics_count: int = Field(default=0, ge=0, exclude_if=lambda value: not value)
    claims_diagnostics_truncated: int = Field(default=0, ge=0, exclude_if=lambda value: not value)


def summarize_terminal_egress(egress: ProcedureTerminalEgress) -> GetRunTerminalSummary:
    """Collapse a verbose ``ProcedureTerminalEgress`` to counts and top-level handles."""

    return GetRunTerminalSummary(
        node_id=egress.node_id,
        kind=egress.kind,
        verdict=egress.verdict,
        required_authority=egress.required_authority,
        settle_outcome=egress.settle_outcome,
        accepted_git_oid=egress.accepted_git_oid,
        proposal_id=egress.proposal_id,
        refusal_code=egress.refusal_code,
        children_count=len(egress.children),
        target_paths_count=len(egress.target_paths),
        claims_same_count=egress.claims_same_count,
        claims_diagnostics_count=egress.claims_diagnostics_count,
        claims_diagnostics_truncated=egress.claims_diagnostics_truncated,
    )


def trim_run_result_preview(
    value: object, *, max_chars: int = RUN_SUMMARY_RESULT_MAX_CHARS
) -> tuple[object, bool]:
    """Return ``(preview, truncated)`` keeping small values intact and bounding large payloads."""

    if value is None:
        return None, False
    if isinstance(value, str):
        if len(value) <= max_chars:
            return value, False
        return f"{value[:max_chars]}... ({len(value)} chars; full value in detail='proof')", True
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    if len(raw) <= max_chars:
        return value, False
    if isinstance(value, list):
        return (
            {
                "truncated": True,
                "type": "list",
                "length": len(value),
                "preview": raw[:max_chars] + "...",
            },
            True,
        )
    if isinstance(value, dict):
        return (
            {
                "truncated": True,
                "type": "object",
                "key_count": len(value),
                "keys": [str(key) for key in list(value.keys())[:20]],
                "preview": raw[:max_chars] + "...",
            },
            True,
        )
    return raw[:max_chars] + "...", True


class GetProcedureRunCard(_StrictOperationalModel):
    run: str
    procedure: str
    completeness: RunCompleteness | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    status: RunStatus
    nodes_done: int = Field(ge=0)
    nodes_total: int = Field(ge=0)
    current_node: GetRunCurrentNode | None = Field(default=None, exclude_if=_omit_none)
    # The run's admission: its evaluation instant.
    started_at: datetime
    elapsed_us: int | None = Field(default=None, ge=0, exclude_if=_omit_none)
    elapsed_basis: Literal["read_time", "measured_wall_clock"] | None = Field(
        default=None, exclude_if=_omit_none
    )
    nodes: tuple[GetRunNode, ...] = ()
    pending_inputs: tuple[GetPendingInput, ...] = ()
    triggered_by: GetRunTrigger | None = Field(default=None, exclude_if=_omit_none)
    actor: str | None = Field(default=None, exclude_if=_omit_none)
    receipt_digest: str | None = Field(default=None, exclude_if=_omit_none)
    #: Compact run-level counts (written, settled, proposed, refused, inbox).
    counts: RunCounts | None = Field(default=None, exclude_if=_omit_none)
    #: A finished run's typed result value (or a bounded preview when large; full value in proof).
    result: Any = Field(default=None, exclude_if=_omit_none)
    result_truncated: bool = Field(default=False, exclude_if=_omit_false)
    outcomes_count: int | None = Field(default=None, ge=0, exclude_if=_omit_none)
    outcomes_by_kind: dict[str, int] | None = Field(default=None, exclude_if=_omit_none)
    outcomes: tuple[GetRunOutcome, ...] = Field(default=(), exclude_if=lambda value: not value)
    #: Why a run stopped short of a result: code, message, details and repair.
    terminal: ProcedureTerminal | None = Field(default=None, exclude_if=_omit_none)
    #: Compact summary of each terminal node (full children/diagnostics live in detail="proof").
    terminal_egress_summary: tuple[GetRunTerminalSummary, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )
    #: Full terminal egress (kept optional for legacy callers; omitted on compact summaries).
    terminal_egress: tuple[ProcedureTerminalEgress, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )
    #: C14: a finished run that read restricted Captures shows no result or
    #: node summaries to a reader without the key; this says which kinds.
    withheld: BodyRestricted | None = Field(default=None, exclude_if=_omit_none)
    next: tuple[str, ...] = ()


# -- orient section rows -----------------------------------------------------------


class OrientLine(_StrictOperationalModel):
    line: str
    lifecycle: Literal["live", "retired"]
    procedure: str
    authority: Literal["observe", "propose", "settle"]
    trigger: str
    enablement: LineEnablementState | None = Field(default=None, exclude_if=_omit_none)
    triggers_inactive: LineTriggersInactive | None = Field(default=None, exclude_if=_omit_none)
    due: int = Field(default=0, ge=0)
    waiting: int = Field(default=0, ge=0)


class OrientRunbook(_StrictOperationalModel):
    """One Runbook row: its steps, Triggers aimed at it, and its latest run (read live)."""

    runbook: str
    lifecycle: Literal["live", "retired"]
    description: str | None = Field(default=None, exclude_if=_omit_none)
    steps: int = Field(ge=1)
    triggers_total: int = Field(default=0, ge=0)
    last_run: Literal["completed", "stopped"] | None = Field(default=None, exclude_if=_omit_none)
    last_run_at: datetime | None = Field(default=None, exclude_if=_omit_none)


class OrientCapture(_StrictOperationalModel):
    capture: str
    contract: str
    observed_at: datetime
    citing: int = Field(ge=0)


class OrientSourceContract(_StrictOperationalModel):
    """One CaptureContract version a logical source's landed Captures are under.

    ``version`` counts that contract's accepted versions at the current head; it
    is absent when the digest names no accepted version there (``contract``
    then reads ``unresolved:<digest>``).
    """

    contract: str
    version: int | None = Field(default=None, ge=1, exclude_if=_omit_none)
    landings: int = Field(ge=1)


class OrientSourceLanding(_StrictOperationalModel):
    """A logical source's latest landing: the run that landed it and the Capture it landed.

    ``landed_at`` is the landing record's instant, ``run`` and ``line`` the run
    that recorded it (``line`` absent for a direct run). ``capture`` is the
    Capture's handle and ``ref`` its ``Capture:<digest>``; ``observed_at`` and
    ``size`` come from its envelope; ``status``, ``status_detail`` and
    ``erased`` say, as the Capture card does, whether the store can still
    produce it. ``unavailable`` marks a landing whose payload or envelope can
    no longer be read: the landing is listed by its run alone.
    """

    landed_at: datetime
    run: str
    line: str | None = Field(default=None, exclude_if=_omit_none)
    capture: str | None = Field(default=None, exclude_if=_omit_none)
    ref: str | None = Field(default=None, exclude_if=_omit_none)
    observed_at: datetime | None = Field(default=None, exclude_if=_omit_none)
    size: int | None = Field(default=None, ge=0, exclude_if=_omit_none)
    status: Literal["available", "unavailable"] | None = Field(default=None, exclude_if=_omit_none)
    status_detail: str | None = Field(default=None, exclude_if=_omit_none)
    erased: GetCaptureErasure | None = Field(default=None, exclude_if=_omit_none)
    unavailable: bool = Field(default=False, exclude_if=lambda value: value is False)


class SourceCaptureLanding(OrientSourceLanding):
    """A produced_capture event, including repeated landings of the same bytes."""

    record_id: int
    logical_source: str
    contract_digest: str


class SourceCaptureLandings(_StrictOperationalModel):
    source_id: str
    landings: tuple[SourceCaptureLanding, ...]
    next_cursor: str | None = Field(default=None, exclude_if=_omit_none)


class OrientSource(_StrictOperationalModel):
    """One logical source runs have landed Captures from, cited or not.

    ``landings`` counts its landings (the ``capture_landed`` events the
    activity feed lists), ``latest`` is the most recent, and ``contracts`` the
    contract versions they were landed under, each with its count.
    """

    logical_source: str
    landings: int = Field(ge=1)
    latest: OrientSourceLanding
    contracts: tuple[OrientSourceContract, ...]


class OrientCaptureContract(_StrictOperationalModel):
    contract: str
    version: int = Field(ge=1)
    lifecycle: str
    grade: str
    admitted_by: int = Field(ge=0)


class OrientPrediction(_StrictOperationalModel):
    contract: str
    hypothesis: str
    window: str
    open: int = Field(default=0, ge=0)
    settleable: int = Field(default=0, ge=0)
    resolved: int = Field(default=0, ge=0)
    next_close: datetime | None = Field(default=None, exclude_if=_omit_none)


class OrientMandate(_StrictOperationalModel):
    """One mandate row: its grant and state, the ClaimTypes a settle grant covers,
    its condition query's ref, the Subject kinds it may create, and ``suspended``
    when its kill switch is on. ``line`` is the Line it grants. ``get`` reads the
    rest."""

    mandate: str
    line: str
    grants: Literal["propose", "settle"]
    state: MandateState
    expires_at: datetime
    scope: tuple[MandateScope, ...] = Field(default=(), exclude_if=lambda value: not value)
    scope_count: int = Field(default=0, ge=0, exclude_if=lambda value: value == 0)
    scope_defaults: str | None = Field(default=None, exclude_if=_omit_none)
    scope_truncated: bool = Field(default=False, exclude_if=_omit_false)
    condition_query: str | None = Field(default=None, exclude_if=_omit_none)
    subject_creation: tuple[str, ...] = Field(default=(), exclude_if=lambda value: not value)
    suspended: bool = Field(default=False, exclude_if=_omit_false)


__all__ = [
    "CAPTURE_HANDLE_HEX",
    "LINE_CARD_ARMS",
    "LINE_CARD_RUNS",
    "MANDATE_CARD_INLINE_SCOPE_MAX",
    "OPERATIONAL_CARD_LIST_LIMIT",
    "RUNBOOK_CARD_RUNS",
    "RUN_SUMMARY_RESULT_MAX_CHARS",
    "EnablementPrincipalKind",
    "GetCaptureCard",
    "GetCaptureDerivation",
    "GetCaptureReducer",
    "GetCaptureErasure",
    "GetLineEnablement",
    "GetLineCard",
    "GetLineOccurrence",
    "GetLineTrigger",
    "GetMandateCard",
    "GetPendingInput",
    "GetPredictionWindow",
    "GetProcedureRunCard",
    "GetResolutionContractCard",
    "GetRunCurrentNode",
    "GetRunListMember",
    "GetRunNode",
    "GetRunTerminalSummary",
    "GetRunbookCard",
    "GetRunbookStep",
    "RUN_CARD_LIST_MEMBERS_MAX",
    "GetRunTrigger",
    "LineEnablementState",
    "LineTriggersInactive",
    "LiveHead",
    "LiveView",
    "MandateConditionView",
    "MandateScope",
    "MandateState",
    "OrientCaptureContract",
    "OrientCapture",
    "OrientLine",
    "OrientMandate",
    "OrientPrediction",
    "OrientRunbook",
    "OrientSource",
    "OrientSourceContract",
    "OrientSourceLanding",
    "PredictionWindowStatus",
    "RunRow",
    "RunStatus",
    "RunbookStepAvailability",
    "capture_handle",
    "summarize_terminal_egress",
    "trim_run_result_preview",
]
