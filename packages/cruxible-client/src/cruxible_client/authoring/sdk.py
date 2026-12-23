"""Synchronous, agent-oriented authoring facade over the Cruxible wire ISA."""

from __future__ import annotations

import builtins
import hashlib
import json
import os
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypeAlias, TypeVar, cast, overload

from pydantic import SecretStr, TypeAdapter

import cruxible_client.compatibility as client_compatibility
from cruxible_client import contracts as api
from cruxible_client.authoring.approval import (
    ReviewedProposal,
    ReviewedProposalPage,
    approve_reviewed,
    review_proposal,
    review_proposal_page,
)
from cruxible_client.authoring.attestations import (
    ClaimAttestationSigner,
    LocalClaimAttestationKeyUnavailable,
    LocalEd25519ClaimAttestationSigner,
)
from cruxible_client.authoring.blocks import (
    repin_projection_block,
    sync_projection_blocks,
)

if TYPE_CHECKING:
    from cruxible_client.authoring.resolved_output import ResolvedReviewedProposal
    from cruxible_client.authoring.tx import Tx

from cruxible_client.authoring.compact_query import QueryResult, filters_from_mappings
from cruxible_client.authoring.context import (
    ContextResolutionError,
    resolve_context,
)
from cruxible_client.authoring.doc_writes import write_workspace
from cruxible_client.authoring.env_file import merge_env_file, resolve_env_file_path
from cruxible_client.authoring.pipeline import (
    FilePipelineInput,
    Pipeline,
    PipelineError,
    PipelineInput,
    PipelinePlan,
    PipelineRefusalSpec,
    PipelineStalePreviewError,
    PipelineTarget,
    SourcePipelineInput,
    StatePipelineInput,
)
from cruxible_client.authoring.principal_settings import (
    principal_key,
    principal_key_missing,
    remembered_context,
    remembered_principal_settings,
)
from cruxible_client.authoring.procedures import procedure_record_constructor
from cruxible_client.authoring.refusals import Refusals
from cruxible_client.authoring.schema import (
    Ref,
    Subject,
    _kind_name,
    _KindSelector,
    _predicate_name,
    _PredicateSelector,
    _ref_predicate,
)
from cruxible_client.authoring.sdk_types import (
    AccessProfile,
    CaptureRef,
    CaptureView,
    ClaimRef,
    ClaimTypeRef,
    Duration,
    EvidenceVerificationResult,
    LiteralValue,
    ProcedureRef,
    QueryRef,
    ReferenceKindError,
    RefKind,
    RunSourceCapture,
    SdkError,
    SourceRef,
    SourceSelectionError,
    SubjectRef,
    TypedRef,
    WholeValueUnavailable,
)
from cruxible_client.authoring.section_evidence import AuthoredSection
from cruxible_client.authoring.selectors import (
    EvidenceSelection,
    FileSelector,
    WorkspaceFiles,
)
from cruxible_client.authoring.signing import ApprovalSigner, LocalEd25519ApprovalSigner
from cruxible_client.authoring.workspace import (
    next_unobserved_reasons,
    observe_next_workspace,
    observe_next_workspace_with_coverage,
    refresh_workspace_floor,
    workspace_catalog_files,
    workspace_floor_freshness,
    workspace_vocabulary_at,
    workspace_vocabulary_freshness,
)
from cruxible_client.authoring.write_evidence import rebind_evidence
from cruxible_client.contracts.artifacts import (
    ArtifactIdentity,
)
from cruxible_client.contracts.authoring.models import (
    AUTHORING_SDK_CONTRACT_SNAPSHOT_DIGEST,
    AuthoringIntentView,
)
from cruxible_client.contracts.backlinks import BacklinksRequest, BacklinksResult
from cruxible_client.contracts.canonical import (
    CanonicalValue,
    Sha256Value,
    normalize_canonical,
)
from cruxible_client.contracts.capture_erasure import CaptureEraseRequest, CaptureEraseResult
from cruxible_client.contracts.capture_reads import CaptureReadRequest
from cruxible_client.contracts.captures import (
    capture_contract_path,
)
from cruxible_client.contracts.claim_attestations import (
    ClaimAttestationAppendResult,
    ClaimStance,
)
from cruxible_client.contracts.claims import (
    ClaimArtifact,
    ClaimUnsupportedFormatError,
)
from cruxible_client.contracts.codes import normalize_code
from cruxible_client.contracts.compact_query import (
    QueryClaimStatus,
    QueryFilter,
    QueryFollow,
    QueryFollowDirection,
    QueryReceiptDetail,
)
from cruxible_client.contracts.declared_blocks import (
    ProjectionBlockStamp,
    ProjectionCurrencyPolicy,
)
from cruxible_client.contracts.duplicates import DuplicatesAuditResult
from cruxible_client.contracts.errors import WriteRefusalError
from cruxible_client.contracts.get_reads import (
    ByteRange,
    GetCoordinate,
    GetDetail,
    GetProcedureCard,
    GetProcedureTrackRecord,
    GetRequest,
    GetResult,
    GetSubjectCard,
    GetSubjectHistory,
)
from cruxible_client.contracts.kits import KitStatus
from cruxible_client.contracts.predictions import (
    ObservationSettlementEvidence,
    PredictRequest,
    ResolutionContractInput,
    TerminalSettlementEvidence,
)
from cruxible_client.contracts.principals import PRINCIPAL_KEY_ENV
from cruxible_client.contracts.procedures.artifacts import (
    ProcedureArtifact,
    procedure_artifact_digest,
)
from cruxible_client.contracts.procedures.results import ProcedureTerminalEgress
from cruxible_client.contracts.procedures.windows import (
    TriggerEventReference,
)
from cruxible_client.contracts.projection import AcceptedCoordinate
from cruxible_client.contracts.query.definitions import QueryDefinitionSpec
from cruxible_client.contracts.query.grammar import QueryBudgets
from cruxible_client.contracts.read_values import TruncatedText
from cruxible_client.contracts.records import Record, RecordConstructor
from cruxible_client.contracts.repin import RepinOutcome, RepinRequest
from cruxible_client.contracts.resolution_contracts import (
    ClaimVersionReference,
    ResolutionContract,
    ResolutionContractReference,
)
from cruxible_client.contracts.runbooks import RunbookPreview, RunbookRunResult
from cruxible_client.contracts.shapes import (
    Contract,
)
from cruxible_client.contracts.temporal import format_datetime, temporal_value_text
from cruxible_client.contracts.write import (
    AboutChange,
    AddChange,
    AppendSection,
    ClaimValue,
    DocOp,
    Evidence,
    ExpectedValue,
    FileEvidence,
    NoneValue,
    RebindChange,
    ReplaceSection,
    RetireRequest,
    SectionEvidence,
    SetChange,
    SetRequest,
    SlotRef,
    SnapshotEvidence,
    WriteAccept,
    WriteOutcome,
    WriteRequest,
    WriteRetireReason,
    WriteRole,
    WriteValue,
    as_write_request,
    write_accept,
)
from cruxible_client.transport.http import CruxibleClient, configured_principal_id

if TYPE_CHECKING:  # pragma: no cover - typing only
    from cruxible_client.authoring.coverage_sdk import CoverageReport, CoverageTarget
    from cruxible_client.authoring.files import WorkspaceCatalog
    from cruxible_client.authoring.links import GuidanceLinkOutcome
    from cruxible_client.authoring.pipeline_staging import DeriveSpec, EmitSpec
    from cruxible_client.authoring.source_file import Sources
    from cruxible_client.authoring.vocabulary_file import Vocabulary
    from cruxible_client.contracts.procedures.authored import ProcedureLimits

SDK_CONTRACT_SNAPSHOT_DIGEST = AUTHORING_SDK_CONTRACT_SNAPSHOT_DIGEST

_SUBJECT_RE = re.compile(
    r"^(?P<kind>[a-z][a-z0-9_]{0,63}(?:\.[a-z][a-z0-9_]{0,63})*)/"
    r"(?P<identifier>[a-z][a-z0-9_.-]{0,255})$"
)
_CLAIM_ADAPTER: TypeAdapter[ClaimArtifact] = TypeAdapter(ClaimArtifact)


def _coordinate(value: api.AcceptedCoordinate | Mapping[str, object]) -> AcceptedCoordinate:
    payload = value.model_dump(mode="json") if hasattr(value, "model_dump") else dict(value)
    return AcceptedCoordinate.model_validate(payload)


def _get_coordinate(result: GetResult) -> AcceptedCoordinate:
    """The full accepted coordinate a ``get`` answered at (requested by the SDK)."""

    if result.accepted_coordinate is None:  # pragma: no cover - the SDK always asks for it
        raise ValueError("get answered without the full accepted coordinate the SDK requested")
    return _coordinate(result.accepted_coordinate)


def _api_coordinate(value: AcceptedCoordinate) -> api.AcceptedCoordinate:
    return api.AcceptedCoordinate.model_validate(value.model_dump(mode="json"))


def _subject_parts(value: str) -> tuple[str, str]:
    match = _SUBJECT_RE.fullmatch(value)
    if match is None:
        raise ValueError("subject must use canonical <subject-kind>/<subject-id> shorthand")
    return match["kind"], match["identifier"]


SubjectT = TypeVar("SubjectT", bound=Subject)


def _address(value: str | TypedRef, expected: RefKind) -> str:
    if isinstance(value, str):
        if (
            expected is RefKind.SUBJECT
            and value.startswith("subjects/")
            and value.endswith(".json")
        ):
            shorthand = value[len("subjects/") : -len(".json")]
            _subject_parts(shorthand)
            return shorthand
        return value
    if value.kind is not expected:
        raise ReferenceKindError(
            f"expected {expected.value} reference, received {value.kind.value}"
        )
    return value.address


@dataclass(frozen=True)
class ClaimView:
    """The few Claim fields a caller reads, lifted out of the fact array."""

    claim_id: str
    revision: int
    subject: str
    predicate: str
    qualifier: str | None
    role: str
    object_kind: str
    # The object's value: a typed literal or a Subject path.
    value: object
    lifecycle_state: str
    verdict: str
    captures: tuple[CaptureRef, ...]
    currency: str = "current"

    @property
    def claim(self) -> str:
        """The bare Claim id (``CLM-...``): ``claim_id`` without its ``Claim:`` kind.

        The form ``QueryClaimValue.claim``, query Claim cells and the keys of
        ``read_whole_many`` use, so views and values join on it directly.

        Next: Cruxible.get(view.claim) to read it, or Cruxible.read_whole_many().
        """
        return self.claim_id.removeprefix("Claim:")


def _address_path(value: object) -> str:
    if isinstance(value, Mapping):
        return str(value.get("artifact_path", ""))
    return ""


_EnumT = TypeVar("_EnumT", bound=Enum)


def _enum(value: _EnumT | str, kind: type[_EnumT], *, label: str) -> _EnumT:
    """Accept the enum or its exact string value.

    Every vocabulary here is a `str, Enum`, so a plain string reads as correct
    and only fails deep in the call as an AttributeError on `.value` -- at
    runtime, not at typecheck. Coerce at the boundary instead, and name the
    admissible values when the string is not one of them.
    """

    if isinstance(value, kind):
        return value
    if isinstance(value, str):
        try:
            return kind(value)
        except ValueError:
            admissible = ", ".join(sorted(item.value for item in kind))
            raise ValueError(f"{label} must be one of: {admissible}") from None
    raise TypeError(f"{label} must be a {kind.__name__} or one of its string values")


# The kind a daemon-resolved ``get`` reference names, as the SDK's RefKind.
_GET_REF_KINDS: Mapping[str, RefKind] = {
    "file": RefKind.FILE,
    "claim": RefKind.CLAIM,
    "subject": RefKind.SUBJECT,
    "claim_type": RefKind.CLAIM_TYPE,
    "procedure": RefKind.PROCEDURE,
    "query": RefKind.QUERY,
    "document": RefKind.DOCUMENT,
    "capture_contract": RefKind.CAPTURE_CONTRACT,
    "proposal": RefKind.PROPOSAL,
    "line": RefKind.LINE,
    "capture": RefKind.CAPTURE,
    "resolution_contract": RefKind.RESOLUTION_CONTRACT,
    "mandate": RefKind.MANDATE,
    "procedure_run": RefKind.PROCEDURE_RUN,
    "trigger": RefKind.TRIGGER,
    "principal": RefKind.PRINCIPAL,
    "approval_policy": RefKind.APPROVAL_POLICY,
    "procedure_runtime_policy": RefKind.PROCEDURE_RUNTIME_POLICY,
    "provider": RefKind.PROVIDER,
    "subject_kind": RefKind.SUBJECT_KIND,
    "contract": RefKind.CONTRACT,
    "capability": RefKind.CAPABILITY,
    "runbook": RefKind.RUNBOOK,
    "source": RefKind.SOURCE,
    "note": RefKind.NOTE,
}


def _claim_from_public_view(view: api.ClaimViewRecord) -> ClaimArtifact:
    """Reconstruct the exact Claim from its pure projection envelope and facts."""

    statement = next(
        (
            fact.get("value")
            for fact in view.facts
            if fact.get("schema_id") == "cruxible.claim.statement"
        ),
        None,
    )
    backing = next(
        (
            fact.get("value")
            for fact in view.facts
            if fact.get("schema_id") == "cruxible.claim.backing"
        ),
        None,
    )
    lifecycle = next(
        (
            fact.get("value")
            for fact in view.facts
            if fact.get("schema_id") == "cruxible.claim.lifecycle"
        ),
        None,
    )
    identity = view.envelope.get("identity")
    artifact_format = view.envelope.get("format_tag")
    if not (
        isinstance(identity, str)
        and isinstance(statement, dict)
        and isinstance(backing, dict)
        and isinstance(lifecycle, dict)
        and isinstance(artifact_format, str)
    ):
        raise ValueError("Claim read lacks its complete canonical artifact")
    if artifact_format != ClaimArtifact.model_fields["artifact_format"].default:
        raise ClaimUnsupportedFormatError(
            f"{ClaimUnsupportedFormatError.error_code}: {artifact_format!r}"
        )
    return _CLAIM_ADAPTER.validate_python(
        ClaimArtifact.model_validate(
            {
                "artifact_format": artifact_format,
                "identity": {
                    "kind": "Claim",
                    "name": identity.removeprefix("Claim:"),
                },
                "statement": statement,
                "backing": backing,
                "pins": lifecycle.get("pins"),
                "lifecycle": lifecycle.get("lifecycle"),
                **(
                    {"retirement": lifecycle["retirement"]}
                    if lifecycle.get("retirement") is not None
                    else {}
                ),
            }
        )
    )


@dataclass(frozen=True)
class KnowledgeCard:
    """What ``cx.get(ref)`` answered: the kind, identity and coordinate, and the value.

    ``value`` is a ``ClaimView`` for a Claim summary, the values-first card for any other
    summary, and the detail's payload otherwise. Next: ``card.ref`` to pass the thing on as a
    typed ref, or ``cx.get(card.identity, detail=...)`` for another detail.
    """

    kind: RefKind
    identity: str
    coordinate: AcceptedCoordinate
    value: object
    #: The answer the card was read from, kept for ``str()`` (no read happens there).
    _result: GetResult | None = field(default=None, repr=False, compare=False)
    #: The workspace catalog's file names to paths, read with an answer that names
    #: files (evidence, backlinks), so ``str()`` shows a cited file by its path.
    _file_paths: Mapping[str, str] | None = field(default=None, repr=False, compare=False)
    #: Bound handle used by ``claims()`` to read live Claims at this card's coordinate.
    _playbill: Cruxible | None = field(default=None, repr=False, compare=False)

    def __str__(self) -> str:
        """The answer as ``cruxible get`` prints it; ``repr()`` is its first line.

        A Claim summary is the typed view the SDK reads from the Claim's proof,
        so it prints that view's own lines; a proof prints as its JSON, as the
        CLI prints it. Reads nothing.
        """

        from cruxible_client.contracts.get_text import claim_view_lines, render_get

        if isinstance(self.value, ClaimView):
            return "\n".join(claim_view_lines(self.value))
        text = (
            None if self._result is None else render_get(self._result, file_paths=self._file_paths)
        )
        if text is not None:
            return text
        import json

        return json.dumps(self.value, indent=2, default=str)

    def __repr__(self) -> str:
        """The first line of what the CLI prints (S1); the fields hold the whole answer.

        When that line does not name the thing (a proof, which prints as JSON, or
        a detail that opens with a section), it is ``kind: identity (detail)``.
        """

        from cruxible_client.contracts.text_display import one_line_repr

        first = one_line_repr(self)
        if self.identity in first:
            return first
        detail = "summary" if self._result is None else self._result.detail
        return f"{self.kind.value}: {self.identity} ({detail})"

    @property
    def ref(self) -> TypedRef:
        """This thing as a typed ref at the coordinate it was read at.

        Raises ``ReferenceKindError`` for a kind that mints no ref (an operational card).
        Next: pass it as ``subject=``, ``predicate=`` or ``value=``, or back to ``cx.get``.
        """

        constructors = {
            RefKind.SUBJECT: SubjectRef,
            RefKind.CLAIM_TYPE: ClaimTypeRef,
            RefKind.CLAIM: ClaimRef,
            RefKind.PROCEDURE: ProcedureRef,
            RefKind.QUERY: QueryRef,
            RefKind.SOURCE: SourceRef,
        }
        constructor = constructors.get(self.kind)
        if constructor is None:
            raise ReferenceKindError(f"{self.kind.value} cards do not mint references")
        return cast(TypedRef, constructor(address=self.identity, coordinate=self.coordinate))

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dict for this card.

        Contains ``kind``, ``identity``, ``detail``, ``coordinate``, and ``value``.

        Pydantic payloads and ``ClaimView`` instances are expanded into plain
        dicts/lists so the return value can be inspected directly or passed to
        ``json.dumps(...)``.
        Next: pass ``card.ref`` to ``cx.get(..., detail=...)`` for another detail.
        """

        from pydantic import BaseModel

        val: Any = self.value
        if isinstance(val, BaseModel):
            serialized_value: Any = val.model_dump(mode="json")
        elif isinstance(val, ClaimView):
            serialized_value = {
                "claim_id": val.claim_id,
                "claim": val.claim,
                "revision": val.revision,
                "subject": val.subject,
                "predicate": val.predicate,
                "qualifier": val.qualifier,
                "role": val.role,
                "object_kind": val.object_kind,
                "value": val.value,
                "lifecycle_state": val.lifecycle_state,
                "verdict": val.verdict,
                "captures": [
                    {
                        "handle": cap.handle,
                        "capture_digest": cap.capture_digest,
                        "contract_address": cap.contract_address,
                        "citation_role": cap.citation_role,
                    }
                    for cap in val.captures
                ],
            }
        elif isinstance(val, Mapping):
            serialized_value = dict(val)
        else:
            serialized_value = val
        detail = "summary" if self._result is None else self._result.detail
        return {
            "kind": self.kind.value,
            "identity": self.identity,
            "detail": detail,
            "coordinate": self.coordinate.model_dump(mode="json"),
            "value": serialized_value,
        }

    def model_dump(self, *, mode: Literal["json", "python"] = "json") -> dict[str, Any]:
        """Pydantic-compatible alias for :meth:`to_dict`.

        Accepts ``mode="json"`` or ``mode="python"`` and returns the same
        JSON-serializable dict as ``to_dict()``.
        Next: pass ``card.ref`` to ``cx.get(..., detail=...)`` for another detail.
        """

        if mode not in {"json", "python"}:
            raise ValueError(f"unsupported mode {mode!r}; expected 'json' or 'python'")
        return self.to_dict()

    def claims(self, predicate: str | None = None) -> tuple[ClaimView, ...]:
        """Return live ``ClaimView`` records for this Subject card at its coordinate.

        ``predicate`` accepts either a qualified ClaimType name (``ns.kind.field``)
        or a bare field name (``field``). Raises ``ReferenceKindError`` on non-Subject
        cards. Next: inspect ``view.claim``, ``view.value``, and ``view.verdict``.
        """

        from cruxible_client.contracts.claim_reads import (
            MAX_CLAIM_READ_BATCH,
            ClaimReadBatchRequest,
        )

        if self.kind != RefKind.SUBJECT:
            raise ReferenceKindError(f"{self.kind.value} cards do not hold Subject Claims")
        if self._playbill is None:
            raise RuntimeError("KnowledgeCard is not bound to a Cruxible client")
        path = f"subjects/{self.identity}.json"
        pred_filter = (predicate,) if predicate and "." in predicate else ()
        out: list[ClaimView] = []
        cursor: str | None = None
        while True:
            result = self._playbill._client.read_claim_batch(
                self._playbill._instance_id,
                request=ClaimReadBatchRequest(
                    at=self.coordinate,
                    subject_paths=(path,),
                    predicates=pred_filter,
                    include_retired=False,
                    limit=MAX_CLAIM_READ_BATCH,
                    cursor=cursor,
                ),
            )
            for rec in result.claims:
                view = self._playbill._typed_claim_view(rec)
                if predicate is not None and not pred_filter:
                    if (
                        view.predicate != predicate
                        and view.predicate.rsplit(".", 1)[-1] != predicate
                    ):
                        continue
                out.append(view)
            if not result.truncated or result.cursor is None:
                break
            cursor = result.cursor
        return tuple(out)


class NextDeltaUnavailableError(SdkError):
    """A requested ``since_result_digest`` was no longer available for an incremental delta.

    The daemon fell back to returning the full current queue (never pretending nothing
    changed). Inspect ``fallback_page.items`` for the full queue and use
    ``fallback_page.result_digest`` as the base for subsequent deltas.
    """

    code = "cruxible.sdk.next_delta_unavailable"

    def __init__(self, requested_digest: str, fallback_page: NextPage) -> None:
        self.requested_digest = requested_digest
        self.fallback_page = fallback_page
        self.repair = (
            "Read the full queue from fallback_page.items (or call cx.next()) and pass "
            "its result_digest as since_result_digest on subsequent calls."
        )
        super().__init__(
            f"{self.code}: prior next result_digest {requested_digest!r} is unavailable "
            "(expired, evicted, unknown, daemon restarted, or different caller scope); "
            f"cannot compute incremental delta. Repair: {self.repair}"
        )


_NEXT_FALLBACK_CURSOR_PREFIX = "cxnfb1."


def _encode_next_fallback_cursor(
    *,
    raw_cursor: str,
    requested_since_result_digest: str,
    reason: str,
) -> str:
    """Wrap a daemon continuation cursor with stateless unavailable-delta fallback identity."""
    import base64

    payload = json.dumps(
        {
            "v": 1,
            "c": raw_cursor,
            "s": requested_since_result_digest,
            "r": reason,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    token = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
    return f"{_NEXT_FALLBACK_CURSOR_PREFIX}{token}"


def _decode_next_fallback_cursor(cursor: str) -> tuple[str, str, str] | None:
    """Decode an SDK fallback continuation cursor into ``(raw_cursor, requested_since, reason)``.

    Ordinary daemon cursors (without the SDK prefix) return ``None`` untouched.
    Malformed prefixed cursors raise ``ValueError``.
    """
    if not cursor.startswith(_NEXT_FALLBACK_CURSOR_PREFIX):
        return None
    import base64
    import binascii

    encoded = cursor[len(_NEXT_FALLBACK_CURSOR_PREFIX) :]
    try:
        padded = encoded + "=" * (-len(encoded) % 4)
        decoded = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
    except (UnicodeError, ValueError, binascii.Error) as exc:
        raise ValueError("invalid next fallback continuation cursor") from exc
    if not isinstance(decoded, dict) or decoded.get("v") != 1:
        raise ValueError("invalid next fallback continuation cursor")
    raw_cursor = decoded.get("c")
    requested_since = decoded.get("s")
    reason = decoded.get("r")
    if (
        not isinstance(raw_cursor, str)
        or not raw_cursor
        or not isinstance(requested_since, str)
        or not isinstance(reason, str)
        or not reason
    ):
        raise ValueError("invalid next fallback continuation cursor")
    try:
        Sha256Value.from_tagged(requested_since)
    except ValueError as exc:
        raise ValueError("invalid next fallback continuation cursor") from exc
    return raw_cursor, requested_since, reason


@dataclass(frozen=True)
class NextPage:
    """One page (or the whole queue) from ``cx.next(...)``: iterate it for the items.

    ``status`` is the environment the queue was read in. A row whose repair this caller cannot
    run stays with ``repair_requires`` set. On an incremental delta read
    (``since_result_digest=...``), ``added`` and ``removed`` expose the newly added/updated
    items and removed item IDs, while ``result_digest`` always names the complete current
    queue. If the daemon could not compute a delta because the prior digest was unavailable,
    ``delta_unavailable`` is ``True``, ``items`` holds the full current queue, and accessing
    ``added`` or ``removed`` raises :class:`NextDeltaUnavailableError` rather than silently
    pretending nothing changed.

    Next: run an item's ``repair.command``, pass ``page.next_cursor`` as ``cursor=`` when
    ``page.truncated`` is True, or pass ``page.result_digest`` as ``since_result_digest=``.
    """

    coordinate: AcceptedCoordinate
    evaluation_time: str
    items: tuple[api.NextItem, ...]
    result_digest: str
    observed_domains: tuple[str, ...]
    unobserved_domains: tuple[str, ...]
    # The environment the queue was read in. A row whose repair this caller
    # cannot perform stays in `items` with `repair_requires` set.
    status: api.NextStatus
    attestation_head_digest: str | None = None
    #: Why each unobserved domain was not observed, read from the workspace when
    #: ``cx.next()`` observed it; what ``cruxible next`` prints as "Unobserved:".
    unobserved: tuple[str, ...] = ()
    #: Prior queue digest this delta was diffed against, or ``None`` for a full queue read.
    delta_since: str | None = None
    #: Item IDs removed since ``delta_since`` (reported on page 1 or whole-delta reads).
    removed_item_ids: tuple[str, ...] = ()
    #: Total rows across all pages of this answer (the queue or delta).
    total_items: int | None = None
    #: Continuation cursor for the next page, or ``None`` when no further page exists.
    next_cursor: str | None = None
    #: Caller-requested ``since_result_digest`` when an incremental delta was asked for.
    requested_since_result_digest: str | None = None
    #: Actionable explanation when ``requested_since_result_digest`` was unavailable.
    delta_unavailable_reason: str | None = None
    #: Count of matching rows with active work leases (hidden unless ``include_claimed=True``).
    leased_count: int = 0
    #: Whether leased items were included in this page (``include_claimed=True``).
    include_claimed: bool = False
    #: Canonical target identity when narrowed to one Subject or Claim, else ``None``.
    ref: str | None = None

    @property
    def is_delta(self) -> bool:
        """Whether the daemon answered with an incremental delta against ``delta_since``.

        Next: read ``page.added`` and ``page.removed`` when True, or ``page.items`` otherwise.
        """
        return self.delta_since is not None

    @property
    def delta_unavailable(self) -> bool:
        """Whether ``since_result_digest`` was unavailable and the full queue was returned.

        Next: iterate ``page.items`` to re-sync state, then pass ``page.result_digest``
        to the next ``cx.next(since_result_digest=...)`` call.
        """
        return self.requested_since_result_digest is not None and self.delta_since is None

    @property
    def truncated(self) -> bool:
        """Whether more rows remain behind ``next_cursor``.

        Next: call ``cx.next(cursor=page.next_cursor)`` to fetch the remaining items.
        """
        return self.next_cursor is not None

    @property
    def added(self) -> tuple[api.NextItem, ...]:
        """Items added or updated since ``delta_since``.

        Raises :class:`NextDeltaUnavailableError` when ``delta_unavailable`` is True so
        callers never misread a full-queue fallback as an empty or corrupt delta.

        Next: inspect ``item.repair`` or pass ``page.result_digest`` to
        ``cx.next(since_result_digest=...)``.
        """
        if self.delta_unavailable:
            assert self.requested_since_result_digest is not None
            raise NextDeltaUnavailableError(self.requested_since_result_digest, self)
        if self.delta_since is None:
            return ()
        return self.items

    @property
    def removed(self) -> tuple[str, ...]:
        """Item IDs removed since ``delta_since``.

        Raises :class:`NextDeltaUnavailableError` when ``delta_unavailable`` is True so
        callers never misread a full-queue fallback as zero removals.

        Next: drop those IDs from local state, then pass ``page.result_digest`` to
        ``cx.next(since_result_digest=...)``.
        """
        if self.delta_unavailable:
            assert self.requested_since_result_digest is not None
            raise NextDeltaUnavailableError(self.requested_since_result_digest, self)
        return self.removed_item_ids

    def __iter__(self):  # type: ignore[no-untyped-def]
        return iter(self.items)

    def __str__(self) -> str:
        """The queue as ``cruxible next`` prints it; ``repr()`` is its first line. Reads nothing."""

        from cruxible_client.contracts.text_display import next_lines

        return "\n".join(
            next_lines(
                status=self.status,
                items=self.items,
                delta_since=self.delta_since,
                removed_item_ids=self.removed_item_ids,
                unobserved=self.unobserved,
                total_items=self.total_items,
                next_cursor=self.next_cursor,
                leased_count=self.leased_count,
                include_claimed=self.include_claimed,
            )
        )

    def __repr__(self) -> str:
        """The first line of what the CLI prints (S1); the fields hold the whole page."""

        from cruxible_client.contracts.text_display import one_line_repr

        return one_line_repr(self)


@dataclass(frozen=True)
class Prediction:
    """A proposed governed test; its hypothesis already exists in accepted state.

    Next: ``prediction.proposal.review()``; once accepted, ``cx.settle(...)`` settles it.
    """

    _playbill: Cruxible = field(repr=False, compare=False)
    contract_identity: str
    contract_digest: str
    intent_id: str
    proposal_id: str

    @property
    def proposal(self) -> Proposal:
        """The proposal that carries this prediction's ResolutionContract.

        Next: ``prediction.proposal.review()``, then approve and ``activate()``.
        """

        return Proposal(self._playbill, self.proposal_id)


@dataclass(frozen=True)
class PredictionSettlement:
    """How one prediction settled: its outcome and the relation that decided it.

    Next: ``cx.get(prediction_id)`` for the settled window.
    """

    prediction_id: str
    outcome: bool
    relation: dict[str, object]


class _Unset(Enum):
    TOKEN = "unset"


_UNSET = _Unset.TOKEN
ReadAt: TypeAlias = AcceptedCoordinate | GetCoordinate | Mapping[str, Any] | str
WriteAt = AcceptedCoordinate | api.AcceptedCoordinate | str | None


def _under(under: str | Sequence[str]) -> tuple[str, ...]:
    """A parent heading path: a bare heading (``"Notes"``) or a path (``("Notes",)``)."""

    if isinstance(under, str):
        return (under,) if under else ()
    return tuple(under)


def _note_append(
    file: str,
    *,
    under: str | Sequence[str] | None,
    text: str,
    heading: str | None,
    id: str = "note",
) -> AppendSection:
    """A note's append; ``under`` None leaves the parent to the write (a file's one H1)."""

    if under is None:
        return AppendSection(id=id, file=file, text=text, heading=heading)
    return AppendSection(id=id, file=file, under=_under(under), text=text, heading=heading)


def _write_subject(subject: str | SubjectRef | Ref[Any]) -> str:
    if isinstance(subject, Ref):
        if subject.pending or subject._target is not None:
            raise ValueError("Commit the pending Ref before using it outside its transaction")
        return subject.canonical
    return subject.address if isinstance(subject, SubjectRef) else subject


def _write_field(
    subject: str | SubjectRef | Ref[Any], field_name: _PredicateSelector | ClaimTypeRef
) -> str:
    if isinstance(field_name, ClaimTypeRef):
        return field_name.address
    if isinstance(subject, Ref) and isinstance(field_name, str):
        return _ref_predicate(subject, field_name)
    return _predicate_name(field_name)


def _query_field(item: dict[str, Any]) -> dict[str, Any]:
    """Normalize just the selector, leaving filter operands and follow aliases untouched."""
    if isinstance(item.get("field"), tuple):
        item["field"] = _predicate_name(item["field"])
    return item


def _write_collection_item(value: object) -> ClaimValue:
    if isinstance(value, Ref):
        return _write_subject(value)
    if isinstance(value, SubjectRef):
        return value.address
    if isinstance(value, LiteralValue):
        return _write_literal_value(value.value)
    temporal = temporal_value_text(value)
    if temporal is not None:
        return temporal
    if isinstance(value, (set, frozenset)):
        raise WriteRefusalError(
            "cruxible.write.value_type_mismatch",
            f"a set has no order; got {type(value).__name__}",
            repair_line="Pass a list or a tuple instead of a set",
        )
    if isinstance(value, (list, tuple)):
        return [_write_collection_item(item) for item in value]
    if isinstance(value, bool | int | str):
        return value
    raise WriteRefusalError(
        "cruxible.write.value_type_mismatch",
        f"a write value is text, a whole number, true/false, a date, a datetime, "
        f"or a list of them; got {type(value).__name__}",
        repair_line=(
            "Pass a date field a datetime.date or 'YYYY-MM-DD', a datetime field a "
            "datetime.datetime or an ISO-8601 instant, a decimal as text"
        ),
    )


def _write_literal_value(value: object) -> ClaimValue:
    if isinstance(value, bool | int | str):
        return value
    if isinstance(value, list):
        return [_write_literal_value(item) for item in value]
    raise ValueError("the write verbs take a scalar or list value; this literal is structured")


_WriteValueInput: TypeAlias = (
    ClaimValue
    | date
    | SubjectRef
    | Ref[Any]
    | LiteralValue
    | NoneValue
    | Sequence[ClaimValue | date | SubjectRef | Ref[Any] | LiteralValue]
)


def _write_value(
    value: _WriteValueInput,
) -> WriteValue:
    if isinstance(value, Ref):
        return _write_subject(value)
    if isinstance(value, NoneValue):
        return value
    if isinstance(value, SubjectRef):
        return value.address
    if isinstance(value, LiteralValue):
        return _write_literal_value(value.value)
    # A date or datetime field holds its canonical text: YYYY-MM-DD, or an
    # ISO-8601 instant in UTC (a naive datetime reads as UTC, as query filters do).
    temporal = temporal_value_text(value)
    if temporal is not None:
        return temporal
    if isinstance(value, (set, frozenset)):
        raise WriteRefusalError(
            "cruxible.write.value_type_mismatch",
            f"a set has no order; got {type(value).__name__}",
            repair_line="Pass a list or a tuple instead of a set",
        )
    if isinstance(value, (list, tuple)):
        return [_write_collection_item(item) for item in value]
    if not isinstance(value, bool | int | str):
        raise WriteRefusalError(
            "cruxible.write.value_type_mismatch",
            f"a write value is text, a whole number, true/false, a date, a datetime, "
            f"or a list of them; got {type(value).__name__}",
            repair_line=(
                "Pass a date field a datetime.date or 'YYYY-MM-DD', a datetime field a "
                "datetime.datetime or an ISO-8601 instant, a decimal as text"
            ),
        )
    return value


WriteExpect = (
    ClaimValue
    | date
    | SubjectRef
    | Ref[Any]
    | LiteralValue
    | Sequence[ClaimValue | date | SubjectRef | Ref[Any] | LiteralValue]
)


def _expected_value(
    value: ClaimValue | date | SubjectRef | Ref[Any] | LiteralValue,
) -> ClaimValue:
    written = _write_value(value)
    assert not isinstance(written, NoneValue)
    return written


def _write_expect(expect: WriteExpect | None) -> ExpectedValue | None:
    """``expect`` on the wire: one value, or every live value as a tuple."""

    if expect is None:
        return None
    if isinstance(expect, bool | int | float | str | date | SubjectRef | Ref | LiteralValue):
        written = _expected_value(expect)
        if isinstance(written, list):
            return (written,)
        return written
    return tuple(_expected_value(item) for item in expect)


_BasedOn: TypeAlias = (
    Sequence[str | ClaimRef | tuple[Ref[Any] | Subject, str]] | tuple[Ref[Any] | Subject, str]
)


def _based_on(claims: _BasedOn | None) -> tuple[str, ...] | None:
    """Claims for ``based_on`` (``CLM-...``, or ``kind/id#field`` for that field's one
    live Claim, resolved by the write); ``None`` keeps a revision's pins as they are."""

    if claims is None:
        return None
    if isinstance(claims, (Ref, Subject)):
        raise TypeError("based_on requires a Claim, (Ref, field), or (Subject, field)")
    if isinstance(claims, str | ClaimRef):
        claims = (claims,)
    if (
        isinstance(claims, tuple)
        and len(claims) == 2
        and isinstance(claims[0], (Ref, Subject))
        and isinstance(claims[1], str)
    ):
        claims = (claims,)
    pins = []
    for item in claims:
        if isinstance(item, tuple):
            if (
                len(item) != 2
                or not isinstance(item[0], (Ref, Subject))
                or not isinstance(item[1], str)
            ):
                raise TypeError("based_on requires a Claim, (Ref, field), or (Subject, field)")
            target, name = item
            ref = target.ref if isinstance(target, Subject) else target
            pins.append(f"{_write_subject(ref)}#{_ref_predicate(ref, name)}")
        elif isinstance(item, ClaimRef):
            pins.append(item.address)
        elif isinstance(item, str):
            pins.append(item.removeprefix("Claim:"))
        else:
            raise TypeError("based_on requires a Claim, (Ref, field), or (Subject, field)")
    return tuple(pins)


