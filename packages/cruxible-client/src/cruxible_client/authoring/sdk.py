"""Synchronous, agent-oriented authoring facade over the Cruxible wire ISA."""

from __future__ import annotations

import base64
import builtins
import hashlib
import json
import os
import re
import time
import unicodedata
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypeAlias, TypeVar, cast, overload

from pydantic import SecretStr, TypeAdapter

import cruxible_client.compatibility as client_compatibility
from cruxible_client import contracts as api
from cruxible_client.authoring.approval import ReviewedProposal, approve_reviewed, review_proposal
from cruxible_client.authoring.attestations import (
    ClaimAttestationSigner,
    prepare_claim_attestation,
)
from cruxible_client.authoring.automation import (
    AffectedLineSummary,
    AffectedMandateSummary,
    AffectedTriggerSummary,
    Automation,
    AutomationSuccessionDraft,
    AutomationSuccessionPreview,
    MandateDemotionInfo,
    MandateRenewalDraft,
    MandateRenewalPreview,
)
from cruxible_client.authoring.blocks import (
    assert_independent_projection_evidence,
    repin_projection_block,
    sync_projection_blocks,
)

if TYPE_CHECKING:
    from cruxible_client.authoring.schema import Ref, Subject
    from cruxible_client.authoring.tx import Tx

    SubjectT = TypeVar("SubjectT", bound=Subject)
else:
    SubjectT = TypeVar("SubjectT")

