"""Bounded, factored proposal review pages shared by every transport."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from cruxible_client.contracts.blast_radius import BlastRadius
from cruxible_client.contracts.capture_reads import BodyRestricted
from cruxible_client.contracts.doc_sections import SectionPath
from cruxible_client.contracts.governance import (
    ActivationPolicy,
    ApprovalRequirement,
    PermissionTier,
)
from cruxible_client.contracts.operational_reads import GetCaptureErasure, MandateScope
from cruxible_client.contracts.projection import AcceptedCoordinate
from cruxible_client.contracts.proposal_models import OriginatingLine
from cruxible_client.contracts.provider_operations import OperationEffect
from cruxible_client.contracts.refusal_receipts import PriorRefusalCoverage
from cruxible_client.contracts.write import ChangeOutcome


class _SummaryModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ReviewSummaryValue(_SummaryModel):
    value: JsonValue
    truncated: bool = False


class ReviewSummaryCounts(_SummaryModel):
    created: int = Field(default=0, ge=0)
    revised: int = Field(default=0, ge=0)
    retired: int = Field(default=0, ge=0)


class ReviewSummaryRow(_SummaryModel):
    path: str
    before: dict[str, ReviewSummaryValue] | None
    after: dict[str, ReviewSummaryValue] | None
    findings: tuple[ReviewSummaryValue, ...] = ()
    finding_count: int = Field(default=0, ge=0)
    prior_refusals: tuple[ReviewSummaryValue, ...] = ()
    prior_refusals_more: bool = False


class ReviewSummaryGroup(_SummaryModel):
    group: str
    subject_kind: str
    artifact_kind: str
    disposition: Literal["create", "replace", "retire", "delete"]
    closure_role: Literal["authored", "generated_successor", "invalidation"]
    procedure_digest: str | None = None
    node: str | None = None
    template: int | None = None
    counts: ReviewSummaryCounts
    # Keys are before.<field> / after.<field>. Rows carry only varying fields.
    shared_fields: dict[str, ReviewSummaryValue]
    varying_columns: tuple[str, ...]
    rows: tuple[ReviewSummaryRow, ...]
    next_cursor: str | None = None


class ReviewGuidance(_SummaryModel):
    """A governed Document that ``guides`` a ClaimType or Procedure this proposal touches."""

    definition: str = Field(description="ClaimType:<predicate> or Procedure:<name>.")
    document: str
    title: str | None = None


#: Value changes one summary page shows by default.
REVIEW_CHANGES_PAGE = 50
#: Maximum value changes one summary page may request via ``changes_limit``.
REVIEW_CHANGES_PAGE_MAX = 200
#: Definitions one summary page shows, at most.
REVIEW_DEFINITIONS_PAGE = 20
#: Characters of cited text one citation shows before it is cut.
REVIEW_CITED_TEXT_MAX_CHARS = 600
#: Citations one change shows, at most.
REVIEW_CITATIONS_MAX = 3
#: (Subject kind, field, op) count rows a summary carries, at most.
REVIEW_CHANGE_COUNTS_MAX = 20


def _omit_none(value: object) -> bool:
    return value is None


def _omit_empty(value: object) -> bool:
    return value in (None, (), [], {})


class ReviewCitation(_SummaryModel):
    """One Capture a proposed Claim cites, where in it, and the text it cites.

    ``source`` is the Capture's logical source (a catalogued file's name, a
    feed); ``section`` and ``anchor`` locate a file citation. ``text`` is the
    cited bytes, cut at ``REVIEW_CITED_TEXT_MAX_CHARS`` (``text_truncated``).
    It is absent when this reader may not read Capture bodies
    (``text_withheld``), when the body was erased (``erased``) or is missing or
    damaged (``unavailable``), or when the Capture commits to no exact bytes.
    """

    capture: str = Field(description="CAP-<12 hex>; get and read_capture accept it.")
    origin: str = Field(description="independent, self_source (own words) or legacy.")
    source: str | None = Field(default=None, exclude_if=_omit_none)
    section: SectionPath | None = Field(default=None, exclude_if=_omit_none)
    anchor: str | None = Field(default=None, exclude_if=_omit_none)
    text: str | None = Field(default=None, exclude_if=_omit_none)
    #: Key into ``ProposalReviewSummary.cited_texts`` when sibling citations share identical text.
    text_ref: str | None = Field(default=None, exclude_if=_omit_none)
    text_truncated: bool = Field(default=False, exclude_if=lambda value: not value)
    text_withheld: bool = Field(default=False, exclude_if=lambda value: not value)
    #: The Capture's retained body was erased: who, when and why. Its bytes are gone,
    #: so nothing it said can be shown; destroyed evidence, not a missing excerpt.
    erased: GetCaptureErasure | None = Field(default=None, exclude_if=_omit_none)
    #: The body is missing or damaged here (not erased), as reads report it.
    unavailable: bool = Field(default=False, exclude_if=lambda value: not value)


class ReviewBasedOn(_SummaryModel):
    """A Claim a proposed value was judged from (a ``based_on`` pin), and what it is about.

    ``subject`` and ``field`` name the pinned Claim's Subject and field when its
    version is readable in the candidate's tree; ``claim`` alone otherwise.
    """

    claim: str = Field(description="CLM-<32 hex>; get accepts it.")
    subject: str | None = Field(default=None, exclude_if=_omit_none)
    field: str | None = Field(default=None, exclude_if=_omit_none)


class ReviewChange(_SummaryModel):
    """One proposed value change, in the write outcome's form, with what it cites.

    ``change`` is a ``ChangeOutcome`` exactly as ``write`` answers one: op,
    Subject, field, before and after, the Claim and its candidate verdict.
    ``role`` is the Claim's role; ``rationale`` the item's own reason, when a
    Procedure proposed it (the change set's ``rationale`` covers the rest).
    ``based_on`` lists the Claims the value was judged from, which a reviewer
    checks it against.
    """

    change: ChangeOutcome
    role: str | None = Field(default=None, exclude_if=_omit_none)
    rationale: str | None = Field(default=None, exclude_if=_omit_none)
    citations: tuple[ReviewCitation, ...] = Field(default=(), exclude_if=_omit_empty)
    #: Keys into ``ProposalReviewSummary.citations`` when sibling changes share citations.
    citation_refs: tuple[str, ...] = Field(default=(), exclude_if=_omit_empty)
    citations_more: int = Field(default=0, ge=0, exclude_if=lambda value: not value)
    based_on: tuple[ReviewBasedOn, ...] = Field(default=(), exclude_if=_omit_empty)


class ReviewChangeCount(_SummaryModel):
    """How many of a proposal's value changes have this Subject kind, field and op."""

    subject_kind: str
    field: str | None = Field(default=None, exclude_if=_omit_none)
    op: str
    count: int = Field(ge=1)


class ReviewProcedureEmission(_SummaryModel):
    """One target SubjectKind a Procedure's Claims terminal emits."""

    subject_kind: str
    create: str
    keys: tuple[str, ...] = ()
    fields: tuple[str, ...] = ()
    evidence_captures: tuple[str, ...] = Field(default=(), exclude_if=_omit_empty)
    evidence_grade: str | None = Field(default=None, exclude_if=_omit_none)


class ReviewProcedureDefinition(_SummaryModel):
    """A Procedure as it would stand: its authority, slots, and emitted Claims."""

    kind: Literal["procedure"] = "procedure"
    description: str | None = Field(default=None, exclude_if=_omit_none)
    authority: str
    slots: tuple[str, ...] = Field(default=(), exclude_if=_omit_empty)
    emissions: tuple[ReviewProcedureEmission, ...] = Field(default=(), exclude_if=_omit_empty)


class ReviewLineBinding(_SummaryModel):
    """One Line slot: the provider build (``name/<12 hex>``), operation, and secret bindings."""

    slot: str
    provider: str
    operation: str
    secrets: dict[str, str] = Field(default_factory=dict, exclude_if=_omit_empty)


class ReviewLineDefinition(_SummaryModel):
    kind: Literal["line"] = "line"
    procedure: str
    authority: str
    bindings: tuple[ReviewLineBinding, ...] = ()
    parameters: dict[str, ReviewSummaryValue] = Field(default_factory=dict)
    #: Capture output -> the origins its acquisition may reach.
    acquisition: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    budgets: dict[str, int] = Field(default_factory=dict)
    inbox: tuple[str, ...] = ()
    trigger_input: str | None = Field(default=None, exclude_if=_omit_none)


class ReviewMandateDefinition(_SummaryModel):
    kind: Literal["procedure-mandate"] = "procedure-mandate"
    line: str
    grants: Literal["propose", "settle"]
    valid_from: datetime
    expires_at: datetime
    namespace: tuple[str, ...] = ()
    scope: tuple[MandateScope, ...] = ()
    subjects: str | None = Field(default=None, exclude_if=_omit_none)
    condition: str | None = Field(default=None, exclude_if=_omit_none)
    subject_creation: tuple[str, ...] = Field(default=(), exclude_if=_omit_empty)
    suspended: bool = Field(default=False, exclude_if=lambda value: not value)
    #: A grant carried to its Line's successor: whether it kept settle (an
    #: observation-only grant across a pure, non-widening build move) and the
    #: Line's enablement, or why settle demoted to propose.
    carry: str | None = Field(default=None, exclude_if=_omit_none)


class ReviewRunbookDefinition(_SummaryModel):
    kind: Literal["runbook"] = "runbook"
    description: str | None = Field(default=None, exclude_if=_omit_none)
    #: In order: ``Line:<name>`` or ``action:<name>``.
    steps: tuple[str, ...]


class ReviewSourceDefinition(_SummaryModel):
    """A governed SourceRegistration as it would stand."""

    kind: Literal["source"] = "source"
    source_class: Literal["workspace", "remote", "snapshot"]
    observation: Literal["live", "static"]
    locator: str
    media_type: str | None = Field(default=None, exclude_if=_omit_none)
    document_id: str | None = Field(default=None, exclude_if=_omit_none)


class ReviewTriggerDefinition(_SummaryModel):
    kind: Literal["trigger"] = "trigger"
    schedule: str
    target: str


class ReviewClaimTypeDefinition(_SummaryModel):
    """A new field: what it holds and what may back it."""

    kind: Literal["claim-type"] = "claim-type"
    #: The value type in the Contract type grammar (``enum[a|b]``, ``subject<K>``).
    value: str
    cardinality: Literal["one", "many"]
    subject_kinds: tuple[str, ...]
    #: Permitted roles, the default role first when one is set.
    roles: tuple[str, ...]
    default_role: str | None = Field(default=None, exclude_if=_omit_none)
    evidence_requirement: str
    #: The CaptureContracts its evidence rules admit, by public name.
    evidence: tuple[str, ...] = Field(default=(), exclude_if=_omit_empty)
    description: ReviewSummaryValue | None = Field(default=None, exclude_if=_omit_none)


class ReviewLink(_SummaryModel):
    relation: str
    #: A kind-qualified identity: ``ClaimType:p``, ``Procedure:n``, ``Subject:kind/id``.
    target: str


class ReviewDocumentDefinition(_SummaryModel):
    """A Document as it would stand: its title and what it is linked to."""

    kind: Literal["document"] = "document"
    title: str
    document_kind: str
    links: tuple[ReviewLink, ...] = ()


class ReviewNoteDefinition(_SummaryModel):
    """A note as it would stand: the section, and the Subjects it is about."""

    kind: Literal["note"] = "note"
    #: The catalogued workspace source (files.yaml name).
    file: str
    section: SectionPath
    #: ``kind/id`` of each Subject.
    about: tuple[str, ...]


class ReviewProviderOperation(_SummaryModel):
    """One operation a provider build declares: what it serves and how it runs.

    ``in`` and ``out`` are Contract refs (``name@N``). ``declared_endpoints``
    and ``requires_extras`` are the manifest row of the operation's entrypoint.
    """

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        populate_by_name=True,
        serialize_by_alias=True,
        json_schema_mode_override="validation",
    )

    name: str
    effect: OperationEffect
    #: Capability names, sorted.
    serves: tuple[str, ...]
    in_: str = Field(alias="in")
    out: str
    may_truncate: bool = Field(default=False, exclude_if=lambda value: not value)
    #: ``module:object`` in the package that runs this operation.
    entrypoint: str
    declared_endpoints: tuple[str, ...] = Field(default=(), exclude_if=_omit_empty)
    requires_extras: tuple[str, ...] = Field(default=(), exclude_if=_omit_empty)
    secrets: tuple[str, ...] = Field(default=(), exclude_if=_omit_empty)