def _slot_target_ref(target: tuple[Any, ...], *, op: str) -> str:
    if len(target) != 2 or not isinstance(target[0], Ref) or not isinstance(target[1], str):
        raise TypeError(f"{op} slot target must be (Ref, field)")
    return f"{_write_subject(target[0])}#{_ref_predicate(target[0], target[1])}"


def _rebind_target(
    claim: str | ClaimRef | SlotRef | tuple[Ref[Any], str] | None,
) -> str | SlotRef | None:
    if claim is None:
        return None
    if isinstance(claim, ClaimRef):
        return claim.address
    if isinstance(claim, tuple):
        return _slot_target_ref(claim, op="rebind")
    return claim


def _write_target(
    target: str | ClaimRef | SubjectRef | SlotRef | Ref[Any] | tuple[Ref[Any], str],
) -> str | SlotRef:
    if isinstance(target, ClaimRef):
        return target.address
    if isinstance(target, (SubjectRef, Ref)):
        return _write_subject(target)
    if isinstance(target, tuple):
        return _slot_target_ref(target, op="retire")
    return target


def _repin_target(
    target: str | ClaimRef | SubjectRef | SlotRef | Ref[Any] | tuple[Ref[Any], str],
) -> str:
    if isinstance(target, ClaimRef):
        return target.address
    if isinstance(target, (SubjectRef, Ref)):
        return _write_subject(target)
    if isinstance(target, SlotRef):
        if not target.subject:
            raise ValueError("SlotRef target for repin requires subject")
        return f"{target.subject}#{target.field}"
    if isinstance(target, tuple):
        return _slot_target_ref(target, op="repin")
    return target


_WriteEvidence: TypeAlias = (
    Evidence
    | AuthoredSection
    | EvidenceSelection
    | Sequence[Evidence | AuthoredSection | EvidenceSelection]
)


def _resolve_sdk_evidence(
    evidence: _WriteEvidence | None,
    *,
    workspace: Path | None = None,
) -> tuple[tuple[DocOp, ...], Evidence | tuple[Evidence, ...] | None]:
    """Split SDK evidence (single or sequence, with AuthoredSection or EvidenceSelection)."""

    if evidence is None:
        return (), None
    if isinstance(evidence, AuthoredSection):
        return (evidence.operation,), evidence.citation
    if isinstance(evidence, EvidenceSelection):
        return (), evidence.to_evidence(workspace=workspace)
    if isinstance(evidence, (set, frozenset)):
        raise ValueError("evidence sequence must be a list or tuple, not a set")
    if isinstance(evidence, Sequence) and not isinstance(evidence, (str, bytes)):
        if not evidence:
            raise ValueError(
                "evidence list must not be empty; pass at least one Evidence item or omit evidence"
            )
        docs: list[DocOp] = []
        seen_docs: set[int] = set()
        resolved: list[Evidence] = []
        for item in evidence:
            if isinstance(item, AuthoredSection):
                if id(item) not in seen_docs:
                    seen_docs.add(id(item))
                    docs.append(item.operation)
                resolved.append(item.citation)
            elif isinstance(item, EvidenceSelection):
                resolved.append(item.to_evidence(workspace=workspace))
            else:
                resolved.append(item)
        if len(resolved) == 1:
            return tuple(docs), resolved[0]
        return tuple(docs), tuple(resolved)
    return (), evidence


class Proposal:
    """A handle on one admitted proposal, by ID; nothing is read until asked.

    Read it with ``cx.get(proposal_id)``: status, verdict, changes, and for a refused
    proposal every refusal with its repair. Next: ``proposal.review()``, then
    ``proposal.approve(signer=cx.signer(), reviewed=...)`` and ``proposal.activate()``.
    """

    def __init__(self, cx: Cruxible, proposal_id: str) -> None:
        self._playbill = cx
        self.proposal_id = proposal_id

    @overload
    def review(
        self,
        *,
        limit: None = None,
        cursor: None = None,
        candidate_digest: str | None = None,
        include_changes: Literal[True] = True,
        include_blast_radius: None = None,
        evidence_only: bool = False,
    ) -> ResolvedReviewedProposal: ...

    @overload
    def review(
        self,
        *,
        limit: int | None = None,
        cursor: str | None = None,
        candidate_digest: str | None = None,
        include_changes: bool = True,
        include_blast_radius: bool | None = None,
        evidence_only: bool = False,
    ) -> ReviewedProposalPage: ...

    def review(
        self,
        *,
        limit: int | None = None,
        cursor: str | None = None,
        candidate_digest: str | None = None,
        include_changes: bool = True,
        include_blast_radius: bool | None = None,
        evidence_only: bool = False,
    ) -> ResolvedReviewedProposal | ReviewedProposalPage:
        """Fetch an immutable proposal review (full or bounded page-by-page).

        With no pagination arguments, fetches the full immutable review with
        ``review.details``, ``review.resolved``, and ``review.policy_deltas``.
        With ``limit`` or ``cursor``, fetches one bounded :class:`ReviewedProposalPage`
        whose ``next_cursor`` continues through large proposals in O(page) work::

            page1 = proposal.review(limit=50)
            if page1.next_cursor:
                page2 = proposal.review(
                    limit=50,
                    cursor=page1.next_cursor,
                    candidate_digest=page1.candidate_digest,
                )

        Passing ``evidence_only=True`` omits author rationale, item reasons, and
        self-source citation text while preserving primary external citations and
        exact candidate identity. Passing ``candidate_digest`` locks the page to
        that exact candidate and refuses mixed or moved candidates loudly.
        Next: ``proposal.approve(signer=cx.signer(), reviewed=review)``.
        """
        paged = (
            limit is not None
            or cursor is not None
            or not include_changes
            or include_blast_radius is not None
        )
        if paged:
            from cruxible_client.contracts.proposal_summary import REVIEW_CHANGES_PAGE

            return review_proposal_page(
                self._playbill,
                self.proposal_id,
                limit=REVIEW_CHANGES_PAGE if limit is None else limit,
                cursor=cursor,
                expected_candidate_digest=candidate_digest,
                include_changes=include_changes,
                include_blast_radius=(
                    False if include_blast_radius is None else include_blast_radius
                ),
                evidence_only=evidence_only,
            )
        from cruxible_client.authoring.resolved_output import enrich_reviewed_proposal

        return enrich_reviewed_proposal(
            review_proposal(
                self._playbill,
                self.proposal_id,
                expected_candidate_digest=candidate_digest,
                evidence_only=evidence_only,
            )
        )

    def approve(
        self,
        *,
        signer: ApprovalSigner,
        reviewed: ReviewedProposal | ReviewedProposalPage | None = None,
        candidate_digest: str | None = None,
        hold: bool = False,
    ) -> api.ProposalApprovalResult:
        """Sign this exact review with caller-configured custody.

        Accepts either ``reviewed`` (a full :class:`ReviewedProposal` or a bounded
        :class:`ReviewedProposalPage`) or an explicit ``candidate_digest`` from a
        reviewed page (or both, verifying they agree).

        The approval that completes the candidate activates it in the same call
        (``receipt.activation``) when the caller may activate; ``hold=True``
        signs only. ``receipt.not_activated`` says why nothing activated.

        The approval is bound to the reviewed candidate. If accepted state moved
        since the review, the daemon proposes the change again at the head and
        this raises ``cruxible.approval.reviewed_candidate_changed``, naming the
        new proposal and whether its members are identical; nothing is signed.
        Review that proposal and approve it. A ``ProposalRecompiled`` is
        returned only when every change is already live (nothing to sign).

        Next: read at the returned activation's ``accepted_coordinate``;
        ``proposal.activate()`` for a held approval.
        """
        receipt = approve_reviewed(
            self._playbill,
            self.proposal_id,
            signer=signer,
            reviewed=reviewed,
            candidate_digest=candidate_digest,
            hold=hold,
        )
        if isinstance(receipt, api.ApprovalReceipt):
            self._playbill._observe_activation(receipt.activation)
        elif isinstance(receipt, api.ActivationReceipt):
            self._playbill._observe_activation(receipt)
        return receipt

    def activate(self) -> api.ProposalActivationResult:
        """Activate this proposal once its approvals are in: ``Cruxible.activate`` by handle.

        Next: ``cx.at(receipt.accepted_coordinate)`` to read exactly what was accepted.
        """
        return self._playbill.activate(self.proposal_id)

    def readmit(
        self, *, dry_run: bool | None = None, at: str | None = None
    ) -> api.ProposalReadmitResult:
        """Re-admit this stale proposal at the current head, under a new proposal ID.

        Approvals are signed over the exact evaluation, so a stale proposal is
        readmitted explicitly and reviewed again. Next: ``cx.proposal(result's new
        proposal ID).review()``.
        """
        return self._playbill._client.readmit_proposal(
            self._playbill._instance_id, self.proposal_id, dry_run=dry_run, at=at
        )

    def reject(
        self,
        reason: str,
        *,
        reason_code: str | None = None,
        dry_run: bool | None = None,
        at: str | None = None,
    ) -> api.ProposalRejectResult:
        """Reject another actor's open or stale proposal, with the reason its author reads.

        A reviewer's terminal statement: the proposal leaves the open inventory
        and every settlement door refuses it. Your own proposal you withdraw
        instead (the refusal says so). Needs graph write. ``dry_run=True``
        checks it and records nothing.

        Next: ``cx.get(proposal.proposal_id)`` shows who rejected it and why.
        """
        cx = self._playbill
        return cx._client.reject_proposal(
            cx._instance_id,
            self.proposal_id,
            reason=reason,
            reason_code=reason_code,
            dry_run=dry_run,
            at=at,
        )

    def withdraw(
        self,
        reason: str,
        *,
        reason_code: str | None = None,
        dry_run: bool | None = None,
        at: str | None = None,
    ) -> api.ProposalWithdrawResult:
        """Withdraw your own open or stale proposal: it will never be activated.

        Only its author withdraws it; anyone else is refused
        ``cruxible.proposal.withdraw_not_author``, whose repair is to reject it.
        ``dry_run=True`` checks it and records nothing.

        Next: author the change again for a new proposal, if it is still wanted.
        """
        cx = self._playbill
        return cx._client.withdraw_proposal(
            cx._instance_id,
            self.proposal_id,
            reason=reason,
            reason_code=reason_code,
            dry_run=dry_run,
            at=at,
        )

    def __repr__(self) -> str:
        return f"Proposal({self.proposal_id!r})"


#: About how much previewed text one batched whole read carries (characters).
WHOLE_READ_BATCH_TEXT = 4 * 1024 * 1024


