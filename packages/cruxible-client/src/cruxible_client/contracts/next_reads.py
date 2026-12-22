"""Lean work-queue (``next``) and access-profile wire contracts."""

from __future__ import annotations

from typing import Annotated, Any, Literal, TypeAlias

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from cruxible_client.contracts.canonical import Sha256Value, validate_sha256_tagged
from cruxible_client.contracts.codes import CurrentCode
from cruxible_client.contracts.principals import AuthoringRefusal
from cruxible_client.contracts.projection import AcceptedCoordinate

SourceAccessClass: TypeAlias = Literal["public", "instance", "restricted"]


class CoverageAccessProfile(BaseModel):
    """Which access classes this caller may be told about, and how to refuse.

    ``disclose_restricted_existence`` is the §11.6.3 non-disclosure branch: when
    it is false, the boundary is reported incomplete (`partial`) without naming
    the restricted material at all, rather than reporting `denied` and thereby
    revealing that restricted coverage exists.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-coverage-access-profile-v1"] = "playbill-coverage-access-profile-v1"
    profile_id: str = Field(pattern=r"^[a-z][a-z0-9_.-]{0,127}$")
    permitted_access_classes: tuple[SourceAccessClass, ...] = ("public", "instance")
    disclose_restricted_existence: bool = True

    @field_validator("permitted_access_classes")
    @classmethod
    def _classes(cls, value: tuple[SourceAccessClass, ...]) -> tuple[SourceAccessClass, ...]:
        expected = tuple(sorted(set(value), key=lambda item: item.encode("utf-8")))
        if value != expected:
            raise ValueError("permitted access classes must be sorted and unique")
        return value

    def permits(self, access_class: SourceAccessClass) -> bool:
        return access_class in self.permitted_access_classes


class PriorRefusalCoverage(BaseModel):
    """How far earlier retirements were indexed when receipts were read.

    Present only while the index is catching up: receipts then reflect
    retirements accepted through ``indexed_through_generation`` of
    ``accepted_generation``. Rejections are always current.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["cruxible-prior-refusal-coverage-v1"] = "cruxible-prior-refusal-coverage-v1"
    indexed_through_generation: int = Field(ge=0)
    accepted_generation: int = Field(ge=0)

    @model_validator(mode="after")
    def _behind(self) -> PriorRefusalCoverage:
        if self.indexed_through_generation >= self.accepted_generation:
            raise ValueError("coverage is reported only while the index is behind")
        return self


NextReason: TypeAlias = Literal[
    "claim_conflicted",
    "claim_uncovered",
    "claim_stale_evidence",
    "citation_drifted",
    "citation_source_unobserved",
    "evidence_expiring",
    "floor_invalid",
    "projection_dirty",
    "projection_backing_stale",
    "claim_dependency_stale",
    "claim_attestation_threshold_met",
    "claim_contradicting_evidence_available",
    "claim_new_evidence_supporting",
    "claim_new_evidence_unreviewed",
    "document_modified",
    "workspace_binding_missing",
    "unregistered_projection_block",
    "projection_marker_invalid",
    "proposal_stale",
    "proposal_awaiting_approval",
    "proposal_awaiting_activation",
    "mandate_expiring",
    "consumer_stalled",
    "line_coverage_gap",
    "trigger_instants_missed",
    "line_work_pending",
    "line_disabled_by_upgrade",
    "line_not_enabled",
    "line_run_failed",
    "line_settled_prior_refusals",
    "line_inbox_unread",
    "line_input_missing",
    "evidence_unavailable",
    "claim_evidence_erased",
    "prediction_settleable",
    "prediction_window_unbindable",
    "subject_kind_undeclared",
    "kit_resume_blocked",
    "vocabulary_file_behind",
    "vocabulary_file_baseline_invalid",
]
#: How much a row asks of its reader, most first. ``setup`` is a choice the
#: operator owns rather than something wrong (a Line accepted but not yet
#: enabled): it sorts after every problem and no problem count includes it.
NextSeverity: TypeAlias = Literal["blocking", "repair", "warning", "setup"]
#: An operand only the caller holds, which a repair's command shows as a
#: placeholder to replace: ``because`` (TEXT), ``file`` (FILE#ANCHOR),
#: ``capture`` (CAP), ``value`` (VALUE).
NextRepairOperand: TypeAlias = Literal["because", "file", "capture", "value"]
#: Why a repair is withheld from this caller: its permission ``tier``, an MCP
#: tool ``allowlist`` (``CRUXIBLE_MCP_TOOLS``) that omits it, a legacy MCP
#: ``profile``, a caller that cannot author here at all (``authoring``),
#: or a repair only its ``author`` may run (a stale proposal's readmit).
NextRepairGate: TypeAlias = Literal["tier", "allowlist", "profile", "authoring", "author"]
NextRepairOperation: TypeAlias = Literal[
    "cruxible.claim.retire",
    "cruxible.rebind",
    "cruxible.get",
    "cruxible.set",
    "cruxible.write",
    "cruxible.floor.export",
    "cruxible.block.depublish",
    "cruxible.block.detach",
    "cruxible.block.repin",
    "cruxible.block.sync",
    "cruxible.files.propose",
    "cruxible.proposal.readmit",
    "cruxible.proposal.approve",
    "cruxible.proposal.activate",
    "cruxible.compiler.upgrade",
    "cruxible.line.enable",
    "cruxible.line.evaluate",
    "cruxible.line.dispatch",
    "cruxible.runbook.run",
    "cruxible.action.run",
    "cruxible.inbox.list",
    "cruxible.prediction.settle",
    "cruxible.kit.add",
    "cruxible.vocabulary.export",
    "hand_edit",
]
# The next queue's own refusals that carry a declared repair. A page cursor
# names the whole queue it continues; once that queue moves, re-reading page
# one is the repair.
NextRefusalCode: TypeAlias = Literal[
    "cruxible.next.cursor_mismatch",
    "cruxible.next.lease_conflict",
    "cruxible.next.lease_ttl_invalid",
    "cruxible.next.ref_unsupported",
]