class ReviewedProviderCodeDiff(_SummaryModel):
    """Staged executable code summary and source/unified diff for one Provider member."""

    provider: str
    build: str | None = Field(default=None, exclude_if=_omit_none)
    action: Literal["created", "revised", "retired"]
    artifact_kind: Literal["cas_python", "cas_wheel", "package"]
    source_digest: str | None = Field(default=None, exclude_if=_omit_none)
    predecessor_source_digest: str | None = Field(default=None, exclude_if=_omit_none)
    wheel_digest: str | None = Field(default=None, exclude_if=_omit_none)
    predecessor_wheel_digest: str | None = Field(default=None, exclude_if=_omit_none)
    filename: str | None = Field(default=None, exclude_if=_omit_none)
    diff: str | None = Field(default=None, exclude_if=_omit_none)
    diff_truncated: bool = Field(default=False, exclude_if=lambda value: not value)


class ReviewProviderDefinition(_SummaryModel):
    """A Provider build as it would stand: the package it runs and what it serves.

    ``package``, ``version`` and ``materialization`` are absent for a signing
    identity with no package runtime.
    """

    kind: Literal["provider"] = "provider"
    provider: str
    #: The 64-hex build key; None for a single-path Provider.
    build: str | None = Field(default=None, exclude_if=_omit_none)
    control_domain: str
    #: The distribution (wheel) name and version.
    package: str | None = Field(default=None, exclude_if=_omit_none)
    version: str | None = Field(default=None, exclude_if=_omit_none)
    #: Where the executable code comes from: a package index, operator custody, or CAS.
    materialization: Literal["registry", "local", "cas_python", "cas_wheel"] | None = Field(
        default=None, exclude_if=_omit_none
    )
    #: CAS SHA-256 digest of the authored source (or staged wheel) pinned by a v8 build.
    source_digest: str | None = Field(default=None, exclude_if=_omit_none)
    #: Staged `.py` source (creation) or unified diff against predecessor (revision).
    code_diff: str | None = Field(default=None, exclude_if=_omit_none)
    #: CaptureContracts this provider may produce, by public name.
    capture_contracts: tuple[str, ...] = Field(default=(), exclude_if=_omit_empty)
    operations: tuple[ReviewProviderOperation, ...] = ()