class Cruxible:
    """One connection to one Cruxible instance: read, write, see what needs doing.

    Open one with ``Cruxible.connect()``. Reading: ``cx.orient()`` maps what exists,
    ``cx.query(kind, ...)`` answers questions over it, ``cx.get(ref)`` opens one thing, and the
    exported floor under ``.cruxible/floor/current/`` is plain files to grep. Write atomically
    with ``with cx.tx(because=...) as tx:`` over plain typed ``Subject`` subclasses (generated
    into ``.cruxible/schema.py`` by ``cruxible stub``), staging schema definitions
    (``tx.schema``), puts/updates/retirements/notes, and deterministic pipelines built with
    ``cx.pipeline(...)`` (``tx.stage(pipe, ...)``), or single-change helpers (``cx.set``,
    ``cx.add``, ``cx.rebind``, ``cx.retire``, ``cx.attest``). Next:
    ``cx.next(expiring_within=...)`` for what needs attention.
    """

    # Default unpinned state so lightweight test doubles bypassing __init__
    # behave consistently with live Cruxible instances.
    _pinned: bool = False

    def __init__(
        self,
        *,
        client: CruxibleClient,
        instance_id: str,
        workspace: Path | None,
        access_profile: AccessProfile,
        clock: Any,
    ) -> None:
        self._client = client
        self._instance_id = instance_id
        # None: a connection with no workspace. Reads serve; orient reports no
        # floor; the members that read or write workspace files refuse.
        self._workspace = None if workspace is None else workspace.expanduser().resolve()
        self._workspace_files: WorkspaceFiles | None = None
        self._access_profile = access_profile
        self._clock = clock
        self._coordinate: AcceptedCoordinate | None = None
        self._pinned = False
        self._pin_verified = False
        self._pin_generation: int | None = None
        self._owns_client = True
        # The context file ``connect`` was opened with; None reads the default.
        self._context_path: Path | None = None
        # Connection-scoped environment layered from an env file (None reads live os.environ).
        self._environ: Mapping[str, str] | None = None

    @classmethod
    def connect(
        cls,
        *,
        context: str | Path | None = None,
        env_file: str | Path | None = None,
        target: str | None = None,
        instance: str | None = None,
        token: SecretStr | None = None,
        principal_id: str | None = None,
        workspace: Path | None = None,
        access_profile: AccessProfile | None = None,
        at: ReadAt | None = None,
    ) -> Cruxible:
        """Open a connection to one instance on a daemon.

        ``env_file`` (or ``CRUXIBLE_ENV_FILE``) loads settings from a file such as
        ``DIR/cruxible.env`` into this connection without mutating ``os.environ``;
        explicit arguments and process environment variables always take precedence.
        The context file fills whatever is still unset. ``target`` is an ``http(s)://`` URL
        or ``unix:<socket>``; ``instance`` the instance ID; ``token`` the bearer credential
        (default ``CRUXIBLE_SERVER_BEARER_TOKEN``); ``principal_id`` the principal of an
        auth-off daemon (default ``CRUXIBLE_PRINCIPAL_ID``). With neither a principal nor a
        token (nor a ``CRUXIBLE_PRINCIPAL_KEY``) named, it acts as the principal the context
        remembers for this instance
        (`cruxible init`, `cruxible context use --principal`), with that principal's token.
        ``at`` pins every read to one accepted coordinate; without it the
        connection is live and reads current head. One identity read names the head; nothing
        else is read. Use it as a context manager to close it. Next: ``cx.orient()`` to see
        what exists.
        """

        effective_environ: dict[str, str] = dict(os.environ)
        selected_env_file = resolve_env_file_path(env_file, environ=effective_environ)
        if selected_env_file is not None:
            effective_environ.update(
                merge_env_file(
                    selected_env_file,
                    base_environ=effective_environ,
                    explicit_transport=target is not None,
                    explicit_principal=(principal_id or "").strip() or None,
                )
            )

        context_path = (
            Path(context).expanduser().resolve()
            if context is not None
            else Path(
                effective_environ.get(
                    "CRUXIBLE_CLI_CONTEXT_PATH",
                    str(Path.home() / ".cruxible" / "client-context.json"),
                )
            )
            .expanduser()
            .resolve()
        )
        remembered: dict[str, object] = {}
        if context_path.is_file():
            loaded = json.loads(context_path.read_text(encoding="utf-8"))
            if not isinstance(loaded, dict):
                raise ValueError("Cruxible context must contain a JSON object")
            remembered = loaded
        explicit_url = target
        explicit_socket = None
        if target is not None and target.startswith("unix:"):
            explicit_url = None
            explicit_socket = target.removeprefix("unix:")
        resolved = resolve_context(
            server_url=explicit_url,
            server_socket=explicit_socket,
            instance_id=instance,
            workspace=workspace,
            environ=effective_environ,
            remembered=remembered,
        )
        if resolved.server_url is None and resolved.server_socket is None:
            raise ValueError("Cruxible connection requires a server target")
        if not resolved.instance_id:
            if resolved.instance_transport_mismatch:
                raise ContextResolutionError(resolved.instance_transport_mismatch)
            raise ValueError("Cruxible connection requires an instance")
        raw_token = (
            token.get_secret_value()
            if token is not None
            else effective_environ.get("CRUXIBLE_SERVER_BEARER_TOKEN")
        )
        if principal_id is None:
            principal_id = configured_principal_id(effective_environ)
        if (
            principal_id is None
            and raw_token is None
            and not (effective_environ.get(PRINCIPAL_KEY_ENV) or "").strip()
        ):
            # As the CLI does: act as the principal `cruxible init` (or `context
            # use --principal`) remembered for this instance on this endpoint,
            # unless the process names its own identity, key or credential. A
            # process holding its own key is never given another principal's
            # identity or token, and its principal is never inferred from the key.
            settings = remembered_principal_settings(
                remembered,
                instance_id=resolved.instance_id,
                server_url=resolved.server_url,
                server_socket=resolved.server_socket,
            )
            if settings is not None:
                principal_id = settings.principal_id
                raw_token = settings.token
        client = CruxibleClient(
            base_url=resolved.server_url,
            socket_path=resolved.server_socket,
            token=raw_token,
            principal_id=principal_id,
        )
        try:
            client_compatibility.check_daemon_compatibility(client)
            result = cls(
                client=client,
                instance_id=resolved.instance_id,
                workspace=resolved.workspace,
                access_profile=access_profile
                or AccessProfile(
                    profile_id="sdk-default",
                    permitted_access_classes=("instance", "public"),
                    disclose_restricted_existence=True,
                ),
                clock=lambda: datetime.now(UTC),
            )
            # A session needs only the current head, not an orientation of the
            # whole accepted world: one identity read names it. Orient
            # explicitly (``orient()`` / ``refresh()``) when the overview is wanted.
            result._context_path = context_path
            result._environ = dict(effective_environ) if selected_env_file is not None else None
            if at is None:
                result._coordinate = AcceptedCoordinate.model_validate(
                    client.whoami(resolved.instance_id).coordinate.model_dump(mode="json")
                )
            else:
                result._coordinate = result._read_coordinate(at)
                result._pinned = True
        except BaseException:
            client.close()
            raise
        return result

    @classmethod
    def _from_client(
        cls,
        client: CruxibleClient,
        *,
        instance_id: str,
        workspace: Path | None,
        access_profile: AccessProfile | None = None,
        clock: Any = None,
    ) -> Cruxible:
        result = cls(
            client=client,
            instance_id=instance_id,
            workspace=workspace,
            access_profile=access_profile
            or AccessProfile(
                profile_id="sdk-default",
                permitted_access_classes=("instance", "public"),
                disclose_restricted_existence=True,
            ),
            clock=clock or (lambda: datetime.now(UTC)),
        )
        result.refresh()
        return result

    def __repr__(self) -> str:
        # Safe on a half-built connection, and no I/O: what this handle holds.
        coordinate = getattr(self, "_coordinate", None)
        at = "no coordinate yet" if coordinate is None else f"at {coordinate.git_oid[:12]}"
        mode = "pinned" if getattr(self, "_pinned", False) else "live"
        return f"Cruxible({getattr(self, '_instance_id', '?')!r}, {at}, {mode})"

    def close(self) -> None:
        """Close the transport this connection owns.

        A borrowed ``at()`` context leaves it open. Next: ``Cruxible.connect()`` to open
        another.
        """

        if self._owns_client:
            self._client.close()

    def __enter__(self) -> Cruxible:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    @property
    def _workspace_root(self) -> Path:
        """This connection's workspace, or a typed refusal when it was opened without one."""

        if self._workspace is None:
            raise SourceSelectionError(
                f"{SourceSelectionError.code}: this connection has no workspace; "
                "connect with workspace= to read or write workspace files"
            )
        return self._workspace

    @property
    def _files(self) -> WorkspaceFiles:
        """Resolve the workspace file catalog the first time one is needed.

        Reads -- orientation, search, `world()` -- touch no working tree, so
        demanding a catalog at connect made every read depend on a writer's
        setup. The refusal is unchanged; it now lands on the first surface that
        actually selects from the workspace.
        """

        from cruxible_client.authoring.selectors import workspace_files

        self._workspace_files = workspace_files(self._workspace_root)
        return self._workspace_files

    @property
    def coordinate(self) -> AcceptedCoordinate:
        """The pinned coordinate, or the live client's last observed coordinate.

        This property performs no I/O. Live reads resolve current head in their
        own request, so this value is not a freshness check.

        Next: ``cx.at(cx.coordinate)`` to pin later reads to it, or ``cx.orient()`` to read
        current head.
        """
        if self._coordinate is None:
            raise ValueError("Cruxible has not installed an orientation coordinate")
        return self._coordinate

    _OID_PREFIX_RE = re.compile(r"^[0-9a-f]{12,64}$")
    _GEN_NUMBER_RE = re.compile(r"^[0-9]{1,11}$")
    _QUERY_CURSOR_OID_RE = re.compile(r"^[0-9a-f]{16}$")

    def at(self, coordinate: ReadAt) -> Cruxible:
        """Borrow a pinned context from a coordinate, its dict, or a Git OID.

        Full coordinates need no I/O. Short references resolve through head
        so an unknown or ambiguous Git OID cannot silently select a generation.

        Accepted reads, including World construction, stay at this coordinate.
        Writes still undergo current daemon admission and may reject stale input.
        The owning connection must remain open; closing this borrowed context
        does not close its parent's transport. Operational queues remain live.
        Calling ``at(...)`` with a different coordinate on an already-pinned
        session refuses; call ``cx.at(...)`` on the unpinned client instead.

        Next: any read on the returned context, e.g. ``cx.at(coordinate).get(ref)``.
        """
        target = self._read_coordinate(coordinate)
        result = Cruxible(
            client=self._client,
            instance_id=self._instance_id,
            workspace=self._workspace,
            access_profile=self._access_profile,
            clock=self._clock,
        )
        result._coordinate = target
        result._pinned = True
        if self._pinned:
            result._pin_verified = self._pin_verified
            result._pin_generation = self._pin_generation
        result._owns_client = False
        # The pinned context is the same connection: the same remembered context.
        result._context_path = self._context_path
        result._environ = self._environ
        return result

    @staticmethod
    def _is_full_coordinate(value: object) -> bool:
        return isinstance(value, AcceptedCoordinate) or (
            isinstance(getattr(value, "git_oid", None), str)
            and isinstance(getattr(value, "semantic_root", None), str)
            and isinstance(getattr(value, "generation_root", None), str)
            and isinstance(getattr(value, "compiler_digest", None), str)
        )

    def _pinned_conflict_error(
        self,
        requested: str,
        *,
        source: Literal["request", "reference", "cursor", "repin", "live_only"] = "request",
        operation: str | None = None,
    ) -> ValueError:
        pinned_oid = self.coordinate.git_oid
        if source == "live_only":
            op = operation or "this operation"
            return ValueError(
                f"this session is pinned to {pinned_oid}; {op} only reads the live head "
                f"({requested}) and does not support historical coordinates. Repair: call "
                f"{op} on the unpinned client, or open cx.at(target_coordinate) at the live head"
            )
        if source == "cursor":
            return ValueError(
                f"this session is pinned to {pinned_oid}; cannot continue a cursor from "
                f"conflicting coordinate {requested}. Repair: continue on the unpinned client, "
                "or open cx.at(target_coordinate) on the unpinned client"
            )
        if source == "reference":
            return ValueError(
                f"this session is pinned to {pinned_oid}; cannot use a reference from "
                f"conflicting coordinate {requested}. Repair: open cx.at(target_coordinate) "
                "on the unpinned client"
            )
        if source == "repin":
            return ValueError(
                f"this session is pinned to {pinned_oid}; cannot re-pin to conflicting "
                f"coordinate {requested}. Repair: call cx.at(target_coordinate) on the unpinned "
                "client"
            )
        return ValueError(
            f"this session is pinned to {pinned_oid}; cannot read at conflicting coordinate "
            f"{requested}. Repair: omit at= to read at the pinned coordinate, or open "
            "cx.at(target_coordinate) on the unpinned client"
        )

    def _verify_pinned_coordinate(self) -> AcceptedCoordinate:
        """Verify full pinned coordinate digests once against the daemon for OID-only routes."""
        pin = self.coordinate
        if not self._pin_verified:
            head = self._client.head(self._instance_id, at=_api_coordinate(pin))
            resolved = _coordinate(head.coordinate)
            if resolved != pin:
                raise self._pinned_conflict_error(
                    f"{resolved.git_oid} (different coordinate digest)",
                    source="request",
                )
            self._pin_verified = True
            self._pin_generation = head.generation
        return pin

    def _assert_pinned_is_live_head(self, operation: str) -> AcceptedCoordinate:
        """Ensure a live-only preview/status route never leaks a newer head on a pinned session."""
        pin = self._verify_pinned_coordinate()
        live_head = _coordinate(self._client.head(self._instance_id).coordinate)
        if live_head != pin:
            raise self._pinned_conflict_error(
                live_head.git_oid,
                source="live_only",
                operation=operation,
            )
        return pin

    def _resolve_read_selector(
        self,
        at: ReadAt | None = None,
        *,
        ref_coordinate: AcceptedCoordinate | None = None,
        source: Literal["request", "reference"] = "request",
    ) -> tuple[api.AcceptedCoordinate | None, str | None]:
        """Resolve an optional ``at=`` selector (and optional typed-ref coordinate).

        Returns ``(expected_coordinate, at_text)`` where at most one is set. On a
        pinned session, enforces ``self.coordinate`` across every selector form
        (full coordinates, ``GetCoordinate``, full/prefix git OIDs, generation
        numbers, and typed references) and refuses conflicting selectors before
        issuing any read.
        """
        if isinstance(at, Mapping):
            if set(at) == {"git_oid"}:
                oid = at["git_oid"]
                if not isinstance(oid, str) or not self._OID_PREFIX_RE.fullmatch(oid):
                    raise ValueError("git_oid must be a Git OID or an unambiguous 12+ hex prefix")
                if not self._pinned:
                    return self._client.head(self._instance_id, at=oid).coordinate, None
                at = oid
            elif set(at) == {"git_oid", "generation"}:
                at = GetCoordinate.model_validate(at)
            else:
                at = AcceptedCoordinate.model_validate(at)
        if self._pinned:
            pin = self.coordinate
            pin_api = _api_coordinate(pin)
            if ref_coordinate is not None:
                self._assert_coordinate(ref_coordinate, source="reference")
            if at is None:
                return pin_api, None
            if self._is_full_coordinate(at):
                cand = _coordinate(cast(api.AcceptedCoordinate, at))
                self._assert_coordinate(cand, source=source)
                return pin_api, None
            if isinstance(at, GetCoordinate):
                oid = at.git_oid
                if not (self._OID_PREFIX_RE.fullmatch(oid) and pin.git_oid.startswith(oid)):
                    raise self._pinned_conflict_error(
                        f"{oid} (generation {at.generation})", source=source
                    )
                # Resolve via daemon so ambiguous prefixes still refuse and generation is verified.
                head = self._client.head(self._instance_id, at=oid)
                resolved = _coordinate(head.coordinate)
                if resolved != pin:
                    raise self._pinned_conflict_error(
                        f"{oid} (generation {at.generation})", source=source
                    )
                if head.generation != at.generation:
                    raise self._pinned_conflict_error(
                        f"{oid} (generation {at.generation}, pinned generation is "
                        f"{head.generation})",
                        source=source,
                    )
                self._pin_verified = True
                self._pin_generation = head.generation
                return pin_api, None
            if isinstance(at, str):
                if at == pin.git_oid:
                    return pin_api, None
                if self._OID_PREFIX_RE.fullmatch(at):
                    if not pin.git_oid.startswith(at):
                        raise self._pinned_conflict_error(at, source=source)
                    # Resolve prefixes on the daemon so ambiguous prefixes still refuse.
                    head = self._client.head(self._instance_id, at=at)
                    resolved = _coordinate(head.coordinate)
                    if resolved != pin:
                        raise self._pinned_conflict_error(
                            f"{at} ({resolved.git_oid})", source=source
                        )
                    self._pin_verified = True
                    self._pin_generation = head.generation
                    return pin_api, None
                if self._GEN_NUMBER_RE.fullmatch(at):
                    head = self._client.head(self._instance_id, at=at)
                    resolved = _coordinate(head.coordinate)
                    if resolved == pin:
                        self._pin_verified = True
                        self._pin_generation = head.generation
                        return pin_api, None
                    raise self._pinned_conflict_error(
                        f"generation {at} ({resolved.git_oid})", source=source
                    )
                raise self._pinned_conflict_error(at, source=source)
            raise TypeError(f"unsupported at= coordinate selector: {type(at).__name__}")

        if at is None:
            if ref_coordinate is not None:
                return _api_coordinate(ref_coordinate), None
            return None, None
        if self._is_full_coordinate(at):
            return _api_coordinate(_coordinate(cast(api.AcceptedCoordinate, at))), None
        if isinstance(at, GetCoordinate):
            head = self._client.head(self._instance_id, at=at.git_oid)
            if head.generation != at.generation:
                raise ValueError(
                    f"Git OID {at.git_oid} resolves to generation {head.generation}, "
                    f"expected {at.generation}"
                )
            return head.coordinate, None
        if isinstance(at, str):
            return None, at
        raise TypeError(f"unsupported at= coordinate selector: {type(at).__name__}")

    def _read_coordinate(self, at: ReadAt) -> AcceptedCoordinate:
        expected, selector = self._resolve_read_selector(at)
        if expected is not None:
            return _coordinate(expected)
        if selector is None or not (
            self._OID_PREFIX_RE.fullmatch(selector) or self._GEN_NUMBER_RE.fullmatch(selector)
        ):
            raise ValueError("expected a Git OID, unambiguous 12+ hex prefix, or generation number")
        return _coordinate(self._client.head(self._instance_id, at=selector).coordinate)

    def _resolve_source_at(
        self,
        at: ReadAt | None = None,
    ) -> str | None:
        expected, at_text = self._resolve_read_selector(at)
        if self._pinned:
            return self._verify_pinned_coordinate().git_oid
        if expected is not None:
            return expected.git_oid
        return at_text

    def _assert_pinned_cursor(
        self,
        cursor: object,
        *,
        kind: Literal["query", "list", "since", "audit", "readings", "next"],
    ) -> None:
        """Refuse any continuation cursor bound to a different coordinate when pinned."""
        if not self._pinned or cursor is None:
            return
        if kind == "query":
            if isinstance(cursor, str):
                parts = cursor.split(".")
                if (
                    len(parts) == 6
                    and parts[0] == "q2"
                    and self._QUERY_CURSOR_OID_RE.fullmatch(parts[1])
                    and not self.coordinate.git_oid.startswith(parts[1])
                ):
                    raise self._pinned_conflict_error(parts[1], source="cursor")
            return
        if kind == "since":
            head_coord = (
                cursor.head_coordinate
                if isinstance(cursor, api.SinceCursor)
                else cursor.get("head_coordinate")
                if isinstance(cursor, Mapping)
                else None
            )
            if head_coord is not None and (
                isinstance(head_coord, Mapping) or self._is_full_coordinate(head_coord)
            ):
                try:
                    cand = _coordinate(cast(Any, head_coord))
                except Exception:  # noqa: BLE001
                    return
                self._assert_coordinate(cand, source="cursor")
            return
        if kind == "audit":
            audit_coord = (
                cursor.coordinate
                if isinstance(cursor, api.AuditCursor)
                else cursor.get("coordinate")
                if isinstance(cursor, Mapping)
                else None
            )
            if audit_coord is not None and (
                isinstance(audit_coord, Mapping) or self._is_full_coordinate(audit_coord)
            ):
                try:
                    cand = _coordinate(cast(Any, audit_coord))
                except Exception:  # noqa: BLE001
                    return
                self._assert_coordinate(cand, source="cursor")
            return
        if not isinstance(cursor, str):
            return
        import base64
        import binascii

        try:
            padded = cursor + "=" * (-len(cursor) % 4)
            payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
        except (UnicodeError, ValueError, binascii.Error):
            return
        if not isinstance(payload, dict):
            return
        if kind in ("readings", "next"):
            raw_at = payload.get("at")
            if isinstance(raw_at, Mapping):
                try:
                    cand = _coordinate(raw_at)
                except Exception:  # noqa: BLE001
                    return
                self._assert_coordinate(cand, source="cursor")
            return
        raw_coord = payload.get("coordinate")
        if not isinstance(raw_coord, Mapping):
            return
        git_oid = raw_coord.get("git_oid")
        if not isinstance(git_oid, str):
            return
        if git_oid != self.coordinate.git_oid:
            raise self._pinned_conflict_error(git_oid, source="cursor")
        for field_name in ("semantic_root", "generation_root", "compiler_digest"):
            val = raw_coord.get(field_name)
            if isinstance(val, str) and val != getattr(self.coordinate, field_name):
                raise self._pinned_conflict_error(
                    f"{git_oid} (different coordinate digest)", source="cursor"
                )

    def _read_at(
        self, coordinate: AcceptedCoordinate | None = None
    ) -> api.AcceptedCoordinate | None:
        if coordinate is not None:
            if self._pinned:
                self._assert_coordinate(coordinate, source="reference")
            return _api_coordinate(coordinate)
        return _api_coordinate(self.coordinate) if self._pinned else None

    def _observe_read(
        self,
        coordinate: AcceptedCoordinate,
        *,
        expected: api.AcceptedCoordinate | None,
        historical: bool = False,
    ) -> None:
        if expected is not None and coordinate != _coordinate(expected):
            raise ValueError("accepted read returned a different requested coordinate")
        if not self._pinned and not historical:
            self._coordinate = coordinate

    @property
    def vocabulary(self) -> Vocabulary:
        """The workspace's vocabulary file (``.cruxible/vocabulary.yaml``).

        Next: ``cx.vocabulary.export()``, edit the file, then ``cx.vocabulary.plan()`` and
        ``cx.vocabulary.apply()``.
        """

        from cruxible_client.authoring.vocabulary_file import Vocabulary

        return Vocabulary(self)

    @property
    def sources(self) -> Sources:
        """Governed source registry (``workspace``, ``remote``, ``snapshot``) and ``files.yaml``.

        Next: ``cx.sources.ingest(path)`` for detached snapshots, ``cx.sources.add(path)``
        for workspace/remote sources, ``cx.sources.list()``, or ``cx.sources.export()`` /
        ``plan()`` / ``apply()``.
        """

        from cruxible_client.authoring.source_file import Sources

        return Sources(self)

    @property
    def block(self) -> ProjectionBlocks:
        """Client-only declaration stamps; prose remains wholly agent-owned.

        Next: ``cx.block.sync()`` to check every declared block.
        """

        return ProjectionBlocks(self)

    @staticmethod
    def _typed_claim_view(view: api.ClaimViewRecord, identity: str = "") -> ClaimView:
        facts = {
            str(fact.get("schema_id")): fact.get("value")
            for fact in view.facts
            if isinstance(fact, Mapping)
        }
        statement = facts.get("cruxible.claim.statement")
        lifecycle = facts.get("cruxible.claim.lifecycle")
        verdict = facts.get("cruxible.claim.current_verdict")
        if not isinstance(statement, Mapping):
            raise ValueError(f"accepted Claim {identity} carries no statement fact")
        item = statement.get("object")
        object_value: object = None
        object_kind = ""
        if isinstance(item, Mapping):
            object_kind = str(item.get("kind", ""))
            if object_kind == "literal":
                object_value = item.get("value")
            elif object_kind == "subject":
                address = item.get("address")
                object_value = (
                    address.get("artifact_path") if isinstance(address, Mapping) else None
                )
        state = ""
        if isinstance(lifecycle, Mapping):
            inner = lifecycle.get("lifecycle")
            if isinstance(inner, Mapping):
                state = str(inner.get("state", ""))
        return ClaimView(
            claim_id=str(view.envelope.get("identity", identity)),
            revision=int(view.envelope.get("revision", 0)),
            subject=_address_path(statement.get("subject")),
            predicate=str(statement.get("predicate", "")),
            qualifier=cast(str | None, statement.get("qualifier")),
            role=str(statement.get("role", "")),
            object_kind=object_kind,
            value=object_value,
            lifecycle_state=state,
            verdict=(str(verdict.get("verdict", "")) if isinstance(verdict, Mapping) else ""),
            currency=(
                str(verdict.get("currency", "current"))
                if isinstance(verdict, Mapping)
                else "current"
            ),
            captures=tuple(
                CaptureRef(
                    capture_digest=account.capture_digest,
                    contract_address=capture_contract_path(
                        account.capture_contract_identity.removeprefix("CaptureContract:")
                    ),
                    coordinate=_coordinate(view.coordinate),
                    citation_role=account.citation_role,
                )
                for account in view.admission_accounts
            ),
        )

    def capture(
        self,
        capture: str | CaptureRef,
        *,
        max_bytes: int = 4 * 1024 * 1024,
        at: ReadAt | None = None,
    ) -> CaptureView:
        """Open retained evidence at this SDK coordinate, without refetching it.

        ``capture`` is a digest, a ``CAP-<12+ hex>`` handle or a ``CaptureRef``. Next:
        ``view.text`` or ``view.json()`` for the material, or pass ``view.ref`` as
        ``supported_by=``.
        """
        target = self.coordinate if at is None else self._read_coordinate(at)
        if isinstance(capture, CaptureRef) and capture.coordinate != target:
            if at is None or self._pinned:
                self._assert_coordinate(capture.coordinate)
            raise ValueError(
                "CaptureRef coordinate differs from at=. Pass its digest to read "
                "at another coordinate"
            )
        result = self._client.read_capture(
            self._instance_id,
            CaptureReadRequest(
                capture_digest=capture.capture_digest
                if isinstance(capture, CaptureRef)
                else capture,
                at=target,
                max_bytes=max_bytes,
            ),
        )
        self._observe_read(result.coordinate, expected=_api_coordinate(target), historical=True)
        return CaptureView(result=result)

    def verify_evidence(
        self,
        ref: str | CaptureRef | ClaimRef | SubjectRef,
        *,
        path: str | Path | None = None,
        lines: int | tuple[int, int] | None = None,
        byte_range: tuple[int, int] | None = None,
        content: bytes | None = None,
        at: ReadAt | None = None,
    ) -> EvidenceVerificationResult:
        """Compare a retained Capture with one supplied whole source.

        Pass a Capture handle, digest or Ref, or a Claim or Subject with one
        independent citation. Relative paths use the connection's workspace.
        The historical selector pins accepted evidence only. Source bytes must
        always be supplied explicitly. Lines are one-based inclusive, byte
        ranges zero-based half-open. Omit both to use the recorded selector.

        Next: check ``result.status`` and ``result.source_matches`` separately.
        Use ``cx.capture(result.capture_digest)`` to inspect available material.
        """
        from cruxible_client.authoring.evidence_verification import compare_capture
        from cruxible_client.contracts.get_reads import GetEvidence, GetSubjectEvidence

        if (content is None) == (path is None):
            raise ValueError("supply exactly one whole source via path= or content=")
        if lines is not None and byte_range is not None:
            raise ValueError("choose either lines= or byte_range=")
        capture: str | CaptureRef
        if isinstance(ref, CaptureRef):
            capture = ref
        elif isinstance(ref, str) and ref.removeprefix("Capture:").startswith(("CAP-", "sha256:")):
            capture = ref.removeprefix("Capture:")
        else:
            card = self.get(ref, detail="evidence", at=at)
            evidence = card.value
            if isinstance(evidence, GetSubjectEvidence):
                if evidence.withheld or any(item.withheld for item in evidence.captures):
                    return EvidenceVerificationResult(
                        "restricted", card.coordinate, reason="body_restricted"
                    )
                if evidence.truncated:
                    raise ValueError("truncated Subject evidence: pass an explicit Capture digest")
                refs = [item.digest for item in evidence.captures if item.origin == "independent"]
            elif isinstance(evidence, GetEvidence):
                refs = [item.capture for item in evidence.captures if item.origin == "independent"]
            else:
                raise ValueError("pass a Capture, Claim or Subject reference")
            if len(refs) != 1:
                raise ValueError(
                    f"found {len(refs)} independent citations: pass an explicit Capture digest"
                )
            capture = refs[0]
            at = card.coordinate
        view = self.capture(capture, at=at)
        if view.result.status != "verified":
            return EvidenceVerificationResult(
                view.result.status,
                view.accepted_coordinate,
                view.result.capture_digest,
                view.result.reason,
            )
        if path is not None:
            from cruxible_client._safe_files import read_regular_file

            source_path = Path(path).expanduser()
            if not source_path.is_absolute():
                source_path = self._workspace_root / source_path
            content = read_regular_file(source_path)
        if not isinstance(content, bytes):
            raise TypeError("content= must be the whole source as bytes")
        return compare_capture(view, content, lines=lines, byte_range=byte_range)

    def erase_capture(
        self,
        capture: str | CaptureRef,
        *,
        because: str,
        dry_run: bool | None = None,
        at: str | None = None,
    ) -> CaptureEraseResult:
        """Erase one Capture's retained body under its contract's erasure rule.

        The bytes are destroyed; the envelope, its contract and an erasure record
        (who, when, ``because``) stay, and Claims citing it read the evidence as
        erased. Only a contract that authorizes erasure allows it. It cannot be
        undone: the default previews (``status="would_erase"``); commit with
        ``dry_run=False, at=result.coordinate.digest``.

        Next: ``cx.erase_capture(capture, because=..., dry_run=False,
        at=preview.coordinate.digest)``; then ``cx.rebind(claim, capture=fresh)`` for
        each Claim in ``result.left_without_evidence``.
        """
        result = self._client.erase_capture(
            self._instance_id,
            CaptureEraseRequest(
                capture_digest=capture.capture_digest
                if isinstance(capture, CaptureRef)
                else capture,
                because=because,
                dry_run=dry_run,
                at=at,
            ),
        )
        return result

    def predictions(self, claim: str | ClaimVersionReference) -> api.ResolutionContractsResult:
        """List the accepted predictions that test one Claim version, retired ones included.

        ``claim`` is a Claim ID (``CLM-...``); the daemon resolves its version at
        this connection's coordinate. An exact ``ClaimVersionReference`` names one
        version directly. A prediction is stored as a resolution contract.

        Next: ``cx.settle(contract, observation=...)`` once an observation is accepted.
        """
        return self._client.list_predictions(
            self._instance_id,
            request=api.ResolutionContractsRequest(hypothesis=claim, at=self.coordinate),
        )

    def predict(self, contract: ResolutionContract | ResolutionContractInput) -> Prediction:
        """Propose a governed test of an accepted Claim.

        The contract's ``hypothesis`` may be a Claim ID (``ResolutionContractInput``);
        the daemon pins the exact accepted version it resolves to.

        Next: ``prediction.proposal.review()``, then approve and ``activate()`` it.
        """
        result = self._client.predict(self._instance_id, request=PredictRequest(contract=contract))
        view = AuthoringIntentView.model_validate(result.intent)
        return Prediction(
            self,
            contract_identity=result.contract_identity,
            contract_digest=result.contract_digest,
            intent_id=view.intent.intent_id,
            proposal_id=result.proposal_id,
        )

    def settle(
        self,
        prediction: str | ResolutionContractReference,
        *,
        observation: str | ClaimVersionReference,
        trigger_event: TriggerEventReference | None = None,
        terminal_run_id: str | None = None,
        terminal_record_digest: str | None = None,
    ) -> PredictionSettlement:
        """Settle a prediction from an accepted observation, both named by ID.

        ``prediction`` is the contract name or a bound window's ``RSC-...`` id
        (as ``next`` names it); ``observation`` is the settling Claim's ID. The
        daemon resolves the exact contract, window and Claim version. Exact
        references are accepted as the advanced form.

        Next: ``cx.next(expiring_within=...)``; a settled window leaves the queue.
        """
        if (terminal_run_id is None) != (terminal_record_digest is None):
            raise ValueError("terminal settlement requires its run and record digest")
        contract = None if isinstance(prediction, str) else prediction
        route = prediction if isinstance(prediction, str) else prediction.identity.name
        if terminal_run_id is None and isinstance(observation, str):
            request = api.SettleRequest(
                observation=observation, contract=contract, trigger_event=trigger_event
            )
        else:
            evidence = (
                ObservationSettlementEvidence(claim=observation)
                if terminal_run_id is None
                else TerminalSettlementEvidence(
                    claim=observation,
                    run_id=terminal_run_id,
                    terminal_record_digest=cast(str, terminal_record_digest),
                )
            )
            request = api.SettleRequest(
                contract=contract, trigger_event=trigger_event, evidence=evidence
            )
        result = self._client.settle_prediction(self._instance_id, route, request=request)
        outcome = result.resolution.get("settlement_outcome")
        if not isinstance(outcome, bool):
            raise ValueError("settlement response omitted its mechanical outcome")
        return PredictionSettlement(
            prediction_id=result.prediction_id, outcome=outcome, relation=result.relation
        )

    def proposal(self, proposal_id: str) -> Proposal:
        """Return a handle for an existing proposal without creating or approving it.

        Next: ``proposal.review()``, then ``proposal.approve(...)`` and
        ``proposal.activate()``.
        """
        return Proposal(self, proposal_id)

    def refresh_workspace(
        self,
        *,
        at: ReadAt | None = None,
    ) -> api.FloorRefreshResult:
        """Pull the configured floor, at the accepted head unless ``at`` pins one.

        The pull for setups the daemon does not deliver to (a remote daemon,
        delivery off, MCP library mode). A daemon that delivers this workspace's
        floor is its only writer: over the local socket it writes now (head only);
        over TCP the refresh reports failed rather than writing a second copy.
        Reports the coordinate written, or a failed/not_configured status. Does
        not advance this connection's read coordinate or check projection blocks;
        use block.sync() for that.

        Next: grep ``.cruxible/floor/current/`` for what it wrote.
        """

        coordinate = self._read_at() if at is None else self._read_coordinate(at)
        return refresh_workspace_floor(
            self._client, self._instance_id, workspace=self._workspace_root, at=coordinate
        )

    def activate(self, proposal_id: str) -> api.ProposalActivationResult:
        """Activate one proposal: the daemon settles it, nothing local is written.

        The daemon's floor-refresh trigger delivers the floor to a local
        workspace it serves; elsewhere ``cx.refresh_workspace()`` pulls it.
        The receipt's coordinate becomes this live connection's last observation.
        Subsequent live reads select current head; use at(receipt.accepted_coordinate)
        for exact readback. Explicitly pinned contexts and World snapshots stay fixed.

        Returns an ``ActivationReceipt``, or a ``ProposalRecompiled`` when the
        approved candidate's base moved and it landed at the head as a new
        proposal (``proposal_id``) to review. A proposal whose approvals are not
        in is refused (``cruxible.approval.requirement_unsatisfied``) and left as
        it is.

        Next: ``cx.at(receipt.accepted_coordinate)`` to read exactly what was accepted.
        """

        try:
            receipt = self._client.activate_proposal(self._instance_id, proposal_id)
        except api.errors.ProposalStale as exc:
            if (
                exc.reason != "cruxible.repin.workspace_observation_required"
                or not exc.required_workspace_sources
            ):
                raise
            observed, _scanned = observe_next_workspace_with_coverage(
                self._client,
                self._instance_id,
                self._workspace_root,
                only_source_ids=frozenset(exc.required_workspace_sources),
                resolve_coordinate=lambda: self._client.whoami(self._instance_id).coordinate,
            )
            receipt = self._client.activate_proposal(
                self._instance_id,
                proposal_id,
                workspace_observation=observed,
            )
        if isinstance(receipt, api.ActivationReceipt):
            self._observe_activation(receipt)
        return receipt

    def _observe_activation(self, receipt: api.ActivationReceipt | None) -> None:
        """An accepted activation's coordinate becomes this connection's last observation."""
        if (
            receipt is not None
            and receipt.status == "accepted"
            and receipt.accepted_coordinate is not None
        ):
            self._observe_read(_coordinate(receipt.accepted_coordinate), expected=None)

    def proposals(
        self,
        *,
        status: Literal["open", "awaiting_readmit", "settled", "incomplete"] | None = None,
        limit: int | None = None,
        cursor: str | None = None,
    ) -> api.ProposalList:
        """One page of proposals, oldest admission first; follow ``next_cursor`` while truncated.

        Next: ``cx.get(entry.proposal_id)`` to read one, or ``cx.proposal(id).review()``.
        """

        return self._client.list_proposals(
            self._instance_id, status=status, limit=limit, cursor=cursor
        )

    def refresh(self) -> api.Head:
        """Re-read the accepted head (a pinned context re-reads its own coordinate).

        Next: Cruxible.orient() to map state, Cruxible.query() for rows, or Cruxible.get().
        """

        requested = self._read_at() if self._pinned else None
        head = self._client.head(self._instance_id, at=requested)
        self._observe_read(_coordinate(head.coordinate.model_dump(mode="json")), expected=requested)
        self._coordinate = _coordinate(head.coordinate.model_dump(mode="json"))
        return head

    @property
    def files(self) -> WorkspaceCatalog:
        """The workspace's file catalog and file bundle workflows: ``cx.files``.

        Supports ``add``, ``remove``, ``compile``, ``check``, and ``propose`` matching
        ``cruxible files``. Next: ``cx.file(path)`` selects passages from a registered file.
        """

        from cruxible_client.authoring.files import WorkspaceCatalog

        return WorkspaceCatalog(self._workspace_root, _cx=self)

    def file(self, path: str | Path) -> FileSelector:
        """Select text or passages from a registered workspace file for coverage or evidence.

        Validates file existence and records the file's exact byte digest immediately.
        Selections from ``cx.file(path).lines(start, end)`` / ``.bytes(start, end)`` work
        directly with ``cx.coverage(passage)`` for any valid range, while citation-only
        checks (nonblank, uniqueness, size limit) run when used as ``cite=passage``.
        Stale selections are refused if the file changes on disk.

        Next: call ``.lines(start, end)``, ``.section(...)``, ``.anchor(...)``, or
        ``.bytes(start, end)``, then pass the selection to ``cx.coverage(...)`` or
        ``tx.put(..., cite=...)``.
        """

        from cruxible_client._safe_files import read_regular_file
        from cruxible_client.authoring.files import catalog_step
        from cruxible_client.authoring.source_file import (
            load_source_file,
            resolve_workspace_sources,
        )
        from cruxible_client.contracts.workspace_layout import workspace_path

        root = self._workspace_root
        raw = str(path)
        source_at = self._resolve_source_at(None) if self._pinned else None
        resolved = resolve_workspace_sources(
            root, client=self._client, instance_id=self._instance_id, at=source_at
        )

        def _open_selector(local_p: Path, sid: str) -> FileSelector:
            try:
                data = read_regular_file(local_p)
            except OSError as exc:
                raise SourceSelectionError(f"could not read {path!s}: {exc}") from exc
            return FileSelector(
                path=local_p,
                source_id=sid,
                content=data,
                _workspace=root,
                _defer_citation_checks=True,
                _track_file_drift=True,
            )

        if raw in resolved:
            _shown, local_p = resolved[raw]
            return _open_selector(local_p, raw)
        candidate = Path(path).expanduser()
        target = candidate.resolve() if candidate.is_absolute() else (root / candidate).resolve()
        if target.is_relative_to(root) and any(
            part.casefold() in {".cruxible", ".git"} for part in target.relative_to(root).parts
        ):
            raise SourceSelectionError(
                f"cruxible.doc.protected_path: {path!s} targets a protected directory; "
                "choose a workspace file outside .cruxible and .git"
            )
        matches = [
            (sid, local_p) for sid, (_shown, local_p) in resolved.items() if local_p == target
        ]
        if len(matches) == 1:
            sid, local_p = matches[0]
            return _open_selector(local_p, sid)
        for catalog_path in (workspace_path(root, "files.yaml"), root / "files.yaml"):
            if catalog_path.is_file():
                if self._pinned:
                    try:
                        _entries, is_legacy = load_source_file(catalog_path)
                    except Exception:  # noqa: BLE001
                        is_legacy = False
                    if not is_legacy:
                        break
                selected = self._files.select(path)
                return FileSelector(
                    path=selected.path,
                    source_id=selected.source_id,
                    content=selected.content,
                    _workspace=root,
                    _defer_citation_checks=True,
                    _track_file_drift=True,
                )
        raise SourceSelectionError(
            f"{path!s} cannot be selected: it is not registered as a workspace source. "
            f"Repair: {catalog_step('sdk', 'add', str(path))} registers this file, then "
            f"cx.file({str(path)!r}) selects from it"
        )

    def coverage(
        self,
        *targets: CoverageTarget,
        bindings: Mapping[str, str] | None = None,
        all_files: bool = False,
        at: ReadAt | None = None,
        only_observed_sources: bool = True,
    ) -> CoverageReport:
        """Resolve which accepted Claims govern workspace files or file selections.

        Accepts workspace paths (including ``PATH:START-END``), ``cx.file(...).lines(...)`` /
        ``.section(...)`` / ``.anchor(...)`` / ``.bytes(...)`` selections, ``FileSelector``
        handles, batches/sequences of targets, or ``all_files=True``. Returns a typed
        :class:`CoverageReport` exposing ``affected_claims``, ``cited_passages``,
        ``completeness``, and ``health``.

        Next: inspect ``report.affected_claims`` or ``report.cited_passages``, then
        update or rebind Claims with ``cx.tx(...)``.
        """
        from cruxible_client.authoring.coverage_sdk import resolve_sdk_coverage

        if isinstance(at, (Mapping, GetCoordinate)):
            at = self._read_coordinate(at)
        return resolve_sdk_coverage(
            self,
            *targets,
            bindings=bindings,
            all_files=all_files,
            at=at,
            only_observed_sources=only_observed_sources,
        )

    def snapshot(
        self,
        spec_or_path: str | Path,
        *,
        source_id: str | None = None,
        anchor: str | None = None,
        lines: tuple[int, int] | str | None = None,
        section: str | tuple[str, ...] | None = None,
        whole: bool = False,
        replace: bool = False,
        media_type: str | None = None,
    ) -> SnapshotEvidence:
        """Build a ``SnapshotEvidence`` citing a local/external file or registered snapshot slot.

        Accepts ``PATH``, ``PATH#ANCHOR``, ``PATH:START-END``, or an already-ingested
        ``source_id`` (optionally with ``#ANCHOR`` / ``:START-END`` or ``section=``).
        Next: pass it as ``evidence=`` to ``cx.tx(...)`` (via ``cite(...)``), ``cx.set(...)``,
        ``cx.add(...)``, or ``cx.rebind(...)``.
        """

        spec = str(spec_or_path)
        section_tuple = (
            tuple(part for part in section.split("/") if part)
            if isinstance(section, str)
            else section
        )
        parsed_lines: tuple[int, int] | None = None
        if isinstance(lines, str):
            start_s, dash, end_s = lines.partition("-")
            if not start_s.isdigit():
                raise ValueError(f"invalid line range {lines!r}; expected START or START-END")
            start_i = int(start_s)
            if dash:
                if not end_s.isdigit():
                    raise ValueError(f"invalid line range {lines!r}; expected START-END")
                end_i = int(end_s)
            else:
                end_i = start_i
            parsed_lines = (start_i, end_i)
        elif lines is not None:
            parsed_lines = lines
        if anchor is not None or parsed_lines is not None or whole:
            return SnapshotEvidence(
                snapshot=spec,
                source_id=source_id,
                anchor=anchor,
                lines=parsed_lines,
                section=section_tuple,
                whole=whole,
                replace=replace,
                media_type=media_type,
            )
        return SnapshotEvidence.parse(
            spec,
            source_id=source_id,
            section=section_tuple,
            replace=replace,
            media_type=media_type,
        )

    def tx(
        self,
        *,
        because: str,
        dry_run: bool = False,
        accept: WriteAccept | bool = "if_allowed",
        at: WriteAt | _Unset = _UNSET,
    ) -> Tx:
        """Open an atomic single-proposal transaction context manager.

        Stages ``tx.schema(...)``, ``tx.put(...)``, ``tx.update(...)``,
        ``tx.retire(...)``, ``tx.rebind(...)``, and ``tx.stage(pipe, ...)`` into
        one canonical proposal submitted on clean exit. Refusals always raise
        ``TxRefusalError``.
        Next: inspect ``tx.receipt`` after exiting the ``with`` block.
        """

        from cruxible_client.authoring.tx import Tx

        return Tx(
            self,
            because=because,
            dry_run=dry_run,
            accept=accept,
            at=self._write_at(at),
            _default_at=isinstance(at, _Unset) and not self._pinned,
        )

    def target(
        self,
        model_or_kind: type[Any] | str,
        *,
        fields: Sequence[str] | Mapping[str, str] | None = None,
        create: Literal["never", "if_absent"] = "if_absent",
        role: Any = None,
        replaces: Sequence[Any] | None = None,
        key: Mapping[str, str] | None = None,
        records: str | None = None,
    ) -> PipelineTarget:
        """Build a typed ``PipelineTarget`` from a ``Subject`` subclass or accepted kind name.

        Next: pass the returned ``PipelineTarget`` to ``cx.pipeline(..., outputs=...)``.
        """

        from cruxible_client.authoring.pipeline import build_subject_pipeline_target

        return build_subject_pipeline_target(
            self,
            model_or_kind,
            fields=fields,
            create=create,
            role=role,
            replaces=replaces,
            key=key,
            records=records,
        )

    def stub(self) -> str:
        """Render this instance's accepted vocabulary as a compact ``schema.py`` module.

        Next: save to ``.cruxible/schema.py`` and check with ``cruxible python --check``.
        """

        from cruxible_client.authoring.schema_stub import render_schema_stub_for

        return render_schema_stub_for(
            self._client,
            self._instance_id,
            workspace=self._workspace,
            at=self._read_at(),
        )

    # -- declarative pipelines -------------------------------------------------

    @staticmethod
    def file_input(
        name: str = "source",
        *,
        capture_contract: str | None = None,
        logical_source: str | None = None,
        path_param: str = "path",
        path: str | None = None,
        workspace: str | None = None,
        description: str | None = None,
        optional: bool = False,
        model: Any = None,
    ) -> FilePipelineInput:
        """Declare one workspace file input acquired via ``workspace.file@1`` for a pipeline.

        Derives default ``capture_contract`` and ``logical_source`` from ``name`` when omitted,
        and enforces ``model=`` identically in local ``pipe.test(...)`` and live execution.

        Next: pass the returned input to ``cx.pipeline(..., inputs=...)``.
        """
        eff_cc = f"{name}.raw" if capture_contract is None else capture_contract
        eff_logical = logical_source
        if eff_logical is None:
            eff_logical = (
                eff_cc.removeprefix("CaptureContract:") if isinstance(eff_cc, str) else name
            )
        return FilePipelineInput(
            name=name,
            capture_contract=eff_cc,
            logical_source=eff_logical,
            path_param=path_param,
            path=path,
            optional=optional,
            model=model,
            workspace=workspace,
            description=description,
            _cc_inferred=capture_contract is None,
        )

    @staticmethod
    def files_input(
        name: str,
        *,
        glob: str,
        capture_contract: str | None = None,
        logical_source: str | None = None,
        max_files: int = 100,
        workspace: str | None = None,
        model: Any = None,
    ) -> FilePipelineInput:
        """Read a bounded workspace glob into a path-ordered list of CaptureViews.

        A reducer reads a member's path with ``view.coordinate["relative_path"]``.
        Pass ``model=`` to validate every matched file identically locally and live.

        Next: pass the returned input to ``cx.pipeline(..., inputs=...)``.
        """
        return FilePipelineInput(
            name=name,
            glob=glob,
            max_files=max_files,
            workspace=workspace,
            model=model,
            capture_contract=name if capture_contract is None else capture_contract,
            logical_source=name if logical_source is None else logical_source,
        )

    @staticmethod
    def source_input(
        name: str = "source",
        *,
        capture_contract: str,
        source_id: str | None = None,
        param: str | None = None,
        logical_source: str | None = None,
        workspace: str | None = None,
        max_age: str | timedelta | None = None,
        on_stale: Literal["refuse", "omit"] | None = None,
        on_unavailable: Literal["refuse", "omit"] | None = None,
        on_oversized: Literal["refuse", "omit"] | None = None,
        origins: Sequence[str] | None = None,
        description: str | None = None,
    ) -> SourcePipelineInput:
        """Declare one governed Capture input (direct or workspace/snapshot/remote Source).

        Next: pass the returned input to ``cx.pipeline(..., inputs=...)``.
        """

        max_age_str: str | None = None
        if isinstance(max_age, timedelta):
            total_us = round(max_age.total_seconds() * 1_000_000)
            if total_us <= 0:
                raise ValueError("source_input max_age must be positive")
            if total_us % 1_000_000 == 0:
                max_age_str = f"PT{total_us // 1_000_000}S"
            else:
                frac = f"{total_us % 1_000_000:06d}".rstrip("0")
                max_age_str = f"PT{total_us // 1_000_000}.{frac}S"
        elif isinstance(max_age, str):
            max_age_str = max_age

        return SourcePipelineInput(
            name=name,
            capture_contract=capture_contract,
            source_id=source_id,
            param=param,
            logical_source=logical_source,
            workspace=workspace,
            max_age=max_age_str,
            on_stale=on_stale,
            on_unavailable=on_unavailable,
            on_oversized=on_oversized,
            origins=None if origins is None else tuple(origins),
            description=description,
        )

    def admit_source_capture(
        self,
        source_id: str,
        *,
        capture_contract: str,
        content: bytes | str | None = None,
        logical_source: str | None = None,
        observed_at: datetime | None = None,
        uri: str | None = None,
        workspace: str | None = None,
        max_age: str | timedelta | None = None,
    ) -> Any:
        """Admit one verified external observation under a live governed SourceRegistration.

        Next: ``cx.line(name).evaluate()`` or ``cx.next()`` to dispatch bound Lines.
        """

        import base64

        from cruxible_client.contracts.captures import CanonicalDuration
        from cruxible_client.contracts.sources import SourceCaptureAdmissionRequest

        content_b64: str | None = None
        if content is not None:
            raw = content.encode("utf-8") if isinstance(content, str) else bytes(content)
            content_b64 = base64.b64encode(raw).decode("ascii")
        max_age_val: Any = max_age
        if isinstance(max_age, timedelta):
            total_us = round(max_age.total_seconds() * 1_000_000)
            if total_us <= 0:
                raise ValueError("max_age must be positive")
            max_age_val = CanonicalDuration(microseconds=total_us)
        req = SourceCaptureAdmissionRequest(
            capture_contract=capture_contract.removeprefix("CaptureContract:"),
            logical_source=logical_source,
            content_base64=content_b64,
            observed_at=observed_at,
            uri=uri,
            workspace=workspace,
            max_age=max_age_val,
        )
        return self._client.admit_source_capture(self._instance_id, source_id, req)

    @staticmethod
    def state_input(
        name: str = "state",
        *,
        query: str | None = None,
        claim_type: _PredicateSelector | None = None,
        model: type[Any] | None = None,
        field: str | None = None,
        fields: Sequence[str] | None = None,
        subject: str | Ref[Any] | None = None,
        subject_kind: _KindSelector | None = None,
        subject_param: str | None = None,
        params: Mapping[str, str] | None = None,
        all: int | None = None,
        max_rows: int | None = None,
        description: str | None = None,
    ) -> StatePipelineInput:
        """Declare one accepted-state query, Claim view, or typed Subject model read input.

        Pass ``model=Model`` (optionally with ``fields=[...]``, ``subject=...``,
        ``all=`` / ``max_rows=``) to auto-synthesize a governed ``QueryDefinition``
        and row contract returning uniform ``list[dict]`` rows with ``subject_id``
        and present model fields. Pass ``model=Model, field="attr"`` for the
        single-field Claim-view path, or pass ``query=`` / ``claim_type=`` directly.

        Next: pass the returned input to ``cx.pipeline(..., inputs=...)``.
        """
        from cruxible_client.authoring.pipeline import PipelineError, _is_subject_type
        from cruxible_client.authoring.schema import Ref

        if all is not None and max_rows is not None and all != max_rows:
            raise PipelineError(
                f"state_input {name!r}: pass either all= or max_rows=, not conflicting values "
                f"({all!r} vs {max_rows!r})"
            )
        resolved_all = max_rows if max_rows is not None else all

        resolved_claim_type = None if claim_type is None else _predicate_name(claim_type)
        subject_kind = None if subject_kind is None else _kind_name(subject_kind)
        resolved_kind = subject_kind
        resolved_model: type[Any] | None = None
        resolved_fields: tuple[str, ...] | None = None

        if field is not None and fields is not None:
            raise PipelineError(f"state_input {name!r}: do not combine field= with fields=")

        if model is not None:
            if not _is_subject_type(model):
                raise PipelineError(
                    f"state_input {name!r}: model= must be a Subject subclass, got {model!r}"
                )
            if query is not None or claim_type is not None:
                raise PipelineError(
                    f"state_input {name!r}: do not combine model= with query= or claim_type="
                )
            model_kind = model.subject_kind()
            if subject_kind is not None and subject_kind != model_kind:
                raise PipelineError(
                    f"state_input {name!r}: subject_kind={subject_kind!r} conflicts with "
                    f"{model.__name__}.subject_kind() ({model_kind!r})"
                )
            model_fields = model.subject_fields()
            if field is not None:
                if field in model_fields:
                    resolved_claim_type = model_fields[field].predicate
                elif field == "id" and not model.key_fields() and not model.minted:
                    resolved_claim_type = f"{model_kind}.id"
                else:
                    avail = ", ".join(sorted(model_fields)) or "none"
                    raise PipelineError(
                        f"state_input {name!r}: {model.__name__} has no field {field!r} "
                        f"(available: {avail})"
                    )
            else:
                if params:
                    raise PipelineError(
                        f"state_input {name!r}: do not combine multi-field model= with params="
                    )
                if fields is not None:
                    if isinstance(fields, (str, bytes)):
                        raise PipelineError(
                            f"state_input {name!r}: fields= must be a sequence of field names, "
                            f"not {type(fields).__name__}"
                        )
                    selected = tuple(dict.fromkeys(fields))
                    if not selected:
                        raise PipelineError(f"state_input {name!r}: fields= must not be empty")
                    avail = ", ".join(sorted(model_fields)) or "none"
                    for fname in selected:
                        if fname not in model_fields:
                            raise PipelineError(
                                f"state_input {name!r}: {model.__name__} has no field {fname!r} "
                                f"(available: {avail})"
                            )
                    resolved_fields = selected
                else:
                    resolved_fields = tuple(model_fields.keys())
                resolved_model = model
            resolved_kind = model_kind
        else:
            if field is not None:
                raise PipelineError(f"state_input {name!r}: field= requires model=")
            if fields is not None:
                raise PipelineError(f"state_input {name!r}: fields= requires model=")

        resolved_subject: str | None
        if isinstance(subject, Ref):
            if resolved_kind is not None and subject.kind != resolved_kind:
                raise PipelineError(
                    f"state_input {name!r}: subject {subject!r} kind {subject.kind!r} "
                    f"conflicts with subject_kind {resolved_kind!r}"
                )
            if resolved_kind is None:
                resolved_kind = subject.kind
            resolved_subject = subject.id
        else:
            resolved_subject = subject

        return StatePipelineInput(
            name=name,
            query=query,
            claim_type=resolved_claim_type,
            model=resolved_model,
            fields=resolved_fields,
            subject=resolved_subject,
            subject_kind=resolved_kind,
            subject_param=subject_param,
            params=tuple(sorted((params or {}).items())),
            all=resolved_all,
            description=description,
        )

    def pipeline(
        self,
        name: str,
        *,
        inputs: PipelineInput | Sequence[PipelineInput] | Mapping[str, PipelineInput],
        outputs: PipelineTarget
        | EmitSpec
        | Sequence[PipelineTarget | EmitSpec]
        | Mapping[str, PipelineTarget | EmitSpec]
        | None = None,
        output: PipelineTarget | EmitSpec | None = None,
        fn: Callable[..., Any] | None = None,
        steps: Mapping[str, DeriveSpec] | None = None,
        refusals: type[Refusals]
        | Sequence[str | PipelineRefusalSpec]
        | Mapping[str, str | Mapping[str, Any]] = (),
        description: str | None = None,
        rationale: str | None = None,
        capture_contract: str | None = None,
        update_claim_type_evidence: bool = True,
        hard_caps: ProcedureLimits | None = None,
        decoding_limits: Mapping[str, int] | None = None,
    ) -> Pipeline:
        """Build a declarative pipeline anchored on explicit ``Emit(...)`` targets and inputs.

        Deterministically synthesizes row Contracts, derived CaptureContract(s),
        wrapper Contracts, pure Capability(s), optional refusal Contract, additive
        ClaimType evidence admission rules, and Procedure graph at one accepted
        coordinate. Pass ``fn=`` for a single Python reducer or ``steps={name: Derive(...)}``
        for composable multi-step reducers, along with explicit ``output=Emit(...)`` or
        ``outputs={...}``.

        Next: ``pipe.test(**inputs)``, ``pipe.plan(cx, line_name=..., expires=...)``,
        or ``with cx.tx(because=...) as tx: tx.stage(pipe, line_name=..., expires=...)``.
        """

        return Pipeline(
            self,
            name=name,
            inputs=inputs,
            outputs=outputs,
            output=output,
            fn=fn,
            steps=steps,
            refusals=refusals,
            description=description,
            rationale=rationale,
            capture_contract=capture_contract,
            update_claim_type_evidence=update_claim_type_evidence,
            hard_caps=hard_caps,
            decoding_limits=decoding_limits,
        )

    # -- the write verbs -------------------------------------------------------

    def _write_at(self, at: WriteAt | _Unset) -> api.AcceptedCoordinate | str | None:
        """The read coordinate a write names: by default this context's own."""

        if isinstance(at, _Unset):
            return None if self._coordinate is None else _api_coordinate(self.coordinate)
        if self._pinned:
            if at is None or at == "head":
                raise self._pinned_conflict_error(
                    "head" if at == "head" else "None (live head)",
                    source="request",
                )
            expected, _at_text = self._resolve_read_selector(at, source="request")
            assert expected is not None
            return expected
        if at is None or at == "head":
            return None
        if isinstance(at, str):
            return at
        return api.AcceptedCoordinate.model_validate(at.model_dump(mode="json"))

    def _write(self, request: WriteRequest) -> WriteOutcome:
        """Send one write and answer its outcome, or raise its refusal."""
        from cruxible_client.authoring.selectors import (
            verify_observed_locked_selections,
            verify_request_selection_observations,
        )

        verify_request_selection_observations(
            request,
            workspace=self._workspace_root,
            client=self._client,
            instance_id=self._instance_id,
        )

        def _submit(observed: WriteRequest) -> WriteOutcome:
            verify_observed_locked_selections(
                request,
                observed,
                workspace=self._workspace_root,
                client=self._client,
                instance_id=self._instance_id,
            )
            outcome = self._client.write(self._instance_id, request=observed)
            if (
                outcome.refused
                and outcome.required_workspace_sources
                and observed.workspace_observation is None
            ):
                workspace_observation, _scanned = observe_next_workspace_with_coverage(
                    self._client,
                    self._instance_id,
                    self._workspace_root,
                    only_source_ids=frozenset(outcome.required_workspace_sources),
                    resolve_coordinate=lambda: self._client.whoami(self._instance_id).coordinate,
                )
                verify_observed_locked_selections(
                    request,
                    observed,
                    workspace=self._workspace_root,
                    client=self._client,
                    instance_id=self._instance_id,
                )
                outcome = self._client.write(
                    self._instance_id,
                    request=observed.model_copy(
                        update={"workspace_observation": workspace_observation}
                    ),
                )
            return outcome

        outcome = write_workspace(
            request,
            workspace=self._workspace_root,
            submit=_submit,
            client=self._client,
            instance_id=self._instance_id,
        )
        return self._written(outcome)

    def _written(self, outcome: WriteOutcome) -> WriteOutcome:
        pinned = outcome.accepted_coordinate
        if outcome.status == "accepted" and pinned is not None:
            self._observe_read(_coordinate(pinned), expected=None)
        if not outcome.refused:
            return outcome
        refusal = outcome.refusal
        if (
            refusal is not None
            and normalize_code(refusal.code) == "cruxible.write.slot_changed"
            and pinned
        ):
            # The refusal showed the value the slot holds now; setting again
            # replaces that value, which is its repair.
            self._observe_read(_coordinate(pinned), expected=None)
        raise WriteRefusalError(
            "cruxible.write.refused" if refusal is None else refusal.code,
            "the write refused" if refusal is None else refusal.message,
            change=None if refusal is None else refusal.change,
            candidates=() if refusal is None else refusal.candidates,
            repair_line=None if refusal is None else refusal.repair,
            field_path=None if refusal is None else refusal.field_path,
            outcome=outcome,
        )

    def section(
        self,
        file: str,
        heading_path: tuple[str, ...] | None = None,
        *,
        text: str | None = None,
        heading: str | None = None,
        body: str = "",
        under: str | tuple[str, ...] | None = None,
        replace: bool = False,
        expect: str | None = None,
    ) -> AuthoredSection:
        """Carry a new section's text as evidence for one typed write.

        ``cx.section(file, heading="slug", body="...", under="Notes")`` names
        the heading once (``under`` is a heading, or a path such as
        ``("Notes", "2026")``): the heading line is written at the depth its place
        needs, and the cited path is ``(*under, heading)``. With
        ``replace=True`` it replaces that section's body. Without ``under`` a
        new section goes under the file's title when its first heading is its
        only H1 (``# Notes`` over the whole file), else at the root; the
        citation follows where it lands. The longer form
        gives the cited ``heading_path`` and ``text`` starting with the heading
        line. ``replace=True`` with ``heading_path`` replaces it (empty:
        preamble). ``expect`` checks the prior subtree digest on replace. An
        appended section leaves one blank line after it.
        Next: ``subject.set(status=..., evidence=section, because=...)``; inspect
        ``outcome.docs`` for file conflicts even after a Claim was admitted.
        """
        if expect is not None and not replace:
            raise ValueError("expect is only available for a replacement")
        given = under is not None
        under = _under(under or ())
        operation: DocOp
        if heading is not None:
            if heading_path is not None or text is not None:
                raise TypeError(
                    "section() takes heading= and body= (the path is under + heading), "
                    "or heading_path and text=, not both"
                )
            heading_path = (*under, heading)
            if not replace and not given:
                # The parent is read when the write runs (a file's one H1, else
                # the root): the citation names the operation, which knows.
                ref = (
                    "section-"
                    + hashlib.sha256(json.dumps([file, heading, body]).encode("utf-8")).hexdigest()[
                        :12
                    ]
                )
                return AuthoredSection(
                    AppendSection(id=ref, file=file, heading=heading, text=body),
                    SectionEvidence(ref=ref),
                )
            operation = (
                ReplaceSection(
                    file=file, section=heading_path, heading=heading, text=body, expect=expect
                )
                if replace
                else AppendSection(file=file, under=under, heading=heading, text=body)
            )
        else:
            if heading_path is None or text is None:
                raise TypeError(
                    "section() needs heading= (and body=), or heading_path and text= "
                    "starting with the heading line"
                )
            if body:
                raise TypeError("body= goes with heading=; with heading_path, pass text=")
            operation = (
                ReplaceSection(file=file, section=heading_path, text=text, expect=expect)
                if replace
                else AppendSection(file=file, under=under, text=text)
            )
        return AuthoredSection(operation, SectionEvidence(file=file, section=heading_path))

    def note(
        self,
        file: str,
        *,
        text: str,
        about: Sequence[str | SubjectRef | Ref[Any]],
        because: str,
        under: str | tuple[str, ...] | None = None,
        heading: str | None = None,
        dry_run: bool = False,
        accept: WriteAccept = "if_allowed",
        at: WriteAt | _Unset = _UNSET,
    ) -> WriteOutcome:
        """Append a section to ``file`` and link it ``about`` Subjects: a note, not a Claim.

        One write: the append plus an about change on the new section, under
        the same governance as any write; the file is written once admitted.
        ``text`` starts with the section's heading, or ``heading=`` names it
        once and ``text`` is its body. Backlinks on each Subject list the note,
        and say when the section changes after it. Without ``under`` a
        ``heading=`` note goes under the file's title when its first heading is
        its only H1, else at the root.
        Next: ``cx.backlinks(subject)``.
        """

        subjects = tuple(_write_subject(item) for item in about)
        return self._write(
            WriteRequest(
                because=because,
                docs=(_note_append(file, under=under, text=text, heading=heading),),
                changes=(AboutChange(ref="note", subjects=subjects),),
                dry_run=dry_run,
                accept=write_accept(accept),
                at=self._write_at(at),
                surface="sdk",
                full_coordinate=True,
            )
        )

    def link(
        self,
        source: str,
        *,
        about: Sequence[str | SubjectRef | Ref[Any]] = (),
        guides: Sequence[_PredicateSelector | ClaimTypeRef] = (),
        unlink: bool = False,
        because: str | None = None,
        proposal_name: str | None = None,
        dry_run: bool = False,
        accept: WriteAccept = "if_allowed",
        at: WriteAt | _Unset = _UNSET,
    ) -> WriteOutcome | GuidanceLinkOutcome:
        """Link a section ``about`` Subjects (a note), or a registered page as guidance.

        ``link("notes.md#Triage", about=[subject], because=...)`` links that
        existing section about Subjects: a write (value lane), shown by
        ``cx.backlinks(subject)``. ``link("guide.md", guides=["ClaimType:p"])``
        links the whole registered page to a ClaimType or Procedure as its
        review guidance (definition lane): recorded on the file's catalog entry
        and proposed as the Document's next revision, shown by proposal review.
        ``source`` names the file by path or catalog name. ``unlink=True``
        removes the named links. Mismatched arguments raise
        ``WriteRefusalError`` (``cruxible.link.*``) saying which link is which.
        Next: ``cx.backlinks(...)``.
        """

        from cruxible_client.authoring.links import LINK_ONE_LANE, about_link_request, link_guides

        if bool(about) == bool(guides):
            raise WriteRefusalError(
                LINK_ONE_LANE,
                "link takes about= (a section's note) or guides= (a page's guidance), "
                + ("not both" if about else "and got neither"),
                repair_line='cx.link("FILE#Heading", about=[...], because=...) or '
                'cx.link("FILE", guides=["ClaimType:NAME"])',
            )
        if about:
            if because is None:
                raise TypeError("an about= link records a note: give it because=")
            return self._write(
                about_link_request(
                    source,
                    subjects=tuple(_write_subject(item) for item in about),
                    unlink=unlink,
                    because=because,
                    dry_run=dry_run,
                    accept=write_accept(accept),
                    at=self._write_at(at),
                    surface="sdk",
                ).model_copy(update={"full_coordinate": True})
            )
        if because is not None:
            raise TypeError("because= goes with about=; a guides= link is a Document proposal")
        # The context's coordinate by default, as every write; at=None opts out.
        pinned = self._write_at(at)
        guided = link_guides(
            self._client,
            self._instance_id,
            workspace=self._workspace_root,
            source=source,
            guides=tuple(
                f"ClaimType:{item.address}"
                if isinstance(item, ClaimTypeRef)
                else (f"ClaimType:{_predicate_name(item)}" if isinstance(item, tuple) else item)
                for item in guides
            ),
            unlink=unlink,
            proposal_name=proposal_name,
            dry_run=dry_run,
            accept=write_accept(accept),
            at=pinned.git_oid if isinstance(pinned, api.AcceptedCoordinate) else pinned,
            surface="sdk",
        )
        landed = guided.proposal.outcome
        if isinstance(landed, api.AuthoringLanded):
            self._observe_read(_coordinate(landed.accepted_coordinate), expected=None)
        return guided

    def backlinks(
        self,
        ref: str | SubjectRef | ClaimTypeRef | None = None,
        *,
        file: str | None = None,
        section: tuple[str, ...] | None = None,
        limit: int = 25,
        cursor: str | None = None,
    ) -> BacklinksResult:
        """What points into one target, one page at this context's coordinate.

        ``ref`` a Subject: the notes about it, Documents linked about it, and the
        workspace sections its live Claims cite. ``ref`` a ClaimType or
        Procedure: the Documents that guide it. ``file`` alone: the live Claims
        citing that file or governed source across all citation kinds. ``file``
        and ``section``: the live Claims resting on that section. Section rows
        carry ``drift`` against the workspace file as it is now.
        Next: ``cx.get(link.source)``; ``next_cursor`` continues a cut page.
        """

        from cruxible_client.authoring.backlink_sections import observe_drift, section_source

        text: str | None
        ref_coord: AcceptedCoordinate | None = None
        if ref is None or isinstance(ref, str):
            text = ref
        elif isinstance(ref, SubjectRef):
            text = ref.address
            ref_coord = ref.coordinate
        else:
            text = f"ClaimType:{ref.address}"
            ref_coord = ref.coordinate
        if self._pinned:
            if ref_coord is not None:
                self._assert_coordinate(ref_coord, source="reference")
            self._assert_pinned_cursor(cursor, kind="list")
            if file is not None:
                self._verify_pinned_coordinate()
        at_coord = None if self._coordinate is None else _api_coordinate(self.coordinate)
        request = BacklinksRequest(
            ref=text,
            file=(
                None
                if file is None
                else section_source(
                    self._workspace_root,
                    file,
                    client=self._client,
                    instance_id=self._instance_id,
                    at=at_coord,
                    cursor=cursor,
                    allow_multiple=(section is None),
                )
            ),
            section=section,
            limit=limit,
            cursor=cursor,
            at=at_coord,
            surface="sdk",
        )
        raw = self._client.backlinks(self._instance_id, request=request)
        if self._pinned and not self.coordinate.git_oid.startswith(raw.coordinate.git_oid):
            raise ValueError("accepted read returned a different requested coordinate")
        return observe_drift(
            raw,
            self._workspace_root,
            client=self._client,
            instance_id=self._instance_id,
            at=self._resolve_source_at(None) if self._pinned else raw.coordinate,
        )

    def set(
        self,
        subject: str | SubjectRef | Ref[Any],
        field: _PredicateSelector | ClaimTypeRef,
        value: _WriteValueInput,
        *,
        because: str,
        evidence: _WriteEvidence | None = None,
        role: WriteRole | None = None,
        contend: bool = False,
        expect: WriteExpect | None = None,
        based_on: _BasedOn | None = None,
        dry_run: bool = False,
        accept: WriteAccept = "if_allowed",
        at: WriteAt | _Unset = _UNSET,
    ) -> WriteOutcome:
        """Put one value in one field of one Subject, replacing the live value.

        The Claim it replaces is found for you, and a missing Subject of a known
        kind is added. It accepts in the same call when policy lets you
        (``accept="never"`` only proposes); ``dry_run`` checks everything and
        writes nothing. By default it refuses when the field changed since this
        context's coordinate; ``expect`` compares by value instead: it refuses
        unless the field holds that value now (a list for several, ``[]`` for
        none). ``value=NoneValue(none=None)`` states that the field holds
        nothing (a none, on a ClaimType that declares an inverse; cite evidence
        its inverse rules admit). A refusal raises ``WriteRefusalError``; check
        ``outcome.warnings`` for a verdict that is not supported. ``based_on``
        names the Claims the value was judged from: each is pinned at its current
        version, and a later revision or retirement of one flags this value in
        ``next`` (``claim_dependency_stale``) without retiring it. Omitted, a
        revision keeps its pins; ``[]`` drops them.

        Next: ``outcome.next`` names what is still needed; ``cx.get(f"{subject}")`` reads
        the value back with its verdict.
        """

        docs, wire_evidence = _resolve_sdk_evidence(evidence, workspace=self._workspace)
        if docs:
            return self._write(
                WriteRequest(
                    because=because,
                    docs=docs,
                    changes=(
                        SetChange(
                            subject=_write_subject(subject),
                            field=_write_field(subject, field),
                            value=_write_value(value),
                            evidence=wire_evidence,
                            role=role,
                            contend=contend,
                            expect=_write_expect(expect),
                            based_on=_based_on(based_on),
                        ),
                    ),
                    dry_run=dry_run,
                    accept=write_accept(accept),
                    at=self._write_at(at),
                    surface="sdk",
                    full_coordinate=True,
                )
            )
        request = SetRequest(
            subject=_write_subject(subject),
            field=_write_field(subject, field),
            value=_write_value(value),
            because=because,
            evidence=wire_evidence,
            role=role,
            contend=contend,
            expect=_write_expect(expect),
            based_on=_based_on(based_on),
            dry_run=dry_run,
            accept=write_accept(accept),
            at=self._write_at(at),
            surface="sdk",
            full_coordinate=True,
        )
        if isinstance(request.evidence, FileEvidence | SectionEvidence | SnapshotEvidence | tuple):
            # Through the workspace write, as add and write: cited workspace files
            # and snapshots (single or multi-citation) are observed here and auto-registered.
            return self._write(as_write_request(request))
        return self._written(
            self._client.write(self._instance_id, request=as_write_request(request))
        )

    def add(
        self,
        subject: str | SubjectRef | Ref[Any],
        field: _PredicateSelector | ClaimTypeRef,
        value: _WriteValueInput,
        *,
        because: str,
        evidence: _WriteEvidence | None = None,
        role: WriteRole | None = None,
        expect_absent: bool = False,
        based_on: _BasedOn | None = None,
        dry_run: bool = False,
        accept: WriteAccept = "if_allowed",
        at: WriteAt | _Unset = _UNSET,
    ) -> WriteOutcome:
        """Add one value to a many-valued field of one Subject, beside the values there.

        As ``set`` for the rest: a missing Subject of a known kind is added, it
        accepts in the same call when policy lets you, and ``dry_run`` writes
        nothing. A value already there is answered as done (``expect_absent=True``
        refuses instead). ``value=NoneValue(none=KEY)`` adds a none: the field
        does not hold KEY (retire a value it holds in the same ``changes()``
        batch). A refusal raises ``WriteRefusalError``.

        Next: ``outcome.next`` names what is still needed; ``cx.get(f"{subject}")`` reads
        the values back.
        """

        docs, wire_evidence = _resolve_sdk_evidence(evidence, workspace=self._workspace)
        # The workspace write observes file and section evidence on this side.
        request = WriteRequest(
            because=because,
            changes=(
                AddChange(
                    subject=_write_subject(subject),
                    field=_write_field(subject, field),
                    value=_write_value(value),
                    evidence=wire_evidence,
                    role=role,
                    expect_absent=expect_absent,
                    based_on=_based_on(based_on),
                ),
            ),
            dry_run=dry_run,
            accept=write_accept(accept),
            at=self._write_at(at),
            surface="sdk",
            full_coordinate=True,
        )
        if docs:
            request = request.model_copy(update={"docs": docs})
        return self._write(request)

    def rebind(
        self,
        claim: str | ClaimRef | SlotRef | tuple[Ref[Any], str] | None = None,
        *,
        because: str,
        file: str | None = None,
        section: str | None = None,
        snapshot: str | None = None,
        snapshot_id: str | None = None,
        snapshot_section: str | None = None,
        snapshot_replace: bool = False,
        capture: str | CaptureRef | None = None,
        from_capture: str | CaptureRef | None = None,
        citation: str | None = None,
        dry_run: bool = False,
        accept: WriteAccept = "if_allowed",
        at: WriteAt | _Unset = _UNSET,
    ) -> WriteOutcome:
        """Re-cite a Claim on the text it rests on now, a snapshot, or a fresh Capture.

        Name the new text as ``file="FILE#ANCHOR"``, ``section="FILE#Heading/Path"``,
        ``snapshot="PATH[#ANCHOR|:LINES]"`` (or an already-ingested snapshot source_id),
        or a fresh Capture as ``capture=`` (a digest, ``CAP-`` handle or ``CaptureRef``)
        under the same CaptureContract as the citation it replaces: how a Claim whose
        Capture was erased moves onto a new observation. ``citation`` (12+ hex) picks
        which citation is replaced when more than one matches. The statement is
        not restated: the Claim keeps its value and ID, and its history shows one
        ``rebound`` revision. A refusal raises ``WriteRefusalError``.

        ``from_capture=`` instead of ``claim`` re-binds every live Claim citing
        that Capture onto the supplied evidence in one write (at most 500): one outcome
        per Claim.

        Next: ``outcome.next``; ``cx.get(claim, detail="history")`` shows the re-bind.
        """

        change = RebindChange(
            target=_rebind_target(claim),
            from_capture=(
                from_capture.capture_digest
                if isinstance(from_capture, CaptureRef)
                else from_capture
            ),
            citation=citation,
            evidence=rebind_evidence(
                file=file,
                section=section,
                snapshot=snapshot,
                snapshot_id=snapshot_id,
                snapshot_section=snapshot_section,
                snapshot_replace=snapshot_replace,
                capture=capture.capture_digest if isinstance(capture, CaptureRef) else capture,
                workspace=self._workspace_root,
            ),
        )
        return self._write(
            WriteRequest(
                because=because,
                changes=(change,),
                dry_run=dry_run,
                accept=write_accept(accept),
                at=self._write_at(at),
                surface="sdk",
                full_coordinate=True,
            )
        )

    def repin(
        self,
        targets: str
        | ClaimRef
        | SubjectRef
        | SlotRef
        | Ref[Any]
        | tuple[Ref[Any], str]
        | Sequence[str | ClaimRef | SubjectRef | SlotRef | Ref[Any] | tuple[Ref[Any], str]]
        | None = None,
        *,
        all_stale: bool = False,
        from_upstream: str | ClaimRef | SlotRef | tuple[Ref[Any], str] | None = None,
        allow_value_changed: bool = False,
        because: str,
        dry_run: bool = False,
        accept: WriteAccept = "if_allowed",
        at: WriteAt | _Unset = _UNSET,
    ) -> RepinOutcome:
        """Re-pin stale ``based-on`` Claims onto current upstream versions in one atomic closure.

        Pass explicit ``targets`` (Claim IDs, ``kind/id#field`` slots, or whole
        Subject refs), ``all_stale=True`` for bulk meaning-preserving repins, or
        ``from_upstream=`` to repin stale dependents of one upstream Claim.
        Preserves each repinned Claim's complete statement, backing, citations,
        and non-``based-on`` pins without manufacturing a re-observation or
        re-bind, and traverses reverse ``based-on`` edges so affected
        grandchildren settle in one atomic write (at most 500 revisions).

        Edges whose upstream canonical value or governed meaning changed
        (including enum member descriptions, ordered enum rank, role, qualifier,
        or effective interval) classify as ``value_changed`` and require
        ``allow_value_changed=True`` with unambiguous Claim targets (never
        whole-Subject expansion, ``all_stale=True``, or ``from_upstream=``).
        Retired, contested, non-supported, or historically unverified upstreams
        classify as ``retired_or_unverified`` and are always refused. Claims
        whose own evidence is stale, drifted, contested, or loses version-bound
        attestations on an authored successor are blocked and left untouched.
        A refusal raises ``WriteRefusalError`` with the ``RepinOutcome`` attached.

        Next: ``outcome.next``; ``cx.next(reason="claim_dependency_stale")`` confirms
        repaired ``based-on`` edges cleared.
        """

        normalized_targets: tuple[str, ...]
        if targets is None:
            normalized_targets = ()
        elif isinstance(targets, (str, ClaimRef, SubjectRef, SlotRef, Ref)):
            normalized_targets = (_repin_target(targets),)
        elif (
            isinstance(targets, tuple)
            and len(targets) == 2
            and isinstance(targets[0], Ref)
            and isinstance(targets[1], str)
        ):
            normalized_targets = (_repin_target((targets[0], targets[1])),)
        else:
            normalized_targets = tuple(_repin_target(item) for item in targets)

        upstream_ref = None if from_upstream is None else _repin_target(from_upstream)
        request = RepinRequest(
            targets=normalized_targets,
            all_stale=all_stale,
            from_upstream=upstream_ref,
            allow_value_changed=allow_value_changed,
            because=because,
            dry_run=dry_run,
            accept=write_accept(accept),
            at=self._write_at(at),
            surface="sdk",
            full_coordinate=True,
        )
        outcome = self._client.repin(self._instance_id, request=request)
        if outcome.refused and outcome.required_workspace_sources:
            workspace_observation, _scanned = observe_next_workspace_with_coverage(
                self._client,
                self._instance_id,
                self._workspace_root,
                only_source_ids=frozenset(outcome.required_workspace_sources),
                resolve_coordinate=lambda: self._client.whoami(self._instance_id).coordinate,
            )
            outcome = self._client.repin(
                self._instance_id,
                request=request.model_copy(update={"workspace_observation": workspace_observation}),
            )
        pinned = outcome.accepted_coordinate
        if outcome.status == "accepted" and pinned is not None:
            self._observe_read(_coordinate(pinned), expected=None)
        if not outcome.refused:
            return outcome
        refusal = outcome.refusal
        if (
            refusal is not None
            and normalize_code(refusal.code) == "cruxible.repin.inputs_moved"
            and pinned is not None
        ):
            self._observe_read(_coordinate(pinned), expected=None)
        raise WriteRefusalError(
            "cruxible.repin.refused" if refusal is None else refusal.code,
            "the repin refused" if refusal is None else refusal.message,
            change=None if refusal is None else refusal.change,
            candidates=() if refusal is None else refusal.candidates,
            repair_line=None if refusal is None else refusal.repair,
            field_path=None if refusal is None else refusal.field_path,
            outcome=outcome,
        )

    def retire(
        self,
        target: str | ClaimRef | SubjectRef | SlotRef | Ref[Any] | tuple[Ref[Any], str],
        *,
        because: str,
        reason: WriteRetireReason = "was-rescinded",
        expect: WriteExpect | None = None,
        with_claims: bool = False,
        dry_run: bool = False,
        accept: WriteAccept = "if_allowed",
        at: WriteAt | _Unset = _UNSET,
    ) -> WriteOutcome:
        """End one live Claim (by ID or ``SlotRef(subject=..., field=...)``) or a Subject.

        Claims that depend on it retire with it, in one change set. ``expect``
        refuses unless its field holds that value now (every live value, as a
        list, for a many-valued field). A Subject (``kind/id``) retires with its
        key Claims; its other live Claims only with ``with_claims=True``; Claims of
        other Subjects whose value it is refuse the write until re-pointed or
        retired.

        Next: ``outcome.next`` names what is still needed; ``cx.get(ref, detail="history")``
        shows the retirement.
        """

        request = RetireRequest(
            target=_write_target(target),
            because=because,
            reason=reason,
            expect=_write_expect(expect),
            with_claims=with_claims,
            dry_run=dry_run,
            accept=write_accept(accept),
            at=self._write_at(at),
            surface="sdk",
            full_coordinate=True,
        )
        return self._written(
            self._client.write(self._instance_id, request=as_write_request(request))
        )

    def sql(
        self,
        query: str,
        params: Sequence[api.SqlParam] = (),
        *,
        limit: int = api.SQL_DEFAULT_LIMIT,
        at: ReadAt | None = None,
        timeout_ms: int = api.SQL_DEFAULT_TIMEOUT_MS,
    ) -> api.SqlReadResponse:
        """Run one bounded, CTE-safe read-only SQL ``SELECT`` over logical projection views.

        Exposed views: ``claims``, ``subjects``, ``claim_types``, ``subject_kinds``,
        ``pins``, ``sources``, ``capture_contracts``, ``citations`` (restricted
        locators redacted unless caller holds ``cruxible_body_read_restricted``),
        and per-kind views ``v_<kind>`` (and non-colliding ``<kind_with_underscores>``).

        Next: inspect ``result.rows`` or ``cx.get(ref)`` on a returned Subject or Claim ID.
        """
        expected, at_text = self._resolve_read_selector(at)
        prepared_at: AcceptedCoordinate | str | None = (
            at_text
            if at_text is not None
            else None
            if expected is None
            else AcceptedCoordinate.model_validate(expected.model_dump(mode="json"))
        )
        request = api.SqlReadRequest(
            sql=query,
            params=tuple(params),
            limit=limit,
            at=prepared_at,
            timeout_ms=timeout_ms,
        )
        result = self._client.sql(self._instance_id, request=request)
        coordinate = AcceptedCoordinate.model_validate(result.coordinate.model_dump(mode="json"))
        self._observe_read(coordinate, expected=expected, historical=at is not None)
        return result

    def query(
        self,
        kind: _KindSelector | None = None,
        *,
        where: Sequence[QueryFilter | Mapping[str, object]] | None = None,
        contains: str | None = None,
        select: Sequence[_PredicateSelector] | None = None,
        follow: Sequence[
            QueryFollow
            | Mapping[str, _PredicateSelector]
            | tuple[_PredicateSelector, str]
            | tuple[_PredicateSelector, str, QueryFollowDirection]
        ]
        | None = None,
        order_by: Sequence[_PredicateSelector] | None = None,
        limit: int = api.QUERY_DEFAULT_LIMIT,
        cursor: str | None = None,
        spec: QueryDefinitionSpec | None = None,
        name: str | QueryRef | None = None,
        params: Mapping[str, object] | None = None,
        at: ReadAt | None = None,
        evaluation_time: datetime | str | None = None,
        status: Sequence[QueryClaimStatus] = ("live",),
        claims: bool = False,
        budgets: QueryBudgets | None = None,
        receipt: QueryReceiptDetail = "compact",
    ) -> QueryResult:
        """Answer any question over accepted state: one page of values with flags.

        Exactly one mode: ``kind`` and/or ``contains`` (compact, with ``where``
        filters such as ``{"field": "adoption_state", "eq": "adopted"}``,
        ``select``, ``follow`` and ``order_by``), a ``spec``, or a query ``name``
        with ``params``. ``next_page()`` continues a truncated answer.

        ``kind`` is a Subject kind or a definition kind, which lists the
        accepted definitions with typed columns: ``ClaimType``, ``Procedure``,
        ``Trigger``, ``Line``, ``SubjectKind`` (identity rule, live Subjects,
        kit), ``CaptureContract`` (sources, grade, the ClaimTypes admitting or
        requiring it), ``ProcedureMandate`` (grant, scope, condition, state,
        expiry) or ``QueryDefinition`` (parameters, result shape), e.g.
        ``cx.query("SubjectKind", where=[{"field": "subjects", "gt": 0}])``.

        A follow is ``(field, alias)`` forward along the kind's own predicate, or
        ``(field, alias, "reverse")`` backwards along another kind's predicate
        that points at this kind, e.g. ``("dev.batch.delivers", "batch",
        "reverse")`` from ``dev.roadmap_item``; a mapping or ``QueryFollow``
        with ``direction`` works too.

        Next: ``result.next_page()`` while truncated; ``cx.get(ref)`` on any row's ref or
        Claim ID for its evidence and history.
        """

        follows = [
            dict(zip(("field", "as", "direction"), item, strict=False))
            if isinstance(item, tuple)
            else item
            for item in follow or ()
        ]
        request = api.QueryRequest.model_validate(
            {
                "kind": None if kind is None else _kind_name(kind),
                "where": tuple(_query_field(f) for f in filters_from_mappings(where or ())),
                "contains": contains,
                "select": tuple(_predicate_name(f) for f in select or ()),
                "follow": [
                    item.model_dump(mode="json", by_alias=True)
                    if isinstance(item, QueryFollow)
                    else _query_field(dict(item))
                    for item in follows
                ],
                "order_by": tuple(_predicate_name(f) for f in order_by or ()),
                "limit": limit,
                "cursor": cursor,
                "spec": spec,
                "name": None if name is None else _address(name, RefKind.QUERY),
                "params": None if params is None else dict(params),
                "status": tuple(status),
                "claims": claims,
                "budgets": budgets,
                "receipt": receipt,
            }
        )
        return self._run_query_request(
            request,
            at=at,
            ref_coordinate=name.coordinate if isinstance(name, QueryRef) else None,
            evaluation_time=evaluation_time,
        )

    def _run_query_request(
        self,
        request: api.QueryRequest,
        *,
        at: ReadAt | None = None,
        ref_coordinate: AcceptedCoordinate | None = None,
        evaluation_time: datetime | str | None = None,
    ) -> QueryResult:
        expected, at_text = self._resolve_read_selector(at, ref_coordinate=ref_coordinate)
        self._assert_pinned_cursor(request.cursor, kind="query")
        # A continuation keeps the instant its first page pinned; only a new
        # query takes the connection clock.
        when = (
            evaluation_time
            if evaluation_time is not None or request.cursor is not None
            else self._evaluation_time()
        )
        prepared = request.model_copy(
            update={
                "at": (
                    at_text
                    if at_text is not None
                    else None
                    if expected is None
                    else AcceptedCoordinate.model_validate(expected.model_dump(mode="json"))
                ),
                "evaluation_time": (
                    datetime.fromisoformat(when.replace("Z", "+00:00"))
                    if isinstance(when, str)
                    else when
                ),
            }
        )
        page = self._client.query(self._instance_id, request=prepared)
        coordinate = AcceptedCoordinate.model_validate(
            page.receipt.coordinate.model_dump(mode="json")
        )
        self._observe_read(
            coordinate, expected=expected, historical=at is not None or ref_coordinate is not None
        )

        def fetch(next_cursor: str) -> QueryResult:
            return self._run_query_request(
                prepared.model_copy(update={"cursor": next_cursor}),
                at=coordinate,
                evaluation_time=prepared.evaluation_time,
            )

        return QueryResult(page, fetch=fetch)

    def accepted_procedure(self, procedure: str | ProcedureRef) -> Procedure:
        """A handle on one accepted Procedure, read lazily.

        Next: ``procedure.run(input=procedure.input(...))``, or ``cx.get(procedure.ref)``
        for its readiness and track record.
        """

        name = _address(procedure, RefKind.PROCEDURE)
        requested = self._read_at(
            procedure.coordinate if isinstance(procedure, ProcedureRef) else None
        )
        return Procedure(self, name, None if requested is None else _coordinate(requested))

    def line(self, name: str) -> Line:
        """A handle on one accepted Line by name: enable, disable, run, evaluate, dispatch.

        Next: ``cx.line(name).enable()`` so its Triggers run it, ``.run()`` for one manual
        run now, or ``cx.get(f"Line:{name}")`` for its enablement, Triggers and runs.
        """

        return Line(self, name.removeprefix("Line:"))

    def replay(self, run_id: str) -> api.ProcedureRunReplayResult:
        """Re-execute a recorded run's pinned original Provider code on its historical inputs.

        Strictly read-only: executes on the daemon against the run's bound coordinate,
        historical evidence, and evaluation instant without proposing, settling, or mutating
        accepted state. Refuses restricted, erased, or missing historical material without
        substituting current data.

        Next: Check ``result.matched`` and compare ``result.recorded`` vs ``result.replayed``,
        or test candidate reducer code with ``pipe.test(cx, from_run=run_id)``.
        """

        return self._client.procedure_run_replay(self._instance_id, run_id)

    def runbook(self, name: str) -> Runbook:
        """A handle on one accepted Runbook by name: preview it, or run it now.

        Next: ``cx.runbook(name).preview()`` for what each step reads and writes,
        then ``.run()``.
        """

        return Runbook(self, name.removeprefix("Runbook:"))

    def whoami(self) -> api.WhoAmI:
        """Who this connection acts as, whether it can author here, and why not.

        ``can_author`` and ``authoring_refusal`` carry the code, detail and repair
        authoring would return. Next: the refusal's repair, when there is one.
        """

        return self._client.whoami(self._instance_id)

    def signer(
        self, principal_id: str | None = None, *, key: str | Path | None = None
    ) -> LocalEd25519ApprovalSigner:
        """The local approval signer of one principal (default: who this connection acts as).

        The key is found as the CLI and the MCP server find it: ``key``, else
        ``CRUXIBLE_PRINCIPAL_KEY`` unless ``CRUXIBLE_PRINCIPAL_ID`` names another
        principal, else the settings `cruxible init` or `cruxible principal add`
        remembered for that principal on this instance, else the folder's
        identity record when it names it. It must sit outside the workspace.
        Nothing is read from the daemon to open it: ``approve`` checks the key
        against the signer's registered principal in its challenge and refuses
        one the instance does not hold, or an unknown principal, signing
        nothing. With no key found it raises ``SigningKeyError`` naming the repair.

        Next: ``cx.proposal(ID).approve(signer=cx.signer("reviewer"), reviewed=review)``.
        """

        from cruxible_client.contracts.errors import SigningKeyError

        who = principal_id if principal_id is not None else self.whoami().actor_id
        if who is None:
            raise SigningKeyError(
                "this connection acts as no principal, so it has no signer of its own; "
                "repair: pass the principal, as cx.signer('reviewer')"
            )
        who = who.removeprefix("Principal:")
        found = principal_key(
            who,
            instance_id=self._instance_id,
            server_url=self._client.base_url,
            server_socket=self._client.socket_path,
            explicit=key,
            environ=self._environ,
            # The context this connection was opened with, as it reads now.
            remembered=remembered_context(self._environ, path=self._context_path),
            folder=self._workspace,
        )
        if found is None:
            raise SigningKeyError(principal_key_missing(who, client="sdk"))
        # No registry read: the key file is opened and its custody checked here,
        # and the approval checks it against the principal record in the
        # daemon's challenge (an unknown principal refuses there).
        return LocalEd25519ApprovalSigner.from_key(
            signer_id=who,
            private_key_path=found.private_key_path,
            forbidden_roots=() if self._workspace is None else (self._workspace,),
        )

    def attestation_signer(
        self, principal_id: str | None = None, *, key: str | Path | None = None
    ) -> LocalEd25519ClaimAttestationSigner:
        """The local Claim-attestation signer of one principal (default: this connection's actor).

        Strictly distinct from ``cx.signer()`` (proposal approval signing): this signer
        signs ``ClaimAttestationV1`` statements for ``cx.attest(...)`` and cannot sign
        proposal approvals. The key is found through the same lookup as ``cx.signer()``
        (``key``, else ``CRUXIBLE_PRINCIPAL_KEY`` unless ``CRUXIBLE_PRINCIPAL_ID`` names
        another principal, else remembered settings, folder identity, or default key
        directory) and must sit outside the workspace and daemon state root. Opening it
        reads nothing from the principal registry; ``cx.attest(...)`` verifies it against
        the authenticated actor's registered principal before signing.

        Next: ``cx.attest(Ref(Model, id), field="status", stance="support")`` or pass
        ``signer=cx.attestation_signer()`` explicitly.
        """

        from cruxible_client.contracts.errors import SigningKeyError
        from cruxible_client.errors import InstanceScopeError

        who = principal_id if principal_id is not None else self.whoami().actor_id
        if who is None:
            raise LocalClaimAttestationKeyUnavailable(
                f"{LocalClaimAttestationKeyUnavailable.error_code}: "
                "this connection acts as no principal, so it has no attestation signer of its "
                "own; repair: pass the principal, as cx.attestation_signer('operator')"
            )
        who = who.removeprefix("Principal:")
        found = principal_key(
            who,
            instance_id=self._instance_id,
            server_url=self._client.base_url,
            server_socket=self._client.socket_path,
            explicit=key,
            environ=self._environ,
            remembered=remembered_context(self._environ, path=self._context_path),
            folder=self._workspace,
        )
        if found is None:
            raise LocalClaimAttestationKeyUnavailable(
                f"{LocalClaimAttestationKeyUnavailable.error_code}: "
                f"no Claim attestation signing key for principal {who} here; repair: pass "
                f"cx.attestation_signer({who!r}, key=FILE), set {PRINCIPAL_KEY_ENV}, or "
                "connect with Cruxible.connect(env_file='DIR/cruxible.env')"
            )
        try:
            daemon_state_root: Path | None = Path(self._client.server_info().state_root)
        except (InstanceScopeError, AttributeError):
            daemon_state_root = None
        roots = tuple(root for root in (self._workspace, daemon_state_root) if root is not None)
        try:
            return LocalEd25519ClaimAttestationSigner.from_key(
                signer=who,
                private_key_path=found.private_key_path,
                forbidden_roots=roots,
            )
        except SigningKeyError as exc:
            if isinstance(exc, LocalClaimAttestationKeyUnavailable):
                raise
            raise LocalClaimAttestationKeyUnavailable(
                f"{LocalClaimAttestationKeyUnavailable.error_code}: {exc}"
            ) from exc

    def kits(self) -> KitStatus:
        """The kits installed here, their versions, providers and pending adds.

        Adding or removing a kit stays a CLI step: ``cruxible kit add`` reads the
        kit directory or registry, and ``cruxible kit status`` also checks for a
        newer release. Next: ``cx.next()`` names a kit add that waits on review.
        """

        if self._pinned:
            pin = self._assert_pinned_is_live_head("cx.kits()")
            result = self._client.kit_status(self._instance_id)
            live_after = _coordinate(self._client.head(self._instance_id).coordinate)
            if live_after != pin:
                raise self._pinned_conflict_error(
                    live_after.git_oid, source="live_only", operation="cx.kits()"
                )
            return result
        return self._client.kit_status(self._instance_id)

    if TYPE_CHECKING:

        @overload
        def list(
            self,
            model: type[SubjectT],
            *,
            where: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
            limit: int = 100,
            at: ReadAt | None = None,
            include_retired: bool = False,
            **filters: Any,
        ) -> builtins.list[SubjectT]: ...

        @overload
        def list(
            self,
            model: str,
            *,
            where: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
            limit: int = 100,
            at: ReadAt | None = None,
            include_retired: bool = False,
            **filters: Any,
        ) -> builtins.list[dict[str, Any]]: ...

    def list(
        self,
        model: type[SubjectT] | str,
        *,
        where: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
        limit: int = 100,
        at: ReadAt | None = None,
        include_retired: bool = False,
        **filters: Any,
    ) -> builtins.list[SubjectT] | builtins.list[dict[str, Any]]:
        """List Subjects by ``Subject`` model class or string kind name with all live fields.

        Pass a ``Subject`` subclass (``cx.list(Decision, status="active")``) to receive
        typed model instances, or a string kind name (``cx.list("my.decision", limit=500)``)
        to receive hydrated ``dict[str, Any]`` rows. Auto-paginates up to ``limit``
        (capped at 5000) and hydrates all live fields via batched claim reads.

        Next: inspect one Subject with ``cx.get(ref)`` or update it in ``cx.tx(...)``.
        """

        from cruxible_client.authoring.tx import list_kind_rows, list_subjects

        merged_where: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = where
        if filters:
            if where is None:
                merged_where = filters
            elif isinstance(where, Mapping):
                merged_where = {**where, **filters}
            else:
                merged_where = [
                    *where,
                    *({"field": key, "eq": val} for key, val in filters.items()),
                ]
        expected, at_text = self._resolve_read_selector(at)
        effective_at: AcceptedCoordinate | str | None = (
            _coordinate(expected) if expected is not None else at_text
        )
        if isinstance(model, str):
            return list_kind_rows(
                self,
                model,
                where=merged_where,
                limit=limit,
                at=effective_at,
                include_retired=include_retired,
            )
        return list_subjects(
            self,
            model,
            where=merged_where,
            limit=limit,
            at=effective_at,
            include_retired=include_retired,
        )

    def inbox(self) -> Inbox:
        """The Line inbox: what Lines sent to intelligence, and your dispositions of it.

        Next: ``cx.inbox().list(status="unread")``, then ``.get(item_id)`` and
        ``.ack``, ``.dismiss`` or ``.link`` for each item you judged.
        """

        return Inbox(self)

    def inbox_ack(self, item_id: str, *, reason: str | None = None) -> api.InboxDispositionResult:
        """Acknowledge one Line inbox item, optionally recording why.

        Next: inspect remaining items with ``cx.inbox().list(status="unread")``.
        """
        return self.inbox().ack(item_id, reason=reason)

    def inbox_dismiss(self, item_id: str, *, reason: str) -> api.InboxDispositionResult:
        """Dismiss one Line inbox item with its reason.

        Next: inspect remaining items with ``cx.inbox().list(status="unread")``.
        """
        return self.inbox().dismiss(item_id, reason=reason)

    if TYPE_CHECKING:

        @overload
        def get(
            self,
            ref: type[SubjectT],
            subject_id: str | Ref[SubjectT],
            *,
            at: ReadAt | None = None,
        ) -> SubjectT: ...

        @overload
        def get(
            self,
            ref: str | TypedRef | ClaimView,
            subject_id: None = None,
            *,
            detail: GetDetail | Literal["proof-full", "proof_full", "full"] = "summary",
            range: tuple[int, int] | str | None = None,
            field: str | ClaimTypeRef | None = None,
            at: ReadAt | None = None,
        ) -> KnowledgeCard: ...

    def get(
        self,
        ref: str | TypedRef | ClaimView | type[Any],
        subject_id: str | Any | None = None,
        *,
        detail: GetDetail | Literal["proof-full", "proof_full", "full"] = "summary",
        range: tuple[int, int] | str | None = None,
        field: str | ClaimTypeRef | None = None,
        at: ReadAt | None = None,
    ) -> Any:
        """Read one thing by reference, resolved directly by the daemon.

        ``ref`` is a ClaimView, a typed ref or any string form an agent sees: ``CLM-…`` or a
        unique prefix, ``kind/id``, a predicate, ``ClaimType:``/``Document:``/
        ``Procedure:``/``query:``/``CaptureContract:<name>``, an artifact path,
        a proposal id, or an operational reference: ``Line:<name>`` (or the
        Line identity digest ``next`` names), ``CAP-<12+ hex>`` /
        ``Capture:<digest>``, ``ResolutionContract:<name>``, ``Mandate:<name>``
        and ``ProcedureRun:<run_id>`` (or ``RUN-<12+ hex>``). Providers read by
        ``Provider:NAME`` (the newest live build) or ``Provider:NAME/BUILD``
        (one exact build), with a ``GetProviderCard`` summary. A wrong or
        ambiguous name refuses with the nearest names. A Claim summary is a
        ``ClaimView``; other summaries are the values-first card; other
        details carry that detail's payload.

        ``detail="history"`` on a Subject answers its field events, every page
        read (``GetSubjectHistory``): each revision of each Claim about it,
        newest first, with what changed and why; ``field`` narrows them to one
        field. On anything else it answers its revisions (``GetHistory``).
        ``file:<catalog-name>`` history lists confirmed section overwrites;
        ``file:<catalog-name>@<revision>`` with ``detail="body"`` recovers the
        prior subtree of that overwrite, including its heading.
        ``detail="incoming"`` on a Subject answers every live Claim whose
        Subject-valued object it is (``GetIncoming``), every page read: the
        asserting Subject, predicate and Claim of each edge pointing at it.
        ``detail="pairs"`` on a Subject answers the pair Subjects it is an end
        of (``GetPairs``), every page read: by pair kind and key part, each
        pair holding a live fact.
        ``detail="runs"`` on a Line answers its Procedure runs newest
        admission first (``GetLineRuns``), every page read.
        ``detail="backlinks"`` on a Subject, ClaimType or Procedure answers
        what points into it (``GetBacklinks``), every page read: notes and
        Documents ``about`` a Subject and the sections its live Claims cite,
        or the Documents that ``guides`` a definition.
        ``detail="notes"`` on a Subject answers the notes about it as section
        pointers (``GetNotes``), every page read, with each section's read
        (``cruxible section FILE#Heading/Path``); a Subject card lists the
        first few.

        ``at=`` reads at an accepted coordinate, as ``cx.query(..., at=...)``
        does: ``outcome.accepted_coordinate`` (or ``outcome.coordinate``) of a
        write reads back what it accepted; a git oid or a unique 12+ hex prefix
        works too. Omitted, a typed ref's own coordinate (else the head) answers.

        Next: ``detail="evidence"`` for what backs a Claim, ``detail="history"`` for its
        revisions, ``detail="proof"`` for the full envelope; ``card.ref`` passes the thing
        on as a typed ref.
        """

        from cruxible_client.authoring.schema import Subject as _SubjectBase

        if isinstance(ref, ClaimView):
            ref = ref.claim
        if isinstance(ref, type) and issubclass(ref, _SubjectBase):
            if subject_id is None:
                raise TypeError(f"cx.get({ref.__name__}, id) requires a subject id or Ref")
            typed_ref_coord: AcceptedCoordinate | None = None
            resolved_subject_id: Any = subject_id
            if isinstance(cast(object, subject_id), TypedRef):
                typed_subject = cast(TypedRef, subject_id)
                if typed_subject.kind is not RefKind.SUBJECT:
                    raise ReferenceKindError(
                        f"expected subject reference, received {typed_subject.kind.value}"
                    )
                typed_ref_coord = typed_subject.coordinate
                resolved_subject_id = typed_subject.address
            expected, at_text = self._resolve_read_selector(at, ref_coordinate=typed_ref_coord)
            effective_at: AcceptedCoordinate | str | None = (
                _coordinate(expected) if expected is not None else at_text
            )
            from cruxible_client.authoring.tx import read_subject

            return read_subject(self, ref, resolved_subject_id, at=effective_at)
        if subject_id is not None:
            raise TypeError(
                "cx.get(ref) only takes a second positional subject_id when ref is a Subject class"
            )
        if isinstance(ref, SourceRef):
            expected, at_text = self._resolve_read_selector(at, ref_coordinate=ref.coordinate)
            return self._source_card(
                ref,
                coordinate=None if expected is None else _coordinate(expected),
                at_text=at_text,
            )
        ref_coordinate: AcceptedCoordinate | None = None
        if isinstance(ref, str):
            text = ref
        else:
            ref_coordinate = ref.coordinate
            prefixes = {
                RefKind.SUBJECT: "",
                RefKind.CLAIM: "",
                RefKind.CLAIM_TYPE: "ClaimType:",
                RefKind.PROCEDURE: "Procedure:",
                RefKind.QUERY: "query:",
            }
            if ref.kind not in prefixes:
                raise ReferenceKindError(f"get does not read {ref.kind.value} references")
            text = prefixes[ref.kind] + ref.address
        expected, at_text = self._resolve_read_selector(at, ref_coordinate=ref_coordinate)
        coordinate = None if expected is None else _coordinate(expected)
        window: ByteRange | None = None
        if isinstance(range, str):
            window = ByteRange.parse(range)
        elif range is not None:
            window = ByteRange(start=range[0], end=range[1])
        wire_detail: GetDetail
        if detail == "proof-full" or detail == "proof_full" or detail == "full":
            wire_detail = "proof"
        else:
            wire_detail = detail
        claim_summary = wire_detail == "summary" and (
            (not isinstance(ref, str) and ref.kind is RefKind.CLAIM)
            or (isinstance(ref, str) and ref.removeprefix("Claim:").startswith("CLM-"))
        )
        if isinstance(field, ClaimTypeRef):
            if self._pinned:
                self._assert_coordinate(field.coordinate, source="reference")
            named: str | None = field.address
        else:
            named = field
        result = self._get(
            text,
            "proof" if claim_summary else wire_detail,
            window,
            coordinate,
            field=named,
            at_text=at_text,
        )
        if wire_detail == "summary" and result.kind == "claim" and not claim_summary:
            # The reference resolved to a Claim only on the daemon; read its
            # envelope at the same coordinate for the typed view.
            result = self._get(result.ref, "proof", None, _get_coordinate(result))
        kind = _GET_REF_KINDS[result.kind]
        identity = (
            result.ref
            if result.kind in {"claim", "subject", "proposal"}
            else result.ref.split(":", 1)[1]
        )
        if result.kind == "proposal":
            identity = result.ref.removeprefix("Proposal:")
        value: object
        if result.kind == "claim" and result.detail == "proof":
            view = api.ClaimViewRecord.model_validate(result.proof)
            value = self._typed_claim_view(view, identity) if detail == "summary" else view
        elif result.card is not None:
            value = result.card
        else:
            # The one payload this detail carries; an empty one (a Subject with no
            # notes) is still that payload, never a missing value.
            value = next(
                (
                    item
                    for item in (
                        result.evidence,
                        result.history,
                        result.incoming,
                        result.dependents,
                        result.pairs,
                        result.runs,
                        result.backlinks,
                        result.notes,
                        result.body,
                        result.why,
                        result.proof,
                    )
                    if item is not None
                ),
                None,
            )
        names_files = (
            result.evidence is not None
            or result.backlinks is not None
            or result.notes is not None
            or (
                isinstance(result.card, GetSubjectCard)
                and bool(result.card.cited or result.card.notes)
            )
        )
        result_coord = _get_coordinate(result)
        return KnowledgeCard(
            kind,
            identity,
            result_coord,
            value,
            result,
            self._display_file_paths(at=result_coord) if names_files else None,
            self,
        )

    def _display_file_paths(self, *, at: Any = None) -> Mapping[str, str]:
        """Registered workspace source IDs to local paths, as text names cited files.

        Empty without a workspace or registered workspace sources: text then shows names.
        """

        from cruxible_client.authoring.selectors import catalog_file_paths
        from cruxible_client.authoring.source_file import (
            load_source_file,
            resolve_workspace_sources,
        )
        from cruxible_client.contracts.workspace_layout import workspace_path

        if self._workspace is None:
            return {}
        source_at = self._resolve_source_at(None) if self._pinned else at
        resolved = resolve_workspace_sources(
            self._workspace, client=self._client, instance_id=self._instance_id, at=source_at
        )
        allow_catalog = True
        if source_at is not None:
            for candidate in (
                workspace_path(self._workspace, "files.yaml"),
                self._workspace / "files.yaml",
            ):
                if candidate.is_file():
                    try:
                        _entries, is_legacy = load_source_file(candidate)
                    except Exception:  # noqa: BLE001
                        is_legacy = False
                    allow_catalog = is_legacy
                    break
        if resolved:
            paths = {sid: shown for sid, (shown, _local) in resolved.items()}
            if allow_catalog:
                for sid, shown in catalog_file_paths(self._workspace).items():
                    paths.setdefault(sid, shown)
            return paths
        return catalog_file_paths(self._workspace) if allow_catalog else {}

    def read_whole(self, preview: TruncatedText) -> object:
        """The whole value a ``TruncatedText`` previews, read exactly where it was previewed.

        Makes the preview's own ``read_whole`` read -- ``get(ref, detail="evidence",
        at=...)`` at the generation the preview came from -- so an older revision
        or a value since replaced returns the value that was previewed, never the
        head's. Raises ``WholeValueUnavailable`` for a preview that names no read.

        Next: compare it, or write it back with ``expect=``.
        """

        read = preview.read_whole
        if read is None:
            raise WholeValueUnavailable(
                "this preview names no exact whole read; query with claims=True and pass "
                "a Claim cell's preview"
            )
        expected: api.AcceptedCoordinate | None = None
        if self._pinned:
            expected, _resolved_text = self._resolve_read_selector(read.at, source="reference")
        result = self._client.get(
            self._instance_id,
            request=GetRequest(
                ref=read.ref,
                detail=read.detail,
                at=expected if expected is not None else read.at,
                surface="sdk",
                full_coordinate=self._pinned,
            ),
        )
        if self._pinned:
            self._observe_read(_get_coordinate(result), expected=expected)
        from cruxible_client.contracts.get_reads import GetEvidence

        if not isinstance(
            result.evidence, GetEvidence
        ):  # pragma: no cover - evidence always answers a Claim
            raise WholeValueUnavailable(f"get({read.ref!r}) answered no evidence")
        value: object = result.evidence.value
        return value

    def run_source_captures(
        self,
        run_id: str,
        *,
        include_derived: bool = False,
    ) -> builtins.list[RunSourceCapture]:
        """Return bounded consumed source Captures for a ProcedureRun via ``detail="evidence"``.

        Uses ``get ProcedureRun:<id> detail="evidence"`` rather than loading the full
        ``detail="proof"`` envelope, respecting C14 ``BodyRestricted`` withholding.
        By default omits derived output Captures (``grade="derived"``) so callers get
        primary observed inputs (plus any withheld entries); pass ``include_derived=True``
        to include derived Captures too.

        Next: read a Capture's bytes with ``cx.capture(item.digest)`` or inspect it via
        ``cx.get(item.capture)``.
        """
        from cruxible_client.contracts.get_reads import GetRunEvidence

        bare_run = run_id.removeprefix("ProcedureRun:").strip()
        if not bare_run:
            raise ValueError("run_id must be a non-empty ProcedureRun id")
        result = self._get(f"ProcedureRun:{bare_run}", "evidence", None, None)
        ev = result.evidence
        if not isinstance(ev, GetRunEvidence):
            return []
        out: list[RunSourceCapture] = []
        for item in ev.captures:
            if not include_derived and item.grade == "derived" and not item.withheld:
                continue
            out.append(
                RunSourceCapture(
                    capture=item.capture,
                    digest=item.digest,
                    contract=item.contract,
                    grade=item.grade,
                    source=item.source,
                    observed_at=item.observed_at,
                    byte_length=item.byte_length,
                    path=item.path,
                    fields=item.fields,
                    withheld=item.withheld,
                )
            )
        return out

    def read_whole_many(self, previews: Iterable[TruncatedText]) -> dict[str, object]:
        """Many previews' whole values in few reads: ``{claim: value}``.

        Each value is exactly what ``read_whole(preview)`` returns, read where it
        was previewed. Previews are grouped by the generation they name
        (``read_whole.at``) and each group is read through the batched Claim
        read pinned to that generation: at most 256 Claims and about 4 MiB of
        previewed text per read. The
        key is each preview's ``read_whole.ref``.

        Raises ``WholeValueUnavailable`` for a preview that names no read, for one
        Claim previewed at two generations (read each with ``read_whole``; one is
        never re-pinned to the other), and when the daemon predates git-oid
        pinned batch reads.

        Next: compare them, or write one back with ``expect=``.
        """

        from cruxible_client.contracts.claim_reads import (
            MAX_CLAIM_READ_BATCH,
            ClaimReadBatchRequest,
        )
        from cruxible_client.errors import DataValidationError

        groups: dict[str, dict[str, TruncatedText]] = {}
        named_at: dict[str, str] = {}
        for preview in previews:
            read = preview.read_whole
            if read is None:
                raise WholeValueUnavailable(
                    "this preview names no exact whole read; query with claims=True and pass "
                    "a Claim cell's preview"
                )
            if self._pinned:
                self._resolve_read_selector(read.at, source="reference")
            if named_at.setdefault(read.ref, read.at) != read.at:
                raise WholeValueUnavailable(
                    f"{read.ref} was previewed at two generations ({named_at[read.ref][:12]} "
                    f"and {read.at[:12]}); read each with read_whole"
                )
            groups.setdefault(read.at, {})[read.ref] = preview
        values: dict[str, object] = {}
        for at, group in groups.items():
            batch: list[tuple[str, TruncatedText]] = []
            budget = 0
            batches: list[list[tuple[str, TruncatedText]]] = []
            for item in group.items():
                if batch and (
                    len(batch) >= MAX_CLAIM_READ_BATCH
                    or budget + item[1].length > WHOLE_READ_BATCH_TEXT
                ):
                    batches.append(batch)
                    batch, budget = [], 0
                batch.append(item)
                budget += item[1].length
            batches.append(batch)
            for selected in batches:
                batch_at: api.AcceptedCoordinate | str = (
                    _api_coordinate(self.coordinate) if self._pinned else at
                )
                request = ClaimReadBatchRequest(
                    at=batch_at, claim_ids=tuple(claim for claim, _preview in selected)
                )
                try:
                    result = self._client.read_claim_batch(self._instance_id, request=request)
                except DataValidationError as exc:
                    if any(error.startswith("body.at") for error in exc.errors):
                        raise WholeValueUnavailable(
                            "this daemon reads Claim batches only at a full coordinate, not "
                            "at a preview's git oid; upgrade it, or read each preview with "
                            "read_whole"
                        ) from exc
                    raise
                if (
                    (self._pinned and _coordinate(result.coordinate) != self.coordinate)
                    or (not self._pinned and result.coordinate.git_oid != at)
                    or len(result.claims) != len(selected)
                ):
                    raise WholeValueUnavailable(
                        f"the batched read at {at[:12]} answered a different selection"
                    )
                for (claim, preview), raw in zip(selected, result.claims, strict=True):
                    view = self._typed_claim_view(raw, claim)
                    raw_id = str(raw.envelope.get("identity", "")).removeprefix("Claim:")
                    if not raw_id.startswith(claim.removeprefix("Claim:")):
                        raise WholeValueUnavailable(
                            f"the batched read at {at[:12]} answered a different Claim"
                        )
                    # A literal's whole value is in the Claim.
                    values[claim] = (
                        view.value if view.object_kind == "literal" else self.read_whole(preview)
                    )
        return values

    def _get(
        self,
        ref: str,
        detail: GetDetail,
        window: ByteRange | None,
        coordinate: AcceptedCoordinate | None,
        *,
        field: str | None = None,
        at_text: str | None = None,
    ) -> GetResult:
        # A git oid (or its prefix) is resolved by the daemon, as a query's is;
        # an accepted coordinate is checked against the answer.
        requested, resolved_text = self._resolve_read_selector(
            at_text if at_text is not None else coordinate
        )
        request = GetRequest(
            ref=ref,
            detail=detail,
            range=window,
            field=field,
            at=resolved_text if resolved_text is not None else requested,
            evaluation_time=datetime.fromisoformat(self._evaluation_time()),
            surface="sdk",
            # The SDK pins every read, so it asks for the full coordinate
            # that summary answers otherwise leave out.
            full_coordinate=True,
        )
        result = self._client.get(self._instance_id, request=request)
        self._observe_read(
            _get_coordinate(result),
            expected=requested,
            historical=coordinate is not None or at_text is not None,
        )
        if result.history is not None:
            # History pages newest first; the SDK reads every page, pinned to
            # the first page's coordinate by the cursor, so it never answers
            # a silently cut history. A Subject's pages are its field events;
            # its shell's revisions come whole on each page.
            first = result.history
            items: list[Any] = list(
                first.events if isinstance(first, GetSubjectHistory) else first.revisions
            )
            page = result
            while page.truncated and page.next_cursor is not None:
                page = self._client.get(
                    self._instance_id,
                    request=request.model_copy(update={"at": None, "cursor": page.next_cursor}),
                )
                if self._pinned:
                    self._observe_read(_get_coordinate(page), expected=requested)
                assert page.history is not None
                items.extend(
                    page.history.events
                    if isinstance(page.history, GetSubjectHistory)
                    else page.history.revisions
                )
            whole = (
                first.model_copy(update={"events": tuple(items)})
                if isinstance(first, GetSubjectHistory)
                else first.model_copy(update={"revisions": tuple(items)})
            )
            result = result.model_copy(
                update={"history": whole, "truncated": False, "next_cursor": None}
            )
        if result.runs is not None:
            # Every page, continued by each admission's immutable position.
            runs = list(result.runs.runs)
            page = result
            while page.truncated and page.next_cursor is not None:
                page = self._client.get(
                    self._instance_id,
                    request=request.model_copy(update={"at": None, "cursor": page.next_cursor}),
                )
                if self._pinned:
                    self._observe_read(_get_coordinate(page), expected=requested)
                assert page.runs is not None
                runs.extend(page.runs.runs)
            result = result.model_copy(
                update={
                    "runs": result.runs.model_copy(update={"runs": tuple(runs)}),
                    "truncated": False,
                    "next_cursor": None,
                }
            )
        if result.incoming is not None:
            # Every page, pinned to the first page's coordinate by the cursor.
            pointing = list(result.incoming.claims)
            page = result
            while page.truncated and page.next_cursor is not None:
                page = self._client.get(
                    self._instance_id,
                    request=request.model_copy(update={"at": None, "cursor": page.next_cursor}),
                )
                if self._pinned:
                    self._observe_read(_get_coordinate(page), expected=requested)
                assert page.incoming is not None
                pointing.extend(page.incoming.claims)
            result = result.model_copy(
                update={
                    "incoming": result.incoming.model_copy(update={"claims": tuple(pointing)}),
                    "truncated": False,
                    "next_cursor": None,
                }
            )
        if result.pairs is not None:
            # Every page, pinned to the first page's coordinate by the cursor; a
            # group cut between pages continues on the next one.
            groups = list(result.pairs.groups)
            page = result
            while page.truncated and page.next_cursor is not None:
                page = self._client.get(
                    self._instance_id,
                    request=request.model_copy(update={"at": None, "cursor": page.next_cursor}),
                )
                if self._pinned:
                    self._observe_read(_get_coordinate(page), expected=requested)
                assert page.pairs is not None
                for group in page.pairs.groups:
                    last = groups[-1] if groups else None
                    if last is not None and (last.kind, last.part) == (group.kind, group.part):
                        groups[-1] = last.model_copy(
                            update={
                                "pairs": (*last.pairs, *group.pairs),
                                "hidden": last.hidden + group.hidden,
                            }
                        )
                    else:
                        groups.append(group)
            result = result.model_copy(
                update={
                    "pairs": result.pairs.model_copy(update={"groups": tuple(groups)}),
                    "truncated": False,
                    "next_cursor": None,
                }
            )
        if result.backlinks is not None:
            # Every page, pinned to the first page's coordinate by the cursor.
            links = list(result.backlinks.links)
            page = result
            while page.truncated and page.next_cursor is not None:
                page = self._client.get(
                    self._instance_id,
                    request=request.model_copy(update={"at": None, "cursor": page.next_cursor}),
                )
                if self._pinned:
                    self._observe_read(_get_coordinate(page), expected=requested)
                assert page.backlinks is not None
                links.extend(page.backlinks.links)
            from cruxible_client.authoring.backlink_sections import observe_get_drift

            # Every assembled section row checked against the workspace, as
            # backlinks() checks its page.
            drift_at = self._resolve_source_at(None) if self._pinned else _get_coordinate(result)
            result = observe_get_drift(
                result.model_copy(
                    update={
                        "backlinks": result.backlinks.model_copy(update={"links": tuple(links)}),
                        "truncated": False,
                        "next_cursor": None,
                    }
                ),
                # None (a connection without a workspace) leaves the daemon's answer.
                self._workspace,
                client=self._client,
                instance_id=self._instance_id,
                at=drift_at,
            )
        if result.notes is not None:
            # Every page of the notes, pinned by the cursor, each checked for drift.
            notes = list(result.notes.notes)
            nexts = list(result.notes.next)
            page = result
            while page.truncated and page.next_cursor is not None:
                page = self._client.get(
                    self._instance_id,
                    request=request.model_copy(update={"at": None, "cursor": page.next_cursor}),
                )
                if self._pinned:
                    self._observe_read(_get_coordinate(page), expected=requested)
                assert page.notes is not None
                notes.extend(page.notes.notes)
                nexts.extend(page.notes.next)
            from cruxible_client.authoring.backlink_sections import observe_get_drift

            drift_at = self._resolve_source_at(None) if self._pinned else _get_coordinate(result)
            result = observe_get_drift(
                result.model_copy(
                    update={
                        "notes": result.notes.model_copy(
                            update={"notes": tuple(notes), "next": tuple(nexts)}
                        ),
                        "truncated": False,
                        "next_cursor": None,
                    }
                ),
                self._workspace,
                client=self._client,
                instance_id=self._instance_id,
                at=drift_at,
            )
        elif isinstance(result.card, GetSubjectCard) and result.card.notes:
            from cruxible_client.authoring.backlink_sections import observe_get_drift

            # A card's note pointers say whether each section moved, as backlinks do.
            drift_at = self._resolve_source_at(None) if self._pinned else _get_coordinate(result)
            result = observe_get_drift(
                result,
                self._workspace,
                client=self._client,
                instance_id=self._instance_id,
                at=drift_at,
            )
        return result

    def _source_card(
        self,
        ref: SourceRef,
        *,
        coordinate: AcceptedCoordinate | None = None,
        at_text: str | None = None,
    ) -> KnowledgeCard:
        """A registered Source (from the governed ledger) or legacy catalog file."""

        from cruxible_client.contracts.workspace_layout import workspace_path

        resolved_coord = coordinate if coordinate is not None else ref.coordinate
        entry = None
        is_legacy_catalog = False
        if self._workspace is not None:
            for candidate in (
                workspace_path(self._workspace, "files.yaml"),
                self._workspace / "files.yaml",
            ):
                if candidate.is_file():
                    try:
                        entry = self._files.entry_for_file(ref.address)
                        raw_text = candidate.read_text(encoding="utf-8", errors="replace")
                        is_legacy_catalog = "cruxible-sources-v1" not in raw_text
                    except Exception:  # noqa: BLE001
                        entry = None
                    break
        if entry is not None and is_legacy_catalog:
            if entry.document_id is not None:
                result = self._get(
                    f"Document:{entry.document_id}",
                    "summary",
                    None,
                    resolved_coord,
                    at_text=at_text,
                )
                return KnowledgeCard(
                    RefKind.SOURCE,
                    ref.address,
                    _get_coordinate(result),
                    result.card if result.card is not None else result.proof,
                    result,
                )
            return KnowledgeCard(
                RefKind.SOURCE, ref.address, resolved_coord, entry.model_dump(mode="json")
            )
        result = self._get(
            f"Source:{ref.address}",
            "summary",
            None,
            resolved_coord,
            at_text=at_text,
        )
        governed_doc_id = getattr(result.card, "document_id", None)
        if governed_doc_id is None and isinstance(result.proof, dict):
            raw_doc_id = result.proof.get("document_id")
            if isinstance(raw_doc_id, str) and raw_doc_id:
                governed_doc_id = raw_doc_id
        if isinstance(governed_doc_id, str) and governed_doc_id:
            doc_result = self._get(
                f"Document:{governed_doc_id}",
                "summary",
                None,
                resolved_coord,
                at_text=at_text,
            )
            return KnowledgeCard(
                RefKind.SOURCE,
                ref.address,
                _get_coordinate(doc_result),
                doc_result.card if doc_result.card is not None else doc_result.proof,
                doc_result,
            )
        return KnowledgeCard(
            RefKind.SOURCE,
            ref.address,
            _get_coordinate(result),
            result.card if result.card is not None else result.proof,
            result,
        )

    def orient(
        self,
        *,
        kind: _KindSelector | None = None,
        section: api.OrientSection | None = None,
        limit: int = api.ORIENT_DEFAULT_LIMIT,
        cursor: str | None = None,
    ) -> api.OrientResult:
        """Map accepted state in one call, at this context's coordinate.

        With no arguments: each Subject kind with its count and predicates,
        artifact counts, named queries, whether this caller can author, what
        needs attention, and ``next`` suggestions written as SDK calls.
        ``kind`` reads one kind in full with sample Subject IDs and the
        predicates that point at it (``incoming``: follow one with
        ``query(kind, follow=[(predicate, alias, "reverse")])``); ``section``
        pages documents, procedures, claim_types, queries or operations (the
        provider operations a Line can bind a slot to), generations (the ledger
        timeline, newest first, paged by sequence), graph (``graph.nodes``: each
        live Subject as ``{subject, kind}``, then ``graph.edges``: each live
        Subject-valued Claim as ``{claim, source, predicate, qualifier, target}``,
        with ``graph.totals.subjects`` on every page), pins (each live
        definition's required pins as ``{source, role, target, target_digest,
        current}``: read by target, who uses a contract, ClaimType or
        Procedure), activity (what just happened, newest first: one row per
        ``event`` -- generations accepted, Line occurrences and enablement
        changes, runs started and finished, Captures landed and erased, inbox
        items posted and decided -- each with the ``ref`` that reads it),
        sources (each logical source runs have landed Captures from, cited
        or not: its landings, latest landing and the contract versions they
        were landed under, read live), or an
        operational family:
        runs, lines, captures, capture_contracts, predictions or mandates. Follow
        ``next_cursor`` while ``truncated``. When this workspace holds an
        exported floor, ``floor`` says the coordinate it is at and how many
        generations it is behind this answer.

        Next: the answer's own ``next`` calls; ``cx.query(kind, ...)`` for values,
        ``cx.get(ref)`` for one thing.
        """

        requested = self._read_at()
        self._assert_pinned_cursor(cursor, kind="list")
        result = self._client.orient(
            self._instance_id,
            kind=None if kind is None else _kind_name(kind),
            section=section,
            limit=limit,
            cursor=cursor,
            at=requested,
            evaluation_time=self._evaluation_time(),
            surface="sdk",
            vocabulary_at=(
                None if self._workspace is None else workspace_vocabulary_at(self._workspace)
            ),
        )
        self._observe_read(
            result.coordinate,
            expected=requested,
        )
        if self._workspace is None:
            # No workspace, no floor to compare: the floor is unknown, not stale.
            return result
        return workspace_catalog_files(
            self._workspace,
            workspace_vocabulary_freshness(
                self._workspace, workspace_floor_freshness(self._workspace, result)
            ),
        )

    def attest(
        self,
        claim: ClaimRef | SlotRef | Ref[Any] | str,
        *,
        field: str | None = None,
        stance: ClaimStance,
        signer: ClaimAttestationSigner | None = None,
        because: str | None = None,
        evidence: Evidence | None = None,
        valid_until: datetime | None = None,
    ) -> ClaimAttestationAppendResult:
        """Sign that the caller examined the current exact Claim and append it once.

        Accepts either an explicit ``ClaimRef`` / ``"CLM-..."`` ID, a ``SlotRef`` /
        ``"kind/id#field"`` reference, or ``(Ref(Model, id), field=...)`` when the slot
        is uncontended (contended slots refuse and list the ``CLM-...`` IDs to
        disambiguate). When ``signer`` is omitted, defaults to ``cx.attestation_signer()``
        (a ``ClaimAttestationSigner``, strictly distinct from ``cx.signer()``).

        With neither ``because`` nor ``evidence`` it cites the Claim's own
        evidence. ``because`` cites your own words (a self-source Capture);
        ``evidence`` takes one of write's evidence options (``SelfEvidence``,
        ``SectionEvidence`` with ``own_words``, ``FileEvidence``,
        ``CaptureEvidence``, ``ContractEvidence``), file and section evidence
        read from this context's workspace. It stays a signed append: nothing is
        proposed.

        Next: ``cx.get(claim)`` shows the attestation among the Claim's flags;
        ``detail="evidence"`` lists it.
        """

        from cruxible_client.authoring.attestations import (
            _assert_claim_attestation_signer,
            attest_claim,
        )
        from cruxible_client.authoring.schema import Ref as SchemaRef
        from cruxible_client.contracts.errors import ReadRefusalError

        slot_lookup = False
        if isinstance(claim, ClaimRef):
            if field is not None:
                raise ValueError("field= cannot be combined with a ClaimRef")
            if self._pinned and claim.coordinate != self.coordinate:
                requested = (
                    f"{claim.coordinate.git_oid} (different coordinate digest)"
                    if claim.coordinate.git_oid == self.coordinate.git_oid
                    else claim.coordinate.git_oid
                )
                raise self._pinned_conflict_error(requested, source="reference")
            identity = claim.address
        elif isinstance(claim, SlotRef):
            if field is not None:
                raise ValueError("field= cannot be combined with a SlotRef")
            if claim.subject is None:
                raise ValueError("SlotRef passed to attest must name a subject")
            subject_str = claim.subject if isinstance(claim.subject, str) else str(claim.subject)
            identity = f"{subject_str}#{claim.field}"
            slot_lookup = True
        elif isinstance(claim, SchemaRef):
            if claim.pending:
                raise ValueError(
                    "cx.attest() targets an accepted Subject, not a pending uncommitted Ref"
                )
            if not isinstance(field, str) or not field.strip():
                raise ValueError(
                    "cx.attest(Ref(...), ...) requires field=<field_name> naming the Claim slot"
                )
            predicate = _ref_predicate(claim, field.strip())
            identity = f"{claim.canonical}#{predicate}"
            slot_lookup = True
        elif isinstance(claim, str):
            if field is not None:
                if not isinstance(field, str) or not field.strip():
                    raise ValueError("field= must be a non-empty field name string")
                if "#" in claim or claim.startswith(("CLM-", "Claim:")):
                    raise ValueError(
                        "field= can only be passed with a Subject reference, not a Claim ID or "
                        "slot reference"
                    )
                identity = f"{claim}#{field.strip()}"
                slot_lookup = True
            else:
                identity = claim
                slot_lookup = "#" in claim
        else:
            raise TypeError(
                "cx.attest() expects a ClaimRef, SlotRef, Ref(Model, id), or Claim ID string, "
                f"got {type(claim).__name__}"
            )

        active_signer = (
            self.attestation_signer()
            if signer is None
            else _assert_claim_attestation_signer(signer)
        )
        try:
            return attest_claim(
                self._client,
                self._instance_id,
                claim_id=identity,
                stance=stance,
                signer=active_signer,
                attested_at=datetime.fromisoformat(self._evaluation_time()),
                because=because,
                evidence=evidence,
                workspace=self._workspace,
                valid_until=valid_until,
                referent_coordinate=(
                    claim.coordinate
                    if isinstance(claim, ClaimRef)
                    else self.coordinate
                    if self._pinned
                    else None
                ),
            )
        except Exception as exc:
            if slot_lookup and getattr(exc, "error_code", None) == "cruxible.get.ref_ambiguous":
                candidates = tuple(getattr(exc, "candidates", ()) or ())
                example = candidates[0] if candidates else "CLM-<id>"
                listed = ", ".join(candidates) if candidates else "CLM-..."
                raise ReadRefusalError(
                    "cruxible.get.ref_ambiguous",
                    (
                        f"{identity} is contended ({len(candidates) or 'multiple'} live Claims: "
                        f"{listed}); disambiguate with a specific Claim ID"
                    ),
                    http_status=getattr(exc, "http_status", 409),
                    candidates=candidates,
                    repair_line=(
                        f"Pass the specific Claim ID: cx.attest({example!r}, stance={stance!r})"
                    ),
                    context=getattr(exc, "context", None),
                ) from exc
            raise

    def next(
        self,
        ref: str | TypedRef | ClaimView | KnowledgeCard | Any | None = None,
        *,
        expiring_within: Duration | None = None,
        since_result_digest: str | None = None,
        include_claimed: bool = False,
        limit: int | None = None,
        cursor: str | None = None,
        on_unavailable_delta: Literal["full", "raise"] = "full",
        skip_workspace_scan: bool = False,
    ) -> NextPage:
        """Read the repair queue, or an incremental delta since a previous ``result_digest``.

        Pass ``ref`` (one Subject ref, Claim ID/handle, ``kind/id#field``, typed
        ``Ref``, ``ClaimView``, or read Subject model) to narrow the queue to
        that Subject (its Claims and rows about the Subject itself) or that
        Claim, scanning only the workspace files its live Claims cite.

        The queue covers accepted state and this workspace. For a second clock
        poll after a full scan, ``skip_workspace_scan=True`` omits local observations
        entirely. Inspect the first poll for floor and source drift. A skipped
        scan does not establish that the workspace is clean.

        When ``limit`` and ``cursor`` are omitted, every page is drained, pinned
        to the first page's instant, coordinate
        and attestation head. Passing ``limit`` or ``cursor`` returns one bounded page
        with ``next_cursor`` and ``truncated``.

        Passing ``since_result_digest`` (from a prior ``page.result_digest``) requests an
        incremental delta with CLI-equivalent semantics: ``added`` carries newly added or
        updated items, ``removed`` carries removed item IDs, and ``result_digest`` names
        the complete current queue. If the daemon no longer remembers the prior digest
        (expired, evicted, unknown, restarted, or different scope), ``on_unavailable_delta``
        controls the response: ``"full"`` (default, matching CLI) returns the full queue
        with ``delta_unavailable=True`` (and accessing ``added``/``removed`` raises
        :class:`NextDeltaUnavailableError`), while ``"raise"`` raises
        :class:`NextDeltaUnavailableError` immediately with ``fallback_page`` attached.

        ``expiring_within`` says how far ahead expiring evidence counts (default seven
        days, as ``cruxible next``). Each item names its ``reason``, the thing it is about
        and its ``repair``, rendered as an SDK call this caller can run.
        Next: run an item's ``repair.command``, continue with ``cursor=page.next_cursor``,
        or poll again with ``since_result_digest=page.result_digest``.
        """

        ref_text: str | None = None
        if ref is not None:
            from cruxible_client.authoring.schema import Subject as _SubjectBase

            if isinstance(ref, str):
                ref_text = ref
            elif isinstance(ref, ClaimView):
                ref_text = ref.claim
            elif isinstance(ref, KnowledgeCard):
                ref_text = ref.identity
            elif isinstance(ref, TypedRef):
                if ref.kind is RefKind.SUBJECT:
                    ref_text = ref.address
                elif ref.kind is RefKind.CLAIM:
                    ref_text = ref.address
                else:
                    ref_text = f"{ref.kind.value}:{ref.address}"
            elif isinstance(ref, _SubjectBase):
                ref_text = f"{ref.__cruxible_kind__}/{ref.id}"
            else:
                raise TypeError(
                    f"next(ref=...) expects a Subject or Claim ref string, Ref, ClaimView, or "
                    f"Subject instance, got {type(ref).__name__}"
                )

        if on_unavailable_delta not in ("full", "raise"):
            raise ValueError(
                f"on_unavailable_delta must be 'full' or 'raise', got {on_unavailable_delta!r}"
            )
        if limit is not None and (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or limit < 1
            or limit > api.NEXT_MAX_LIMIT
        ):
            raise ValueError(
                f"next() limit must be between 1 and {api.NEXT_MAX_LIMIT}, got {limit!r}"
            )
        cleaned_since: str | None = None
        if since_result_digest is not None:
            if not isinstance(since_result_digest, str):
                raise ValueError(
                    "since_result_digest must be a 'sha256:<64 lowercase hex>' string; "
                    "obtain it from cx.next().result_digest"
                )
            cleaned_since = since_result_digest.strip()
            try:
                Sha256Value.from_tagged(cleaned_since)
            except ValueError as exc:
                raise ValueError(
                    f"expected a prior result_digest in 'sha256:<64 lowercase hex>' form "
                    f"(not {since_result_digest!r}); obtain it from cx.next().result_digest "
                    "(for history since a generation or git OID, use cx.since(...))."
                ) from exc

        wire_cursor: str | None = cursor
        fallback_since: str | None = None
        fallback_reason: str | None = None
        if cursor is not None:
            unwrapped = _decode_next_fallback_cursor(cursor)
            if unwrapped is not None:
                wire_cursor, fallback_since, fallback_reason = unwrapped

        self._assert_pinned_cursor(wire_cursor, kind="next")
        if fallback_since is not None:
            if cleaned_since is not None and cleaned_since != fallback_since:
                raise ValueError(
                    f"next fallback cursor requested since_result_digest "
                    f"({fallback_since!r}), which disagrees with since_result_digest "
                    f"({cleaned_since!r}); continue with the same digest or omit "
                    "since_result_digest."
                )
        elif wire_cursor is not None and cleaned_since is not None:
            import base64
            import binascii

            try:
                padded = wire_cursor + "=" * (-len(wire_cursor) % 4)
                decoded = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
            except (UnicodeError, ValueError, binascii.Error):
                decoded = None
            if isinstance(decoded, dict) and "delta_since" in decoded:
                cursor_since = decoded.get("delta_since")
                if cursor_since != cleaned_since:
                    raise ValueError(
                        f"next cursor delta_since ({cursor_since!r}) disagrees with "
                        f"since_result_digest ({cleaned_since!r}); continue with the cursor's "
                        "own delta base or restart without cursor."
                    )

        effective_requested_since = cleaned_since if cleaned_since is not None else fallback_since
        wire_since = None if fallback_since is not None else cleaned_since

        if expiring_within is None:
            expiring_within = Duration.days(count=7)
        requested_coordinate = self._read_at()
        access_profile = self._access_profile.model_dump()
        if skip_workspace_scan:
            observation, scanned_coordinate = None, None
        else:
            from cruxible_client.authoring import workspace as _ws_mod

            workspace_observation = (
                None
                if ref_text is not None or observe_next_workspace is _ws_mod.observe_next_workspace
                else observe_next_workspace(self._workspace_root)
            )
            observation, scanned_coordinate = observe_next_workspace_with_coverage(
                self._client,
                self._instance_id,
                self._workspace_root,
                observation=workspace_observation,
                coordinate=requested_coordinate,
                access_profile=access_profile,
                # Only procedure-projection-only workspaces need a separate head
                # binding. Resolve metadata, not a whole-world orientation page.
                resolve_coordinate=lambda: self._client.whoami(self._instance_id).coordinate,
                ref=ref_text,
                allow_unchanged_shortcut=True,
            )
        evaluation_time = self._evaluation_time()
        paged_mode = limit is not None or cursor is not None
        page_limit = (
            limit
            if limit is not None
            else (api.NEXT_DEFAULT_LIMIT if paged_mode else api.NEXT_MAX_LIMIT)
        )

        def fetch_page(page_cursor: str | None) -> api.NextResult:
            kwargs: dict[str, Any] = {
                "evaluation_time": evaluation_time,
                "access_profile": access_profile,
                "at": scanned_coordinate or requested_coordinate,
                "expiring_within": expiring_within.model_dump(),
                "workspace_observation": observation,
                "limit": page_limit,
                "cursor": page_cursor,
                "include_claimed": include_claimed,
                # Repairs render as SDK calls, not CLI commands.
                "caller_surface": "sdk",
            }
            if ref_text is not None:
                kwargs["ref"] = ref_text
            if wire_since is not None:
                kwargs["since_result_digest"] = wire_since
            return self._client.next(self._instance_id, **kwargs)

        first_result = fetch_page(wire_cursor)
        delta_since = first_result.delta_since
        removed_ids = tuple(first_result.removed_item_ids)
        if wire_since is not None and delta_since is not None and delta_since != wire_since:
            raise ValueError(
                f"daemon returned delta_since={delta_since!r} instead of requested "
                f"since_result_digest={wire_since!r}"
            )

        if paged_mode:
            result = first_result
            items = list(first_result.items)
            next_cursor = first_result.next_cursor
            total_items = first_result.total_items
        else:
            # Whole-queue drain: preserve page 1's delta_since and removed_item_ids.
            result = first_result
            items = list(first_result.items)
            while result.next_cursor is not None:
                result = fetch_page(result.next_cursor)
                items.extend(result.items)
            next_cursor = None
            total_items = first_result.total_items

        self._observe_read(
            _coordinate(result.coordinate), expected=scanned_coordinate or requested_coordinate
        )
        unavailable_reason: str | None = None
        if delta_since is None and (
            (cleaned_since is not None and wire_cursor is None) or fallback_since is not None
        ):
            assert effective_requested_since is not None
            unavailable_reason = fallback_reason or (
                f"Prior next result_digest {effective_requested_since!r} is no longer available "
                "on the daemon (expired, evicted, unknown, daemon restarted, or different caller "
                "scope); returning the full queue in items. Pass this page's result_digest "
                "as since_result_digest on subsequent calls."
            )
            if next_cursor is not None:
                next_cursor = _encode_next_fallback_cursor(
                    raw_cursor=next_cursor,
                    requested_since_result_digest=effective_requested_since,
                    reason=unavailable_reason,
                )
        next_page = NextPage(
            coordinate=_coordinate(result.coordinate),
            evaluation_time=result.evaluation_time,
            items=tuple(items),
            result_digest=result.result_digest,
            observed_domains=tuple(result.observed_domains),
            unobserved_domains=tuple(result.unobserved_domains),
            status=result.status,
            attestation_head_digest=result.attestation_head_digest,
            # The same workspace this request observed, read here, never in str().
            unobserved=tuple(result.unobserved_domains)
            if skip_workspace_scan
            else tuple(next_unobserved_reasons(result.unobserved_domains, self._workspace_root)),
            delta_since=delta_since,
            removed_item_ids=removed_ids,
            total_items=total_items,
            next_cursor=next_cursor,
            requested_since_result_digest=effective_requested_since,
            delta_unavailable_reason=unavailable_reason,
            leased_count=first_result.leased_count,
            include_claimed=include_claimed,
            ref=first_result.ref,
        )
        if next_page.delta_unavailable and on_unavailable_delta == "raise":
            assert effective_requested_since is not None
            raise NextDeltaUnavailableError(effective_requested_since, next_page)
        return next_page

    def next_claim(
        self,
        item_id: str,
        *,
        ttl_seconds: int | None = None,
    ) -> api.WorkLeaseResult:
        """Reserve one ``next`` work item for this principal with a server-time TTL.

        Returns the active lease metadata and opaque ``lease_token`` required to
        renew or release the lease cleanly.
        Next: renew with ``cx.next_renew(item_id, lease_token=...)`` or release
        with ``cx.next_release(item_id, lease_token=...)``.
        """

        return self._client.next_claim(
            self._instance_id,
            item_id,
            ttl_seconds=ttl_seconds,
        )

    def next_renew(
        self,
        item_id: str,
        *,
        ttl_seconds: int | None = None,
        lease_token: str | None = None,
    ) -> api.WorkLeaseResult:
        """Extend an active ``next`` work lease held by this principal.

        Next: release the item with ``cx.next_release(item_id, lease_token=...)``
        once the repair settles.
        """

        return self._client.next_renew(
            self._instance_id,
            item_id,
            ttl_seconds=ttl_seconds,
            lease_token=lease_token,
        )

    def next_release(
        self,
        item_id: str,
        *,
        lease_token: str | None = None,
        force: bool = False,
    ) -> api.WorkLeaseResult:
        """Release an active ``next`` work lease (``force=True`` requires ``ADMIN``).

        Next: poll ``cx.next()`` to verify the item returned to the queue.
        """

        return self._client.next_release(
            self._instance_id,
            item_id,
            lease_token=lease_token,
            force=force,
        )

    def get_work_lease_policy(self) -> api.WorkLeasePolicy:
        """Read this instance's server-time work-lease TTL policy (requires ``ADMIN``).

        Next: update bounds with ``cx.set_work_lease_policy(WorkLeasePolicy(...))``.
        """

        return self._client.get_work_lease_policy(self._instance_id)

    def set_work_lease_policy(
        self,
        policy: api.WorkLeasePolicy,
    ) -> api.WorkLeasePolicy:
        """Persist this instance's server-time work-lease TTL policy (requires ``ADMIN``).

        Next: claim items with ``cx.next_claim(item_id)``.
        """

        return self._client.set_work_lease_policy(self._instance_id, policy)

    def since(
        self,
        generation: int,
        *,
        max_rows: int = 100,
        max_bytes: int = 65_536,
        cursor: api.SinceCursor | Mapping[str, object] | None = None,
    ) -> api.SinceResult:
        """Read accepted changes at current head, a pinned context, or the cursor's snapshot.

        Next: pass ``result.next_cursor`` back as ``cursor`` while truncated;
        ``cx.get(ref)`` on a changed artifact.
        """

        self._assert_pinned_cursor(cursor, kind="since")
        requested = self._read_at()
        result = self._client.since(
            self._instance_id,
            generation=generation,
            access_profile=self._access_profile.model_dump(),
            at=requested,
            max_rows=max_rows,
            max_bytes=max_bytes,
            cursor=cursor,
        )
        self._observe_read(_coordinate(result.coordinate), expected=requested)
        return result

    def duplicates(
        self, kind: _KindSelector, *, limit: int | None = None, cursor: str | None = None
    ) -> DuplicatesAuditResult:
        """List possible duplicates of one kind for you to resolve; a pure, bounded read.

        Groups Subjects whose ids or aliases, and values of one predicate, that
        meet under a broad comparison (casefold, no punctuation, the alias graph)
        but differ under the declared rules, and Subjects of a ``hint`` kind that
        hold one key. A truncated page carries ``next_cursor``; pass it back as
        ``cursor``.

        Next: add a ``semantic.alias`` and retire one Subject, or assert
        ``semantic.distinct_from``; for values, succeed the ClaimType with a wider
        ``canonical_form``.
        """

        kind = _kind_name(kind)
        self._assert_pinned_cursor(cursor, kind="list")
        if self._pinned:
            pin = self._assert_pinned_is_live_head("cx.duplicates()")
            result = self._client.duplicates(
                self._instance_id, kind=kind, limit=limit, cursor=cursor
            )
            if result.git_oid != pin.git_oid:
                raise self._pinned_conflict_error(
                    result.git_oid, source="live_only", operation="cx.duplicates()"
                )
            return result
        return self._client.duplicates(self._instance_id, kind=kind, limit=limit, cursor=cursor)

    def audit(
        self,
        *,
        claim_type_identities: tuple[_PredicateSelector, ...] = (),
        subject_kinds: tuple[_KindSelector, ...] = (),
        max_rows: int = 100,
        max_bytes: int = 65_536,
        cursor: api.AuditCursor | Mapping[str, object] | None = None,
    ) -> api.AuditResult:
        """Rank visible Claim verification work without changing governed state.

        Next: ``cx.get(row's Claim ID, detail="evidence")``, then ``cx.attest(...)`` once
        examined.
        """

        self._assert_pinned_cursor(cursor, kind="audit")
        requested = self._read_at()
        result = self._client.audit(
            self._instance_id,
            evaluation_time=self._evaluation_time(),
            access_profile=self._access_profile.model_dump(),
            at=requested,
            claim_type_identities=tuple(
                item if isinstance(item, str) else f"ClaimType:{_predicate_name(item)}"
                for item in claim_type_identities
            ),
            subject_kinds=tuple(_kind_name(k) for k in subject_kinds),
            max_rows=max_rows,
            max_bytes=max_bytes,
            cursor=cursor,
        )
        self._observe_read(_coordinate(result.coordinate), expected=requested)
        return result

    def _assert_coordinate(
        self,
        coordinate: AcceptedCoordinate,
        *,
        source: Literal["request", "reference", "cursor", "repin"] = "reference",
    ) -> None:
        if coordinate != self.coordinate:
            if self._pinned:
                requested = (
                    f"{coordinate.git_oid} (different coordinate digest)"
                    if coordinate.git_oid == self.coordinate.git_oid
                    else coordinate.git_oid
                )
                raise self._pinned_conflict_error(requested, source=source)
            raise ValueError(
                f"this reference was read at {coordinate.git_oid[:12]}, but accepted state "
                f"has moved to {self.coordinate.git_oid[:12]} (a write accepted since); "
                "re-read at the current head and use its references"
            )

    def _evaluation_time(self) -> str:
        return cast(str, format_datetime(self._clock()))


