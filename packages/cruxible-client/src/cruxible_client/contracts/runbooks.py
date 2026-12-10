"""Runbook artifact: a flat, ordered list of Trigger targets (D-R36).

A Runbook names, in order, the same targets a Trigger can aim at: a Line
(``LineTarget``) or a registered internal action (``ActionTarget``). It has no
branching, no parameters of its own and no action kinds of its own: each Line
step runs as that Line's ordinary manual occurrence, on the Line's own
parameters, budgets, authority and mandate, and each action step fires the
registered action exactly as ``action run`` does.

A run goes step by step and stops at the first step that fails or whose
writes go to review (a proposal): a later step would otherwise read state the
review has not decided. The run's record lists every step's outcome and why
it stopped.

A Runbook's preview is static: it is composed from accepted definitions only
(the Lines, their Procedures, Mandates, Queries and Triggers), never executes a
step and never predicts an outcome. It says what each step CAN read, write,
call, settle or propose, which Triggers its writes can set off, and where the
order reads what only a later step, or nothing, writes.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from typing import Annotated, ClassVar, Final, Literal, TypeAlias

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from cruxible_client.contracts.artifacts import (
    ArtifactIdentity,
    ArtifactLifecycle,
    ArtifactNameRef,
    ArtifactPin,
)
from cruxible_client.contracts.canonical import (
    ArtifactDigest,
    pretty_canonical_bytes,
    typed_digest,
)
from cruxible_client.contracts.diagnostics import CompilerDiagnostic
from cruxible_client.contracts.errors import (
    FormatError,
    path_addressable_refusal,
    path_addressable_value_error,
)
from cruxible_client.contracts.gate_outcome import GateOutcome, gate_outcome_for_runbook_run
from cruxible_client.contracts.governance import PermissionTier
from cruxible_client.contracts.mandate_scope import MandateBasis, MandateChangeKind, SettleScopeGap
from cruxible_client.contracts.procedures.node_summary import RunCounts
from cruxible_client.contracts.semantic import SemanticAddress
from cruxible_client.contracts.temporal import ensure_utc
from cruxible_client.contracts.triggers import (
    INTERNAL_ACTIONS,
    ActionTarget,
    InternalActionSpec,
    LineTarget,
)
from cruxible_client.contracts.workspace_file import WorkspaceFilePathClass

RUNBOOK_ARTIFACT_FORMAT: Final = "cruxible-runbook-v1"
#: Steps one Runbook may list: a bound on its run and on its preview.
RUNBOOK_MAX_STEPS: Final = 64
_RUNBOOK_NAME_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,255}$")
#: The one path a Runbook lives at; any other path under ``runbooks/`` is no Runbook.
RUNBOOK_PATH_RE = re.compile(r"^runbooks/[a-z][a-z0-9_.-]{0,255}\.json$")


class RunbookFormatError(FormatError):
    """A Runbook artifact or its successor transition is invalid."""


class _StrictRunbookModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, json_schema_mode_override="validation")


#: Why a Line cannot run as a Runbook step: it takes an event (``trigger_input``),
#: which no step hands it. The law refuses such a Line step; a Procedure step
#: leaves such a Line out of its fan-out.
LINE_TAKES_EVENT: Final = "cruxible.runbook.line_takes_event"


class ProcedureTarget(_StrictRunbookModel):
    """Fan-out step: run each live Line of this Procedure, in Line-name order.

    The Lines are read at the head when the step is reached. A Line that takes
    an event is left out (``cruxible.runbook.line_takes_event``); with no Line
    left the step is skipped (``cruxible.runbook.no_lines_bound``). Each Line
    runs as a Line step does (``LineTarget``): in a Trigger-fired run a Line not
    enabled stops the Runbook with ``not_enabled``, as a Line step's would; a
    manual run runs it under the caller's authority.
    """

    kind: Literal["procedure"] = "procedure"
    procedure: ArtifactNameRef

    @model_validator(mode="after")
    def _procedure(self) -> ProcedureTarget:
        if self.procedure.target.kind != "Procedure":
            raise ValueError("a ProcedureTarget names a Procedure")
        return self


#: One step: a Line, a Procedure fan-out target, or a registered internal action.
RunbookStep: TypeAlias = Annotated[
    LineTarget | ActionTarget | ProcedureTarget, Field(discriminator="kind")
]


class Runbook(_StrictRunbookModel):
    """An ordered list of Lines and internal actions, run in order, stopping on review."""

    artifact_format: Literal["cruxible-runbook-v1"] = RUNBOOK_ARTIFACT_FORMAT
    identity: ArtifactIdentity
    description: str | None = Field(
        default=None, max_length=1024, exclude_if=lambda value: value is None
    )
    steps: tuple[RunbookStep, ...] = Field(min_length=1, max_length=RUNBOOK_MAX_STEPS)
    #: A Runbook names its Lines by identity, so a Line successor never strands it.
    pins: ClassVar[tuple[ArtifactPin, ...]] = ()
    lifecycle: ArtifactLifecycle = ArtifactLifecycle()

    @model_validator(mode="after")
    def _shape(self) -> Runbook:
        if self.identity.kind != "Runbook" or not _RUNBOOK_NAME_RE.fullmatch(self.identity.name):
            raise path_addressable_value_error(
                code="cruxible.runbook.identity_invalid",
                kind="Runbook",
                value=self.identity.qualified,
                pattern=_RUNBOOK_NAME_RE.pattern,
                detail="must be kind Runbook" if self.identity.kind != "Runbook" else None,
            )
        return self

    @property
    def lines(self) -> tuple[ArtifactIdentity, ...]:
        """Every Line the steps name, in first-step order, once each."""

        return tuple(
            dict.fromkeys(step.line.target for step in self.steps if isinstance(step, LineTarget))
        )

    @property
    def procedures(self) -> tuple[ArtifactIdentity, ...]:
        """Every Procedure the steps fan out over, in first-step order, once each."""

        return tuple(
            dict.fromkeys(
                step.procedure.target for step in self.steps if isinstance(step, ProcedureTarget)
            )
        )


def runbook_path(name: str) -> str:
    if not _RUNBOOK_NAME_RE.fullmatch(name):
        raise path_addressable_refusal(
            RunbookFormatError,
            code="cruxible.runbook.identity_invalid",
            kind="Runbook",
            value=name,
            pattern=_RUNBOOK_NAME_RE.pattern,
        )
    return f"runbooks/{name}.json"


def render_runbook(runbook: Runbook) -> bytes:
    return pretty_canonical_bytes(runbook.model_dump(mode="json"))


def runbook_digest(runbook: Runbook) -> ArtifactDigest:
    return typed_digest(
        ArtifactDigest, "playbill-runbook-artifact-v1", runbook.model_dump(mode="json")
    )


def parse_runbook(content: bytes, *, path: str) -> Runbook:
    try:
        runbook = Runbook.model_validate(json.loads(content))
    except (UnicodeDecodeError, ValueError) as exc:
        raise RunbookFormatError("Runbook failed strict validation") from exc
    if runbook_path(runbook.identity.name) != path:
        raise RunbookFormatError("Runbook identity/path disagreement")
    if render_runbook(runbook) != content:
        raise RunbookFormatError("Runbook is not in canonical wire form")
    return runbook


class AcceptedRunbook(_StrictRunbookModel):
    path: str
    runbook: Runbook
    artifact_digest: str

    @model_validator(mode="after")
    def _binding(self) -> AcceptedRunbook:
        if self.path != runbook_path(self.runbook.identity.name):
            raise ValueError("accepted Runbook path does not reproduce")
        if self.artifact_digest != runbook_digest(self.runbook).tagged:
            raise ValueError("accepted Runbook digest does not reproduce")
        return self


@dataclass(frozen=True)
class RunbookLineState:
    """What the Runbook law reads of one named Line in the final candidate."""

    live: bool
    #: The Line binds its triggering Capture to a Source input: a manual
    #: occurrence of it needs an event, which a Runbook step never supplies.
    takes_event: bool = False


@dataclass(frozen=True)
class RunbookProcedureState:
    """What the Runbook law reads of one named Procedure in the final candidate."""

    live: bool


class RunbookLawResult(_StrictRunbookModel):
    verdict: Literal["accepted", "refused"]
    artifact_digest: str | None = None
    required_tier: PermissionTier | None = None
    diagnostics: tuple[CompilerDiagnostic, ...] = ()


def _refusal(code: str, message: str, *, path: str) -> RunbookLawResult:
    return RunbookLawResult(
        verdict="refused",
        diagnostics=(
            CompilerDiagnostic(
                code=code,
                severity="error",
                message=message,
                subject=SemanticAddress.whole_artifact(path),
            ),
        ),
    )


def evaluate_runbook_law(
    runbook: Runbook,
    *,
    path: str,
    predecessor: AcceptedRunbook | None,
    lines: Mapping[str, RunbookLineState],
    procedures: Mapping[str, RunbookProcedureState] = MappingProxyType({}),
    actions: Mapping[str, InternalActionSpec] = INTERNAL_ACTIONS,
) -> RunbookLawResult:
    """Judge one Runbook against its predecessor and the targets it names.

    ``lines`` holds, by qualified identity, the state of each Line the steps
    name in the final candidate; a Line it lacks is absent. A live Runbook's
    every Line must be live and run without an event, and every action must
    be registered. A retiring Runbook is judged only for its succession.
    O(steps): one lookup per step.
    """

    if path != runbook_path(runbook.identity.name):
        return _refusal(
            "cruxible.runbook.path_mismatch", "Runbook identity/path disagreement.", path=path
        )
    if predecessor is None:
        if runbook.lifecycle.predecessor_digest is not None:
            return _refusal(
                "cruxible.runbook.invalid_genesis",
                "A new Runbook cannot name a predecessor.",
                path=path,
            )
    else:
        if runbook.identity != predecessor.runbook.identity:
            return _refusal(
                "cruxible.runbook.stable_identity_changed",
                "A Runbook successor must retain its stable identity.",
                path=path,
            )
        if runbook.lifecycle.predecessor_digest != predecessor.artifact_digest:
            return _refusal(
                "cruxible.runbook.predecessor_mismatch",
                "A Runbook successor does not pin its exact predecessor.",
                path=path,
            )
        if runbook.lifecycle.state == "live" and predecessor.runbook.lifecycle.state == "retired":
            return _refusal(
                "cruxible.runbook.revival_refused",
                "A retired Runbook cannot be revived; propose a new Runbook identity instead.",
                path=path,
            )
    if runbook.lifecycle.state == "live":
        for index, step in enumerate(runbook.steps, start=1):
            if isinstance(step, ActionTarget):
                if step.action not in actions:
                    return _refusal(
                        "cruxible.runbook.action_unknown",
                        f"Step {index}: internal action {step.action!r} is not registered; a "
                        "Runbook step may fire one of: " + ", ".join(sorted(actions)) + ".",
                        path=path,
                    )
                continue
            if isinstance(step, ProcedureTarget):
                qualified = step.procedure.target.qualified
                proc_state = procedures.get(qualified)
                if proc_state is None or not proc_state.live:
                    return _refusal(
                        "cruxible.runbook.procedure_unavailable",
                        f"Step {index}: {qualified!r} is not a live accepted Procedure in this "
                        "candidate; accept the Procedure first.",
                        path=path,
                    )
                continue
            qualified = step.line.target.qualified
            state = lines.get(qualified)
            if state is None or not state.live:
                return _refusal(
                    "cruxible.runbook.line_unavailable",
                    f"Step {index}: {qualified!r} is not a live accepted Line in this "
                    "candidate; accept the Line first.",
                    path=path,
                )
            if state.takes_event:
                return _refusal(
                    LINE_TAKES_EVENT,
                    f"Step {index}: {qualified!r} binds its triggering Capture to a Source "
                    "input, and a Runbook step runs without an event; run it from its own "
                    "capture_landing Trigger instead.",
                    path=path,
                )
    return RunbookLawResult(
        verdict="accepted",
        artifact_digest=runbook_digest(runbook).tagged,
        required_tier="governed_write",
    )


# --- Running ---------------------------------------------------------------

RunbookStepStatus: TypeAlias = Literal[
    # The Line run succeeded and nothing it wrote waits for review.
    "succeeded",
    # The Line run succeeded and sent writes to review: the run stops here.
    "proposed",
    # The Line run refused or failed: the run stops here.
    "failed",
    # A Trigger-fired run: the Line is not enabled, so nothing may run it.
    "not_enabled",
    # A replayed fire: the step's target (its Line, or its action) no longer
    # exists, so the claimed plan cannot run it.
    "unavailable",
    # The internal action was fired into the trigger journal.
    "fired",
    # A Procedure fan-out step had 0 bound live Lines: recorded and continued.
    "skipped",
    # An earlier step stopped the run.
    "not_run",
]
RunbookStopReason: TypeAlias = Literal[
    "step_failed", "step_proposed", "line_not_enabled", "target_unavailable"
]


class RunbookStepOutcome(_StrictRunbookModel):
    """What one step did: its Line run (or action fire) and how it stood."""

    tag: Literal["cruxible-runbook-step-outcome-v1"] = "cruxible-runbook-step-outcome-v1"
    step: int = Field(ge=1)
    target: RunbookStep
    status: RunbookStepStatus
    #: The Line run this step admitted, readable with ``get`` like any run.
    run_id: str | None = Field(default=None, exclude_if=lambda value: value is None)
    run_status: str | None = Field(default=None, exclude_if=lambda value: value is None)
    #: The proposals the step's writes went to, or the open one it kept.
    proposal_ids: tuple[str, ...] = Field(default=(), exclude_if=lambda value: not value)
    #: The trigger journal event an action step fired.
    event_id: int | None = Field(default=None, exclude_if=lambda value: value is None)
    #: The refusal or failure code a failed step stopped on.
    code: str | None = Field(default=None, exclude_if=lambda value: value is None)
    message: str | None = Field(default=None, exclude_if=lambda value: value is None)
    #: The Line run's counts (written, settled, proposed, refused, inbox,
    #: completeness): a "succeeded" step can still have refused every item.
    counts: RunCounts | None = Field(default=None, exclude_if=lambda value: value is None)
    #: For a Line step expanded from a Procedure fan-out step, that Procedure's name.
    from_procedure: str | None = Field(default=None, exclude_if=lambda value: value is None)
    #: Accepted generation Git OID written when a Line step settled cleanly.
    accepted_git_oid: str | None = Field(default=None, exclude_if=lambda value: value is None)
    #: Affected identities reported by a declared domain refusal or policy stop.
    affected_identities: tuple[str, ...] = Field(default=(), exclude_if=lambda value: not value)
    #: Actionable repair hint from a declared domain refusal, policy stop, or proposal.
    repair: str | None = Field(default=None, exclude_if=lambda value: value is None)
    #: Structured gate outcome for this step when it ran.
    gate_outcome: GateOutcome | None = Field(default=None, exclude_if=lambda value: value is None)


def runbook_attention_steps(steps: tuple[RunbookStepOutcome, ...]) -> tuple[int, ...]:
    """The steps whose Line run counts need attention, in order, once each.

    A Procedure step's expanded Lines share its step number: it is named once.
    """

    return tuple(
        dict.fromkeys(
            item.step for item in steps if item.counts is not None and item.counts.needs_attention
        )
    )


class RunbookRunResult(_StrictRunbookModel):
    """One run of a Runbook: every step's outcome, in order, and why it stopped."""

    tag: Literal["cruxible-runbook-run-v1"] = "cruxible-runbook-run-v1"
    run_id: str
    runbook: str
    runbook_artifact_digest: str
    mode: Literal["manual", "trigger"]
    trigger: str | None = Field(default=None, exclude_if=lambda value: value is None)
    started_at: datetime
    finished_at: datetime
    status: Literal["completed", "stopped"]
    stop_reason: RunbookStopReason | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    stopped_at_step: int | None = Field(default=None, exclude_if=lambda value: value is None)
    steps: tuple[RunbookStepOutcome, ...]
    #: The steps whose Line run was incomplete, refused items, or posted to the
    #: inbox: a "completed" run with any of these did not do all it could.
    attention_steps: tuple[int, ...] = Field(default=(), exclude_if=lambda value: not value)
    #: F6.2: single top-level structured gate outcome across the Runbook run.
    gate_outcome: GateOutcome | None = Field(default=None, exclude_if=lambda value: value is None)

    _times = field_validator("started_at", "finished_at")(ensure_utc)

    @model_validator(mode="after")
    def _stop(self) -> RunbookRunResult:
        if (self.status == "stopped") != (self.stop_reason is not None):
            raise ValueError("a stopped run names its stop reason, and only a stopped run")
        if (self.stop_reason is None) != (self.stopped_at_step is None):
            raise ValueError("a stop reason names the step it stopped at")
        attention = runbook_attention_steps(self.steps)
        if self.attention_steps != attention:
            raise ValueError("attention_steps names exactly the steps whose counts need attention")
        if self.gate_outcome is None:
            object.__setattr__(self, "gate_outcome", gate_outcome_for_runbook_run(self))
        return self

    def __str__(self) -> str:
        """The run as ``cruxible runbook run`` prints it; ``repr()`` is its first line."""

        from cruxible_client.contracts.text_display import runbook_run_lines

        return "\n".join(runbook_run_lines(self))

    def __repr__(self) -> str:
        from cruxible_client.contracts.text_display import one_line_repr

        return one_line_repr(self)


