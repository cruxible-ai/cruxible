"""MCP registrations for the public surface."""

from __future__ import annotations

import asyncio
from datetime import datetime
from functools import wraps
from typing import Annotated, Any, Callable, Literal

from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, ConfigDict, Field, JsonValue, RootModel, model_validator
from pydantic.json_schema import SkipJsonSchema, WithJsonSchema
from typing_extensions import TypeAliasType

from cruxible_client import contracts
from cruxible_client.authoring.links import GuidanceLinkOutcome
from cruxible_client.contracts._read_limits import PROPOSAL_REASON_CODE_HELP
from cruxible_client.contracts.attestations import AnyApprovalAttestation
from cruxible_client.contracts.authoring.inputs import AuthoringInput, ClaimInput
from cruxible_client.contracts.authoring.models import (
    BlockDetachResult,
    SnapshotSelectionObservation,
    WorkingSelectionObservation,
)
from cruxible_client.contracts.authoring_landing import AuthoringAccept
from cruxible_client.contracts.backlinks import BacklinksResult
from cruxible_client.contracts.builtin_claim_types import BuiltinClaimTypeName
from cruxible_client.contracts.capture_contract_inputs import CaptureContractInputRecord
from cruxible_client.contracts.capture_erasure import CaptureEraseRequest, CaptureEraseResult
from cruxible_client.contracts.capture_reads import CaptureRead, CaptureReadRequest
from cruxible_client.contracts.captures import CanonicalDuration
from cruxible_client.contracts.change_control import DryRun, PreviewAt
from cruxible_client.contracts.claim_attestations import ClaimAttestationAppendResult
from cruxible_client.contracts.compact_query import (
    QueryClaimStatus,
    QueryFilter,
    QueryFollow,
    QueryReceiptDetail,
)
from cruxible_client.contracts.declared_blocks import BlockRepinResult
from cruxible_client.contracts.doc_sections import HeadingText
from cruxible_client.contracts.documents import DocumentShell
from cruxible_client.contracts.duplicates import (
    DUPLICATES_AUDIT_DEFAULT_LIMIT,
    DUPLICATES_AUDIT_MAX_LIMIT,
    DuplicatesAuditResult,
)
from cruxible_client.contracts.file_catalog import FileCompilationBundle
from cruxible_client.contracts.get_reads import (
    GET_HISTORY_MAX_LIMIT,
    ByteRange,
    GetResult,
)
from cruxible_client.contracts.kits import (
    KitBuildRequest,
    KitBuildResult,
    KitBundle,
    KitChangeResult,
    KitRemoveRequest,
    KitStatus,
)
from cruxible_client.contracts.line_inbox import compact_inbox_list
from cruxible_client.contracts.procedures.bindings import (
    ProcedureBindings,
    ProcedureSecretBindings,
    normalize_procedure_secret_bindings,
)
from cruxible_client.contracts.provider_installation import (
    ProviderCatalog,
    ProviderInstallRequest,
    ProviderInstallResult,
    ProviderMoveRequest,
    ProviderMoveResult,
    ProviderRetireRequest,
    ProviderRetireResult,
)
from cruxible_client.contracts.query.definitions import QueryDefinitionSpec
from cruxible_client.contracts.query.grammar import QueryBudgets
from cruxible_client.contracts.refusal_receipts import ProposalReasonCode
from cruxible_client.contracts.runbooks import RunbookPreview, RunbookRunResult
from cruxible_client.contracts.types import PrincipalRecord
from cruxible_client.contracts.vocabulary_file import (
    VocabularyApplyResult,
    VocabularyExportResult,
    VocabularyPlan,
)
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
    WriteOutcome,
    WriteRetireReason,
    WriteRole,
    WriteValue,
    _omit_empty,
    bare_json_schema,
)
from cruxible_client.kits import compact_kit_change
from cruxible_core.claims.claim_type_inputs import ClaimTypeInputRecord
from cruxible_core.claims.claim_type_migrations import ClaimTypeMigrationRequest
from cruxible_core.coverage.adapter import WorkingSourceObservation
from cruxible_core.coverage.contracts import CoverageAccessProfile, CoverageCardBudget
from cruxible_core.coverage.indexes import CoverageScanBudget
from cruxible_core.mcp import handlers
from cruxible_core.mcp.results import (
    McpConsoleResult,
    McpInitResult,
    McpServerInfoResult,
    McpWhoAmIResult,
)
from cruxible_core.mcp.target import MCP_INSTANCE_ENV, require_instance_id
from cruxible_core.mcp.tool_prompts import tool_description
from cruxible_core.query.audit_calibration import (
    AUDIT_BUDGET_DEFAULT_MAX_BYTES,
    AUDIT_BUDGET_DEFAULT_MAX_ROWS,
    AUDIT_BUDGET_MAX_MAX_BYTES,
    AUDIT_BUDGET_MAX_MAX_ROWS,
    AUDIT_BUDGET_MIN_MAX_BYTES,
    AUDIT_BUDGET_MIN_MAX_ROWS,
)


class McpBlockQuery(BaseModel):
    """One QueryDefinition backing of a block, with its parameter bindings."""

    model_config = ConfigDict(extra="forbid")
    query: str = Field(min_length=1)
    params: dict[str, JsonValue] = Field(default_factory=dict)


class McpRootAlias(BaseModel):
    """One named workspace root used by file catalog compilation."""

    model_config = ConfigDict(extra="forbid")
    alias: str = Field(min_length=1)
    path: str = Field(min_length=1)


class McpSourceBinding(BaseModel):
    """One workspace path bound to a logical source, overriding the catalog."""

    model_config = ConfigDict(extra="forbid")
    path: str = Field(min_length=1)
    source: str = Field(
        min_length=1,
        description="The source as PLANE:IDENTITY: external:NAME or ledger:PATH.",
    )


class McpProcedureBindings(RootModel[ProcedureBindings]):
    """Provider choices keyed by the accepted Procedure's declared slot names."""


class McpProcedureSecretBindings(RootModel[ProcedureSecretBindings]):
    """Logical custody secret references keyed by Procedure slot, then secret slot."""

    @model_validator(mode="before")
    @classmethod
    def _normalize(cls, value: object) -> object:
        return normalize_procedure_secret_bindings(value)


def _root_aliases(rows: list[McpRootAlias] | None) -> dict[str, str] | None:
    if rows is None:
        return None
    result = {row.alias: row.path for row in rows}
    if len(result) != len(rows):
        raise ValueError("root_aliases names an alias more than once")
    return result