ReviewDefinitionDetail = Annotated[
    ReviewLineDefinition
    | ReviewProcedureDefinition
    | ReviewMandateDefinition
    | ReviewRunbookDefinition
    | ReviewSourceDefinition
    | ReviewTriggerDefinition
    | ReviewClaimTypeDefinition
    | ReviewDocumentDefinition
    | ReviewNoteDefinition
    | ReviewProviderDefinition,
    Field(discriminator="kind"),
]


class ReviewFieldChange(_SummaryModel):
    """One top-level field a revision changes: its value before and after."""

    field: str
    before: ReviewSummaryValue | None = None
    after: ReviewSummaryValue | None = None


class ReviewDefinition(_SummaryModel):
    """One proposed definition: its kind, name and action, and its typed fields.

    ``detail`` is the definition as it would stand (Line, ProcedureMandate,
    Runbook, Trigger, Document, note, Provider; a ClaimType when created);
    other kinds, and retirements (but a Provider's), carry none. ``changed``
    lists a revision's changed fields.
    """

    kind: str
    name: str
    action: Literal["created", "revised", "retired"]
    detail: ReviewDefinitionDetail | None = Field(default=None, exclude_if=_omit_none)
    changed: tuple[ReviewFieldChange, ...] = Field(default=(), exclude_if=_omit_empty)


