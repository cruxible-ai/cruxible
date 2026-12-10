"""The ``get`` read: one governed thing by reference, values first.

A request names one reference in any form an agent sees (``CLM-…``, ``kind/id``,
a predicate, ``Document:<name>``, a proposal id, an artifact path, ...) and one
``detail`` level. The result leads with the values an agent asks for; digests
and the full accepted envelope sit behind ``detail="proof"``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime
from typing import Annotated, Any, Literal, TypeAlias

from pydantic import (
    BaseModel,
    ConfigDict,
    Discriminator,
    Field,
    Tag,
    field_validator,
    model_validator,
)

from cruxible_client.contracts import AcceptedCoordinate
from cruxible_client.contracts.blast_radius import BlastRadius
from cruxible_client.contracts.capture_reads import BodyRestricted
from cruxible_client.contracts.claim_type_structure import ClaimRole
from cruxible_client.contracts.claim_types import (
    ClaimTypeContention,
    ClaimTypeMemberDescription,
    EvidenceRequirement,
    RevisionEvidence,
)
from cruxible_client.contracts.claims import ClaimRetirementReason
from cruxible_client.contracts.doc_sections import SectionPath
from cruxible_client.contracts.operational_reads import (
    GetCaptureCard,
    GetCaptureErasure,
    GetLineCard,
    GetMandateCard,
    GetProcedureRunCard,
    GetResolutionContractCard,
    GetRunbookCard,
    LiveView,
    RunRow,
)
from cruxible_client.contracts.orient import OrientOperation
from cruxible_client.contracts.policies import CaptureContractFamily
from cruxible_client.contracts.procedures.authored import ProcedureSpec
from cruxible_client.contracts.procedures.dispositions import ProcedureMeasurementReview
from cruxible_client.contracts.proposal_models import OriginatingLine
from cruxible_client.contracts.query.authored import QuerySpecInput
from cruxible_client.contracts.query.definitions import QueryDefinition
from cruxible_client.contracts.read_values import ClaimLine as ClaimLine
from cruxible_client.contracts.read_values import ShownValue
from cruxible_client.contracts.repairs import ServedRepair

GetDetail = Literal[
    "summary",
    "evidence",
    "why",
    "history",
    "incoming",
    "dependents",
    "pairs",
    "runs",
    "backlinks",
    "notes",
    "proof",
    "body",
]
GetRefKind = Literal[
    "file",
    "claim",
    "subject",
    "claim_type",
    "document",
    "procedure",
    "query",
    "capture_contract",
    "trigger",
    "subject_kind",
    "proposal",
    "line",
    "capture",
    "resolution_contract",
    "mandate",
    "procedure_run",
    "principal",
    "approval_policy",
    "procedure_runtime_policy",
    "provider",
    "contract",
    "capability",
    "runbook",
    "source",
    "note",
]
# Verdict problems a row or card carries; derived from the verdict machinery,
# never re-adjudicated here.
ReadFlag = Literal["stale", "contested", "contradicted", "uncovered", "unsure_hold"]
# Which surface ``next`` suggestions are rendered for.
ReadSurface = Literal["mcp", "cli", "sdk"]
# Has a cited workspace section moved since it was cited? ``unchanged`` and a
# workspace ``changed_since_cited`` come only from an adapter beside the files.
SectionDrift = Literal["changed_since_cited", "unchanged", "unknown"]

#: A Document body larger than this is never returned whole; pass a byte range.
GET_BODY_DEFAULT_MAX_BYTES = 64 * 1024
#: The widest byte range one ``get(detail="body")`` returns.
GET_BODY_RANGE_MAX_BYTES = 256 * 1024
#: Maximum Captures and per-Capture fields/claims returned by ``get <subject> --detail evidence``.
GET_SUBJECT_EVIDENCE_MAX_CAPTURES = 64
GET_SUBJECT_EVIDENCE_MAX_FIELDS_PER_CAPTURE = 64
#: Rows per paged ``get`` detail (``history``: revisions or a Subject's field
#: events; ``incoming``: the Claims pointing at a Subject; ``pairs``: the pairs
#: a Subject is an end of; ``runs``: a Line's runs), by default and at most.
GET_HISTORY_DEFAULT_LIMIT = 20
GET_HISTORY_MAX_LIMIT = 200
#: The ``get`` details that page with ``limit`` and ``cursor``.
GET_PAGED_DETAILS: tuple[str, ...] = (
    "history",
    "incoming",
    "pairs",
    "runs",
    "backlinks",
    "notes",
)
#: The pairs a Subject card lists per pair kind and key part; ``detail="pairs"``
#: pages them all.
GET_CARD_PAIRS = 5
#: The guidance Documents a ClaimType or Procedure card lists, the links a
#: Document card lists, and the notes a Subject card points to; a cut list says
#: how many there are and names the read that shows them all.
GET_CARD_LINKS = 5

# A git oid or a prefix of one; the read resolves it (at least 12 hex, unique).
_GIT_OID = r"^[0-9a-f]{1,64}$"

# Which details apply to which kind of reference.
GET_DETAILS_BY_KIND: dict[str, tuple[str, ...]] = {
    "file": ("history", "body"),
    "claim": ("summary", "evidence", "why", "history", "dependents", "proof"),
    "subject": (
        "summary",
        "evidence",
        "why",
        "history",
        "incoming",
        "dependents",
        "pairs",
        "backlinks",
        "notes",
        "proof",
    ),
    "claim_type": ("summary", "history", "backlinks", "proof"),
    "document": ("summary", "why", "history", "proof", "body"),
    "procedure": ("summary", "history", "backlinks", "proof"),
    "query": ("summary", "history", "proof"),
    "capture_contract": ("summary", "history", "proof"),
    "trigger": ("summary", "history", "proof"),
    "subject_kind": ("summary", "history", "proof"),
    "proposal": ("summary", "proof"),
    "line": ("summary", "history", "runs", "proof"),
    "capture": ("summary", "proof"),
    "resolution_contract": ("summary", "history", "proof"),
    "mandate": ("summary", "history", "proof"),
    "procedure_run": ("summary", "evidence", "proof"),
    "principal": ("summary", "proof"),
    "approval_policy": ("summary", "history", "proof"),
    "procedure_runtime_policy": ("summary", "history", "proof"),
    "provider": ("summary", "history", "proof"),
    "contract": ("summary", "history", "proof"),
    "capability": ("summary", "history", "proof"),
    "runbook": ("summary", "history", "proof"),
    "source": ("summary", "history", "proof"),
    "note": ("summary", "history", "proof"),
}


class _StrictGetModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def _omit_none(value: object) -> bool:
    return value is None


class ByteRange(_StrictGetModel):
    """A half-open byte range ``[start, end)`` of a Document body."""

    start: int = Field(ge=0, description="First byte, zero-based.")
    end: int = Field(gt=0, description="One past the last byte.")

    @model_validator(mode="after")
    def _ordered(self) -> ByteRange:
        if self.end <= self.start:
            raise ValueError("range end must be greater than start (for example 0:4096)")
        if self.end - self.start > GET_BODY_RANGE_MAX_BYTES:
            raise ValueError(
                f"range spans more than {GET_BODY_RANGE_MAX_BYTES} bytes; "
                f"read it in slices (for example 0:{GET_BODY_RANGE_MAX_BYTES})"
            )
        return self

    @classmethod
    def parse(cls, value: str) -> ByteRange:
        """Read the CLI spelling ``start:end``."""

        start, separator, end = value.partition(":")
        if not separator or not start.isdigit() or not end.isdigit():
            raise ValueError("range must be start:end in bytes (for example 0:4096)")
        return cls(start=int(start), end=int(end))


class GetRequest(_StrictGetModel):
    tag: Literal["playbill-get-request-v1"] = "playbill-get-request-v1"
    ref: str = Field(min_length=1, max_length=512)
    detail: GetDetail = "summary"
    range: ByteRange | None = None
    at: AcceptedCoordinate | str | None = None
    evaluation_time: datetime | None = None
    surface: ReadSurface = "mcp"
    # ``detail="history"``, ``"incoming"``, ``"pairs"``, ``"runs"`` and ``"backlinks"`` page:
    # rows per page (default 20) and the opaque ``next_cursor`` of the page before.
    limit: int | None = Field(default=None, ge=1, le=GET_HISTORY_MAX_LIMIT)
    cursor: str | None = Field(default=None, min_length=1)
    # ``detail="history"`` on a Subject: only this field's events.
    field: str | None = Field(default=None, min_length=1, max_length=512)
    # Also answer the full four-digest accepted coordinate, which only
    # ``detail="proof"`` carries otherwise (the SDK pins reads with it).
    full_coordinate: bool = False
    # Keep full 32-hex Claim IDs in the answer instead of 12-hex short handles.
    full_ids: bool = Field(default=False, exclude_if=lambda value: not value)

    @field_validator("detail", mode="before")
    @classmethod
    def _normalize_detail(cls, value: object) -> object:
        if value in {"proof-full", "proof_full", "full"}:
            return "proof"
        return value

    @field_validator("at")
    @classmethod
    def _at(cls, value: AcceptedCoordinate | str | None) -> AcceptedCoordinate | str | None:
        if isinstance(value, str) and not re.fullmatch(_GIT_OID, value):
            raise ValueError(
                "at must be an accepted coordinate, a lowercase hex git oid (a unique "
                "prefix of at least 12 characters), or a generation number (for example 42; "
                "an all-digit value of 11 or fewer characters is always a generation)"
            )
        return value

    @field_validator("evaluation_time")
    @classmethod
    def _aware(cls, value: datetime | None) -> datetime | None:
        if value is not None and value.utcoffset() is None:
            raise ValueError("evaluation_time must be timezone-aware (for example ...Z)")
        return value

    @model_validator(mode="after")
    def _range_only_for_body(self) -> GetRequest:
        if self.range is not None and self.detail != "body":
            raise ValueError('range applies only to detail="body"')
        if (
            self.limit is not None or self.cursor is not None
        ) and self.detail not in GET_PAGED_DETAILS:
            raise ValueError(
                'limit and cursor page detail="history", "incoming", "pairs", "runs", "notes" or '
                '"backlinks" only'
            )
        if self.field is not None and self.detail != "history":
            raise ValueError('field narrows detail="history" on a Subject only')
        return self


class GetCoordinate(_StrictGetModel):
    """Which accepted generation answered: the git oid's 12-hex prefix and its sequence."""

    git_oid: str = Field(pattern=r"^[0-9a-f]{12}$")
    generation: int = Field(ge=0)