class ProjectionBlocks:
    """Declared projection blocks: client-side stamps over accepted Claims in workspace files.

    Next: ``cx.block.sync()`` to check every block.
    """

    def __init__(self, cx: Cruxible) -> None:
        self._playbill = cx

    def repin(
        self,
        file: str | SourceRef,
        block_id: str,
        *,
        claims: Sequence[str | ClaimRef] | None = None,
        queries: Sequence[str | QueryRef | tuple[str | QueryRef, Mapping[str, CanonicalValue]]]
        | None = None,
        artifacts: Sequence[ArtifactIdentity] | None = None,
        currency_policy: ProjectionCurrencyPolicy | None = None,
        backing_digest: str | None = None,
        evaluation_time: datetime | None = None,
        body: str | bytes | None = None,
        compact: bool = True,
        render: bool = False,
        dry_run: bool = False,
    ) -> ProjectionBlockStamp:
        """Refresh backing pins and optionally replace this block's authored body.

        Compact markers are the default: digest references with local manifests. Subsequent
        repins preserve that format. ``render`` writes the body as a table or list from
        the block's one query backing instead of ``body``; a body that is still its
        query's rendering is rendered again without it. ``dry_run`` returns the stamp
        it would write and writes nothing. ``evaluation_time`` defaults to now, on this
        handle's clock, as the CLI and MCP repins do.

        Next: Cruxible.orient() to map state, Cruxible.query() for rows, or Cruxible.get().
        """
        file_id = _address(file, RefKind.SOURCE)
        if isinstance(file, SourceRef):
            self._playbill._assert_coordinate(file.coordinate)
        claim_refs: list[str] = []
        for claim in claims or ():
            if isinstance(claim, ClaimRef):
                self._playbill._assert_coordinate(claim.coordinate)
            claim_refs.append(_address(claim, RefKind.CLAIM))
        query_refs: list[tuple[str, Mapping[str, object]]] = []
        for entry in queries or ():
            if isinstance(entry, tuple):
                query, parameters = entry
            else:
                query, parameters = entry, {}
            if isinstance(query, QueryRef):
                self._playbill._assert_coordinate(query.coordinate)
            query_refs.append((_address(query, RefKind.QUERY), parameters))
        return repin_projection_block(
            self._playbill._client,
            self._playbill._instance_id,
            workspace=self._playbill._workspace_root,
            file=file_id,
            block_id=block_id,
            claims=claim_refs if claims is not None else None,
            queries=query_refs if queries is not None else None,
            artifacts=artifacts,
            currency_policy=currency_policy,
            backing_digest=backing_digest,
            evaluation_time=(
                evaluation_time if evaluation_time is not None else self._playbill._clock()
            ),
            coordinate=self._playbill.coordinate,
            body=body.encode("utf-8") if isinstance(body, str) else body,
            compact=compact,
            render=render,
            dry_run=dry_run,
        )

    def sync(self, *paths: str | Path, all: bool = False) -> api.BlockSyncResult:
        """Check each block against its backings; a pure check that writes nothing.

        Each block reads unchanged, stale, dirty or skipped; a require_current
        block's drift is a refusal.

        Next: ``cx.next(...)`` names each drifted block with its repair.
        """

        if self._playbill._pinned:
            self._playbill._verify_pinned_coordinate()
        return sync_projection_blocks(
            self._playbill._client,
            self._playbill._instance_id,
            workspace=self._playbill._workspace_root,
            paths=paths,
            all_files=all,
            at=self._playbill._read_at(),
        )

    def detach(self, *paths: str | Path, dry_run: bool = False) -> api.BlockSyncResult:
        """Strip retired blocks' markers from these pages, keeping each body as prose.

        Only blocks whose every backing is retired, or that belong to another
        instance, are detached; live blocks are refused. Edits pages only.
        ``dry_run`` reports what would change and edits nothing.

        Next: ``cx.block.depublish(file_id, block)`` when the block is not coming back.
        """

        if not paths:
            raise ValueError("name at least one page to detach retired blocks from")
        if self._playbill._pinned:
            self._playbill._verify_pinned_coordinate()
        return sync_projection_blocks(
            self._playbill._client,
            self._playbill._instance_id,
            workspace=self._playbill._workspace_root,
            check=dry_run,
            detach_paths=paths,
            at=self._playbill._read_at(),
        )

    def depublish(
        self,
        file_id: str | SourceRef,
        block_id: str,
        *,
        dry_run: bool | None = None,
        at: str | None = None,
    ) -> api.BlockDepublishResult:
        """Release the registration that demands one page block.

        ``next`` reads that registration to call a removed marker a blocking
        row; releasing it edits no page and retires no backing. ``dry_run``
        previews; ``at`` pins a commit to the preview's coordinate.
        ``file_id`` is the stored projection file identity; the file and catalog
        entry need not still exist.

        Next: ``cx.block.detach(page)`` strips the markers if they remain.
        """

        if isinstance(file_id, SourceRef) and self._playbill._pinned:
            self._playbill._assert_coordinate(file_id.coordinate, source="reference")
        file_id = _address(file_id, RefKind.SOURCE)
        if self._playbill._pinned:
            resolved_at = self._playbill._resolve_source_at(at)
            pin = self._playbill._assert_pinned_is_live_head("cx.block.depublish()")
            result = self._playbill._client.depublish_block(
                self._playbill._instance_id, file_id, block_id, dry_run=dry_run, at=resolved_at
            )
            if _coordinate(result.coordinate) != pin:
                raise self._playbill._pinned_conflict_error(
                    result.coordinate.git_oid,
                    source="live_only",
                    operation="cx.block.depublish()",
                )
            return result
        return self._playbill._client.depublish_block(
            self._playbill._instance_id, file_id, block_id, dry_run=dry_run, at=at
        )


