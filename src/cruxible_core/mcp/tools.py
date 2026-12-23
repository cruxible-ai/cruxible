"""MCP registrations for the public surface."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from functools import wraps
from typing import Annotated, Any, Literal

from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, Field, RootModel
from pydantic.json_schema import SkipJsonSchema, WithJsonSchema
from typing_extensions import TypeAliasType

from cruxible_client import contracts
from cruxible_client.contracts._read_limits import PROPOSAL_REASON_CODE_HELP
from cruxible_client.contracts.authoring.models import (
    SnapshotSelectionObservation,
    WorkingSelectionObservation,
)
from cruxible_client.contracts.backlinks import BacklinksResult
from cruxible_client.contracts.captures import CanonicalDuration
from cruxible_client.contracts.change_control import DryRun, PreviewAt
from cruxible_client.contracts.compact_query import (
    QueryClaimStatus,
    QueryFilter,
    QueryFollow,
    QueryReceiptDetail,
)
from cruxible_client.contracts.doc_sections import HeadingText
from cruxible_client.contracts.get_reads import (
    GET_HISTORY_MAX_LIMIT,
    ByteRange,
    GetResult,
)
from cruxible_client.contracts.query.grammar import QueryBudgets
from cruxible_client.contracts.refusal_receipts import ProposalReasonCode
from cruxible_client.contracts.write import (
    _EXPECT_DESCRIPTION,
    CAPTURE_DIGEST_PATTERN,
    AboutChange,
    AddChange,
    AppendSection,
    CaptureEvidence,
    ClaimValue,
    ContractEvidence,
    CreateChange,
    CreatedSubject,
    CreateKey,
    ExpectedValue,
    FileEvidence,
    NoneValue,
    RebindChange,
    ReplaceSection,
    RetireChange,
    SectionEvidence,
    SelfEvidence,
    SetChange,
    SlotRef,
    SnapshotEvidence,
    SubjectRef,
    SubjectTarget,
    WriteAccept,
    WriteDefinitionInput,
    WriteOutcome,
    WriteRole,
    _omit_empty,
    bare_json_schema,
)
from cruxible_core.coverage.contracts import CoverageAccessProfile
from cruxible_core.mcp import handlers
from cruxible_core.mcp.results import (
    McpServerInfoResult,
    McpWhoAmIResult,
)
from cruxible_core.mcp.target import MCP_INSTANCE_ENV, require_instance_id
from cruxible_core.mcp.tool_prompts import tool_description


class McpWriteDefinition(RootModel[WriteDefinitionInput]):
    """One governed definition input."""


_MCP_OPT_STR = WithJsonSchema({"type": "string"})
_MCP_OPT_BOOL = WithJsonSchema({"type": "boolean"})
_MCP_OPT_STR_LIST = WithJsonSchema({"type": "array", "items": {"type": "string"}})


class McpSectionEvidence(SectionEvidence):
    """Cite a Markdown heading path."""

    kind: Annotated[Literal["section"], WithJsonSchema({"const": "section"})] = "section"
    file: Annotated[str, _MCP_OPT_STR] = Field(default="", json_schema_extra=bare_json_schema)
    section: Annotated[tuple[str, ...], _MCP_OPT_STR_LIST] = Field(
        default=(), json_schema_extra=bare_json_schema
    )
    ref: Annotated[str | None, _MCP_OPT_STR] = Field(
        default=None,
        min_length=1,
        exclude_if=lambda value: value is None,
        json_schema_extra=bare_json_schema,
    )
    own_words: Annotated[bool | None, _MCP_OPT_BOOL] = Field(
        default=None, json_schema_extra=bare_json_schema
    )
    observation: SkipJsonSchema[WorkingSelectionObservation | None] = None


class McpFileEvidence(FileEvidence):
    """Cite catalogued file text (or lines N, [START, END]); the adapter reads the file."""

    kind: Annotated[Literal["file"], WithJsonSchema({"const": "file"})] = "file"
    # The docstring says what ``lines`` takes; its own schema stays bare.
    lines: Annotated[
        tuple[int, int] | None,
        WithJsonSchema({"type": ["integer", "array"], "items": {"type": "integer"}}),
    ] = Field(
        default=None, exclude_if=lambda value: value is None, json_schema_extra=bare_json_schema
    )
    observation: SkipJsonSchema[WorkingSelectionObservation | None] = None


class McpSnapshotEvidence(SnapshotEvidence):
    """Cite an external file or registered CAS snapshot Source."""

    kind: Annotated[Literal["snapshot"], WithJsonSchema({"const": "snapshot"})] = "snapshot"
    snapshot: Annotated[str | None, _MCP_OPT_STR] = Field(
        default=None,
        min_length=1,
        exclude_if=lambda value: value is None,
        json_schema_extra=bare_json_schema,
    )
    source_id: Annotated[str | None, _MCP_OPT_STR] = Field(
        default=None,
        min_length=1,
        exclude_if=lambda value: value is None,
        json_schema_extra=bare_json_schema,
    )
    anchor: Annotated[str | None, _MCP_OPT_STR] = Field(
        default=None,
        min_length=1,
        exclude_if=lambda value: value is None,
        json_schema_extra=bare_json_schema,
    )
    lines: Annotated[
        tuple[int, int] | None,
        WithJsonSchema({"type": ["integer", "array"], "items": {"type": "integer"}}),
    ] = Field(
        default=None, exclude_if=lambda value: value is None, json_schema_extra=bare_json_schema
    )
    section: Annotated[tuple[str, ...] | None, _MCP_OPT_STR_LIST] = Field(
        default=None, exclude_if=lambda value: value is None, json_schema_extra=bare_json_schema
    )
    whole: Annotated[bool, _MCP_OPT_BOOL] = Field(
        default=False, exclude_if=lambda value: not value, json_schema_extra=bare_json_schema
    )
    replace: Annotated[bool, _MCP_OPT_BOOL] = Field(
        default=False, exclude_if=lambda value: not value, json_schema_extra=bare_json_schema
    )
    media_type: Annotated[str | None, _MCP_OPT_STR] = Field(
        default=None, exclude_if=lambda value: value is None, json_schema_extra=bare_json_schema
    )
    observation: SkipJsonSchema[SnapshotSelectionObservation | None] = None


_EvidenceUnion = Annotated[
    SelfEvidence
    | CaptureEvidence
    | McpFileEvidence
    | ContractEvidence
    | McpSectionEvidence
    | McpSnapshotEvidence,
    Field(discriminator="kind"),
]
_EVIDENCE_DEFAULT = "Default: the write's `because` as self evidence."
_HOLD_DESCRIPTION = (
    "Sign only: leave activating a candidate this approval completes to someone else."
)

# The write tool's changes repeat these field shapes; each is one named schema
# definition (``$defs``) the changes reference, so the model reads it once.
# Validation and the values are those of the client contract's fields.
McpEvidence = TypeAliasType(
    "McpEvidence", Annotated[_EvidenceUnion | None, Field(description=_EVIDENCE_DEFAULT)]
)
McpChangeSubject = TypeAliasType(
    "McpChangeSubject",
    Annotated[SubjectTarget | None, Field(description="Default: the write's subject.")],
)
McpChangeValue = TypeAliasType("McpChangeValue", ClaimValue | CreatedSubject | NoneValue)
McpRole = TypeAliasType(
    "McpRole",
    Annotated[
        WriteRole | None, Field(description="Only when the field permits more than one role.")
    ],
)
McpExpect = TypeAliasType(
    "McpExpect", Annotated[ExpectedValue | None, Field(description=_EXPECT_DESCRIPTION)]
)


class McpSetChange(SetChange):
    __doc__ = SetChange.__doc__

    subject: McpChangeSubject = None
    value: McpChangeValue
    role: McpRole = None
    evidence: McpEvidence = None
    expect: McpExpect = None
    based_on: tuple[str, ...] | SkipJsonSchema[None] = Field(
        default=None, exclude_if=lambda value: value is None, json_schema_extra=bare_json_schema
    )


class McpAddChange(AddChange):
    __doc__ = AddChange.__doc__

    subject: McpChangeSubject = None
    value: McpChangeValue
    role: McpRole = None
    evidence: McpEvidence = None
    based_on: tuple[str, ...] | SkipJsonSchema[None] = Field(
        default=None, exclude_if=lambda value: value is None, json_schema_extra=bare_json_schema
    )


class McpCreateChange(CreateChange):
    __doc__ = CreateChange.__doc__

    # Advertised as the value or the {field: value} mapping; parts still validate.
    key: Annotated[
        CreateKey,
        WithJsonSchema({"type": ["string", "integer", "boolean", "object"]}),
    ] = Field(
        default=None,
        description='One value or {field: value}; a pair end may be {"created": label}.',
    )
    role: McpRole = None
    evidence: McpEvidence = None


class McpRetireChange(RetireChange):
    __doc__ = RetireChange.__doc__

    because: Annotated[str, Field(min_length=1)] | SkipJsonSchema[None] = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Overrides the write's because here.",
    )
    expect: McpExpect = None


class McpRebindChange(RebindChange):
    __doc__ = RebindChange.__doc__

    target: Annotated[str | SlotRef, WithJsonSchema({"type": "string"})] = Field(
        description="kind/id#field or CLM-…"
    )
    # MCP cites file and section text only, never a fresh Capture, so the
    # Capture-wide re-bind (which needs one) is not offered here.
    from_capture: SkipJsonSchema[str | None] = None
    citation: str | SkipJsonSchema[None] = Field(
        default=None, description="Its 12+ hex; default: one of FILE."
    )
    evidence: McpFileEvidence | McpSectionEvidence | McpSnapshotEvidence


#: A Subject reference whose shape the field description already gives.
_McpSubjectRef = Annotated[SubjectRef, WithJsonSchema({"type": "string"})]
_McpAboutSubject = Annotated[
    SubjectRef | CreatedSubject, WithJsonSchema({"type": ["string", "object"]})
]


class McpAboutChange(AboutChange):
    """Note: link a section (ref or file+section) about Subjects."""

    ref: Annotated[str, Field(min_length=1)] | SkipJsonSchema[None] = Field(
        default=None, exclude_if=lambda value: value is None, json_schema_extra=bare_json_schema
    )
    subjects: tuple[_McpAboutSubject, ...] = Field(
        default=(),
        max_length=64,
        exclude_if=_omit_empty,
        description='kind/id or {"created": label}; default: write subject.',
    )
    unlink: tuple[_McpSubjectRef, ...] = Field(
        default=(),
        max_length=64,
        exclude_if=_omit_empty,
        description="kind/id; empty retires note.",
    )
    observation: SkipJsonSchema[WorkingSelectionObservation | None] = None


McpChange = Annotated[
    McpCreateChange
    | McpSetChange
    | McpAddChange
    | McpRetireChange
    | McpRebindChange
    | McpAboutChange,
    Field(discriminator="op"),
]


# The write tool's doc operations: the client contract's, with optional fields
# advertised by their one useful type (leaving one out is how to say none) and
# a shorter heading text. Validation and the values sent are the contract's.
_McpOptionalId = Annotated[str, Field(min_length=1)] | SkipJsonSchema[None]
_MCP_HEADING = "Heading text; text is its body."


def _omit_none(value: object) -> bool:
    return value is None


class McpAppendSection(AppendSection):
    __doc__ = AppendSection.__doc__

    id: _McpOptionalId = Field(default=None, exclude_if=_omit_none)
    heading: HeadingText | SkipJsonSchema[None] = Field(
        default=None, exclude_if=_omit_none, description=_MCP_HEADING
    )
    name: _McpOptionalId = Field(default=None, description="Catalog name for a new file.")


class McpReplaceSection(ReplaceSection):
    __doc__ = ReplaceSection.__doc__

    id: _McpOptionalId = Field(default=None, exclude_if=_omit_none)
    heading: HeadingText | SkipJsonSchema[None] = Field(
        default=None, exclude_if=_omit_none, description=_MCP_HEADING
    )
    expect: Annotated[str, Field(pattern=CAPTURE_DIGEST_PATTERN)] | SkipJsonSchema[None] = None


McpDocOp = Annotated[McpAppendSection | McpReplaceSection, Field(discriminator="op")]


def _observed_rebinds(changes: list[Any]) -> list[Any]:
    """Each re-bind's new text, read from the MCP workspace before the write leaves here."""

    if not any(isinstance(item, RebindChange) for item in changes):
        return changes
    from cruxible_client.authoring.write_evidence import observe_evidence
    from cruxible_core.mcp.workspace import mcp_workspace_root

    root = mcp_workspace_root()
    return [
        item.model_copy(update={"evidence": observe_evidence(item.evidence, workspace=root)})
        if isinstance(item, RebindChange)
        else item
        for item in changes
    ]