class GetContender(_StrictGetModel):
    claim: str
    value: ShownValue
    verdict: str


class GetClaimCard(_StrictGetModel):
    value_source: Literal["field", "literal", "param"] | None = Field(
        default=None, exclude_if=_omit_none
    )
    claim: str
    subject: str
    predicate: str
    predicate_full: str
    qualifier: str | None = Field(default=None, exclude_if=_omit_none)
    # The value as a summary shows it: a long string is a TruncatedText preview.
    value: ShownValue
    # The Claim's effective period, when its statement declares one.
    effective_from: datetime | None = Field(default=None, exclude_if=_omit_none)
    effective_until: datetime | None = Field(default=None, exclude_if=_omit_none)
    verdict: str
    status: str
    revision: int
    #: When the change set holding this revision was proposed (not accepted).
    proposed_at: str | None = Field(default=None, exclude_if=_omit_none)
    contenders: tuple[GetContender, ...] = ()
    flags: tuple[ReadFlag, ...] = ()
    next: tuple[str, ...] = ()


class GetNone(_StrictGetModel):
    """One none in a field: a live inverse Claim saying the field holds nothing.

    ``of`` is the unit it covers: absent for a one-valued field's whole slot,
    else the value (a Subject as kind/id) or key value the field does not hold.
    """

    claim: str
    of: ShownValue = Field(default=None, exclude_if=_omit_none)
    verdict: str
    flags: tuple[ReadFlag, ...] = Field(default=(), exclude_if=lambda value: not value)


class GetSubjectClaim(_StrictGetModel):
    predicate: str
    qualifier: str | None = Field(default=None, exclude_if=_omit_none)
    # The Claim behind the value; a list, aligned with ``value``, when the row
    # shows several (a many-valued predicate or a contested slot). A field that
    # holds only nones shows no value: ``claim`` and ``value`` are empty lists.
    claim: str | tuple[str, ...]
    value: ShownValue
    flags: tuple[ReadFlag, ...] = ()
    # The field's live nones (inverses): never values. A field
    # with no value and no current none is unknown.
    nones: tuple[GetNone, ...] = Field(default=(), exclude_if=lambda value: not value)


class GetIncomingClaim(_StrictGetModel):
    """One live Claim whose Subject-valued object is the Subject read.

    ``subject`` is the asserting Subject (``kind/id``): a relation is stored
    once, on it, so this is the edge read from its object's side.
    """

    claim: str
    subject: str
    predicate: str
    qualifier: str | None = Field(default=None, exclude_if=_omit_none)


class GetIncoming(_StrictGetModel):
    """One page of the live Claims pointing at a Subject, in Claim id order.

    Read through the object index one page at a time: a page costs its rows,
    never the Subject's whole incoming set. ``get`` each Claim (or batch them)
    for its verdict and value.
    """

    kind: Literal["incoming"] = "incoming"
    claims: tuple[GetIncomingClaim, ...]


class GetPairEnd(_StrictGetModel):
    """One end of a pair Subject: the key part that names it and the Subject it names."""

    #: The key part, by its short field name.
    part: str
    #: The end, ``kind/id``.
    subject: str
    #: The key Claim naming the end; absent once the pair (and so the Claim) is retired.
    claim: str | None = Field(default=None, exclude_if=_omit_none)
    flags: tuple[ReadFlag, ...] = Field(default=(), exclude_if=lambda value: not value)


class GetEndPairs(_StrictGetModel):
    """The pairs a Subject is an end of through one key part of one pair kind, in id order.

    A pair is listed when it holds a visible fact: a live, positive, supported
    and current Claim (a query's default visibility at the read's instant). A
    pair whose facts are all hidden (not yet effective, expired, stale,
    contradicted) is counted in ``hidden``; one whose facts are all retired is
    a historical shell, reached through ``incoming``.
    """

    #: The pair kind.
    kind: str
    #: The key part that names this Subject, by its short field name.
    part: str
    #: The pairs, ``kind/id``.
    pairs: tuple[str, ...]
    #: Pairs read here whose facts are all hidden, so not listed.
    hidden: int = Field(default=0, ge=0, exclude_if=lambda value: value == 0)
    #: On a card: more pairs may follow; ``detail="pairs"`` pages them all.
    more: bool = Field(default=False, exclude_if=lambda value: value is False)


class GetPairs(_StrictGetModel):
    """One page of the pairs a Subject is an end of, by pair kind and key part.

    Read through the pair index one page at a time: a page examines at most
    twice its ``limit`` plus eight candidate pairs, never the Subject's whole
    set of pairs nor any other Subject's. Hidden candidates are counted per
    group, never listed; a page may hold fewer rows than ``limit`` while
    ``truncated`` says more candidates follow.
    """

    kind: Literal["pairs"] = "pairs"
    groups: tuple[GetEndPairs, ...]