@dataclass(frozen=True)
class MeasurementOutcome:
    """One declared measurement's standing after an evaluation or inspection.

    Next: ``procedure.readings(run=...)`` for retained readings.
    """

    measurement_name: str
    status: str
    reading_status: str
    verdict: str | None
    resolution_id: str | None
    reading_id: str | None
    detail: str | None
    raw: api.ProcedureMeasurementRow


@dataclass(frozen=True)
class MeasurementBatch:
    """The result of one measurement evaluation: rows plus the three coordinates.

    Next: ``batch[name]`` for one measurement's outcome.
    """

    run_id: str | None
    activation_coordinate: AcceptedCoordinate
    observation_coordinate: AcceptedCoordinate
    observation_time: datetime
    outcomes: tuple[MeasurementOutcome, ...]
    raw: api.ProcedureMeasureResult

    def __getitem__(self, measurement_name: str) -> MeasurementOutcome:
        for outcome in self.outcomes:
            if outcome.measurement_name == measurement_name:
                return outcome
        raise KeyError(measurement_name)


def _measurement_batch(raw: api.ProcedureMeasureResult) -> MeasurementBatch:
    return MeasurementBatch(
        run_id=raw.run_id,
        activation_coordinate=raw.activation_coordinate,
        observation_coordinate=raw.observation_coordinate,
        observation_time=raw.observation_time,
        outcomes=tuple(
            MeasurementOutcome(
                measurement_name=row.measurement_name,
                status=row.status,
                reading_status=row.reading_status,
                verdict=None if row.resolution is None else row.resolution.verdict,
                resolution_id=None if row.resolution is None else row.resolution.resolution_id,
                reading_id=None if row.reading is None else row.reading.reading_id,
                detail=row.detail,
                raw=row,
            )
            for row in raw.rows
        ),
        raw=raw,
    )