class RunbookRunRequest(_StrictRunbookModel):
    """Run one accepted Runbook now, step by step, under the caller's authority."""

    tag: Literal["cruxible-runbook-run-request-v1"] = "cruxible-runbook-run-request-v1"
    runbook: str

    @field_validator("runbook")
    @classmethod
    def _name(cls, value: str) -> str:
        runbook_path(value.removeprefix("Runbook:"))
        return value.removeprefix("Runbook:")


# --- Preview ---------------------------------------------------------------


class RunbookPreviewRead(_StrictRunbookModel):
    """One read a step's Procedure declares, and the vocabulary behind it."""

    node_id: str
    query: str | None = Field(default=None, exclude_if=lambda value: value is None)
    #: The ClaimTypes the read reads: the Query's predicates, or the read's own.
    claim_types: tuple[str, ...]
    #: The Subject kinds those ClaimTypes are about, and each kind's key ClaimTypes.
    subject_kinds: tuple[str, ...] = ()
    key_claim_types: tuple[str, ...] = ()
    #: A read fed by a call or derive output: it runs mid-run (D-R38).
    late: bool = False


class RunbookPreviewWrite(_StrictRunbookModel):
    """One claims node a step's Procedure declares: the ClaimTypes it can write."""

    node_id: str
    subject_kind: str
    #: The node may create Subjects of ``subject_kind`` (``create: if_absent``).
    creates_subjects: bool = False
    claim_types: tuple[str, ...]
    #: Subject kinds its values may create.
    creates_object_kinds: tuple[str, ...] = ()
    #: The node judges absence (``expect``): it can retire held Claims.
    judges_absence: bool = False