class ProposalReviewSummary(_SummaryModel):
    tag: Literal["playbill-proposal-review-summary-v1"] = "playbill-proposal-review-summary-v1"
    proposal_id: str
    candidate_digest: str
    settlement_base: AcceptedCoordinate
    originating_line: OriginatingLine | None = None
    rationale: ReviewSummaryValue | None = None
    #: The reviewer's view: the value changes (Claims, Subjects) of this page,
    #: in the write outcome's form with what each cites, and the definitions.
    changes: tuple[ReviewChange, ...] = ()
    #: Deduplicated citation pool referenced by ``changes[].citation_refs`` when
    #: sibling value changes on this page share identical ``ReviewCitation`` entries.
    citations: dict[str, ReviewCitation] = Field(default_factory=dict, exclude_if=_omit_empty)
    #: Deduplicated cited-text pool referenced by ``ReviewCitation.text_ref`` when
    #: distinct Captures on this page share identical excerpt bytes.
    cited_texts: dict[str, str] = Field(default_factory=dict, exclude_if=_omit_empty)
    change_count: int = Field(default=0, ge=0)
    #: Position of the next page of changes (``changes_from``), when there is one.
    changes_next: int | None = Field(default=None, exclude_if=_omit_none)
    #: Counts per Subject kind, field and op over every value change (bounded).
    change_counts: tuple[ReviewChangeCount, ...] = Field(default=(), exclude_if=_omit_empty)
    change_counts_truncated: bool = Field(default=False, exclude_if=lambda value: not value)
    definitions: tuple[ReviewDefinition, ...] = ()
    definition_count: int = Field(default=0, ge=0)
    definitions_next: int | None = Field(default=None, exclude_if=_omit_none)
    counts: ReviewSummaryCounts
    # Proposal-wide counts, capped independently of the group page.
    subject_kinds: dict[str, ReviewSummaryCounts]
    subject_kind_count: int = Field(ge=0)
    subject_kinds_truncated: bool = False
    required_tier: PermissionTier
    #: True when activating this proposal requires ADMIN (e.g. executable Provider code changes).
    requires_admin: bool = Field(default=False, exclude_if=lambda value: not value)
    #: Source listings / unified diffs for staged executable Provider code in this proposal.
    code_diffs: tuple[ReviewedProviderCodeDiff, ...] = Field(default=(), exclude_if=_omit_empty)
    activation_policy: ActivationPolicy
    approval_requirements: tuple[ApprovalRequirement, ...]
    item_reasons: tuple[ReviewSummaryValue, ...] = ()
    item_reason_count: int = Field(default=0, ge=0)
    prior_refusal_member_count: int = Field(default=0, ge=0)
    rejection_reason_counts: dict[str, int] = Field(
        default_factory=dict, exclude_if=lambda value: not value
    )
    rejection_reason_counts_truncated: bool = Field(
        default=False, exclude_if=lambda value: not value
    )
    prior_refusal_coverage: PriorRefusalCoverage | None = None
    projection_advisory: Literal["Workspace projection coverage requires --detail."] = (
        "Workspace projection coverage requires --detail."
    )
    findings: tuple[ReviewSummaryValue, ...]
    finding_count: int = Field(ge=0)
    findings_next_cursor: str | None = None
    # Review guidance for the ClaimTypes and Procedure this proposal touches,
    # read from the backlink index at the current head (bounded).
    guidance: tuple[ReviewGuidance, ...] = Field(default=(), exclude_if=lambda value: not value)
    # Bounded transitive downstream Claims pinned to any Claim this proposal
    # revises, retires, or contends with, read live at the current head.
    blast_radius: BlastRadius | None = Field(default=None, exclude_if=_omit_none)
    groups: tuple[ReviewSummaryGroup, ...]
    group_count: int = Field(ge=0)
    next_cursor: str | None = None
    #: C14: a candidate Claim cites a Capture withheld from this reader, so the
    #: proposed values, findings and item reasons are left out (accepted
    #: ``before`` values and the candidate digest stay).
    withheld: BodyRestricted | None = Field(default=None, exclude_if=lambda value: value is None)

    @property
    def code_diff(self) -> str | None:
        """Combined staged source / unified diff across executable Provider code changes."""

        parts = [item.diff for item in self.code_diffs if item.diff]
        return "\n".join(parts) if parts else None

    def resolve_citations(self, change: ReviewChange) -> tuple[ReviewCitation, ...]:
        """Return ``change``'s citations with hoisted refs and texts resolved."""

        raw = (
            tuple(self.citations[ref] for ref in change.citation_refs if ref in self.citations)
            + change.citations
            if change.citation_refs
            else change.citations
        )
        if not self.cited_texts:
            return raw
        return tuple(
            cit.model_copy(update={"text": self.cited_texts[cit.text_ref], "text_ref": None})
            if cit.text_ref is not None and cit.text_ref in self.cited_texts
            else cit
            for cit in raw
        )

    def __str__(self) -> str:
        """The review as ``cruxible proposal review`` prints it; ``repr()`` is its first line."""

        from cruxible_client.contracts.text_display import render_review_summary

        return render_review_summary(self)

    def __repr__(self) -> str:
        """The first line of what the CLI prints (S1); ``model_dump()`` is the model."""

        from cruxible_client.contracts.text_display import one_line_repr

        return one_line_repr(self)