class GetLineRuns(_StrictGetModel):
    """One page of a Line's Procedure runs, newest admission first.

    Read through the run journal's per-Line partition index one page at a
    time, keyed by each admission's immutable position: a run admitted or
    finished between pages is never repeated or skipped, and a page costs its
    rows, never the Line's whole run history. Runs are operational state, read
    live at the current head. ``get ProcedureRun:<run>`` reads one.
    """

    kind: Literal["line_runs"] = "line_runs"
    line: str
    runs: tuple[RunRow, ...]


class GetPendingProposal(_StrictGetModel):
    """An open proposal that would write fields of the Subject: not accepted state yet."""

    proposal: str = Field(description="The proposal's ID; get and proposal review read it.")
    fields: tuple[str, ...] = Field(description="The Subject's fields it writes.")
    by: str = Field(description="The principal who proposed it.")


class GetNoteLink(_StrictGetModel):
    """A note about a Subject, as a pointer to its section: never the section's prose.

    ``cruxible section FILE#Heading/Path`` (FILE the path the catalog maps
    ``file`` to) reads the section itself.
    """

    note: str = Field(description="NOTE-<32 hex>; get reads its card.")
    #: The catalogued workspace source (files.yaml name); absent when withheld (C14).
    file: str | None = Field(default=None, exclude_if=_omit_none)
    section: SectionPath | None = Field(default=None, exclude_if=_omit_none)
    cited_digest: str | None = Field(
        default=None, exclude_if=_omit_none, description="The section's bytes when linked."
    )
    drift: SectionDrift | None = Field(
        default=None,
        exclude_if=_omit_none,
        description="Has the section moved since it was linked?",
    )


class GetNotes(_StrictGetModel):
    """``detail="notes"``: one page of the notes about a Subject, as section pointers."""

    target: str = Field(description="The Subject (kind/id).")
    notes: tuple[GetNoteLink, ...]
    #: C14: notes whose section Capture is withheld from this reader keep their
    #: handle, without the section (file, heading path, cited digest).
    withheld: BodyRestricted | None = Field(default=None, exclude_if=_omit_none)
    #: The read of each section shown, spelled for the caller's surface.
    next: tuple[str, ...] = ()


class GetCitedSection(_StrictGetModel):
    """One workspace section a Subject's live Claims cite: a pointer, never its prose."""

    file: str = Field(description="The cited file's catalog name.")
    section: tuple[str, ...] = Field(description="The cited heading path.")


class GetSubjectCard(_StrictGetModel):
    subject: str
    kind: str
    lifecycle: str
    #: A pair Subject's ends, in key order; its Subject-valued key Claims are
    #: listed here, not under ``claims``.
    ends: tuple[GetPairEnd, ...] = Field(default=(), exclude_if=lambda value: not value)
    claims: tuple[GetSubjectClaim, ...]
    incoming_count: int
    #: The pairs this Subject is an end of, at most ``GET_CARD_PAIRS`` per group.
    pairs: tuple[GetEndPairs, ...] = Field(default=(), exclude_if=lambda value: not value)
    #: Open proposals that would write its fields (a card read at the head only):
    #: the values above stay the accepted ones until one is accepted.
    pending: tuple[GetPendingProposal, ...] = Field(default=(), exclude_if=lambda value: not value)
    #: The live notes about it, as section pointers, at most ``GET_CARD_LINKS``;
    #: ``detail="notes"`` pages them all and names each section's read.
    notes: tuple[GetNoteLink, ...] = Field(default=(), exclude_if=lambda value: not value)
    #: How many notes are about it, only when the card lists fewer.
    notes_total: int | None = Field(default=None, ge=0, exclude_if=_omit_none)
    #: The distinct workspace sections its live Claims cite, at most
    #: ``GET_CARD_LINKS``; ``detail="backlinks"`` pages every citation.
    cited: tuple[GetCitedSection, ...] = Field(default=(), exclude_if=lambda value: not value)
    #: How many distinct sections they cite, only when the card lists fewer.
    cited_total: int | None = Field(default=None, ge=0, exclude_if=_omit_none)
    #: Local floor card path when exported (``current/<kind>/<id>.yaml``).
    floor_path: str | None = Field(default=None, exclude_if=_omit_none)
    next: tuple[str, ...] = ()


class GetEvidenceRule(_StrictGetModel):
    """One evidence rule: which roles it admits evidence for, under which contracts."""

    rule_id: str
    roles: tuple[ClaimRole, ...]
    contracts: tuple[str, ...]
    #: Whole families of catalogued CaptureContracts this rule also admits
    #: (by the contract's own declared shape, never its name).
    families: tuple[CaptureContractFamily, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )
    admission: Literal["origin_only", "direct", "derivational"]


class GetGuidance(_StrictGetModel):
    """A governed Document linked ``guides`` a ClaimType or Procedure (D-R17)."""

    document: str = Field(description="The guiding Document, as Document:<name>.")
    title: str | None = Field(default=None, exclude_if=_omit_none)


class GetDocumentLink(_StrictGetModel):
    """One of a Document's own links: its relation and the identity it names."""

    relation: str
    target: str


class GetClaimTypeCard(_StrictGetModel):
    predicate: str
    subject_kinds: tuple[str, ...]
    object: str
    cardinality: str
    members: tuple[Any, ...] | None = Field(default=None, exclude_if=_omit_none)
    description: str | None = Field(default=None, exclude_if=_omit_none)
    # Each described enum member, as its literal value beside what it means.
    member_descriptions: tuple[ClaimTypeMemberDescription, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )
    roles: tuple[ClaimRole, ...]
    # The role a write takes when it names none.
    default_role: ClaimRole | None = Field(default=None, exclude_if=_omit_none)
    # What backs a Claim and what a statement-changing
    # revision keeps.
    evidence_requirement: EvidenceRequirement
    revision_evidence: RevisionEvidence
    # Accepted evidence, as CaptureContract names; never a digest where the
    # contract's identity resolves. ``unresolved:<digest prefix>`` otherwise.
    evidence: tuple[str, ...]
    evidence_rules: tuple[GetEvidenceRule, ...] = ()
    # How rival Claims of one slot settle: the resolution selector, what a
    # conflict resolves to, and the admission policy's requirement counts.
    contention: ClaimTypeContention
    # The format version (10 for ``cruxible-claim-type-v11``), the accepted
    # revision and the ledger path (which a kit's drifted paths name).
    format: int = Field(ge=1)
    revision: int = Field(ge=1)
    path: str
    # Live Claims of the predicate, and the Subjects holding at least one, over
    # every kind: read from counters Claim writes maintain, never a recount.
    live_claims: int
    subjects_with_value: int = Field(ge=0)
    # The installed kit that owns the ClaimType (its receipt records it); absent
    # when no kit owns it.
    kit: str | None = Field(default=None, exclude_if=_omit_none)
    # The governed Documents linked ``guides`` it, at most ``GET_CARD_LINKS``.
    guidance: tuple[GetGuidance, ...] = Field(default=(), exclude_if=lambda value: not value)
    # How many Documents guide it, only when the card lists fewer.
    guidance_total: int | None = Field(default=None, ge=0, exclude_if=_omit_none)
    #: Local floor path when exported (kind card or claim-types INDEX).
    floor_path: str | None = Field(default=None, exclude_if=_omit_none)
    next: tuple[str, ...] = ()


class GetDocumentCard(_StrictGetModel):
    document: str
    title: str
    document_kind: str
    media_type: str
    size: int | None
    revision: int
    # The Document's links in their stored order, at most ``GET_CARD_LINKS``.
    links: tuple[GetDocumentLink, ...] = Field(default=(), exclude_if=lambda value: not value)
    # How many links it has, only when the card lists fewer.
    links_total: int | None = Field(default=None, ge=0, exclude_if=_omit_none)
    next: tuple[str, ...] = ()