class RunbookPreviewCall(_StrictRunbookModel):
    """One provider call: its slot's capability, the signature derived from it, and the
    binding the Line pins."""

    node_id: str
    slot: str
    #: The capability the slot names, ``name@N``.
    capability: str | None = None
    signature_in: str | None = None
    signature_out: str | None = None
    effect: str | None = None
    build: str | None = None
    operation: str | None = None
    #: The CaptureContracts the call lands Captures under.
    captures: tuple[str, ...] = ()


#: What an external input is: a workspace file a person or agent supplies, the
#: files a workspace glob matches, a fetch the run makes, or the Capture a
#: Trigger hands the run.
RunbookInputKind: TypeAlias = Literal[
    "workspace_file", "workspace_glob", "fetch", "trigger_capture"
]
#: Whether a workspace file is there now, checked with the daemon reader's own
#: rules (no-follow stats and a read-access open; no byte read): ``refused``
#: names the path class the reader would refuse with, ``no_workspace`` means no
#: workspace is attached.
RunbookInputState: TypeAlias = Literal["present", "absent", "refused", "no_workspace"]


class RunbookPreviewInputLimits(_StrictRunbookModel):
    """The limits the input's CaptureContract declares (and a glob's file cap)."""

    #: The most bytes one read takes (the CaptureContract's selection budget).
    max_bytes: int | None = Field(default=None, exclude_if=lambda value: value is None)
    #: The decoding limits: decoded bytes, nesting depth and records.
    decoded_bytes: int | None = Field(default=None, exclude_if=lambda value: value is None)
    depth: int | None = Field(default=None, exclude_if=lambda value: value is None)
    records: int | None = Field(default=None, exclude_if=lambda value: value is None)
    #: The most files a glob read takes.
    max_files: int | None = Field(default=None, exclude_if=lambda value: value is None)
    #: A fetch request's own ``max_bytes`` (the Line's parameter), when it sets
    #: one; the landed Capture is still held to ``max_bytes``.
    request_max_bytes: int | None = Field(default=None, exclude_if=lambda value: value is None)