from cruxible_client.authoring.compact_query import QueryResult, filters_from_mappings
from cruxible_client.authoring.context import (
    ContextResolutionError,
    resolve_context,
)
from cruxible_client.authoring.doc_writes import write_workspace
from cruxible_client.authoring.env_file import merge_env_file, resolve_env_file_path
from cruxible_client.authoring.pipeline import (
    FilePipelineInput,
    PipelineDraft,
    PipelineError,
    PipelineInput,
    PipelinePlan,
    PipelinePreview,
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
from cruxible_client.authoring.procedures import Sequence as ProcedureSequence
from cruxible_client.authoring.procedures import procedure_record_constructor
from cruxible_client.authoring.sdk_types import (
    AccessProfile,
    AuthoringRefusalError,
    CallSite,
    CapabilityNotServed,
    CaptureRef,
    CaptureView,
    Cardinality,
    ClaimRef,
    ClaimRole,
    ClaimRoleNotPermittedError,
    ClaimTypeRef,
    Diagnostic,
    Disposition,
    Duration,
    EffectivePeriod,
    ExactContent,
    ExactContentTypeError,
    LiteralValue,
    LiteralValueTypeError,
    PendingClaimTypeRef,
    PendingSubjectRef,
    ProcedureRef,
    QueryRef,
    ReferenceKindError,
    ReferentSensitivity,
    RefKind,
    RunSourceCapture,
    SourceMapEntry,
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
from cruxible_client.authoring.source_map import (
    DiagnosticSourceMap,
    capture_keyword_sites,
    entries_for_keywords,
)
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
    ArtifactLifecycle,
    ArtifactPin,
)
from cruxible_client.contracts.authoring.inputs import (
    CapabilityInput,
    ContractFieldInput,
    ContractInput,
    ProcedureInput,
    ProcedureMandateInput,
    QueryDefinitionInput,
    lower_authoring_input,
)
from cruxible_client.contracts.authoring.models import (
    AUTHORING_SDK_CONTRACT_SNAPSHOT_DIGEST,
    AUTHORING_SDK_VERSION,
    AttestationAuthoringPayload,
    AuthoringChangeSetMember,
    AuthoringClaimStatement,
    AuthoringExistingClaimDisposition,
    AuthoringIntentView,
    AuthoringProgramOperation,
    AuthoringProgramStamp,
    AuthoringReferenceExpectation,
    AuthoringTriggerSchedule,
    CapabilityAuthoringPayload,
    CaptureContractAuthoringPayload,
    ChangeSetAuthoringPayload,
    ClaimAuthoringPayload,
    ClaimDependencyDrafts,
    ClaimRetirementMember,
    ClaimTypeAuthoringPayload,
    ClaimTypeSuccessionDependent,
    ClaimTypeSuccessionMember,
    ContractAuthoringPayload,
    ExistingCaptureCitationSource,
    LineAuthoringPayload,
    MandateScopeAuthoring,
    ProcedureAuthoringPayload,
    ProcedureMandateAuthoringPayload,
    QueryDefinitionAuthoringPayload,
    ResolutionContractAuthoringPayload,
    ResolvedTriggerCaptureContract,
    SelfSourceBody,
    SubjectAuthoringPayload,
    SubjectCreationAuthoringPayload,
    SubjectKindAuthoringPayload,
    TriggerAuthoringPayload,
    authoring_member_identity,
    authoring_program_digest,
)
from cruxible_client.contracts.authoring_landing import landing_for_surface
from cruxible_client.contracts.backlinks import BacklinksRequest, BacklinksResult
from cruxible_client.contracts.canonical import (
    CanonicalValue,
    normalize_canonical,
)
from cruxible_client.contracts.capture_contract_inputs import CaptureContractInputRecord
from cruxible_client.contracts.capture_erasure import CaptureEraseRequest, CaptureEraseResult
from cruxible_client.contracts.capture_reads import CaptureReadRequest
from cruxible_client.contracts.captures import (
    CaptureContract,
    capture_contract_path,
)
from cruxible_client.contracts.claim_attestations import (
    ClaimAttestation,
    ClaimAttestationAppendResult,
    ClaimStance,
    PreparedClaimAttestationRequest,
)
from cruxible_client.contracts.claim_type_structure import ClaimRole as ClaimRoleValue
from cruxible_client.contracts.claim_types import (
    ClaimAttestationConsequencePolicy,
    ClaimEvidenceFreshness,
    ClaimFreshnessDuration,
    ClaimType,
    EvidenceRequirement,
    RevisionEvidence,
    claim_type_path,
    effective_evidence_requirement,
    effective_revision_evidence,
    render_claim_type,
    retired_successor,
)
from cruxible_client.contracts.claims import (
    ClaimArtifact,
    ClaimRetireDependent,
    ClaimRetirementReason,
    ClaimUnsupportedFormatError,
    LiteralClaimObject,
    SubjectClaimObject,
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
    GetBatchRequest,
    GetCoordinate,
    GetDetail,
    GetProcedureCard,
    GetProcedureTrackRecord,
    GetRequest,
    GetResult,
    GetSubjectCard,
    GetSubjectHistory,
)
from cruxible_client.contracts.identity_normalizers import KeyNormalizer
from cruxible_client.contracts.kits import KitStatus
from cruxible_client.contracts.policies import (
    ClaimAdmissionPolicy,
    ClaimEvidenceAdmissionPolicy,
    ClaimEvidenceAdmissionRule,
    ClaimResolutionPolicy,
)
from cruxible_client.contracts.predictions import (
    ObservationSettlementEvidence,
    PredictRequest,
    ResolutionContractInput,
    TerminalSettlementEvidence,
)
from cruxible_client.contracts.principals import PRINCIPAL_KEY_ENV
from cruxible_client.contracts.procedures.acquisition_rules import LineAcquisitionRule
from cruxible_client.contracts.procedures.artifacts import (
    ProcedureArtifact,
    procedure_artifact_digest,
)
from cruxible_client.contracts.procedures.line_specs import LineBudgetsInput, LineFindings
from cruxible_client.contracts.procedures.results import ProcedureTerminalEgress
from cruxible_client.contracts.procedures.windows import (
    TriggerEventReference,
)
from cruxible_client.contracts.projection import AcceptedCoordinate
from cruxible_client.contracts.provider_operations import OperationEffect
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
from cruxible_client.contracts.semantic import SemanticAddress
from cruxible_client.contracts.shapes import (
    Contract,
    FieldType,
    claim_value_kind,
    coerce_field_type,
)
from cruxible_client.contracts.subject_kinds import SubjectKeyPart, SubjectKeyReference
from cruxible_client.contracts.subjects import SubjectShell
from cruxible_client.contracts.temporal import format_datetime, temporal_value_text
from cruxible_client.contracts.triggers import InternalActionName
from cruxible_client.contracts.write import (
    AboutChange,
    AddChange,
    AppendSection,
    Change,
    ClaimValue,
    CreateChange,
    CreatedSubject,
    CreateKeyPart,
    DocOp,
    Evidence,
    ExpectedValue,
    FileEvidence,
    NoneValue,
    RebindChange,
    RepinChange,
    ReplaceSection,
    RetireChange,
    RetireRequest,
    SectionEvidence,
    SelfEvidence,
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
from cruxible_client.errors import CoreError
from cruxible_client.transport.http import CruxibleClient, configured_principal_id

if TYPE_CHECKING:  # pragma: no cover - typing only
    from cruxible_client.authoring.files import WorkspaceCatalog
    from cruxible_client.authoring.links import GuidanceLinkOutcome
    from cruxible_client.authoring.source_file import Sources
    from cruxible_client.authoring.vocabulary_file import Vocabulary
    from cruxible_client.contracts.procedures.authored import ProcedureLimits

SDK_CONTRACT_SNAPSHOT_DIGEST = AUTHORING_SDK_CONTRACT_SNAPSHOT_DIGEST

_SUBJECT_RE = re.compile(
    r"^(?P<kind>[a-z][a-z0-9_]{0,63}(?:\.[a-z][a-z0-9_]{0,63})*)/"
    r"(?P<identifier>[a-z][a-z0-9_.-]{0,255})$"
)
#: A Claim's Subject or Subject value: ``kind/<id, alias or single key value>``,
#: which core resolves at lowering; the text is one ledger path segment.
_SUBJECT_REF_RE = re.compile(
    r"^(?P<kind>[a-z][a-z0-9_]{0,63}(?:\.[a-z][a-z0-9_]{0,63})*)/"
    r"(?P<identifier>[^/\\\x00-\x1f\x7f]{1,1024})$"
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


def _subject_address(value: str) -> SemanticAddress:
    """A Subject a Claim names: its id, or an alias or single key value core resolves."""

    match = _SUBJECT_REF_RE.fullmatch(value)
    if match is None:
        raise ValueError(
            "subject must use canonical <subject-kind>/<id, alias or single key value> "
            "shorthand, with no '/' in the text"
        )
    text = unicodedata.normalize("NFC", match["identifier"])
    return SemanticAddress.whole_artifact(f"subjects/{match['kind']}/{text}.json")


def _creation_address(value: object) -> SemanticAddress | None:
    """The address of a Subject a creation member of the same set lands on, if ``value`` is one."""

    if not isinstance(value, PendingSubjectRef) or value.creation is None:
        return None
    kind, _, digest = value.creation.removeprefix("SubjectCreation:").rpartition("@")
    return SemanticAddress.subject_creation(kind, digest)


def _key_part_value(
    value: str | int | bool | SubjectRef | SubjectKeyReference | SubjectCreationDraft,
) -> str | int | bool | SubjectClaimObject:
    """One creation key part as sent: a literal, or a pair's end as a Subject object."""

    if isinstance(value, SubjectCreationDraft):
        end_kind, _, digest = value.member_identity.removeprefix("SubjectCreation:").rpartition("@")
        return SubjectClaimObject(address=SemanticAddress.subject_creation(end_kind, digest))
    if isinstance(value, SubjectRef):
        return SubjectClaimObject(
            address=_creation_address(value) or _subject_address(value.address)
        )
    if isinstance(value, SubjectKeyReference):
        return SubjectClaimObject(
            address=SemanticAddress.subject_key(value.subject_kind, value.key)
        )
    return value


def _key_reference_text(value: SubjectKeyReference) -> str:
    """How a key reference reads in a program stamp: ``kind{key part=value, ...}``."""

    parts = (
        ", ".join(f"{name}={part!r}" for name, part in sorted(value.key.items()))
        if isinstance(value.key, dict)
        else repr(value.key)
    )
    return f"{value.subject_kind}{{{parts}}}"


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

_REFERENCE_KINDS: Mapping[RefKind, str] = {
    RefKind.SUBJECT: "Subject",
    RefKind.CLAIM_TYPE: "ClaimType",
    RefKind.CLAIM: "Claim",
    RefKind.PROCEDURE: "Procedure",
    RefKind.QUERY: "QueryDefinition",
    RefKind.SOURCE: "Source",
}


def _expectation(
    value: str | TypedRef,
    *,
    expected: RefKind,
    payload_path: str,
) -> AuthoringReferenceExpectation | None:
    if isinstance(value, str):
        return None
    _address(value, expected)
    if isinstance(value, (PendingSubjectRef, PendingClaimTypeRef)):
        # A same-set definition did not exist at the coordinate this ref names,
        # so asserting it there would refuse in preflight against the base tree.
        # The set lowers definitions before the members that read them.
        return None
    return AuthoringReferenceExpectation(
        payload_path=payload_path,
        artifact_kind=cast(Any, _REFERENCE_KINDS[expected]),
        address=_claim_id(cast(ClaimRef, value)) if expected is RefKind.CLAIM else value.address,
        minted_coordinate=value.coordinate,
    )


def _sorted_expectations(
    values: Sequence[AuthoringReferenceExpectation | None],
) -> tuple[AuthoringReferenceExpectation, ...]:
    return tuple(
        sorted(
            (value for value in values if value is not None),
            key=lambda item: (
                item.payload_path.encode("utf-8"),
                item.artifact_kind.encode("ascii"),
                item.address.encode("utf-8"),
            ),
        )
    )


def _program_stamp(operation: str, decisions: Mapping[str, object]) -> AuthoringProgramStamp:
    operation_value = AuthoringProgramOperation(operation=operation, decisions=dict(decisions))
    return AuthoringProgramStamp(
        program_digest=authoring_program_digest(
            sdk_contract_snapshot_digest=SDK_CONTRACT_SNAPSHOT_DIGEST,
            operations=(operation_value,),
        ),
        sdk_version=AUTHORING_SDK_VERSION,
        sdk_contract_snapshot_digest=SDK_CONTRACT_SNAPSHOT_DIGEST,
    )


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


@dataclass(frozen=True)
class NextPage:
    """The whole ``cx.next(...)`` queue for this caller: iterate it for the items.

    ``status`` is the environment the queue was read in. A row whose repair this caller cannot
    run stays with ``repair_requires`` set. Next: run an item's ``repair.command``, or
    ``cx.get(item.subject_identity)`` to look first.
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

    def __iter__(self):  # type: ignore[no-untyped-def]
        return iter(self.items)

    def __str__(self) -> str:
        """The queue as ``cruxible next`` prints it; ``repr()`` is its first line. Reads nothing."""

        from cruxible_client.contracts.text_display import next_lines

        return "\n".join(
            next_lines(status=self.status, items=self.items, unobserved=self.unobserved)
        )

    def __repr__(self) -> str:
        """The first line of what the CLI prints (S1); the fields hold the whole page."""

        from cruxible_client.contracts.text_display import one_line_repr

        return one_line_repr(self)


@dataclass(frozen=True)
class ClaimTypeDraft:
    """A ClaimType definition built by ``cx.claim_type(...)``, not yet proposed.

    Next: ``draft.propose(proposal_name=...)``, or
    ``cx.changes(rationale=...).claim_type(draft)`` to define it beside Claims that use it.
    """

    _playbill: Cruxible = field(repr=False, compare=False)
    definition: ClaimType

    @property
    def predicate(self) -> str:
        """The predicate this ClaimType defines. Next: ``draft.propose(proposal_name=...)``."""

        return self.definition.predicate

    def propose(self, *, proposal_name: str) -> ClaimTypeProposal:
        """Propose this ClaimType as its own proposal, with its evidence-policy lint.

        A ClaimType proposed on its own is linted the way `claim-type propose`
        lints it; the result carries that lint beside the plain proposal handle.

        Next: ``result.lint.warnings``, then ``result.proposal.review()``,
        ``.approve(...)`` and ``.activate()``.
        """

        from cruxible_client.contracts.builtin_claim_types import (
            BUILTIN_CLAIM_TYPES,
            BuiltinClaimTypeName,
        )

        cx = self._playbill
        builtin = BUILTIN_CLAIM_TYPES.get(self.predicate)
        if builtin is not None and self.definition == builtin:
            result = cx._client.propose_builtin_claim_type(
                cx._instance_id,
                builtin=cast(BuiltinClaimTypeName, self.predicate),
                proposal_name=proposal_name,
                base=_api_coordinate(cx.coordinate),
            )
        else:
            value = self.definition.model_dump(
                mode="json",
                exclude={
                    "artifact_format",
                    "identity",
                    "lifecycle",
                    "subject_scope",
                    "slot_policy",
                },
            )
            for field_name in ("evidence_requirement", "revision_evidence", "canonical_form"):
                if value.get(field_name) is None:
                    value.pop(field_name, None)
            result = cx._client.propose_claim_type_input(
                cx._instance_id,
                input=value,
                proposal_name=proposal_name,
                base=_api_coordinate(cx.coordinate),
            )
        admission = result.proposal.proposal.get("admission")
        proposal_id = admission.get("proposal_id") if isinstance(admission, Mapping) else None
        if not isinstance(proposal_id, str):
            raise ValueError("claim-type proposal omitted its proposal_id")
        return ClaimTypeProposal(
            proposal=Proposal(self._playbill, proposal_id),
            lint=result.lint,
        )


@dataclass(frozen=True)
class _IntentDraft:
    _playbill: Cruxible = field(repr=False, compare=False)
    payload: (
        ClaimAuthoringPayload
        | ProcedureAuthoringPayload
        | SubjectAuthoringPayload
        | ChangeSetAuthoringPayload
        | QueryDefinitionAuthoringPayload
    )
    reference_expectations: tuple[AuthoringReferenceExpectation, ...]
    program_stamp: AuthoringProgramStamp
    source_map: DiagnosticSourceMap

    def prepare(self) -> Intent:
        """Compile and preflight this draft as an intent, without submitting it.

        Next: ``intent.refused`` and ``intent.diagnostics`` (each names its call site), then
        ``intent.submit()``.
        """

        result = self._playbill._client.compile_authoring(
            self._playbill._instance_id,
            payload=self.payload.model_dump(mode="json"),
            reference_expectations=[
                item.model_dump(mode="json") for item in self.reference_expectations
            ],
            program_stamp=self.program_stamp.model_dump(mode="json"),
        )
        return Intent.from_preflight(self._playbill, self, result)

    def submit(self, *, accept: WriteAccept = "if_allowed") -> Intent:
        """Compile and submit in one request; the daemon preflights once.

        Equivalent to ``prepare().submit()`` without the separate preflight and
        its round trips. A refused preflight returns an unsubmitted intent whose
        ``refused`` and ``diagnostics`` report it, exactly as ``prepare()`` does.

        Lands when policy and caller allow; ``accept="never"`` keeps the proposal.
        Next: ``intent.outcome`` for its coordinate or stop reason;
        ``intent.diagnostics`` if it was refused.
        """

        result = self._playbill._client.submit_authoring(
            self._playbill._instance_id,
            payload=self.payload.model_dump(mode="json"),
            reference_expectations=[
                item.model_dump(mode="json") for item in self.reference_expectations
            ],
            program_stamp=self.program_stamp.model_dump(mode="json"),
            accept=write_accept(accept),
        )
        self._playbill._observe_authoring_submit(result)
        return Intent(
            self._playbill,
            self,
            result.intent,
            preflight=result.preflight,
            candidate_status=result.status,
            outcome=result.outcome,
            warnings=result.warnings,
        )


@dataclass(frozen=True)
class ClaimDraft(_IntentDraft):
    """One Claim drafted by ``cx.claim(...)``.

    Next: ``draft.submit()``, or ``draft.prepare()`` first.
    """

    def derived_by(self, derivation: object) -> ClaimDraft:
        """Not served: derivation carry needs its own approved contract.

        Raises ``CapabilityNotServed``. Next: ``draft.submit()`` without it.
        """

        del derivation
        raise CapabilityNotServed(
            code="cruxible.sdk.derivation_carry_not_served",
            capability="derivation_carry",
            repair=("Remove derived_by() or use a separately approved derivation-carry contract."),
        )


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


#: Every form ``cx.procedure`` accepts.
ProcedureDefinitionInput: TypeAlias = ProcedureInput | ProcedureSequence


@dataclass(frozen=True)
class ProcedureDraft(_IntentDraft):
    """One Procedure drafted by ``cx.procedure(definition=...)``.

    Next: ``draft.submit()``; once accepted, ``cx.accepted_procedure(name).run(...)``.
    """

    pass


@dataclass(frozen=True)
class QueryDraft(_IntentDraft):
    """One named query drafted by ``cx.query_definition(definition=...)``.

    Next: ``draft.submit()``; once accepted, ``cx.query(name=..., params={...})``.
    """

    pass


def carry(claim: str | ClaimRef) -> ClaimTypeSuccessionDependent:
    """Carry one dependent to the successor by re-pinning it, unchanged.

    Available when the dependent still says something true under the successor.
    A successor that changes `object_kind` refuses this for a live Claim: its
    object no longer says what the ClaimType now means.
    """

    return ClaimTypeSuccessionDependent(
        identity=_claim_identity(claim),
        disposition="successor",
    )


def rescind(claim: str | ClaimRef) -> ClaimTypeSuccessionDependent:
    """Tombstone one dependent because it should never have been stated.

    The tombstone keeps the exact statement it was accepted with, under the
    vocabulary it was accepted under -- that is what makes the record readable
    after the vocabulary moves, rather than silently rewritten.
    """

    return ClaimTypeSuccessionDependent(
        identity=_claim_identity(claim),
        disposition="retire",
        claim_retirement_reason="was-rescinded",
    )


def retire(
    claim: str | ClaimRef,
    *,
    reason: ClaimRetirementReason,
    effective_until: datetime | None = None,
) -> ClaimTypeSuccessionDependent:
    """Retire one dependent with an attributed reason as the succession lands."""

    return ClaimTypeSuccessionDependent(
        identity=_claim_identity(claim),
        disposition="retire",
        claim_retirement_reason=reason,
        claim_effective_until=effective_until,
    )


def re_author(
    claim: str | ClaimRef,
    *,
    with_: str | ClaimRef | None = None,
) -> ClaimTypeSuccessionDependent:
    """Say this dependent again, under the successor, as a sibling Claim member.

    The sibling revises this same Claim -- a re-authoring keeps the identity,
    the subject, the predicate and the exact predecessor digest of what it
    re-states -- so `with_` is only ever an explicit spelling of what `claim`
    already says, and `re_author(claim)` alone is complete.
    """

    return ClaimTypeSuccessionDependent(
        identity=_claim_identity(claim),
        disposition="re_author",
        successor_claim_id=_claim_id(claim if with_ is None else with_),
    )


def _claim_id(claim: str | ClaimRef) -> str:
    return _address(claim, RefKind.CLAIM).removeprefix("Claim:")


def _claim_identity(claim: str | ClaimRef) -> ArtifactIdentity:
    return ArtifactIdentity(kind="Claim", name=_claim_id(claim))


@dataclass(frozen=True)
class DraftPreview:
    """Single-pass preflight preview across staged + accepted shapes and daemon preparation.

    No proposal is admitted and no accepted state is modified.
    Next: fix any ``local_diagnostics`` or ``diagnostics``, or call ``preview.intent.submit()``.
    """

    ready: bool
    intent: Intent
    diagnostics: tuple[Diagnostic, ...] = ()
    local_diagnostics: tuple[Any, ...] = ()
    coordinate: AcceptedCoordinate | None = None

    @property
    def refused(self) -> bool:
        return not self.ready


@dataclass(frozen=True)
class _ChangeSetMember:
    payload: AuthoringChangeSetMember
    expectations: tuple[AuthoringReferenceExpectation, ...]
    source_map: DiagnosticSourceMap
    decisions: dict[str, object]
    procedure_spec: Any = None


@dataclass
class ChangeSetDraft:
    """One authoring intent under construction, carrying any mix of members.

    Authoring surfaces and changesets are one-to-one: everything added here
    lowers once, proposes once and generates once, and the whole intent admits
    or refuses together. There is no member ceiling -- how many members one
    daemon will receive in a single submission is an operator admission knob.

    Next: add members (``.claim``, ``.subject``, ``.claim_type``, ``.retire``, ...), then
    ``.submit()``.
    """

    _playbill: Cruxible = field(repr=False, compare=False)
    rationale: str | None = None
    _members: list[_ChangeSetMember] = field(default_factory=list, repr=False)
    #: Key fields staged with ``.field(..., key=True)``, by kind, in call order.
    _keys: dict[str, list[str]] = field(default_factory=dict, repr=False)

    def claim(
        self,
        *,
        subject: str | SubjectRef | SubjectKeyReference,
        predicate: str | ClaimTypeRef,
        value: CanonicalValue | SubjectRef | SubjectKeyReference | LiteralValue | ExactContent,
        role: ClaimRole | str,
        rationale: str,
        supported_by: EvidenceSelection | CaptureRef | None = None,
        copied_from: EvidenceSelection | CaptureRef | None = None,
        self_source: str | None = None,
        qualifier: str | None = None,
        effective_period: EffectivePeriod | None = None,
        revises: str | ClaimRef | None = None,
        dispositions: Mapping[str | ClaimRef, Disposition | str] | None = None,
        subject_definition: SubjectDraft | None = None,
        claim_type_definition: ClaimTypeDraft | None = None,
    ) -> ChangeSetDraft:
        """Add one Claim to this changeset; the signature is `Cruxible.claim`'s.

        Next: more members, then ``.submit()``.
        """

        draft = self._playbill._claim_draft(
            sites=capture_keyword_sites("claim", stacklevel=1),
            subject=subject,
            predicate=predicate,
            value=value,
            role=role,
            rationale=rationale,
            supported_by=supported_by,
            copied_from=copied_from,
            self_source=self_source,
            qualifier=qualifier,
            effective_period=effective_period,
            revises=revises,
            dispositions={} if dispositions is None else dispositions,
            subject_definition=subject_definition,
            claim_type_definition=claim_type_definition,
            staged_claim_types=self._staged_claim_types(),
        )
        assert isinstance(draft.payload, ClaimAuthoringPayload)
        self._members.append(
            _ChangeSetMember(
                payload=draft.payload,
                expectations=draft.reference_expectations,
                source_map=draft.source_map,
                decisions={"kind": "claim", "predicate": _address(predicate, RefKind.CLAIM_TYPE)},
            )
        )
        return self

    def signed_attestation(self, attestation: ClaimAttestation) -> ChangeSetDraft:
        """Add an already signed statement, without changing its bytes or Claim.

        It becomes accepted only when this changeset passes ordinary approval
        and activation. The authenticated submitter need not be its signer.

        Next: ``.submit()``.
        """
        self._members.append(
            _ChangeSetMember(
                payload=AttestationAuthoringPayload(attestation=attestation),
                expectations=(),
                source_map=DiagnosticSourceMap(()),
                decisions={
                    "kind": "attestation",
                    "claim": attestation.statement.claim_identity.qualified,
                },
            )
        )
        return self

    def attestation(
        self,
        claim: ClaimRef | str,
        *,
        stance: ClaimStance,
        signer: ClaimAttestationSigner,
        valid_until: datetime | None = None,
    ) -> ChangeSetDraft:
        """Sign an exact Claim and stage it in this governed batch.

        Next: ``.submit()``.
        """
        identity = claim.address if isinstance(claim, ClaimRef) else claim
        prepared = PreparedClaimAttestationRequest(
            claim_id=identity.removeprefix("Claim:"),
            stance=stance,
            valid_until=valid_until,
            referent_coordinate=claim.coordinate
            if isinstance(claim, ClaimRef)
            else self._playbill.coordinate
            if self._playbill._pinned
            else None,
            attested_at=datetime.fromisoformat(self._playbill._evaluation_time()),
        )
        return self.signed_attestation(
            prepare_claim_attestation(
                self._playbill._client,
                self._playbill._instance_id,
                prepared=prepared,
                signer=signer,
            )
        )

    def _staged_claim_types(self) -> dict[str, ClaimType]:
        """The ClaimType definitions this set stages, by predicate.

        A ref returned by `.claim_type(...)` already carries its object kind, so
        a caller who keeps the ref needs nothing here. A caller who names the
        predicate as a string does: the object-kind lookup would otherwise skip
        the definition sitting in this very set and read the accepted
        coordinate, where in a first generation there is no coordinate at all.
        Same set, same answer, whichever way the predicate is spelled.
        """

        return {
            member.payload.claim_type.predicate: member.payload.claim_type
            for member in self._members
            if isinstance(member.payload, ClaimTypeAuthoringPayload)
        }

    def subject(
        self, definition: SubjectDraft | SubjectShell | SubjectCreationDraft
    ) -> PendingSubjectRef:
        """Create one Subject in this changeset, or change an existing one, and return a ref.

        A ``SubjectCreationDraft`` (``cx.new_subject(...)``, ``w.<kind>.define(value)``)
        creates a Subject by its kind and key; core assigns its id. The ref it
        returns names that creation member, and is usable as ``subject=`` or
        ``value=`` in the same set: core resolves it to the Subject the member
        lands on -- the one it creates, or the existing one its key names -- for a
        keyed and a minted kind alike. The submit result reports the id. A
        ``SubjectDraft`` or shell is a successor of an existing Subject (to retire
        it, say); it never creates one.

        Next: ``.claim(subject=ref, ...)`` about it, then ``.submit()``.
        """

        if isinstance(definition, SubjectCreationDraft):
            self._members.append(
                _ChangeSetMember(
                    payload=definition.creation,
                    expectations=(),
                    source_map=DiagnosticSourceMap(()),
                    decisions={"kind": "subject", "subject_kind": definition.creation.subject_kind},
                )
            )
            identity = definition.creation.member_identity
            return PendingSubjectRef(
                address=identity, coordinate=self._playbill.coordinate, creation=identity
            )
        shell = definition.shell if isinstance(definition, SubjectDraft) else definition
        self._members.append(
            _ChangeSetMember(
                payload=SubjectAuthoringPayload(subject=shell),
                expectations=(),
                source_map=DiagnosticSourceMap(()),
                decisions={"kind": "subject", "subject": shell.identity.name},
            )
        )
        return PendingSubjectRef(
            address=shell.identity.name,
            coordinate=self._playbill.coordinate,
        )

    @overload
    def contract(self, definition: ContractInput, /) -> ChangeSetDraft: ...

    @overload
    def contract(
        self,
        name: str,
        /,
        *,
        version: int = 1,
        fields: Mapping[str, str | ContractFieldInput],
        description: str | None = None,
    ) -> ChangeSetDraft: ...

    def contract(
        self,
        name_or_definition: str | ContractInput,
        /,
        *,
        version: int = 1,
        fields: Mapping[str, str | ContractFieldInput] | None = None,
        description: str | None = None,
    ) -> ChangeSetDraft:
        """Define one Contract version inside this changeset.

        Pass a ``ContractInput``, or ``(name, fields=..., version=1, description=...)``
        backed by ``ContractInput`` and the shared authoring-input lowering. Each field
        uses the closed Contract type grammar (for example ``"string"``,
        ``"int{0..9}"``, ``"enum[a, b]"``, ``"list<string>{max_items: 50}"``, or a
        nested Contract ``"name@N"``).

        Next: ``.capability(...)`` or ``.capture_contract(...)``, then ``.submit()``.
        """

        if isinstance(name_or_definition, ContractInput):
            if fields is not None or description is not None or version != 1:
                raise TypeError(
                    "contract() takes either a ContractInput or "
                    "(name, fields=..., version=..., description=...)"
                )
            definition = name_or_definition
        else:
            if fields is None:
                raise TypeError("contract(name, ...) requires fields=")
            definition = ContractInput(
                kind="contract",
                name=name_or_definition,
                version=version,
                description=description,
                fields=dict(fields),
            )
        payload = lower_authoring_input(definition)
        assert isinstance(payload, ContractAuthoringPayload)
        self._members.append(
            _ChangeSetMember(
                payload=payload,
                expectations=(),
                source_map=DiagnosticSourceMap(()),
                decisions=definition.model_dump(mode="json"),
            )
        )
        return self

    @overload
    def capability(self, definition: CapabilityInput, /) -> ChangeSetDraft: ...

    @overload
    def capability(
        self,
        name: str,
        /,
        *,
        version: int = 1,
        description: str,
        effect: OperationEffect,
        in_: str,
        out: str,
    ) -> ChangeSetDraft: ...

    def capability(
        self,
        name_or_definition: str | CapabilityInput,
        /,
        *,
        version: int = 1,
        description: str | None = None,
        effect: OperationEffect | None = None,
        in_: str | None = None,
        out: str | None = None,
    ) -> ChangeSetDraft:
        """Define one Capability version inside this changeset.

        Pass a ``CapabilityInput``, or ``(name, description=..., effect=...,
        in_="req@1", out="resp@1", version=1)`` backed by ``CapabilityInput``
        and the shared authoring-input lowering. ``in_`` and ``out`` name
        Contracts accepted earlier or defined in this same changeset. Package
        and publish providers with ``cruxible provider publish``.

        Next: ``.procedure(...)`` or ``.submit()``.
        """

        if isinstance(name_or_definition, CapabilityInput):
            if (
                description is not None
                or effect is not None
                or in_ is not None
                or out is not None
                or version != 1
            ):
                raise TypeError(
                    "capability() takes either a CapabilityInput or "
                    "(name, description=..., effect=..., in_=..., out=..., version=...)"
                )
            definition = name_or_definition
        else:
            if description is None or effect is None or in_ is None or out is None:
                raise TypeError(
                    "capability(name, ...) requires description=, effect=, in_=, and out="
                )
            definition = CapabilityInput.model_validate(
                {
                    "kind": "capability",
                    "name": name_or_definition,
                    "version": version,
                    "description": description,
                    "effect": effect,
                    "in": in_,
                    "out": out,
                }
            )
        payload = lower_authoring_input(definition)
        assert isinstance(payload, CapabilityAuthoringPayload)
        self._members.append(
            _ChangeSetMember(
                payload=payload,
                expectations=(),
                source_map=DiagnosticSourceMap(()),
                decisions=definition.model_dump(mode="json", by_alias=True),
            )
        )
        return self

    def capture_contract(
        self, contract: CaptureContract | CaptureContractInputRecord
    ) -> ChangeSetDraft:
        """Define one CaptureContract inside this changeset.

        Next: more members, then ``.submit()``.
        """

        self._members.append(
            _ChangeSetMember(
                payload=CaptureContractAuthoringPayload(capture_contract=contract),
                expectations=(),
                source_map=DiagnosticSourceMap(()),
                decisions={
                    "kind": "capture_contract",
                    "name": contract.name
                    if isinstance(contract, CaptureContractInputRecord)
                    else contract.identity.name,
                },
            )
        )
        return self

    def resolution_contract(self, contract: ResolutionContract) -> ChangeSetDraft:
        """Define one ResolutionContract inside this changeset.

        Next: more members, then ``.submit()``.
        """

        self._members.append(
            _ChangeSetMember(
                payload=ResolutionContractAuthoringPayload(resolution_contract=contract),
                expectations=(),
                source_map=DiagnosticSourceMap(()),
                decisions={"kind": "resolution_contract", "name": contract.identity.name},
            )
        )
        return self

    def procedure(
        self,
        *,
        definition: ProcedureInput | ProcedureSequence,
    ) -> ChangeSetDraft:
        """Compose a Procedure with its Line and mandate in one existing changeset.

        Stages the Procedure's spec directly without calling ``Sequence.build()``
        eagerly so ``preview()`` and ``prepare()`` run combined graph, layout,
        and staged/accepted shape checks in one pass.

        Next: ``.line(name=..., procedure=...)`` to run it, then ``.submit()``.
        """
        sites = capture_keyword_sites("procedure", stacklevel=1)
        if isinstance(definition, ProcedureSequence):
            authored_spec = definition.spec()
            retire = False
        elif isinstance(definition, ProcedureInput):
            authored_spec = definition.spec
            retire = definition.retire
        else:
            raise TypeError("procedure definition must be a ProcedureInput or a Sequence")
        payload = ProcedureAuthoringPayload(
            definition={
                "name": authored_spec.procedure,
                "procedure_spec": authored_spec.model_dump(mode="json", by_alias=True),
            },
            activation_policy=authored_spec.activation,
            retire=retire,
        )
        source_map = DiagnosticSourceMap(
            entries_for_keywords(
                builder="procedure",
                emitted={
                    "definition": (
                        "definition",
                        "generated",
                        "activation_policy",
                        "retire",
                    ),
                },
                sites=sites,
            )
        )
        self._members.append(
            _ChangeSetMember(
                payload=payload,
                expectations=(),
                source_map=source_map,
                decisions={"kind": "procedure", "payload": payload.model_dump(mode="json")},
                procedure_spec=authored_spec,
            )
        )
        return self

    def procedure_mandate(self, definition: ProcedureMandateInput) -> ChangeSetDraft:
        """Stage a typed mandate through the shared authoring-input lowering.

        Next: more members, then ``.submit()``.
        """
        payload = lower_authoring_input(definition)
        assert isinstance(payload, ProcedureMandateAuthoringPayload)
        self._members.append(
            _ChangeSetMember(
                payload=payload,
                expectations=(),
                source_map=DiagnosticSourceMap(()),
                decisions=definition.model_dump(mode="json"),
            )
        )
        return self

    def line(
        self,
        *,
        name: str,
        procedure: str,
        bindings: Mapping[str, str] | None = None,
        secrets: Mapping[str, Mapping[str, object]] | None = None,
        findings: LineFindings | None = None,
        acquisition: Mapping[str, Mapping[str, object]] | None = None,
        max_authority: Literal["observe", "propose", "settle"] | None = None,
        trigger_input: str | None = None,
        parameters: CanonicalValue | None = None,
        budgets: Mapping[str, int] | None = None,
        occurrence_epoch: int = 1,
        retire: bool = False,
    ) -> ChangeSetDraft:
        """Define one Line inside this changeset, naming its Procedure and slot bindings.

        Lowering pins the Procedure's exact version (accepted at the base or
        defined earlier in this same set) and binds every slot to one exact
        ``{build, operation}``: ``bindings`` maps a slot (or
        ``<invoke node>.<slot>``) to ``provider[/build]#operation``; a slot left
        out is fitted, and exactly one live operation must serve its capability. A Line
        runs when run explicitly, or, once it is enabled, when a Trigger aimed
        at it fires (:meth:`trigger`; a Trigger does nothing until then), and
        inherits the Procedure's hard caps as its budget unless one is given.
        ``trigger_input`` binds the triggering Capture (or a manual run's
        event input) to one capture output, ``<alias>.<field>``, of a call
        with that one capture field; the Line then accepts only that field's
        exact CaptureContract event, and every Trigger aimed at it must fire
        on it.
        Missing or ineligible trigger material refuses admission, without a re-fetch.

        Lowering refuses a Procedure with an ``exhaust_tap`` node: no run path
        admits one, so the Line could never run.
        ``acquisition`` maps a capture output, ``<alias>.<field>``, to
        ``{max_age, on_unavailable, ...}`` and replaces the Procedure's default
        for it.
        ``parameters`` are the Procedure's params: values over its params
        defaults, checked against its params Contract (a field of its input
        refuses ``cruxible.authoring.line_parameters_refused``). ``max_authority`` (observe,
        propose or settle) caps this Line below its Procedure's own capability
        and defaults to it. A Line that proposes or settles also needs a live
        ProcedureMandate covering its Procedure before it can run or be enabled;
        an observe-only Line needs none (enabling still needs governed write).

        Next: ``.submit()``; once accepted, ``cx.line(name).enable()`` or ``cx.line(name).run()``.
        """

        self._members.append(
            _ChangeSetMember(
                payload=LineAuthoringPayload.model_validate(
                    {
                        "name": name,
                        "procedure_name": procedure,
                        "findings": findings or LineFindings(),
                        "bindings": {} if bindings is None else dict(bindings),
                        **(
                            {
                                "secrets": {
                                    slot: dict(slot_secrets)
                                    for slot, slot_secrets in secrets.items()
                                }
                            }
                            if secrets
                            else {}
                        ),
                        "acquisition": {
                            alias: LineAcquisitionRule.model_validate(rule)
                            for alias, rule in (acquisition or {}).items()
                        },
                        "max_authority": max_authority,
                        "trigger_input": trigger_input,
                        "parameters": {} if parameters is None else parameters,
                        "budgets": (
                            None
                            if budgets is None
                            else LineBudgetsInput.model_validate(dict(budgets))
                        ),
                        "occurrence_epoch": occurrence_epoch,
                        "retire": retire,
                    }
                ),
                expectations=(),
                source_map=DiagnosticSourceMap(()),
                decisions={"kind": "line", "name": name, "procedure": procedure},
            )
        )
        return self

    def trigger(
        self,
        *,
        name: str,
        schedule: AuthoringTriggerSchedule,
        line: str | None = None,
        action: InternalActionName | None = None,
        retire: bool = False,
    ) -> ChangeSetDraft:
        """Define one Trigger inside this changeset: a schedule aimed at one target.

        Name exactly one of ``line`` (an accepted Line, or one defined in this
        same set) or ``action`` (a registered internal action such as
        ``floor.refresh``), which takes cadence, cron or generation_accepted;
        a Line takes any schedule that supplies its input. A Trigger aimed at a
        Line does nothing until the Line is enabled (``cx.line(name).enable()``).
        For capture landings, pass ``CaptureLandingByNameSchedule(capture_contract=
        "security.advisory")`` from ``contracts.authoring.models``. Prepare resolves
        the live contract at the pinned base or in this set and retains its exact
        digest. For a Capture-anchored window, use ``WindowCloseAuthoringSchedule(
        window=CaptureEventByNameWindow(capture_contract="security.advisory",
        duration_seconds=60))`` from the same module; fixed windows remain supported.
        Both named forms accept ``logical_sources=("osv.dev.query",)`` to select
        the Capture's recorded external source; omitted or empty means any source.
        Exact event selectors are stored data and are refused as authoring input.
        With ``retire=True``, core preserves the existing Trigger's schedule and
        target without resolving a contract; the supplied schedule is ignored.
        A Line can have several Triggers; retiring a Line needs its live
        Triggers retired or retargeted in the same set.

        Next: ``.submit()`` to propose the changeset for review and acceptance.
        """

        payload = TriggerAuthoringPayload(
            name=name, schedule=schedule, line_name=line, action=action, retire=retire
        )
        self._members.append(
            _ChangeSetMember(
                payload=payload,
                expectations=(),
                source_map=DiagnosticSourceMap(()),
                decisions={"kind": "trigger", "name": name},
            )
        )
        return self

    def subject_kind(
        self,
        *,
        name: str,
        keys: Sequence[str] = (),
        uniqueness: Literal["unique", "hint"] | None = None,
        minted: bool = False,
        description: str | None = None,
        retire: bool = False,
        normalizers: Mapping[str, KeyNormalizer] | None = None,
    ) -> ChangeSetDraft:
        """Declare how Subjects of one kind are named: by key ClaimTypes, or minted.

        Every new Subject is of a kind with an accepted SubjectKind. Give ``keys``
        (key ClaimTypes by predicate, in key order: each a ClaimType about this
        kind only, literal and one-valued, accepted or defined in this set) with
        optional ``uniqueness`` -- the default ``unique`` refuses a second Subject
        with the same key, ``hint`` only surfaces it in the duplicates audit -- or
        ``minted=True`` to have core mint opaque ids; with neither, the keys are the
        fields this set staged with ``.field(..., key=True)`` for the kind.
        Core then names every new Subject of the kind:
        its id is the readable rendering of its key, or a minted id. ``normalizers``
        maps a key (predicate or last name) to its identity normalizer, pinned by
        version (e.g. ``Pep503Normalizer(version=1)``); unnamed keys take ``none@1``.

        Next: ``.submit()``; afterwards ``cx.set("<kind>/<key value>", ...)`` creates
        a Subject of a single-key unique kind by its key.
        """

        if not keys and not minted and not retire:
            # The fields this set staged with `.field(..., key=True)` for this kind.
            keys = tuple(self._keys.get(name, ()))
        payload = SubjectKindAuthoringPayload(
            name=name,
            description=description,
            keys=tuple(keys),
            normalizers=dict(normalizers or {}),
            uniqueness=uniqueness,
            minted=minted,
            retire=retire,
        )
        self._members.append(
            _ChangeSetMember(
                payload=payload,
                expectations=(),
                source_map=DiagnosticSourceMap(()),
                decisions={"kind": "subject_kind", "name": name},
            )
        )
        return self

    def query_definition(
        self,
        definition: QueryDefinitionInput,
        *,
        vocabulary: Sequence[ClaimTypeRef] = (),
    ) -> ChangeSetDraft:
        """Add a named query after its vocabulary definitions in this changeset.

        Next: ``.submit()``; once accepted, ``cx.query(name=..., params={...})``.
        """
        draft = self._playbill.query_definition(definition=definition, vocabulary=vocabulary)
        assert isinstance(draft.payload, QueryDefinitionAuthoringPayload)
        self._members.append(
            _ChangeSetMember(
                payload=draft.payload,
                expectations=draft.reference_expectations,
                source_map=draft.source_map,
                decisions=definition.model_dump(mode="json"),
            )
        )
        return self

    def field(
        self,
        kind: str,
        name: str,
        value_type: FieldType | str,
        *,
        description: str | None = None,
        many: bool | None = None,
        members: Mapping[str | int | bool, str] | None = None,
        key: bool = False,
        default_role: ClaimRole | str | None = None,
        evidence: Sequence[str] | None = None,
        canonical_form: Sequence[str] | None = None,
        sources: Sequence[str] = (),
    ) -> PendingClaimTypeRef:
        """Define (or edit) one field of a kind, with the short form's defaults.

        The field is the ClaimType ``<kind>.<name>``. Everything not given takes
        the default ``cruxible claim-type propose`` gives a field, lowered by the
        same function: roles ``[default_role]`` (else ``[normative]``), one rule
        admitting own words and workspace file and section citations (unless the
        field requires captured evidence), one rule admitting the shaped
        CaptureContracts named in ``evidence`` for the field's roles, supported
        and current resolution, and ``[nfc, trim]`` for a string or enum value.
        ``members`` maps each enum member to what it means; ``many`` makes the
        field hold several values (left out: one, or an edit's accepted
        cardinality). ``key=True`` marks a key: a
        ``.subject_kind(name=kind)`` in this set that names no keys takes the
        key fields staged for its kind, in call order.

        A field the instance already holds is edited: ``value_type`` is
        restated, what is left out (``many``, ``description``, ``members``,
        ``default_role``, ``canonical_form``) keeps its accepted value, and its
        live Claims are carried to the new version, as ``claim-type propose``
        does; ``evidence`` replaces a field's rules when given. ``sources`` is
        retired and refuses. Retire one with ``.retire_claim_type``.

        Next: more fields, ``.subject_kind(name=kind, description=...)``, then
        ``.prepare()`` for the lint, and ``.submit()``.
        """

        from cruxible_client.contracts.claim_type_inputs import (
            ClaimTypeInputRecord,
            default_resolution_policy,
            lower_claim_type_input,
        )

        if key and many:
            raise ValueError(f"{kind}.{name}: a key field holds one value; drop many=True")
        predicate = f"{kind}.{name}"
        predecessor = self._playbill._accepted_field(predicate)
        stated: dict[str, object] = {"predicate": predicate, "value": coerce_field_type(value_type)}
        # Left out (None), an edit keeps the accepted cardinality; a new field is one-valued.
        if many is not None or predecessor is None:
            cardinality: Literal["one", "many"] = "many" if many else "one"
            stated["cardinality"] = cardinality
            if predecessor is not None and predecessor.cardinality != cardinality:
                # A stated change of cardinality takes the resolution policy the
                # short form gives a new field of that cardinality; the law then
                # decides whether the field's Claims allow it.
                stated["resolution_policy"] = default_resolution_policy(cardinality)
        if description is not None:
            stated["description"] = description
        if members is not None:
            stated["member_descriptions"] = [
                {"member": member, "description": meaning} for member, meaning in members.items()
            ]
        if default_role is not None:
            stated["default_role"] = _enum(
                default_role, ClaimRole, label="field default role"
            ).value
        if sources:
            from cruxible_client.contracts.claim_type_inputs import ClaimTypeSourcesRetired

            raise ClaimTypeSourcesRetired(f"{kind}.{name}: sources=")
        if evidence is not None:
            stated["evidence"] = tuple(evidence)
        if canonical_form is not None:
            stated["canonical_form"] = tuple(canonical_form)
        record = ClaimTypeInputRecord.model_validate(stated)
        tree = (
            {}
            if predecessor is None
            else {claim_type_path(predicate): render_claim_type(predecessor)}
        )
        definition = lower_claim_type_input(record, tree=tree)
        payload: AuthoringChangeSetMember = (
            ClaimTypeAuthoringPayload(claim_type=definition)
            if predecessor is None
            else ClaimTypeSuccessionMember(successor=definition, carry_all=True)
        )
        self._members.append(
            _ChangeSetMember(
                payload=payload,
                expectations=(),
                source_map=DiagnosticSourceMap(()),
                decisions={"kind": "field", "input": record.model_dump(mode="json")},
            )
        )
        if key:
            self._keys.setdefault(kind, []).append(predicate)
        return PendingClaimTypeRef(
            address=predicate,
            coordinate=self._playbill.coordinate,
            value_type=definition.value,
        )

    def claim_type(self, definition: ClaimTypeDraft | ClaimType) -> PendingClaimTypeRef:
        """Define one whole ClaimType inside this changeset, and return a ref.

        Succeeding an accepted ClaimType is ``succeed_claim_type``, which settles
        the dependents a succession demands in the same set.

        The ref it returns is usable as `predicate=` in the same set, and
        carries the object kind the definition declares so a Claim under it
        lowers without reading a ClaimType that is not accepted yet.

        Next: ``.claim(predicate=ref, ...)`` under it, then ``.submit()``.
        """

        value = definition.definition if isinstance(definition, ClaimTypeDraft) else definition
        self._members.append(
            _ChangeSetMember(
                payload=ClaimTypeAuthoringPayload(claim_type=value),
                expectations=(),
                source_map=DiagnosticSourceMap(()),
                decisions={"kind": "claim_type", "predicate": value.predicate},
            )
        )
        return PendingClaimTypeRef(
            address=value.predicate,
            coordinate=self._playbill.coordinate,
            value_type=value.value,
        )

    def retire(
        self,
        claim: str | ClaimRef,
        *,
        reason: ClaimRetirementReason,
        effective_until: datetime | None = None,
        dependents: Sequence[ClaimRetireDependent] = (),
    ) -> ChangeSetDraft:
        """Retire one accepted Claim, and its live closure, inside this changeset.

        Takes a Claim ID in either spelling the SDK's rows and refs use
        (`CLM-...` or `Claim:CLM-...`). The member carries the one canonical bare
        spelling as `retires`, which is what keeps two spellings of one
        retirement on one member identity and one digest. `Cruxible.retire` is
        the typed write verb for the common case: it computes the closure.

        Next: more members, then ``.submit()``.
        """

        address = self._playbill._resolve_full_claim_id(claim)
        self._members.append(
            _ChangeSetMember(
                payload=ClaimRetirementMember(
                    retires=address,
                    reason=reason,
                    effective_until=effective_until,
                    dependents=tuple(dependents),
                ),
                expectations=(),
                source_map=DiagnosticSourceMap(()),
                decisions={"kind": "retire", "claim": address, "reason": reason},
            )
        )
        return self

    def succeed_claim_type(
        self,
        successor: ClaimTypeDraft | ClaimType,
        *,
        dependents: Sequence[ClaimTypeSuccessionDependent] = (),
        carry_all: bool = False,
    ) -> ChangeSetDraft:
        """Succeed one accepted ClaimType, and settle its closure, in this set.

        Vocabulary evolution is one epistemic move -- "I need this distinction,
        and here is everything it changes" -- so it lands in the same signed
        generation as the Claims that speak the new vocabulary. Write the
        dependents with `carry`, `rescind`, `retire` and `re_author`; the
        closure must be exact, and preflight names every member of it that is
        still missing. Pass ``carry_all=True`` for compatible additive updates
        so the daemon carries every dependent not listed in ``dependents``.

        Next: ``.prepare()``; its diagnostics name any dependent still missing.
        """

        value = successor.definition if isinstance(successor, ClaimTypeDraft) else successor
        self._members.append(
            _ChangeSetMember(
                payload=ClaimTypeSuccessionMember(
                    successor=value,
                    dependents=tuple(
                        sorted(
                            dependents,
                            key=lambda item: item.identity.qualified.encode("utf-8"),
                        )
                    ),
                    carry_all=carry_all,
                ),
                expectations=(),
                source_map=DiagnosticSourceMap(()),
                decisions={
                    "kind": "claim_type_succession",
                    "predicate": value.predicate,
                    "dependents": [
                        {"claim": item.identity.qualified, "disposition": item.disposition}
                        for item in sorted(
                            dependents,
                            key=lambda item: item.identity.qualified.encode("utf-8"),
                        )
                    ],
                },
            )
        )
        return self

    def retire_claim_type(
        self,
        predicate: str | ClaimTypeRef,
        *,
        reason: ClaimRetirementReason = "superseded",
    ) -> ChangeSetDraft:
        """Retire one accepted ClaimType (a field) in this changeset.

        The successor is the accepted definition, marked retired. Its live
        Claims retire with it, with ``reason``; what can only be carried
        (retired Claims, Documents) is carried -- the closure ``claim-type
        migrate`` disposes, filled by the daemon. Several per set; the set lands
        when policy allows, like any other member.

        Next: more members, then ``.prepare()`` (``intent.diagnostics`` if
        refused) and ``.submit()``.
        """

        name = _address(predicate, RefKind.CLAIM_TYPE)
        current = self._playbill._accepted_field(name)
        if current is None:
            raise ValueError(
                f"{name!r} is not an accepted ClaimType here, so there is nothing to retire; "
                "cx.orient(section='claim_types') lists them"
            )
        self._members.append(
            _ChangeSetMember(
                payload=ClaimTypeSuccessionMember(
                    successor=retired_successor(current), retire_dependents=reason
                ),
                expectations=(),
                source_map=DiagnosticSourceMap(()),
                decisions={"kind": "retire_claim_type", "predicate": name, "reason": reason},
            )
        )
        return self

    def merge(
        self,
        *others: ChangeSetDraft,
        rationale: str | None = None,
    ) -> ChangeSetDraft:
        """Return a new ChangeSetDraft combining this draft's members with ``others``.

        Pure and non-mutating: neither ``self`` nor any draft in ``others`` is
        modified. All drafts must target the same instance and base coordinate.
        Identical duplicate members (same semantic identity and identical payload)
        are deduplicated; conflicting payloads for the same semantic identity raise
        ``ValueError``.

        When ``rationale`` is omitted, keeps distinct non-empty rationales across
        ``(self, *others)`` joined by ``"; "`` (or ``None`` if none are set).

        Next: add more members, ``.prepare()``, or ``.submit()``.
        """

        base_instance = getattr(self._playbill, "_instance_id", None)
        base_coord = getattr(self._playbill, "_coordinate", None)
        for other in others:
            if not isinstance(other, ChangeSetDraft):
                raise TypeError(
                    f"merge() expects ChangeSetDraft instances, got {type(other).__name__}"
                )
            other_instance = getattr(other._playbill, "_instance_id", None)
            if base_instance != other_instance:
                raise ValueError(
                    "cannot merge ChangeSetDrafts from different instances "
                    f"({base_instance!r} vs {other_instance!r})"
                )
            other_coord = getattr(other._playbill, "_coordinate", None)
            if base_coord != other_coord:
                base_oid = None if base_coord is None else base_coord.git_oid
                other_oid = None if other_coord is None else other_coord.git_oid
                raise ValueError(
                    "cannot merge ChangeSetDrafts from different base coordinates "
                    f"({base_oid!r} vs {other_oid!r}); open both from the same coordinate"
                )

        merged_members: list[_ChangeSetMember] = []
        seen_by_identity: dict[str, _ChangeSetMember] = {}
        merged_keys: dict[str, list[str]] = {}
        rationales: list[str] = []

        for draft in (self, *others):
            if draft.rationale and draft.rationale not in rationales:
                rationales.append(draft.rationale)
            for member in draft._members:
                identity = authoring_member_identity(member.payload)
                existing = seen_by_identity.get(identity)
                if existing is not None:
                    if existing.payload == member.payload:
                        exp_by_key = {
                            (exp.payload_path, exp.artifact_kind, exp.address): exp
                            for exp in existing.expectations
                        }
                        for exp in member.expectations:
                            exp_key = (exp.payload_path, exp.artifact_kind, exp.address)
                            prev = exp_by_key.get(exp_key)
                            if prev is None:
                                exp_by_key[exp_key] = exp
                            elif prev.minted_coordinate != exp.minted_coordinate:
                                raise ValueError(
                                    f"cannot merge conflicting reference expectations for "
                                    f"{identity!r} at {exp.payload_path!r} ({exp.address!r})"
                                )
                        merged_expectations = tuple(exp_by_key[k] for k in sorted(exp_by_key))
                        merged_decisions = dict(existing.decisions)
                        for d_key, d_val in member.decisions.items():
                            if d_key in merged_decisions and merged_decisions[d_key] != d_val:
                                raise ValueError(
                                    f"cannot merge conflicting decisions for {identity!r} "
                                    f"key {d_key!r}"
                                )
                            merged_decisions[d_key] = d_val
                        updated = _ChangeSetMember(
                            payload=existing.payload,
                            expectations=merged_expectations,
                            source_map=existing.source_map or member.source_map,
                            decisions=merged_decisions,
                            procedure_spec=existing.procedure_spec or member.procedure_spec,
                        )
                        seen_by_identity[identity] = updated
                        merged_members[merged_members.index(existing)] = updated
                        continue
                    raise ValueError(
                        f"cannot merge conflicting members for {identity!r} in ChangeSetDraft"
                    )
                copied = _ChangeSetMember(
                    payload=member.payload,
                    expectations=member.expectations,
                    source_map=member.source_map,
                    decisions=dict(member.decisions),
                    procedure_spec=member.procedure_spec,
                )
                seen_by_identity[identity] = copied
                merged_members.append(copied)
            for kind, preds in draft._keys.items():
                dest = merged_keys.setdefault(kind, [])
                for pred in preds:
                    if pred not in dest:
                        dest.append(pred)

        merged_rationale: str | None
        if rationale is not None:
            merged_rationale = rationale
        elif rationales:
            merged_rationale = "; ".join(rationales)
        else:
            merged_rationale = None

        return ChangeSetDraft(
            _playbill=self._playbill,
            rationale=merged_rationale,
            _members=merged_members,
            _keys=merged_keys,
        )

    def _member(self, payload: AuthoringChangeSetMember, decisions: dict[str, object]) -> None:
        """Stage one member already lowered elsewhere (the vocabulary file's apply)."""

        self._members.append(
            _ChangeSetMember(
                payload=payload,
                expectations=(),
                source_map=DiagnosticSourceMap(()),
                decisions=decisions,
            )
        )

    def _collect_local_procedure_diagnostics(
        self,
        coord: AcceptedCoordinate | None,
    ) -> tuple[Any, ...]:
        """Run single-pass local shape and graph validation across staged Procedures."""

        from pydantic import TypeAdapter

        from cruxible_client.authoring.procedures import (
            CompositionDiagnostic,
            preview_procedure_spec,
        )
        from cruxible_client.contracts.authoring.models import (
            CapabilityAuthoringPayload,
            CaptureContractAuthoringPayload,
            ClaimTypeAuthoringPayload,
            ContractAuthoringPayload,
            SubjectKindAuthoringPayload,
        )
        from cruxible_client.contracts.capabilities import Capability
        from cruxible_client.contracts.capture_contract_inputs import (
            CaptureContractInputRecord,
            lower_capture_contract_input,
        )
        from cruxible_client.contracts.captures import CaptureContractAny
        from cruxible_client.contracts.claim_types import ClaimType
        from cruxible_client.contracts.procedures.authored import (
            CallStep,
            ClaimsStep,
            ProcedureSpec,
        )
        from cruxible_client.contracts.shapes import Contract
        from cruxible_client.contracts.subject_kinds import (
            SubjectKind,
            SubjectKindKeys,
            SubjectKindMinted,
        )

        if coord is not None:
            reader = self._playbill.at(coord)
        else:
            try:
                head_resp = self._playbill._client.head(self._playbill._instance_id)
                reader = (
                    self._playbill.at(_coordinate(head_resp.coordinate))
                    if head_resp.coordinate is not None
                    else self._playbill
                )
            except Exception:
                reader = self._playbill

        staged_contracts: dict[str, Contract] = {}
        staged_caps: dict[str, Capability] = {}
        staged_cc: dict[str, Any] = {}
        staged_kinds: dict[str, Any] = {}
        staged_cts: dict[str, Any] = {}
        staged_specs: list[ProcedureSpec] = []

        for member in self._members:
            p = member.payload
            if isinstance(p, ContractAuthoringPayload):
                try:
                    c_obj = Contract(
                        name=p.name,
                        version=p.version,
                        description=p.description,
                        fields=p.fields,
                    )
                    staged_contracts[f"{c_obj.name}@{c_obj.version}"] = c_obj
                except Exception:
                    pass
            elif isinstance(p, CapabilityAuthoringPayload):
                try:
                    cap_obj = Capability.model_validate(
                        {
                            "name": p.name,
                            "version": p.version,
                            "description": p.description,
                            "effect": p.effect,
                            "in": p.in_,
                            "out": p.out,
                        }
                    )
                    staged_caps[cap_obj.ref.spelling] = cap_obj
                except Exception:
                    pass
            elif isinstance(p, CaptureContractAuthoringPayload):
                cc_in = p.capture_contract
                try:
                    if isinstance(cc_in, CaptureContractInputRecord):
                        cc_obj = lower_capture_contract_input(cc_in, predecessor=None)
                    else:
                        cc_obj = cc_in
                    staged_cc[cc_obj.identity.name] = cc_obj
                except Exception:
                    pass
            elif isinstance(p, SubjectKindAuthoringPayload):
                try:
                    staged_kinds[p.name] = SubjectKind(
                        identity=ArtifactIdentity(kind="SubjectKind", name=p.name),
                        identity_rule=(
                            SubjectKindKeys(
                                parts=p.key_rules(),
                                uniqueness=p.uniqueness or "unique",
                            )
                            if p.keys
                            else SubjectKindMinted()
                        ),
                        description=p.description,
                    )
                except Exception:
                    pass
            elif isinstance(p, ClaimTypeAuthoringPayload):
                staged_cts[p.claim_type.predicate] = p.claim_type
            elif isinstance(p, ClaimTypeSuccessionMember):
                staged_cts[p.successor.predicate] = p.successor
            elif isinstance(p, ProcedureAuthoringPayload) and member.procedure_spec is not None:
                try:
                    staged_specs.append(ProcedureSpec.model_validate(member.procedure_spec))
                except Exception:
                    pass

        if not staged_specs:
            return ()

        # Fetch only the accepted shapes referenced by staged Procedures at the same
        # accepted coordinate as daemon preflight (O(staged members)).
        cc_adapter: TypeAdapter[Any] = TypeAdapter(CaptureContractAny)

        def _fetch_proof(ref: str) -> Any:
            try:
                result = reader._get(ref, "proof", None, None)
            except Exception:
                return None
            return result.proof

        local_diags: list[CompositionDiagnostic] = []
        contracts_pool = dict(staged_contracts)
        caps_pool = dict(staged_caps)
        cc_pool = dict(staged_cc)
        kinds_pool = dict(staged_kinds)
        cts_pool = dict(staged_cts)

        for spec in staged_specs:
            for slot in spec.slots.values():
                sp = slot.capability.spelling
                if sp not in caps_pool:
                    proof = _fetch_proof(f"Capability:{sp}")
                    env = proof.get("envelope") if isinstance(proof, Mapping) else None
                    if isinstance(env, Mapping):
                        try:
                            caps_pool[sp] = Capability.model_validate(env)
                        except Exception:
                            pass
                cap = caps_pool.get(sp)
                if cap is not None:
                    for cref in (cap.in_, cap.out):
                        if cref.spelling not in contracts_pool:
                            proof = _fetch_proof(f"Contract:{cref.spelling}")
                            env = proof.get("envelope") if isinstance(proof, Mapping) else None
                            if isinstance(env, Mapping):
                                try:
                                    contracts_pool[cref.spelling] = Contract.model_validate(env)
                                except Exception:
                                    pass
            for step in spec.steps:
                if isinstance(step, CallStep):
                    for cc_name in step.captures.values():
                        clean = cc_name.removeprefix("CaptureContract:")
                        if clean not in cc_pool:
                            proof = _fetch_proof(f"CaptureContract:{clean}")
                            env = proof.get("envelope") if isinstance(proof, Mapping) else None
                            if isinstance(env, Mapping):
                                try:
                                    cc_pool[clean] = cc_adapter.validate_python(env)
                                except Exception:
                                    pass
                elif isinstance(step, ClaimsStep):
                    step_groups = (
                        tuple((g.subject, g.claims) for g in step.groups)
                        if step.groups is not None
                        else (
                            ((step.subject, step.claims),)
                            if step.subject is not None and step.claims is not None
                            else ()
                        )
                    )
                    for grp_subject, grp_claims in step_groups:
                        sk_name = grp_subject.kind
                        if sk_name not in kinds_pool:
                            proof = _fetch_proof(f"SubjectKind:{sk_name}")
                            env = proof.get("envelope") if isinstance(proof, Mapping) else None
                            if isinstance(env, Mapping):
                                try:
                                    kinds_pool[sk_name] = SubjectKind.model_validate(env)
                                except Exception:
                                    pass
                        for mapping in grp_claims:
                            pred = mapping.type.removeprefix("ClaimType:")
                            if pred not in cts_pool:
                                proof = _fetch_proof(f"ClaimType:{pred}")
                                env = proof.get("envelope") if isinstance(proof, Mapping) else None
                                if isinstance(env, Mapping):
                                    try:
                                        cts_pool[pred] = ClaimType.model_validate(env)
                                    except Exception:
                                        pass
            proc_preview = preview_procedure_spec(
                spec,
                capabilities=caps_pool,
                contracts=contracts_pool,
                capture_contracts=cc_pool,
                subject_kinds=kinds_pool,
                claim_types=cts_pool,
            )
            local_diags.extend(proc_preview.errors)
        return tuple(local_diags)

    @staticmethod
    def _merge_local_diagnostics_into_intent(
        intent: Intent,
        local_diags: Sequence[Any],
    ) -> None:
        """Attach uncovered local procedure diagnostics onto a prepared Intent."""

        if not local_diags:
            return
        existing_codes = set()
        for diag in intent.diagnostics:
            existing_codes.add(diag.code)
            existing_codes.add(diag.code.rsplit(".", 1)[-1])
        extras: list[Diagnostic] = []
        for item in local_diags:
            code = str(item.code)
            suffix = code.rsplit(".", 1)[-1]
            if code in existing_codes or suffix in existing_codes:
                continue
            existing_codes.add(code)
            existing_codes.add(suffix)
            extras.append(
                Diagnostic(
                    code=code if "." in code else f"cruxible.procedure.{code}",
                    stage="preflight",
                    offending_element=item.step or "procedure",
                    message=str(item.message),
                    repair=(),
                    owner="writer",
                    disposition="edit_and_retry",
                    call_site=None,
                )
            )
        if extras:
            intent._extra_diagnostics = (*intent._extra_diagnostics, *extras)

    def prepare(self) -> Intent:
        """Compile and preflight the whole changeset as one intent.

        Runs daemon preflight together with local staged+accepted Procedure shape
        and graph validation so multiple faults surface in one pass.

        Next: ``intent.diagnostics`` if refused, else ``intent.submit()``.
        """

        intent = self._compiled().prepare()
        coord = (
            None if intent._preflight is None else intent._preflight.certificate.accepted_coordinate
        )
        local_diags = self._collect_local_procedure_diagnostics(coord)
        self._merge_local_diagnostics_into_intent(intent, local_diags)
        return intent

    def preview(self) -> DraftPreview:
        """Run unified single-pass local shape checks plus daemon preflight without submitting.

        Threads staged shapes from this changeset merged over referenced accepted shapes
        into ``preview_procedure_spec(...)`` for every staged ``ProcedureSpec`` so graph,
        layout, protected-path, implicit-key duplicate, bounded-string/enum, derive-grade,
        and ClaimType evidence admission diagnostics return together alongside daemon
        preflight diagnostics.

        Next: ``draft.submit()`` when ``preview.ready`` is True, or inspect ``preview.diagnostics``.
        """

        intent = self._compiled().prepare()
        coord = (
            None if intent._preflight is None else intent._preflight.certificate.accepted_coordinate
        )
        local_diags = self._collect_local_procedure_diagnostics(coord)
        self._merge_local_diagnostics_into_intent(intent, local_diags)

        return DraftPreview(
            ready=(not intent.refused and not local_diags),
            intent=intent,
            diagnostics=intent.diagnostics,
            local_diagnostics=local_diags,
            coordinate=coord,
        )

    def submit(
        self,
        *,
        accept: WriteAccept = "if_allowed",
        raise_on_refusal: bool = True,
    ) -> Intent:
        """Compile and submit the whole changeset as one intent in one request.

        Fails closed by default (raises ``AuthoringRefusalError`` when preflight
        refuses); pass ``raise_on_refusal=False`` to return the refused ``Intent``
        instead. Lands when policy and caller allow; ``accept="never"`` keeps the
        proposal. Next: ``intent.outcome`` for its coordinate or stop reason.
        """

        intent = self._compiled().submit(accept=accept)
        if raise_on_refusal and intent.refused:
            raise AuthoringRefusalError(intent)
        return intent

    def _compiled(self) -> _IntentDraft:
        """Fold every member into exactly one intent draft."""

        if not self._members:
            raise ValueError("a changeset needs at least one member")
        payload = ChangeSetAuthoringPayload(
            members=tuple(
                sorted(
                    (member.payload for member in self._members),
                    key=lambda item: authoring_member_identity(item).encode("utf-8"),
                )
            ),
            # The prose travels now, instead of only being hashed into the
            # program digest: the daemon writes it as the candidate commit's
            # subject, which is the one place a reviewer reading Git looks for
            # why a change set exists.
            rationale=self.rationale,
        )
        index_by_identity = {
            authoring_member_identity(member): index for index, member in enumerate(payload.members)
        }
        expectations: list[AuthoringReferenceExpectation | None] = []
        entries: list[SourceMapEntry] = []
        decisions: list[dict[str, object]] = []
        for member in sorted(
            self._members,
            key=lambda item: index_by_identity[authoring_member_identity(item.payload)],
        ):
            prefix = f"members[{index_by_identity[authoring_member_identity(member.payload)]}]."
            expectations.extend(
                expectation.model_copy(update={"payload_path": prefix + expectation.payload_path})
                for expectation in member.expectations
            )
            entries.extend(
                SourceMapEntry(
                    builder_path=entry.builder_path,
                    emitted_paths=tuple(prefix + path for path in entry.emitted_paths),
                    call_site=entry.call_site,
                )
                for entry in member.source_map.entries
            )
            decisions.append(dict(member.decisions))
        return _IntentDraft(
            self._playbill,
            payload,
            _sorted_expectations(expectations),
            _program_stamp("changes", {"members": decisions, "rationale": self.rationale}),
            DiagnosticSourceMap(tuple(entries)),
        )


def _short_form_rules(
    roles: Sequence[str], evidence: Sequence[str] = ()
) -> tuple[ClaimEvidenceAdmissionRule, ...]:
    """The evidence rules the short form gives a field: own words and workspace
    citations, plus the shaped contracts in ``evidence``."""

    from cruxible_client.contracts.claim_type_inputs import (
        default_evidence_policy,
        identity_evidence_policy,
    )

    policy = identity_evidence_policy(
        default_evidence_policy(tuple(roles), "self", tuple(evidence)), identities={}
    )
    return ClaimEvidenceAdmissionPolicy.model_validate(policy).rules


class _Unset(Enum):
    TOKEN = "unset"


_UNSET = _Unset.TOKEN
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


def _write_subject(subject: str | SubjectRef) -> str:
    return subject.address if isinstance(subject, SubjectRef) else subject


def _write_field(field_name: str | ClaimTypeRef) -> str:
    return field_name.address if isinstance(field_name, ClaimTypeRef) else field_name


def _write_collection_item(value: object) -> ClaimValue:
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


def _write_value(
    value: ClaimValue | date | SubjectRef | LiteralValue | NoneValue | tuple[Any, ...],
) -> WriteValue:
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
    | LiteralValue
    | Sequence[ClaimValue | date | SubjectRef | LiteralValue]
)


def _expected_value(value: ClaimValue | date | SubjectRef | LiteralValue) -> ClaimValue:
    written = _write_value(value)
    assert not isinstance(written, NoneValue)
    return written


def _write_expect(expect: WriteExpect | None) -> ExpectedValue | None:
    """``expect`` on the wire: one value, or every live value as a tuple."""

    if expect is None:
        return None
    if isinstance(expect, bool | int | float | str | date | SubjectRef | LiteralValue):
        written = _expected_value(expect)
        if isinstance(written, list):
            return (written,)
        return written
    return tuple(_expected_value(item) for item in expect)


def _based_on(claims: Sequence[str | ClaimRef] | None) -> tuple[str, ...] | None:
    """Claims for ``based_on`` (``CLM-...``, or ``kind/id#field`` for that field's one
    live Claim, resolved by the write); ``None`` keeps a revision's pins as they are."""

    if claims is None:
        return None
    if isinstance(claims, str | ClaimRef):
        claims = (claims,)
    return tuple(
        item.address if isinstance(item, ClaimRef) else item.removeprefix("Claim:")
        for item in claims
    )


def _write_target(target: str | ClaimRef | SubjectRef | SlotRef) -> str | SlotRef:
    if isinstance(target, ClaimRef):
        return target.address
    if isinstance(target, SubjectRef):
        return _write_subject(target)
    return target


def _repin_target(target: str | ClaimRef | SubjectRef | SlotRef) -> str:
    if isinstance(target, ClaimRef):
        return target.address
    if isinstance(target, SubjectRef):
        return _write_subject(target)
    if isinstance(target, SlotRef):
        if not target.subject:
            raise ValueError("SlotRef target for repin requires subject")
        return f"{target.subject}#{target.field}"
    return target


_WriteSubject: TypeAlias = "str | SubjectRef | CreatedSubject | SubjectCreationDraft"
_WriteField = str | ClaimTypeRef
_WriteValue: TypeAlias = (
    "ClaimValue | date | SubjectRef | LiteralValue | NoneValue | CreatedSubject"
    " | SubjectCreationDraft"
)
_WriteEvidence: TypeAlias = "Evidence | AuthoredSection | Sequence[Evidence | AuthoredSection]"


def _resolve_sdk_evidence(
    evidence: _WriteEvidence | None,
) -> tuple[tuple[DocOp, ...], Evidence | tuple[Evidence, ...] | None]:
    """Split SDK evidence (single or sequence, possibly with AuthoredSection) into docs + wire."""

    if evidence is None:
        return (), None
    if isinstance(evidence, AuthoredSection):
        return (evidence.operation,), evidence.citation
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
            else:
                resolved.append(item)
        if len(resolved) == 1:
            return tuple(docs), resolved[0]
        return tuple(docs), tuple(resolved)
    return (), evidence


#: One key part of a create: a literal, or a pair's end (an accepted Subject, a
#: Subject this write creates, or a ``cx.new_subject`` draft of one).
_CreateKeyPartInput: TypeAlias = (
    "str | int | bool | SubjectRef | SubjectKeyReference | CreatedSubject | SubjectCreationDraft"
)
#: A create's key: one value (a kind with one key), each key part by field name
#: or predicate, or none (a minted kind).
_CreateKeyInput: TypeAlias = "Mapping[str, _CreateKeyPartInput] | str | int | bool | None"


def _batch_operands(verb: str, operands: tuple[Any, ...], subject: Any) -> tuple[Any, Any, Any]:
    """``(subject, field, value)`` positionally, or ``(field, value)`` with a default subject."""

    if len(operands) == 3:
        if subject is not None:
            raise TypeError(f"{verb}() names its subject once: positionally or as subject=")
        subject, field_name, value = operands
    elif len(operands) == 2:
        field_name, value = operands
    else:
        raise TypeError(
            f"{verb}() takes (subject, field, value), or (field, value) under a default subject"
        )
    return subject, field_name, value


def _batch_subject_text(subject: str | CreatedSubject | None) -> str | None:
    if isinstance(subject, CreatedSubject):
        return f"{{created: {subject.created}}}"
    return subject


class WriteBatch:
    """Changes that are written together, as one change set: ``cx.changes(because=...)``.

    ``create`` makes a Subject by its key, ``set`` replaces a single-value field,
    ``add`` puts one more value in a many-valued field, and ``retire`` ends one
    live Claim; ``write()`` sends them all and returns the outcome, raising
    ``WriteRefusalError`` on a refusal. A ``create`` handle, or a
    ``cx.new_subject(...)`` draft, names the new Subject anywhere a change takes
    one.

    ``cx.changes(because=..., subject="kind/id")`` names the Subject once:
    ``.set(field, value)`` and ``.add(field, value)`` are about it, and
    ``.retire(SlotRef(field=...))`` ends one of its fields. A change that names
    its own subject overrides the default.
    """

    def __init__(self, cx: Cruxible, *, because: str, subject: _WriteSubject | None = None) -> None:
        self._playbill = cx
        self.because = because
        self.changes: list[Change] = []
        self.docs: list[DocOp] = []
        self._labels: set[str] = set()
        self._drafts: dict[int, tuple[SubjectCreationDraft, CreatedSubject]] = {}
        #: A default Subject this write creates: filled into each change naming none.
        self._default: CreatedSubject | None = None
        self.subject: str | None = None
        if isinstance(subject, CreatedSubject | SubjectCreationDraft):
            self._default = self._created(subject)
        elif subject is not None:
            self.subject = _write_subject(subject)

    def create(
        self,
        kind: str,
        *,
        key: _CreateKeyInput = None,
        create_new: bool = False,
        expect_new: bool = False,
        role: WriteRole | None = None,
        evidence: _WriteEvidence | None = None,
        label: str | None = None,
    ) -> CreatedSubject:
        """Create a Subject of ``kind`` by its key in this write; core assigns the id.

        ``key`` is the value of a kind's one key, or maps each key field (by name
        under the kind, or full predicate) to its value; leave it out for a minted
        kind. A pair's end is ``kind/id``, a ``SubjectRef``, another ``create``
        handle or a ``cx.new_subject(...)`` draft. A key a live Subject already
        holds lands on it and creates nothing (``expect_new=True`` refuses
        instead); ``create_new=True`` makes another holder of a ``hint`` kind's
        key. The key Claims cite ``evidence`` (default: the write's ``because``).

        Returns the handle the same write names it by: pass it as ``subject=`` or
        as a Subject value. Next: ``.set(handle, field, value)``, then ``.write()``.
        """

        if label is None:
            base = kind.rpartition(".")[2][:56]
            number = 1
            while f"{base}-{number}" in self._labels:
                number += 1
            label = f"{base}-{number}"
        elif label in self._labels:
            raise ValueError(f"create label {label!r} is already used in this write")
        self._labels.add(label)
        extra_docs, wire_evidence = _resolve_sdk_evidence(evidence)
        self._extend_docs(extra_docs)
        self.changes.append(
            CreateChange(
                label=label,
                subject_kind=kind,
                key=self._create_key(kind, key),
                create_new=create_new,
                expect_new=expect_new,
                role=role,
                evidence=wire_evidence,
            )
        )
        return CreatedSubject(created=label)

    def _create_key(
        self, kind: str, key: _CreateKeyInput
    ) -> str | int | bool | tuple[CreateKeyPart, ...] | None:
        if not isinstance(key, Mapping):
            return key
        return tuple(
            CreateKeyPart(
                predicate=name if "." in name else f"{kind}.{name}",
                value=self._key_part(value),
            )
            for name, value in key.items()
        )

    def _key_part(self, value: _CreateKeyPartInput) -> str | int | bool | CreatedSubject:
        if isinstance(value, CreatedSubject | SubjectCreationDraft):
            return self._created(value)
        if isinstance(value, SubjectRef):
            return value.address
        if isinstance(value, SubjectKeyReference):
            raise ValueError(
                "a write names a pair's end as kind/id, a batch.create(...) handle or a "
                "cx.new_subject(...) draft; read the Subject's kind/id with cx.get(...) first"
            )
        return value

    def _created(self, value: CreatedSubject | SubjectCreationDraft) -> CreatedSubject:
        """The handle of a Subject this write creates; a draft becomes its create change."""

        if isinstance(value, CreatedSubject):
            return value
        known = self._drafts.get(id(value))
        if known is not None:
            return known[1]
        creation = value.creation
        key: _CreateKeyInput = value.key_input
        if key is None and creation.key_value is not None:
            key = creation.key_value
        elif key is None and creation.key:
            raise ValueError(
                "this draft does not carry the key it was made with; create the Subject "
                "with batch.create(kind, key=...)"
            )
        handle = self.create(
            creation.subject_kind,
            key=key,
            create_new=creation.create_new,
            evidence=None if creation.rationale is None else SelfEvidence(self=creation.rationale),
        )
        self._drafts[id(value)] = (value, handle)
        return handle

    def _extend_docs(self, extra_docs: Sequence[DocOp]) -> None:
        for doc in extra_docs:
            if doc not in self.docs:
                self.docs.append(doc)

    def _target(self, subject: _WriteSubject | None) -> str | CreatedSubject | None:
        if subject is None:
            return self._default
        if isinstance(subject, CreatedSubject | SubjectCreationDraft):
            return self._created(subject)
        return _write_subject(subject)

    def _value(self, value: _WriteValue) -> WriteValue | CreatedSubject:
        if isinstance(value, CreatedSubject | SubjectCreationDraft):
            return self._created(value)
        return _write_value(value)

    def append_section(
        self,
        file: str,
        text: str = "",
        *,
        heading: str | None = None,
        under: str | tuple[str, ...] = (),
        name: str | None = None,
        id: str | None = None,
    ) -> WriteBatch:
        """Append a child, creating a missing file. Next: .write().

        ``heading=`` names the heading once (``text`` is then its body);
        without it ``text`` starts with the heading line.
        """
        self.docs.append(
            AppendSection(
                id=id, file=file, under=_under(under), text=text, heading=heading, name=name
            )
        )
        return self

    def replace_section(
        self,
        file: str,
        section: tuple[str, ...],
        text: str,
        *,
        expect: str | None = None,
        id: str | None = None,
    ) -> WriteBatch:
        """Replace a subtree or preamble, checking expect when supplied. Next: .write()."""
        self.docs.append(
            ReplaceSection(id=id, file=file, section=section, text=text, expect=expect)
        )
        return self

    def section(self, id: str) -> SectionEvidence:
        """Cite the section authored by a doc operation's id in this batch.

        Next: ``batch.set(..., supported_by=batch.section(id))``, then ``.write()``.
        """
        return SectionEvidence(ref=id)

    @overload
    def set(
        self,
        subject: _WriteSubject,
        field: _WriteField,
        value: _WriteValue,
        /,
        *,
        evidence: _WriteEvidence | None = None,
        supported_by: SectionEvidence | None = None,
        role: WriteRole | None = None,
        contend: bool = False,
        expect: WriteExpect | None = None,
        based_on: Sequence[str | ClaimRef] | None = None,
    ) -> WriteBatch: ...

    @overload
    def set(
        self,
        field: _WriteField,
        value: _WriteValue,
        /,
        *,
        subject: _WriteSubject | None = None,
        evidence: _WriteEvidence | None = None,
        supported_by: SectionEvidence | None = None,
        role: WriteRole | None = None,
        contend: bool = False,
        expect: WriteExpect | None = None,
        based_on: Sequence[str | ClaimRef] | None = None,
    ) -> WriteBatch: ...

    def set(
        self,
        *operands: Any,
        subject: _WriteSubject | None = None,
        evidence: _WriteEvidence | None = None,
        supported_by: SectionEvidence | None = None,
        role: WriteRole | None = None,
        contend: bool = False,
        expect: WriteExpect | None = None,
        based_on: Sequence[str | ClaimRef] | None = None,
    ) -> WriteBatch:
        """Replace the live value of one single-value field.

        Spelled ``set(field, value)`` or ``set(subject, field, value)``. ``expect`` refuses
        unless the field holds that value now. ``based_on`` names the Claims the value was
        judged from (each pinned at its current version; ``[]`` drops the pins a revision
        would keep). Next: more changes, then ``.write()``.
        """

        if supported_by is not None:
            if evidence is not None:
                raise ValueError("choose evidence or supported_by, not both")
            evidence = supported_by
        extra_docs, wire_evidence = _resolve_sdk_evidence(evidence)
        self._extend_docs(extra_docs)
        named, field_name, value = _batch_operands("set", operands, subject)
        self.changes.append(
            SetChange(
                subject=self._target(named),
                field=_write_field(field_name),
                value=self._value(value),
                evidence=wire_evidence,
                role=role,
                contend=contend,
                expect=_write_expect(expect),
                based_on=_based_on(based_on),
            )
        )
        return self

    @overload
    def add(
        self,
        subject: _WriteSubject,
        field: _WriteField,
        value: _WriteValue,
        /,
        *,
        evidence: _WriteEvidence | None = None,
        supported_by: SectionEvidence | None = None,
        role: WriteRole | None = None,
        expect_absent: bool = False,
        based_on: Sequence[str | ClaimRef] | None = None,
    ) -> WriteBatch: ...

    @overload
    def add(
        self,
        field: _WriteField,
        value: _WriteValue,
        /,
        *,
        subject: _WriteSubject | None = None,
        evidence: _WriteEvidence | None = None,
        supported_by: SectionEvidence | None = None,
        role: WriteRole | None = None,
        expect_absent: bool = False,
        based_on: Sequence[str | ClaimRef] | None = None,
    ) -> WriteBatch: ...

    def add(
        self,
        *operands: Any,
        subject: _WriteSubject | None = None,
        evidence: _WriteEvidence | None = None,
        supported_by: SectionEvidence | None = None,
        role: WriteRole | None = None,
        expect_absent: bool = False,
        based_on: Sequence[str | ClaimRef] | None = None,
    ) -> WriteBatch:
        """Add one more value to a many-valued field.

        Spelled ``add(field, value)`` or ``add(subject, field, value)``.
        ``expect_absent=True`` refuses a value already there. Next: more changes, then
        ``.write()``.
        """

        if supported_by is not None:
            if evidence is not None:
                raise ValueError("choose evidence or supported_by, not both")
            evidence = supported_by
        extra_docs, wire_evidence = _resolve_sdk_evidence(evidence)
        self._extend_docs(extra_docs)
        named, field_name, value = _batch_operands("add", operands, subject)
        self.changes.append(
            AddChange(
                subject=self._target(named),
                field=_write_field(field_name),
                value=self._value(value),
                evidence=wire_evidence,
                role=role,
                expect_absent=expect_absent,
                based_on=_based_on(based_on),
            )
        )
        return self

    def retire(
        self,
        target: str | ClaimRef | SubjectRef | SlotRef,
        *,
        because: str | None = None,
        reason: WriteRetireReason = "was-rescinded",
        expect: WriteExpect | None = None,
        with_claims: bool = False,
    ) -> WriteBatch:
        """End one live Claim (by ID or ``SlotRef(subject=..., field=...)``) or a Subject.

        A Claim's dependents retire with it. A Subject (``kind/id``) retires
        with its key Claims; its other live Claims only with ``with_claims=True``,
        and Claims of other Subjects whose value it is refuse the write. Next:
        more changes, then ``.write()``.
        """

        self.changes.append(
            RetireChange(
                target=_write_target(target),
                because=because,
                reason=reason,
                expect=_write_expect(expect),
                with_claims=with_claims,
            )
        )
        return self

    def write(
        self,
        *,
        dry_run: bool = False,
        accept: WriteAccept = "if_allowed",
        at: WriteAt | _Unset = _UNSET,
    ) -> WriteOutcome:
        """Send every change as one change set and return the outcome.

        ``dry_run=True`` checks and writes nothing; ``accept="never"`` only proposes; ``at``
        refuses if a field moved since that coordinate. A refusal raises
        ``WriteRefusalError``. Next: ``outcome.next`` for what is still needed,
        ``outcome.warnings`` for verdicts that are not supported.
        """

        if not self.changes and not self.docs:
            raise ValueError("a write needs at least one change or document operation")
        return self._playbill._write(
            WriteRequest(
                because=self.because,
                subject=self.subject,
                changes=tuple(self.changes),
                docs=tuple(self.docs),
                dry_run=dry_run,
                accept=write_accept(accept),
                at=self._playbill._write_at(at),
                surface="sdk",
                full_coordinate=True,
            )
        )

    def __repr__(self) -> str:
        spelled = ", ".join(
            f"rebind from {item.from_capture}"
            if isinstance(item, RebindChange) and item.from_capture is not None
            else f"{item.op} {item.target}"
            if isinstance(item, RetireChange | RebindChange)
            else (
                "repin all_stale"
                if item.all_stale
                else f"repin from {item.from_upstream}"
                if item.from_upstream is not None
                else f"repin {', '.join(item.targets)}"
            )
            if isinstance(item, RepinChange)
            else f"create {item.subject_kind} as {item.label}"
            if isinstance(item, CreateChange)
            else f"about {item.ref or item.file + '#' + '/'.join(item.section)}"
            if isinstance(item, AboutChange)
            else f"{item.op} {_batch_subject_text(item.subject) or self.subject or ''} "
            f"{item.field}".replace("  ", " ")
            for item in self.changes
        )
        about = "" if self.subject is None else f", subject={self.subject!r}"
        return f"WriteBatch(because={self.because!r}{about}, changes=[{spelled}])"


@dataclass(frozen=True)
class SubjectCreationDraft(_IntentDraft):
    """One Subject created by its kind and key, drafted by ``cx.new_subject(...)``.

    Core assigns the id: the readable rendering of the canonical key, or a minted
    id. Next: ``draft.submit()``, or ``cx.changes(rationale=...).subject(draft)`` with
    other members.
    """

    creation: SubjectCreationAuthoringPayload
    #: The key as ``cx.new_subject`` took it, so a write batch can create the same
    #: Subject (``batch.set(draft, ...)``) with the pair ends it names.
    key_input: _CreateKeyInput = field(default=None, repr=False, compare=False)

    @property
    def member_identity(self) -> str:
        """The creation member's identity: what a ref to the Subject it lands on names.

        No id is predicted from the key: core resolves the member to the Subject it
        creates or reuses, and the submit result reports the id.
        """

        return self.creation.member_identity


@dataclass(frozen=True)
class SubjectDraft(_IntentDraft):
    """One Subject definition (a shell succession) drafted by ``cx.subject(...)``.

    Next: ``draft.submit()``, or ``cx.changes(rationale=...).subject(draft)`` with other
    members.
    """

    shell: SubjectShell

    @property
    def address(self) -> str:
        """The Subject's ``kind/id``. Next: ``draft.submit()``, then ``cx.get(draft.address)``."""

        return self.shell.identity.name


class Intent:
    """One authoring intent: a draft compiled by the daemon, then preflighted and submitted.

    An intent is revised in place (``reprepare``) and owns the proposal its
    submission makes. Next: ``intent.submit()``, then ``intent.outcome``.
    """

    def __init__(
        self,
        cx: Cruxible,
        draft: _IntentDraft | None,
        raw: Mapping[str, object],
        *,
        preflight: api.AuthoringPreflightResult | None = None,
        candidate_status: api.CandidateStatusRecord | None = None,
        outcome: api.AuthoringLanding | None = None,
        warnings: tuple[str, ...] = (),
    ) -> None:
        self._playbill = cx
        self._draft = draft
        self._raw = dict(raw)
        self._preflight = preflight
        self._candidate_status = candidate_status
        # The daemon spells ``outcome.next`` for the CLI; an Intent shows the SDK call.
        self.outcome = landing_for_surface(outcome, "sdk")
        #: Each kit-bundled definition the submitted change retires (S7).
        self.kit_warnings = warnings
        self._extra_diagnostics: tuple[Diagnostic, ...] = ()

    @classmethod
    def from_preflight(
        cls,
        cx: Cruxible,
        draft: _IntentDraft,
        result: api.AuthoringPreflightResult,
    ) -> Intent:
        """Build the handle for an intent a preflight just named. Next: ``intent.submit()``."""

        raw = cx._client.get_authoring_intent(cx._instance_id, result.certificate.intent_id).intent
        return cls(cx, draft, raw, preflight=result)

    def __repr__(self) -> str:
        # No I/O: only what this handle last observed.
        status = self._candidate_status
        if self.refused:
            state = f"refused, {len(self.diagnostics)} diagnostics"
        elif status is not None:
            state = status.state
        elif self._preflight is not None:
            state = "prepared"
        else:
            state = "not observed"
        proposal = (
            ""
            if status is None or status.proposal_id is None
            else f", proposal={status.proposal_id!r}"
        )
        return (
            f"Intent({self._raw.get('intent_id')!r}, "
            f"revision={self._raw.get('intent_revision')}, {state}{proposal})"
        )

    def __str__(self) -> str:
        # No I/O: its state, proposal and outcome, and every diagnostic when refused.
        from cruxible_client.contracts.text_display import render_intent

        status = self._candidate_status
        return render_intent(
            intent_id=self._raw.get("intent_id"),
            revision=self._raw.get("intent_revision"),
            state=(
                "refused"
                if self.refused
                else status.state
                if status is not None
                else "prepared"
                if self._preflight is not None
                else "not observed"
            ),
            proposal_id=None if status is None else status.proposal_id,
            outcome=self.outcome,
            diagnostics=self.diagnostics,
        )

    @property
    def intent_id(self) -> str:
        """The intent's ID. Next: ``cx.resume_intent(intent_id)`` from another process."""

        value = self._raw.get("intent_id")
        if not isinstance(value, str):
            raise ValueError("authoring intent response omitted intent_id")
        return value

    @property
    def revision(self) -> int:
        """The intent revision last read. Next: ``intent.status()`` for its candidate state."""

        value = self._raw.get("intent_revision")
        if not isinstance(value, int):
            raise ValueError("authoring intent response omitted intent_revision")
        return value

    @property
    def refused(self) -> bool:
        """Whether the last preflight refused. Next: ``intent.diagnostics`` for why."""

        return (self._preflight is not None and self._preflight.verdict == "refused") or bool(
            self._extra_diagnostics
        )

    @property
    def lint(self) -> api.ClaimTypeProposalLint | None:
        """The ClaimType lint the last preflight returned, if any. Next: ``intent.warnings``."""

        return None if self._preflight is None else self._preflight.lint

    @property
    def warnings(self) -> tuple[api.ClaimTypeLintWarning, ...]:
        """Lint warnings from the last preflight.

        Next: fix them, then ``intent.reprepare(draft=...)``.
        """

        lint = self.lint
        return () if lint is None else tuple(lint.warnings)

    @property
    def resolved_trigger_contracts(self) -> tuple[ResolvedTriggerCaptureContract, ...]:
        """Contract identities and digests resolved by the last prepare.

        Next: inspect each ``event``, then ``intent.submit()``.
        """

        return () if self._preflight is None else self._preflight.resolved_trigger_contracts

    @property
    def diagnostics(self) -> tuple[Diagnostic, ...]:
        """Why the last preflight refused, each with its repair and Python call site.

        Next: fix the draft and ``intent.reprepare(draft=...)``.
        """

        if self._preflight is None:
            return self._extra_diagnostics
        base = tuple(
            Diagnostic(
                code=item.code,
                stage=item.stage,
                offending_element=item.offending_element,
                message=item.message,
                repair=tuple(repair.model_dump(mode="json") for repair in item.repairs),
                owner=item.owner,
                disposition=item.disposition,
                call_site=(
                    None
                    if self._draft is None
                    else self._draft.source_map.locate(item.offending_element)
                ),
            )
            for item in self._preflight.frontier.diagnostics
        )
        return (*base, *self._extra_diagnostics)

    @property
    def path_to_acceptance(self) -> tuple[dict[str, object], ...]:
        """The remaining steps to acceptance, read fresh from the daemon.

        Next: the first step's operation, often ``proposal.review()`` and approval.
        """

        status = self.status()
        return tuple(cast(dict[str, object], item) for item in status.path_to_acceptance)

    @property
    def proposal_id(self) -> str | None:
        """Last observed proposal ID from submit/status/outcome, without a server read.

        Next: ``intent.review()`` or ``cx.proposal(intent.proposal_id).review()``.
        """

        status = self._candidate_status
        if status is not None and status.proposal_id is not None:
            return status.proposal_id
        outcome_pid = getattr(self.outcome, "proposal_id", None)
        if isinstance(outcome_pid, str):
            return outcome_pid
        return None

    @property
    def proposal(self) -> Proposal | None:
        """Last observed proposal identity, without a server read.

        Populated by resume_intent(), submit() or status(); None means no proposal was observed
        for this local intent revision. Call status() for fresh server state.
        This handle is not review, approval, or proof of activation eligibility.

        Next: ``proposal.review()``.
        """

        pid = self.proposal_id
        if pid is None:
            return None
        return self._playbill.proposal(pid)

    def review(self) -> ReviewedProposal:
        """Review the proposal admitted by this intent.

        Next: ``intent.approve(signer=..., reviewed=reviewed)``.
        """

        prop = self.proposal
        if prop is None:
            raise ValueError(
                "this intent has no admitted proposal to review; check intent.outcome or "
                "call intent.submit(accept='never') first"
            )
        return prop.review()

    def approve(
        self,
        *,
        signer: ApprovalSigner,
        reviewed: ReviewedProposal,
        hold: bool = False,
    ) -> api.ProposalApprovalResult:
        """Approve the proposal admitted by this intent.

        Next: ``intent.activate()`` when approvals are satisfied and ``hold=True``
        or policy requires manual activation.
        """

        prop = self.proposal
        if prop is None:
            raise ValueError(
                "this intent has no admitted proposal to approve; check intent.outcome or "
                "call intent.submit(accept='never') first"
            )
        return prop.approve(signer=signer, reviewed=reviewed, hold=hold)

    def activate(self) -> api.ProposalActivationResult:
        """Activate the proposal admitted by this intent.

        Next: ``cx.refresh()`` or ``cx.at(result.coordinate)`` to read the landed state.
        """

        prop = self.proposal
        if prop is None:
            raise ValueError(
                "this intent has no admitted proposal to activate; check intent.outcome or "
                "call intent.submit(accept='never') first"
            )
        return prop.activate()

    def prepare(self) -> Intent:
        """Preflight this intent again, without changing its draft.

        A refused intent whose base the head moved past is checked at the head
        and advances there when it passes; a payload fault stays refused.

        Next: ``intent.refused`` and ``intent.diagnostics``, then ``intent.submit()``.
        """

        self._candidate_status = None
        self.outcome = None
        result = self._playbill._client.preflight_authoring_intent(
            self._playbill._instance_id, self.intent_id
        )
        self._preflight = result
        self._raw = self._playbill._client.get_authoring_intent(
            self._playbill._instance_id, self.intent_id
        ).intent
        return self

    def reprepare(self, *, draft: ClaimDraft | ProcedureDraft | SubjectDraft) -> Intent:
        """Replace this intent's draft and preflight the new revision.

        Next: ``intent.diagnostics`` if refused, else ``intent.submit()``.
        """

        if draft._playbill is not self._playbill:
            raise ValueError("replacement draft belongs to another Cruxible connection")
        self._candidate_status = None
        self.outcome = None
        result = self._playbill._client.compile_authoring(
            self._playbill._instance_id,
            payload=draft.payload.model_dump(mode="json"),
            intent_id=self.intent_id,
            reference_expectations=[
                item.model_dump(mode="json") for item in draft.reference_expectations
            ],
            program_stamp=draft.program_stamp.model_dump(mode="json"),
        )
        self._draft = draft
        self._preflight = result
        self._raw = self._playbill._client.get_authoring_intent(
            self._playbill._instance_id, self.intent_id
        ).intent
        return self

    def submit(self, *, accept: WriteAccept = "if_allowed") -> Intent:
        """Submit this intent and land when policy and caller allow.

        ``accept="never"`` keeps the proposal.
        Next: ``intent.outcome`` for its coordinate or stop reason;
        ``intent.status()`` for its state.
        """

        self._candidate_status = None
        self.outcome = None
        result = self._playbill._client.submit_authoring_intent(
            self._playbill._instance_id, self.intent_id, accept=write_accept(accept)
        )
        self._playbill._observe_authoring_submit(result)
        self._raw = result.intent
        self._candidate_status = result.status
        self.outcome = landing_for_surface(result.outcome, "sdk")
        self.kit_warnings = result.warnings
        return self

    def status(self) -> api.CandidateStatusRecord:
        """Read this intent's candidate state fresh from the daemon.

        Next: ``intent.path_to_acceptance`` for what remains; a refused intent whose
        base the head moved past advances on ``intent.prepare()`` when it checks clean there.
        """

        status = self._playbill._client.authoring_intent_status(
            self._playbill._instance_id, self.intent_id
        )
        self._candidate_status = status
        return status

    def wait_for_acceptance(
        self,
        *,
        timeout: Duration,
        poll_interval: Duration,
    ) -> api.CandidateStatusRecord:
        """Poll ``status()`` until accepted, terminal or superseded, or until ``timeout``.

        Next: ``cx.get(ref)`` to read what was accepted.
        """

        return cast(
            api.CandidateStatusRecord,
            _wait_for_status(self.status, timeout=timeout, poll_interval=poll_interval),
        )


class Proposal:
    """A handle on one admitted proposal, by ID; nothing is read until asked.

    Read it with ``cx.get(proposal_id)``: status, verdict, changes, and for a refused
    proposal every refusal with its repair. Next: ``proposal.review()``, then
    ``proposal.approve(signer=cx.signer(), reviewed=...)`` and ``proposal.activate()``.
    """

    def __init__(self, cx: Cruxible, proposal_id: str) -> None:
        self._playbill = cx
        self.proposal_id = proposal_id

    def review(self) -> ReviewedProposal:
        """Fetch an immutable full review; read it before approving.

        ``print(review)`` shows what ``cruxible proposal review`` prints: the value
        changes with what each cites, and the definitions; ``review.details`` is
        the full candidate review.
        Next: ``proposal.approve(signer=cx.signer(), reviewed=review)``.
        """
        return review_proposal(self._playbill, self.proposal_id)

    def approve(
        self, *, signer: ApprovalSigner, reviewed: ReviewedProposal, hold: bool = False
    ) -> api.ProposalApprovalResult:
        """Sign this exact review with caller-configured custody.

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
            self._playbill, self.proposal_id, signer=signer, reviewed=reviewed, hold=hold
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


@dataclass(frozen=True)
class ClaimTypeProposal:
    """What ``ClaimTypeDraft.propose`` returns: the proposal handle and its lint.

    ``lint`` is the same typed evidence-policy lint `claim-type propose` serves;
    an empty ``warnings`` means the policy drew none.

    Next: ``result.proposal.review()``.
    """

    proposal: Proposal
    lint: api.ClaimTypeProposalLint


def _wait_for_status(call: Any, *, timeout: Duration, poll_interval: Duration) -> Any:
    deadline = time.monotonic_ns() + timeout.value * 1_000
    while True:
        status = call()
        if status.state in {"accepted", "terminal", "superseded"}:
            return status
        if time.monotonic_ns() >= deadline:
            return status
        time.sleep(poll_interval.value / 1_000_000)


#: About how much previewed text one batched whole read carries (characters).
WHOLE_READ_BATCH_TEXT = 4 * 1024 * 1024


class Cruxible:
    """One connection to one Cruxible instance: read, write, see what needs doing.

    Open one with ``Cruxible.connect()``. Reading: ``cx.orient()`` maps what exists,
    ``cx.query(kind, ...)`` answers questions over it, ``cx.get(ref)`` opens one thing, and the
    exported floor under ``.cruxible/floor/current/`` is plain files to grep. Write atomically
    with ``with cx.tx(because=...) as tx:`` over plain typed ``Subject`` subclasses (generated
    into ``.cruxible/schema.py`` by ``cruxible stub``), and attach evidence with ``cite(...)``.
    field. Writing values and citations: ``cx.set``, ``cx.rebind``, ``cx.retire``, ``cx.attest``,
    ``cx.changes(because=...)``, or ``w.write(...)`` (with drafted ``w.note(...)``). Definitions
    and automation: ``cx.change_set(rationale=...)`` (or ``cx.changes(rationale=...)``) chains
    ``.field``, ``.subject_kind``, ``.contract``, ``.capability``, ``.capture_contract``,
    ``.procedure``, ``.line``, ``.procedure_mandate``, and ``.trigger``. Next:
    ``cx.next(expiring_within=...)`` for what needs attention.
    """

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
        self._owns_client = True
        # The context file ``connect`` was opened with; None reads the default.
        self._context_path: Path | None = None
        # Connection-scoped environment layered from an env file (None reads live os.environ).
        self._environ: Mapping[str, str] | None = None
        # Bounded LRU cache of exact ClaimType lookups at (predicate, git_oid).
        # An accepted ClaimType at an exact coordinate never changes; None records
        # a confirmed absence so repeated checks at that coordinate avoid extra reads.
        self._claim_type_envelopes: OrderedDict[tuple[str, str], Mapping[str, object] | None] = (
            OrderedDict()
        )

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
        at: AcceptedCoordinate | api.AcceptedCoordinate | None = None,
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
                result._coordinate = AcceptedCoordinate.model_validate(at.model_dump(mode="json"))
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

    def at(self, coordinate: AcceptedCoordinate | api.AcceptedCoordinate) -> Cruxible:
        """Borrow an explicitly pinned reading/authoring context, without I/O.

        Accepted reads, including World construction, stay at this coordinate.
        Writes still undergo current daemon admission and may reject stale input.
        The owning connection must remain open; closing this borrowed context
        does not close its parent's transport. Operational queues remain live.

        Next: any read on the returned context, e.g. ``cx.at(coordinate).get(ref)``.
        """
        result = Cruxible(
            client=self._client,
            instance_id=self._instance_id,
            workspace=self._workspace,
            access_profile=self._access_profile,
            clock=self._clock,
        )
        result._coordinate = AcceptedCoordinate.model_validate(coordinate.model_dump(mode="json"))
        result._pinned = True
        result._owns_client = False
        # The pinned context is the same connection: the same remembered context
        # and bounded ClaimType lookup cache.
        result._context_path = self._context_path
        result._environ = self._environ
        result._claim_type_envelopes = self._claim_type_envelopes
        return result

    def _read_at(
        self, coordinate: AcceptedCoordinate | None = None
    ) -> api.AcceptedCoordinate | None:
        if coordinate is not None:
            if self._pinned:
                self._assert_coordinate(coordinate)
            return _api_coordinate(coordinate)
        return _api_coordinate(self.coordinate) if self._pinned else None

    def _observe_read(
        self,
        coordinate: AcceptedCoordinate,
        *,
        expected: api.AcceptedCoordinate | None,
    ) -> None:
        if expected is not None and coordinate != _coordinate(expected):
            raise ValueError("accepted read returned a different requested coordinate")
        if not self._pinned:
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
        self, capture: str | CaptureRef, *, max_bytes: int = 4 * 1024 * 1024
    ) -> CaptureView:
        """Open retained evidence at this SDK coordinate, without refetching it.

        ``capture`` is a digest, a ``CAP-<12+ hex>`` handle or a ``CaptureRef``. Next:
        ``view.text`` or ``view.json()`` for the material, or pass ``view.ref`` as
        ``supported_by=``.
        """
        if isinstance(capture, CaptureRef):
            self._assert_coordinate(capture.coordinate)
        result = self._client.read_capture(
            self._instance_id,
            CaptureReadRequest(
                capture_digest=capture.capture_digest
                if isinstance(capture, CaptureRef)
                else capture,
                at=self.coordinate,
                max_bytes=max_bytes,
            ),
        )
        return CaptureView(result=result)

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

    def resume_intent(self, intent_id: str) -> Intent:
        """Read an existing intent after interruption, without submitting it.

        Restores the daemon's latest revision, preflight and observed proposal.
        Python call-site locations are process-local and are not reconstructed.
        Review, approval and activation remain explicit.

        Next: ``intent.status()``, then ``intent.submit()`` if it was never submitted.
        """
        raw = self._client.get_authoring_intent(self._instance_id, intent_id).intent
        preflight = raw.get("last_preflight")
        return Intent(
            self,
            None,
            raw,
            preflight=(
                None
                if preflight is None
                else api.AuthoringPreflightResult.model_validate(preflight)
            ),
            candidate_status=api.CandidateStatusRecord.model_validate(raw["candidate_status"]),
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
        at: AcceptedCoordinate | api.AcceptedCoordinate | None = None,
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

        coordinate = (
            None
            if at is None
            else api.AcceptedCoordinate.model_validate(at.model_dump(mode="json"))
        )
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

    def _observe_authoring_submit(self, result: api.AuthoringSubmitResultRecord) -> None:
        """A landed submit advances this connection's last observed coordinate."""
        if isinstance(result.outcome, api.AuthoringLanded):
            self._observe_read(_coordinate(result.outcome.accepted_coordinate), expected=None)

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
        """The workspace's file catalog: ``cx.files.add(name, path)``, ``cx.files.remove(name)``.

        The same edits as ``cruxible files add``/``remove``. Next: ``cx.file(path)``
        selects text from a catalogued file.
        """

        from cruxible_client.authoring.files import WorkspaceCatalog

        return WorkspaceCatalog(self._workspace_root)

    def file(self, path: str | Path) -> FileSelector:
        """Select text from a registered workspace file, to cite as evidence.

        Checks governed workspace sources in the ledger (and local `.cruxible/files.yaml`
        when present). A write citing a workspace file as ``FileEvidence(file="PATH#ANCHOR")``
        registers it in the ledger automatically.
        Next: ``cx.file(path).section("Heading", "Child")`` or ``.anchor("text found once")``;
        pass the selection as ``supported_by=``.
        """

        from cruxible_client._safe_files import read_regular_file
        from cruxible_client.authoring.files import catalog_step
        from cruxible_client.authoring.source_file import resolve_workspace_sources
        from cruxible_client.contracts.workspace_layout import workspace_path

        root = self._workspace_root
        raw = str(path)
        resolved = resolve_workspace_sources(
            root, client=self._client, instance_id=self._instance_id
        )
        if raw in resolved:
            _shown, local_p = resolved[raw]
            return FileSelector(path=local_p, source_id=raw, content=read_regular_file(local_p))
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
            return FileSelector(path=local_p, source_id=sid, content=read_regular_file(local_p))
        if any(
            item.is_file() for item in (workspace_path(root, "files.yaml"), root / "files.yaml")
        ):
            return self._files.select(path)
        raise SourceSelectionError(
            f"{path!s} cannot be selected: it is not registered as a workspace source. "
            f"Repair: {catalog_step('sdk', 'add', str(path))} registers this file, then "
            f"cx.file({str(path)!r}) selects from it"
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
        Next: pass it as ``evidence=`` to ``cx.set(...)``, ``cx.add(...)``, or ``cx.rebind(...)``.
        Pass the returned object as ``evidence=`` to ``cx.set(...)``, ``cx.add(...)``,
        or ``cx.changes(...)``.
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

    def subject(
        self,
        *,
        subject: str | SubjectRef,
        pins: Sequence[ArtifactPin],
        lifecycle: ArtifactLifecycle,
    ) -> SubjectDraft:
        """Draft a successor of an existing Subject (``kind/id``): its pins and lifecycle.

        Use it to retire a Subject or change its pins; it never creates one -- core
        names new Subjects, so create with ``cx.new_subject(kind, key=...)``. Next:
        ``draft.submit()``, or ``cx.changes(rationale=...).subject(draft)`` beside
        other members.
        """

        address = _address(subject, RefKind.SUBJECT)
        if isinstance(subject, SubjectRef):
            self._assert_coordinate(subject.coordinate)
        kind, identifier = _subject_parts(address)
        shell = SubjectShell(
            identity=ArtifactIdentity(kind="Subject", name=address),
            subject_kind=kind,
            subject_id=identifier,
            pins=tuple(pins),
            lifecycle=lifecycle,
        )
        return SubjectDraft(
            self,
            SubjectAuthoringPayload(subject=shell),
            (),
            _program_stamp(
                "subject",
                {"subject": shell.model_dump(mode="json")},
            ),
            DiagnosticSourceMap(()),
            shell,
        )

    def new_subject(
        self,
        kind: str,
        *,
        key: Mapping[
            str, str | int | bool | SubjectRef | SubjectKeyReference | SubjectCreationDraft
        ]
        | str
        | int
        | bool
        | None = None,
        rationale: str | None = None,
        create_new: bool = False,
    ) -> SubjectCreationDraft:
        """Draft creating one Subject of ``kind`` by its key; core assigns the id.

        ``key`` maps each key ClaimType of the kind's SubjectKind (by predicate, or by
        its last name under the kind) to its value, or is just the value when the
        kind has one key; omit it for a minted kind. A key a live Subject already
        holds resolves to it and creates nothing (several holders refuse,
        ``key_ambiguous``); ``create_new=True`` creates another holder of a ``hint``
        kind's key anyway (assert ``semantic.distinct_from`` between them). A pair
        kind's end (a Subject-valued key part) is a ``SubjectRef``, a
        ``SubjectKeyReference``, or the ``SubjectCreationDraft`` of an end created
        in the same set. The id is the readable rendering of the canonical key (or
        a minted id); the key parts become Claims backed by ``rationale``. Next:
        ``draft.submit()``, or ``cx.changes(rationale=...).subject(draft)`` to say
        more about it in the same set.
        """

        if key is None or isinstance(key, Mapping):
            creation = SubjectCreationAuthoringPayload(
                subject_kind=kind,
                key=tuple(
                    SubjectKeyPart(
                        predicate=name if "." in name else f"{kind}.{name}",
                        value=_key_part_value(value),
                    )
                    for name, value in (key or {}).items()
                ),
                rationale=rationale,
                create_new=create_new,
            )
        else:
            creation = SubjectCreationAuthoringPayload(
                subject_kind=kind, key_value=key, rationale=rationale, create_new=create_new
            )
        return SubjectCreationDraft(
            self,
            ChangeSetAuthoringPayload(members=(creation,)),
            (),
            _program_stamp("subject_creation", creation.model_dump(mode="json")),
            DiagnosticSourceMap(()),
            creation,
            key,
        )

    def claim_type(
        self,
        *,
        predicate: str | ClaimTypeRef,
        subject_kinds: Sequence[str],
        value_type: FieldType | str,
        cardinality: Cardinality | str,
        permitted_roles: Sequence[ClaimRole | str],
        referent_sensitivity: ReferentSensitivity | str,
        admission_policy: ClaimAdmissionPolicy,
        resolution_policy: ClaimResolutionPolicy,
        pins: Sequence[ArtifactPin],
        evidence_freshness: Duration | None,
        attestation_consequence_policy: ClaimAttestationConsequencePolicy | None = None,
        canonical_form: Sequence[str] | None = None,
        evidence: Sequence[str] = (),
        sources: Sequence[str | SourceRef] = (),
    ) -> ClaimTypeDraft:
        """Draft a ClaimType, reading its accepted definition through get.

        Its rules are the short form's: one admitting own words and workspace
        file and section citations, plus one admitting the shaped CaptureContracts
        named in ``evidence`` (derivationally for ``derivation``). ``sources`` is
        retired and refuses: a workspace citation needs no rule.

        ``canonical_form`` names the ordered transforms every literal value is
        stored and compared in; left out, a successor keeps its
        predecessor's form, and a new ClaimType states none (v7).

        Next: Cruxible.orient() to map state, Cruxible.query() for rows, or Cruxible.get().
        """

        native_value_type = coerce_field_type(value_type)
        arity = _enum(cardinality, Cardinality, label="claim-type cardinality")
        sensitivity = _enum(
            referent_sensitivity, ReferentSensitivity, label="claim-type referent sensitivity"
        )
        roles = tuple(
            _enum(item, ClaimRole, label="claim-type permitted role") for item in permitted_roles
        )
        name = _address(predicate, RefKind.CLAIM_TYPE)
        if isinstance(predicate, ClaimTypeRef):
            self._assert_coordinate(predicate.coordinate)
        if sources:
            from cruxible_client.contracts.claim_type_inputs import ClaimTypeSourcesRetired

            raise ClaimTypeSourcesRetired(f"{name}: sources=")
        role_values: tuple[ClaimRoleValue, ...] = tuple(role.value for role in roles)
        rules = _short_form_rules(role_values, evidence)
        lifecycle = ArtifactLifecycle()
        # A new ClaimType replaces evidence on revision; a successor keeps what
        # its predecessor means, exactly as the daemon's lowering does.
        evidence_requirement: EvidenceRequirement = "self"
        revision_evidence: RevisionEvidence = "replace"
        form: tuple[str, ...] | None = None if canonical_form is None else tuple(canonical_form)
        if isinstance(predicate, ClaimTypeRef):
            predecessor = self._get(f"ClaimType:{name}", "proof", None, predicate.coordinate)
            assert predecessor.proof is not None
            lifecycle = ArtifactLifecycle(
                predecessor_digest=str(predecessor.proof["artifact_digest"])
            )
            envelope = predecessor.proof.get("envelope")
            if isinstance(envelope, Mapping):
                accepted = ClaimType.model_validate(envelope)
                evidence_requirement = effective_evidence_requirement(accepted)
                revision_evidence = effective_revision_evidence(accepted)
                if form is None:
                    form = accepted.canonical_form
        definition = ClaimType(
            identity=ArtifactIdentity(kind="ClaimType", name=name),
            predicate=name,
            allowed_subject_kinds=tuple(subject_kinds),
            value=native_value_type,
            cardinality=arity.value,
            permitted_roles=tuple(role.value for role in roles),
            referent_sensitivity=sensitivity.value,
            evidence_admission_policy=ClaimEvidenceAdmissionPolicy(rules=rules),
            admission_policy=admission_policy,
            resolution_policy=resolution_policy,
            pins=tuple(pins),
            lifecycle=lifecycle,
            evidence_freshness=(
                None
                if evidence_freshness is None
                else ClaimEvidenceFreshness(
                    stale_after=ClaimFreshnessDuration(microseconds=evidence_freshness.value)
                )
            ),
            attestation_consequence_policy=attestation_consequence_policy,
            evidence_requirement=evidence_requirement,
            revision_evidence=revision_evidence,
            canonical_form=cast(Any, () if form is None else form),
        )
        return ClaimTypeDraft(self, definition)

    def builtin_claim_type(self, name: str) -> ClaimTypeDraft:
        """A ClaimType core ships (``semantic.alias``), as a draft to adopt it.

        New instances start with every builtin; an instance created before one
        shipped adopts it by proposing its exact envelope.

        Next: ``draft.propose(proposal_name=...)``.
        """

        from cruxible_client.contracts.builtin_claim_types import builtin_claim_type

        return ClaimTypeDraft(self, builtin_claim_type(name))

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
        )

    @overload
    def changes(self, *, because: str, subject: _WriteSubject | None = None) -> WriteBatch: ...

    @overload
    def changes(self, *, rationale: str | None = None) -> ChangeSetDraft: ...

    def changes(
        self,
        *,
        rationale: str | None = None,
        because: str | None = None,
        subject: _WriteSubject | None = None,
    ) -> ChangeSetDraft | WriteBatch:
        """Open one changeset that any mix of members can be authored into.

        ``changes(because=...)`` opens the typed write batch instead:
        ``.set(...)``, ``.add(...)`` and ``.retire(...)`` changes, sent together by
        ``.write()``; ``subject=`` names the Subject of every change that names
        none (``kind/id``, or a ``cx.new_subject(...)`` draft the write creates).
        ``changes(rationale=...)`` is the full authoring changeset.

        `cx.claim(...)` still authors exactly one Claim. This is the same
        authoring surface for an intent that carries more than one: it lowers
        once, proposes once, and admits or refuses whole. The draft retains the
        last observed coordinate for its vocabulary lookups and typed references;
        current daemon admission still checks whether its inputs are stale.

        Next: ``.set(...)``/``.add(...)`` then ``.write()`` on a write batch;
        ``.claim(...)`` and friends then ``.submit()`` on a changeset.
        """

        if because is not None:
            if rationale is not None:
                raise ValueError(
                    "pass because (a write batch) or rationale (a changeset), not both"
                )
            return WriteBatch(self, because=because, subject=subject)
        if subject is not None:
            raise ValueError("subject= names the default Subject of a write batch (because=)")
        return ChangeSetDraft(self.at(self.coordinate), rationale)

    def change_set(self, *, rationale: str | None = None) -> ChangeSetDraft:
        """Open a governed authoring changeset for definitions and automation.

        Equivalent to ``cx.changes(rationale=...)`` without the ``because=``
        write-batch overload: chain ``.field(...)``, ``.subject_kind(...)``,
        ``.contract(...)``, ``.capability(...)``, ``.capture_contract(...)``,
        ``.procedure(...)``, ``.line(...)``, ``.procedure_mandate(...)``, and
        ``.trigger(...)`` into one atomic proposal.

        Next: add members, ``.prepare()`` to check, or ``.submit()`` to propose.
        """

        return ChangeSetDraft(self.at(self.coordinate), rationale)

    # -- declarative pipelines -------------------------------------------------

    @staticmethod
    def file_input(
        name: str = "source",
        *,
        capture_contract: str,
        logical_source: str,
        path_param: str = "path",
        path: str | None = None,
        workspace: str | None = None,
        description: str | None = None,
        optional: bool = False,
    ) -> FilePipelineInput:
        """Declare one workspace file input acquired via ``workspace.file@1`` for a pipeline.

        Next: pass the returned input to ``cx.pipeline(..., inputs=...)``.
        """

        return FilePipelineInput(
            name=name,
            capture_contract=capture_contract,
            logical_source=logical_source,
            path_param=path_param,
            path=path,
            optional=optional,
            workspace=workspace,
            description=description,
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
    ) -> FilePipelineInput:
        """Read a bounded workspace glob into a path-ordered list of CaptureViews.

        A reducer reads a member's path with ``view.coordinate["relative_path"]``.

        Next: pass the returned input to ``cx.pipeline(..., inputs=...)``.
        """
        return FilePipelineInput(
            name=name,
            glob=glob,
            max_files=max_files,
            workspace=workspace,
            capture_contract=capture_contract or name,
            logical_source=logical_source or name,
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
        claim_type: str | None = None,
        model: type[Any] | None = None,
        field: str | None = None,
        fields: Sequence[str] | None = None,
        subject: str | Ref[Any] | None = None,
        subject_kind: str | None = None,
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

        resolved_claim_type = claim_type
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
        | Sequence[PipelineTarget]
        | Mapping[str, PipelineTarget]
        | None = None,
        fn: Callable[..., Any] | None = None,
        refusals: Sequence[str | PipelineRefusalSpec] | Mapping[str, str | Mapping[str, Any]] = (),
        description: str | None = None,
        rationale: str | None = None,
        capture_contract: str | None = None,
        update_claim_type_evidence: bool = True,
        hard_caps: ProcedureLimits | None = None,
        decoding_limits: Mapping[str, int] | None = None,
    ) -> PipelineDraft:
        """Build a declarative pipeline anchored on typed ``Subject`` targets and inputs.

        Deterministically synthesizes row Contracts, derived CaptureContract,
        wrapper Contracts, pure Capability, optional refusal Contract, additive
        ClaimType evidence admission rules, and Procedure graph at one accepted
        coordinate. Pass ``fn=`` to validate reducer parameter names against
        ``inputs=``, infer ``outputs=`` from its return annotation when omitted,
        and bind it for ``pipe.test(**inputs)``.

        Next: ``pipe.test(**inputs)``, ``tx.stage(pipe)`` or ``pipe.submit()``,
        ``pipe.publish_provider(file)``, then ``pipe.bind_line(...).submit()``.
        """

        return PipelineDraft(
            self,
            name=name,
            inputs=inputs,
            outputs=outputs,
            fn=fn,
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
        if at is None or isinstance(at, str):
            return at
        return api.AcceptedCoordinate.model_validate(at.model_dump(mode="json"))

    def _write(self, request: WriteRequest) -> WriteOutcome:
        """Send one write and answer its outcome, or raise its refusal."""

        def _submit(observed: WriteRequest) -> WriteOutcome:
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
        about: Sequence[str | SubjectRef],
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
        about: Sequence[str | SubjectRef] = (),
        guides: Sequence[str | ClaimTypeRef] = (),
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
                f"ClaimType:{item.address}" if isinstance(item, ClaimTypeRef) else item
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
        if ref is None or isinstance(ref, str):
            text = ref
        elif isinstance(ref, SubjectRef):
            text = ref.address
        else:
            text = f"ClaimType:{ref.address}"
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
        return observe_drift(
            self._client.backlinks(self._instance_id, request=request),
            self._workspace_root,
            client=self._client,
            instance_id=self._instance_id,
        )

    def set(
        self,
        subject: str | SubjectRef,
        field: str | ClaimTypeRef,
        value: ClaimValue | date | SubjectRef | LiteralValue | NoneValue,
        *,
        because: str,
        evidence: _WriteEvidence | None = None,
        role: WriteRole | None = None,
        contend: bool = False,
        expect: WriteExpect | None = None,
        based_on: Sequence[str | ClaimRef] | None = None,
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

        docs, wire_evidence = _resolve_sdk_evidence(evidence)
        if docs:
            return self._write(
                WriteRequest(
                    because=because,
                    docs=docs,
                    changes=(
                        SetChange(
                            subject=_write_subject(subject),
                            field=_write_field(field),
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
            field=_write_field(field),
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
        return self._written(self._client.set(self._instance_id, request=request))

    def add(
        self,
        subject: str | SubjectRef,
        field: str | ClaimTypeRef,
        value: ClaimValue | date | SubjectRef | LiteralValue | NoneValue,
        *,
        because: str,
        evidence: _WriteEvidence | None = None,
        role: WriteRole | None = None,
        expect_absent: bool = False,
        based_on: Sequence[str | ClaimRef] | None = None,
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

        docs, wire_evidence = _resolve_sdk_evidence(evidence)
        # The workspace write observes file and section evidence on this side.
        request = WriteRequest(
            because=because,
            changes=(
                AddChange(
                    subject=_write_subject(subject),
                    field=_write_field(field),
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
        claim: str | ClaimRef | SlotRef | None = None,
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
            target=claim.address if isinstance(claim, ClaimRef) else claim,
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
        | Sequence[str | ClaimRef | SubjectRef | SlotRef]
        | None = None,
        *,
        all_stale: bool = False,
        from_upstream: str | ClaimRef | SlotRef | None = None,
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
        elif isinstance(targets, (str, ClaimRef, SubjectRef, SlotRef)):
            normalized_targets = (_repin_target(targets),)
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
        target: str | ClaimRef | SubjectRef | SlotRef,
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
        return self._written(self._client.retire(self._instance_id, request=request))

    def claim(
        self,
        *,
        subject: str | SubjectRef | SubjectKeyReference,
        predicate: str | ClaimTypeRef,
        value: CanonicalValue | SubjectRef | SubjectKeyReference | LiteralValue | ExactContent,
        role: ClaimRole | str,
        rationale: str,
        supported_by: EvidenceSelection | CaptureRef | None = None,
        copied_from: EvidenceSelection | CaptureRef | None = None,
        self_source: str | None = None,
        qualifier: str | None = None,
        effective_period: EffectivePeriod | None = None,
        revises: str | ClaimRef | None = None,
        dispositions: Mapping[str | ClaimRef, Disposition | str] | None = None,
        subject_definition: SubjectDraft | None = None,
        claim_type_definition: ClaimTypeDraft | None = None,
    ) -> ClaimDraft:
        """Author exactly one Claim, as a draft to submit.

        The write verbs (``cx.set``, ``cx.changes(because=...)``) cover the common case and
        infer the role, revision and evidence; this is the full authoring surface: role,
        rationale, qualifiers, effective periods, explicit revisions, dispositions and
        Subject or ClaimType definitions in the same intent. Evidence is ``supported_by=``
        (a ``cx.file(...).anchor(...)`` selection or a ``CaptureRef``), ``copied_from=``, or
        ``self_source=`` text. Next: ``draft.submit()`` (or ``draft.prepare()`` to preflight
        first), then ``intent.proposal.review()``.
        """

        return self._claim_draft(
            sites=capture_keyword_sites("claim", stacklevel=1),
            subject=subject,
            predicate=predicate,
            value=value,
            role=role,
            rationale=rationale,
            supported_by=supported_by,
            copied_from=copied_from,
            self_source=self_source,
            qualifier=qualifier,
            effective_period=effective_period,
            revises=revises,
            dispositions={} if dispositions is None else dispositions,
            subject_definition=subject_definition,
            claim_type_definition=claim_type_definition,
        )

    def _resolve_full_claim_id(self, claim: str | ClaimRef) -> str:
        """Resolve a 12-hex handle or ``kind/id#field`` to a canonical 32-hex Claim ID."""

        from cruxible_client.contracts.claim_handles import CLAIM_FULL_RE

        bare = _claim_id(claim)
        if CLAIM_FULL_RE.fullmatch(bare):
            return bare
        coord = claim.coordinate if isinstance(claim, ClaimRef) else self._read_at()
        try:
            result = self._get(bare, "proof", None, coord)
        except Exception:
            return bare
        if result.kind == "claim" and isinstance(result.proof, Mapping):
            envelope = result.proof.get("envelope")
            if isinstance(envelope, Mapping):
                identity = envelope.get("identity")
                if isinstance(identity, str):
                    return identity.removeprefix("Claim:")
        return bare

    def _claim_draft(
        self,
        *,
        sites: dict[str, CallSite],
        subject: str | SubjectRef | SubjectKeyReference,
        predicate: str | ClaimTypeRef,
        value: CanonicalValue | SubjectRef | SubjectKeyReference | LiteralValue | ExactContent,
        role: ClaimRole | str,
        rationale: str,
        supported_by: EvidenceSelection | CaptureRef | None,
        copied_from: EvidenceSelection | CaptureRef | None,
        self_source: str | None,
        qualifier: str | None,
        effective_period: EffectivePeriod | None,
        revises: str | ClaimRef | None,
        dispositions: Mapping[str | ClaimRef, Disposition | str],
        subject_definition: SubjectDraft | None,
        claim_type_definition: ClaimTypeDraft | None,
        staged_claim_types: Mapping[str, ClaimType] | None = None,
    ) -> ClaimDraft:
        """Build one authored Claim from decisions plus its caller's call sites.

        The call sites arrive as an argument so a Claim authored inside
        `cx.changes(...)` still points its diagnostics at the author's own
        keyword, not at the builder that forwarded it.
        """

        claim_role = _enum(role, ClaimRole, label="claim role")
        resolved_dispositions: dict[str, Disposition] = {}
        original_dispositions: dict[str, str | ClaimRef] = {}
        for key, disposition_value in dispositions.items():
            claim_id = self._resolve_full_claim_id(key)
            if claim_id in resolved_dispositions:
                raise ValueError(f"duplicate normalized Claim disposition: {claim_id}")
            resolved_dispositions[claim_id] = _enum(
                disposition_value, Disposition, label="claim disposition"
            )
            original_dispositions[claim_id] = (
                ClaimRef(claim_id, key.coordinate) if isinstance(key, ClaimRef) else claim_id
            )
        branches = tuple(item is not None for item in (supported_by, copied_from, self_source))
        if sum(branches) != 1:
            raise ValueError("exactly one of supported_by, copied_from, or self_source is required")
        # A Subject named by its kind's key resolves when the set is lowered: to
        # the Subject holding it, or the one a creation member of the set lands on.
        keyed_subject = (
            SemanticAddress.subject_key(subject.subject_kind, subject.key)
            if isinstance(subject, SubjectKeyReference)
            else None
        )
        subject_name = (
            _key_reference_text(subject)
            if isinstance(subject, SubjectKeyReference)
            else _address(subject, RefKind.SUBJECT)
        )
        if isinstance(subject, str):
            # PC-HR moved accepted artifacts to .json without retiring the
            # pre-PC-HR .yaml authoring shorthand.
            if subject_name.endswith(".json"):
                subject_name = subject_name.removesuffix(".json")
            elif subject_name.endswith(".yaml"):
                subject_name = subject_name.removesuffix(".yaml")
        predicate_name = _address(predicate, RefKind.CLAIM_TYPE)
        statement_object: LiteralClaimObject | SubjectClaimObject
        if isinstance(value, ExactContent):
            raise ExactContentTypeError(predicate=predicate_name)
        elif isinstance(value, LiteralValue):
            # A typed literal already names the ClaimType that admits it, so it
            # answers the object kind without a read and refuses the wrong
            # predicate here rather than in the daemon's preflight.
            if value.predicate != predicate_name:
                raise LiteralValueTypeError(
                    minted_under=value.predicate,
                    passed_to=predicate_name,
                )
            self._assert_coordinate(value.coordinate)
            statement_object = LiteralClaimObject(value=normalize_canonical(value.value))
        elif isinstance(value, SubjectRef):
            self._assert_coordinate(value.coordinate)
            statement_object = SubjectClaimObject(
                address=_creation_address(value) or _subject_address(value.address)
            )
        elif isinstance(value, SubjectKeyReference):
            statement_object = SubjectClaimObject(
                address=SemanticAddress.subject_key(value.subject_kind, value.key)
            )
        elif isinstance(value, str) and _SUBJECT_REF_RE.fullmatch(value):
            object_kind = self._claim_type_object_kind(
                predicate_name=predicate_name,
                predicate=predicate,
                claim_type_definition=claim_type_definition,
                staged_claim_types=staged_claim_types,
            )
            statement_object = (
                SubjectClaimObject(address=_subject_address(value))
                if object_kind == "subject"
                else LiteralClaimObject(value=value)
            )
        else:
            statement_object = LiteralClaimObject(value=normalize_canonical(value))
        # A role the ClaimType does not permit is refused here, at the keyword that
        # set it, instead of as a proposal-evaluation diagnostic after a round trip.
        permitted_roles = self._claim_type_permitted_roles(
            predicate_name=predicate_name,
            predicate=predicate,
            claim_type_definition=claim_type_definition,
            staged_claim_types=staged_claim_types,
        )
        if permitted_roles is not None and claim_role.value not in permitted_roles:
            raise ClaimRoleNotPermittedError(
                predicate=predicate_name,
                role=claim_role.value,
                permitted_roles=permitted_roles,
                call_site=sites.get("role"),
            )
        source: Any
        if supported_by is not None:
            if isinstance(supported_by, CaptureRef):
                self._assert_coordinate(supported_by.coordinate)
                if supported_by.citation_role != "evidence":
                    raise ValueError(
                        "a CaptureRef minted from a copy or legacy citation cannot be "
                        "promoted to independent evidence; reuse it with copied_from"
                    )
                source = ExistingCaptureCitationSource(capture_digest=supported_by.capture_digest)
            else:
                assert_independent_projection_evidence(
                    source_id=supported_by.source_id,
                    content=supported_by.content,
                    start_byte=supported_by.start_byte,
                    end_byte=supported_by.end_byte,
                )
                source = supported_by.observation()
            citation_role: Literal["evidence", "copy"] | None = "evidence"
        elif copied_from is not None:
            if isinstance(copied_from, CaptureRef):
                self._assert_coordinate(copied_from.coordinate)
                source = ExistingCaptureCitationSource(capture_digest=copied_from.capture_digest)
            else:
                # A copy of projection bytes attests them into concrete exactly
                # as evidence would; the role changes nothing about the law.
                assert_independent_projection_evidence(
                    source_id=copied_from.source_id,
                    content=copied_from.content,
                    start_byte=copied_from.start_byte,
                    end_byte=copied_from.end_byte,
                )
                source = copied_from.observation()
            citation_role = "copy"
        else:
            assert self_source is not None
            source = SelfSourceBody(
                content_base64=base64.b64encode(self_source.encode("utf-8")).decode("ascii")
            )
            citation_role = None
        sorted_dispositions = tuple(
            sorted(
                resolved_dispositions.items(),
                key=lambda item: item[0].encode("ascii"),
            )
        )
        resolved_revises = None if revises is None else self._resolve_full_claim_id(revises)
        revises_ref: str | ClaimRef | None = (
            None
            if resolved_revises is None
            else ClaimRef(resolved_revises, revises.coordinate)
            if isinstance(revises, ClaimRef)
            else resolved_revises
        )
        payload_values = dict(
            statement=AuthoringClaimStatement(
                subject=keyed_subject
                or _creation_address(subject)
                or _subject_address(subject_name),
                predicate=predicate_name,
                qualifier=qualifier,
                object=statement_object,
                role=claim_role.value,
                effective_from=(None if effective_period is None else effective_period.starts_at),
                effective_until=(None if effective_period is None else effective_period.ends_at),
            ),
            rationale=rationale,
            source=source,
            citation_role=citation_role,
            revises=resolved_revises,
            existing_claim_dispositions=tuple(
                AuthoringExistingClaimDisposition(claim_id=claim_id, disposition=disposition.value)
                for claim_id, disposition in sorted_dispositions
            ),
            dependency_drafts=ClaimDependencyDrafts(
                subject=None if subject_definition is None else subject_definition.shell,
                claim_type=(
                    None if claim_type_definition is None else claim_type_definition.definition
                ),
            ),
        )
        payload = ClaimAuthoringPayload(**payload_values)
        expectations: list[AuthoringReferenceExpectation | None] = [
            None
            if isinstance(subject, SubjectKeyReference)
            else _expectation(
                subject,
                expected=RefKind.SUBJECT,
                payload_path="statement.subject",
            ),
            _expectation(
                predicate,
                expected=RefKind.CLAIM_TYPE,
                payload_path="statement.predicate",
            ),
        ]
        if isinstance(value, SubjectRef):
            expectations.append(
                _expectation(
                    value,
                    expected=RefKind.SUBJECT,
                    payload_path="statement.object.address",
                )
            )
        if revises_ref is not None:
            expectations.append(
                _expectation(revises_ref, expected=RefKind.CLAIM, payload_path="revises")
            )
        capture_ref = (
            supported_by
            if isinstance(supported_by, CaptureRef)
            else copied_from
            if isinstance(copied_from, CaptureRef)
            else None
        )
        if capture_ref is not None:
            expectations.append(
                AuthoringReferenceExpectation(
                    payload_path="source",
                    artifact_kind="Source",
                    address=capture_ref.contract_address,
                    minted_coordinate=capture_ref.coordinate,
                )
            )
        for index, (raw_key, _value) in enumerate(sorted_dispositions):
            original = original_dispositions[raw_key]
            expectations.append(
                _expectation(
                    original,
                    expected=RefKind.CLAIM,
                    payload_path=f"existing_claim_dispositions[{index}].claim_id",
                )
            )
        emitted = {
            "subject": ("statement.subject",),
            "predicate": ("statement.predicate",),
            "value": (
                "statement.object",
                (
                    "statement.object.address"
                    if isinstance(statement_object, SubjectClaimObject)
                    else "statement.object.value"
                ),
            ),
            "role": ("statement.role",),
            "rationale": ("rationale",),
            "supported_by": ("source",),
            "copied_from": ("source",),
            "self_source": ("source",),
            "qualifier": ("statement.qualifier",),
            "effective_period": ("statement.effective_from", "statement.effective_until"),
            "revises": ("revises",),
            "dispositions": ("existing_claim_dispositions",),
            "subject_definition": ("dependency_drafts.subject",),
            "claim_type_definition": ("dependency_drafts.claim_type",),
        }
        decisions = {
            "subject": subject_name,
            "predicate": predicate_name,
            "value": (
                statement_object.address.model_dump(mode="json")
                if isinstance(statement_object, SubjectClaimObject)
                else statement_object.value
            ),
            "role": claim_role.value,
            "rationale": rationale,
            "source_branch": (
                "supported_by"
                if supported_by is not None
                else "copied_from"
                if copied_from is not None
                else "self_source"
            ),
            "source_id": (
                supported_by.source_id
                if isinstance(supported_by, EvidenceSelection)
                else copied_from.source_id
                if isinstance(copied_from, EvidenceSelection)
                else None
            ),
            "capture_digest": None if capture_ref is None else capture_ref.capture_digest,
            "self_source": self_source,
            "qualifier": qualifier,
            "effective_period": (
                None
                if effective_period is None
                else {
                    "starts_at": format_datetime(effective_period.starts_at),
                    "ends_at": format_datetime(effective_period.ends_at),
                }
            ),
            "revises": None if revises is None else _claim_id(revises),
            "dispositions": {
                identity: disposition.value for identity, disposition in sorted_dispositions
            },
            "dependency_drafts": payload.dependency_drafts.model_dump(mode="json"),
        }
        return ClaimDraft(
            self,
            payload,
            _sorted_expectations(expectations),
            _program_stamp("claim", decisions),
            DiagnosticSourceMap(
                entries_for_keywords(builder="claim", emitted=emitted, sites=sites)
            ),
        )

    _CLAIM_TYPE_CACHE_MAX = 256

    def _cache_claim_type_envelope(
        self,
        key: tuple[str, str],
        envelope: Mapping[str, object] | None,
    ) -> None:
        """Store one keyed ClaimType lookup in the bounded connection LRU."""

        self._claim_type_envelopes[key] = envelope
        self._claim_type_envelopes.move_to_end(key)
        while len(self._claim_type_envelopes) > self._CLAIM_TYPE_CACHE_MAX:
            self._claim_type_envelopes.popitem(last=False)

    def _accepted_field(self, predicate: str) -> ClaimType | None:
        """The accepted ClaimType for ``predicate`` at this context's coordinate, if any.

        Uses exact keyed ``get`` lookups (preserving both live and retired
        definitions) with a bounded per-connection LRU cache rather than paging
        through ``orient(section="claim_types")`` on every new head.
        """

        coordinate = self.coordinate
        key = (predicate, coordinate.git_oid)
        if key in self._claim_type_envelopes:
            self._claim_type_envelopes.move_to_end(key)
            cached = self._claim_type_envelopes[key]
            return None if cached is None else ClaimType.model_validate(cached)
        try:
            proof = self._get(f"ClaimType:{predicate}", "proof", None, coordinate).proof
        except CoreError as error:
            if getattr(error, "error_code", None) == "cruxible.get.ref_not_found":
                self._cache_claim_type_envelope(key, None)
                return None
            raise
        assert proof is not None
        envelope = proof["envelope"]
        if not isinstance(envelope, Mapping) or envelope.get("predicate") != predicate:
            self._cache_claim_type_envelope(key, None)
            return None
        self._cache_claim_type_envelope(key, envelope)
        return ClaimType.model_validate(envelope)

    def _accepted_claim_type_envelope(
        self, predicate_name: str, predicate: str | ClaimTypeRef
    ) -> Mapping[str, object]:
        """Read one accepted ClaimType at the draft's coordinate, cached in a bounded LRU."""

        coordinate = (
            predicate.coordinate if isinstance(predicate, ClaimTypeRef) else self.coordinate
        )
        if isinstance(predicate, ClaimTypeRef):
            self._assert_coordinate(coordinate)
        key = (predicate_name, coordinate.git_oid)
        envelope = self._claim_type_envelopes.get(key)
        if envelope is not None:
            self._claim_type_envelopes.move_to_end(key)
            return envelope
        proof = self._get(f"ClaimType:{predicate_name}", "proof", None, coordinate).proof
        assert proof is not None
        envelope = cast(Mapping[str, object], proof["envelope"])
        self._cache_claim_type_envelope(key, envelope)
        return envelope

    def _claim_type_permitted_roles(
        self,
        *,
        predicate_name: str,
        predicate: str | ClaimTypeRef,
        claim_type_definition: ClaimTypeDraft | None,
        staged_claim_types: Mapping[str, ClaimType] | None,
    ) -> tuple[str, ...] | None:
        """The roles the exact ClaimType permits, or None when only the daemon can say.

        A definition this Claim carries, a World ref, or a definition its set
        stages answers without a read.
        Otherwise the accepted ClaimType is read; a predicate that does not
        resolve is left to preflight, whose typed refusal names it.
        """

        if claim_type_definition is not None:
            return tuple(claim_type_definition.definition.permitted_roles)
        # A World ClaimType ref already carries the structure it was read with.
        world_roles = getattr(predicate, "permitted_roles", None)
        if isinstance(predicate, ClaimTypeRef) and isinstance(world_roles, tuple):
            return tuple(str(getattr(role, "value", role)) for role in world_roles)
        staged = (staged_claim_types or {}).get(predicate_name)
        if staged is not None:
            return tuple(staged.permitted_roles)
        try:
            roles = self._accepted_claim_type_envelope(predicate_name, predicate).get(
                "permitted_roles"
            )
        except (CoreError, ValueError):
            return None
        if not isinstance(roles, list | tuple) or not all(isinstance(r, str) for r in roles):
            return None
        return tuple(roles)

    def _claim_type_object_kind(
        self,
        *,
        predicate_name: str,
        predicate: str | ClaimTypeRef,
        claim_type_definition: ClaimTypeDraft | None,
        staged_claim_types: Mapping[str, ClaimType] | None = None,
    ) -> Literal["literal", "subject"]:
        """Resolve the exact ClaimType before interpreting an untyped object.

        Three answers a change set already holds, tried before the accepted
        coordinate is read: the definition this Claim carries as a dependency
        draft, the ref a same-set definition returned, and the definitions the
        same set staged under other names. Only then is there anything to ask
        the daemon, and in a first generation there is no coordinate to ask at.
        """

        if claim_type_definition is not None:
            return claim_value_kind(claim_type_definition.definition.value)
        if isinstance(predicate, PendingClaimTypeRef):
            return claim_value_kind(predicate.value_type)
        staged = (staged_claim_types or {}).get(predicate_name)
        if staged is not None:
            return claim_value_kind(staged.value)
        return claim_value_kind(
            ClaimType.model_validate(
                self._accepted_claim_type_envelope(predicate_name, predicate)
            ).value
        )

    def query_definition(
        self,
        *,
        definition: QueryDefinitionInput,
        vocabulary: Sequence[ClaimTypeRef] = (),
    ) -> QueryDraft:
        """Draft a named read through the shared authoring coordinator.

        No exact pins are needed. Optional World/vocabulary references assert
        that their versions still match the intent base; same-set refs resolve
        after sibling definitions. Both ontology and relationship queries use
        this path, including declarative CLI/MCP inputs.

        Next: ``draft.submit()``; once accepted, ``cx.query(name=..., params={...})`` runs
        it.
        """
        payload = lower_authoring_input(definition)
        assert isinstance(payload, QueryDefinitionAuthoringPayload)
        expectations = []

        def visit(value: object, path: str, ref: ClaimTypeRef) -> None:
            if isinstance(value, dict):
                for key, child in value.items():
                    next_path = f"{path}.{key}"
                    if key == "predicate" and child == ref.address:
                        expectations.append(
                            _expectation(ref, expected=RefKind.CLAIM_TYPE, payload_path=next_path)
                        )
                    else:
                        visit(child, next_path, ref)
            elif isinstance(value, list):
                for index, child in enumerate(value):
                    visit(child, f"{path}[{index}]", ref)

        from cruxible_client.contracts.query.authored import QuerySpecInput

        query_input = definition.query_definition
        if isinstance(query_input, QuerySpecInput) and vocabulary:
            raise ValueError(
                "authored queries resolve vocabulary at the candidate coordinate; "
                "omit vocabulary assertions"
            )
        for ref in vocabulary:
            assert not isinstance(query_input, QuerySpecInput)
            if ref.address not in query_input.referenced_predicates:
                raise ValueError("vocabulary reference is not used by this query")
            visit(definition.query_definition.model_dump(mode="json"), "query_definition", ref)
        return QueryDraft(
            self,
            payload,
            _sorted_expectations(expectations),
            _program_stamp("query_definition", definition.model_dump(mode="json")),
            DiagnosticSourceMap(()),
        )

    def procedure(
        self,
        *,
        definition: ProcedureInput | ProcedureSequence,
    ) -> ProcedureDraft:
        """Author a Procedure from a Sequence or the typed ProcedureSpec input.

        A Sequence builds that same spec (``{kind: procedure, spec}``), the one
        authoring form every surface submits; its preview never runs providers
        or replaces daemon preflight. Each of a Procedure's slots names one
        capability (``{"capability": "name@N"}``) and no provider: a Line binds
        every slot to one exact build and operation when it is accepted.

        Next: ``draft.submit()``, then ``cx.accepted_procedure(name).run(...)`` once
        accepted.
        """

        sites = capture_keyword_sites("procedure", stacklevel=1)
        if isinstance(definition, ProcedureSequence):
            definition = definition.build()
        if not isinstance(definition, ProcedureInput):
            raise TypeError("procedure definition must be a ProcedureInput or a Sequence")
        payload = lower_authoring_input(definition)
        assert isinstance(payload, ProcedureAuthoringPayload)
        return ProcedureDraft(
            self,
            payload,
            (),
            _program_stamp(
                "procedure",
                definition.model_dump(mode="json"),
            ),
            DiagnosticSourceMap(
                entries_for_keywords(
                    builder="procedure",
                    emitted={
                        "definition": (
                            "definition",
                            "generated",
                            "activation_policy",
                            "retire",
                        ),
                    },
                    sites=sites,
                )
            ),
        )

    def sql(
        self,
        query: str,
        params: Sequence[api.SqlParam] = (),
        *,
        limit: int = api.SQL_DEFAULT_LIMIT,
        at: AcceptedCoordinate | GetCoordinate | str | None = None,
        timeout_ms: int = api.SQL_DEFAULT_TIMEOUT_MS,
    ) -> api.SqlReadResponse:
        """Run one bounded, CTE-safe read-only SQL ``SELECT`` over logical projection views.

        Exposed views: ``claims``, ``subjects``, ``claim_types``, ``subject_kinds``,
        ``pins``, ``sources``, ``capture_contracts``, ``citations`` (restricted
        locators redacted unless caller holds ``cruxible_body_read_restricted``),
        and per-kind views ``v_<kind>`` (and non-colliding ``<kind_with_underscores>``).
        """
        at_ref = at.git_oid if isinstance(at, GetCoordinate) else at
        expected = None if isinstance(at_ref, str) else self._read_at(at_ref)
        prepared_at: AcceptedCoordinate | str | None = (
            at_ref
            if isinstance(at_ref, str)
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
        self._observe_read(coordinate, expected=expected)
        return result

    def query(
        self,
        kind: str | None = None,
        *,
        where: Sequence[QueryFilter | Mapping[str, object]] | None = None,
        contains: str | None = None,
        select: Sequence[str] | None = None,
        follow: Sequence[
            QueryFollow
            | Mapping[str, str]
            | tuple[str, str]
            | tuple[str, str, QueryFollowDirection]
        ]
        | None = None,
        order_by: Sequence[str] | None = None,
        limit: int = api.QUERY_DEFAULT_LIMIT,
        cursor: str | None = None,
        spec: QueryDefinitionSpec | None = None,
        name: str | QueryRef | None = None,
        params: Mapping[str, object] | None = None,
        at: AcceptedCoordinate | GetCoordinate | str | None = None,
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
                "kind": kind,
                "where": filters_from_mappings(where or ()),
                "contains": contains,
                "select": tuple(select or ()),
                "follow": [
                    item.model_dump(mode="json", by_alias=True)
                    if isinstance(item, QueryFollow)
                    else dict(item)
                    for item in follows
                ],
                "order_by": tuple(order_by or ()),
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
            at=at.git_oid if isinstance(at, GetCoordinate) else at,
            evaluation_time=evaluation_time,
        )

    def _run_query_request(
        self,
        request: api.QueryRequest,
        *,
        at: AcceptedCoordinate | str | None = None,
        evaluation_time: datetime | str | None = None,
    ) -> QueryResult:
        expected = None if isinstance(at, str) else self._read_at(at)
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
                    at
                    if isinstance(at, str)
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
        self._observe_read(coordinate, expected=expected)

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

    def automation(self, name: str) -> Automation:
        """A handle on one automation Procedure by name for governed succession.

        Next: ``cx.automation(name).succeed(procedure=..., carry_lines=True).preview()``.
        """

        return Automation(self, name)

    def line(self, name: str) -> Line:
        """A handle on one accepted Line by name: enable, disable, run, evaluate, dispatch.

        Next: ``cx.line(name).enable()`` so its Triggers run it, ``.run()`` for one manual
        run now, or ``cx.get(f"Line:{name}")`` for its enablement, Triggers and runs.
        """

        return Line(self, name.removeprefix("Line:"))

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

    def kits(self) -> KitStatus:
        """The kits installed here, their versions, providers and pending adds.

        Adding or removing a kit stays a CLI step: ``cruxible kit add`` reads the
        kit directory or registry, and ``cruxible kit status`` also checks for a
        newer release. Next: ``cx.next()`` names a kit add that waits on review.
        """

        return self._client.kit_status(self._instance_id)

    if TYPE_CHECKING:

        @overload
        def list(
            self,
            model: type[SubjectT],
            *,
            where: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
            limit: int = 100,
            at: AcceptedCoordinate | GetCoordinate | str | None = None,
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
            at: AcceptedCoordinate | GetCoordinate | str | None = None,
            include_retired: bool = False,
            **filters: Any,
        ) -> builtins.list[dict[str, Any]]: ...

    def list(
        self,
        model: type[SubjectT] | str,
        *,
        where: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
        limit: int = 100,
        at: AcceptedCoordinate | GetCoordinate | str | None = None,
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
        if isinstance(model, str):
            return list_kind_rows(
                self,
                model,
                where=merged_where,
                limit=limit,
                at=at,
                include_retired=include_retired,
            )
        return list_subjects(
            self,
            model,
            where=merged_where,
            limit=limit,
            at=at,
            include_retired=include_retired,
        )

    def inbox(self) -> Inbox:
        """The Line inbox: what Lines sent to intelligence, and your dispositions of it.

        Next: ``cx.inbox().list(status="unread")``, then ``.get(item_id)`` and
        ``.ack``, ``.dismiss`` or ``.link`` for each item you judged.
        """

        return Inbox(self)

    def inbox_ack(self, item_id: str) -> api.InboxDispositionResult:
        """Acknowledge one Line inbox item.

        Next: inspect remaining items with ``cx.inbox().list(status="unread")``.
        """
        return self.inbox().ack(item_id)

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
            at: AcceptedCoordinate | GetCoordinate | str | None = None,
        ) -> SubjectT: ...

        @overload
        def get(
            self,
            ref: str | TypedRef,
            subject_id: None = None,
            *,
            detail: GetDetail | Literal["proof-full", "proof_full", "full"] = "summary",
            range: tuple[int, int] | str | None = None,
            field: str | ClaimTypeRef | None = None,
            at: AcceptedCoordinate | GetCoordinate | str | None = None,
        ) -> KnowledgeCard: ...

    def get(
        self,
        ref: str | TypedRef | type[Any],
        subject_id: str | Any | None = None,
        *,
        detail: GetDetail | Literal["proof-full", "proof_full", "full"] = "summary",
        range: tuple[int, int] | str | None = None,
        field: str | ClaimTypeRef | None = None,
        at: AcceptedCoordinate | GetCoordinate | str | None = None,
    ) -> Any:
        """Read one thing by reference, resolved directly by the daemon.

        ``ref`` is a typed ref or any string form an agent sees: ``CLM-…`` or a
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

        if isinstance(ref, type) and issubclass(ref, _SubjectBase):
            if subject_id is None:
                raise TypeError(f"cx.get({ref.__name__}, id) requires a subject id or Ref")
            from cruxible_client.authoring.tx import read_subject

            return read_subject(self, ref, subject_id, at=at)
        if subject_id is not None:
            raise TypeError(
                "cx.get(ref) only takes a second positional subject_id when ref is a Subject class"
            )
        if isinstance(ref, SourceRef):
            return self._source_card(ref)
        coordinate: AcceptedCoordinate | None = None
        at_text: str | None = None
        if isinstance(at, GetCoordinate):
            at_text = at.git_oid
        elif isinstance(at, str):
            at_text = at
        if isinstance(ref, str):
            text = ref
        else:
            coordinate = ref.coordinate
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
        if isinstance(at, AcceptedCoordinate):
            coordinate = at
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
        named = field.address if isinstance(field, ClaimTypeRef) else field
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
        return KnowledgeCard(
            kind,
            identity,
            _get_coordinate(result),
            value,
            result,
            self._display_file_paths() if names_files else None,
            self,
        )

    def _display_file_paths(self) -> Mapping[str, str]:
        """Registered workspace source IDs to local paths, as text names cited files.

        Empty without a workspace or registered workspace sources: text then shows names.
        """

        from cruxible_client.authoring.selectors import catalog_file_paths
        from cruxible_client.authoring.source_file import resolve_workspace_sources

        if self._workspace is None:
            return {}
        resolved = resolve_workspace_sources(
            self._workspace, client=self._client, instance_id=self._instance_id
        )
        if resolved:
            paths = {sid: shown for sid, (shown, _local) in resolved.items()}
            for sid, shown in catalog_file_paths(self._workspace).items():
                paths.setdefault(sid, shown)
            return paths
        return catalog_file_paths(self._workspace)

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
        result = self._client.get(
            self._instance_id,
            request=GetRequest(ref=read.ref, detail=read.detail, at=read.at, surface="sdk"),
        )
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
                request = ClaimReadBatchRequest(
                    at=at, claim_ids=tuple(claim for claim, _preview in selected)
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
                if result.coordinate.git_oid != at or len(result.claims) != len(selected):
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

    def _get_subject(self, ref: str, coordinate: AcceptedCoordinate) -> GetResult:
        """World's indexed Subject lookup, through the SDK-internal batch contract."""

        requested = self._read_at(coordinate)
        batch = self._client.get_batch(
            self._instance_id,
            request=GetBatchRequest(
                refs=(ref,),
                detail="summary",
                at=requested,
                evaluation_time=datetime.fromisoformat(self._evaluation_time()),
                subject_suggestions=False,
            ),
        )
        (result,) = batch.results
        if result.accepted_coordinate != batch.coordinate:
            raise ValueError("the Subject lookup returned inconsistent accepted coordinates")
        self._observe_read(_get_coordinate(result), expected=requested)
        return result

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
        requested = None if at_text is not None else self._read_at(coordinate)
        request = GetRequest(
            ref=ref,
            detail=detail,
            range=window,
            field=field,
            at=at_text if at_text is not None else requested,
            evaluation_time=datetime.fromisoformat(self._evaluation_time()),
            surface="sdk",
            # The SDK pins every read, so it asks for the full coordinate
            # that summary answers otherwise leave out.
            full_coordinate=True,
        )
        result = self._client.get(self._instance_id, request=request)
        self._observe_read(_get_coordinate(result), expected=requested)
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
                assert page.backlinks is not None
                links.extend(page.backlinks.links)
            from cruxible_client.authoring.backlink_sections import observe_get_drift

            # Every assembled section row checked against the workspace, as
            # backlinks() checks its page.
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
                assert page.notes is not None
                notes.extend(page.notes.notes)
                nexts.extend(page.notes.next)
            from cruxible_client.authoring.backlink_sections import observe_get_drift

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
            )
        elif isinstance(result.card, GetSubjectCard) and result.card.notes:
            from cruxible_client.authoring.backlink_sections import observe_get_drift

            # A card's note pointers say whether each section moved, as backlinks do.
            result = observe_get_drift(
                result,
                self._workspace,
                client=self._client,
                instance_id=self._instance_id,
            )
        return result

    def _source_card(self, ref: SourceRef) -> KnowledgeCard:
        """A registered Source (from the governed ledger) or legacy catalog file."""

        from cruxible_client.contracts.workspace_layout import workspace_path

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
        if entry is not None and entry.document_id is not None:
            result = self._get(f"Document:{entry.document_id}", "summary", None, ref.coordinate)
            return KnowledgeCard(
                RefKind.SOURCE,
                ref.address,
                _get_coordinate(result),
                result.card if result.card is not None else result.proof,
                result,
            )
        if entry is not None and is_legacy_catalog:
            return KnowledgeCard(
                RefKind.SOURCE, ref.address, ref.coordinate, entry.model_dump(mode="json")
            )
        try:
            result = self._get(f"Source:{ref.address}", "summary", None, ref.coordinate)
            return KnowledgeCard(
                RefKind.SOURCE,
                ref.address,
                _get_coordinate(result),
                result.card if result.card is not None else result.proof,
                result,
            )
        except Exception:  # noqa: BLE001 - fall back to local files.yaml entry when absent
            if entry is not None:
                return KnowledgeCard(
                    RefKind.SOURCE, ref.address, ref.coordinate, entry.model_dump(mode="json")
                )
            raise

    def orient(
        self,
        *,
        kind: str | None = None,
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
        result = self._client.orient(
            self._instance_id,
            kind=kind,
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
            expected=requested if cursor is None else None,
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
        claim: ClaimRef | SlotRef | str,
        *,
        stance: ClaimStance,
        signer: ClaimAttestationSigner,
        because: str | None = None,
        evidence: Evidence | None = None,
        valid_until: datetime | None = None,
    ) -> ClaimAttestationAppendResult:
        """Sign that the caller examined the current exact Claim and append it once.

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

        from cruxible_client.authoring.attestations import attest_claim

        if isinstance(claim, ClaimRef):
            identity = claim.address
        elif isinstance(claim, SlotRef):
            if claim.subject is None:
                raise ValueError("SlotRef passed to attest must name a subject")
            subject_str = claim.subject if isinstance(claim.subject, str) else str(claim.subject)
            identity = f"{subject_str}#{claim.field}"
        else:
            identity = claim
        return attest_claim(
            self._client,
            self._instance_id,
            claim_id=identity,
            stance=stance,
            signer=signer,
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

    def next(self, *, expiring_within: Duration | None = None) -> NextPage:
        """Read the whole queue of work that needs this caller.

        The queue covers accepted state and this workspace. Every page is read, pinned to
        the first page's instant, coordinate and attestation head; ``expiring_within`` says
        how far ahead expiring evidence counts (default seven days, as ``cruxible next``).
        Each item names its ``reason``, the thing it is about and its ``repair``, rendered
        as an SDK call this caller can run
        (``repair_requires`` names what a withheld one needs). ``page.status`` reports the
        environment: the floor, the ledger mirror, providers, Line dispatch. Next: run an
        item's ``repair.command``, or ``cx.get(item.subject_identity)`` to look first.
        """

        if expiring_within is None:
            expiring_within = Duration.days(count=7)
        requested_coordinate = self._read_at()
        access_profile = self._access_profile.model_dump()
        from cruxible_client.authoring import workspace as _ws_mod

        workspace_observation = (
            None
            if observe_next_workspace is _ws_mod.observe_next_workspace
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
        )
        evaluation_time = self._evaluation_time()

        def page(cursor: str | None) -> api.NextResult:
            return self._client.next(
                self._instance_id,
                evaluation_time=evaluation_time,
                access_profile=access_profile,
                at=scanned_coordinate or requested_coordinate,
                expiring_within=expiring_within.model_dump(),
                workspace_observation=observation,
                limit=api.NEXT_MAX_LIMIT,
                cursor=cursor,
                # Repairs render as SDK calls, not CLI commands.
                caller_surface="sdk",
            )

        # A NextPage is the whole queue. Each cursor pins its first page's
        # instant, coordinate and head, so every later page reads that queue.
        result = page(None)
        items = list(result.items)
        while result.next_cursor is not None:
            result = page(result.next_cursor)
            items.extend(result.items)
        self._observe_read(
            _coordinate(result.coordinate), expected=scanned_coordinate or requested_coordinate
        )
        return NextPage(
            coordinate=_coordinate(result.coordinate),
            evaluation_time=result.evaluation_time,
            items=tuple(items),
            result_digest=result.result_digest,
            observed_domains=tuple(result.observed_domains),
            unobserved_domains=tuple(result.unobserved_domains),
            status=result.status,
            attestation_head_digest=result.attestation_head_digest,
            # The same workspace this request observed, read here, never in str().
            unobserved=tuple(
                next_unobserved_reasons(result.unobserved_domains, self._workspace_root)
            ),
        )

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

        result = self._client.since(
            self._instance_id,
            generation=generation,
            access_profile=self._access_profile.model_dump(),
            at=self._read_at(),
            max_rows=max_rows,
            max_bytes=max_bytes,
            cursor=cursor,
        )
        self._observe_read(_coordinate(result.coordinate), expected=self._read_at())
        return result

    def duplicates(
        self, kind: str, *, limit: int | None = None, cursor: str | None = None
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

        return self._client.duplicates(self._instance_id, kind=kind, limit=limit, cursor=cursor)

    def audit(
        self,
        *,
        claim_type_identities: tuple[str, ...] = (),
        subject_kinds: tuple[str, ...] = (),
        max_rows: int = 100,
        max_bytes: int = 65_536,
        cursor: api.AuditCursor | Mapping[str, object] | None = None,
    ) -> api.AuditResult:
        """Rank visible Claim verification work without changing governed state.

        Next: ``cx.get(row's Claim ID, detail="evidence")``, then ``cx.attest(...)`` once
        examined.
        """

        result = self._client.audit(
            self._instance_id,
            evaluation_time=self._evaluation_time(),
            access_profile=self._access_profile.model_dump(),
            at=self._read_at(),
            claim_type_identities=claim_type_identities,
            subject_kinds=subject_kinds,
            max_rows=max_rows,
            max_bytes=max_bytes,
            cursor=cursor,
        )
        self._observe_read(_coordinate(result.coordinate), expected=self._read_at())
        return result

    def _assert_coordinate(self, coordinate: AcceptedCoordinate) -> None:
        if coordinate != self.coordinate:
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

        return sync_projection_blocks(
            self._playbill._client,
            self._playbill._instance_id,
            workspace=self._playbill._workspace_root,
            paths=paths,
            all_files=all,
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
        return sync_projection_blocks(
            self._playbill._client,
            self._playbill._instance_id,
            workspace=self._playbill._workspace_root,
            check=dry_run,
            detach_paths=paths,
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

        file_id = _address(file_id, RefKind.SOURCE)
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
        return cx._client.enable_line(cx._instance_id, self.name, dry_run=dry_run, at=at)

    def disable(self, *, dry_run: bool | None = None, at: str | None = None) -> api.LineEnablement:
        """Stop the Line admitting work on its own; admitted runs are not cancelled.

        A Line whose enablement already stopped returns ``outcome="already_disabled"``.
        ``dry_run=True`` previews it (``would_disable``); ``at`` pins the commit.

        Next: ``line.enable()`` to resume it.
        """
        cx = self._playbill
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

    def renew_mandate(
        self,
        mandate_name: str,
        *,
        preserve_scope: bool = True,
        expires: str | timedelta | datetime | None = None,
        expires_at: str | datetime | None = None,
        valid_from: str | datetime | None = None,
        grants: Literal["propose", "settle"] | None = None,
        scope: Sequence[MandateScopeAuthoring | Mapping[str, Any]] | None = None,
        subject_creation: Sequence[str] | None = None,
        subjects: Literal["expected"] | None = None,
        suspended: bool | None = None,
        rationale: str | None = None,
    ) -> MandateRenewalDraft:
        """Build a scope-preserving same-name in-place Mandate renewal candidate for this Line.

        Pass ``grants="settle", scope=...`` to authorize ClaimType changes on a
        propose Mandate without a previous settle scope.
        Requires an explicit ``expires=`` (ISO/short duration or ``timedelta``) or
        ``expires_at=`` (UTC ``datetime``); no default duration or previous-span copy
        is applied. Previews changed duration, exact Line digest, settle -> propose
        demotions (restoring settled scope from the immediately demoted predecessor when
        ``preserve_scope=True``), and affected Triggers without manual microsecond
        ``valid_from`` JSON patching. Independent approval remains enforced by
        governance policy.

        Next: ``renewal.preview()`` then ``renewal.submit(accept="never")``.
        """

        return MandateRenewalDraft(
            self._playbill,
            line_name=self.name,
            mandate_name=mandate_name,
            preserve_scope=preserve_scope,
            expires=expires,
            expires_at=expires_at,
            valid_from=valid_from,
            grants=grants,
            scope=scope,
            subject_creation=subject_creation,
            subjects=subjects,
            suspended=suspended,
            rationale=rationale,
        )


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

    def ack(self, item_id: str) -> api.InboxDispositionResult:
        """Acknowledge an item: seen, and owed nothing further. Next: ``inbox.list()``."""
        cx = self._playbill
        return cx._client.ack_inbox_item(cx._instance_id, item_id)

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
        self._playbill._observe_read(_coordinate(result.coordinate), expected=requested)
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

        if at is not None and self._coordinate is not None and at != self._coordinate:
            raise ValueError("run coordinate differs from the pinned Procedure")
        if at is not None:
            self._coordinate = at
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
            at=self._playbill._read_at(at or self._coordinate),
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
        self._playbill._observe_read(result.observation_coordinate, expected=requested)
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
        self._playbill._observe_read(result.observation_coordinate, expected=requested)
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
    "AffectedLineSummary",
    "AffectedMandateSummary",
    "AffectedTriggerSummary",
    "Automation",
    "AutomationSuccessionDraft",
    "AutomationSuccessionPreview",
    "ChangeSetDraft",
    "ClaimDraft",
    "ClaimTypeDraft",
    "ClaimTypeProposal",
    "DraftPreview",
    "FilePipelineInput",
    "Intent",
    "KnowledgeCard",
    "Line",
    "MandateDemotionInfo",
    "MandateRenewalDraft",
    "MandateRenewalPreview",
    "MeasurementBatch",
    "MeasurementOutcome",
    "NextPage",
    "Cruxible",
    "PipelineDraft",
    "PipelineError",
    "PipelinePlan",
    "PipelinePreview",
    "PipelineRefusalSpec",
    "PipelineStalePreviewError",
    "PipelineTarget",
    "Prediction",
    "PredictionSettlement",
    "Procedure",
    "ProcedureDraft",
    "ProcedureRun",
    "Proposal",
    "QueryDraft",
    "SDK_CONTRACT_SNAPSHOT_DIGEST",
    "SourcePipelineInput",
    "StatePipelineInput",
    "SubjectCreationDraft",
    "SubjectDraft",
    "carry",
    "re_author",
    "rescind",
    "retire",
]