class GetProcedureTrackRecord(_StrictGetModel):
    """One accepted promotion of a Procedure's run exhaust, and what it computed.

    A promotion pins a contiguous range of run records and a reducer; its
    acceptance makes the reducer's output over exactly those records part of
    accepted state. Records nobody promoted are never counted here.
    """

    promotion: str = Field(description="The ExhaustPromotion's name.")
    first_sequence: int = Field(description="The first run record the promotion covers.")
    last_sequence: int = Field(description="The last run record the promotion covers.")
    output: Any = Field(description="The reducer's output over those records, as accepted.")
    output_digest: str
    promotion_digest: str


class GetProcedureNode(_StrictGetModel):
    """One node the direct run lane does not execute, and where it can run."""

    node_id: str
    kind: str
    runs_on: Literal["line", "nowhere"]


class GetProcedureCard(_StrictGetModel):
    authored: ProcedureSpec | None = Field(default=None, exclude_if=lambda value: value is None)
    measurement_reviews: tuple[ProcedureMeasurementReview, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )
    procedure: str
    description: str | None = Field(default=None, exclude_if=_omit_none)
    #: A retired Procedure stays readable; nothing runs or measures it.
    lifecycle: Literal["live", "retired"] = "live"
    inputs: dict[str, Any]
    #: ``direct``: ``procedure run``; ``line``: only as a Line (its terminals act
    #: outward under the Line's authority); ``unsupported``: no run path admits it.
    runnable: Literal["direct", "line", "unsupported"]
    #: The nodes behind a ``line`` or ``unsupported`` answer.
    unsupported_nodes: tuple[GetProcedureNode, ...] = ()
    #: Accepted promotions of this Procedure's runs, by promotion name.
    track_record: tuple[GetProcedureTrackRecord, ...] = ()
    #: The governed Documents linked ``guides`` it, at most ``GET_CARD_LINKS``.
    guidance: tuple[GetGuidance, ...] = Field(default=(), exclude_if=lambda value: not value)
    #: How many Documents guide it, only when the card lists fewer.
    guidance_total: int | None = Field(default=None, ge=0, exclude_if=_omit_none)
    #: Summary graph counts (the full authored spec lives in ``detail="proof"``
    #: and the flat floor card at ``floor_path``).
    node_count: int | None = Field(default=None, ge=0, exclude_if=_omit_none)
    outputs_count: int | None = Field(default=None, ge=0, exclude_if=_omit_none)
    output_kinds: tuple[str, ...] = Field(default=(), exclude_if=lambda value: not value)
    #: Local floor card path when exported (``ontology/procedures/<name>.yaml``).
    floor_path: str | None = Field(default=None, exclude_if=_omit_none)
    next: tuple[str, ...] = ()


class GetQueryParameter(_StrictGetModel):
    name: str
    type: str
    required: bool


class GetQueryCard(_StrictGetModel):
    query: str
    definition: QuerySpecInput | QueryDefinition | None = Field(default=None, exclude_if=_omit_none)
    description: str | None = Field(default=None, exclude_if=_omit_none)
    params: tuple[GetQueryParameter, ...] = ()
    floor_path: str | None = Field(default=None, exclude_if=_omit_none)
    next: tuple[str, ...] = ()


class GetCaptureContractCard(_StrictGetModel):
    contract: str
    version: int
    lifecycle: str
    captures: dict[str, Any]
    admitted_by: tuple[str, ...]
    floor_path: str | None = Field(default=None, exclude_if=_omit_none)
    next: tuple[str, ...] = ()


class GetTriggerCard(_StrictGetModel):
    """One Trigger: when it fires and what it sets off."""

    trigger: str
    lifecycle: str
    schedule: dict[str, Any]
    #: The schedule, compact: ``cron 0 14 * * *``, ``every 3600s``, ``when ... lands``.
    sched: str | None = Field(default=None, exclude_if=_omit_none)
    #: A live timer's (cadence or cron) next instant after the read's evaluation
    #: time, counted from this version's acceptance; absent for other schedules.
    next_fire: datetime | None = Field(default=None, exclude_if=_omit_none)
    #: ``Line:<name>``, ``Runbook:<name>`` or the internal action it fires.
    target: str
    next: tuple[str, ...] = ()


class GetKindEnd(_StrictGetModel):
    """One Subject-valued key part of a pair kind: its key ClaimType and the end's kind."""

    key: str
    kind: str


class GetSubjectKindCard(_StrictGetModel):
    """One SubjectKind: how core names and identifies Subjects of the kind."""

    #: ``SubjectKind:<kind>``
    subject_kind: str
    description: str | None = Field(default=None, exclude_if=_omit_none)
    lifecycle: str
    #: ``keys`` (named by its key ClaimTypes) or ``minted`` (core mints ids).
    rule: Literal["keys", "minted"]
    #: The key ClaimTypes in key order; empty for a minted kind.
    keys: tuple[str, ...] = ()
    #: Each key part's identity normalizer as ``name@version`` (purl-type adds its
    #: identity), keyed by predicate; a key not listed takes ``none@1``.
    normalizers: dict[str, str] = Field(default_factory=dict, exclude_if=lambda value: not value)
    uniqueness: Literal["unique", "hint"] | None = Field(default=None, exclude_if=_omit_none)
    #: A pair kind: keyed by its ends (Subject-valued key parts).
    pair: bool = Field(default=False, exclude_if=lambda value: value is False)
    #: A pair kind's ends, in key order.
    ends: tuple[GetKindEnd, ...] = Field(default=(), exclude_if=lambda value: not value)
    #: How many Subjects of the kind are live at this coordinate.
    live_subjects: int
    #: The installed kit that owns the SubjectKind; absent when no kit owns it.
    kit: str | None = Field(default=None, exclude_if=_omit_none)
    #: Local floor card path when exported (``ontology/kinds/<kind>.yaml``).
    floor_path: str | None = Field(default=None, exclude_if=_omit_none)
    next: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _pair_has_ends(self) -> GetSubjectKindCard:
        if self.pair != bool(self.ends):
            raise ValueError("a pair kind lists its ends, and only a pair kind does")
        return self


class GetContractField(_StrictGetModel):
    """One Contract field: its type as authors spell it, and what it means."""

    name: str
    #: The field type in the Contract grammar, e.g. ``decimal{0..1}`` or ``name@N``.
    type: str
    optional: bool = Field(default=False, exclude_if=lambda value: value is False)
    description: str | None = Field(default=None, exclude_if=_omit_none)


class GetContractCard(_StrictGetModel):
    """One Contract version: an immutable data shape, field by field."""

    #: ``Contract:<name>@<version>``
    contract: str
    version: int
    description: str | None = Field(default=None, exclude_if=_omit_none)
    fields: tuple[GetContractField, ...]
    #: The version this one succeeds (``<name>@<N-1>``); absent for version 1.
    predecessor: str | None = Field(default=None, exclude_if=_omit_none)
    #: The Contract versions this one pins (``<name>@<N>``), in field order.
    pins: tuple[str, ...] = ()
    next: tuple[str, ...] = ()


class GetCapabilityCard(_StrictGetModel):
    """One capability version: an immutable kind of call a Procedure slot names."""

    model_config = ConfigDict(
        extra="forbid", frozen=True, populate_by_name=True, serialize_by_alias=True
    )

    #: ``Capability:<name>@<version>``
    capability: str
    version: int
    description: str
    effect: str
    #: The request Contract (``<name>@<N>``) a slot sends.
    in_: str = Field(alias="in")
    #: The result Contract (``<name>@<N>``) a slot receives back.
    out: str
    #: The version this one succeeds (``<name>@<N-1>``); absent for version 1.
    predecessor: str | None = Field(default=None, exclude_if=_omit_none)
    next: tuple[str, ...] = ()