class RunbookPreviewInput(_StrictRunbookModel):
    """One input the step's run takes from outside accepted state, as declared.

    ``location`` is the path, glob or URL, resolved from the Line's parameters
    (null when the run computes it). ``description`` is the params Contract
    field's description for ``parameter``, as the author wrote it (null when
    none is written). ``state`` is reported for a workspace file only.
    """

    node_id: str
    kind: RunbookInputKind
    location: str | None
    parameter: str | None
    description: str | None
    #: The workspace a workspace read names, when it names one.
    workspace: str | None = Field(default=None, exclude_if=lambda value: value is None)
    capture_contract: str | None
    #: The CaptureContract's declared decoding format.
    format: Literal["json", "csv", "text", "bytes"] | None = None
    limits: RunbookPreviewInputLimits = RunbookPreviewInputLimits()
    #: A fetch's permitted origins from the Line's acquisition rule (absent: any).
    origins: tuple[str, ...] | None = Field(default=None, exclude_if=lambda value: value is None)
    state: RunbookInputState | None = Field(default=None, exclude_if=lambda value: value is None)
    #: The path class a read would refuse with (``state: refused`` only).
    refused: WorkspaceFilePathClass | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def _state(self) -> RunbookPreviewInput:
        if (self.refused is not None) != (self.state == "refused"):
            raise ValueError("a refused input names its path class, and only a refused one")
        if self.state is not None and self.kind != "workspace_file":
            raise ValueError("presence is reported for a workspace file only")
        if self.origins is not None and self.kind != "fetch":
            raise ValueError("origins belong to a fetch")
        return self