class NextRepair(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    operation: Annotated[NextRepairOperation, CurrentCode]
    target: str
    required_change: str
    arguments: Any = Field(default_factory=dict)
    # Composed by the daemon from the fields beside it; absent on a hand edit
    # and on an operation whose arguments do not name every operand.
    command: str | None = None
    #: Other repairs for the same row when the agent judges which applies (retire
    #: the losing contender, re-bind or retire a drifted citation). Each is
    #: composed for this caller like the primary; one it cannot run is left out.
    #: Absent on a row with one repair, so its bytes and ``item_id`` hold.
    alternatives: tuple[NextRepair, ...] = Field(default=(), exclude_if=lambda value: not value)
    #: Operands only the caller holds; ``command`` shows each as a placeholder
    #: (TEXT, FILE#ANCHOR, CAP) to replace. Absent when it names every operand.
    operands_to_add: tuple[NextRepairOperand, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )

    @field_validator("alternatives")
    @classmethod
    def _flat_alternatives(cls, value: tuple[NextRepair, ...]) -> tuple[NextRepair, ...]:
        if any(item.alternatives for item in value):
            raise ValueError("a repair alternative carries no alternatives of its own")
        return value


class NextRepairRequirement(BaseModel):
    """What running a withheld repair needs that this caller does not have.

    The row stays in the queue; only its repair is withheld. ``because`` names
    the gate: the permission ``tier`` the ``tool`` runs at, the MCP tool
    ``profile`` that advertises it, and/or ``authoring`` when this caller cannot
    author here at all; ``authoring_refusal`` then carries whoami's code,
    detail and repair. ``author``: only the proposal's author runs it.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-next-repair-requirement-v1"] = "playbill-next-repair-requirement-v1"
    operation: Annotated[NextRepairOperation, CurrentCode]
    tool: str
    tier: Literal["read_only", "governed_write", "graph_write", "admin"]
    profile: Literal["full"] | None = None
    because: list[NextRepairGate]
    authoring_refusal: AuthoringRefusal | None = None


class NextFinding(BaseModel):
    """One more finding about the same underlying fact as the row that carries it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-next-finding-v1"] = "playbill-next-finding-v1"
    severity: NextSeverity
    reason: NextReason
    subject_identity: str
    related_identities: list[str] = Field(default_factory=list)
    detail: Any = Field(default_factory=dict)
    # None when this caller cannot run it; `repair_requires` then says why.
    repair: NextRepair | None
    repair_requires: NextRepairRequirement | None = None


class WorkLease(BaseModel):
    """Active work reservation as shown by next. The holder's token stays private."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    principal_id: str
    acquired_at: str
    expires_at: str


class WorkLeaseResult(BaseModel):
    """A claim or renewal returns the acquisition token. Release returns just the item."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    item_id: str
    lease: WorkLease | None = Field(default=None, exclude_if=lambda value: value is None)
    lease_token: str | None = Field(default=None, exclude_if=lambda value: value is None)


class NextItem(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-next-item-v1"] = "playbill-next-item-v1"
    item_id: str
    lease: WorkLease | None = Field(default=None, exclude_if=lambda value: value is None)
    severity: NextSeverity
    reason: NextReason
    subject_identity: str
    related_identities: list[str] = Field(default_factory=list)
    detail: Any = Field(default_factory=dict)
    # None when this caller's surface, tool profile or tier cannot run it: the
    # row stays, and `repair_requires` says what running it needs.
    repair: NextRepair | None
    findings: list[NextFinding] = Field(
        default_factory=list,
        exclude_if=lambda value: not value,
    )
    repair_requires: NextRepairRequirement | None = None
    #: When the condition this row's reason reports began, read from state that
    #: already records it (a Line's acceptance, a run's failure, an attestation,
    #: a window's close). Absent when no record gives it cheaply. Not part of
    #: ``item_id``: it describes the row, it does not identify it. A delta
    #: carries a kept row whose ``since`` moved, under the same ``item_id``.
    since: str | None = Field(default=None, exclude_if=lambda value: value is None)

    _item_id = field_validator("item_id")(validate_sha256_tagged)


class NextHealth(BaseModel):
    """One environment facet: its state, what it saw, and the repair if it needs one."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-next-health-v1"] = "playbill-next-health-v1"
    state: str
    detail: Any = Field(default_factory=dict)
    repair: NextRepair | None = None
    # The facet needs a repair this caller cannot perform, so it was dropped.
    repair_hidden: bool = False
    repair_requires: NextRepairRequirement | None = None


class NextStatus(BaseModel):
    """The environment the queue was read in, beside the work rather than in it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-next-status-v1"] = "playbill-next-status-v1"
    blocking: bool
    instance: NextHealth
    floor: NextHealth
    ledger_mirror: NextHealth
    provider_lane: NextHealth
    procedure_catalog: NextHealth
    compiler: NextHealth
    line_dispatch: NextHealth
    consumers: NextHealth
    #: Whether a live Trigger schedules every internal action.
    triggers: NextHealth
    #: Rows parked by a current ``unsure`` attestation. No row is left out for
    #: the caller: one whose repair it cannot run keeps `repair_requires`.
    held: int = Field(default=0, ge=0)
    #: Present only while the earlier-refusal index lags the accepted head.
    prior_refusal_coverage: PriorRefusalCoverage | None = None
    #: Workspace roots cited by accepted state that this caller did not observe
    #: (absent from ``workspace_observation.observed_roots``). Omitted when empty.
    unobserved_roots: list[str] = Field(default_factory=list, exclude_if=lambda value: not value)
    #: Explicit workspace source ID scope evaluated from
    #: ``workspace_observation.observed_source_ids``. Omitted on unscoped reads.
    observed_source_ids: list[str] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    #: True when ``observed_source_ids`` was supplied and at least one live visible
    #: cited workspace source outside that scope was omitted instead of emitting
    #: ``citation_source_unobserved``. Omitted when False.
    unobserved_sources_omitted: bool = Field(default=False, exclude_if=lambda value: not value)


class NextResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tag: Literal["playbill-next-result-v2"] = "playbill-next-result-v2"
    ref: str | None = Field(default=None, exclude_if=lambda value: value is None)
    coordinate: AcceptedCoordinate
    evaluation_time: str
    observed_domains: list[
        Literal[
            "accepted_state",
            "workspace_floor",
            "workspace_sources",
            "workspace_projections",
        ]
    ]
    unobserved_domains: list[
        Literal[
            "accepted_state",
            "workspace_floor",
            "workspace_sources",
            "workspace_projections",
        ]
    ]
    # The environment the queue was read in: instance, floor, ledger mirror,
    # provider lane and Procedure catalog health, beside the work items.
    status: NextStatus
    items: list[NextItem]
    # Every row the whole answer carries -- the queue, or on a delta its
    # changed rows -- of which `items` is one page. `result_digest` names the
    # whole queue on every page; `next_cursor` continues this answer.
    leased_count: int = Field(default=0, ge=0, exclude_if=lambda value: not value)
    total_items: int = Field(ge=0)
    next_cursor: str | None = None
    result_digest: str
    # Set only on a delta. Items are the changed rows while result_digest names
    # the complete current queue, so callers may echo it as the next cursor.
    delta_since: str | None = None
    attestation_head_digest: str
    removed_item_ids: list[str] = Field(
        default_factory=list,
        exclude_if=lambda value: not value,
    )

    @field_validator("removed_item_ids")
    @classmethod
    def _removed_item_ids(cls, value: list[str]) -> list[str]:
        for item_id in value:
            Sha256Value.from_tagged(item_id)
        if value != sorted(set(value), key=lambda item: item.encode("ascii")):
            raise ValueError("removed next item IDs must be ASCII byte-sorted and unique")
        return value

    _attestation_head = field_validator("attestation_head_digest")(validate_sha256_tagged)

    @model_validator(mode="after")
    def _page_shape(self) -> NextResult:
        if self.removed_item_ids and not self.delta_since:
            raise ValueError("removed next item IDs are valid only on a delta")
        if len(self.items) > self.total_items:
            raise ValueError("a next page cannot carry more rows than its answer")
        if self.next_cursor is not None and len(self.items) == self.total_items:
            raise ValueError("a next answer carried whole has no further page")
        carried_ids = {item.item_id for item in self.items}
        if set(self.removed_item_ids) & carried_ids:
            raise ValueError("removed next item IDs must not appear in carried delta items")
        return self


__all__ = [
    "CoverageAccessProfile",
    "NextFinding",
    "NextHealth",
    "NextItem",
    "NextReason",
    "NextRefusalCode",
    "NextRepair",
    "NextRepairGate",
    "NextRepairOperand",
    "NextRepairOperation",
    "NextRepairRequirement",
    "NextResult",
    "WorkLease",
    "WorkLeaseResult",
    "NextSeverity",
    "NextStatus",
    "PriorRefusalCoverage",
]