class GetNoteCard(_StrictGetModel):
    """One note: a workspace section linked ``about`` Subjects (never a Claim)."""

    #: ``Note:NOTE-<32 hex>``
    note: str
    #: The catalogued workspace source (files.yaml name); absent when withheld.
    file: str | None = Field(default=None, exclude_if=_omit_none)
    #: The heading path; empty when withheld.
    section: tuple[str, ...] = ()
    #: ``kind/id`` of each Subject the section is about.
    about: tuple[str, ...]
    #: The section's bytes when linked: a Capture handle get and read_capture accept.
    capture: str
    lifecycle: str
    #: C14: the section's Capture is withheld from this reader, so its file and
    #: heading path are left out (the note, its Subjects and Capture handle stay).
    withheld: BodyRestricted | None = Field(default=None, exclude_if=_omit_none)
    next: tuple[str, ...] = ()


class GetSourceCard(_StrictGetModel):
    """One governed SourceRegistration (`sources/<source_id>.json`)."""

    #: ``Source:<source_id>``
    source: str
    source_id: str
    source_class: Literal["workspace", "remote", "snapshot"]
    observation: Literal["live", "static"]
    lifecycle: str
    root: str | None = Field(default=None, exclude_if=_omit_none)
    path: str | None = Field(default=None, exclude_if=_omit_none)
    uri: str | None = Field(default=None, exclude_if=_omit_none)
    provider: str | None = Field(default=None, exclude_if=_omit_none)
    body_digest: str | None = Field(default=None, exclude_if=_omit_none)
    byte_length: int | None = Field(default=None, exclude_if=_omit_none)
    label: str | None = Field(default=None, exclude_if=_omit_none)
    media_type: str | None = Field(default=None, exclude_if=_omit_none)
    document_id: str | None = Field(default=None, exclude_if=_omit_none)
    artifact_digest: str | None = Field(default=None, exclude_if=_omit_none)
    next: tuple[str, ...] = ()


class GetProposalChange(_StrictGetModel):
    path: str
    change: str


class GetProposalRefusal(_StrictGetModel):
    """One refusal diagnostic of a refused proposal, with its served repair."""

    code: str
    message: str
    repair: ServedRepair


class GetProposalCard(_StrictGetModel):
    originating_line: OriginatingLine | None = Field(default=None, exclude_if=_omit_none)
    proposal: str
    status: str
    # Retained partial evidence: which records are missing, as the list says.
    incomplete: tuple[str, ...] = Field(default=(), exclude_if=lambda value: not value)
    verdict: str | None = Field(default=None, exclude_if=_omit_none)
    reason: str | None = Field(default=None, exclude_if=_omit_none)
    #: A superseded proposal (``reason``): the proposal that took its place.
    superseded_by: str | None = Field(default=None, exclude_if=_omit_none)
    #: A superseded, rejected or withdrawn proposal: the principal whose act
    #: closed this one (the approval, activation, readmit or Line run that
    #: superseded it, absent on records that predate it; the reviewer who
    #: rejected it; whoever withdrew it). ``actor`` is its author.
    closed_by: str | None = Field(default=None, exclude_if=_omit_none)
    #: A rejected or withdrawn proposal: when it closed, and the reason given
    #: (the reviewer's ``proposal reject --reason`` text, whole).
    closed_at: str | None = Field(default=None, exclude_if=_omit_none)
    closed_reason: str | None = Field(default=None, exclude_if=_omit_none)
    actor: str | None = Field(default=None, exclude_if=_omit_none)
    admitted_at: str | None = Field(default=None, exclude_if=_omit_none)
    rationale: str | None = Field(default=None, exclude_if=_omit_none)
    #: A settled, accepted proposal: the accepted generation (sequence) it
    #: produced, from its settlement record. Absent otherwise.
    generation: int | None = Field(default=None, exclude_if=_omit_none)
    changes: tuple[GetProposalChange, ...] = ()
    #: Why a refused proposal was refused: every stored diagnostic, in order.
    refusal: tuple[GetProposalRefusal, ...] = Field(default=(), exclude_if=lambda value: not value)
    next: tuple[str, ...] = ()


class GetPrincipalCard(_StrictGetModel):
    """One registered principal: who it is, what kind, and whether it is active."""

    principal: str
    kind: str
    status: Literal["active", "revoked"]
    algorithm: str
    public_key: str
    next: tuple[str, ...] = ()


class GetApprovalPolicyCard(_StrictGetModel):
    """The instance's approval policy: whether a proposer may approve its own change."""

    policy: str
    mode: Literal["self_approval_allowed", "independent_approval_required"]
    next: tuple[str, ...] = ()


class GetProcedureRuntimePolicyCard(_StrictGetModel):
    """The instance's Procedure runtime ceilings: how much one run may produce and retry."""

    policy: str
    provider_output_bytes_cap: int
    result_bytes_cap: int | None = Field(default=None, exclude_if=_omit_none)
    repeat_attempts_cap: int | None = Field(default=None, exclude_if=_omit_none)
    next: tuple[str, ...] = ()


class GetProviderCard(_StrictGetModel):
    """One accepted Provider build, using the names shown by provider list."""

    provider: str
    build: str
    package: str | None = None
    version: str | None = None
    state: Literal["live", "retired"]
    #: Each operation: its description, what it serves, its source, its own
    #: Contracts, refusals and which are absorbable (the orient operation row).
    operations: tuple[OrientOperation, ...] = ()
    next: tuple[str, ...] = ()


GetCard = (
    GetClaimCard
    | GetSubjectCard
    | GetClaimTypeCard
    | GetDocumentCard
    | GetProcedureCard
    | GetQueryCard
    | GetCaptureContractCard
    | GetTriggerCard
    | GetSubjectKindCard
    | GetProposalCard
    | GetLineCard
    | GetCaptureCard
    | GetResolutionContractCard
    | GetMandateCard
    | GetProcedureRunCard
    | GetPrincipalCard
    | GetApprovalPolicyCard
    | GetProcedureRuntimePolicyCard
    | GetProviderCard
    | GetContractCard
    | GetCapabilityCard
    | GetRunbookCard
    | GetSourceCard
    | GetNoteCard
)


class GetCaptureEvidence(_StrictGetModel):
    capture: str = Field(
        description="Capture handle, CAP- plus the digest's first 12 hex; get and read_capture "
        "accept it."
    )
    citation_id: str | None = Field(
        default=None,
        exclude_if=_omit_none,
        description="Per-Claim citation identity (sha256:...) accepted by rebind --citation "
        "(full digest or unique hex prefix).",
    )
    contract: str = Field(description="CaptureContract identity; never a digest.")
    version: int = Field(description="Accepted version of that contract the capture used.")
    source: str
    observed_at: datetime
    role: str
    origin: Literal["independent", "self_source", "legacy"] = Field(
        description="Whose bytes the citation reads: an independent source's, the Claim's "
        "own authored words (self_source), or a legacy backing's."
    )
    status: Literal["admitted", "not_admitted", "not_evidence"] = Field(
        description="admitted: the ClaimType's rule admits it and the verdict reads it; "
        "not_admitted: offered as evidence, refused by the rule; not_evidence: a copy "
        "the rule does not admit, which the verdict never reads."
    )
    byte_length: int | None = Field(
        default=None,
        exclude_if=_omit_none,
        description="How many bytes the Capture holds, from its commitment (no body read); "
        "absent when it commits to no exact bytes or is withheld from this reader.",
    )
    erased: GetCaptureErasure | None = Field(
        default=None,
        exclude_if=_omit_none,
        description="Present when the Capture's retained body was erased: its bytes are gone, "
        "so the verdict reads this evidence as no longer replayable.",
    )
    passage: str | None = Field(
        default=None,
        exclude_if=_omit_none,
        description="The bytes of this Capture the Claim maps (its cited spans), as proposal "
        "review shows them; absent when it maps none, the body is withheld, erased or "
        "unavailable.",
    )
    passage_truncated: bool = Field(
        default=False,
        exclude_if=lambda value: not value,
        description="The passage was cut at the review's cited-text limit.",
    )