class RunbookSettleChange(_StrictRunbookModel):
    """One change kind a settle grant covers, and the evidence bases it settles on."""

    change: MandateChangeKind
    basis: tuple[MandateBasis, ...]


class RunbookSettleScope(_StrictRunbookModel):
    """One ClaimType a settle grant covers, with every restriction the grant states."""

    claim_type: str
    changes: tuple[RunbookSettleChange, ...]
    binding_subject_role: Literal["subject", "object"] = "subject"
    #: Enum/bool value restrictions: the held values a change may replace and write.
    value_from: tuple[str | bool, ...] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    value_to: tuple[str | bool, ...] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class RunbookPreviewAuthority(_StrictRunbookModel):
    """What the step's Line may do with its writes, from its Mandate scope.

    Static: a write is shown as settling only when every restriction of the
    grant can be proven from definitions (ClaimType, change kind, the value's
    evidence basis, no value or Subject restriction). Anything that cannot be
    proven is listed in ``review_gaps`` and may go to review.
    """

    max_authority: Literal["observe", "propose", "settle"]
    mandates: tuple[str, ...] = ()
    grants: Literal["propose", "settle"] | None = None
    #: The settle grant's scope, restrictions included.
    settles: tuple[RunbookSettleScope, ...] = ()
    #: Subject kinds whose creation settles with the change.
    settles_creation: tuple[str, ...] = ()
    #: The settle grant's Subject fence: an explicit Subject scope (artifact
    #: paths), and/or ``expected`` (targets fenced by the claims ``within``).
    subject_scope: tuple[str, ...] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    subjects: Literal["expected"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    #: The settle grant checks a condition Query (``condition_query``) and, when
    #: it does not hold, falls back as ``condition_fallback`` says.
    conditional: bool = False
    condition_query: str | None = Field(default=None, exclude_if=lambda value: value is None)
    condition_fallback: Literal["refuse", "propose"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    #: Why a write cannot be proven to settle: each (ClaimType, change, basis)
    #: and the scope term that leaves it out.
    review_gaps: tuple[SettleScopeGap, ...] = ()
    #: ClaimTypes the step can write (or retire) that may go to a proposal,
    #: which would stop the run.
    proposes: tuple[str, ...] = ()
    #: Subject kinds the step can create outside the grant's creation scope.
    proposes_creation: tuple[str, ...] = ()
    #: Whether any write can go to review (and so stop the run).
    may_stop_run: bool


class RunbookPreviewCascade(_StrictRunbookModel):
    """A Trigger the step's writes can set off, during or after the run."""

    trigger: str
    schedule: Literal["capture_landing", "generation_accepted"]
    target_kind: Literal["line", "action", "runbook"]
    target: str
    #: The CaptureContract whose landing fires it (capture_landing only).
    capture_contract: str | None = Field(default=None, exclude_if=lambda value: value is None)
    #: The target is a Line this Runbook also runs.
    in_runbook: bool = False


class RunbookPreviewStep(_StrictRunbookModel):
    step: int = Field(ge=1)
    target: RunbookStep
    #: The step's Line or Procedure is not live: the run would stop here.
    unavailable: bool = Field(default=False, exclude_if=lambda value: not value)
    #: For a Line step expanded from a Procedure fan-out step, that Procedure's name.
    from_procedure: str | None = Field(default=None, exclude_if=lambda value: value is None)
    #: Accepted generation Git OID written when a Line step settled cleanly.
    accepted_git_oid: str | None = Field(default=None, exclude_if=lambda value: value is None)
    #: Affected identities reported by a declared domain refusal or policy stop.
    affected_identities: tuple[str, ...] = Field(default=(), exclude_if=lambda value: not value)
    #: Actionable repair hint from a declared domain refusal, policy stop, or proposal.
    repair: str | None = Field(default=None, exclude_if=lambda value: value is None)
    #: Structured gate outcome for this step when it ran.
    gate_outcome: GateOutcome | None = Field(default=None, exclude_if=lambda value: value is None)
    #: A Procedure step's Line the run leaves out, and why: it takes an event.
    #: Listed under the Procedure step's number with nothing else; it never runs.
    excluded: Literal["cruxible.runbook.line_takes_event"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    procedure: str | None = Field(default=None, exclude_if=lambda value: value is None)
    reads: tuple[RunbookPreviewRead, ...] = ()
    writes: tuple[RunbookPreviewWrite, ...] = ()
    calls: tuple[RunbookPreviewCall, ...] = ()
    #: What the step's run takes from outside accepted state.
    inputs: tuple[RunbookPreviewInput, ...] = ()
    authority: RunbookPreviewAuthority | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    #: The action's declared effect, for an action step.
    action_effect: str | None = Field(default=None, exclude_if=lambda value: value is None)
    cascades: tuple[RunbookPreviewCascade, ...] = ()


class RunbookOrderProblem(_StrictRunbookModel):
    """A read the order cannot serve: reported, never fixed."""

    kind: Literal["reads_later_write", "reads_unwritten", "reads_unbound_write"]
    step: int = Field(ge=1)
    claim_type: str
    #: The later steps that write it (``reads_later_write``), or the earlier
    #: Procedure steps no live Line runs that would (``reads_unbound_write``).
    written_by_steps: tuple[int, ...] = ()
    #: Live Lines outside the Runbook that write it.
    outside_writers: tuple[str, ...] = ()


class RunbookPreview(_StrictRunbookModel):
    """A static composed graph of one Runbook, from accepted definitions only.

    It never executes a step, reads no Claims, Captures or journals, and
    predicts no outcome: no record counts, no value changes, no whether a
    proposal happens. It says what each step can do, and what each step's run
    needs from outside: the one thing it checks beyond definitions is whether
    each workspace file a step reads is there (a stat; no byte is read).
    """

    tag: Literal["cruxible-runbook-preview-v1"] = "cruxible-runbook-preview-v1"
    runbook: str
    runbook_artifact_digest: str
    description: str | None = Field(default=None, exclude_if=lambda value: value is None)
    generation_root: str
    steps: tuple[RunbookPreviewStep, ...]
    order_problems: tuple[RunbookOrderProblem, ...] = ()

    def __str__(self) -> str:
        """The preview as ``cruxible runbook preview`` prints it; ``repr()`` is its first line."""

        from cruxible_client.contracts.text_display import runbook_preview_lines

        return "\n".join(runbook_preview_lines(self))

    def __repr__(self) -> str:
        from cruxible_client.contracts.text_display import one_line_repr

        return one_line_repr(self)


__all__ = [
    "RUNBOOK_ARTIFACT_FORMAT",
    "LINE_TAKES_EVENT",
    "RUNBOOK_MAX_STEPS",
    "RUNBOOK_PATH_RE",
    "AcceptedRunbook",
    "ProcedureTarget",
    "Runbook",
    "RunbookFormatError",
    "RunbookInputKind",
    "RunbookInputState",
    "RunbookLawResult",
    "RunbookLineState",
    "RunbookProcedureState",
    "RunbookOrderProblem",
    "RunbookPreview",
    "RunbookPreviewAuthority",
    "RunbookPreviewCall",
    "RunbookPreviewCascade",
    "RunbookPreviewInput",
    "RunbookPreviewInputLimits",
    "RunbookPreviewRead",
    "RunbookPreviewStep",
    "RunbookPreviewWrite",
    "RunbookRunRequest",
    "RunbookRunResult",
    "RunbookSettleChange",
    "RunbookSettleScope",
    "RunbookStep",
    "RunbookStepOutcome",
    "RunbookStepStatus",
    "RunbookStopReason",
    "evaluate_runbook_law",
    "parse_runbook",
    "render_runbook",
    "runbook_digest",
    "runbook_path",
]