InstanceId = Annotated[
    str | SkipJsonSchema[None],
    Field(description=f"Instance; default ${MCP_INSTANCE_ENV}."),
]


ReadAt = Annotated[
    str | int | None,
    Field(
        description=(
            "Accepted generation to read: git oid (12+ hex prefix) or generation number "
            "(all digits, at most 11, is always a number); default: head."
        )
    ),
]


def _dump(model: BaseModel | None) -> dict[str, Any] | None:
    """A typed MCP argument as the JSON object its handler validates again."""

    return None if model is None else model.model_dump(mode="json")


def _read_at(at: Any) -> Any:
    """A read's ``at`` for the handler: a generation number travels as its decimal."""

    return str(at) if isinstance(at, int) and not isinstance(at, bool) else at


def register_tools(
    server: FastMCP,
    *,
    offload_sync_calls: bool = False,
) -> list[str]:
    registered: list[str] = []

    def _tool(fn: Callable[..., Any]) -> Callable[..., Any]:
        registered_fn = fn
        if offload_sync_calls:

            @wraps(fn)
            async def run_in_worker(*args: Any, **kwargs: Any) -> Any:
                return await asyncio.to_thread(fn, *args, **kwargs)

            registered_fn = run_in_worker
        server.tool(description=tool_description(fn.__name__))(registered_fn)
        # S6: a tool's arguments are exactly its parameters; an unknown one
        # refuses instead of being dropped. The advertised schema is left as
        # generated: the refusal names the real arguments, and a root
        # ``additionalProperties`` on every tool would cost catalog tokens.
        arg_model = getattr(server, "_tool_manager").get_tool(fn.__name__).fn_metadata.arg_model
        arg_model.model_config["extra"] = "forbid"
        arg_model.model_rebuild(force=True)
        registered.append(fn.__name__)
        return fn

    @_tool
    def cruxible_server_info() -> McpServerInfoResult:
        """Return daemon metadata, or the credential's instance when it is instance-scoped."""
        return handlers.handle_server_info()

    @_tool
    def cruxible_proposal_review(
        instance_id: InstanceId = None,
        *,
        proposal_id: str,
        include_body: bool | None = None,
        item_reasons_after: str | None = None,
        item_reasons_limit: int | None = None,
        detail: bool = False,
        evidence_only: bool = False,
        summary_after: str | None = None,
        summary_group: str | None = None,
        rows_after: str | None = None,
        rows_limit: int = 5,
        groups_limit: int = 5,
        findings_after: str | None = None,
        changes_from: int = 0,
        changes_limit: Annotated[int | None, Field(ge=1, le=200)] = None,
        definitions_from: int = 0,
        groups: bool = False,
        include_changes: bool = True,
        include_blast_radius: bool = True,
    ) -> contracts.ProposalReviewResponse:
        """Proposal review: value changes with citations and definitions.

        evidence_only=true hides author rationale and self-source text.
        Page via changes_from/changes_limit (default 50, max 200) and
        definitions_from (*_next); groups=true adds grouped fields;
        include_changes/include_blast_radius=false trims lists; detail=true is full.
        """
        return handlers.handle_playbill_review(
            require_instance_id(instance_id),
            proposal_id,
            include_body=include_body,
            detail=detail,
            evidence_only=evidence_only,
            changes_from=changes_from,
            changes_limit=changes_limit,
            definitions_from=definitions_from,
            groups=groups,
            include_changes=include_changes,
            include_blast_radius=include_blast_radius,
            summary_after=summary_after,
            summary_group=summary_group,
            rows_after=rows_after,
            rows_limit=rows_limit,
            groups_limit=groups_limit,
            findings_after=findings_after,
            item_reasons_after=item_reasons_after,
            item_reasons_limit=item_reasons_limit,
        )

    @_tool
    def cruxible_proposal_approve(
        instance_id: InstanceId = None,
        *,
        proposal_id: str,
        signer_id: Annotated[
            str | None,
            Field(
                description=(
                    "Principal to sign as; its key comes from CRUXIBLE_MCP_KEY_DIR, "
                    "CRUXIBLE_PRINCIPAL_KEY or its remembered settings. Omit to sign as "
                    "the principal this server acts as."
                )
            ),
        ] = None,
        candidate_digest: Annotated[
            str | None,
            Field(
                description=(
                    "The candidate_digest you reviewed: sign it or refuse. Omitted: an "
                    "identical replacement at the head is signed."
                )
            ),
        ] = None,
        hold: Annotated[bool, Field(description=_HOLD_DESCRIPTION)] = False,
    ) -> contracts.ProposalApprovalResult:
        """Approve with a local key; stale lowering origins recompile for fresh review."""
        return handlers.handle_playbill_approve(
            require_instance_id(instance_id),
            proposal_id,
            signer_id=signer_id,
            candidate_digest=candidate_digest,
            hold=hold,
        )

    @_tool
    def cruxible_proposal_activate(
        instance_id: InstanceId = None, *, proposal_id: str
    ) -> contracts.ProposalActivationResult:
        """Activate a candidate; stale lowering origins recompile at head under normal policy.

        The daemon delivers the floor to a workspace it serves; exact reads after
        activation use get or query at the receipt's coordinate.
        """
        return handlers.handle_playbill_activate(require_instance_id(instance_id), proposal_id)

    @_tool
    def cruxible_whoami(instance_id: InstanceId = None) -> McpWhoAmIResult:
        """Name the resolved instance, the credential-derived actor, and its registration."""
        return handlers.handle_playbill_whoami(require_instance_id(instance_id))

    @_tool
    def cruxible_orient(
        instance_id: InstanceId = None,
        *,
        kind: Annotated[
            str | None,
            Field(description="One Subject kind to read in full, e.g. 'project.work_item'."),
        ] = None,
        section: Annotated[
            contracts.OrientSection | None,
            Field(
                description=(
                    "Page one family as rows; graph: Subjects+edges; pins: what pins what; "
                    "activity: what just happened, newest first; sources: each logical "
                    "source's landings, latest landing and contracts."
                )
            ),
        ] = None,
        limit: Annotated[
            int, Field(ge=1, le=contracts.ORIENT_MAX_LIMIT)
        ] = contracts.ORIENT_DEFAULT_LIMIT,
        cursor: Annotated[
            str | None, Field(description="next_cursor from the previous page of this view.")
        ] = None,
        at: ReadAt = None,
        evaluation_time: Annotated[
            str | None, Field(description="ISO-8601 instant; defaults to now.")
        ] = None,
    ) -> contracts.OrientResult:
        """Map accepted state: kinds and predicates, artifacts, you, attention, next calls."""
        return handlers.handle_playbill_orient(
            require_instance_id(instance_id),
            kind=kind,
            section=section,
            limit=limit,
            cursor=cursor,
            at=_read_at(at),
            evaluation_time=evaluation_time,
        )

    @_tool
    def cruxible_proposal_list(
        instance_id: InstanceId = None,
        *,
        status: Literal["open", "awaiting_readmit", "settled", "incomplete"] | None = None,
        limit: Annotated[
            int, Field(ge=1, le=contracts.PROPOSAL_LIST_MAX_LIMIT)
        ] = contracts.PROPOSAL_LIST_DEFAULT_LIMIT,
        cursor: str | None = None,
    ) -> contracts.ProposalList:
        """List one page of proposal evidence; pass next_cursor back while truncated."""
        return handlers.handle_playbill_list_proposals(
            require_instance_id(instance_id), status, limit=limit, cursor=cursor
        )

    @_tool
    def cruxible_proposal_withdraw(
        instance_id: InstanceId = None,
        *,
        proposal_id: str,
        reason: str,
        reason_code: Annotated[
            ProposalReasonCode | None, Field(description=PROPOSAL_REASON_CODE_HELP)
        ] = None,
        dry_run: DryRun = None,
        at: PreviewAt = None,
    ) -> contracts.ProposalWithdrawResult:
        """Retire one open proposal that will never be activated."""
        return handlers.handle_playbill_withdraw_proposal(
            require_instance_id(instance_id),
            proposal_id,
            reason,
            reason_code=reason_code,
            dry_run=dry_run,
            at=at,
        )

    @_tool
    def cruxible_backlinks(
        instance_id: InstanceId = None,
        *,
        ref: Annotated[
            str | None,
            Field(
                description=(
                    "A Subject (kind/id): its notes and the sections its Claims cite; a "
                    "ClaimType or Procedure: the Documents that guide it."
                )
            ),
        ] = None,
        file: Annotated[
            str | None,
            Field(
                description=(
                    "A workspace file path or governed source_id; alone for all live Claims "
                    "citing that file/source, or with section for one workspace section."
                )
            ),
        ] = None,
        section: Annotated[
            list[str] | None, Field(description="The heading path, as a list.")
        ] = None,
        limit: Annotated[int, Field(ge=1, le=100)] = 25,
        cursor: Annotated[
            str | None, Field(description="next_cursor of the previous page.")
        ] = None,
        at: ReadAt = None,
    ) -> BacklinksResult:
        """Read every pointer into one target: notes, section citations, guidance."""
        return handlers.handle_playbill_backlinks(
            require_instance_id(instance_id),
            ref=ref,
            file=file,
            section=section,
            limit=limit,
            cursor=cursor,
            at=_read_at(at),
        )

    @_tool
    def cruxible_get(
        instance_id: InstanceId = None,
        *,
        ref: Annotated[
            str,
            Field(
                description=(
                    "Any reference: CLM-… (or prefix), kind/id[#field], "
                    "a predicate, ClaimType:/Document:/Procedure:/query:/"
                    "CaptureContract:<name>, Contract:/Capability:<name>[@N], "
                    "an artifact path, a proposal id or prefix, or an operational reference: "
                    "Line:<name> (or the Line identity digest next names), CAP-<12+ hex> or "
                    "Capture:<digest>, ResolutionContract:<name>, Mandate:<name>, or a "
                    "note's NOTE-<32 hex>."
                )
            ),
        ],
        detail: Literal[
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
            "proof_full",
            "proof-full",
            "body",
        ] = "summary",
        range: Annotated[
            ByteRange | SkipJsonSchema[None],
            Field(description='Byte range [start, end) of a Document body; detail="body" only.'),
        ] = None,
        at: ReadAt = None,
        evaluation_time: Annotated[
            str | SkipJsonSchema[None],
            Field(description="ISO-8601 instant verdicts are evaluated at; default now."),
        ] = None,
        limit: Annotated[
            int | SkipJsonSchema[None],
            Field(
                ge=1,
                le=GET_HISTORY_MAX_LIMIT,
                description="Rows per paged detail; default 20.",
            ),
        ] = None,
        cursor: Annotated[
            str | SkipJsonSchema[None],
            Field(description="next_cursor of the previous page."),
        ] = None,
        field: Annotated[
            str | SkipJsonSchema[None],
            Field(description='detail="history" on a Subject: only this field\'s events.'),
        ] = None,
    ) -> GetResult:
        """Read one governed thing by reference, values first."""
        return handlers.handle_playbill_get(
            require_instance_id(instance_id),
            ref=ref,
            detail=detail,
            range=range,
            at=_read_at(at),
            evaluation_time=evaluation_time,
            limit=limit,
            cursor=cursor,
            field=field,
        )

    @_tool
    def cruxible_write(
        instance_id: InstanceId = None,
        *,
        changes: Annotated[
            list[McpChange] | SkipJsonSchema[None],
            Field(
                description='Use {"created": label} in subject, value, or about.subjects.',
                json_schema_extra=bare_json_schema,
            ),
        ] = None,
        definitions: Annotated[
            list[McpWriteDefinition] | SkipJsonSchema[None],
            WithJsonSchema(
                {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {"kind": {"type": "string"}},
                        "required": ["kind"],
                    },
                }
            ),
            Field(json_schema_extra=bare_json_schema),
        ] = None,
        because: Annotated[str, Field(description="Rationale.")],
        docs: Annotated[
            list[McpDocOp] | SkipJsonSchema[None],
            Field(json_schema_extra=bare_json_schema),
        ] = None,
        subject: Annotated[
            str | SkipJsonSchema[None],
            Field(
                description="Default Subject (kind/id) for changes.",
                json_schema_extra=bare_json_schema,
            ),
        ] = None,
        dry_run: Annotated[bool, Field(description="Validate without committing.")] = False,
        accept: Annotated[
            WriteAccept,
            Field(description="if_allowed: accept if permitted; never: propose only."),
        ] = "if_allowed",
        at: Annotated[
            str | SkipJsonSchema[None],
            Field(description="Base coordinate; default head.", json_schema_extra=bare_json_schema),
        ] = None,
    ) -> WriteOutcome:
        """Write definitions, doc sections, and Claims together."""
        return handlers.handle_playbill_write(
            require_instance_id(instance_id),
            definitions=[item.root for item in definitions] if definitions else [],
            changes=_observed_rebinds(changes or []),
            docs=docs or [],
            because=because,
            subject=subject,
            dry_run=dry_run,
            accept=accept,
            at=at,
        )

    @_tool
    def cruxible_query(
        instance_id: InstanceId = None,
        *,
        kind: str | None = None,
        where: list[QueryFilter] | None = None,
        contains: str | None = None,
        select: list[str] | None = None,
        follow: list[QueryFollow] | None = None,
        order_by: list[str] | None = None,
        limit: Annotated[
            int, Field(ge=1, le=contracts.QUERY_MAX_LIMIT)
        ] = contracts.QUERY_DEFAULT_LIMIT,
        cursor: str | None = None,
        name: str | None = None,
        params: dict[str, str | int | bool | None] | None = None,
        status: list[QueryClaimStatus] | None = None,
        claims: bool = False,
        budgets: QueryBudgets | None = None,
        receipt: QueryReceiptDetail = "compact",
        at: ReadAt = None,
        evaluation_time: str | None = None,
    ) -> contracts.QueryResultRecord:
        """Query accepted state: rows of values with flags; pass next_cursor while truncated."""
        return handlers.handle_playbill_query(
            require_instance_id(instance_id),
            kind=kind,
            where=where,
            contains=contains,
            select=select,
            follow=follow,
            order_by=order_by,
            limit=limit,
            cursor=cursor,
            name=name,
            params=params,
            status=status,
            claims=claims,
            budgets=budgets,
            receipt=receipt,
            at=_read_at(at),
            evaluation_time=evaluation_time,
        )

    @_tool
    def cruxible_sql(
        instance_id: InstanceId = None,
        *,
        sql: Annotated[
            str,
            Field(
                min_length=1,
                max_length=contracts.SQL_MAX_QUERY_CHARS,
                description="Single read-only SELECT (or WITH ... SELECT) over logical views.",
            ),
        ],
        params: Annotated[
            list[str | int | float | bool | None] | None,
            Field(
                max_length=contracts.SQL_MAX_PARAMS,
                description="Positional scalar parameters bound to '?' placeholders.",
            ),
        ] = None,
        limit: Annotated[
            int, Field(ge=1, le=contracts.SQL_MAX_LIMIT)
        ] = contracts.SQL_DEFAULT_LIMIT,
        at: ReadAt = None,
        timeout_ms: Annotated[
            int, Field(ge=50, le=contracts.SQL_MAX_TIMEOUT_MS)
        ] = contracts.SQL_DEFAULT_TIMEOUT_MS,
    ) -> contracts.SqlReadResponse:
        """Run one bounded, CTE-safe read-only SQL query over accepted logical views."""
        return handlers.handle_playbill_sql(
            require_instance_id(instance_id),
            sql=sql,
            params=params,
            limit=limit,
            at=_read_at(at),
            timeout_ms=timeout_ms,
        )

    @_tool
    def cruxible_inbox_ack(
        instance_id: InstanceId = None, *, item_id: str
    ) -> contracts.InboxDispositionResult:
        """Acknowledge one inbox item: seen, and owed nothing further."""
        return handlers.handle_playbill_inbox_ack(require_instance_id(instance_id), item_id)

    @_tool
    def cruxible_inbox_dismiss(
        instance_id: InstanceId = None, *, item_id: str, reason: str
    ) -> contracts.InboxDispositionResult:
        """Dismiss one inbox item, recording why it needs nothing."""
        return handlers.handle_playbill_inbox_dismiss(
            require_instance_id(instance_id), item_id, reason
        )

    @_tool
    def cruxible_source_capture_landings(
        instance_id: InstanceId = None,
        *,
        source_id: str,
        limit: Annotated[int, Field(ge=1, le=500)] = 50,
        cursor: str | None = None,
    ) -> contracts.SourceCaptureLandings:
        return handlers.handle_playbill_source_capture_landings(
            require_instance_id(instance_id), source_id, limit=limit, cursor=cursor
        )

    @_tool
    def cruxible_next_claim(
        instance_id: InstanceId = None, *, item_id: str, ttl_seconds: int | None = None
    ) -> contracts.WorkLeaseResult:
        """Reserve a next item for this principal. TTL defaults to instance policy."""
        return handlers.handle_playbill_next_claim(
            require_instance_id(instance_id), item_id, ttl_seconds=ttl_seconds
        )

    @_tool
    def cruxible_next_renew(
        instance_id: InstanceId = None,
        *,
        item_id: str,
        ttl_seconds: int | None = None,
        lease_token: str | None = None,
    ) -> contracts.WorkLeaseResult:
        """Extend your active lease. Pass its token to guard against reacquisition."""
        return handlers.handle_playbill_next_renew(
            require_instance_id(instance_id),
            item_id,
            ttl_seconds=ttl_seconds,
            lease_token=lease_token,
        )

    @_tool
    def cruxible_next_release(
        instance_id: InstanceId = None,
        *,
        item_id: str,
        lease_token: str | None = None,
        force: bool = False,
    ) -> contracts.WorkLeaseResult:
        """Release a next item. Only ADMIN may force another holder off."""
        return handlers.handle_playbill_next_release(
            require_instance_id(instance_id), item_id, lease_token=lease_token, force=force
        )

    @_tool
    def cruxible_next(
        instance_id: InstanceId = None,
        *,
        ref: Annotated[
            str | None,
            Field(
                description=(
                    "Optional Subject ref (kind/id) or Claim ref (CLM-... or kind/id#field) "
                    "to narrow the queue and scan only files its live Claims cite."
                )
            ),
        ] = None,
        evaluation_time: str | None = None,
        access_profile: CoverageAccessProfile | None = None,
        expiring_within: Annotated[
            CanonicalDuration | None,
            Field(
                description=(
                    "Evidence-expiration lead window as {'microseconds': N}; defaults to 7 days."
                )
            ),
        ] = None,
        include_claimed: bool = False,
        since_result_digest: Annotated[
            str | None,
            Field(description="A prior result_digest; return only rows new since that queue."),
        ] = None,
        limit: Annotated[int | None, Field(ge=1, le=contracts.NEXT_MAX_LIMIT)] = None,
        cursor: str | None = None,
    ) -> contracts.NextResult:
        """Rank outstanding repair work with the exact next operation for each row."""
        return handlers.handle_playbill_next(
            require_instance_id(instance_id),
            ref=ref,
            evaluation_time=evaluation_time,
            access_profile=_dump(access_profile),
            expiring_within=_dump(expiring_within),
            since_result_digest=since_result_digest,
            include_claimed=include_claimed,
            limit=limit,
            cursor=cursor,
        )

    return registered