#: Why an attestation does or does not count toward the Claim's verdict.
AttestationCountReason: TypeAlias = Literal[
    "cites_admitted_capture",
    "consequence_policy",
    "cites_no_capture",
    "capture_not_admitted",
    "not_accepted",
    "not_current",
]


class GetAttestationEvidence(_StrictGetModel):
    """One attestation of this exact Claim version, and whether it counts.

    An accepted attestation artifact, or an event ``claim attest`` recorded.
    The verdict reads accepted ones: a current one counts when it cites
    Captures the Claim admits. Either counts when the ClaimType's consequence
    policy has a rule for its stance. A recorded event is otherwise shown and
    resurfaced in ``next``, never read by the verdict (``not_accepted``).
    """

    stance: str
    principal: str
    at: datetime
    current: bool
    record: Literal["accepted", "event"]
    basis: Literal["examined_existing", "new_capture", "legacy"]
    counts: bool
    counts_reason: AttestationCountReason
    event: str | None = Field(
        default=None,
        exclude_if=_omit_none,
        description="The attestation door event's digest, for a recorded event.",
    )
    rule: str | None = Field(
        default=None,
        exclude_if=_omit_none,
        description="The consequence-policy rule it counts under.",
    )


class GetEvidence(_StrictGetModel):
    # The Claim's whole value, never cut as a summary card cuts a long one.
    value: Any
    captures: tuple[GetCaptureEvidence, ...]
    attestations: tuple[GetAttestationEvidence, ...]
    rationale: str | None = Field(default=None, exclude_if=_omit_none)


class GetRunSourceCapture(_StrictGetModel):
    """One Capture consumed by a ProcedureRun, without expanding the full proof envelope."""

    capture: str = Field(
        description="Capture handle (CAP-<12 hex>) or full sha256 digest when full_ids=True."
    )
    digest: str = Field(description="Full sha256:<64 hex> Capture digest.")
    contract: str | None = Field(
        default=None,
        exclude_if=_omit_none,
        description="CaptureContract identity; omitted when withheld or unavailable.",
    )
    grade: Literal["observed", "derived"] | None = Field(
        default=None,
        exclude_if=_omit_none,
        description="Epistemic grade of the CaptureContract; omitted when withheld or unavailable.",
    )
    source: str | None = Field(
        default=None,
        exclude_if=_omit_none,
        description="Logical source identity; omitted when withheld or unavailable.",
    )
    observed_at: datetime | None = Field(
        default=None,
        exclude_if=_omit_none,
        description="When the Capture was observed; omitted when withheld or unavailable.",
    )
    byte_length: int | None = Field(
        default=None,
        exclude_if=_omit_none,
        description="Committed byte length; omitted when withheld or unavailable.",
    )
    path: str | None = Field(
        default=None,
        exclude_if=_omit_none,
        description="Relative workspace or source path when recorded; omitted when withheld.",
    )
    fields: tuple[str, ...] = Field(
        default=(),
        exclude_if=lambda value: not value,
        description="Node/field associations recorded by source_capture_association_groups.",
    )
    withheld: bool = Field(
        default=False,
        exclude_if=lambda value: not value,
        description="True when C14 BodyRestricted withheld this Capture's metadata and body.",
    )


class GetRunEvidence(_StrictGetModel):
    """Consumed source Captures for one ProcedureRun (``detail="evidence"``)."""

    kind: Literal["procedure_run"] = "procedure_run"
    run: str
    procedure: str
    captures: tuple[GetRunSourceCapture, ...]
    withheld: BodyRestricted | None = Field(default=None, exclude_if=_omit_none)


class GetSubjectCaptureEvidence(_StrictGetModel):
    """One Capture cited by live Claims on a Subject, grouped with the fields it backs."""

    capture: str = Field(
        description="Capture handle (CAP-<12 hex>) or full sha256 digest when full_ids=True."
    )
    digest: str = Field(description="Full sha256:<64 hex> Capture digest.")
    origin: Literal["independent", "self_source", "legacy"] | None = Field(
        default=None,
        exclude_if=_omit_none,
        description="Citation origin across live Claims on this Subject; omitted when withheld.",
    )
    contract: str | None = Field(
        default=None,
        exclude_if=_omit_none,
        description="CaptureContract identity; omitted when withheld or unavailable.",
    )
    source: str | None = Field(
        default=None,
        exclude_if=_omit_none,
        description="Logical source identity; omitted when withheld or unavailable.",
    )
    observed_at: datetime | None = Field(
        default=None,
        exclude_if=_omit_none,
        description="When the Capture was observed; omitted when withheld or unavailable.",
    )
    byte_length: int | None = Field(
        default=None,
        exclude_if=_omit_none,
        description="Committed byte length; omitted when withheld or unavailable.",
    )
    path: str | None = Field(
        default=None,
        exclude_if=_omit_none,
        description="Relative workspace or source path when recorded; omitted when withheld.",
    )
    fields: tuple[str, ...] = Field(
        default=(),
        exclude_if=lambda value: not value,
        description="Short field names on this Subject whose live Claims cite this Capture.",
    )
    claims: tuple[str, ...] = Field(
        default=(),
        exclude_if=lambda value: not value,
        description="Live Claim handles on this Subject citing this Capture.",
    )
    withheld: bool = Field(
        default=False,
        exclude_if=lambda value: not value,
        description="True when C14 BodyRestricted withheld this Capture's metadata and body.",
    )


class GetSubjectEvidence(_StrictGetModel):
    """Capture-grouped bounded evidence across a Subject's live Claims (``detail="evidence"``)."""

    kind: Literal["subject"] = "subject"
    subject: str
    captures: tuple[GetSubjectCaptureEvidence, ...] = ()
    captures_total: int = Field(default=0, ge=0)
    claims_total: int = Field(default=0, ge=0)
    truncated: bool = Field(default=False, exclude_if=lambda value: not value)
    withheld: BodyRestricted | None = Field(default=None, exclude_if=_omit_none)


def _evidence_discriminator(value: object) -> str:
    if isinstance(value, Mapping):
        kind = value.get("kind")
        return kind if isinstance(kind, str) else "claim"
    kind = getattr(value, "kind", None)
    return kind if isinstance(kind, str) else "claim"


GetEvidenceAny = Annotated[
    Annotated[GetEvidence, Tag("claim")]
    | Annotated[GetRunEvidence, Tag("procedure_run")]
    | Annotated[GetSubjectEvidence, Tag("subject")],
    Discriminator(_evidence_discriminator),
]


#: A change-set reason longer than this is cut, as a summary value is; the
#: proposal card (``get <proposal>``) reads its whole rationale.
GET_REASON_MAX_CHARS = 500


class GetProposedReason(_StrictGetModel):
    """Why this revision was proposed, in its own Procedure item's words.

    Read from the proposal that accepted the revision: the item's own
    ``rationale``, and the run and terminal that proposed it. Provenance, not
    evidence.
    """

    kind: Literal["procedure_item"] = "procedure_item"
    reason: str
    truncated: bool = Field(default=False, exclude_if=lambda value: value is False)
    proposal: str
    procedure: str
    run: str
    terminal: str