class Line:
    """A handle on one accepted Line by name. Each call reaches the daemon.

    A Trigger aimed at a Line does nothing until the Line is enabled. ``run``
    is one manual occurrence now and never consumes a Trigger; ``evaluate``
    and ``dispatch`` recover what automation missed (``cx.next()`` names it).

    Next: ``line.enable()``, ``line.run()``, or ``cx.get(line.ref)``.
    """

    def __init__(self, cx: Cruxible, name: str) -> None:
        self._playbill = cx
        self.name = name

    @property
    def ref(self) -> str:
        """The ``get`` reference for this Line's card. Next: ``cx.get(line.ref)``."""

        return f"Line:{self.name}"

    def enable(self, *, dry_run: bool | None = None, at: str | None = None) -> api.LineEnablement:
        """Enable the Line forward-only: the daemon admits what its Triggers match from now on.

        Runs use this connection's credential, rechecked before each admission,
        and the Line and Trigger versions current now; a change to either stops
        the enablement until it is enabled again. Needs governed write even for
        an observe-only Line, and a proposing or settling Line needs a covering
        ProcedureMandate. Enabling it again unchanged returns
        ``outcome="already_enabled"``. ``dry_run=True`` previews it (``would_enable``);
        commit exactly that with ``at=`` the preview's ``coordinate.git_oid``.

        Next: ``cx.get(line.ref)`` for its enablement, occurrences and runs.
        """
        cx = self._playbill
        if cx._pinned:
            resolved_at = cx._resolve_source_at(at)
            pin = cx._assert_pinned_is_live_head("line.enable()")
            result = cx._client.enable_line(
                cx._instance_id, self.name, dry_run=dry_run, at=resolved_at
            )
            if result.coordinate is not None and _coordinate(result.coordinate) != pin:
                raise cx._pinned_conflict_error(
                    result.coordinate.git_oid, source="live_only", operation="line.enable()"
                )
            return result
        return cx._client.enable_line(cx._instance_id, self.name, dry_run=dry_run, at=at)

    def disable(self, *, dry_run: bool | None = None, at: str | None = None) -> api.LineEnablement:
        """Stop the Line admitting work on its own; admitted runs are not cancelled.

        A Line whose enablement already stopped returns ``outcome="already_disabled"``.
        ``dry_run=True`` previews it (``would_disable``); ``at`` pins the commit.

        Next: ``line.enable()`` to resume it.
        """
        cx = self._playbill
        if cx._pinned:
            resolved_at = cx._resolve_source_at(at)
            pin = cx._assert_pinned_is_live_head("line.disable()")
            result = cx._client.disable_line(
                cx._instance_id, self.name, dry_run=dry_run, at=resolved_at
            )
            if result.coordinate is not None and _coordinate(result.coordinate) != pin:
                raise cx._pinned_conflict_error(
                    result.coordinate.git_oid, source="live_only", operation="line.disable()"
                )
            return result
        return cx._client.disable_line(cx._instance_id, self.name, dry_run=dry_run, at=at)

    def evaluate(
        self,
        *,
        since: datetime | None = None,
        until: datetime | None = None,
        dry_run: bool = False,
        backfill: bool = False,
        limit: int = 100,
        cursor: str | None = None,
    ) -> api.LineEvaluateResult:
        """Turn a missed or backfilled range into pending occurrences; never runs anything.

        ``dry_run=True`` only reports what the range makes eligible (no range
        needed); otherwise ``since`` and ``until`` are required. Pass
        ``backfill=True`` to explicitly include bounded historical arrivals at
        or before the Trigger's acceptance.

        Next: ``line.dispatch()`` to run what it found.
        """
        cx = self._playbill
        if cx._pinned:
            pin = cx._assert_pinned_is_live_head("line.evaluate()")
            result = cx._client.evaluate_line(
                cx._instance_id,
                self.name,
                request=api.LineEvaluateRequest(
                    since=since,
                    until=until,
                    dry_run=dry_run,
                    backfill=backfill,
                    limit=limit,
                    cursor=cursor,
                ),
            )
            if _coordinate(result.coordinate) != pin:
                raise cx._pinned_conflict_error(
                    result.coordinate.git_oid, source="live_only", operation="line.evaluate()"
                )
            return result
        return cx._client.evaluate_line(
            cx._instance_id,
            self.name,
            request=api.LineEvaluateRequest(
                since=since,
                until=until,
                dry_run=dry_run,
                backfill=backfill,
                limit=limit,
                cursor=cursor,
            ),
        )

    def dispatch(
        self,
        *,
        occurrence_id: str | None = None,
        limit: int = 100,
        retry: bool = False,
        resolve: bool = False,
        resolution_note: str | None = None,
        cursor: str | None = None,
    ) -> api.LineDispatchResult:
        """Run up to ``limit`` pending occurrences under this connection's authority.

        A full page returns ``cursor``; pass it back to continue past every
        occurrence that page attempted, including those that stayed blocked.
        Pass ``resolve=True`` with ``occurrence_id`` and ``resolution_note`` to
        close one failed or review-required obligation with an explicitly
        reviewed disposition.

        Next: ``cx.get(f"ProcedureRun:{item.run_id}")`` for each admitted run.
        """
        cx = self._playbill
        return cx._client.dispatch_line(
            cx._instance_id,
            self.name,
            request=api.LineDispatchRequest(
                occurrence_id=occurrence_id,
                limit=limit,
                retry=retry,
                resolve=resolve,
                resolution_note=resolution_note,
                cursor=cursor,
            ),
        )

    def run(
        self,
        *,
        event: TriggerEventReference | None = None,
        repeat: bool = False,
        occurrence_id: str | None = None,
        resolution_contract: ResolutionContractReference | None = None,
        parameters: Mapping[str, Any] | None = None,
    ) -> ProcedureRun:
        """Run the Line once now: one manual occurrence, under the Line's own inputs,
        budgets, authority ceiling and mandate. It never selects or consumes a Trigger.

        ``parameters`` override the Line's for this run only, checked against the
        Procedure's params Contract. A run whose parameters differ from the Line's
        runs without the Line's mandate: it may propose, never settle.

        ``event`` is the retained Capture event a Line whose Procedure takes an
        event input runs on; an event the enabled Line already admitted refuses
        unless ``repeat=True``. ``occurrence_id`` only asserts this admission's
        identity, which includes the daemon evaluation instant; it cannot select
        pending work. Use ``line.dispatch(occurrence_id=...)`` for a retained
        pending occurrence shown by ``line.evaluate()`` or ``cx.get(line.ref)``.

        Next: ``run.succeeded`` and ``run.result``, or ``cx.get(f"ProcedureRun:{run.run_id}")``.
        """
        cx = self._playbill
        result = cx._client.run_line(
            cx._instance_id,
            self.name,
            occurrence_id=occurrence_id,
            resolution_contract=resolution_contract,
            event=event,
            repeat=repeat,
            evaluation_time=cx._evaluation_time(),
            parameters=None if parameters is None else dict(parameters),
        )
        return ProcedureRun(cx, result)