def _source_bindings(rows: list[McpSourceBinding] | None) -> dict[str, str] | None:
    if rows is None:
        return None
    result = {row.path: row.source for row in rows}
    if len(result) != len(rows):
        raise ValueError("bindings names a path more than once")
    return result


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
    def cruxible_provider_list(
        instance_id: InstanceId = None,
    ) -> ProviderCatalog:
        """List installed Providers, then the configured repository's packages, with operations."""
        return handlers.handle_playbill_provider_catalog(require_instance_id(instance_id))

    @_tool
    def cruxible_provider_install(
        instance_id: InstanceId = None,
        *,
        request: ProviderInstallRequest,
    ) -> ProviderInstallResult:
        """Install a provider package and register it; lands when policy needs no approval."""
        return handlers.handle_playbill_provider_install(require_instance_id(instance_id), request)

    @_tool
    def cruxible_provider_retire(
        instance_id: InstanceId = None,
        *,
        request: ProviderRetireRequest,
    ) -> ProviderRetireResult:
        """Retire an unpinned provider build, retaining its environment."""
        return handlers.handle_playbill_provider_retire(require_instance_id(instance_id), request)

    @_tool
    def cruxible_provider_move(
        instance_id: InstanceId = None,
        *,
        request: ProviderMoveRequest,
    ) -> ProviderMoveResult:
        """Move Lines to a provider build; preview every re-pin and automation it stops."""
        return handlers.handle_playbill_provider_move(require_instance_id(instance_id), request)

    @_tool
    def cruxible_kit_build(
        instance_id: InstanceId = None,
        *,
        request: KitBuildRequest,
        files: Annotated[
            list[str] | None,
            Field(
                description=(
                    "Plain files in this adapter's workspace (README.md, a reference page) "
                    "the release carries for its reader, listed in the manifest with sha256."
                )
            ),
        ] = None,
    ) -> KitBuildResult:
        """Export this instance's definitions under the owned prefixes as one kit release."""
        return handlers.handle_playbill_kit_build(
            require_instance_id(instance_id), request, files=tuple(files or ())
        )

    @_tool
    def cruxible_kit_status(
        instance_id: InstanceId = None,
        *,
        offline: Annotated[
            bool, Field(description="true: skip looking up newer releases in the registry.")
        ] = False,
    ) -> KitStatus:
        """List installed kits, paths edited since install, and newer releases."""
        return handlers.handle_playbill_kit_status(
            require_instance_id(instance_id), offline=offline
        )

    @_tool
    def cruxible_kit_add(
        instance_id: InstanceId = None,
        *,
        reference: Annotated[
            str | None,
            Field(
                description=(
                    "Kit dir (with cruxible-kit.json), OCI layout, or registry ref "
                    "(security, security:1.4.0, or ghcr.io/acme/kits/foo@sha256:...); "
                    "bare name pulls latest semver. Or give bundle."
                )
            ),
        ] = None,
        bundle: Annotated[
            KitBundle | None, Field(description="An inline kit bundle; or give reference.")
        ] = None,
        keep: Annotated[
            list[str] | None,
            Field(description="Definitions (KIND:NAME) to keep as this instance has them."),
        ] = None,
        keep_local_edits: Annotated[
            bool, Field(description="Keep every definition edited here since install.")
        ] = False,
        retire_dependents: Annotated[
            list[str] | None,
            Field(description="Dropped definitions to retire with their live dependents."),
        ] = None,
        keep_build: Annotated[
            list[str] | None,
            Field(description="Lines (Line:NAME) to keep on their current provider builds."),
        ] = None,
        allow_downgrade: bool = False,
        detail: Annotated[
            bool,
            Field(
                description=(
                    "true: list every path in plan, unchanged ones too (by default they "
                    "are counted in unchanged)."
                )
            ),
        ] = False,
        dry_run: DryRun = None,
        at: PreviewAt = None,
    ) -> KitChangeResult:
        """Install or upgrade a kit as one change set; it always proposes."""
        result = handlers.handle_playbill_kit_add(
            require_instance_id(instance_id),
            reference=reference,
            bundle=bundle,
            keep=keep or (),
            keep_local_edits=keep_local_edits,
            retire_dependents=retire_dependents or (),
            keep_build=keep_build or (),
            allow_downgrade=allow_downgrade,
            dry_run=dry_run,
            at=at,
        )
        return result if detail else compact_kit_change(result)

    @_tool
    def cruxible_kit_remove(
        instance_id: InstanceId = None,
        *,
        request: KitRemoveRequest,
    ) -> KitChangeResult:
        """Retire every artifact a kit installed: lands at once when the approval policy
        requires no approval, otherwise it stops at proposed (previews by default)."""
        return handlers.handle_playbill_kit_remove(require_instance_id(instance_id), request)

    @_tool
    def cruxible_body_store(
        instance_id: InstanceId = None, *, content_base64: str
    ) -> contracts.CasObjectResult:
        """Store inert exact body bytes."""
        return handlers.handle_playbill_store_body(require_instance_id(instance_id), content_base64)

    @_tool
    def cruxible_document_propose(
        instance_id: InstanceId = None,
        *,
        shell: DocumentShell,
        proposal_name: str,
        source_compilation_digest: str | None = None,
        dry_run: DryRun = None,
        at: PreviewAt = None,
        accept: AuthoringAccept = "if_allowed",
    ) -> contracts.ProposalInspection:
        """Propose a governed Document create or supersession; lands when allowed."""
        return handlers.handle_playbill_propose_document(
            require_instance_id(instance_id),
            shell.model_dump(mode="json"),
            proposal_name,
            source_compilation_digest,
            dry_run=dry_run,
            at=at,
            accept=accept,
        )

    @_tool
    def cruxible_proposal_review(
        instance_id: InstanceId = None,
        *,
        proposal_id: str,
        include_body: bool | None = None,
        item_reasons_after: str | None = None,
        item_reasons_limit: int | None = None,
        detail: bool = False,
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

        Page via changes_from/changes_limit (default 50, max 200) and
        definitions_from (*_next); groups=true adds grouped fields;
        include_changes/include_blast_radius=false trims lists; detail=true is full.
        """
        return handlers.handle_playbill_review(
            require_instance_id(instance_id),
            proposal_id,
            include_body=include_body,
            detail=detail,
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
    def cruxible_proposal_approve_prepare(
        instance_id: InstanceId = None,
        *,
        proposal_id: str,
        signer_id: str,
        include_body: bool = False,
    ) -> contracts.ApprovalChallenge:
        """Fetch the exact statement for a client-held signer."""
        return handlers.handle_playbill_prepare_approval(
            require_instance_id(instance_id),
            proposal_id,
            signer_id=signer_id,
            include_body=include_body,
        )

    @_tool
    def cruxible_proposal_approve_submit(
        instance_id: InstanceId = None,
        *,
        proposal_id: str,
        attestation: AnyApprovalAttestation,
        hold: Annotated[bool, Field(description=_HOLD_DESCRIPTION)] = False,
    ) -> contracts.ProposalApprovalResult:
        """Submit an approval; stale lowering origins return a fresh proposal to review."""
        return handlers.handle_playbill_submit_approval(
            require_instance_id(instance_id),
            proposal_id,
            attestation.model_dump(mode="json"),
            hold=hold,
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
    def cruxible_init(
        principal_id: Annotated[
            str | None,
            Field(description="Owner principal ID (default: your OS username)."),
        ] = None,
        *,
        reviewer_id: Annotated[
            str | None,
            Field(description="Optional reviewer principal ID (default 'reviewer' if required)."),
        ] = None,
        require_independent_approval: Annotated[
            bool,
            Field(description="Require independent approval and create a reviewer."),
        ] = False,
    ) -> McpInitResult:
        """Initialize this workspace folder; an initialized one reports its instance."""
        return handlers.handle_init(
            principal_id,
            reviewer_id=reviewer_id,
            require_independent_approval=require_independent_approval,
        )

    @_tool
    def cruxible_console(
        instance_id: InstanceId = None,
        *,
        stop: Annotated[bool, Field(description="Stop the running console.")] = False,
        no_open: Annotated[bool, Field(description="Start or check without opening a browser.")] = (
            False
        ),
    ) -> McpConsoleResult:
        """Open the read-only console in the user's browser; one listener per instance."""
        return handlers.handle_console(require_instance_id(instance_id), stop=stop, no_open=no_open)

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
    def cruxible_proposal_readmit(
        instance_id: InstanceId = None,
        *,
        proposal_id: str,
        dry_run: DryRun = None,
        at: PreviewAt = None,
    ) -> contracts.ProposalReadmitResult:
        """Recompile retained input at head; other origins readmit their exact bytes."""
        return handlers.handle_playbill_readmit_proposal(
            require_instance_id(instance_id), proposal_id, dry_run=dry_run, at=at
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
    def cruxible_proposal_reject(
        instance_id: InstanceId = None,
        *,
        proposal_id: str,
        reason: str,
        reason_code: Annotated[
            ProposalReasonCode | None, Field(description=PROPOSAL_REASON_CODE_HELP)
        ] = None,
        dry_run: DryRun = None,
        at: PreviewAt = None,
    ) -> contracts.ProposalRejectResult:
        """Reject one open proposal as its reviewer, recording why."""
        return handlers.handle_playbill_reject_proposal(
            require_instance_id(instance_id),
            proposal_id,
            reason,
            reason_code=reason_code,
            dry_run=dry_run,
            at=at,
        )

    @_tool
    def cruxible_capture_read(
        instance_id: InstanceId = None, *, request: CaptureReadRequest
    ) -> CaptureRead:
        """Read exact retained Capture evidence with a byte budget and body permission."""
        return handlers.handle_playbill_read_capture(require_instance_id(instance_id), request)

    @_tool
    def cruxible_capture_erase(
        instance_id: InstanceId = None,
        *,
        capture: Annotated[str, Field(description="A Capture digest or its CAP- handle.")],
        because: Annotated[
            str, Field(description="Why, recorded and shown; never repeat the erased bytes.")
        ],
        dry_run: DryRun = None,
        at: PreviewAt = None,
    ) -> CaptureEraseResult:
        """Erase one Capture's retained body (bytes gone, envelope and record kept)."""
        return handlers.handle_playbill_erase_capture(
            require_instance_id(instance_id),
            CaptureEraseRequest(capture_digest=capture, because=because, dry_run=dry_run, at=at),
        )

    @_tool
    def cruxible_files_check(
        instance_id: InstanceId = None,
        *,
        bundle: Annotated[
            FileCompilationBundle | None,
            Field(description="A compiled bundle to check as given; omit to compile the catalog."),
        ] = None,
        catalog_path: Annotated[
            str | None,
            Field(description="The portable catalog; omitted, the workspace's is discovered."),
        ] = None,
        repository_root: str = ".",
        local_catalog_path: str | None = None,
        root_aliases: list[McpRootAlias] | None = None,
    ) -> contracts.FileCheckResult:
        """Compare catalogued workspace files (or a bundle) with accepted state."""
        return handlers.handle_playbill_files_check(
            require_instance_id(instance_id),
            bundle=None if bundle is None else bundle.model_dump(mode="json"),
            catalog_path=catalog_path,
            repository_root=repository_root,
            local_catalog_path=local_catalog_path,
            root_aliases=_root_aliases(root_aliases),
        )

    @_tool
    def cruxible_files_propose(
        instance_id: InstanceId = None,
        *,
        file: Annotated[
            str, Field(description="The catalog file name or workspace path to propose.")
        ],
        proposal_name: str,
        catalog_path: Annotated[
            str | None,
            Field(description="The portable catalog; omitted, the workspace's is discovered."),
        ] = None,
        repository_root: str = ".",
        local_catalog_path: str | None = None,
        root_aliases: list[McpRootAlias] | None = None,
        dry_run: DryRun = None,
        at: PreviewAt = None,
        accept: AuthoringAccept = "if_allowed",
    ) -> contracts.ProposalInspection:
        """Propose one catalogued file as its Document; lands when allowed."""
        return handlers.handle_playbill_files_propose(
            require_instance_id(instance_id),
            file=file,
            proposal_name=proposal_name,
            catalog_path=catalog_path,
            repository_root=repository_root,
            local_catalog_path=local_catalog_path,
            root_aliases=_root_aliases(root_aliases),
            dry_run=dry_run,
            at=at,
            accept=accept,
        )

    @_tool
    def cruxible_compiler_upgrade(
        instance_id: InstanceId = None,
        *,
        target_compiler_digest: Annotated[
            str | None,
            Field(description="Target compiler digest; omit for the compiler the daemon runs."),
        ] = None,
        base: Annotated[
            contracts.AcceptedCoordinate | None,
            Field(description="Accepted coordinate to bind; omit for the current head."),
        ] = None,
        proposal_name: Annotated[
            str | None, Field(description="Omit for upgrade-to-<revision label>.")
        ] = None,
        dry_run: DryRun = None,
        at: PreviewAt = None,
    ) -> contracts.ProposalInspection:
        """Propose an admin-only compiler upgrade; review, approve and activate separately."""
        return handlers.handle_playbill_compiler_upgrade(
            require_instance_id(instance_id),
            target_compiler_digest,
            None if base is None else base.model_dump(mode="json"),
            proposal_name,
            dry_run=dry_run,
            at=at,
        )

    @_tool
    def cruxible_principal_propose(
        instance_id: InstanceId = None,
        *,
        principal: PrincipalRecord,
        proposal_name: str,
        dry_run: DryRun = None,
        at: PreviewAt = None,
    ) -> contracts.ProposalInspection:
        """Propose principal registration, rotation, revocation, or recovery."""
        return handlers.handle_playbill_propose_principal_change(
            require_instance_id(instance_id),
            principal.model_dump(mode="json"),
            proposal_name,
            dry_run=dry_run,
            at=at,
        )

    @_tool
    def cruxible_capture_contract_propose(
        instance_id: InstanceId = None,
        *,
        input: CaptureContractInputRecord,
        proposal_name: str,
        dry_run: DryRun = None,
        at: PreviewAt = None,
        accept: AuthoringAccept = "if_allowed",
    ) -> contracts.ProposalInspection:
        """Propose a CaptureContract: name and shape, optional policy or budget; edits merge."""
        return handlers.handle_playbill_propose_capture_contract(
            require_instance_id(instance_id),
            input.model_dump(mode="json", exclude_unset=True),
            proposal_name,
            dry_run=dry_run,
            at=at,
            accept=accept,
        )

    @_tool
    def cruxible_claim_type_propose(
        instance_id: InstanceId = None,
        *,
        input: ClaimTypeInputRecord | None = None,
        builtin: BuiltinClaimTypeName | None = None,
        proposal_name: str,
        dry_run: DryRun = None,
        at: PreviewAt = None,
        accept: AuthoringAccept = "if_allowed",
    ) -> contracts.ClaimTypeInputProposalResult:
        """Propose one governed ClaimType, or adopt a builtin by name; lands when allowed."""
        if (input is None) == (builtin is None):
            raise ValueError("pass exactly one of input or builtin")
        if builtin is not None:
            return handlers.handle_playbill_adopt_builtin_claim_type(
                require_instance_id(instance_id),
                builtin,
                proposal_name,
                dry_run=dry_run,
                at=at,
                accept=accept,
            )
        assert input is not None
        return handlers.handle_playbill_propose_claim_type(
            require_instance_id(instance_id),
            input.model_dump(mode="json"),
            proposal_name,
            dry_run=dry_run,
            at=at,
            accept=accept,
        )

    @_tool
    def cruxible_claim_type_migrate(
        instance_id: InstanceId = None,
        *,
        request: ClaimTypeMigrationRequest,
    ) -> contracts.ClaimTypeMigrationResponse:
        """Propose one ClaimType successor and its dependent dispositions atomically."""
        return handlers.handle_playbill_migrate_claim_type(
            require_instance_id(instance_id), request.model_dump(mode="json")
        )

    @_tool
    def cruxible_claim_attest(
        instance_id: InstanceId = None,
        *,
        claim_id: Annotated[
            str,
            Field(description="kind/id#field or CLM-…"),
        ],
        stance: Literal["support", "contradict", "unsure"],
        because: Annotated[
            str | None,
            Field(description="Your own words; cited as a self-source Capture."),
        ] = None,
        evidence: Annotated[
            _EvidenceUnion | None,
            Field(
                description=(
                    "One write evidence option: self, section (own_words), file "
                    "(PATH#ANCHOR), capture (CAP-…/sha256) or contract. Omit both this "
                    "and because to attest the Claim's own evidence."
                )
            ),
        ] = None,
        valid_until: datetime | None = None,
    ) -> ClaimAttestationAppendResult:
        """Sign that the caller examined this exact Claim, then append it (never a proposal).

        ``unsure`` holds the Claim's contested ``next`` rows until what was examined
        changes; a hold on stale or uncovered evidence lapses at ``valid_until``,
        else after the ClaimType's ``unsure_hold_for`` (default 30 days).
        """

        return handlers.handle_playbill_claim_attest(
            require_instance_id(instance_id),
            claim_id,
            stance,
            because=because,
            evidence=None if evidence is None else _dump(evidence),
            valid_until=valid_until,
        )

    @_tool
    def cruxible_authoring_example(
        name: contracts.AuthoringExampleName,
        claim_id: str | None = None,
        capture_digest: str | None = None,
    ) -> contracts.AuthoringExampleResult:
        """Return one model-constructed input template with no daemon call."""
        return handlers.handle_playbill_authoring_example(
            name,
            claim_id=claim_id,
            capture_digest=capture_digest,
        )

    @_tool
    def cruxible_authoring_get(
        instance_id: InstanceId = None,
        *,
        intent_id: str,
    ) -> contracts.AuthoringIntentViewRecord:
        """Read one actor-scoped authoring intent."""
        return handlers.handle_playbill_authoring_get(require_instance_id(instance_id), intent_id)

    @_tool
    def cruxible_authoring_list(
        instance_id: InstanceId = None,
    ) -> contracts.AuthoringIntentListRecord:
        """List the authenticated writer's pending intents."""
        return handlers.handle_playbill_authoring_list(require_instance_id(instance_id))

    @_tool
    def cruxible_authoring_compile(
        instance_id: InstanceId = None,
        *,
        payload: AuthoringInput,
        intent_id: str | None = None,
    ) -> contracts.AuthoringPreflightResult:
        """Create or update an intent and return its complete preflight."""
        return handlers.handle_playbill_authoring_compile(
            require_instance_id(instance_id),
            payload.model_dump(mode="json"),
            intent_id=intent_id,
        )

    @_tool
    def cruxible_authoring_bind(
        instance_id: InstanceId = None,
        *,
        source_path: str,
        anchor: str,
        payload: ClaimInput,
        window_lines: int | None = None,
        occurrence: Annotated[
            int | None,
            Field(ge=1, description="The 1-based anchor occurrence when it is not unique."),
        ] = None,
    ) -> contracts.AuthoringPreflightResult:
        """Bind one exact workspace anchor as evidence and compile the Claim it observes."""
        return handlers.handle_playbill_authoring_bind(
            require_instance_id(instance_id),
            source_path=source_path,
            anchor=anchor,
            payload=payload,
            window_lines=window_lines,
            occurrence=occurrence,
        )

    @_tool
    def cruxible_authoring_preflight(
        instance_id: InstanceId = None,
        *,
        intent_id: str,
    ) -> contracts.AuthoringPreflightResult:
        """Recompute one intent's complete binding preflight."""
        return handlers.handle_playbill_authoring_preflight(
            require_instance_id(instance_id), intent_id
        )

    @_tool
    def cruxible_authoring_submit(
        instance_id: InstanceId = None,
        *,
        payload: AuthoringInput | None = None,
        intent_id: str | None = None,
        accept: AuthoringAccept = "if_allowed",
    ) -> contracts.AuthoringSubmitResultRecord:
        """Compile and submit a payload in one call, or submit a staged intent by ID.

        With both, the payload replaces that staged intent's payload first. A
        refused preflight returns the unsubmitted intent with its diagnostics.
        Lands when policy and caller allow; accept="never" keeps the proposal.
        Idempotent: resubmitting an accepted intent reports its coordinate.
        """
        return handlers.handle_playbill_authoring_submit(
            require_instance_id(instance_id),
            payload=None if payload is None else payload.model_dump(mode="json"),
            intent_id=intent_id,
            accept=accept,
        )

    @_tool
    def cruxible_authoring_submit_file(
        instance_id: InstanceId = None,
        *,
        path: Annotated[str, Field(description="Workspace-relative YAML or JSON file.")],
        accept: AuthoringAccept = "if_allowed",
    ) -> contracts.AuthoringSubmitResultRecord:
        """Submit one authoring input file; accept="never" keeps the proposal."""
        return handlers.handle_playbill_authoring_submit_file(
            require_instance_id(instance_id), path, accept=accept
        )

    @_tool
    def cruxible_authoring_status(
        instance_id: InstanceId = None,
        *,
        intent_id: str,
    ) -> contracts.CandidateStatusRecord:
        """Read exactly what separates an intent from acceptance."""
        return handlers.handle_playbill_authoring_status(
            require_instance_id(instance_id), intent_id
        )

    @_tool
    def cruxible_block_repin(
        instance_id: InstanceId = None,
        *,
        block: Annotated[str, Field(description="The block id in its marker.")],
        file: Annotated[
            str, Field(description="The page: its workspace path or its file catalog name.")
        ],
        claims: Annotated[
            list[str] | None, Field(description="Claim backings; omitted keeps the block's.")
        ] = None,
        queries: Annotated[
            list[McpBlockQuery] | None,
            Field(description="QueryDefinition backings; omitted keeps the block's."),
        ] = None,
        artifacts: Annotated[
            list[str] | None,
            Field(description="Subject or ClaimType identities; omitted keeps the block's."),
        ] = None,
        currency_policy: Literal["warn", "require_current"] | None = None,
        backing_digest: Annotated[
            str | None,
            Field(description="The successor digest an ambiguity refusal named, alone."),
        ] = None,
        render: Annotated[
            bool,
            Field(description="true: write the body as a table or list from its one query."),
        ] = False,
        dry_run: Annotated[
            bool | None, Field(description="true: compute the stamp and write nothing.")
        ] = None,
    ) -> BlockRepinResult:
        """Stamp (or restamp) one projection block; this adapter computes the stamp."""
        return handlers.handle_playbill_block_repin(
            require_instance_id(instance_id),
            block=block,
            file=file,
            claims=claims,
            queries=None
            if queries is None
            else [(item.query, dict(item.params)) for item in queries],
            artifacts=artifacts,
            currency_policy=currency_policy,
            backing_digest=backing_digest,
            render=render,
            dry_run=dry_run,
        )

    @_tool
    def cruxible_block_sync(
        instance_id: InstanceId = None,
        *,
        files: Annotated[
            list[str] | None, Field(description="Pages to check, workspace-relative.")
        ] = None,
        all_files: Annotated[
            bool, Field(description="Check every page the file catalog names.")
        ] = False,
    ) -> contracts.BlockSyncResult:
        """Check each block's backings against the instance; reads only, edits no page."""
        return handlers.handle_playbill_block_sync(
            require_instance_id(instance_id),
            files=files or (),
            all_files=all_files,
        )

    @_tool
    def cruxible_block_detach(
        instance_id: InstanceId = None,
        *,
        files: Annotated[
            list[str],
            Field(
                min_length=1,
                description="Pages whose retired blocks lose their markers, body kept.",
            ),
        ],
        dry_run: DryRun = None,
        at: PreviewAt = None,
    ) -> BlockDetachResult:
        """Remove retired blocks' markers from pages (bodies kept); dry_run edits nothing."""
        return handlers.handle_playbill_block_detach(
            require_instance_id(instance_id), files=files, dry_run=dry_run, at=at
        )

    @_tool
    def cruxible_block_depublish(
        instance_id: InstanceId = None,
        *,
        file_id: Annotated[
            str,
            Field(
                description=(
                    "The stored projection file identity; the file and catalog entry "
                    "need not still exist."
                ),
            ),
        ],
        block_id: str,
        dry_run: DryRun = None,
        at: PreviewAt = None,
    ) -> contracts.BlockDepublishResult:
        """Release the publication registration that demands one page block."""
        return handlers.handle_playbill_block_depublish(
            require_instance_id(instance_id), file_id, block_id, dry_run=dry_run, at=at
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
    def cruxible_set(
        instance_id: InstanceId = None,
        *,
        subject: Annotated[str, Field(description="The Subject as kind/id.")],
        field: Annotated[
            str,
            Field(description="A field of the Subject's kind, as orient names it."),
        ],
        value: Annotated[
            WriteValue,
            Field(
                description=(
                    "The value: an enum member, text, number or boolean; a Subject as kind/id "
                    "for a Subject-valued field; bounded text for a string field; "
                    '{"none": null} when the field holds nothing.'
                )
            ),
        ],
        because: Annotated[str, Field(description="Why; also the default evidence.")],
        evidence: Annotated[
            _EvidenceUnion | SkipJsonSchema[None],
            Field(
                description=(
                    "Default: self evidence from because; otherwise cite a Capture, "
                    "CaptureContract, snapshot, or workspace file."
                )
            ),
        ] = None,
        role: Annotated[
            WriteRole | SkipJsonSchema[None],
            Field(description="Only when the field permits more than one role."),
        ] = None,
        contend: Annotated[
            bool,
            Field(description="Contest the live value instead of replacing it."),
        ] = False,
        expect: Annotated[
            ExpectedValue | SkipJsonSchema[None],
            Field(
                description=(
                    "Compare-and-set: the value you read (a list for several, [] for none); "
                    "refuses slot_changed, showing the value, if the field holds another."
                )
            ),
        ] = None,
        based_on: Annotated[
            list[str] | SkipJsonSchema[None],
            Field(description="CLM-… or kind/id#field it rests on."),
        ] = None,
        dry_run: Annotated[
            bool, Field(description="Run every check up to the commit; write nothing.")
        ] = False,
        accept: Annotated[
            WriteAccept,
            Field(description="if_allowed: accept now when policy lets you; never: propose only."),
        ] = "if_allowed",
        at: Annotated[
            str | SkipJsonSchema[None],
            Field(
                description=(
                    "The coordinate you read at (git oid or 12+ hex prefix); the set refuses "
                    "if the field changed since. Default: current head."
                )
            ),
        ] = None,
    ) -> WriteOutcome:
        """Put one value in one field of one Subject, replacing the live value."""
        return handlers.handle_playbill_set(
            require_instance_id(instance_id),
            subject=subject,
            field=field,
            value=value,
            because=because,
            evidence=evidence,
            role=role,
            contend=contend,
            expect=expect,
            based_on=based_on,
            dry_run=dry_run,
            accept=accept,
            at=at,
        )

    @_tool
    def cruxible_retire(
        instance_id: InstanceId = None,
        *,
        target: Annotated[
            str | SlotRef,
            Field(description='kind/id#field, CLM-…, kind/id, or {"subject","field"} (+"value").'),
        ],
        because: Annotated[str, Field(description="Why it ends.")],
        with_claims: Annotated[
            bool, Field(description="A Subject target: also retire its live Claims.")
        ] = False,
        reason: Annotated[
            WriteRetireReason,
            Field(
                description=("was-rescinded (withdrawn), was-wrong (it was false), or superseded.")
            ),
        ] = "was-rescinded",
        expect: Annotated[
            ExpectedValue | SkipJsonSchema[None],
            Field(
                description=("Compare-and-set: the live value(s), [] for none; else slot_changed.")
            ),
        ] = None,
        dry_run: Annotated[bool, Field(description="Check everything; write nothing.")] = False,
        accept: Annotated[
            WriteAccept,
            Field(description="if_allowed: accept when policy lets you; never: propose."),
        ] = "if_allowed",
        at: Annotated[
            str | SkipJsonSchema[None],
            Field(description="The coordinate you read at."),
        ] = None,
    ) -> WriteOutcome:
        """End one live Claim, and what depends on it, or a Subject, in one change set."""
        return handlers.handle_playbill_retire(
            require_instance_id(instance_id),
            target=target,
            because=because,
            with_claims=with_claims,
            reason=reason,
            expect=expect,
            dry_run=dry_run,
            accept=accept,
            at=at,
        )

    @_tool
    def cruxible_write(
        instance_id: InstanceId = None,
        *,
        changes: Annotated[
            list[McpChange] | SkipJsonSchema[None],
            Field(description='Use {"created": label} in subject, value, or about.subjects.'),
        ] = None,
        because: Annotated[str, Field(description="Rationale.")],
        docs: list[McpDocOp] | SkipJsonSchema[None] = None,
        subject: Annotated[
            str | SkipJsonSchema[None],
            Field(description="Default Subject (kind/id) for changes."),
        ] = None,
        dry_run: Annotated[bool, Field(description="Validate without committing.")] = False,
        accept: Annotated[
            WriteAccept,
            Field(description="if_allowed: accept if permitted; never: propose only."),
        ] = "if_allowed",
        at: Annotated[
            str | SkipJsonSchema[None],
            Field(description="Base coordinate; default head."),
        ] = None,
    ) -> WriteOutcome:
        """Write doc sections and Claims together. Cite prose with kind=section evidence."""
        return handlers.handle_playbill_write(
            require_instance_id(instance_id),
            changes=_observed_rebinds(changes or []),
            docs=docs or [],
            because=because,
            subject=subject,
            dry_run=dry_run,
            accept=accept,
            at=at,
        )

    @_tool
    def cruxible_link(
        instance_id: InstanceId = None,
        *,
        source: Annotated[
            str,
            Field(
                description=(
                    "FILE#Heading/Path with about (a section's note); FILE with guides "
                    "(a registered page). FILE is a path or a catalog name."
                )
            ),
        ],
        about: Annotated[
            list[str] | SkipJsonSchema[None],
            Field(description="Subjects (kind/id) the section is about."),
        ] = None,
        guides: Annotated[
            list[str] | SkipJsonSchema[None],
            Field(description="ClaimType:NAME or Procedure:NAME the page is review guidance of."),
        ] = None,
        unlink: Annotated[bool, Field(description="Remove the named links.")] = False,
        because: Annotated[
            str | SkipJsonSchema[None], Field(description="With about: why the note is linked.")
        ] = None,
        proposal_name: Annotated[
            str | SkipJsonSchema[None],
            Field(description="With guides: the Document proposal's name."),
        ] = None,
        dry_run: Annotated[
            bool, Field(description="Run every check up to the commit; write nothing.")
        ] = False,
        accept: Annotated[
            WriteAccept,
            Field(description="if_allowed: accept now when policy lets you; never: propose only."),
        ] = "if_allowed",
        at: Annotated[
            str | SkipJsonSchema[None],
            Field(description="The coordinate you read at; default: head."),
        ] = None,
    ) -> WriteOutcome | GuidanceLinkOutcome:
        """Link a section about Subjects (a note), or a registered page as guidance."""
        return handlers.handle_playbill_link(
            require_instance_id(instance_id),
            source=source,
            about=about or (),
            guides=guides or (),
            unlink=unlink,
            because=because,
            proposal_name=proposal_name,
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
    def cruxible_query_spec(
        instance_id: InstanceId = None,
        *,
        spec: QueryDefinitionSpec,
        limit: Annotated[
            int, Field(ge=1, le=contracts.QUERY_MAX_LIMIT)
        ] = contracts.QUERY_DEFAULT_LIMIT,
        cursor: str | None = None,
        at: ReadAt = None,
        evaluation_time: str | None = None,
    ) -> contracts.QueryResultRecord:
        """Run one full QueryDefinition spec inline: the query verb's rows, flags and paging."""
        return handlers.handle_playbill_query_spec(
            require_instance_id(instance_id),
            spec=spec,
            limit=limit,
            cursor=cursor,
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
    def cruxible_procedure_run(
        instance_id: InstanceId = None,
        *,
        name: str,
        input: Annotated[
            JsonValue,
            Field(
                description="The Procedure's input; checked against its accepted input contract."
            ),
        ],
        parameters: Annotated[
            JsonValue,
            Field(
                description=(
                    "The Procedure's parameter values (an object), over its "
                    "parameter_defaults; checked against its params Contract."
                )
            ),
        ] = None,
        bindings: McpProcedureBindings | None = None,
        secrets: McpProcedureSecretBindings | None = None,
        evaluation_time: str | None = None,
        at: contracts.AcceptedCoordinate | None = None,
        resolution_contract: contracts.ResolutionContractReference | None = None,
        trigger_event: contracts.TriggerEventReference | None = None,
    ) -> contracts.ProcedureRunState:
        """Run one accepted Procedure deterministically."""
        return handlers.handle_playbill_procedure_run(
            require_instance_id(instance_id),
            name,
            evaluation_time=evaluation_time,
            resolution_contract=resolution_contract,
            trigger_event=trigger_event,
            at=_dump(at),
            input=input,
            parameters=parameters,
            bindings=None if bindings is None else bindings.root,
            secrets=None if secrets is None else secrets.root,
        )

    @_tool
    def cruxible_procedure_measure(
        instance_id: InstanceId = None,
        *,
        name: str,
        request: contracts.ProcedureMeasureRequest,
    ) -> contracts.ProcedureMeasureResult:
        """Evaluate due Procedure measurements from real evidence and credit one run."""
        return handlers.handle_playbill_procedure_measure(
            require_instance_id(instance_id), name, request
        )

    @_tool
    def cruxible_procedure_dispose(
        instance_id: InstanceId = None,
        *,
        name: str,
        request: contracts.ProcedureResolutionDispositionRequest,
    ) -> contracts.ProcedureResolutionDispositionResult:
        """Record your upheld/overturned judgment and reason on a measurement resolution.

        Find resolution_id in procedure readings or get Procedure:NAME. Core
        records your judgment; overturn reopens the latest answer's contract.
        """
        return handlers.handle_playbill_procedure_dispose(
            require_instance_id(instance_id), name, request
        )

    @_tool
    def cruxible_procedure_readings(
        instance_id: InstanceId = None,
        *,
        name: str,
        request: contracts.ProcedureReadingsRequest,
    ) -> contracts.ProcedureReadingsResult:
        """Inspect measurement standing and retained exact-grain readings."""
        return handlers.handle_playbill_procedure_readings(
            require_instance_id(instance_id), name, request
        )

    @_tool
    def cruxible_line_enable(
        instance_id: InstanceId = None,
        *,
        line: str,
        dry_run: DryRun = None,
        at: PreviewAt = None,
    ) -> contracts.LineEnablement:
        """Enable a Line forward-only; the daemon admits what it matches under your credential."""
        return handlers.handle_playbill_line_enable(
            require_instance_id(instance_id), line, dry_run=dry_run, at=at
        )

    @_tool
    def cruxible_line_disable(
        instance_id: InstanceId = None,
        *,
        line: str,
        dry_run: DryRun = None,
        at: PreviewAt = None,
    ) -> contracts.LineEnablement:
        """Stop a Line admitting work on its own; admitted runs are not cancelled."""
        return handlers.handle_playbill_line_disable(
            require_instance_id(instance_id), line, dry_run=dry_run, at=at
        )

    @_tool
    def cruxible_line_evaluate(
        instance_id: InstanceId = None, *, line: str, request: contracts.LineEvaluateRequest
    ) -> contracts.LineEvaluateResult:
        """Evaluate a Line's Triggers over a range into pending work; never execute.

        ``request.dry_run`` only reports what the range makes eligible (a read).
        """
        return handlers.handle_playbill_line_evaluate(
            require_instance_id(instance_id), line, request
        )

    @_tool
    def cruxible_line_dispatch(
        instance_id: InstanceId = None, *, line: str, request: contracts.LineDispatchRequest
    ) -> contracts.LineDispatchResult:
        """Execute retained pending occurrences using the current authenticated actor."""
        return handlers.handle_playbill_line_dispatch(
            require_instance_id(instance_id), line, request
        )

    @_tool
    def cruxible_inbox_list(
        instance_id: InstanceId = None,
        *,
        line: str | None = None,
        status: contracts.InboxItemStatus | None = None,
        limit: Annotated[
            int, Field(ge=1, le=contracts.INBOX_LIST_MAX_LIMIT)
        ] = contracts.INBOX_LIST_DEFAULT_LIMIT,
        cursor: str | None = None,
    ) -> contracts.InboxRows:
        """List one page of Line inbox items as compact rows (id, Line, kind, title,
        status, seen count); cruxible_inbox_get reads one whole. Pass next_cursor
        back while truncated."""
        return compact_inbox_list(
            handlers.handle_playbill_inbox_list(
                require_instance_id(instance_id),
                line=line,
                status=status,
                limit=limit,
                cursor=cursor,
            )
        )

    @_tool
    def cruxible_inbox_get(instance_id: InstanceId = None, *, item_id: str) -> contracts.InboxItem:
        """Read one inbox item whole: envelope, payload as posted, and its latest dispositions."""
        return handlers.handle_playbill_inbox_get(require_instance_id(instance_id), item_id)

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
    def cruxible_inbox_link(
        instance_id: InstanceId = None, *, item_id: str, target: contracts.InboxLinkTarget
    ) -> contracts.InboxDispositionResult:
        """Link one inbox item to the proposal or Subject that records your judgment of it."""
        return handlers.handle_playbill_inbox_link(
            require_instance_id(instance_id), item_id, target
        )

    @_tool
    def cruxible_line_run(
        instance_id: InstanceId = None,
        *,
        line: str,
        event: contracts.TriggerEventReference | None = None,
        repeat: bool = False,
        evaluation_time: str | None = None,
        occurrence_id: str | None = None,
        resolution_contract: contracts.ResolutionContractReference | None = None,
        parameters: Annotated[
            JsonValue,
            Field(
                description=(
                    "Parameter values (an object) over the Line's, for this run only; checked "
                    "against the Procedure's params Contract. A run on other parameters runs "
                    "without the Line's mandate: it may propose, never settle."
                )
            ),
        ] = None,
    ) -> contracts.ProcedureRunState:
        """Run an accepted Line once now, as a manual occurrence; never a Trigger's.

        ``event`` is the event input for a Line whose Procedure takes one;
        ``repeat`` runs an event its Triggers already admitted again.
        ``occurrence_id`` asserts this admission, including its daemon instant;
        use line_dispatch to select a retained pending occurrence.
        ``parameters`` override the Line's for this run only (checked against
        the Procedure's params Contract); a run on other parameters runs
        without the Line's mandate, so it may propose but never settle.
        """
        return handlers.handle_playbill_line_run(
            require_instance_id(instance_id),
            line,
            occurrence_id=occurrence_id,
            evaluation_time=evaluation_time,
            resolution_contract=resolution_contract,
            event=event,
            repeat=repeat,
            parameters=parameters,
        )

    @_tool
    def cruxible_runbook_run(instance_id: InstanceId = None, *, runbook: str) -> RunbookRunResult:
        """Run an accepted Runbook now: its steps in order, each Line as your manual run.

        The run stops at the first step that fails or sends writes to review
        (a proposal); later steps report not_run. Preview it first with
        cruxible_runbook_preview.
        """
        return handlers.handle_playbill_runbook_run(require_instance_id(instance_id), runbook)

    @_tool
    def cruxible_runbook_preview(instance_id: InstanceId = None, *, runbook: str) -> RunbookPreview:
        """What each step of a Runbook can read, write, call, settle, propose and set off.

        Composed from accepted definitions only: nothing runs and no outcome is
        predicted. order_problems names reads of what only a later step, or no
        Line, writes. Each step's inputs name what its run needs from outside:
        the workspace file (path, parameter, description, format, limits, and
        whether it is there now), glob, fetch URL or triggering Capture.
        """
        return handlers.handle_playbill_runbook_preview(require_instance_id(instance_id), runbook)

    @_tool
    def cruxible_prediction_list(
        instance_id: InstanceId = None,
        *,
        claim: str,
    ) -> contracts.ResolutionContractsResult:
        """List the accepted predictions that test one Claim, by Claim ID.

        The daemon resolves the Claim's current accepted version and returns the
        accepted resolution contracts whose hypothesis is that exact version.
        Pending predictions and settlement outcomes are read with ``cruxible_get``
        (``ResolutionContract:<name>``) and ``cruxible_next``.
        """
        return handlers.handle_playbill_prediction_list(
            require_instance_id(instance_id),
            contracts.ResolutionContractsRequest(hypothesis=claim),
        )

    @_tool
    def cruxible_prediction_propose(
        instance_id: InstanceId = None,
        *,
        request: contracts.PredictRequest,
    ) -> contracts.PredictResult:
        """Propose a governed test of an accepted Claim, named by Claim ID in the hypothesis."""
        return handlers.handle_playbill_predict(require_instance_id(instance_id), request)

    @_tool
    def cruxible_prediction_settle(
        instance_id: InstanceId = None,
        *,
        prediction_id: str,
        observation: str,
    ) -> contracts.SettleResult:
        """Settle one prediction from the Claim ID of an accepted observation.

        ``prediction_id`` is the contract name or the RSC-... window id ``next``
        names; ``observation`` is the settling Claim's ID. Advanced typed
        settlement remains available through the SDK and HTTP.
        """
        return handlers.handle_playbill_settle_prediction(
            require_instance_id(instance_id),
            prediction_id,
            contracts.SettleRequest(observation=observation),
        )

    @_tool
    def cruxible_next(
        instance_id: InstanceId = None,
        *,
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
            evaluation_time=evaluation_time,
            access_profile=_dump(access_profile),
            expiring_within=_dump(expiring_within),
            since_result_digest=since_result_digest,
            limit=limit,
            cursor=cursor,
        )

    @_tool
    def cruxible_since(
        instance_id: InstanceId = None,
        *,
        generation: int,
        at: contracts.AcceptedCoordinate | None = None,
        access_profile: CoverageAccessProfile | None = None,
        max_rows: Annotated[int, Field(ge=1, le=1000)] = 100,
        max_bytes: Annotated[int, Field(ge=1, le=1_048_576)] = 65_536,
        cursor: contracts.SinceCursor | None = None,
    ) -> contracts.SinceResult:
        """Read accepted ChangeSet members after one generation."""
        return handlers.handle_playbill_since(
            require_instance_id(instance_id),
            generation=generation,
            at=_dump(at),
            access_profile=_dump(access_profile),
            max_rows=max_rows,
            max_bytes=max_bytes,
            cursor=_dump(cursor),
        )

    @_tool
    def cruxible_duplicates(
        instance_id: InstanceId = None,
        *,
        kind: str,
        limit: Annotated[
            int, Field(ge=1, le=DUPLICATES_AUDIT_MAX_LIMIT)
        ] = DUPLICATES_AUDIT_DEFAULT_LIMIT,
        cursor: str | None = None,
    ) -> DuplicatesAuditResult:
        """List possible duplicates of one kind for you to resolve; a pure, bounded read.

        Pass next_cursor back while the result is truncated.
        """
        return handlers.handle_playbill_duplicates(
            require_instance_id(instance_id), kind=kind, limit=limit, cursor=cursor
        )

    @_tool
    def cruxible_audit(
        instance_id: InstanceId = None,
        *,
        evaluation_time: str,
        access_profile: CoverageAccessProfile | None = None,
        claim_type_identities: list[str] | None = None,
        subject_kinds: list[str] | None = None,
        max_rows: Annotated[
            int,
            Field(ge=AUDIT_BUDGET_MIN_MAX_ROWS, le=AUDIT_BUDGET_MAX_MAX_ROWS),
        ] = AUDIT_BUDGET_DEFAULT_MAX_ROWS,
        max_bytes: Annotated[
            int,
            Field(ge=AUDIT_BUDGET_MIN_MAX_BYTES, le=AUDIT_BUDGET_MAX_MAX_BYTES),
        ] = AUDIT_BUDGET_DEFAULT_MAX_BYTES,
        cursor: contracts.AuditCursor | None = None,
    ) -> contracts.AuditResult:
        """Read ranked Claim verification work and record completed coverage."""
        return handlers.handle_playbill_audit(
            require_instance_id(instance_id),
            evaluation_time=evaluation_time,
            access_profile=_dump(access_profile),
            claim_type_identities=claim_type_identities or [],
            subject_kinds=subject_kinds or [],
            max_rows=max_rows,
            max_bytes=max_bytes,
            cursor=_dump(cursor),
        )

    @_tool
    def cruxible_coverage_resolve(
        instance_id: InstanceId = None,
        *,
        observations: Annotated[
            list[WorkingSourceObservation] | None,
            Field(description="Working-source observations you built; omit to select files."),
        ] = None,
        bindings: Annotated[
            list[McpSourceBinding] | None,
            Field(
                description=(
                    "Bindings overriding the file catalog, path by path; the adapter reads "
                    "the selected workspace files (files, ranges, grep_results, or "
                    "whole_working_set)."
                )
            ),
        ] = None,
        files: list[str] | None = None,
        ranges: list[str] | None = None,
        grep_results: Annotated[
            str | None,
            Field(
                description=(
                    "Grep output (path:line:text lines) selecting the ranges to cover, "
                    "passed inline."
                )
            ),
        ] = None,
        whole_working_set: Annotated[
            bool, Field(description="Cover every bound workspace file.")
        ] = False,
        budget: CoverageCardBudget | None = None,
        scan_budget: CoverageScanBudget | None = None,
    ) -> contracts.CoverageResult:
        """Resolve what working sources have to do with accepted state."""
        return handlers.handle_playbill_coverage(
            require_instance_id(instance_id),
            observations=(
                None
                if observations is None
                else [item.model_dump(mode="json") for item in observations]
            ),
            bindings=_source_bindings(bindings),
            files=tuple(files or ()),
            ranges=tuple(ranges or ()),
            grep_results=grep_results,
            whole_working_set=whole_working_set,
            budget=_dump(budget),
            scan_budget=_dump(scan_budget),
        )

    @_tool
    def cruxible_files_compile(
        instance_id: InstanceId = None,
        *,
        catalog_path: Annotated[
            str | None,
            Field(description="The portable catalog; omitted, the workspace's is discovered."),
        ] = None,
        repository_root: str = ".",
        local_catalog_path: str | None = None,
        root_aliases: list[McpRootAlias] | None = None,
    ) -> FileCompilationBundle:
        """Compile catalogued workspace files against accepted daemon context."""
        return handlers.handle_playbill_files_compile(
            require_instance_id(instance_id),
            catalog_path=catalog_path,
            repository_root=repository_root,
            local_catalog_path=local_catalog_path,
            root_aliases=_root_aliases(root_aliases) or {},
        )

    @_tool
    def cruxible_floor_export(
        instance_id: InstanceId = None,
        *,
        mode: Annotated[
            handlers.FloorExportMode,
            Field(
                description=(
                    "bytes: return base64 files per floor path; write: verify and write "
                    ".cruxible/floor in the MCP workspace; status: report whether that "
                    "floor is current, stale, or missing."
                )
            ),
        ],
        force: Annotated[
            bool, Field(description="write only: replace a non-empty floor directory.")
        ] = False,
        include: Annotated[
            list[contracts.FloorExportPart] | None,
            Field(
                description=(
                    "bytes/write: opt-in floor parts. 'discovery' adds the discovery cards "
                    "(subjects/, claim-types/, procedures/, coverage-manifest.json) to the "
                    "grep-first current/, changes/ and README."
                )
            ),
        ] = None,
    ) -> (
        contracts.FloorExport | contracts.WorkspaceFloorWriteResult | contracts.WorkspaceFloorStatus
    ):
        """Export the accepted greppable floor as bytes, write it locally, or report its status."""
        return handlers.handle_playbill_floor_export(
            require_instance_id(instance_id),
            mode=mode,
            force=force,
            include=tuple(include or ()),
        )

    @_tool
    def cruxible_vocabulary_export(
        instance_id: InstanceId = None,
        *,
        force: Annotated[
            bool, Field(description="Replace a file holding changes not in accepted state.")
        ] = False,
    ) -> VocabularyExportResult:
        """Write the accepted vocabulary to .cruxible/vocabulary.yaml in the MCP workspace."""
        return handlers.handle_playbill_vocabulary_export(
            require_instance_id(instance_id), force=force
        )

    @_tool
    def cruxible_vocabulary_plan(
        instance_id: InstanceId = None,
        *,
        file: Annotated[
            str | None,
            Field(description="Workspace-relative file; default .cruxible/vocabulary.yaml."),
        ] = None,
    ) -> VocabularyPlan:
        """What applying the vocabulary file would change, against the export it names."""
        return handlers.handle_playbill_vocabulary_plan(require_instance_id(instance_id), file=file)

    @_tool
    def cruxible_vocabulary_apply(
        instance_id: InstanceId = None,
        *,
        file: Annotated[
            str | None,
            Field(description="Workspace-relative file; default .cruxible/vocabulary.yaml."),
        ] = None,
        rationale: Annotated[
            str | None, Field(description="Why the vocabulary changes; the change set's subject.")
        ] = None,
        accept: Annotated[
            AuthoringAccept,
            Field(description="never keeps the proposal instead of landing it."),
        ] = "if_allowed",
    ) -> VocabularyApplyResult:
        """Submit the vocabulary file's changes as one change set; lands when policy allows."""
        return handlers.handle_playbill_vocabulary_apply(
            require_instance_id(instance_id), file=file, rationale=rationale, accept=accept
        )

    return registered