class GetChangeSetReason(_StrictGetModel):
    """Why this revision was proposed: the rationale of the change set that accepted it.

    A write's ``because`` (with any per-retire note), or an authored change
    set's rationale, read from the exact admission the accepted generation
    published. Provenance, not evidence. Over ``GET_REASON_MAX_CHARS`` it is
    cut (``truncated``); ``get <proposal>`` reads it whole.
    """

    kind: Literal["change_set"] = "change_set"
    text: str
    truncated: bool = Field(default=False, exclude_if=lambda value: value is False)
    proposal: str


GetRevisionReason = Annotated[GetChangeSetReason | GetProposedReason, Field(discriminator="kind")]
"""Why one accepted revision was proposed: its Procedure item's reason, else its change set's."""


RevisionChange = Literal["stated", "changed", "reobserved", "rebound", "retired"]
"""What one Claim revision did: the first of its lineage, a new value, the same
value on new backing, the same statement with a drifted citation replaced by
the text it rests on now (``rebound``), or its retirement."""


class GetRevision(_StrictGetModel):
    """One accepted revision of the thing ``get`` names, and why it was proposed.

    A Claim's revision says what it did (``change``) and, when retired, why it
    ended (``retirement``); ``reason`` is the shared resolver's: the Procedure
    item's own reason for it, else its change set's rationale, else absent.
    """

    revision: int
    sequence: int
    # The accepted generation's git oid (12-hex prefix): pass it, or the
    # sequence, back as ``at`` to read at that revision.
    git_oid: str = Field(pattern=r"^[0-9a-f]{12}$")
    #: When the change set was proposed (its candidate's timestamp). Revisions
    #: are ordered by generation (``sequence``), not by this time; the instant
    #: of acceptance itself is not recorded.
    proposed_at: str
    actor: str | None = Field(default=None, exclude_if=_omit_none)
    approved_by: tuple[str, ...] = ()
    lifecycle: str | None = Field(default=None, exclude_if=_omit_none)
    value: ShownValue = Field(default=None, exclude_if=_omit_none)
    # A Claim revision's effective period, when its statement declares one.
    effective_from: datetime | None = Field(default=None, exclude_if=_omit_none)
    effective_until: datetime | None = Field(default=None, exclude_if=_omit_none)
    digest: str = Field(description="Artifact digest prefix of this revision.")
    change: RevisionChange | None = Field(default=None, exclude_if=_omit_none)
    reason: GetRevisionReason | None = Field(default=None, exclude_if=_omit_none)
    retirement: ClaimRetirementReason | None = Field(default=None, exclude_if=_omit_none)
    # Read a cut value in full at this revision's accepted generation.
    next: tuple[str, ...] = Field(default=(), exclude_if=lambda value: not value)


class GetHistory(_StrictGetModel):
    """One page of revisions, newest first; ``revision`` counts from the oldest.

    Each revision's value follows the summary card rule: a string over 500
    characters is a ``TruncatedText`` preview whose ``read_whole`` reads this
    revision's whole value at its own generation.
    """

    kind: Literal["revisions"] = "revisions"
    revisions: tuple[GetRevision, ...]
    measurement_reviews: tuple[ProcedureMeasurementReview, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )


class _GetFieldEvent(_StrictGetModel):
    """One change to one field of a Subject: one revision of one of its Claims."""

    #: The field's short name, as ``get`` and ``orient`` show it.
    field: str
    predicate: str
    qualifier: str | None = Field(default=None, exclude_if=_omit_none)
    claim: str
    sequence: int
    # The accepted generation's git oid (12-hex prefix): pass it, or the
    # sequence, back as ``at`` to read the Subject as this event left it.
    git_oid: str = Field(pattern=r"^[0-9a-f]{12}$")
    #: When the change set was proposed; events are ordered by ``sequence``.
    proposed_at: str
    actor: str | None = Field(default=None, exclude_if=_omit_none)
    approved_by: tuple[str, ...] = ()
    reason: GetRevisionReason | None = Field(default=None, exclude_if=_omit_none)
    value: ShownValue = Field(default=None, exclude_if=_omit_none)
    # Read a cut value in full at this event's accepted generation.
    next: tuple[str, ...] = Field(default=(), exclude_if=lambda value: not value)


class GetFieldStated(_GetFieldEvent):
    """A new Claim lineage: the field's first value, one more of a many-valued field,
    or (``contended``) a competing value beside a live one of a single-value field."""

    change: Literal["stated"] = "stated"
    contended: bool = Field(default=False, exclude_if=lambda value: value is False)


class GetFieldChanged(_GetFieldEvent):
    """A revision with a new value; ``before`` is the value it replaced."""

    change: Literal["changed"] = "changed"
    before: ShownValue = None


class GetFieldReobserved(_GetFieldEvent):
    """A revision with the same value on new backing (evidence refreshed)."""

    change: Literal["reobserved"] = "reobserved"


class GetFieldRebound(_GetFieldEvent):
    """A re-bind: the same statement, with drifted citations replaced by new ones.

    ``replaced`` are the Captures (``CAP-<12 hex>`` handles) whose citations the
    revision dropped; ``by`` the Captures it cited in their place. The Claim ID
    and lineage stay; ``reason`` is the write's ``because``.
    """

    change: Literal["rebound"] = "rebound"
    replaced: tuple[str, ...]
    by: tuple[str, ...]


class GetFieldRetired(_GetFieldEvent):
    """The Claim's retirement: the field no longer holds ``value``."""

    change: Literal["retired"] = "retired"
    retirement: ClaimRetirementReason | None = Field(default=None, exclude_if=_omit_none)


GetFieldEvent = Annotated[
    GetFieldStated | GetFieldChanged | GetFieldReobserved | GetFieldRebound | GetFieldRetired,
    Field(discriminator="change"),
]


class GetSubjectHistory(_StrictGetModel):
    """A Subject's history: its shell's revisions, and one page of its field events.

    ``revisions`` are the Subject shell's own (created, pins, retired), all of
    them, or none when the read names a ``field``. ``events`` are its fields'
    changes, newest first, one page: each revision of each Claim about the
    Subject, with what it did and why. Group them by ``field`` for each field's
    value timeline.
    """

    kind: Literal["subject"] = "subject"
    revisions: tuple[GetRevision, ...]
    events: tuple[GetFieldEvent, ...]


GetHistoryAny = Annotated[GetHistory | GetSubjectHistory, Field(discriminator="kind")]


class GetBody(_StrictGetModel):
    """A byte range of one Document body; ``body_digest`` names the whole body."""

    document: str
    media_type: str
    size: int
    body_digest: str
    # The bytes returned; absent for an empty Document, which has none.
    range: ByteRange | None = None
    text: str | None = Field(default=None, exclude_if=_omit_none)
    content_base64: str | None = Field(default=None, exclude_if=_omit_none)


BacklinkRelation = Literal["cites", "about", "guides"]
BacklinkSourceKind = Literal["Claim", "Note", "Document"]


class Backlink(_StrictGetModel):
    """One pointer into a Subject, ClaimType, Procedure or workspace section."""

    relation: BacklinkRelation
    source_kind: BacklinkSourceKind
    source: str = Field(description="CLM-…, NOTE-… or the Document's identity.")
    title: str | None = Field(default=None, description="A Document's title.")
    subject: str | None = Field(default=None, description="A citing Claim's Subject (kind/id).")
    field: str | None = Field(default=None, description="A citing Claim's predicate.")
    role: str | None = Field(default=None, description="A citation's role: evidence or copy.")
    file: str | None = Field(default=None, description="The workspace source (files.yaml name).")
    section: SectionPath | None = None
    cited_digest: str | None = Field(default=None, description="The section's bytes when cited.")
    drift: SectionDrift | None = Field(
        default=None, description="Section rows: has the section moved since it was cited?"
    )