class Runbook:
    """A handle on one accepted Runbook by name. Each call reaches the daemon.

    ``run`` runs its steps now, in order, each Line as your manual run and
    each action fired as ``action run`` fires it; it stops at the first step
    that fails or sends writes to review.

    Next: ``runbook.preview()``, then ``runbook.run()``.
    """

    def __init__(self, cx: Cruxible, name: str) -> None:
        self._playbill = cx
        self.name = name

    @property
    def ref(self) -> str:
        """The ``get`` reference for this Runbook's card. Next: ``cx.get(runbook.ref)``."""

        return f"Runbook:{self.name}"

    def preview(self) -> RunbookPreview:
        """What each step can read, write, call, settle and set off; nothing runs.

        Next: ``runbook.run()``.
        """
        cx = self._playbill
        if cx._pinned:
            pin = cx._assert_pinned_is_live_head("runbook.preview()")
            result = cx._client.preview_runbook(cx._instance_id, self.name)
            if result.generation_root != pin.generation_root:
                raise cx._pinned_conflict_error(
                    f"generation_root {result.generation_root}",
                    source="live_only",
                    operation="runbook.preview()",
                )
            return result
        return cx._client.preview_runbook(cx._instance_id, self.name)

    def run(self) -> RunbookRunResult:
        """Run the Runbook now under your authority; the result lists every step.

        Needs governed write. A step that fails stops the run (later steps are
        ``not_run``); a stop for review is not a failure.

        Next: ``cx.get(runbook.ref)`` for its latest runs, or the stopped step's run.
        """
        cx = self._playbill
        return cx._client.run_runbook(cx._instance_id, self.name)

    def __repr__(self) -> str:
        return f"Runbook({self.name!r})"