class GetBacklinks(_StrictGetModel):
    """``detail="backlinks"`` (D-R32): one page of the pointers into the reference.

    The same rows as the ``backlinks`` read: notes and Documents ``about`` a
    Subject and the sections its live Claims cite; the Documents that ``guides``
    a ClaimType or Procedure.
    """

    target: str = Field(description="What the links point into, as resolved.")
    links: tuple[Backlink, ...]
    #: C14: links citing a Capture withheld from this reader keep their relation
    #: and source, without the section (file, heading path, cited digest).
    withheld: BodyRestricted | None = Field(default=None, exclude_if=_omit_none)


class GetResult(_StrictGetModel):
    tag: Literal["playbill-get-result-v1"] = "playbill-get-result-v1"
    ref: str
    kind: GetRefKind
    detail: GetDetail
    card: GetCard | None = Field(default=None, exclude_if=_omit_none)
    evidence: GetEvidenceAny | None = Field(default=None, exclude_if=_omit_none)
    history: GetHistoryAny | None = Field(default=None, exclude_if=_omit_none)
    incoming: GetIncoming | None = Field(default=None, exclude_if=_omit_none)
    dependents: BlastRadius | None = Field(default=None, exclude_if=_omit_none)
    pairs: GetPairs | None = Field(default=None, exclude_if=_omit_none)
    runs: GetLineRuns | None = Field(default=None, exclude_if=_omit_none)
    backlinks: GetBacklinks | None = Field(default=None, exclude_if=_omit_none)
    notes: GetNotes | None = Field(default=None, exclude_if=_omit_none)
    body: GetBody | None = Field(default=None, exclude_if=_omit_none)
    # Today's explain output, unchanged.
    why: dict[str, Any] | None = Field(default=None, exclude_if=_omit_none)
    # Under ``detail="why"``: the Procedure item's own reason for the accepted
    # revision of this Claim or Subject, when a Procedure proposed it.
    reason: GetProposedReason | None = Field(default=None, exclude_if=_omit_none)
    # Today's full accepted envelope, unchanged.
    proof: dict[str, Any] | None = Field(default=None, exclude_if=_omit_none)
    # Paging of ``detail="history"``, ``"incoming"``, ``"pairs"``, ``"runs"``, ``"backlinks"``
    # and ``"notes"``;
    # absent on every other detail.
    truncated: bool | None = Field(default=None, exclude_if=_omit_none)
    next_cursor: str | None = Field(default=None, exclude_if=_omit_none)
    coordinate: GetCoordinate
    # The full accepted coordinate: under ``detail="proof"``, or when asked for.
    accepted_coordinate: AcceptedCoordinate | None = Field(default=None, exclude_if=_omit_none)
    # Present when part of the answer is operational state, read live at the
    # current head (``live.as_of``) whatever ``coordinate`` the read named.
    live: LiveView | None = Field(default=None, exclude_if=_omit_none)
    evaluation_time: datetime


#: The most references one internal batch read resolves.
GET_BATCH_MAX_REFS = 64


class GetBatchRequest(_StrictGetModel):
    """Several references read at one coordinate and one detail: an SDK-internal route.

    Agents call ``get`` once per reference; the SDK reads a whole vocabulary
    (every ClaimType envelope, for ``world()``) in a few round trips with this,
    and resolves individual World Subjects without population-wide suggestions.
    Every result answers the coordinate the first one resolved.
    """

    tag: Literal["playbill-get-batch-request-v1"] = "playbill-get-batch-request-v1"
    refs: tuple[str, ...] = Field(min_length=1, max_length=GET_BATCH_MAX_REFS)
    detail: Literal["summary", "proof"] = "proof"
    at: AcceptedCoordinate | str | None = None
    evaluation_time: datetime | None = None
    surface: ReadSurface = "sdk"
    subject_suggestions: bool = Field(
        default=True,
        description=(
            "SDK-internal: suggest nearest Subject names when resolution fails. "
            "World sets false to bound absent Subject lookups to the identity "
            "indexes. Other kinds retain their ordinary suggestions."
        ),
    )
    allow_missing: bool = Field(
        default=False,
        description=(
            "SDK-internal: when true, refs that fail resolution with "
            "cruxible.get.ref_not_found are returned in `missing` instead of "
            "failing the batch with HTTP 404."
        ),
    )


class GetBatchResult(_StrictGetModel):
    tag: Literal["playbill-get-batch-result-v1"] = "playbill-get-batch-result-v1"
    coordinate: AcceptedCoordinate
    results: tuple[GetResult, ...]
    missing: tuple[str, ...] = ()


__all__ = [
    "Backlink",
    "BacklinkRelation",
    "BacklinkSourceKind",
    "GetBacklinks",
    "SectionDrift",
    "GET_BATCH_MAX_REFS",
    "GET_BODY_DEFAULT_MAX_BYTES",
    "GET_BODY_RANGE_MAX_BYTES",
    "GET_SUBJECT_EVIDENCE_MAX_CAPTURES",
    "GET_SUBJECT_EVIDENCE_MAX_FIELDS_PER_CAPTURE",
    "GET_REASON_MAX_CHARS",
    "GET_DETAILS_BY_KIND",
    "GetCapabilityCard",
    "GetContractCard",
    "GetNoteCard",
    "GetSourceCard",
    "GetNoteLink",
    "GetNotes",
    "GetContractField",
    "GET_HISTORY_DEFAULT_LIMIT",
    "GET_HISTORY_MAX_LIMIT",
    "GET_PAGED_DETAILS",
    "GET_CARD_PAIRS",
    "GET_CARD_LINKS",
    "AttestationCountReason",
    "ByteRange",
    "ClaimLine",
    "GetApprovalPolicyCard",
    "GetAttestationEvidence",
    "GetBatchRequest",
    "GetBatchResult",
    "GetBody",
    "GetCaptureContractCard",
    "GetTriggerCard",
    "GetSubjectKindCard",
    "GetCaptureErasure",
    "GetCaptureEvidence",
    "GetCard",
    "GetCitedSection",
    "GetClaimCard",
    "GetClaimTypeCard",
    "GetEvidenceRule",
    "GetContender",
    "GetCoordinate",
    "GetDetail",
    "GetChangeSetReason",
    "GetProposedReason",
    "GetRevisionReason",
    "GetDocumentCard",
    "GetDocumentLink",
    "GetEvidence",
    "GetEvidenceAny",
    "GetRunEvidence",
    "GetRunSourceCapture",
    "GetSubjectCaptureEvidence",
    "GetSubjectEvidence",
    "GetFieldChanged",
    "GetFieldEvent",
    "GetFieldRebound",
    "GetFieldReobserved",
    "GetFieldRetired",
    "GetFieldStated",
    "GetGuidance",
    "GetHistory",
    "GetHistoryAny",
    "GetIncoming",
    "GetEndPairs",
    "GetKindEnd",
    "GetPairEnd",
    "GetPairs",
    "GetIncomingClaim",
    "GetLineRuns",
    "GetPrincipalCard",
    "GetProcedureCard",
    "GetProcedureNode",
    "GetProcedureRuntimePolicyCard",
    "GetProcedureTrackRecord",
    "GetProviderCard",
    "GetProposalCard",
    "GetProposalRefusal",
    "GetProposalChange",
    "GetQueryCard",
    "GetQueryParameter",
    "GetRefKind",
    "GetRequest",
    "GetResult",
    "GetRevision",
    "GetPendingProposal",
    "GetSubjectCard",
    "GetNone",
    "GetSubjectClaim",
    "GetSubjectHistory",
    "ReadFlag",
    "ReadSurface",
    "RevisionChange",
]