class Inbox:
    """The Line inbox. A Line's post_inbox terminal posts items it could not decide.

    Items are untyped instance data with a core envelope (Line, node, dedupe
    key, occurrences, sightings with their source Captures, disposition). The
    same payload from the same terminal is one item on any evidence. Posting
    never changes accepted state. An item that recurs is unread again, its prior
    disposition still shown.

    Next: ``inbox.list(status="unread")``.
    """

    def __init__(self, cx: Cruxible) -> None:
        self._playbill = cx

    def list(
        self,
        *,
        line: str | None = None,
        status: api.InboxItemStatus | None = None,
        limit: int | None = None,
        cursor: str | None = None,
    ) -> api.InboxRows:
        """One page of items as compact rows (id, Line, kind, title, status, seen
        count), most recently posted first; follow ``next_cursor``.

        Next: ``inbox.get(row.item_id)`` to read one whole.
        """
        from cruxible_client.contracts.line_inbox import compact_inbox_list

        cx = self._playbill
        return compact_inbox_list(
            cx._client.list_inbox(
                cx._instance_id, line=line, status=status, limit=limit, cursor=cursor
            )
        )

    def get(self, item_id: str) -> api.InboxItem:
        """One item whole: envelope, payload as posted, and its 10 latest dispositions.

        Next: ``inbox.ack(item_id)``, ``inbox.dismiss(item_id, reason=...)`` or ``inbox.link``.
        """
        cx = self._playbill
        return cx._client.get_inbox_item(cx._instance_id, item_id)

    def ack(self, item_id: str, *, reason: str | None = None) -> api.InboxDispositionResult:
        """Acknowledge an item: seen, and owed nothing further. Next: ``inbox.list()``."""
        cx = self._playbill
        return cx._client.ack_inbox_item(cx._instance_id, item_id, reason=reason)

    def dismiss(self, item_id: str, *, reason: str) -> api.InboxDispositionResult:
        """Dismiss an item, recording why it needs nothing. Next: ``inbox.list()``."""
        cx = self._playbill
        return cx._client.dismiss_inbox_item(cx._instance_id, item_id, reason=reason)

    def link(
        self, item_id: str, *, proposal: str | None = None, subject: str | None = None
    ) -> api.InboxDispositionResult:
        """Link an item to the proposal or Subject (``kind/id``) that records your judgment.

        Name exactly one. Next: ``inbox.list()``.
        """
        if (proposal is None) == (subject is None):
            raise ValueError("link names exactly one of proposal or subject")
        target: api.InboxLinkTarget = (
            api.InboxLinkProposal(proposal_id=proposal)
            if proposal is not None
            else api.InboxLinkSubject(subject=cast(str, subject))
        )
        cx = self._playbill
        return cx._client.link_inbox_item(cx._instance_id, item_id, target=target)


class Procedure:
    """A handle on one accepted Procedure by name, read lazily.

    Next: ``procedure.run(input=procedure.input(...))``, or ``cx.get(procedure.ref)`` for its
    readiness and track record.
    """

    def __init__(self, cx: Cruxible, name: str, coordinate: AcceptedCoordinate | None) -> None:
        self._playbill = cx
        self._name = name
        self._coordinate = coordinate
        self._artifact: ProcedureArtifact | None = None
        self._contracts: tuple[Contract, ...] = ()

    @property
    def contracts(self) -> tuple[Contract, ...]:
        """The governed Contracts this Procedure's boundaries pin, with those they nest.

        Next: ``procedure.input(...)`` builds a record of the input Contract.
        """

        _ = self.definition
        return self._contracts

    @property
    def definition(self) -> ProcedureArtifact:
        """Exact accepted definition used for typed inputs and nested bindings.

        Next: ``procedure.input(...)`` to build a typed input.
        """
        if self._artifact is None:
            reading = self._readiness()
            if procedure_artifact_digest(reading.artifact).tagged != reading.artifact_digest:
                raise ValueError("Procedure read does not reproduce its accepted digest")
            self._artifact = reading.artifact
            self._contracts = tuple(reading.contracts)
            self._coordinate = _coordinate(reading.coordinate)
        return self._artifact.model_copy(deep=True)

    @property
    def input(self) -> RecordConstructor:
        """The typed constructor for this Procedure's input record.

        Next: ``procedure.run(input=procedure.input(...))``.
        """

        return procedure_record_constructor(self.definition, "input", self.contracts)

    @property
    def params(self) -> RecordConstructor:
        """The typed constructor for this Procedure's parameter record.

        Next: ``procedure.run(parameters=procedure.params(...))``.
        """

        return procedure_record_constructor(self.definition, "params", self.contracts)

    @property
    def ref(self) -> ProcedureRef:
        """This Procedure as a typed ref. Next: ``cx.get(procedure.ref)``."""

        coordinate = self._coordinate or _coordinate(self._readiness().coordinate)
        return ProcedureRef(self._name, coordinate)

    def _readiness(self) -> api.ProcedureReadiness:
        # The exact accepted artifact behind ``definition`` and ``input``; the
        # public read of how it can run is ``cx.get(procedure.ref)``.
        requested = self._playbill._read_at(self._coordinate)
        result = self._playbill._client.procedure_readiness(
            self._playbill._instance_id,
            self._name,
            at=requested,
        )
        self._playbill._observe_read(
            _coordinate(result.coordinate), expected=requested, historical=requested is not None
        )
        return result

    def run(
        self,
        *,
        input: Record | None = None,
        parameters: Record | None = None,
        bindings: Mapping[str, str] | None = None,
        secrets: Mapping[str, Mapping[str, object]] | None = None,
        at: AcceptedCoordinate | None = None,
        resolution_contract: ResolutionContractReference | None = None,
        trigger_event: TriggerEventReference | None = None,
    ) -> ProcedureRun:
        """Run this Procedure on a typed input (and parameters) and return the run.

        ``parameters`` (made by ``procedure.params``) are the run's values over
        the Procedure's defaults.

        Next: ``run.succeeded`` and ``run.result``, or
        ``cx.get(f"ProcedureRun:{run.run_id}")``.
        """

        if self._playbill._pinned:
            requested, _ = self._playbill._resolve_read_selector(
                at, ref_coordinate=self._coordinate
            )
            assert requested is not None
            self._coordinate = _coordinate(requested)
        else:
            if at is not None and self._coordinate is not None and at != self._coordinate:
                raise ValueError("run coordinate differs from the pinned Procedure")
            if at is not None:
                self._coordinate = at
            requested = self._playbill._read_at(at or self._coordinate)
        if input is not None and not isinstance(input, Record):
            raise TypeError("Procedure.run requires a record made by procedure.input")
        if parameters is not None and not isinstance(parameters, Record):
            raise TypeError("Procedure.run parameters are a record made by procedure.params")
        constructor = self.input
        normalized = constructor() if input is None else constructor.from_wire(input)
        supplied = None
        if parameters is not None:
            record = normalize_canonical(self.params.from_wire(parameters))
            if not isinstance(record, dict):  # pragma: no cover - a Record is an object
                raise TypeError("Procedure.run parameters are a record")
            supplied = record
        result = self._playbill._client.run_procedure(
            self._playbill._instance_id,
            self._name,
            evaluation_time=self._playbill._evaluation_time(),
            at=requested,
            input=normalize_canonical(normalized),
            parameters=supplied,
            bindings=bindings or None,
            secrets=secrets or None,
            resolution_contract=resolution_contract,
            trigger_event=trigger_event,
        )
        return ProcedureRun(
            self._playbill,
            result,
            output=procedure_record_constructor(self.definition, "output", self.contracts),
        )

    def measure(
        self,
        *,
        run: ProcedureRun | str | None = None,
        measurements: Sequence[str] = (),
        at: AcceptedCoordinate | None = None,
    ) -> MeasurementBatch:
        """Evaluate this Procedure's due measurements, crediting ``run`` if given.

        Pending measurements are reported, not evaluated; a standing resolution
        is returned rather than re-derived; calling again with the same run
        replays the same reading.

        Next: ``batch[name]`` for one measurement.
        """

        if self._playbill._pinned:
            requested, _ = self._playbill._resolve_read_selector(
                at, ref_coordinate=self._coordinate
            )
        else:
            if at is not None and self._coordinate is not None and at != self._coordinate:
                raise ValueError("measurement coordinate differs from the pinned Procedure")
            requested = self._playbill._read_at(at or self._coordinate)
        run_id = run.run_id if isinstance(run, ProcedureRun) else run
        if isinstance(run, ProcedureRun) and run_id is None:
            raise ValueError(
                "a run without a run_id was refused at admission and cannot be measured"
            )
        result = self._playbill._client.measure_procedure(
            self._playbill._instance_id,
            self._name,
            request=api.ProcedureMeasureRequest(
                run_id=run_id,
                measurement_names=tuple(sorted(set(measurements), key=lambda item: item.encode())),
                evaluation_time=datetime.fromisoformat(self._playbill._evaluation_time()),
                at=None if requested is None else _coordinate(requested),
            ),
        )
        self._playbill._observe_read(
            result.observation_coordinate, expected=requested, historical=requested is not None
        )
        return _measurement_batch(result)

    def dispose_resolution(
        self,
        resolution_id: str,
        *,
        verdict: Literal["upheld", "overturned"],
        reason: str,
    ) -> api.ProcedureResolutionDispositionResult:
        """Record your judgment on this Procedure's latest measurement answer.

        Find the ID with measure(), readings(), or get. The same verdict,
        reason and reviewer retry returns the original judgment.

        Next: ``readings()`` shows the standing answer this judgment leaves.
        """
        return self._playbill._client.dispose_procedure_resolution(
            self._playbill._instance_id,
            self._name,
            request=api.ProcedureResolutionDispositionRequest(
                resolution_id=resolution_id,
                verdict=verdict,
                reason=reason,
                at=self._playbill._read_at(self._coordinate),
            ),
        )

    def readings(
        self,
        *,
        run: ProcedureRun | str | None = None,
        measurements: Sequence[str] = (),
        limit: int = 50,
        cursor: str | None = None,
        at: AcceptedCoordinate | None = None,
    ) -> api.ProcedureReadingsResult:
        """Inspect measurement standing and retained readings. Never writes.

        A page's ``cursor`` continues that page's selection: the observation
        instant and coordinate the first page was answered at travel inside
        it, so passing the cursor back with the same ``run``/``measurements``
        pages the same selection even though this call stamps a fresh clock.

        Next: ``procedure.measure(run=...)`` to credit a run.
        """

        if self._playbill._pinned:
            self._playbill._assert_pinned_cursor(cursor, kind="readings")
            requested, _ = self._playbill._resolve_read_selector(
                at, ref_coordinate=self._coordinate
            )
        else:
            if at is not None and self._coordinate is not None and at != self._coordinate:
                raise ValueError("readings coordinate differs from the pinned Procedure")
            requested = self._playbill._read_at(at or self._coordinate)
        run_id = run.run_id if isinstance(run, ProcedureRun) else run
        result = self._playbill._client.list_procedure_readings(
            self._playbill._instance_id,
            self._name,
            request=api.ProcedureReadingsRequest(
                run_id=run_id,
                measurement_names=tuple(sorted(set(measurements), key=lambda item: item.encode())),
                evaluation_time=datetime.fromisoformat(self._playbill._evaluation_time()),
                at=None if requested is None else _coordinate(requested),
                limit=limit,
                cursor=cursor,
            ),
        )
        self._playbill._observe_read(
            result.observation_coordinate, expected=requested, historical=requested is not None
        )
        return result


class ProcedureRun:
    """One Procedure run as the daemon reported it.

    Next: ``run.result`` once ``run.succeeded``; ``cx.get(f"ProcedureRun:{run.run_id}")`` for
    its card.
    """

    def __init__(
        self,
        cx: Cruxible,
        raw: api.ProcedureRunState,
        *,
        output: RecordConstructor | None = None,
    ) -> None:
        self._playbill = cx
        self._raw = raw
        self._output = output

    @property
    def run_id(self) -> str | None:
        """The run's ID; None when admission refused it.

        Next: ``cx.get(f"ProcedureRun:{run.run_id}")``.
        """

        return self._raw.run_id

    @property
    def mandate_name(self) -> str | None:
        """The active ProcedureMandate name resolved for this run, if any.

        Next: ``cx.get(f"Mandate:{run.mandate_name}")``.
        """

        return self._raw.mandate_name

    @property
    def status(self) -> str:
        """The run's status. Next: ``run.refresh()`` while ``running``."""

        return self._raw.status

    @property
    def succeeded(self) -> bool:
        """Whether the run succeeded. Next: ``run.result``."""

        return self._raw.status == "succeeded"

    @property
    def result(self) -> Record:
        """The run's output record, typed by the Procedure's output contract.

        Raises unless the run succeeded. Next: write what it found with ``cx.set(...)``.
        """

        if not self.succeeded:
            raise ValueError(f"Procedure has no successful output: {self.status}")
        if self._output is None:
            owner = Procedure(
                self._playbill, str(self._raw.procedure_identity["name"]), self.coordinate
            )
            self._output = procedure_record_constructor(owner.definition, "output", owner.contracts)
        return self._output.from_wire(self._raw.result)

    @property
    def outcome(self) -> api.ProcedureRunState:
        """The run's full served state. Next: ``run.terminal_egress`` for what its terminals
        did.
        """

        return self._raw.model_copy(deep=True)

    @property
    def gate_outcome(self) -> api.GateOutcome | None:
        """Single top-level structured gate outcome for a finished run (F6.2).

        Next: inspect ``gate_outcome.status`` and ``gate_outcome.repair``, or
        ``cx.proposal(gate_outcome.proposal_id).review()``.
        """

        raw = self._raw.gate_outcome
        return None if raw is None else raw.model_copy(deep=True)

    @property
    def terminal_egress(self) -> tuple[ProcedureTerminalEgress, ...]:
        """What each terminal did, with the authority it needed and the run held.

        A settle terminal reports `settle_outcome`: `settled` with the
        `accepted_git_oid`, or `proposed` with its `proposal_id` and
        `fallback_reason`; `capped_by` names the term when the run's authority
        capped it at propose, and `outside_scope` lists why its settle grant's
        scope left the change out (`cruxible.settle.outside_mandate_scope`):
        each ClaimType, change kind, basis and the scope term that excluded it.

        Next: ``cx.proposal(egress.proposal_id).review()`` for a proposed settle.
        """
        return tuple(item.model_copy(deep=True) for item in self._raw.terminal_egress)

    @property
    def receipt(self) -> str | None:
        """The run receipt's digest. Next: ``cx.get(f"ProcedureRun:{run.run_id}",
        detail="proof")``.
        """

        return self._raw.receipt_digest

    @property
    def coordinate(self) -> AcceptedCoordinate:
        """The coordinate the run was bound to.

        Next: ``cx.at(run.coordinate)`` to read what it read.
        """

        return _coordinate(self._raw.coordinate)

    @property
    def children(self) -> tuple[ProcedureRun, ...]:
        """Read the retained child runs through the same authorized run service.

        Next: ``child.result`` on each.
        """
        return tuple(
            ProcedureRun(
                self._playbill,
                self._playbill._client.get_procedure_run(self._playbill._instance_id, link.run_id),
            )
            for link in self._raw.children
        )

    @property
    def track_record(self) -> tuple[GetProcedureTrackRecord, ...]:
        """This run's Procedure's accepted track record: one entry per promotion.

        Read from ``cx.get("Procedure:<name>")`` in this connection's context
        (its live head, or the coordinate it is pinned to), so promotions
        accepted after this run count too. Empty until a promotion of the
        Procedure's run exhaust is accepted. Next: ``cx.get(...)`` with
        ``detail="proof"`` for the Procedure's full accepted definition.
        """

        name = str(self._raw.procedure_identity["name"])
        card = self._playbill._get(f"Procedure:{name}", "summary", None, None).card
        if not isinstance(card, GetProcedureCard):
            raise ValueError(f"get did not answer Procedure:{name} with a Procedure card")
        return card.track_record

    def refresh(self) -> ProcedureRun:
        """Read this run's state again. Next: ``run.status``."""

        if self.run_id is None:
            return self
        self._raw = self._playbill._client.get_procedure_run(
            self._playbill._instance_id, self.run_id
        )
        return self

    def measure(self, *, measurements: Sequence[str] = ()) -> MeasurementBatch:
        """Credit this run's exact grain with every due measurement's standing answer.

        Next: ``batch[name]`` for one measurement.
        """

        if self.run_id is None:
            raise ValueError(
                "a run without a run_id was refused at admission and cannot be measured"
            )
        name = str(self._raw.procedure_identity.get("name", ""))
        # Observation follows the owning live/pinned context, independently of
        # the run's admission coordinate. The daemon verifies the run revision.
        return Procedure(self._playbill, name, None).measure(run=self, measurements=measurements)


__all__ = [
    "FilePipelineInput",
    "KnowledgeCard",
    "Line",
    "MeasurementBatch",
    "MeasurementOutcome",
    "NextPage",
    "Cruxible",
    "Pipeline",
    "PipelineError",
    "PipelinePlan",
    "PipelineRefusalSpec",
    "PipelineStalePreviewError",
    "PipelineTarget",
    "Prediction",
    "PredictionSettlement",
    "Procedure",
    "ProcedureRun",
    "Proposal",
    "SDK_CONTRACT_SNAPSHOT_DIGEST",
    "SourcePipelineInput",
    "StatePipelineInput",
]
