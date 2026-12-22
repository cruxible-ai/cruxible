"""Deterministic repair queue derived from one accepted Cruxible coordinate."""

from __future__ import annotations

import base64
import json
import os
import stat
from collections import Counter, OrderedDict, defaultdict
from collections.abc import Callable, Iterable, Mapping, MutableMapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from datetime import datetime, timedelta
from threading import RLock
from typing import TYPE_CHECKING, Annotated, Any, Literal, TypeAlias, cast

if TYPE_CHECKING:
    from cruxible_core.consumers.next.facts import CitationRequest, ReadHeads, ServedRows
    from cruxible_core.documents.workspace_file import WorkspaceFileReader

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from cruxible_client.contracts import (
    NEXT_DEFAULT_LIMIT,
    NEXT_MAX_LIMIT,
    NextReason,
    NextRepairGate,
    NextRepairOperand,
    NextRepairOperation,
    NextSeverity,
    ProviderLaneStatus,
    WorkLease,
)
from cruxible_client.contracts.accepted_attestations import AcceptedClaimAttestationEvidence
from cruxible_client.contracts.artifacts import parse_artifact_identity
from cruxible_client.contracts.authoring.inputs import LineInput
from cruxible_client.contracts.authoring.models import BlockSyncReadRequest
from cruxible_client.contracts.canonical import (
    CanonicalValue,
    Sha256Value,
    canonical_bytes,
    normalize_canonical,
    typed_digest,
)
from cruxible_client.contracts.captures import (
    COORDINATOR_SELF_SOURCE_CONTRACT_ID,
    DIRECT_SELF_ASSERTED_CONTRACT_ID,
    FOREIGN_SOURCE_COORDINATE_TYPE,
    SNAPSHOT_SOURCE_COORDINATE_TYPE,
    CanonicalDuration,
    observed_content,
    parse_capture_envelope,
)
from cruxible_client.contracts.claim_attestation_store import (
    ClaimAttestationEvent,
    ClaimAttestationEventPayload,
)
from cruxible_client.contracts.claim_attestations import (
    ClaimAttestation,
    ClaimAttestationStatement,
)
from cruxible_client.contracts.claim_types import (
    ClaimType,
    claim_type_digest,
    claim_type_path,
    effective_evidence_requirement,
    parse_claim_type,
)
from cruxible_client.contracts.claim_verdicts import (
    ClaimVerdictResult,
    EvidenceFreshnessExpiration,
)
from cruxible_client.contracts.claims import (
    ClaimArtifact,
    ClaimLawEvidence,
    LiteralClaimObject,
    SubjectClaimObject,
    _is_claim_type_rederivation,
    _statement_with_claim_type_digest,
    claim_artifact_digest,
    claim_citation_references,
    claim_path,
    claim_statement_digest,
    parse_claim,
)
from cruxible_client.contracts.codes import CurrentCode, normalize_code
from cruxible_client.contracts.declared_blocks import (
    MAX_PROJECTION_CARDS_PER_SOURCE,
    PresentationPolicyAny,
    PresentationPolicyNote,
    PresentationPolicyV1,
    ProjectionClaimBacking,
    ProjectionCoverageObservation,
    ProjectionMarkerSummary,
    upgrade_presentation_policy,
)
from cruxible_client.contracts.documents import document_path, parse_document
from cruxible_client.contracts.errors import CruxibleError, ProposalIntegrityError
from cruxible_client.contracts.primitives import canonical_json
from cruxible_client.contracts.principals import AuthoringRefusal
from cruxible_client.contracts.procedure_mandates import ProcedureMandate
from cruxible_client.contracts.procedures.line_specs import (
    LineBudgetsInput,
    LineSpec,
    line_spec_path,
    parse_line_spec,
)
from cruxible_client.contracts.public_names import public_name
from cruxible_client.contracts.refusal_receipts import PriorRefusalCoverage
from cruxible_client.contracts.repair_spelling import CLI_ONLY_OPERATIONS
from cruxible_client.contracts.repair_spelling import (
    next_repair_command as _repair_command,
)
from cruxible_client.contracts.semantic import SemanticAddress
from cruxible_client.contracts.snapshot_selectors import evaluate_snapshot_selector_drift
from cruxible_client.contracts.source_references import ExternalSourceReference
from cruxible_client.contracts.sources import (
    SOURCE_ID_PATTERN,
    SOURCE_ID_RE,
    RemoteSourceSpec,
    SnapshotSourceSpec,
    SourceRegistration,
    WorkspaceSourceSpec,
)
from cruxible_client.contracts.temporal import ensure_utc, format_datetime, parse_datetime
from cruxible_client.contracts.triggers import INTERNAL_ACTIONS
from cruxible_client.contracts.validation_messages import validation_summary
from cruxible_client.contracts.workspace_layout import VOCABULARY_FILE_PATH
from cruxible_core.authoring.registrations import (
    _declaration_root,
    source_projection_blocks,
)
from cruxible_core.claims.claim_slots import classify_claim_slot
from cruxible_core.compiler.compiler import compiler_revision_label, current_compiler_coordinate
from cruxible_core.consumers.protocol import ConsumerHealth
from cruxible_core.coverage.contracts import (
    CitationWindowObservation,
    CoverageAccessProfile,
    CoverageCommitmentScanProof,
    LogicalSourceIdentity,
)
from cruxible_core.coverage.indexes import (
    WorkingOccurrence,
)
from cruxible_core.exhaust.line_dispatch import LineDispatchStore, dispatch_root
from cruxible_core.indexes.projection import AcceptedCoordinate, AcceptedProjectionCoordinate
from cruxible_core.indexes.typed_state import LIVE_SELECTED_SLOT_CLAIMS_SQL, utc_microseconds
from cruxible_core.query.backends import claim_row_visibility
from cruxible_core.query.impact import (
    SOURCE_CONTRADICTED,
    SOURCE_SUPERSEDED,
    DependencyImpactRequestV1,
    DependentImpactV1,
    build_dependency_impact,
)
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.service.authoring.projection_sync import (
    PROJECTION_VISIBILITY_POLICY,
    ProjectionCheckContext,
)
from cruxible_core.service.claims.claims import (
    CaptureAdmissionAccountV1,
    _claim_admission_accounts,
    _claim_from_view,
    _claim_law_evidence,
    _claim_law_evidence_by_artifact_index,
    service_list_playbill_claims,
)
from cruxible_core.service.discovery.claim_status import claim_resolution_statuses
from cruxible_core.service.discovery.query import (
    _AcceptedQueryFactsRead,
    build_accepted_query_facts,
    verify_retired_claim_adjudication,
)
from cruxible_core.service.discovery.source_reads import (
    list_registered_sources,
    sources_by_ids,
)
from cruxible_core.service.evidence.evidence import (
    ClaimVerdictReadContext,
    accepted_claim_attestations,
    service_evaluate_playbill_claim_verdict,
)
from cruxible_core.service.proposals.proposals import (
    ProposalAwaitingActivation,
    ProposalAwaitingApproval,
    StaleProposal,
    caller_proposal_work,
    proposals_awaiting_activation,
    proposals_awaiting_approval,
    stale_proposals_awaiting_approval,
    stale_unreadmitted_proposals,
)
from cruxible_core.service.proposals.publications import (
    ProjectionBlockRegistration,
    registered_projection_blocks,
)
from cruxible_core.storage.capture_metadata import capture_envelope
from cruxible_core.storage.cas import BodyAccessContext
from cruxible_core.storage.read_positions import read_body

_SOURCE_ID_RE = SOURCE_ID_RE
NEXT_ITEM_ID_DOMAIN = "playbill-next-item-v1"
NEXT_RESULT_V2_DIGEST_DOMAIN = "playbill-next-result-v2"
DEFAULT_EXPIRING_WITHIN_MICROSECONDS = 604_800_000_000
MAX_DEPENDENCY_LINEAGE_NODES = 4096

NextDomain = Literal[
    "accepted_state",
    "workspace_floor",
    "workspace_sources",
    "workspace_projections",
]
CitationLineageNote = Literal[
    "predecessor_lineage_limit_exceeded",
    "predecessor_unresolved",
]

# A citation reads unobserved for one of two kinds of reason. Either the
# citation itself is no longer where the source says it is - a finding about
# that citation, repaired one citation at a time - or the source's own coverage
# scan never produced the evidence the gate consults, in which case every
# citation to that source reads unobserved whatever the citation says and the
# repair is to the scan, not to any citation.
#
# These are the notes an observation raises for the second kind: the span never
# arrived, or arrived reporting itself less than complete, or a per-source count
# cap discarded a whole class of its evidence. Anything else - an individual
# proof, window, card or occurrence the observation dropped - is not
# source-wide and is deliberately absent, because collapsing on it would put a
# cause in the served row that the row cannot prove.
_COVERAGE_SOURCE_SCAN_DEFECT_NOTES = frozenset(
    {
        # the span never arrived, or does not answer this read
        "coverage_access_mismatch",
        "coverage_coordinate_mismatch",
        "coverage_result_version_unsupported",
        "coverage_span_ambiguous",
        "coverage_span_missing",
        # the span arrived reporting itself less than complete
        "coverage_denied",
        "coverage_partial",
        "coverage_stale",
        "coverage_unavailable",
        # a per-source count cap discarded a whole class of the evidence
        "coverage_card_limit_exceeded",
        "coverage_proof_limit_exceeded",
        "coverage_window_limit_exceeded",
    }
)
_SEVERITY_RANK: dict[NextSeverity, int] = {"blocking": 0, "repair": 1, "warning": 2, "setup": 3}
_ALL_DOMAINS: tuple[NextDomain, ...] = (
    "accepted_state",
    "workspace_floor",
    "workspace_sources",
    "workspace_projections",
)


class _StrictNextModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class NextError(CruxibleError):
    code = "cruxible.next.refused"

    @property
    def error_code(self) -> str:
        return self.code


class NextAccessProfileInvalid(NextError):
    code = "cruxible.next.access_profile_invalid"


class NextWorkspaceObservationInvalid(NextError):
    code = "cruxible.next.workspace_observation_invalid"


class NextCoordinateNotAccepted(NextError):
    code = "cruxible.next.coordinate_not_accepted"


class NextAcceptedStateInvalid(NextError):
    code = "cruxible.next.accepted_state_invalid"


class NextCursorMismatch(NextError):
    """A page cursor that does not continue the queue this request reads."""

    code = "cruxible.next.cursor_mismatch"


class NextDriftObservation(_StrictNextModel):
    citation_id: str
    expected_commitment_digest: str
    observed_commitment_digest: str

    @field_validator("citation_id", "expected_commitment_digest", "observed_commitment_digest")
    @classmethod
    def _digest(cls, value: str) -> str:
        Sha256Value.from_tagged(value)
        return value


class NextSourceObservation(_StrictNextModel):
    tag: Literal["playbill-next-source-observation-v4"] = "playbill-next-source-observation-v4"
    source_id: str = Field(pattern=SOURCE_ID_PATTERN)
    document_id: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_.-]{0,255}$")
    observed_source_digest: str
    byte_length: int = Field(ge=0)
    marker_summaries: tuple[ProjectionMarkerSummary, ...] = Field()
    occurrences: tuple[WorkingOccurrence, ...] = Field(max_length=MAX_PROJECTION_CARDS_PER_SOURCE)
    commitment_scan_proofs: tuple[CoverageCommitmentScanProof, ...] = Field(
        max_length=MAX_PROJECTION_CARDS_PER_SOURCE
    )
    citation_window_observations: tuple[CitationWindowObservation, ...] = Field(
        max_length=MAX_PROJECTION_CARDS_PER_SOURCE
    )
    scan_notes: tuple[str, ...]
    marker_notes: tuple[str, ...]
    unchanged: bool = Field(default=False, exclude_if=lambda value: not value)

    @field_validator("observed_source_digest")
    @classmethod
    def _digest(cls, value: str) -> str:
        Sha256Value.from_tagged(value)
        return value

    @field_validator("scan_notes", "marker_notes")
    @classmethod
    def _notes(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if value != tuple(sorted(set(value), key=lambda item: item.encode("utf-8"))):
            raise ValueError("next observation notes must be sorted and unique")
        return value

    @model_validator(mode="after")
    def _source_shape(self) -> "NextSourceObservation":
        if self.unchanged and (
            self.occurrences or self.commitment_scan_proofs or self.citation_window_observations
        ):
            raise ValueError(
                "an unchanged source observation cannot carry occurrences, proofs, or windows"
            )
        expected_source = LogicalSourceIdentity(plane="external", identity=self.source_id)
        marker_ids = tuple(marker.stamp.block_id for marker in self.marker_summaries)
        if marker_ids != tuple(sorted(set(marker_ids), key=lambda item: item.encode("utf-8"))):
            raise ValueError("next marker summaries must be sorted and unique by block ID")
        previous_end = -1
        for marker in sorted(self.marker_summaries, key=lambda item: item.start_byte):
            if marker.stamp.source_id != self.source_id:
                raise ValueError("next marker summary names a different logical source")
            if marker.start_byte < previous_end or marker.end_byte > self.byte_length:
                raise ValueError("next marker summary windows overlap or escape the source")
            previous_end = marker.end_byte

        occurrence_keys = tuple(item.sort_key for item in self.occurrences)
        if occurrence_keys != tuple(sorted(set(occurrence_keys))):
            raise ValueError("next source occurrences must be sorted and unique")
        proof_keys = tuple(item.sort_key for item in self.commitment_scan_proofs)
        if proof_keys != tuple(sorted(set(proof_keys))):
            raise ValueError("next source scan proofs must be sorted and unique")
        proof_identities = {
            (item.source.sort_key, item.commitment_digest, item.byte_length)
            for item in self.commitment_scan_proofs
        }
        for proof in self.commitment_scan_proofs:
            if proof.source != expected_source:
                raise ValueError("next source scan proof names a different logical source")
        for occurrence in self.occurrences:
            if occurrence.source != expected_source:
                raise ValueError("next occurrence names a different logical source")
            if occurrence.line_overlay.end_byte > self.byte_length:
                raise ValueError("next occurrence presentation window escapes the source")
            if (
                occurrence.source.sort_key,
                occurrence.observed_commitment_digest,
                occurrence.byte_length,
            ) not in proof_identities:
                raise ValueError("every next occurrence requires its exact local scan proof")

        window_keys = tuple(
            (
                item.source.sort_key,
                item.citation_id.encode("ascii"),
                item.original_start,
                item.original_end,
            )
            for item in self.citation_window_observations
        )
        if window_keys != tuple(sorted(set(window_keys))):
            raise ValueError("next citation windows must be sorted and unique")
        for window in self.citation_window_observations:
            if window.source != expected_source:
                raise ValueError("next citation window names a different logical source")
            if window.addressable and window.original_end > self.byte_length:
                raise ValueError("addressable next citation window escapes the source")
        return self


class NextMissingBinding(_StrictNextModel):
    """A catalog entry binding a workspace file that does not exist."""

    tag: Literal["playbill-next-missing-binding-v1"] = "playbill-next-missing-binding-v1"
    source_id: str = Field(pattern=SOURCE_ID_PATTERN)
    document_id: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_.-]{0,255}$")
    locator: str = Field(min_length=1, max_length=4096)


class NextVocabularyFileObservation(_StrictNextModel):
    """The workspace's vocabulary file: the generation its ``based_on`` header names.

    ``git_oid`` is None when the file exists but its header cannot be read.
    """

    tag: Literal["playbill-next-vocabulary-file-v1"] = "playbill-next-vocabulary-file-v1"
    git_oid: str | None = Field(default=None, pattern=r"^[0-9a-f]{40}([0-9a-f]{24})?$")


class NextWorkspaceObservation(_StrictNextModel):
    tag: Literal["playbill-next-workspace-observation-v1"] = (
        "playbill-next-workspace-observation-v1"
    )
    floor_status: Literal["not_configured", "missing", "current", "stale", "invalid"] | None = None
    installed_coordinate: AcceptedCoordinate | None = None
    drift_observations: tuple[NextDriftObservation, ...] | None = None
    source_observations: tuple[NextSourceObservation, ...] | None = None
    presentation_policy: PresentationPolicyAny | None = None
    presentation_policy_notes: tuple[PresentationPolicyNote, ...] = ()
    projection_coverage: ProjectionCoverageObservation | None = None
    # Catalog entries whose bound workspace file is missing; each is a repair row.
    missing_bindings: tuple[NextMissingBinding, ...] = ()
    # The vocabulary file's export baseline; absent when the workspace has none.
    vocabulary_file: NextVocabularyFileObservation | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # Workspace roots locally attached and scanned by this caller (e.g. ("default",)).
    # Absent for legacy callers that do not declare root coverage.
    observed_roots: tuple[str, ...] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # Explicit workspace source ID scope scanned by this caller (e.g. from
    # ``only_source_ids`` on repin/settlement checks). When set, workspace-source
    # checks evaluate only these source IDs and summarize omitted unrequested
    # cited workspace sources on ``status`` instead of emitting per-source
    # ``citation_source_unobserved`` rows. Absent on unscoped reads (fail-closed
    # default: every cited workspace source is checked).
    observed_source_ids: tuple[str, ...] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # Single-use server-issued coverage observation receipt proving this observation
    # came from a fresh coverage scan at the current accepted head.
    observation_receipt: str | None = Field(default=None, exclude_if=lambda value: value is None)

    @field_validator("observed_roots")
    @classmethod
    def _observed_roots(cls, value: tuple[str, ...] | None) -> tuple[str, ...] | None:
        if value is None:
            return None
        if value != tuple(sorted(set(value), key=lambda item: item.encode("utf-8"))):
            raise ValueError("next observed_roots must be sorted and unique")
        for root in value:
            if not root or len(root) > 64:
                raise ValueError("next observed_roots entries must be non-empty root names")
        return value

    @field_validator("observed_source_ids")
    @classmethod
    def _observed_source_ids(cls, value: tuple[str, ...] | None) -> tuple[str, ...] | None:
        if value is None:
            return None
        if value != tuple(sorted(set(value), key=lambda item: item.encode("utf-8"))):
            raise ValueError("next observed_source_ids must be sorted and unique")
        for source_id in value:
            if _SOURCE_ID_RE.fullmatch(source_id) is None:
                raise ValueError(f"next observed_source_ids entry is invalid: {source_id!r}")
        return value

    @field_validator("missing_bindings")
    @classmethod
    def _missing(cls, value: tuple[NextMissingBinding, ...]) -> tuple[NextMissingBinding, ...]:
        ids = tuple(item.source_id for item in value)
        if ids != tuple(sorted(set(ids), key=lambda item: item.encode("utf-8"))):
            raise ValueError("next missing bindings must be sorted and unique by source_id")
        return value

    @field_validator("drift_observations")
    @classmethod
    def _drift(
        cls,
        value: tuple[NextDriftObservation, ...] | None,
    ) -> tuple[NextDriftObservation, ...] | None:
        if value is None:
            return None
        ids = tuple(item.citation_id for item in value)
        if ids != tuple(sorted(set(ids), key=lambda item: item.encode("ascii"))):
            raise ValueError("next drift observations must be sorted and unique by citation_id")
        return value

    @field_validator("source_observations")
    @classmethod
    def _sources(
        cls,
        value: tuple[NextSourceObservation, ...] | None,
    ) -> tuple[NextSourceObservation, ...] | None:
        if value is None:
            return None
        ids = tuple(item.source_id for item in value)
        if ids != tuple(sorted(set(ids), key=lambda item: item.encode("utf-8"))):
            raise ValueError("next source observations must be sorted and unique by source_id")
        return value

    @model_validator(mode="after")
    def _floor_shape(self) -> "NextWorkspaceObservation":
        if self.floor_status == "current" and self.installed_coordinate is None:
            raise ValueError("a current floor observation requires its installed coordinate")
        if self.observed_source_ids is not None:
            if self.drift_observations is not None:
                raise ValueError(
                    "next observed_source_ids cannot be combined with drift_observations"
                )
            if self.source_observations is not None:
                allowed = frozenset(self.observed_source_ids)
                if any(item.source_id not in allowed for item in self.source_observations):
                    raise ValueError(
                        "next source_observations entries must be included in observed_source_ids"
                    )
        return self


class NextRequest(_StrictNextModel):
    tag: Literal["playbill-next-request-v2"] = "playbill-next-request-v2"
    ref: str | None = Field(default=None, exclude_if=lambda value: value is None)
    at: AcceptedCoordinate | None = None
    evaluation_time: datetime
    access_profile: CoverageAccessProfile
    expiring_within: CanonicalDuration = CanonicalDuration(
        microseconds=DEFAULT_EXPIRING_WITHIN_MICROSECONDS
    )
    workspace_observation: NextWorkspaceObservation | None = None
    # The result_digest of a queue this caller has already seen. A digest this
    # process still remembers yields only the rows that are new since it; one it
    # does not -- a restart, an eviction, a digest from elsewhere -- yields the
    # whole queue, which is always a correct answer to "what is outstanding".
    include_claimed: bool = Field(default=False, exclude_if=lambda value: not value)
    since_result_digest: str | None = None
    # One page of the answer. A cursor continues the answer its first page
    # began: it carries that page's evaluation instant, coordinate, attestation
    # head and delta base, which supersede the request's own, so a caller whose
    # clock or head has moved still reads the same queue -- or is refused.
    limit: int = Field(default=NEXT_DEFAULT_LIMIT, ge=1, le=NEXT_MAX_LIMIT)
    cursor: str | None = Field(default=None, max_length=2048)
    # Who reads the queue, so each repair is one this caller can run: the
    # surface picks the syntax a repair renders in (a CLI command, or an MCP
    # tool call), and an MCP caller lists the tools its session advertises, so
    # a row whose repair is a tool it lacks keeps its place with the repair
    # withheld and `repair_requires` naming what running it needs.
    # Absent, rows render as CLI commands.
    caller_surface: Literal["cli", "mcp", "sdk"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    caller_tools: tuple[str, ...] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    at_attestation_head_digest: str | None = None
    full_ids: bool = Field(default=False, exclude_if=lambda value: not value)

    @field_validator("evaluation_time")
    @classmethod
    def _time(cls, value: datetime) -> datetime:
        return ensure_utc(value)

    @field_validator("at_attestation_head_digest")
    @classmethod
    def _attestation_head(cls, value: str | None) -> str | None:
        if value is not None:
            Sha256Value.from_tagged(value)
        return value


def validate_playbill_next_request(
    value: NextRequest | Mapping[str, object],
) -> NextRequest:
    if isinstance(value, NextRequest):
        return value
    try:
        return NextRequest.model_validate(value)
    except ValidationError as exc:
        roots = {str(item["loc"][0]) for item in exc.errors() if item["loc"]}
        if "access_profile" in roots:
            error: type[NextError] = NextAccessProfileInvalid
        elif "workspace_observation" in roots:
            error = NextWorkspaceObservationInvalid
        elif "cursor" in roots:
            error = NextCursorMismatch
        else:
            error = NextAcceptedStateInvalid
        raise error(f"{error.code}: {validation_summary(exc)}") from exc


class PlaybillNextRepairV1(_StrictNextModel):
    operation: Annotated[NextRepairOperation, CurrentCode]
    target: str
    required_change: str
    arguments: object = Field(default_factory=dict)
    # Runnable operations are dotted CLI paths whose arguments are their options.
    # Their command is composed from the digested fields beside it, so it stays
    # deterministic inside the item_id and result_digest preimages. Hand edits
    # instead carry a target and required change and never claim a command.
    command: str | None = None
    # Other repairs for the same row when the agent judges which applies; absent
    # (and out of the item_id preimage) on a row with one repair.
    alternatives: tuple[PlaybillNextRepairV1, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )
    # Operands only the caller holds -- why (``because``), the new text
    # (``file``), a fresh observation (``capture``) -- that the command shows as
    # placeholders (TEXT, FILE#ANCHOR, CAP) to replace. Absent (and out of the
    # item_id preimage) when the command names every operand.
    operands_to_add: tuple[NextRepairOperand, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )

    @field_validator("alternatives")
    @classmethod
    def _flat_alternatives(
        cls, value: tuple[PlaybillNextRepairV1, ...]
    ) -> tuple[PlaybillNextRepairV1, ...]:
        if any(item.alternatives for item in value):
            raise ValueError("a repair alternative carries no alternatives of its own")
        return value

    @field_validator("arguments", mode="before")
    @classmethod
    def _arguments(cls, value: object) -> CanonicalValue:
        return normalize_canonical(value)

    @model_validator(mode="after")
    def _hand_edit_shape(self) -> "PlaybillNextRepairV1":
        if self.operation == "hand_edit":
            if not self.target.strip() or not self.required_change.strip():
                raise ValueError("hand-edit repairs require a target and required change")
            if self.command is not None:
                raise ValueError("hand-edit repairs cannot claim a runnable command")
        return self


#: The permission tiers a repair can need, by name (``PermissionMode`` lowercased).
NextRepairTier: TypeAlias = Literal["read_only", "governed_write", "graph_write", "admin"]
_TIER_BY_RUNG: tuple[NextRepairTier, ...] = ("read_only", "governed_write", "graph_write", "admin")


class PlaybillNextRepairRequirementV1(_StrictNextModel):
    """What running a withheld repair needs that this caller does not have.

    A row whose repair this caller cannot run stays in the queue: the work is
    real whoever reads it. Only the repair is withheld, and this says why --
    the permission ``tier`` the repair's ``tool`` runs at, and/or the MCP tool
    ``profile`` that advertises it (``full`` advertises every tool; the CLI
    runs every repair a tier allows). ``authoring`` is a caller that cannot
    author on this instance at all -- an unbound credential, a principal that
    is not configured, registered or active, or a decommissioned instance --
    and ``authoring_refusal`` carries whoami's code, detail and repair.
    """

    tag: Literal["playbill-next-repair-requirement-v1"] = "playbill-next-repair-requirement-v1"
    operation: Annotated[NextRepairOperation, CurrentCode]
    tool: str
    tier: NextRepairTier
    profile: Literal["full"] | None = Field(default=None, exclude_if=lambda value: value is None)
    because: tuple[NextRepairGate, ...] = Field(min_length=1)
    authoring_refusal: AuthoringRefusal | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def _profile(self) -> "PlaybillNextRepairRequirementV1":
        if ("profile" in self.because) != (self.profile is not None):
            raise ValueError("a next repair requirement names a profile exactly when it needs one")
        if ("authoring" in self.because) != (self.authoring_refusal is not None):
            raise ValueError(
                "a next repair requirement names the authoring refusal exactly when it needs one"
            )
        return self


def _repair_or_requirement(
    repair: "PlaybillNextRepairV1 | None",
    requires: PlaybillNextRepairRequirementV1 | None,
) -> None:
    if (repair is None) == (requires is None):
        raise ValueError("a next row carries its repair or what running it requires, not both")


class PlaybillNextFindingV1(_StrictNextModel):
    """One more finding about the same underlying fact as the row that carries it."""

    tag: Literal["playbill-next-finding-v1"] = "playbill-next-finding-v1"
    severity: NextSeverity
    reason: NextReason
    subject_identity: str
    related_identities: tuple[str, ...] = ()
    detail: object = Field(default_factory=dict)
    #: ``None`` when this caller cannot run it; ``repair_requires`` then says why.
    repair: PlaybillNextRepairV1 | None
    repair_requires: PlaybillNextRepairRequirementV1 | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @field_validator("detail", mode="before")
    @classmethod
    def _detail(cls, value: object) -> CanonicalValue:
        return normalize_canonical(value)

    @model_validator(mode="after")
    def _withheld(self) -> "PlaybillNextFindingV1":
        _repair_or_requirement(self.repair, self.repair_requires)
        return self


class PlaybillNextItemV1(_StrictNextModel):
    tag: Literal["playbill-next-item-v1"] = "playbill-next-item-v1"
    item_id: str
    lease: WorkLease | None = Field(default=None, exclude_if=lambda value: value is None)
    severity: NextSeverity
    reason: NextReason
    subject_identity: str
    related_identities: tuple[str, ...] = ()
    detail: object = Field(default_factory=dict)
    #: ``None`` when this caller's surface, tool profile or permission tier cannot
    #: run it: the row stays, and ``repair_requires`` says what running it needs.
    repair: PlaybillNextRepairV1 | None
    # The row's other findings about the same block, source, document,
    # evidence or conflicted slot, each keeping its own reason, detail and
    # repair. Absent on a row that stands alone, so its bytes do not change.
    findings: tuple[PlaybillNextFindingV1, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )
    repair_requires: PlaybillNextRepairRequirementV1 | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    #: When the condition the row's reason reports began, stamped on the
    #: queue's final rows from state that already records it (``_stamp_since``);
    #: absent where nothing does cheaply. Not hashed into ``item_id``.
    since: str | None = Field(default=None, exclude_if=lambda value: value is None)

    @field_validator("item_id")
    @classmethod
    def _item_id(cls, value: str) -> str:
        Sha256Value.from_tagged(value)
        return value

    @field_validator("related_identities")
    @classmethod
    def _related(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if value != tuple(sorted(set(value), key=lambda item: item.encode("utf-8"))):
            raise ValueError("next related identities must be byte-sorted and unique")
        return value

    @field_validator("detail", mode="before")
    @classmethod
    def _detail(cls, value: object) -> CanonicalValue:
        return normalize_canonical(value)

    @model_validator(mode="after")
    def _identity(self) -> "PlaybillNextItemV1":
        _repair_or_requirement(self.repair, self.repair_requires)
        return self


#: The states each environment facet of the queue's status header can report.
_HEALTH_STATES: dict[str, frozenset[str]] = {
    "instance": frozenset({"active", "decommissioned"}),
    "floor": frozenset(
        {"not_observed", "not_configured", "current", "missing", "stale", "invalid"}
    ),
    "ledger_mirror": frozenset(
        {"not_configured", "current", "publishing", "behind", "never_published"}
    ),
    "provider_lane": frozenset({"not_reported", "available", "unavailable"}),
    "procedure_catalog": frozenset({"not_observed", "not_required", "complete", "missing"}),
    "compiler": frozenset({"current", "upgrade_available", "no_upgrade_path"}),
    "line_dispatch": frozenset({"not_observed", "idle", "waiting", "due"}),
    "consumers": frozenset({"not_observed", "not_running", "current", "lagging", "stalled"}),
    "triggers": frozenset({"not_observed", "scheduled", "unscheduled"}),
}


class PlaybillNextHealthV1(_StrictNextModel):
    """One environment facet: its state, what it saw, and the repair if it needs one."""

    tag: Literal["playbill-next-health-v1"] = "playbill-next-health-v1"
    state: str
    detail: object = Field(default_factory=dict)
    repair: PlaybillNextRepairV1 | None = None
    #: The facet needs a repair this caller's surface, tool profile or
    #: permission tier cannot perform, so its repair was dropped. The facet
    #: itself is kept.
    repair_hidden: bool = Field(default=False, exclude_if=lambda value: not value)
    #: What running the withheld repair needs; set exactly when ``repair_hidden``.
    repair_requires: PlaybillNextRepairRequirementV1 | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @field_validator("detail", mode="before")
    @classmethod
    def _detail(cls, value: object) -> CanonicalValue:
        return normalize_canonical(value)

    @model_validator(mode="after")
    def _hidden_repair(self) -> "PlaybillNextHealthV1":
        if self.repair_hidden and self.repair is not None:
            raise ValueError("a next status facet hides its repair or carries it, not both")
        if self.repair_hidden != (self.repair_requires is not None):
            raise ValueError("a next status facet says what its hidden repair requires")
        return self


class PlaybillNextStatusV1(_StrictNextModel):
    """The environment the queue was read in, beside the work rather than in it.

    These are conditions of the instance and its workspace -- a decommissioned
    instance, an unexported floor, a lagging ledger mirror, an unavailable
    provider lane, an incomplete Procedure catalog, a compiler behind the
    running one, Line occurrences waiting on dispatch, built-in workers behind
    on what they report, an internal action no Trigger schedules -- not work
    items about accepted state. `blocking` is set only when no write can succeed.
    """

    tag: Literal["playbill-next-status-v1"] = "playbill-next-status-v1"
    blocking: bool
    instance: PlaybillNextHealthV1
    floor: PlaybillNextHealthV1
    ledger_mirror: PlaybillNextHealthV1
    provider_lane: PlaybillNextHealthV1
    procedure_catalog: PlaybillNextHealthV1
    compiler: PlaybillNextHealthV1
    line_dispatch: PlaybillNextHealthV1
    consumers: PlaybillNextHealthV1
    triggers: PlaybillNextHealthV1
    #: Rows parked by a current ``unsure`` attestation whose basis is unchanged.
    #: No row is left out for the caller: one whose repair this caller's
    #: surface, tool profile or permission tier cannot run is kept with its
    #: repair withheld and ``repair_requires`` set.
    held: int = Field(default=0, ge=0)
    #: Present only while the earlier-refusal index lags the accepted head, read
    #: after this answer's own maintenance: receipt counts on proposal rows and
    #: settled-item counts on Line rows cover retirements through that generation.
    prior_refusal_coverage: PriorRefusalCoverage | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    #: Workspace roots cited by accepted state that this caller did not observe
    #: (absent from ``workspace_observation.observed_roots``). Omitted when empty.
    unobserved_roots: tuple[str, ...] = Field(
        default_factory=tuple, exclude_if=lambda value: not value
    )
    #: Explicit workspace source ID scope evaluated from
    #: ``workspace_observation.observed_source_ids``. Omitted on unscoped reads.
    observed_source_ids: tuple[str, ...] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    #: True when ``observed_source_ids`` was supplied and at least one live visible
    #: cited workspace source outside that scope was omitted instead of emitting
    #: ``citation_source_unobserved``. Omitted when False.
    unobserved_sources_omitted: bool = Field(default=False, exclude_if=lambda value: not value)

    @model_validator(mode="after")
    def _states(self) -> "PlaybillNextStatusV1":
        for facet, states in _HEALTH_STATES.items():
            if getattr(self, facet).state not in states:
                raise ValueError(f"next {facet} status has an unknown state")
        if self.blocking != (self.instance.state == "decommissioned"):
            raise ValueError("next status blocks exactly a decommissioned instance")
        if self.unobserved_sources_omitted and self.observed_source_ids is None:
            raise ValueError("unobserved_sources_omitted requires observed_source_ids")
        if self.observed_source_ids is not None and self.observed_source_ids != tuple(
            sorted(set(self.observed_source_ids), key=lambda item: item.encode("utf-8"))
        ):
            raise ValueError("next status observed_source_ids must be sorted and unique")
        return self


class PlaybillNextResultV2(_StrictNextModel):
    tag: Literal["playbill-next-result-v2"] = "playbill-next-result-v2"
    ref: str | None = Field(default=None, exclude_if=lambda value: value is None)
    coordinate: AcceptedCoordinate
    evaluation_time: datetime
    observed_domains: tuple[NextDomain, ...]
    unobserved_domains: tuple[NextDomain, ...]
    status: PlaybillNextStatusV1
    items: tuple[PlaybillNextItemV1, ...]
    # Every row the whole answer carries -- the queue, or on a delta its
    # changed rows -- of which `items` is one page. Neither this count nor the
    # cursor is in the digest preimage: `result_digest` names the whole queue
    # on every page, which is what binds a cursor to it.
    leased_count: int = Field(default=0, ge=0, exclude_if=lambda value: not value)
    total_items: int = Field(ge=0)
    next_cursor: str | None = None
    result_digest: str
    # Set only on a delta. The carried items are the deterministic symmetric
    # difference from that earlier queue while `result_digest` remains the
    # current whole-queue cursor. The server remembers that full queue so the
    # digest remains usable on the next call.
    delta_since: str | None = None
    attestation_head_digest: str
    removed_item_ids: tuple[str, ...] = Field(
        default_factory=tuple,
        exclude_if=lambda value: not value,
    )

    @field_validator("evaluation_time")
    @classmethod
    def _time(cls, value: datetime) -> datetime:
        return ensure_utc(value)

    @field_validator("result_digest")
    @classmethod
    def _digest(cls, value: str) -> str:
        Sha256Value.from_tagged(value)
        return value

    @field_validator("attestation_head_digest")
    @classmethod
    def _attestation_digest(cls, value: str) -> str:
        Sha256Value.from_tagged(value)
        return value

    @field_validator("removed_item_ids")
    @classmethod
    def _removed_item_ids(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for item_id in value:
            Sha256Value.from_tagged(item_id)
        if value != tuple(sorted(set(value), key=lambda item: item.encode("ascii"))):
            raise ValueError("removed next item IDs must be ASCII byte-sorted and unique")
        return value

    @model_validator(mode="after")
    def _shape(self) -> "PlaybillNextResultV2":
        if set(self.observed_domains).intersection(self.unobserved_domains):
            raise ValueError("next observed and unobserved domains overlap")
        if set((*self.observed_domains, *self.unobserved_domains)) != set(_ALL_DOMAINS):
            raise ValueError("next result must account for every observation domain")
        if self.items != tuple(sorted(self.items, key=_item_sort_key)):
            raise ValueError("next items do not follow the deterministic order")
        if len(self.items) > self.total_items:
            raise ValueError("a next page cannot carry more rows than its answer")
        if self.next_cursor is not None and len(self.items) == self.total_items:
            raise ValueError("a next answer carried whole has no further page")
        if self.whole_queue and self.result_digest != playbill_next_result_digest(self):
            raise ValueError("next result digest does not reproduce")
        if self.removed_item_ids and self.delta_since is None:
            raise ValueError("removed next item IDs are valid only on a delta")
        carried_ids = frozenset(item.item_id for item in self.items)
        if set(self.removed_item_ids) & carried_ids:
            raise ValueError("removed next item IDs must not appear in carried delta items")
        return self

    @property
    def whole_queue(self) -> bool:
        """Whether `items` is the entire queue the digest names: no delta, no paging."""

        return self.delta_since is None and len(self.items) == self.total_items


NextCallerSurface: TypeAlias = Literal["cli", "mcp", "sdk"]

#: Every repair operation's served door: the tool that performs it. The tool's
#: entry in ``PERMISSION_REQUIREMENTS`` is the tier the repair needs on every
#: surface. When ``tool`` is in ``TOOL_PERMISSIONS`` (one of the 16 MCP tools),
#: an MCP caller must also advertise the tool (otherwise an allowlist exclusion
#: withholds it). Operations whose door is not in ``TOOL_PERMISSIONS`` (retired
#: MCP operations and CLI-only operations) render on MCP as explicit CLI
#: fallbacks while still enforcing tier and authoring checks. ``None`` is a
#: repair with no served door to gate.
_REPAIR_TOOLS: Mapping[str, str | None] = {
    "cruxible.claim.retire": "cruxible_write",
    # A re-bind is one change kind of the typed write; it has no tool of its own.
    "cruxible.rebind": "cruxible_write",
    "cruxible.get": "cruxible_get",
    "cruxible.set": "cruxible_write",
    "cruxible.write": "cruxible_write",
    "cruxible.floor.export": "cruxible_floor_export",
    "cruxible.block.depublish": "cruxible_block_depublish",
    "cruxible.block.detach": "cruxible_block_detach",
    "cruxible.block.repin": "cruxible_block_repin",
    "cruxible.block.sync": "cruxible_block_sync",
    "cruxible.files.propose": "cruxible_files_propose",
    "cruxible.proposal.readmit": "cruxible_proposal_readmit",
    "cruxible.proposal.approve": "cruxible_proposal_approve",
    "cruxible.proposal.activate": "cruxible_proposal_activate",
    "cruxible.compiler.upgrade": "cruxible_compiler_upgrade",
    "cruxible.line.enable": "cruxible_line_enable",
    "cruxible.line.evaluate": "cruxible_line_evaluate",
    "cruxible.line.dispatch": "cruxible_line_dispatch",
    "cruxible.runbook.run": "cruxible_runbook_run",
    "cruxible.action.run": "cruxible_action_run",
    "cruxible.inbox.list": "cruxible_inbox_list",
    "cruxible.prediction.settle": "cruxible_prediction_settle",
    "cruxible.kit.add": "cruxible_kit_add",
    "cruxible.vocabulary.export": "cruxible_vocabulary_export",
    "hand_edit": None,
}
#: Repairs only the CLI performs (no MCP tool, no SDK method): an MCP caller is
#: not told it needs another tool profile; its row's command is the CLI one,
#: saying so (``next_repair_command``).
_CLI_ONLY_REPAIRS = CLI_ONLY_OPERATIONS
_GOVERNED_WRITE_RUNG = 1
#: Repairs whose served door writes nothing and so never meets the principal
#: boundary; every other served repair is refused to a caller that cannot author.
_AUTHORING_FREE_REPAIRS = frozenset(
    {"cruxible.floor.export", "cruxible.get", "cruxible.inbox.list", "cruxible.vocabulary.export"}
)


def _tool_rung(tool: str) -> int:
    """The least caller rung (``PermissionMode.value - 1``) a tool runs at."""

    from cruxible_core.runtime.permissions import PERMISSION_REQUIREMENTS

    # A CLI-only door (``action run``) is a runtime operation, not an MCP tool.
    return int(PERMISSION_REQUIREMENTS[tool]) - 1


#: The most contenders a contest row offers a keep-one option for.
_MAX_CONTEST_OPTIONS = 8


def _claim_set_arguments(
    claim: ClaimArtifact, claim_type: ClaimType | None
) -> dict[str, object] | None:
    """The `set` that restates one live Claim, or None where `set` cannot say it.

    A repair that asks for a Claim to be stated again -- on new evidence, or as
    an acknowledgement -- is the `set` verb on its Subject and field, which the
    default profile serves. It cannot restate a qualified Claim, a derivation
    (only its Procedure produces one), a many-valued field (`set` replaces one
    value), or a structured value (no scalar to pass); those
    keep their authoring repair.
    """

    statement = claim.statement
    if claim_type is None or claim_type.cardinality != "one":
        return None
    if statement.qualifier is not None or statement.role == "derivation":
        return None
    obj = statement.object
    value: object
    if isinstance(obj, LiteralClaimObject) and isinstance(obj.value, str | int | bool):
        value = obj.value
    elif isinstance(obj, SubjectClaimObject):
        value = obj.address.artifact_path.removeprefix("subjects/").removesuffix(".json")
    else:
        return None
    return {
        "subject": statement.subject.artifact_path.removeprefix("subjects/").removesuffix(".json"),
        "field": statement.predicate,
        "value": value,
        "role": statement.role,
    }


def _claim_type_at(
    instance: PlaybillInstance, git_oid: str, predicate: str, memo: dict[str, ClaimType | None]
) -> ClaimType | None:
    if predicate not in memo:
        path = claim_type_path(predicate)
        content = instance.blob_at(git_oid, path)
        memo[predicate] = None if content is None else parse_claim_type(content, path=path)
    return memo[predicate]


def _live_claim_set_arguments(
    instance: PlaybillInstance, git_oid: str, claim_id: str, memo: dict[str, ClaimType | None]
) -> dict[str, object] | None:
    """`_claim_set_arguments` for a Claim named by ID, when it is live at ``git_oid``."""

    path = claim_path(claim_id)
    content = instance.blob_at(git_oid, path)
    if content is None:
        return None
    claim = parse_claim(content, path=path)
    if claim.lifecycle.state != "live":
        return None
    return _claim_set_arguments(
        claim, _claim_type_at(instance, git_oid, claim.statement.predicate, memo)
    )


def _restating_repair(
    fallback: NextRepairOperation,
    *,
    target: str,
    required_change: str,
    arguments: Mapping[str, object],
    set_arguments: Mapping[str, object] | None,
) -> PlaybillNextRepairV1:
    """A repair through `set` when it can restate the Claim, else its authoring door."""

    if set_arguments is None:
        return PlaybillNextRepairV1(
            operation=fallback,
            target=target,
            required_change=required_change,
            arguments=dict(arguments),
        )
    return PlaybillNextRepairV1(
        operation="cruxible.set",
        operands_to_add=("because",),
        target=target,
        required_change=required_change,
        arguments={**arguments, **set_arguments},
    )


#: The contracts a Claim's own authoring produces; they never back a `captured` field.
_OWN_WORDS_CONTRACTS = frozenset(
    {DIRECT_SELF_ASSERTED_CONTRACT_ID, COORDINATOR_SELF_SOURCE_CONTRACT_ID}
)


def _role_contracts(claim_type: ClaimType, role: str) -> tuple[str, ...]:
    """The CaptureContracts (public names) the rules admitting ``role`` name, in byte order.

    Read off the ClaimType alone (rules that name contracts by identity), so a
    row built from it depends only on that Claim's own definition.
    """

    names = {
        item.target.name
        for rule in claim_type.evidence_admission_policy.rules
        if role in rule.claim_roles
        for item in rule.capture_contracts
    }
    return tuple(
        sorted(
            (public_name(name) for name in names if name not in _OWN_WORDS_CONTRACTS),
            key=lambda item: item.encode("utf-8"),
        )
    )


def _role_unadmitted(claim_type: ClaimType | None, role: str) -> tuple[str, ...] | None:
    """The roles a ClaimType's evidence rules admit, when none of them is ``role``."""

    if claim_type is None:
        return None
    roles: list[str] = []
    for rule in claim_type.evidence_admission_policy.rules:
        roles.extend(item for item in rule.claim_roles if item not in roles)
    return tuple(roles) if roles and role not in roles else None


def _cited_first(admitted: tuple[str, ...], cited: tuple[str, ...]) -> tuple[str, ...]:
    """The admitted contracts with the cited Captures' own first, each group in its order."""

    first = tuple(name for name in cited if name in admitted)
    return (*dict.fromkeys(first), *(name for name in admitted if name not in first))


def _capture_contract_names(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    capture_digests: Iterable[str],
) -> tuple[str, ...]:
    """The public names of the CaptureContracts these Captures were observed under.

    One keyed projection lookup and one keyed contract-version lookup per
    Capture; byte order. A Capture the projection does not hold names nothing.
    """

    digests = tuple(dict.fromkeys(capture_digests))
    if not digests:
        return ()
    with instance.bind_accepted_projection(coordinate) as projection:
        contract_digests = {
            str(row[0])
            for digest in digests
            if (
                row := projection.typed.connection.execute(
                    "SELECT contract_digest FROM captures WHERE capture_digest=?", (digest,)
                ).fetchone()
            )
            is not None
        }
    public = AcceptedCoordinate.from_internal(coordinate)
    names = {
        public_name(found.contract.identity.name)
        for digest in contract_digests
        if (found := instance.accepted_capture_contract_version(public, digest)) is not None
    }
    return tuple(sorted(names, key=lambda item: item.encode("utf-8")))


def _expiring_lead(expiration: EvidenceFreshnessExpiration, within: CanonicalDuration) -> timedelta:
    """How long before ``expiration`` next warns: the request's lead, at most horizon/4.

    The horizon runs from the Capture's observation (or the re-observation that
    set its expiry) to its expiry, so a short-lived Capture is not "expiring"
    for most of its life under a long default lead.
    """

    observed = expiration.reobserved_at or expiration.observed_at
    return min(timedelta(microseconds=within.microseconds), (expiration.expires_at - observed) / 4)


def _retire_alternative(target: str, claim_id: str) -> PlaybillNextRepairV1:
    """Retiring the Claim, offered beside a repair that keeps it: the agent judges."""

    return PlaybillNextRepairV1(
        operation="cruxible.claim.retire",
        operands_to_add=("because",),
        target=target,
        required_change="retire_claim_with_attribution",
        arguments={"claim_id": claim_id},
    )


def _evidence_repair(
    fallback: NextRepairOperation,
    *,
    target: str,
    required_change: str,
    claim_id: str,
    claim_type: ClaimType | None,
    set_arguments: Mapping[str, object] | None,
    cited_contracts: tuple[str, ...] = (),
) -> PlaybillNextRepairV1:
    """A repair that restates a Claim on evidence its field admits, or retires it.

    A field that requires captured evidence refuses a restatement in the
    writer's own words, so the restating ``set`` cites a Capture: one per
    contract the Claim's role admits (``--evidence-contract``), with retire as
    the last alternative. ``cited_contracts`` (the expiring or expired
    Captures' own contracts) come first, then the other admitted ones. Any
    other field keeps the restating ``set`` (or the authoring door), with
    retire beside it.
    """

    retire = _retire_alternative(target, claim_id)
    if (
        set_arguments is not None
        and claim_type is not None
        and effective_evidence_requirement(claim_type) == "captured"
    ):
        role = str(set_arguments.get("role", ""))
        options = [
            PlaybillNextRepairV1(
                operation="cruxible.set",
                operands_to_add=("because",),
                target=target,
                required_change=required_change,
                arguments={"claim_id": claim_id, **set_arguments, "evidence_contract": contract},
            )
            for contract in _cited_first(_role_contracts(claim_type, role), cited_contracts)
        ]
        if options:
            return options[0].model_copy(update={"alternatives": (*options[1:], retire)})
        set_arguments = None
    primary = _restating_repair(
        fallback,
        target=target,
        required_change=required_change,
        arguments={"claim_id": claim_id},
        set_arguments=set_arguments,
    )
    return primary.model_copy(update={"alternatives": (retire,)})


def _contradicting_capture_repair(
    target: str,
    *,
    claim_id: str,
    capture_digest: str,
    required_change: str,
    set_arguments: Mapping[str, object] | None,
) -> PlaybillNextRepairV1:
    """Read the contradicting Capture; then restate the Claim on its own evidence, or retire it.

    The restatement never cites the contradicting Capture: citing it would back
    the Claim with the evidence that contradicts it.
    """

    alternatives: list[PlaybillNextRepairV1] = []
    if set_arguments is not None:
        alternatives.append(
            PlaybillNextRepairV1(
                operation="cruxible.set",
                operands_to_add=("because",),
                target=target,
                required_change="restate_claim",
                arguments={"claim_id": claim_id, **set_arguments},
            )
        )
    alternatives.append(_retire_alternative(target, claim_id))
    return PlaybillNextRepairV1(
        operation="cruxible.get",
        target=target,
        required_change=required_change,
        arguments={"claim_id": claim_id, "ref": f"Capture:{capture_digest}"},
        alternatives=tuple(alternatives),
    )


def _finding_identity_payload(entry: Mapping[str, object]) -> dict[str, object]:
    """Caller- and surface-independent finding identity fields for ``item_id``.

    Repairs (``repair``, ``repair_requires``) vary by caller surface, permission
    tier, tool allowlist and authoring eligibility; ``detail["signer_id"]`` names
    the viewing approver on shared proposal rows; and
    ``detail["oldest_obligations"][*]["repair"]`` varies by restricted-body
    access. Excluding those keeps one canonical ``item_id`` across every caller,
    surface and humanization mode so work leases and admin force-releases target
    the same underlying finding.
    """

    detail = entry.get("detail")
    if isinstance(detail, Mapping):
        normalized_detail: dict[str, object] | None = None
        if "signer_id" in detail:
            normalized_detail = {k: v for k, v in detail.items() if k != "signer_id"}
        obligations = detail.get("oldest_obligations")
        if isinstance(obligations, list | tuple) and any(
            isinstance(row, Mapping) and "repair" in row for row in obligations
        ):
            if normalized_detail is None:
                normalized_detail = dict(detail)
            normalized_detail["oldest_obligations"] = [
                {k: v for k, v in row.items() if k != "repair"} if isinstance(row, Mapping) else row
                for row in obligations
            ]
        if normalized_detail is not None:
            detail = normalized_detail
    return {
        "severity": entry["severity"],
        "reason": entry["reason"],
        "subject_identity": entry["subject_identity"],
        "related_identities": entry["related_identities"],
        "detail": detail,
    }


def playbill_next_item_id(item: PlaybillNextItemV1) -> str:
    raw = item.model_dump(mode="json")
    payload = _finding_identity_payload(raw)
    findings = raw.get("findings")
    if findings:
        payload["findings"] = [
            _finding_identity_payload(finding)
            for finding in findings
            if isinstance(finding, Mapping)
        ]
    return typed_digest(Sha256Value, NEXT_ITEM_ID_DOMAIN, payload).tagged


def _item(
    *,
    severity: NextSeverity,
    reason: NextReason,
    subject_identity: str,
    related_identities: tuple[str, ...] = (),
    detail: object,
    repair: PlaybillNextRepairV1 | None,
    surface: NextCallerSurface | None = None,
    repair_requires: PlaybillNextRepairRequirementV1 | None = None,
) -> PlaybillNextItemV1:
    if repair is None:
        return _withheld_item(
            severity=severity,
            reason=reason,
            subject_identity=subject_identity,
            related_identities=related_identities,
            detail=detail,
            repair_requires=repair_requires,
        )
    # Composed here rather than at each emitting site: a row whose command was
    # forgotten would be indistinguishable from one that has no command.
    command = _repair_command(
        repair.operation,
        arguments=repair.arguments,
        surface=surface,
        operands=repair.operands_to_add,
    )
    repair = repair.model_copy(
        update={
            "command": command,
            # Each alternative is composed for this surface like the primary.
            "alternatives": tuple(
                alternative.model_copy(
                    update={
                        "command": _repair_command(
                            alternative.operation,
                            arguments=alternative.arguments,
                            surface=surface,
                            operands=alternative.operands_to_add,
                        )
                    }
                )
                for alternative in repair.alternatives
            ),
        }
    )
    values = {
        "severity": severity,
        "reason": reason,
        "subject_identity": subject_identity,
        "related_identities": related_identities,
        "detail": detail,
        "repair": repair,
    }
    provisional = PlaybillNextItemV1.model_construct(
        _fields_set=None,
        item_id="sha256:" + "0" * 64,
        severity=severity,
        reason=reason,
        subject_identity=subject_identity,
        related_identities=related_identities,
        detail=detail,
        repair=repair,
    )
    return PlaybillNextItemV1.model_validate(
        {**values, "item_id": playbill_next_item_id(provisional)}
    )


def _withheld_item(
    *,
    severity: NextSeverity,
    reason: NextReason,
    subject_identity: str,
    related_identities: tuple[str, ...],
    detail: object,
    repair_requires: PlaybillNextRepairRequirementV1 | None,
) -> PlaybillNextItemV1:
    """A row this caller cannot repair: kept, its repair withheld, its requirement named."""

    values = {
        "severity": severity,
        "reason": reason,
        "subject_identity": subject_identity,
        "related_identities": related_identities,
        "detail": detail,
        "repair": None,
        "repair_requires": repair_requires,
    }
    provisional = PlaybillNextItemV1.model_construct(
        _fields_set=None, item_id="sha256:" + "0" * 64, **values
    )
    return PlaybillNextItemV1.model_validate(
        {**values, "item_id": playbill_next_item_id(provisional)}
    )


#: Rows about the same underlying fact that the queue reports as one row.
_BLOCK_REASONS = frozenset(
    {
        "projection_backing_stale",
        "projection_dirty",
        "unregistered_projection_block",
        "projection_marker_invalid",
    }
)
#: Stances heading a new-evidence row, strongest first.
_EVIDENCE_REASON_ORDER: tuple[NextReason, ...] = (
    "claim_contradicting_evidence_available",
    "claim_new_evidence_unreviewed",
    "claim_new_evidence_supporting",
)


#: Rows a supporting capture can resolve, in the order one is chosen to carry it.
_SUPPORT_RESOLVES: tuple[NextReason, ...] = (
    "evidence_expiring",
    "claim_uncovered",
    "claim_attestation_threshold_met",
)


def _detail_value(item: PlaybillNextItemV1, key: str) -> str | None:
    value = item.detail.get(key) if isinstance(item.detail, Mapping) else None
    return value if isinstance(value, str) else None


def _evidence_content(item: PlaybillNextItemV1) -> str | None:
    """What a new-evidence row's Capture observed, by content.

    Two Captures of the same content -- the same file bytes, the same fetched
    body -- are one piece of evidence: the row names the observed content when
    it differs from the Capture's own commitment, and its Capture otherwise.
    """

    return _detail_value(item, "observed_content_digest") or _detail_value(item, "capture_digest")


def _group_key(
    item: PlaybillNextItemV1, *, edited_sources: frozenset[str]
) -> tuple[str, ...] | None:
    if item.reason in _BLOCK_REASONS:
        return ("block", item.subject_identity)
    if item.reason in _EVIDENCE_REASON_ORDER:
        content = _evidence_content(item)
        return None if content is None else ("evidence", item.subject_identity, content)
    source_id = _detail_value(item, "source_id")
    if source_id is None:
        return None
    if item.reason == "citation_source_unobserved":
        return ("unobserved-source", source_id)
    if item.reason == "document_modified" or (
        item.reason == "citation_drifted" and source_id in edited_sources
    ):
        return ("edited-document", source_id)
    return None


def _group_head(key: tuple[str, ...], members: list[PlaybillNextItemV1]) -> PlaybillNextItemV1:
    if key[0] == "edited-document":
        return next(item for item in members if item.reason == "document_modified")
    if key[0] == "evidence":
        return min(members, key=lambda item: (_EVIDENCE_REASON_ORDER.index(item.reason),))
    return min(members, key=_item_sort_key)


def _group_items(items: tuple[PlaybillNextItemV1, ...]) -> tuple[PlaybillNextItemV1, ...]:
    """Report each underlying fact once, with every finding about it inside.

    A block is one row whatever made it stale, dirty or unregistered; an
    unobserved source is one row however many citations point at it; an
    edited document carries the citations its edit moved; one captured piece
    of new evidence is one row whoever attested to it. The head keeps its own
    reason and repair at the group's highest severity; the rest ride along.
    """

    items, supporting = _fold_supporting(items)
    edited_sources = frozenset(
        source
        for item in items
        if item.reason == "document_modified"
        and (source := _detail_value(item, "source_id")) is not None
    )
    grouped: dict[tuple[str, ...], list[PlaybillNextItemV1]] = defaultdict(list)
    singles: list[PlaybillNextItemV1] = []
    for item in items:
        if item.reason in _SUPPORT_RESOLVES and item.subject_identity in supporting:
            # The first row the capture would resolve carries it; later ones don't.
            singles.append(_with_findings(item, supporting.pop(item.subject_identity)))
            continue
        nested = [
            finding.subject_identity
            for finding in item.findings
            if finding.reason in _SUPPORT_RESOLVES and finding.subject_identity in supporting
        ]
        if nested:
            singles.append(
                _with_findings(
                    item.model_copy(update={"findings": ()}),
                    [
                        *map(_row_of, item.findings),
                        *(
                            row
                            for subject in dict.fromkeys(nested)
                            for row in supporting.pop(subject)
                        ),
                    ],
                )
            )
            continue
        key = _group_key(item, edited_sources=edited_sources)
        if key is None:
            singles.append(item)
        else:
            grouped[key].append(item)
    for key, members in grouped.items():
        if len(members) == 1:
            singles.append(members[0])
            continue
        head = _group_head(key, members)
        rest = sorted((item for item in members if item is not head), key=_item_sort_key)
        singles.append(_with_findings(head, rest))
    return tuple(singles)


def _fold_supporting(
    items: tuple[PlaybillNextItemV1, ...],
) -> tuple[tuple[PlaybillNextItemV1, ...], dict[str, list[PlaybillNextItemV1]]]:
    """Take supporting captures out of the queue unless they bear on work in it.

    Supporting evidence is not work. It stays beside a contradicting or
    unreviewed stance on the same capture, rides inside the expiring,
    uncovered or threshold row it would resolve for the same Claim, and is
    otherwise silent.
    """

    contested = {
        (item.subject_identity, _evidence_content(item))
        for item in items
        if item.reason in _EVIDENCE_REASON_ORDER and item.reason != "claim_new_evidence_supporting"
    }
    # A resolvable row may already sit inside another -- a conflict carries its
    # members' rows -- and still counts as the work the capture resolves.
    resolvable = {item.subject_identity for item in items if item.reason in _SUPPORT_RESOLVES} | {
        finding.subject_identity
        for item in items
        for finding in item.findings
        if finding.reason in _SUPPORT_RESOLVES
    }
    kept: list[PlaybillNextItemV1] = []
    folded: dict[str, list[PlaybillNextItemV1]] = defaultdict(list)
    # Resolvable rows first, in carrier order, so the first one reached carries.
    carrier_order = {reason: rank for rank, reason in enumerate(_SUPPORT_RESOLVES)}
    for item in sorted(items, key=lambda item: carrier_order.get(item.reason, len(carrier_order))):
        if item.reason != "claim_new_evidence_supporting":
            kept.append(item)
        elif (item.subject_identity, _evidence_content(item)) in contested:
            kept.append(item)
        elif item.subject_identity in resolvable:
            folded[item.subject_identity].append(item)
    for members in folded.values():
        members.sort(key=_item_sort_key)
    return tuple(kept), dict(folded)


def _with_findings(
    head: PlaybillNextItemV1, rest: Iterable[PlaybillNextItemV1]
) -> PlaybillNextItemV1:
    rest = tuple(rest)
    findings = tuple(
        PlaybillNextFindingV1(
            severity=item.severity,
            reason=item.reason,
            subject_identity=item.subject_identity,
            related_identities=item.related_identities,
            detail=item.detail,
            repair=item.repair,
            repair_requires=item.repair_requires,
        )
        for item in rest
    )
    severity = min((head, *rest), key=lambda item: _SEVERITY_RANK[item.severity]).severity
    related = tuple(
        sorted(
            {
                identity
                for item in (head, *rest)
                for identity in (*item.related_identities, item.subject_identity)
                if identity != head.subject_identity
            },
            key=lambda identity: identity.encode("utf-8"),
        )
    )
    values = {
        **head.model_dump(exclude={"item_id", "tag", "findings"}),
        "severity": severity,
        "related_identities": related,
        "repair": head.repair,
        "repair_requires": head.repair_requires,
        "findings": findings,
    }
    provisional = PlaybillNextItemV1.model_construct(
        _fields_set=None, item_id="sha256:" + "0" * 64, **values
    )
    return PlaybillNextItemV1.model_validate(
        {**values, "item_id": playbill_next_item_id(provisional)}
    )


#: How long an ``unsure`` examined attestation parks a standing row when
#: neither the attestation's ``valid_until`` nor its ClaimType says.
DEFAULT_UNSURE_HOLD = timedelta(days=30)
#: Rows nothing new arrives to break: a hold on them lapses instead.
_STANDING_HOLD_REASONS: frozenset[str] = frozenset({"claim_stale_evidence", "claim_uncovered"})


@dataclass(frozen=True)
class _UnsureHold:
    referent: AcceptedCoordinate
    attested_at: datetime
    valid_until: datetime | None


def _instant(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    return None


class _Holds:
    """Current ``unsure`` examined attestations, and whether each covers a row.

    An agent that examined a contested Claim and will not force a judgment
    attests ``unsure``. That parks the row only while the basis the agent
    looked at is unchanged: a new contender, a revised upstream Claim, newer
    evidence, or a further expiry brings it back. Standing rows -- stale or
    uncovered evidence -- have no such arrival, so a hold on them lapses at its
    ``valid_until``, else after the ClaimType's ``unsure_hold_for``, else after
    ``DEFAULT_UNSURE_HOLD``.
    """

    def __init__(
        self,
        instance: PlaybillInstance,
        *,
        coordinate: AcceptedProjectionCoordinate,
        claims: tuple[ClaimArtifact, ...],
        door_events: tuple[tuple[ClaimAttestationEvent, ClaimAttestationEventPayload], ...],
        door_history: Callable[
            [], tuple[tuple[ClaimAttestationEvent, ClaimAttestationEventPayload], ...]
        ]
        | None = None,
        evaluation_time: datetime,
        accepted: tuple[ClaimAttestation, ...] | None = None,
        claim_versions: Mapping[str, tuple[str, str]] | None = None,
    ) -> None:
        """``accepted`` replaces reading every current Claim's accepted examined attestations.

        A caller that holds the rows of a few Claims (the stored rows) passes
        those Claims' own, with every door examined event of their current
        versions instead of the folded events. When ``claim_versions`` is given
        (``claim_id -> (artifact_digest, predicate)`` from Layer 1 ``claim_facts``),
        holds are decided without parsing ``ClaimArtifact`` payloads or recomputing
        ``claim_artifact_digest``.
        """

        self._instance = instance
        self._coordinate = coordinate
        self._evaluation_time = evaluation_time
        if claim_versions is not None:
            self._current = {
                identity: digest for identity, (digest, _predicate) in claim_versions.items()
            }
            self._predicates = {
                identity: predicate for identity, (_digest, predicate) in claim_versions.items()
            }
        else:
            live = {
                claim.identity.qualified: claim
                for claim in claims
                if claim.lifecycle.state == "live"
            }
            self._current = {
                identity: claim_artifact_digest(claim).tagged for identity, claim in live.items()
            }
            self._predicates = {
                identity: claim.statement.predicate for identity, claim in live.items()
            }
        self._hold_for: dict[str, timedelta] = {}
        self._seen: dict[tuple[str, tuple[tuple[str, str], ...]], bool] = {}

        # The latest examined stance per Claim and principal as of the evaluation
        # time; a later support or contradict by the same principal ends that
        # principal's hold, and one made after the evaluation time does not.
        def eligible(statement: ClaimAttestationStatement) -> tuple[str, str] | None:
            identity = statement.claim_identity.qualified
            if (
                statement.attestation_basis != "examined_existing"
                or statement.attested_at > evaluation_time
                or self._current.get(identity) != statement.claim_artifact_digest
            ):
                return None
            return identity, statement.attesting_principal_id

        accepted_latest: dict[tuple[str, str], ClaimAttestationStatement] = {}
        if self._current:
            if accepted is None:
                with instance.bind_accepted_projection(coordinate) as projection:
                    accepted = projection.typed.claim_attestations(
                        basis="examined_existing", current_claims_only=True
                    )
            for envelope in accepted:
                key = eligible(envelope.statement)
                if key is not None and (
                    key not in accepted_latest
                    or accepted_latest[key].attested_at < envelope.statement.attested_at
                ):
                    accepted_latest[key] = envelope.statement
        # The folded door keeps only each principal's latest examined statement.
        # When that one postdates the evaluation time, the statement in force
        # then was superseded out of the fold, so read the whole chain.
        if door_history is not None and any(
            payload.attestation.statement.attestation_basis == "examined_existing"
            and payload.attestation.statement.attested_at > evaluation_time
            for _event, payload in door_events
        ):
            door_events = door_history()
        # Within the door, the latest append wins, exactly as the fold chooses,
        # so reading the whole chain never picks a different statement than the
        # fold would have at the same evaluation time.
        door_latest: dict[tuple[str, str], tuple[int, ClaimAttestationEventPayload]] = {}
        for event, payload in door_events:
            key = eligible(payload.attestation.statement)
            if key is not None and (key not in door_latest or door_latest[key][0] < event.sequence):
                door_latest[key] = (event.sequence, payload)
        latest: dict[tuple[str, str], ClaimAttestationStatement] = dict(accepted_latest)
        for key, (_sequence, payload) in door_latest.items():
            statement = payload.attestation.statement
            if key in latest and statement.attested_at < latest[key].attested_at:
                continue
            if payload.current_at_append is False:
                # Appended against a stale head: it ends a hold but never makes one.
                latest.pop(key, None)
                continue
            latest[key] = statement
        holds: dict[str, list[_UnsureHold]] = defaultdict(list)
        for (identity, _principal), statement in latest.items():
            if statement.stance == "unsure" and (
                statement.valid_until is None or evaluation_time < statement.valid_until
            ):
                holds[identity].append(
                    _UnsureHold(
                        referent=AcceptedCoordinate.model_validate(
                            statement.referent_coordinate.model_dump(mode="json")
                        ),
                        attested_at=statement.attested_at,
                        valid_until=statement.valid_until,
                    )
                )
        self._holds = dict(holds)

    def __bool__(self) -> bool:
        return bool(self._holds)

    def covers(self, row: PlaybillNextItemV1 | PlaybillNextFindingV1) -> bool:
        detail = row.detail if isinstance(row.detail, Mapping) else {}
        if row.reason == "claim_conflicted":
            contenders = list(_contenders(row))
            if not contenders:
                return False
            versions = self._versions(contenders)
            # Every contender examined, each by someone who saw all of them.
            return versions is not None and all(
                any(self._saw(hold, versions) for hold in self._holds.get(identity, ()))
                for identity, _digest in versions
            )
        holds = self._holds.get(row.subject_identity, ())
        if row.reason in _STANDING_HOLD_REASONS:
            last_expired = _instant(detail.get("last_expired_at"))
            return any(
                self._evaluation_time < self._lapses(row.subject_identity, hold)
                and (last_expired is None or last_expired <= hold.attested_at)
                for hold in holds
            )
        if row.reason in {
            "claim_contradicting_evidence_available",
            "claim_new_evidence_unreviewed",
        }:
            attested = _instant(detail.get("attested_at"))
            return attested is not None and any(attested <= hold.attested_at for hold in holds)
        if row.reason == "claim_dependency_stale":
            inputs = detail.get("stale_inputs")
            if not isinstance(inputs, list):
                return False
            upstream = [
                (item.get("source_claim_identity"), item.get("current_artifact_digest"))
                for item in inputs
                if isinstance(item, Mapping)
            ]
            if len(upstream) != len(inputs) or not all(
                isinstance(identity, str) and isinstance(digest, str)
                for identity, digest in upstream
            ):
                return False
            own = self._versions([row.subject_identity])
            if own is None:
                return False
            versions = tuple(sorted({*own, *upstream}))  # type: ignore[arg-type]
            return any(self._saw(hold, versions) for hold in holds)
        return False

    def _versions(self, identities: Sequence[object]) -> tuple[tuple[str, str], ...] | None:
        versions = []
        for identity in identities:
            digest = self._current.get(identity) if isinstance(identity, str) else None
            if digest is None:
                return None
            versions.append((identity, digest))
        return tuple(sorted(versions))  # type: ignore[arg-type]

    def _saw(self, hold: _UnsureHold, versions: tuple[tuple[str, str], ...]) -> bool:
        """Whether every exact version was already accepted where the hold looked."""

        key = (hold.referent.git_oid, versions)
        if key not in self._seen:
            try:
                with self._instance.accepted_history_reader(at=hold.referent) as history:
                    self._seen[key] = all(
                        history.artifact(digest, identity=identity) is not None
                        for identity, digest in versions
                    )
            except CruxibleError:
                self._seen[key] = False
        return self._seen[key]

    def _lapses(self, identity: str, hold: _UnsureHold) -> datetime:
        if hold.valid_until is not None:
            return hold.valid_until
        predicate = self._predicates[identity]
        if predicate not in self._hold_for:
            raw = self._instance.blob_at(self._coordinate.git_oid, claim_type_path(predicate))
            declared = (
                None
                if raw is None
                else parse_claim_type(raw, path=claim_type_path(predicate)).unsure_hold_for
            )
            self._hold_for[predicate] = (
                DEFAULT_UNSURE_HOLD
                if declared is None
                else timedelta(microseconds=declared.microseconds)
            )
        return hold.attested_at + self._hold_for[predicate]


def _hold_members(
    item: PlaybillNextItemV1,
) -> tuple[PlaybillNextItemV1 | PlaybillNextFindingV1, ...]:
    return (item, *item.findings)


def _held_claims(
    rows: tuple[PlaybillNextItemV1, ...], holds: _Holds, identities: set[str]
) -> frozenset[str]:
    held: set[str] = set()
    for item in rows:
        for row in _hold_members(item):
            if not holds.covers(row):
                continue
            # The Claims ``covers`` decided over: a conflict's contenders, else the
            # row's subject. A stale dependency's upstream Claims are not held.
            named = {row.subject_identity, *_contenders(row)}
            held.update(named & identities)
    return frozenset(held)


def _contenders(row: PlaybillNextItemV1 | PlaybillNextFindingV1) -> tuple[str, ...]:
    """A contest row's contenders: the Claims it names, whichever option its repair offers."""

    return tuple(row.related_identities) if row.reason == "claim_conflicted" else ()


def _apply_holds(
    items: tuple[PlaybillNextItemV1, ...], holds: _Holds
) -> tuple[tuple[PlaybillNextItemV1, ...], int]:
    """Park the rows an ``unsure`` hold covers; a finding it doesn't cover stays."""

    if not holds:
        return items, 0
    kept: list[PlaybillNextItemV1] = []
    held = 0
    for item in items:
        remaining = tuple(finding for finding in item.findings if not holds.covers(finding))
        held += len(item.findings) - len(remaining)
        if holds.covers(item):
            held += 1
            kept.extend(_row_of(finding) for finding in remaining)
        elif len(remaining) != len(item.findings):
            # Rebuilt, never copied: the item id digests the findings it carries.
            kept.append(
                _with_findings(item.model_copy(update={"findings": ()}), map(_row_of, remaining))
            )
        else:
            kept.append(item)
    return tuple(kept), held


def _oracle_claim_rows(
    instance: PlaybillInstance,
    *,
    coordinate: AcceptedProjectionCoordinate,
    evaluation_time: datetime,
    expiring_within: CanonicalDuration,
    door_events: tuple[tuple[ClaimAttestationEvent, ClaimAttestationEventPayload], ...],
    claims: tuple[ClaimArtifact, ...] | None,
    resolution_statuses: Mapping[str, str] | None,
    verdicts_by_identity: MutableMapping[str, ClaimVerdictResult] | None = None,
    access_profile: CoverageAccessProfile | None = None,
    facts_reader: _AcceptedQueryFactsRead | None = None,
) -> tuple[PlaybillNextItemV1, ...]:
    """The full fold of every row family ``next`` builds about Claims (the rows a hold can park).

    The stored rows (``consumers.next.facts``) serve reads at the head; this
    fold serves what they cannot -- a historical coordinate, a pinned door
    head, a disabled or cold worker -- and is the oracle the stored rows are
    tested against. ``next`` and ``claim_unsure_holds`` both assemble a
    Claim's rows here, so a family added for one reaches the other.
    """

    return (
        *_claim_items(
            instance,
            coordinate=AcceptedCoordinate.from_internal(coordinate),
            evaluation_time=evaluation_time,
            expiring_within=expiring_within,
            door_events=door_events,
            verdicts_by_identity=verdicts_by_identity,
            claims=claims,
            resolution_statuses=resolution_statuses,
            access_profile=access_profile,
        ),
        *_claim_attestation_door_items(
            instance,
            coordinate=coordinate,
            door_events=door_events,
            evaluation_time=evaluation_time,
            access_profile=access_profile,
        ),
        *_claim_dependency_items(
            instance,
            coordinate=coordinate,
            evaluation_time=evaluation_time,
            access_profile=access_profile,
            claims=claims,
            facts_reader=facts_reader,
        ),
        *_snapshot_source_drift_items(
            instance,
            coordinate=coordinate,
            evaluation_time=evaluation_time,
            access_profile=access_profile,
            claims=claims,
            facts_reader=facts_reader,
        ),
    )


def claim_unsure_holds(
    instance: PlaybillInstance,
    *,
    coordinate: AcceptedProjectionCoordinate,
    claims: tuple[ClaimArtifact, ...],
    evaluation_time: datetime,
    resolution_statuses: Mapping[str, str] | None = None,
) -> frozenset[str]:
    """The Claims an ``unsure`` hold parks right now, decided exactly as ``next`` decides.

    The rows are ``next``'s own Claim rows for these Claims and every live
    contender in their slots, so a conflict is decided over all its contenders
    whichever of them the caller asked about; a Claim is held when
    ``_Holds.covers`` parks one of them: a new contender, a revised input,
    newer evidence or a further expiry the attester never saw ends the hold here
    exactly as it returns the row to the queue. With no hold on any of them,
    nothing is folded.
    """

    live = tuple(claim for claim in claims if claim.lifecycle.state == "live")
    if not live:
        return frozenset()
    from cruxible_core.consumers.next.facts import read_heads, served_claim_rows
    from cruxible_core.storage.read_positions import reading_at

    identities = {claim.identity.qualified for claim in live}
    # The caller's coordinate is the one its own verdicts are read at: the holds
    # are read there too (folded once the worker has passed it), at the door head now.
    served = served_claim_rows(
        instance,
        coordinate=coordinate,
        door_head=None,
        evaluation_time=evaluation_time,
        expiring_within=CanonicalDuration(microseconds=DEFAULT_EXPIRING_WITHIN_MICROSECONDS),
        claims=sorted(identities),
    )
    if served is not None:
        return _held_claims(served.rows, served.holds, identities) if served.holds else frozenset()
    heads = read_heads(instance, coordinate=coordinate)
    with reading_at(heads.positions):
        return _folded_holds(
            instance,
            coordinate=coordinate,
            live=live,
            identities=identities,
            door_head=heads.door_root,
            evaluation_time=evaluation_time,
            resolution_statuses=resolution_statuses,
        )


def _folded_holds(
    instance: PlaybillInstance,
    *,
    coordinate: AcceptedProjectionCoordinate,
    live: tuple[ClaimArtifact, ...],
    identities: set[str],
    door_head: str,
    evaluation_time: datetime,
    resolution_statuses: Mapping[str, str] | None,
) -> frozenset[str]:
    """``claim_unsure_holds`` folded at one read's recorded heads."""

    store = instance.claim_attestation_evidence_store()
    population = _with_slot_contenders(instance, coordinate, live)
    if resolution_statuses is None:
        # A conflict row stands on the slot's resolution, exactly as next decides it.
        try:
            resolution_statuses = claim_resolution_statuses(
                instance,
                claims=population,
                at=AcceptedCoordinate.from_internal(coordinate),
                evaluation_time=evaluation_time,
            )
        except CruxibleError:
            resolution_statuses = None
    door_events = store.fold_events(at_head=door_head)
    holds = _Holds(
        instance,
        coordinate=coordinate,
        claims=population,
        door_events=door_events,
        door_history=lambda: store.events(at_head=door_head),
        evaluation_time=evaluation_time,
    )
    if not holds:
        return frozenset()
    rows = _oracle_claim_rows(
        instance,
        coordinate=coordinate,
        evaluation_time=evaluation_time,
        expiring_within=CanonicalDuration(microseconds=DEFAULT_EXPIRING_WITHIN_MICROSECONDS),
        door_events=door_events,
        claims=population,
        resolution_statuses=resolution_statuses,
    )
    return _held_claims(rows, holds, identities)


def _with_slot_contenders(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    claims: tuple[ClaimArtifact, ...],
) -> tuple[ClaimArtifact, ...]:
    """These live Claims and every live Claim sharing a (predicate, Subject) slot: one seek each."""

    context = ClaimVerdictReadContext(instance, coordinate)
    found: dict[str, ClaimArtifact] = {claim.identity.qualified: claim for claim in claims}
    with instance.bind_accepted_projection(coordinate) as projection:
        for claim in claims:
            subject = claim.statement.subject
            for (identity,) in projection.typed.connection.execute(
                LIVE_SELECTED_SLOT_CLAIMS_SQL,
                (
                    subject.artifact_path,
                    claim.statement.predicate,
                    subject.selector.scheme,
                    subject.selector.value,
                ),
            ):
                if str(identity) not in found:
                    found[str(identity)] = context.claim(str(identity))
    return tuple(found[identity] for identity in sorted(found))


def _row_of(finding: PlaybillNextFindingV1) -> PlaybillNextItemV1:
    return _item(
        severity=finding.severity,
        reason=finding.reason,
        subject_identity=finding.subject_identity,
        related_identities=finding.related_identities,
        detail=finding.detail,
        repair=finding.repair,
        repair_requires=finding.repair_requires,
    )


def _item_sort_key(item: PlaybillNextItemV1) -> tuple[int, bytes, bytes, bytes]:
    return (
        _SEVERITY_RANK[item.severity],
        item.subject_identity.encode("utf-8"),
        item.reason.encode("utf-8"),
        item.item_id.encode("ascii"),
    )


def playbill_next_result_digest(result: PlaybillNextResultV2) -> str:
    payload = result.model_dump(mode="json")
    payload.pop("tag")
    payload.pop("result_digest")
    payload.pop("total_items")
    payload.pop("next_cursor")
    payload.pop("delta_since")
    payload.pop("removed_item_ids", None)
    return typed_digest(Sha256Value, NEXT_RESULT_V2_DIGEST_DOMAIN, payload).tagged


@dataclass(frozen=True)
class ResolvedNextTarget:
    """One resolved Subject or Claim ref for narrowed ``next`` and source discovery."""

    kind: Literal["subject", "claim"]
    identity: str
    path: str
    subject_path: str
    claim_id: str | None = None


def resolve_next_ref(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    ref: str,
    *,
    surface: Literal["cli", "mcp", "sdk"] | None = None,
) -> ResolvedNextTarget:
    """Resolve one Subject or Claim reference at ``coordinate`` in O(1) seeks.

    Accepts every Subject and Claim ref spelling ``get`` accepts (``kind/id``,
    ``Subject:kind/id``, aliases, keyed refs, ``kind/id#field``, ``CLM-<prefix>``,
    ``Claim:CLM-...``, artifact paths). Refuses unknown, ambiguous, malformed, or
    non-Subject/non-Claim refs with a named repair.
    """

    from cruxible_client.contracts.repairs import RepairOperation
    from cruxible_core.service.discovery.get import _resolve_slot_single_claim, resolve_get_ref
    from cruxible_core.service.read_refusals import ReadRefusalError

    read_surface: Literal["cli", "mcp", "sdk"] = (
        surface if surface in {"cli", "mcp", "sdk"} else "cli"
    )
    value = ref.strip()
    if not value:
        raise ReadRefusalError(
            "cruxible.get.ref_malformed",
            "ref cannot be empty; expected a Subject (kind/id) or Claim (CLM-... or kind/id#field)",
            candidates=(),
            repair=RepairOperation(operation="cruxible.orient"),
            repair_line=(
                "Pass a Subject ref (kind/id) or Claim ref (CLM-<12+ hex> or kind/id#field), "
                "or omit ref for the full queue"
            ),
            context={"ref": ref},
        )
    resolved = resolve_get_ref(instance, coordinate, value, surface=read_surface)
    if resolved.kind == "subject" and resolved.slot_predicate is not None:
        resolved = _resolve_slot_single_claim(
            instance,
            coordinate,
            resolved,
            detail="summary",
            surface=read_surface,
        )
    if resolved.kind == "subject":
        subject_rel_path = (
            resolved.path
            if resolved.path is not None
            else f"subjects/{resolved.identity.removeprefix('Subject:')}.json"
        )
        return ResolvedNextTarget(
            kind="subject",
            identity=resolved.identity,
            path=subject_rel_path,
            subject_path=subject_rel_path,
            claim_id=None,
        )
    if resolved.kind == "claim":
        claim_id = resolved.identity.removeprefix("Claim:")
        claim_rel_path = resolved.path if resolved.path is not None else claim_path(claim_id)
        with instance.bind_accepted_projection(coordinate) as projection:
            row = projection.typed.connection.execute(
                "SELECT subject_path FROM claims WHERE identity=? LIMIT 1",
                (resolved.identity,),
            ).fetchone()
        if row is not None:
            subject_path = str(row[0])
        else:
            raw = instance.blob_at(coordinate.git_oid, claim_rel_path)
            if raw is None:
                raise NextAcceptedStateInvalid(
                    f"{NextAcceptedStateInvalid.code}: missing accepted claim {resolved.identity}"
                )
            subject_path = parse_claim(raw, path=claim_rel_path).statement.subject.artifact_path
        return ResolvedNextTarget(
            kind="claim",
            identity=resolved.identity,
            path=claim_rel_path,
            subject_path=subject_path,
            claim_id=claim_id,
        )
    raise ReadRefusalError(
        "cruxible.next.ref_unsupported",
        (
            f"{ref!r} resolves to {resolved.identity} ({resolved.kind}); "
            "next can only narrow to a Subject or Claim"
        ),
        candidates=(),
        repair=RepairOperation(operation="cruxible.orient"),
        repair_line=(
            "Pass a Subject ref (kind/id) or Claim ref (CLM-<12+ hex> or kind/id#field), "
            "or omit ref for the full queue"
        ),
        context={
            "ref": ref,
            "resolved_identity": resolved.identity,
            "resolved_kind": resolved.kind,
        },
    )


def target_live_claim_identities(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    target: ResolvedNextTarget,
) -> tuple[str, ...]:
    """Live Claim qualified identities belonging to ``target``: O(target Claims)."""

    with instance.bind_accepted_projection(coordinate) as projection:
        conn = projection.typed.connection
        if target.kind == "claim":
            found = conn.execute(
                "SELECT identity FROM claims WHERE identity=? AND lifecycle='live' LIMIT 1",
                (target.identity,),
            ).fetchone()
            return () if found is None else (str(found[0]),)
        rows = conn.execute(
            "SELECT identity FROM claims "
            "WHERE subject_path=? AND lifecycle='live' "
            "ORDER BY identity",
            (target.subject_path,),
        ).fetchall()
    return tuple(str(row[0]) for row in rows)


def cited_source_ids_for_target(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    target: ResolvedNextTarget,
) -> tuple[str, ...]:
    """Sorted distinct live-cited external source IDs for ``target``: O(target citations)."""

    with instance.bind_accepted_projection(coordinate) as projection:
        conn = projection.typed.connection
        if target.kind == "claim":
            rows = conn.execute(
                "SELECT DISTINCT logical_source_id FROM live_file_citations "
                "INDEXED BY live_file_citations_by_claim "
                "WHERE claim_identity=? ORDER BY logical_source_id",
                (target.identity,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT DISTINCT l.logical_source_id "
                "FROM claims c "
                "JOIN live_file_citations l INDEXED BY live_file_citations_by_claim "
                "  ON l.claim_identity = c.identity "
                "WHERE c.subject_path=? AND c.lifecycle='live' "
                "ORDER BY l.logical_source_id",
                (target.subject_path,),
            ).fetchall()
    return tuple(sorted({str(row[0]) for row in rows}, key=lambda item: item.encode("utf-8")))


def _resolve_coordinate(
    instance: PlaybillInstance,
    at: AcceptedCoordinate | None,
) -> AcceptedProjectionCoordinate:
    if at is None:
        return instance.accepted_coordinate()
    try:
        return instance.resolve_accepted_coordinate(
            git_oid=at.git_oid,
            semantic_root=at.semantic_root,
            generation_root=at.generation_root,
            compiler_digest=at.compiler_digest,
        )
    except ValueError as exc:
        raise NextCoordinateNotAccepted(
            f"{NextCoordinateNotAccepted.code}: coordinate is not accepted"
        ) from exc


def _claim_threshold_evidence(
    instance: PlaybillInstance, *, at: AcceptedProjectionCoordinate
) -> Mapping[str, ClaimLawEvidence]:
    """A lazy law-evidence map; only threshold-bearing Claims need these records."""

    return ClaimVerdictReadContext(instance, at).history().law_evidence


def _claim_attestation_threshold_items(
    instance: PlaybillInstance,
    *,
    coordinate: AcceptedCoordinate,
    evaluation_time: datetime,
    claims: tuple[ClaimArtifact, ...],
    law_evidence: Mapping[str, ClaimLawEvidence],
    door_events: tuple[tuple[ClaimAttestationEvent, ClaimAttestationEventPayload], ...] = (),
) -> tuple[PlaybillNextItemV1, ...]:
    """Emit v4 queue consequences from current independent attestation components."""

    accepted = _resolve_coordinate(instance, coordinate)
    tree = ClaimVerdictReadContext(instance, accepted).tree
    claim_types: dict[str, ClaimType] = {}
    # Each Claim reads only its own events: one pass over the door, not one per Claim.
    door_by_claim: dict[str, list[tuple[ClaimAttestationEvent, ClaimAttestationEventPayload]]] = (
        defaultdict(list)
    )
    for event, payload in door_events:
        door_by_claim[payload.attestation.statement.claim_identity.qualified].append(
            (event, payload)
        )
    items: list[PlaybillNextItemV1] = []
    for claim in sorted(claims, key=lambda item: item.identity.qualified.encode("utf-8")):
        items.extend(
            _claim_threshold_rows(
                instance,
                accepted=accepted,
                tree=tree,
                claim=claim,
                law_evidence=law_evidence,
                claim_types=claim_types,
                evaluation_time=evaluation_time,
                door_events=door_by_claim.get(claim.identity.qualified, ()),
                time_boundaries=None,
            )
        )
    return tuple(items)


def _claim_threshold_rows(
    instance: PlaybillInstance,
    *,
    accepted: AcceptedProjectionCoordinate,
    tree: Mapping[str, bytes],
    claim: ClaimArtifact,
    law_evidence: Mapping[str, ClaimLawEvidence],
    claim_types: dict[str, ClaimType],
    evaluation_time: datetime,
    door_events: Iterable[tuple[ClaimAttestationEvent, ClaimAttestationEventPayload]],
    time_boundaries: set[datetime] | None,
) -> list[PlaybillNextItemV1]:
    """One live Claim's threshold rows, rule by rule: the threshold fold's per-Claim body.

    ``door_events`` may hold any events: only this exact version's examined ones count.
    """

    items: list[PlaybillNextItemV1] = []
    predicate = claim.statement.predicate
    claim_type = claim_types.get(predicate)
    if claim_type is None:
        path = claim_type_path(predicate)
        claim_type = parse_claim_type(tree[path], path=path)
        claim_types[predicate] = claim_type
    policy = claim_type.attestation_consequence_policy
    exact_door = tuple(
        (event, payload)
        for event, payload in door_events
        if payload.attestation.statement.claim_identity == claim.identity
        and payload.attestation.statement.claim_artifact_digest
        == claim_artifact_digest(claim).tagged
        and payload.attestation.statement.attestation_basis == "examined_existing"
    )
    latest_door_by_principal: dict[
        str, tuple[ClaimAttestationEvent, ClaimAttestationEventPayload]
    ] = {}
    for event, payload in exact_door:
        principal_id = payload.attesting_principal_id
        previous = latest_door_by_principal.get(principal_id)
        if previous is None or event.sequence > previous[0].sequence:
            latest_door_by_principal[principal_id] = (event, payload)
    if policy is None:
        return _contradicting_attestation_rows(
            claim,
            claim_type,
            latest=latest_door_by_principal,
            evaluation_time=evaluation_time,
            time_boundaries=time_boundaries,
        )
    evidence = law_evidence.get(claim_path(claim.identity.name))
    if evidence is None:
        raise ProposalIntegrityError("accepted Claim has no reproducible Claim law evidence")
    current = accepted_claim_attestations(
        instance,
        coordinate=accepted,
        tree=tree,
        claim=claim,
    )
    if time_boundaries is not None:
        for item in current:
            time_boundaries.add(item.statement.observed_at)
            if item.statement.valid_until is not None:
                time_boundaries.add(item.statement.valid_until)
        for _event, payload in exact_door:
            time_boundaries.add(payload.attestation.statement.attested_at)
            if payload.attestation.statement.valid_until is not None:
                time_boundaries.add(payload.attestation.statement.valid_until)
    superseded_accepted = frozenset(latest_door_by_principal)
    for rule in policy.rules:
        if rule.minimum_independent_control_components == 0:
            # A zero threshold escalates nothing; the rule is disabled.
            continue
        matching_accepted = tuple(
            item
            for item in current
            if item.current
            and (
                not isinstance(item, AcceptedClaimAttestationEvidence)
                or item.envelope.statement.attestation_basis == "examined_existing"
            )
            and item.attestation_grade == "verified_principal"
            and item.statement.provider_or_principal.kind == "Principal"
            and item.statement.claim_statement_digest
            == claim_statement_digest(claim.statement).tagged
            and item.statement.stance == rule.stance
            and item.statement.provider_or_principal.name not in superseded_accepted
            and item.statement.observed_at <= evaluation_time
            and (item.statement.valid_until is None or evaluation_time < item.statement.valid_until)
        )
        matching_door = tuple(
            payload
            for _event, payload in latest_door_by_principal.values()
            if payload.current_at_append
            and payload.attestation.statement.stance == rule.stance
            and payload.attestation.statement.attested_at <= evaluation_time
            and (
                payload.attestation.statement.valid_until is None
                or evaluation_time < payload.attestation.statement.valid_until
            )
        )
        principal_identities = frozenset(
            (
                *(item.statement.provider_or_principal.name for item in matching_accepted),
                *(item.attesting_principal_id for item in matching_door),
            )
        )
        if len(principal_identities) < rule.minimum_independent_control_components:
            continue
        attestation_digests = tuple(
            sorted(
                (
                    *(item.attestation_digest for item in matching_accepted),
                    *(item.envelope_digest for item in matching_door),
                ),
                key=lambda item: item.encode("ascii"),
            )
        )
        items.append(
            _item(
                severity="warning",
                reason="claim_attestation_threshold_met",
                subject_identity=claim.identity.qualified,
                related_identities=tuple(
                    sorted(
                        (
                            claim.statement.subject.artifact_path,
                            claim_type.identity.qualified,
                        ),
                        key=lambda item: item.encode("utf-8"),
                    )
                ),
                detail={
                    "claim_identity": claim.identity.qualified,
                    "claim_type_identity": claim_type.identity.qualified,
                    "claim_type_digest": claim_type_digest(claim_type).tagged,
                    "rule_id": rule.rule_id,
                    "stance": rule.stance,
                    "independent_control_component_count": len(principal_identities),
                    "minimum_independent_control_components": (
                        rule.minimum_independent_control_components
                    ),
                    "attestation_digests": list(attestation_digests),
                },
                # Enough independent contradiction retires the Claim; any
                # other threshold is resolved by stating it again.
                repair=(
                    PlaybillNextRepairV1(
                        operation="cruxible.claim.retire",
                        operands_to_add=("because",),
                        target=claim.identity.qualified,
                        required_change="resolve_attestation_threshold",
                        arguments={
                            "claim_id": claim.identity.name,
                            "rule_id": rule.rule_id,
                        },
                    )
                    if rule.stance == "contradict"
                    else _restating_repair(
                        "cruxible.write",
                        target=claim.identity.qualified,
                        required_change="resolve_attestation_threshold",
                        arguments={
                            "claim_id": claim.identity.name,
                            "rule_id": rule.rule_id,
                        },
                        set_arguments=_claim_set_arguments(claim, claim_type),
                    )
                ),
            )
        )
    return items


def _contradicting_attestation_rows(
    claim: ClaimArtifact,
    claim_type: ClaimType,
    *,
    latest: Mapping[str, tuple[ClaimAttestationEvent, ClaimAttestationEventPayload]],
    evaluation_time: datetime,
    time_boundaries: set[datetime] | None,
) -> list[PlaybillNextItemV1]:
    """A live Claim's current contradicting examined attestations, with no policy to weigh them.

    Maintainer ruling (2026-10-21): core resurfaces, agents judge. Each
    principal's latest word on this exact version that contradicts it, current
    at the evaluation time, raises one neutral row reusing the contradicting-
    evidence adjudication; the verdict does not move. ``latest`` is this
    version's own events, so the row costs what the Claim's partition holds.
    """

    reason, severity, required_change = _DOOR_REASONS["contradict"]
    set_arguments = _claim_set_arguments(claim, claim_type)
    items: list[PlaybillNextItemV1] = []
    for principal_id in sorted(latest, key=lambda item: item.encode("utf-8")):
        event, payload = latest[principal_id]
        statement = payload.attestation.statement
        if statement.stance != "contradict" or not payload.current_at_append:
            continue
        if time_boundaries is not None:
            time_boundaries.add(statement.attested_at)
            if statement.valid_until is not None:
                time_boundaries.add(statement.valid_until)
        if statement.attested_at > evaluation_time or (
            statement.valid_until is not None and evaluation_time >= statement.valid_until
        ):
            continue
        items.append(
            _item(
                severity=severity,
                reason=reason,
                subject_identity=claim.identity.qualified,
                related_identities=(f"Principal:{principal_id}",),
                detail={
                    "claim_id": claim.identity.name,
                    "claim_artifact_digest": statement.claim_artifact_digest,
                    "attestation_event_digest": event.event_digest,
                    "attestation_envelope_digest": payload.envelope_digest,
                    "attestation_basis": statement.attestation_basis,
                    "stance": statement.stance,
                    "attesting_principal": principal_id,
                    "attested_at": format_datetime(statement.attested_at),
                    "current_at_append": payload.current_at_append,
                },
                # Restate it if it stands, else state what holds or retire it:
                # no Capture to cite, so the authoring door is a plain revision.
                repair=_restating_repair(
                    "cruxible.write",
                    target=claim.identity.qualified,
                    required_change=required_change,
                    arguments=(
                        {"claim_id": claim.identity.name}
                        if set_arguments is not None
                        else {"claim_id": claim.identity.name, "example": "claim-revision"}
                    ),
                    set_arguments=set_arguments,
                ).model_copy(
                    update={
                        "alternatives": (
                            _retire_alternative(claim.identity.qualified, claim.identity.name),
                        )
                    }
                ),
            )
        )
    return items


def _claim_items(
    instance: PlaybillInstance,
    *,
    coordinate: AcceptedCoordinate,
    evaluation_time: datetime,
    expiring_within: CanonicalDuration,
    door_events: tuple[tuple[ClaimAttestationEvent, ClaimAttestationEventPayload], ...] = (),
    verdicts_by_identity: MutableMapping[str, ClaimVerdictResult] | None = None,
    claims: tuple[ClaimArtifact, ...] | None = None,
    resolution_statuses: Mapping[str, str] | None = None,
    access_profile: CoverageAccessProfile | None = None,
) -> tuple[PlaybillNextItemV1, ...]:
    # Claims are instance material: a caller not permitted to see it is told
    # nothing about them -- no identities, values, or verdicts -- exactly as the
    # citation and dependency folds already refuse.
    if access_profile is not None and not access_profile.permits("instance"):
        return ()
    if claims is None:
        listed = service_list_playbill_claims(instance, at=coordinate)
        claims = tuple(_claim_from_view(view) for view in listed.claims)
    claims = tuple(claim for claim in claims if claim.lifecycle.state == "live")
    groups: dict[bytes, list[ClaimArtifact]] = defaultdict(list)
    for claim in claims:
        groups[
            canonical_bytes(
                {
                    "predicate": claim.statement.predicate,
                    "qualifier": claim.statement.qualifier,
                    "subject": claim.statement.subject.model_dump(mode="json"),
                }
            )
        ].append(claim)
    internal = instance.resolve_accepted_coordinate(
        git_oid=coordinate.git_oid,
        semantic_root=coordinate.semantic_root,
        generation_root=coordinate.generation_root,
        compiler_digest=coordinate.compiler_digest,
    )
    claim_types: dict[str, ClaimType | None] = {}
    # The threshold fold reads evidence only for types with a consequence policy.
    # Materializing the whole historical map here costs one read per Claim.
    law_evidence = _claim_threshold_evidence(instance, at=internal)
    items = list(
        _claim_attestation_threshold_items(
            instance,
            coordinate=coordinate,
            evaluation_time=evaluation_time,
            claims=claims,
            law_evidence=law_evidence,
            door_events=door_events,
        )
    )
    for group in groups.values():
        items.extend(
            _claim_slot_rows(
                instance,
                coordinate=coordinate,
                internal=internal,
                group=group,
                resolution_statuses=resolution_statuses,
                verdicts_by_identity=verdicts_by_identity,
                evaluation_time=evaluation_time,
                expiring_within=expiring_within,
                time_boundaries=None,
                claim_types=claim_types,
            )
        )
    return tuple(items)


def _claim_slot_rows(
    instance: PlaybillInstance,
    *,
    coordinate: AcceptedCoordinate,
    internal: AcceptedProjectionCoordinate,
    group: list[ClaimArtifact],
    resolution_statuses: Mapping[str, str] | None,
    verdicts_by_identity: MutableMapping[str, ClaimVerdictResult] | None,
    evaluation_time: datetime,
    expiring_within: CanonicalDuration,
    time_boundaries: set[datetime] | None,
    claim_types: dict[str, ClaimType | None],
) -> list[PlaybillNextItemV1]:
    """One (predicate, qualifier, Subject) slot's rows: the conflict row, else its members'.

    The slot fold's per-group body. A member verdict ``verdicts_by_identity``
    does not hold is evaluated here.
    """

    items: list[PlaybillNextItemV1] = []
    slot = classify_claim_slot(group)
    subject = group[0].statement.subject.artifact_path
    identities = tuple(
        sorted((claim.identity.qualified for claim in group), key=lambda item: item.encode())
    )
    # Two different values in one slot conflict only when the shared
    # semantic resolution -- the ClaimType's cardinality and resolution
    # policy at this evaluation time -- leaves them unresolved; a
    # many-valued predicate or a resolved slot is not a conflict.
    conflicted = slot.resolution == "unresolved" and (
        resolution_statuses is None
        or any(resolution_statuses.get(claim.identity.name) == "conflicted" for claim in group)
    )
    if conflicted:
        discriminator = _qualifier_discriminator(group)
        detail: dict[str, object] = {
            "contender_count": slot.contender_count,
            "predicate": group[0].statement.predicate,
            "qualifier": group[0].statement.qualifier,
        }
        arguments: dict[str, object] = {"claim_ids": list(identities)}
        if discriminator is not None:
            detail["suggested_qualifier_field"] = discriminator
            arguments["qualifier_field"] = discriminator
        conflict_row: PlaybillNextItemV1 | None = _item(
            severity="blocking",
            reason="claim_conflicted",
            subject_identity=subject,
            related_identities=identities,
            detail=detail,
            # No contender is picked here: that decision is the caller's. The
            # row offers one runnable option per contender -- keep it by
            # retiring the others -- and leaves `because` (and the retirement's
            # reason) to the caller. Splitting the slot by a qualifier is the
            # last option, where a field tells the contenders apart. A contest
            # wider than the row's bound keeps the authoring door.
            repair=(
                _contest_repair(subject, identities, arguments)
                if len(identities) <= _MAX_CONTEST_OPTIONS
                else PlaybillNextRepairV1(
                    operation="cruxible.write",
                    target=subject,
                    required_change="revise_claims_into_distinct_qualifiers",
                    arguments=arguments,
                )
            ),
        )
    else:
        conflict_row = None
    # A conflicted slot's members still report their own evidence rows,
    # inside the conflict row rather than hidden behind it.
    member_rows: list[PlaybillNextItemV1] = []
    for claim in group:
        claim_type = _claim_type_at(
            instance, internal.git_oid, claim.statement.predicate, claim_types
        )
        verdict = (
            None
            if verdicts_by_identity is None
            else verdicts_by_identity.get(claim.identity.qualified)
        )
        if verdict is None:
            verdict = service_evaluate_playbill_claim_verdict(
                instance,
                claim_identity=claim.identity.qualified,
                evaluation_time=evaluation_time,
                time_boundaries=time_boundaries,
                at=coordinate,
            ).verdict
            if verdicts_by_identity is not None:
                verdicts_by_identity[claim.identity.qualified] = verdict
        if time_boundaries is not None:
            for expiration in verdict.freshness_expirations:
                time_boundaries.add(expiration.expires_at)
                time_boundaries.add(
                    expiration.expires_at - _expiring_lead(expiration, expiring_within)
                )
        if verdict.verdict == "stale_evidence":
            expired = tuple(
                item for item in verdict.freshness_expirations if evaluation_time >= item.expires_at
            )
            member_rows.append(
                _item(
                    severity="repair",
                    reason="claim_stale_evidence",
                    subject_identity=claim.identity.qualified,
                    related_identities=(subject,),
                    detail={
                        "expired_capture_digests": [item.capture_digest for item in expired],
                        # A hold made after this instant saw every expiry here.
                        "last_expired_at": format_datetime(
                            max((item.expires_at for item in expired), default=None)
                        ),
                        "predicate": claim.statement.predicate,
                        "verdict": verdict.verdict,
                    },
                    repair=_evidence_repair(
                        "cruxible.rebind",
                        target=claim.identity.qualified,
                        required_change="recapture_expired_evidence",
                        claim_id=claim.identity.name,
                        claim_type=claim_type,
                        set_arguments=_claim_set_arguments(claim, claim_type),
                        cited_contracts=_capture_contract_names(
                            instance, internal, (item.capture_digest for item in expired)
                        ),
                    ),
                )
            )
            continue
        if verdict.verdict in {
            "supported",
            "contradicted",
            "unresolved",
        }:
            supporting = set(verdict.supporting_evidence_digests)
            current_support_expirations = tuple(
                item
                for item in verdict.freshness_expirations
                if item.capture_digest in supporting and evaluation_time < item.expires_at
            )
            # Each Capture is expiring within its own lead (the request's, at
            # most a quarter of its horizon); the row stands only while every
            # current support is.
            within = tuple(
                item.expires_at - _expiring_lead(item, expiring_within) <= evaluation_time
                for item in current_support_expirations
            )
            expiring = current_support_expirations if within and all(within) else ()
            if expiring:
                member_rows.append(
                    _item(
                        severity="warning",
                        reason="evidence_expiring",
                        subject_identity=claim.identity.qualified,
                        related_identities=(subject,),
                        detail={
                            "expirations": [item.model_dump(mode="json") for item in expiring],
                            "predicate": claim.statement.predicate,
                        },
                        repair=_evidence_repair(
                            "cruxible.rebind",
                            target=claim.identity.qualified,
                            required_change="recapture_expiring_evidence",
                            claim_id=claim.identity.name,
                            claim_type=claim_type,
                            set_arguments=_claim_set_arguments(claim, claim_type),
                            cited_contracts=_capture_contract_names(
                                instance, internal, (item.capture_digest for item in expiring)
                            ),
                        ),
                    )
                )
        # A Claim not yet in effect is not uncovered: its evidence is judged
        # when its interval begins, not before.
        if verdict.verdict != "uncovered" or verdict.currency == "not_applicable":
            continue
        admitted_roles = _role_unadmitted(claim_type, claim.statement.role)
        member_rows.append(
            _item(
                severity="repair",
                reason="claim_uncovered",
                subject_identity=claim.identity.qualified,
                related_identities=(subject,),
                detail={
                    "subject": subject,
                    "currency": verdict.currency,
                    "predicate": claim.statement.predicate,
                    "verdict": verdict.verdict,
                    "policy_hint": (
                        "Review the ClaimType evidence_admission_policy; empty or "
                        "mismatched rules commonly leave a Claim uncovered."
                        if admitted_roles is None
                        else f"This is a {claim.statement.role} Claim, and the "
                        "ClaimType's evidence rules admit only "
                        f"{', '.join(admitted_roles)}: no evidence covers it in this role. "
                        "Restate it in an admitted role, or change the evidence rules."
                    ),
                },
                # A role no rule admits stays uncovered whatever it cites, so
                # the repair reads the ClaimType's rules instead of restating it.
                repair=(
                    _evidence_repair(
                        "cruxible.rebind",
                        target=claim.identity.qualified,
                        required_change="add_admissible_evidence",
                        claim_id=claim.identity.name,
                        claim_type=claim_type,
                        set_arguments=_claim_set_arguments(claim, claim_type),
                    )
                    if admitted_roles is None
                    else PlaybillNextRepairV1(
                        operation="cruxible.get",
                        target=claim.identity.qualified,
                        required_change="admit_claim_role_or_restate",
                        arguments={"ref": f"ClaimType:{claim.statement.predicate}"},
                        alternatives=(
                            _retire_alternative(claim.identity.qualified, claim.identity.name),
                        ),
                    )
                ),
            )
        )
    if conflict_row is None:
        items.extend(member_rows)
    else:
        items.append(_with_findings(conflict_row, member_rows) if member_rows else conflict_row)
    return items


def _contest_repair(
    subject: str, identities: tuple[str, ...], arguments: Mapping[str, object]
) -> PlaybillNextRepairV1:
    """One option per contender: keep it by retiring the others; then the qualifier split.

    Two contenders retire one Claim (`retire`); more retire all but one in a
    single write. The primary is the first contender's option only by order:
    the row's ``required_change`` (``choose_contender``) says it is a choice.
    """

    options: list[PlaybillNextRepairV1] = []
    for keep in identities:
        others = [other.removeprefix("Claim:") for other in identities if other != keep]
        options.append(
            PlaybillNextRepairV1(
                operation="cruxible.claim.retire",
                operands_to_add=("because",),
                target=keep,
                required_change="choose_contender",
                arguments={"claim_id": others[0]},
            )
            if len(others) == 1
            else PlaybillNextRepairV1(
                operation="cruxible.write",
                operands_to_add=("because",),
                target=keep,
                required_change="choose_contender",
                arguments={"changes": [{"op": "retire", "target": other} for other in others]},
            )
        )
    if "qualifier_field" in arguments:
        options.append(
            PlaybillNextRepairV1(
                operation="cruxible.write",
                target=subject,
                required_change="revise_claims_into_distinct_qualifiers",
                arguments=dict(arguments),
            )
        )
    return options[0].model_copy(update={"alternatives": tuple(options[1:])})


def _qualifier_discriminator(claims: list[ClaimArtifact]) -> str | None:
    """Name the first field whose scalar values separate all semantic contenders."""

    contender_values: dict[bytes, Mapping[str, object]] = {}
    for claim in claims:
        if not isinstance(claim.statement.object, LiteralClaimObject):
            return None
        value = claim.statement.object.value
        if not isinstance(value, Mapping):
            return None
        contender_values.setdefault(
            canonical_bytes(claim.statement.object.model_dump(mode="json")), value
        )
    common = set.intersection(*(set(value) for value in contender_values.values()))
    ordered_fields = sorted(common, key=lambda item: item.encode("utf-8"))
    for field in ordered_fields:
        values = tuple(value[field] for value in contender_values.values())
        if not all(item is None or isinstance(item, (bool, int, str)) for item in values):
            continue
        if len({canonical_bytes(item) for item in values}) == len(values):
            return field
    return None


@dataclass(frozen=True)
class _CitationCommitment:
    citation_id: str
    commitment_digest: str
    byte_length: int
    claim_identity: str
    source_id: str | None
    source_digest: str | None
    original_start: int | None = None
    original_end: int | None = None
    lineage_note: CitationLineageNote | None = None
    # The `set` that restates the citing Claim, as sorted items, when it can.
    set_arguments: tuple[tuple[str, object], ...] | None = None
    # The heading path a section citation was taken at, so a re-bind names it.
    section: tuple[str, ...] | None = None
    # What the citing Claim is about: its Subject's artifact path and field.
    subject_path: str | None = None
    predicate: str | None = None
    # Whether the cited source is a foreign workspace file or a CAS snapshot, plus
    # the canonical snapshot selector JSON for incremental drift checks.
    source_kind: Literal["foreign", "snapshot"] | None = None
    selector_json: str | None = None
    whole: bool = False


@dataclass(frozen=True)
class _UnavailableCitation:
    """A live Claim's citation whose cited Capture envelope the store cannot
    produce right now (missing, corrupt, or refused).

    A direct byte read of the Capture still refuses; the citation inventory a
    workspace observation walks instead names it unavailable and answers the
    rest of the inventory normally, the same principle a damaged body's
    ``evidence_unavailable`` row already follows.
    """

    citation_id: str
    capture_digest: str
    claim_identity: str


@dataclass(frozen=True)
class CitationInventory:
    """Citation commitments a workspace observation reads, by citation id, and
    the ones whose cited Capture envelope could not be read."""

    by_id: Mapping[str, _CitationCommitment]
    unavailable: tuple[_UnavailableCitation, ...] = ()


def _source_selection_span(envelope: object) -> tuple[int, int] | None:
    """Read the accepted original byte window without inferring a locator."""

    source = getattr(envelope, "source", None)
    if not isinstance(source, ExternalSourceReference):
        return None
    selector = source.selector
    if not isinstance(selector, Mapping):
        return None
    window = selector.get("working_selection") or selector.get("snapshot_selection") or selector
    if not isinstance(window, Mapping):
        return None
    start, end = window.get("start_byte"), window.get("end_byte")
    if (
        not isinstance(start, int)
        or isinstance(start, bool)
        or not isinstance(end, int)
        or isinstance(end, bool)
        or not 0 <= start <= end
    ):
        return None
    return start, end


def _citation_commitments(
    instance: PlaybillInstance,
    *,
    coordinate: AcceptedCoordinate,
    evaluation_time: datetime,
    claims: tuple[ClaimArtifact, ...] | None = None,
    facts_reader: _AcceptedQueryFactsRead | None = None,
) -> CitationInventory:
    population = (
        (
            _claim_from_view(view)
            for view in service_list_playbill_claims(instance, at=coordinate).claims
        )
        if claims is None
        else iter(claims)
    )
    internal_coordinate = instance.resolve_accepted_coordinate(
        git_oid=coordinate.git_oid,
        semantic_root=coordinate.semantic_root,
        generation_root=coordinate.generation_root,
        compiler_digest=coordinate.compiler_digest,
    )
    store = instance.body_store()
    result: dict[str, _CitationCommitment] = {}
    citation_claim_types: dict[str, ClaimType | None] = {}
    facts = (
        build_accepted_query_facts(instance, coordinate=internal_coordinate)
        if facts_reader is None
        else facts_reader.build()
    )
    subjects = {subject.path: subject for subject in facts.subjects}
    providers = {provider.identity.qualified: provider for provider in facts.providers}
    visible_claims = {
        row.accepted.claim.identity.qualified
        for row in facts.claims
        if claim_row_visibility(
            row,
            subject=subjects.get(row.subject_path),
            providers=providers,
            policy=PROJECTION_VISIBILITY_POLICY,
            evaluation_time=evaluation_time,
        )
        is not None
    }
    unavailable: list[_UnavailableCitation] = []
    try:
        for claim in population:
            if claim.lifecycle.state != "live" or claim.identity.qualified not in visible_claims:
                continue
            commitments, claim_unavailable = claim_citation_commitments(
                instance,
                claim=claim,
                coordinate=internal_coordinate,
                store=store,
                claim_types=citation_claim_types,
            )
            for commitment in commitments:
                result[commitment.citation_id] = commitment
            unavailable.extend(claim_unavailable)
    except Exception as exc:
        raise NextAcceptedStateInvalid(
            f"{NextAcceptedStateInvalid.code}: citation inventory is invalid"
        ) from exc
    return CitationInventory(by_id=result, unavailable=tuple(unavailable))


_CITATION_READER = BodyAccessContext(principal_id="playbill-next", can_read_body=True)
_UNSET_SET_ARGUMENTS = object()


def _claim_predecessor_citation_filter(
    instance: PlaybillInstance,
    *,
    claim: ClaimArtifact,
    coordinate: AcceptedProjectionCoordinate,
    history_reader: Any = None,
) -> tuple[CitationLineageNote | None, frozenset[str]]:
    """Return ``(lineage_note, excluded_predecessor_captures)`` for one live Claim."""

    predecessor_digest = claim.lifecycle.predecessor_digest
    if predecessor_digest is None:
        return None, frozenset()
    predecessor = _historical_claim_artifact(
        instance,
        coordinate=coordinate,
        identity=claim.identity.qualified,
        digest=predecessor_digest,
        history_reader=history_reader,
    )
    if predecessor is None:
        return "predecessor_unresolved", frozenset()
    if claim.statement != _statement_with_claim_type_digest(
        predecessor.statement, claim.statement.claim_type_digest
    ):
        return None, frozenset(predecessor.backing.capture_digests)
    return None, frozenset()


def _citation_commitment_for_use(
    claim: ClaimArtifact,
    *,
    citation_id: str,
    cap_digest: str,
    citation_role: str | None,
    effective_captures: AbstractSet[str],
    lineage_note: CitationLineageNote | None,
    store: Any,
    get_set_arguments: Callable[[], tuple[tuple[str, object], ...] | None],
    source_ref_kind: str | None = None,
) -> tuple[_CitationCommitment | None, _UnavailableCitation | None]:
    """Build one citation commitment (or unavailable record) reusing immutable Capture metadata."""

    # A located section is a copy, so it does not have to contribute to
    # the verdict. Its location still commits to drift: located own words
    # (self_source) or an older pair's located copy (independent). A copy
    # with no section label (unlocated own words) drops out below.
    location_copy = citation_role == "copy"
    if cap_digest not in effective_captures and not location_copy:
        return None, None
    if (
        cap_digest not in effective_captures
        and location_copy
        and source_ref_kind is not None
        and source_ref_kind != "external"
    ):
        # Non-external copy captures (e.g. unlocated own-words CAS captures) can never
        # carry an ExternalSourceReference section label. Check presence via the landing
        # index without reading or parsing Capture envelope bytes from CAS.
        from cruxible_core.storage.read_positions import body_present

        present = body_present(store, cap_digest)
        if present is False:
            return (
                None,
                _UnavailableCitation(
                    citation_id=citation_id,
                    capture_digest=cap_digest,
                    claim_identity=claim.identity.qualified,
                ),
            )
        if present is True:
            return None, None
    # Present as of the read's landing position, or missing to it.
    try:
        envelope = capture_envelope(store, cap_digest, access=_CITATION_READER)
    except CruxibleError:
        return (
            None,
            _UnavailableCitation(
                citation_id=citation_id,
                capture_digest=cap_digest,
                claim_identity=claim.identity.qualified,
            ),
        )
    selector = (
        envelope.source.selector if isinstance(envelope.source, ExternalSourceReference) else None
    )
    window = (
        selector.get("working_selection") or selector.get("snapshot_selection") or selector
        if isinstance(selector, Mapping)
        else None
    )
    label = window.get("section") if isinstance(window, Mapping) else None
    whole = bool(window.get("whole")) if isinstance(window, Mapping) else False
    if cap_digest not in effective_captures and not isinstance(label, Mapping):
        return None, None
    heading_path = label.get("path") if isinstance(label, Mapping) else None
    source_id: str | None = None
    source_digest: str | None = None
    source_kind: Literal["foreign", "snapshot"] | None = None
    selector_json: str | None = None
    if (
        isinstance(envelope.source, ExternalSourceReference)
        and envelope.source.coordinate_type
        in (FOREIGN_SOURCE_COORDINATE_TYPE, SNAPSHOT_SOURCE_COORDINATE_TYPE)
        and isinstance(envelope.source.coordinate, Mapping)
    ):
        observed_digest = envelope.source.coordinate.get("source_content_digest")
        if isinstance(observed_digest, str):
            try:
                Sha256Value.from_tagged(observed_digest)
            except ValueError:
                pass
            else:
                source_id = envelope.source.source_identity
                source_digest = observed_digest
                if envelope.source.coordinate_type == SNAPSHOT_SOURCE_COORDINATE_TYPE:
                    source_kind = "snapshot"
                    snap_sel = (
                        selector.get("snapshot_selection")
                        if isinstance(selector, Mapping)
                        else None
                    )
                    if isinstance(snap_sel, Mapping):
                        selector_json = canonical_json(snap_sel)
                else:
                    source_kind = "foreign"
    selection_span = _source_selection_span(envelope)
    return (
        _CitationCommitment(
            citation_id=citation_id,
            commitment_digest=envelope.commitment.digest,
            byte_length=envelope.commitment.byte_length or 0,
            claim_identity=claim.identity.qualified,
            source_id=source_id,
            source_digest=source_digest,
            original_start=None if selection_span is None else selection_span[0],
            original_end=None if selection_span is None else selection_span[1],
            lineage_note=lineage_note,
            subject_path=claim.statement.subject.artifact_path,
            predicate=claim.statement.predicate,
            source_kind=source_kind,
            selector_json=selector_json,
            whole=whole,
            section=(
                tuple(str(item) for item in heading_path)
                if isinstance(heading_path, list | tuple)
                else None
            ),
            set_arguments=get_set_arguments(),
        ),
        None,
    )


def claim_citation_commitments(
    instance: PlaybillInstance,
    *,
    claim: ClaimArtifact,
    coordinate: AcceptedProjectionCoordinate,
    store: Any,
    claim_types: dict[str, ClaimType | None],
    effective_captures_override: set[str] | None = None,
    read_context: Any = None,
    history_reader: Any = None,
    include_accepted_inline: bool | None = None,
    staged_live_attachments: Sequence[Any] | None = None,
    set_arguments: object = _UNSET_SET_ARGUMENTS,
) -> tuple[tuple[_CitationCommitment, ...], tuple[_UnavailableCitation, ...]]:
    """One live Claim's citation commitments: what each effective citation committed to.

    Reads the Claim's law record, its predecessor version when it has one, and
    the Capture envelope of each effective citation (reusing immutable Capture
    metadata by digest). ``claim_types`` is a per-caller ClaimType memo for the
    restating ``set`` arguments, which are prepared at most once per Claim.

    A citation whose cited Capture envelope cannot be read -- missing,
    corrupt, or refused -- is named in the second tuple instead of raising:
    the rest of the Claim's citations are still read and returned in the
    first. Nothing extra is read to tell those apart; the read that already
    has to happen is the one that fails.
    """

    lineage_note: CitationLineageNote | None = None
    if effective_captures_override is not None:
        effective_captures = set(effective_captures_override)
    else:
        path = claim_path(claim.identity.name)
        if read_context is not None:
            evidence = read_context.history().law_evidence.get(path)
            if evidence is None:
                raise ProposalIntegrityError(
                    "accepted Claim has no reproducible Claim law evidence"
                )
        else:
            evidence = _claim_law_evidence(
                instance,
                path=path,
                at=coordinate,
            )
        from cruxible_core.service.evidence.attachments import (
            active_attachment_verdict_captures,
        )

        effective_captures = {item.capture_digest for item in evidence.verdict_captures}
        effective_captures.update(
            item.capture_digest
            for item in active_attachment_verdict_captures(
                instance,
                coordinate,
                claim.identity.qualified,
                history=history_reader,
                note_paths=None if read_context is None else read_context.note_paths,
            )
        )
        lineage_note, excluded_predecessor = _claim_predecessor_citation_filter(
            instance,
            claim=claim,
            coordinate=coordinate,
            history_reader=history_reader,
        )
        if excluded_predecessor:
            effective_captures.difference_update(excluded_predecessor)
    citation_rows: list[tuple[str, str, str | None, str | None]]
    use_accepted_inline = (
        effective_captures_override is None
        if include_accepted_inline is None
        else include_accepted_inline
    )
    if use_accepted_inline and isinstance(instance, PlaybillInstance):
        with instance.bind_accepted_projection(coordinate) as projection:
            citation_rows = [
                (
                    str(use_key),
                    str(cap_digest),
                    None if role is None else str(role),
                    None if src_kind is None else str(src_kind),
                )
                for use_key, cap_digest, role, src_kind in projection.typed.connection.execute(
                    "SELECT u.use_key, u.capture_digest, u.role, "
                    "(SELECT s.kind FROM captures c "
                    "CROSS JOIN source_references s ON s.source_ref_key = c.source_ref_key "
                    "WHERE c.capture_digest = u.capture_digest LIMIT 1) "
                    "FROM citation_uses u "
                    "WHERE u.owner_kind='Claim' AND u.owner_key=? ORDER BY u.use_key",
                    (claim.identity.qualified,),
                )
            ]
        seen_ids = {row[0] for row in citation_rows}
        for ref in claim_citation_references(claim):
            if ref.citation_id not in seen_ids:
                citation_rows.append(
                    (ref.citation_id, ref.capture_digest, getattr(ref, "role", None), None)
                )
    else:
        citation_rows = [
            (ref.citation_id, ref.capture_digest, getattr(ref, "role", None), None)
            for ref in claim_citation_references(claim)
        ]
        seen_ids = {row[0] for row in citation_rows}
        if staged_live_attachments is not None:
            for att in staged_live_attachments:
                for cit in att.backing.citations:
                    if cit.citation_id not in seen_ids:
                        seen_ids.add(cit.citation_id)
                        citation_rows.append((cit.citation_id, cit.capture_digest, cit.role, None))
        elif isinstance(instance, PlaybillInstance):
            with instance.bind_accepted_projection(coordinate) as projection:
                for use_key, cap_digest, role in projection.typed.connection.execute(
                    "SELECT u.citation_id, u.capture_digest, u.role "
                    "FROM claim_evidence_uses u "
                    "JOIN claim_evidence ce ON ce.identity = u.evidence_identity "
                    "WHERE ce.lifecycle = 'live' AND ce.claim_identity = ? "
                    "ORDER BY u.citation_id",
                    (claim.identity.qualified,),
                ):
                    use_id = str(use_key)
                    if use_id not in seen_ids:
                        seen_ids.add(use_id)
                        citation_rows.append(
                            (use_id, str(cap_digest), None if role is None else str(role), None)
                        )
    # Prepare Claim-level repair arguments once per Claim, never once per citation.
    set_args_loaded = set_arguments is not _UNSET_SET_ARGUMENTS
    cached_set_args: tuple[tuple[str, object], ...] | None = (
        cast(tuple[tuple[str, object], ...] | None, set_arguments) if set_args_loaded else None
    )

    def _get_set_arguments() -> tuple[tuple[str, object], ...] | None:
        nonlocal set_args_loaded, cached_set_args
        if not set_args_loaded:
            restated = _claim_set_arguments(
                claim,
                _claim_type_at(
                    instance,
                    coordinate.git_oid,
                    claim.statement.predicate,
                    claim_types,
                ),
            )
            cached_set_args = None if restated is None else tuple(sorted(restated.items()))
            set_args_loaded = True
        return cached_set_args

    commitments: list[_CitationCommitment] = []
    unavailable: list[_UnavailableCitation] = []
    for citation_id, cap_digest, citation_role, source_ref_kind in citation_rows:
        commitment, missing = _citation_commitment_for_use(
            claim,
            citation_id=citation_id,
            cap_digest=cap_digest,
            citation_role=citation_role,
            effective_captures=effective_captures,
            lineage_note=lineage_note,
            store=store,
            get_set_arguments=_get_set_arguments,
            source_ref_kind=source_ref_kind,
        )
        if commitment is not None:
            commitments.append(commitment)
        elif missing is not None:
            unavailable.append(missing)
    return tuple(commitments), tuple(unavailable)


def _historical_claim_artifact(
    instance: PlaybillInstance,
    *,
    coordinate: AcceptedProjectionCoordinate,
    identity: str,
    digest: str,
    history_reader: Any = None,
) -> ClaimArtifact | None:
    """Read one exact retained ClaimArtifact without resolving its historical coordinate."""

    from cruxible_client.contracts.content_memo import is_sealed, seal

    if history_reader is not None:
        location = history_reader.artifact(digest, identity=identity)
        if location is None:
            return None
        generation = history_reader.generation(location.occurrence_sequence)
    else:
        with instance.accepted_history_reader(
            at=AcceptedCoordinate.from_internal(coordinate)
        ) as history:
            location = history.artifact(digest, identity=identity)
            if location is None:
                return None
            generation = history.generation(location.occurrence_sequence)
    memo = getattr(instance, "parsed_claim_memo", None)
    if memo is not None:
        cached = memo.get((location.path, digest))
        if isinstance(cached, ClaimArtifact) and cached.identity.qualified == identity:
            return cached
    raw = instance.blob_at(generation.git_oid, location.path)
    if raw is None:
        return None
    claim = parse_claim(raw, path=location.path)
    if claim.identity.qualified != identity or claim_artifact_digest(claim).tagged != digest:
        raise ProposalIntegrityError("historical Claim differs from its indexed identity or digest")
    if memo is not None and (is_sealed(claim) or seal(claim)):
        memo.put((location.path, digest), claim, weight=len(raw) * 5 + len(location.path))
    return claim


def _historical_claim(
    instance: PlaybillInstance,
    *,
    coordinate: AcceptedProjectionCoordinate,
    identity: str,
    digest: str,
) -> tuple[ClaimArtifact, AcceptedProjectionCoordinate] | None:
    """Read one exact retained version, regardless of unrelated generation count."""
    with instance.accepted_history_reader(
        at=AcceptedCoordinate.from_internal(coordinate)
    ) as history:
        location = history.artifact(digest, identity=identity)
        if location is None:
            return None
        generation = history.generation(location.occurrence_sequence)
    raw = instance.blob_at(generation.git_oid, location.path)
    if raw is None:
        return None
    claim = parse_claim(raw, path=location.path)
    if claim.identity.qualified != identity or claim_artifact_digest(claim).tagged != digest:
        raise ProposalIntegrityError("historical Claim differs from its indexed identity or digest")
    return claim, instance.coordinate_for_oid(generation.git_oid)


def _bounded_claim_lineages(
    instance: PlaybillInstance,
    *,
    coordinate: AcceptedProjectionCoordinate,
    current_claims: Mapping[str, ClaimArtifact],
    max_nodes: int = MAX_DEPENDENCY_LINEAGE_NODES,
    history_reader: Any = None,
) -> tuple[dict[str, tuple[str, ...]], frozenset[str]]:
    """Follow indexed predecessors, at most ``max_nodes`` for each lineage.

    Unrelated generations consume no traversal budget, and neither do other
    Claims' lineages: whether one lineage is complete depends on its own length
    alone, so it can be decided for one Claim without reading the others.
    """
    lineages: dict[str, tuple[str, ...]] = {}
    incomplete: set[str] = set()
    for path, current in sorted(current_claims.items()):
        remaining = max_nodes
        found = {claim_artifact_digest(current).tagged}
        expected = current.lifecycle.predecessor_digest
        while expected is not None and remaining > 0 and expected not in found:
            remaining -= 1
            historical = _historical_claim_artifact(
                instance,
                coordinate=coordinate,
                identity=current.identity.qualified,
                digest=expected,
                history_reader=history_reader,
            )
            if historical is None:
                break
            found.add(expected)
            expected = historical.lifecycle.predecessor_digest
        if expected is not None:
            incomplete.add(path)
        lineages[path] = tuple(sorted(found))
    return lineages, frozenset(incomplete)


@dataclass(frozen=True)
class _AttestationLineageArtifact:
    claim: ClaimArtifact
    artifact_digest: str
    tree: Mapping[str, bytes]
    coordinate: AcceptedProjectionCoordinate | None = None
    effective_claim: ClaimArtifact | None = None


def _attestation_claim_lineage(
    instance: PlaybillInstance,
    *,
    coordinate: AcceptedProjectionCoordinate,
    claim_identity: str,
) -> tuple[tuple[_AttestationLineageArtifact, ...], bool]:
    """Recover one Claim lineage at the request coordinate, oldest first."""

    from cruxible_core.service.evidence.attachments import claim_with_active_attachments

    path = claim_path(claim_identity)
    current_tree = ClaimVerdictReadContext(instance, coordinate).tree
    raw = current_tree.get(path)
    if raw is None:
        return (), True
    current = parse_claim(raw, path=path)
    effective_current = claim_with_active_attachments(instance, coordinate, current)
    found = [
        _AttestationLineageArtifact(
            claim=current,
            artifact_digest=claim_artifact_digest(current).tagged,
            tree=current_tree,
            coordinate=coordinate,
            effective_claim=effective_current,
        )
    ]
    expected = current.lifecycle.predecessor_digest
    seen = {found[0].artifact_digest}
    while (
        expected is not None and len(found) < MAX_DEPENDENCY_LINEAGE_NODES and expected not in seen
    ):
        historical = _historical_claim(
            instance, coordinate=coordinate, identity=current.identity.qualified, digest=expected
        )
        if historical is None:
            break
        predecessor, predecessor_coordinate = historical
        found.append(
            _AttestationLineageArtifact(
                claim=predecessor,
                artifact_digest=expected,
                tree=ClaimVerdictReadContext(instance, predecessor_coordinate).tree,
                coordinate=predecessor_coordinate,
                effective_claim=predecessor,
            )
        )
        seen.add(expected)
        expected = predecessor.lifecycle.predecessor_digest
    return tuple(reversed(found)), expected is not None


def _attestation_resolving_accounts(
    instance: PlaybillInstance,
    *,
    lineage: tuple[_AttestationLineageArtifact, ...],
    law_by_artifact: Mapping[tuple[str, str], ClaimLawEvidence],
) -> tuple[dict[str, tuple[CaptureAdmissionAccountV1, ...]], bool]:
    """Select immutable accounts under authored/rederivation authority law."""

    if not lineage:
        return {}, True
    path = claim_path(lineage[-1].claim.identity.name)
    authority_digest: str | None = None
    predecessor: _AttestationLineageArtifact | None = None
    accounts_by_authority: dict[str, tuple[CaptureAdmissionAccountV1, ...]] = {}
    artifact_accounts: dict[str, tuple[CaptureAdmissionAccountV1, ...]] = {}
    incomplete = False
    for artifact in lineage:
        mechanically_rederived = False
        if predecessor is not None:
            mechanically_rederived = _is_claim_type_rederivation(
                artifact.claim,
                predecessor=predecessor.claim,
                claim_type_digest=artifact.claim.statement.claim_type_digest,
                claim_type_identity=artifact.claim.statement.claim_type,
            )
        if authority_digest is None or not mechanically_rederived:
            authority_digest = artifact.artifact_digest
        if authority_digest not in accounts_by_authority:
            authority = next(item for item in lineage if item.artifact_digest == authority_digest)
            law = law_by_artifact.get((path, authority_digest))
            if law is None:
                accounts_by_authority[authority_digest] = ()
                incomplete = True
            else:
                try:
                    accounts_by_authority[authority_digest] = _claim_admission_accounts(
                        instance,
                        claim=authority.effective_claim or authority.claim,
                        tree=authority.tree,
                        law=law,
                        coordinate=authority.coordinate,
                    )
                except (CruxibleError, ValueError):
                    accounts_by_authority[authority_digest] = ()
                    incomplete = True
        accounts = accounts_by_authority[authority_digest]
        if (
            artifact is lineage[-1]
            and artifact.effective_claim is not None
            and artifact.effective_claim is not artifact.claim
            and authority_digest != artifact.artifact_digest
        ):
            # Mechanical ClaimType rederivation preserves the predecessor's
            # authority accounts for inline citations while active attachments
            # live at the current coordinate and still resolve door attestations.
            current_law = law_by_artifact.get(
                (path, artifact.artifact_digest)
            ) or law_by_artifact.get((path, authority_digest))
            if current_law is None:
                incomplete = True
            else:
                try:
                    current_accounts = _claim_admission_accounts(
                        instance,
                        claim=artifact.effective_claim,
                        tree=artifact.tree,
                        law=current_law,
                        coordinate=artifact.coordinate,
                    )
                except (CruxibleError, ValueError):
                    incomplete = True
                else:
                    seen_ids = {item.citation_id for item in accounts}
                    accounts = (
                        *accounts,
                        *(item for item in current_accounts if item.citation_id not in seen_ids),
                    )
        artifact_accounts[artifact.artifact_digest] = accounts
        predecessor = artifact
    return artifact_accounts, incomplete


class _ObservedContents:
    """Each Capture's observed-content identity, read once per request.

    An accepted (cited) Capture is answered from the evidence index; any other
    from its envelope. A Capture that cannot be read keys as itself.
    """

    def __init__(self, instance: PlaybillInstance, coordinate: AcceptedProjectionCoordinate):
        self._instance = instance
        self._coordinate = coordinate
        self._known: dict[str, tuple[str, str]] = {}

    def _read(self, capture_digest: str) -> tuple[str, str]:
        found = self._known.get(capture_digest)
        if found is not None:
            return found
        row = None
        with self._instance.bind_accepted_projection(self._coordinate) as projection:
            row = projection.typed.connection.execute(
                "SELECT observed_content_digest, evidence_commitment_digest FROM captures "
                "WHERE capture_digest=?",
                (capture_digest,),
            ).fetchone()
        if row is not None:
            found = (str(row[0]), str(row[1]))
        else:
            try:
                envelope = parse_capture_envelope(
                    read_body(
                        self._instance.body_store(),
                        capture_digest,
                        access=BodyAccessContext(principal_id="playbill-next", can_read_body=True),
                    )
                )
            except (OSError, CruxibleError, ValueError):
                found = (capture_digest, capture_digest)
            else:
                found = (observed_content(envelope).digest, envelope.commitment.digest)
        self._known[capture_digest] = found
        return found

    def digest(self, capture_digest: str) -> str:
        return self._read(capture_digest)[0]

    def commitment(self, capture_digest: str) -> str:
        return self._read(capture_digest)[1]


def _claim_attestation_door_items(
    instance: PlaybillInstance,
    *,
    coordinate: AcceptedProjectionCoordinate,
    door_events: tuple[tuple[ClaimAttestationEvent, ClaimAttestationEventPayload], ...],
    evaluation_time: datetime,
    access_profile: CoverageAccessProfile | None = None,
) -> tuple[PlaybillNextItemV1, ...]:
    """Fold new-capture memberships against immutable acceptance-time accounts.

    Only attestations current at the evaluation time count, exactly as for the
    attestation threshold: one not yet made, or past its ``valid_until``, asks
    nothing of anyone.
    """

    if access_profile is not None and not access_profile.permits("instance"):
        return ()
    door_claim_types: dict[str, ClaimType | None] = {}

    from cruxible_client.contracts.claim_attestations import claim_attestation_v2_envelope_digest

    observations: list[tuple[ClaimAttestation, str | None, bool | None]] = [
        (payload.attestation, event.event_digest, payload.current_at_append)
        for event, payload in door_events
    ]
    seen = {claim_attestation_v2_envelope_digest(envelope) for envelope, _, _ in observations}
    with instance.bind_accepted_projection(coordinate) as projection:
        accepted = projection.typed.claim_attestations(basis="new_capture")
    observations.extend(
        (envelope, None, None)
        for envelope in accepted
        if claim_attestation_v2_envelope_digest(envelope) not in seen
    )
    if not observations:
        return ()
    law_by_artifact = _claim_law_evidence_by_artifact_index(instance, at=coordinate)
    fold = _DoorFold(
        instance,
        coordinate,
        law_by_artifact=lambda: law_by_artifact,
        claim_types=door_claim_types,
    )
    items: list[PlaybillNextItemV1] = []
    for envelope, event_digest, current_at_append in observations:
        items.extend(
            fold.rows(
                envelope,
                event_digest=event_digest,
                current_at_append=current_at_append,
                evaluation_time=evaluation_time,
                time_boundaries=None,
            )
        )
    return tuple(items)


_DOOR_REASONS: Mapping[str, tuple[NextReason, NextSeverity, str]] = {
    "contradict": (
        "claim_contradicting_evidence_available",
        "repair",
        "adjudicate_contradicting_evidence",
    ),
    "support": (
        "claim_new_evidence_supporting",
        "warning",
        "cite_supporting_evidence",
    ),
    "unsure": (
        "claim_new_evidence_unreviewed",
        "warning",
        "adjudicate_unreviewed_evidence",
    ),
}


class _DoorFold:
    """Fold one new-capture observation at a time, sharing what its Claim's rows read.

    Each Claim's lineage and acceptance-time accounts are read once; the law
    records come from ``law_by_artifact``, read only when an observation needs them.
    """

    def __init__(
        self,
        instance: PlaybillInstance,
        coordinate: AcceptedProjectionCoordinate,
        *,
        law_by_artifact: Callable[[], Mapping[tuple[str, str], ClaimLawEvidence]],
        claim_types: dict[str, ClaimType | None],
    ) -> None:
        self._instance = instance
        self._coordinate = coordinate
        self._law_source = law_by_artifact
        self._law_index: Mapping[tuple[str, str], ClaimLawEvidence] | None = None
        self._contents = _ObservedContents(instance, coordinate)
        self._lineages: dict[str, tuple[tuple[_AttestationLineageArtifact, ...], bool]] = {}
        self._accounts: dict[
            str, tuple[dict[str, tuple[CaptureAdmissionAccountV1, ...]], bool]
        ] = {}
        self._claim_types = claim_types

    def _law(self) -> Mapping[tuple[str, str], ClaimLawEvidence]:
        if self._law_index is None:
            self._law_index = self._law_source()
        return self._law_index

    def read_captures(self, claim_id: str) -> tuple[str, ...]:
        """The Captures this Claim's acceptance-time accounts are read from (none until read).

        Every citation of its lineage, as Layer 1 counts the door's reads: a
        citation envelope that could not be read left its accounts incomplete,
        and it is a read all the same, so its repair reaches the door's rows.
        ``claim_id`` is the Claim's name or its qualified identity.
        """

        name = claim_id.removeprefix("Claim:")
        found = self._accounts.get(name)
        lineage = self._lineages.get(name)
        if found is None and lineage is None:
            return ()
        captures = (
            set()
            if found is None
            else {account.capture_digest for accounts in found[0].values() for account in accounts}
        )
        if lineage is not None:
            captures.update(
                citation.capture_digest
                for artifact in lineage[0]
                for citation in claim_citation_references(
                    artifact.effective_claim or artifact.claim
                )
            )
        return tuple(sorted(captures))

    def rows(
        self,
        envelope: ClaimAttestation,
        *,
        event_digest: str | None,
        current_at_append: bool | None,
        evaluation_time: datetime,
        time_boundaries: set[datetime] | None,
    ) -> list[PlaybillNextItemV1]:
        """This observation's rows: one per cited Capture its Claim does not already admit."""

        from cruxible_client.contracts.claim_attestations import (
            claim_attestation_v2_envelope_digest,
        )

        items: list[PlaybillNextItemV1] = []
        statement = envelope.statement
        if statement.attestation_basis != "new_capture":
            return []
        if time_boundaries is not None:
            time_boundaries.add(statement.attested_at)
            if statement.valid_until is not None:
                time_boundaries.add(statement.valid_until)
        if statement.attested_at > evaluation_time or (
            statement.valid_until is not None and evaluation_time >= statement.valid_until
        ):
            return []
        claim_id = statement.claim_identity.name
        cached_lineage = self._lineages.get(claim_id)
        if cached_lineage is None:
            cached_lineage = _attestation_claim_lineage(
                self._instance,
                coordinate=self._coordinate,
                claim_identity=claim_id,
            )
            self._lineages[claim_id] = cached_lineage
        lineage, lineage_incomplete = cached_lineage
        cached_accounts = self._accounts.get(claim_id)
        if cached_accounts is None:
            cached_accounts = _attestation_resolving_accounts(
                self._instance,
                lineage=lineage,
                law_by_artifact=self._law(),
            )
            self._accounts[claim_id] = cached_accounts
        accounts_by_artifact, account_incomplete = cached_accounts
        lineage_digests = {item.artifact_digest for item in lineage}
        membership_proven = statement.claim_artifact_digest in lineage_digests
        terminal = bool(membership_proven and lineage and lineage[-1].claim.retirement is not None)
        for capture_digest in statement.cited_capture_digests:
            # A Claim that already admits a Capture of the same observed content
            # has this evidence: re-observing it asks nothing new.
            content = self._contents.digest(capture_digest)
            resolved = terminal or any(
                any(
                    account.status == "admitted"
                    and self._contents.digest(account.capture_digest) == content
                    for account in accounts
                )
                for accounts in accounts_by_artifact.values()
            )
            if resolved:
                continue
            lineage_status = (
                "incomplete"
                if lineage_incomplete or account_incomplete or not membership_proven
                else "proven"
            )
            reason, severity, required_change = _DOOR_REASONS[statement.stance]
            items.append(
                _item(
                    severity=severity,
                    reason=reason,
                    subject_identity=statement.claim_identity.qualified,
                    related_identities=tuple(
                        sorted(
                            (
                                f"Capture:{capture_digest}",
                                f"Principal:{statement.attesting_principal_id}",
                            ),
                            key=lambda item: item.encode("utf-8"),
                        )
                    ),
                    detail={
                        "claim_id": claim_id,
                        "claim_artifact_digest": statement.claim_artifact_digest,
                        "capture_digest": capture_digest,
                        "attestation_event_digest": event_digest,
                        "attestation_envelope_digest": claim_attestation_v2_envelope_digest(
                            envelope
                        ),
                        "attestation_basis": statement.attestation_basis,
                        "stance": statement.stance,
                        "attesting_principal": statement.attesting_principal_id,
                        "attested_at": format_datetime(statement.attested_at),
                        "current_at_append": current_at_append,
                        "lineage_status": lineage_status,
                        **(
                            {"observed_content_digest": content}
                            if content != self._contents.commitment(capture_digest)
                            else {}
                        ),
                    },
                    # A supporting (or unsure) Capture is cited by restating the
                    # Claim on it. A contradicting one is read first: the agent
                    # judges whether the Claim stands (restated on its own
                    # evidence) or ends (retired).
                    repair=(
                        _contradicting_capture_repair(
                            statement.claim_identity.qualified,
                            claim_id=claim_id,
                            capture_digest=capture_digest,
                            required_change=required_change,
                            set_arguments=_live_claim_set_arguments(
                                self._instance,
                                self._coordinate.git_oid,
                                claim_id,
                                self._claim_types,
                            ),
                        )
                        if statement.stance == "contradict"
                        else _restating_repair(
                            "cruxible.write",
                            target=statement.claim_identity.qualified,
                            required_change=required_change,
                            arguments={
                                "claim_id": claim_id,
                                "capture_digest": capture_digest,
                            },
                            set_arguments=_live_claim_set_arguments(
                                self._instance,
                                self._coordinate.git_oid,
                                claim_id,
                                self._claim_types,
                            ),
                        )
                    ),
                )
            )
        return items


def _claim_dependency_items(
    instance: PlaybillInstance,
    *,
    coordinate: AcceptedProjectionCoordinate,
    evaluation_time: datetime,
    access_profile: CoverageAccessProfile | None = None,
    claims: tuple[ClaimArtifact, ...] | None = None,
    facts_reader: _AcceptedQueryFactsRead | None = None,
) -> tuple[PlaybillNextItemV1, ...]:
    """Coalesce stale recorded backing-input edges through the existing impact walker."""

    if access_profile is not None and not access_profile.permits("instance"):
        return ()
    # No consumed Claim inputs means there can be no stale dependency edge.
    # Check the accepted population before building replay/visibility facts.
    # A retired observation can leave a judgment on a keyed Subject standing on an
    # unobserved end (``subject_end_entries``), with no input edge at all.
    if (
        claims is not None
        and not any(
            claim.backing.input_claim_digests or _based_on_digests(claim) for claim in claims
        )
        and not _any_unobserved_pair_end(instance, coordinate)
    ):
        # The skipped retired build would have refused an accepted retired
        # Claim whose adjudication rule no longer reproduces; still refuse.
        verify_retired_claim_adjudication(instance, coordinate=coordinate)
        return ()

    facts = (
        build_accepted_query_facts(instance, coordinate=coordinate, include_retired=True)
        if facts_reader is None
        else facts_reader.build(include_retired=True)
    )
    subjects = {subject.path: subject for subject in facts.subjects}
    providers = {provider.identity.qualified: provider for provider in facts.providers}
    visible_rows = tuple(
        row
        for row in facts.claims
        if claim_row_visibility(
            row,
            subject=subjects.get(row.subject_path),
            providers=providers,
            policy=PROJECTION_VISIBILITY_POLICY,
            evaluation_time=evaluation_time,
        )
        is not None
    )
    visible_facts = facts.model_copy(update={"claims": visible_rows})
    current_claims = {row.accepted.path: row.accepted.claim for row in visible_rows}
    lineages, incomplete = _bounded_claim_lineages(
        instance,
        coordinate=coordinate,
        current_claims=current_claims,
    )
    recorded_input_digests = frozenset(
        digest for row in visible_rows for digest in row.accepted.claim.backing.input_claim_digests
    )
    based_on_targets = frozenset(
        target
        for row in visible_rows
        if row.accepted.claim.lifecycle.state == "live"
        for target in _based_on_targets(row.accepted.claim)
        if target != row.accepted.claim.identity.qualified
    )
    dependency_sources = tuple(
        row
        for row in visible_rows
        if row.accepted.claim.identity.qualified in based_on_targets
        or recorded_input_digests.intersection(lineages[row.accepted.path])
    )

    by_dependent: dict[str, list[dict[str, object]]] = defaultdict(list)
    public_coordinate = AcceptedCoordinate.from_internal(coordinate)
    for source in dependency_sources:
        impact = build_dependency_impact(
            DependencyImpactRequestV1(
                at=public_coordinate,
                address=SemanticAddress.claim_statement(source.accepted.path),
                evaluation_time=evaluation_time,
            ),
            facts=visible_facts,
            source_lineages=lineages,
            include_retired_sources=True,
            apply_budget=False,
        )
        for identity, entry in stale_input_entries(
            source.accepted.claim.identity.qualified,
            impact.dependents,
            lineage_complete=source.accepted.path not in incomplete,
        ):
            by_dependent[identity].append(entry)
    for identity, entry in _subject_end_fold(
        instance, coordinate, facts.claims, visible=frozenset(current_claims)
    ):
        by_dependent[identity].append(entry)

    return tuple(
        claim_dependency_row(identity, by_dependent[identity])
        for identity in sorted(by_dependent, key=lambda item: item.encode("utf-8"))
    )


def _based_on_digests(claim: ClaimArtifact) -> tuple[str, ...]:
    """The exact Claim versions a Claim's ``based-on`` pins name."""

    from cruxible_client.contracts.claims import BASED_ON_CLAIM_PIN_ROLE

    return tuple(pin.artifact_digest for pin in claim.pins if pin.role == BASED_ON_CLAIM_PIN_ROLE)


def _based_on_targets(claim: ClaimArtifact) -> tuple[str, ...]:
    """The Claim identities a Claim's ``based-on`` pins target."""

    from cruxible_client.contracts.claims import BASED_ON_CLAIM_PIN_ROLE

    return tuple(pin.target.qualified for pin in claim.pins if pin.role == BASED_ON_CLAIM_PIN_ROLE)


def _any_unobserved_pair_end(
    instance: PlaybillInstance, coordinate: AcceptedProjectionCoordinate
) -> bool:
    """Whether a pair holding a live fact has an end whose observations are all retired.

    The one shape ``subject_end_entries`` turns into an item. The typed
    projection keeps those ends at every coordinate (``pair_end_unobserved``,
    maintained per changed Claim at accept), so this is one probe. It may
    over-propose (visibility is not read; any retired Claim counts), never
    under-propose.
    """

    with instance.bind_accepted_projection(coordinate) as projection:
        return (
            projection.typed.connection.execute(
                "SELECT 1 FROM pair_end_unobserved LIMIT 1"
            ).fetchone()
            is not None
        )


def _subject_end_fold(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    claims: Iterable[Any],
    *,
    visible: frozenset[str],
) -> list[tuple[str, dict[str, object]]]:
    """Every subject-end entry, by the rule ``subject_end_entries`` states (the oracle).

    Key-ness is read only for the Claims the rule can reach: none at all when no
    Claim is retired or no live Subject-valued Claim names a retired one's Subject.
    """

    from cruxible_client.contracts.claims import SubjectClaimObject

    rows = list(claims)
    retired_about = {
        row.accepted.claim.statement.subject.artifact_path
        for row in rows
        if row.accepted.claim.lifecycle.state == "retired"
    }
    if not retired_about:
        return []
    links = [
        row
        for row in rows
        if row.accepted.claim.lifecycle.state == "live"
        and isinstance(row.accepted.claim.statement.object, SubjectClaimObject)
        and row.accepted.claim.statement.object.address.artifact_path in retired_about
    ]
    if not links:
        return []
    keys = SubjectKindKeys(instance, coordinate)
    pairs_by_end: dict[str, set[str]] = defaultdict(set)
    for row in links:
        statement = row.accepted.claim.statement
        subject = statement.subject.artifact_path
        if keys.is_key(subject, statement.predicate):
            assert isinstance(statement.object, SubjectClaimObject)
            pairs_by_end[statement.object.address.artifact_path].add(subject)
    if not pairs_by_end:
        return []
    wanted = set(pairs_by_end) | {pair for pairs in pairs_by_end.values() for pair in pairs}
    by_subject: dict[str, list[SubjectEndClaim]] = defaultdict(list)
    retired: list[tuple[str, SubjectEndClaim]] = []
    for row in rows:
        claim = row.accepted.claim
        subject = claim.statement.subject.artifact_path
        if subject not in wanted:
            continue
        view = SubjectEndClaim(
            identity=claim.identity.qualified,
            lifecycle=claim.lifecycle.state,
            is_key=keys.is_key(subject, claim.statement.predicate),
            visible=row.accepted.path in visible,
            predecessor_digest=claim.lifecycle.predecessor_digest,
        )
        by_subject[subject].append(view)
        if view.lifecycle == "retired" and not view.is_key and subject in pairs_by_end:
            retired.append((subject, view))
    found: list[tuple[str, dict[str, object]]] = []
    for end, source in retired:
        found.extend(
            subject_end_entries(
                source,
                end_path=end,
                end_claims=by_subject[end],
                pair_claims=[
                    claim for pair in sorted(pairs_by_end[end]) for claim in by_subject[pair]
                ],
            )
        )
    return found


class SubjectKindKeys:
    """Each Subject kind's key ClaimTypes at one coordinate, read once per kind."""

    def __init__(self, instance: Any, coordinate: AcceptedProjectionCoordinate) -> None:
        self._instance = instance
        self._coordinate = coordinate
        self._tree: Mapping[str, bytes] | None = None
        self._keys: dict[str, frozenset[str]] = {}

    def of_kind(self, kind: str) -> frozenset[str]:
        from cruxible_client.contracts.subject_kinds import (
            SubjectKindFormatError,
            live_subject_kind,
        )

        if kind not in self._keys:
            if self._tree is None:
                from cruxible_core.service.evidence.evidence import ClaimVerdictReadContext

                self._tree = ClaimVerdictReadContext(self._instance, self._coordinate).tree
            try:
                declared = live_subject_kind(self._tree, kind)
            except SubjectKindFormatError:
                declared = None
            self._keys[kind] = frozenset(() if declared is None else declared.keys)
        return self._keys[kind]

    def is_key(self, subject_path: str, predicate: str) -> bool:
        kind = subject_path.removeprefix("subjects/").partition("/")[0]
        return predicate in self.of_kind(kind)


def stale_input_entries(
    source_identity: str,
    dependents: Iterable[DependentImpactV1],
    *,
    lineage_complete: bool,
) -> list[tuple[str, dict[str, object]]]:
    """Each dependent one source's move leaves stale: a superseded or contradicted input.

    An input is a backing input (a derivation's) or a ``based-on`` pin (a
    judgment's): the source revised or retired since the dependent pinned it
    (superseded), or contradicted now.
    """

    from cruxible_client.contracts.claims import BASED_ON_CLAIM_PIN_ROLE

    entries: list[tuple[str, dict[str, object]]] = []
    for dependent in dependents:
        based_on = (
            dependent.dependency_kind == "pin"
            and dependent.used_pin_role == BASED_ON_CLAIM_PIN_ROLE
        )
        if (
            dependent.kind != "Claim"
            or (dependent.dependency_kind != "backing_input" and not based_on)
            or not dependent.repair_candidate
            or not ({SOURCE_SUPERSEDED, SOURCE_CONTRADICTED} & set(dependent.impact_reasons))
        ):
            continue
        entry: dict[str, object] = {
            "source_claim_identity": source_identity,
            "used_artifact_digest": dependent.used_artifact_digest,
            "current_artifact_digest": dependent.current_artifact_digest,
            "impact_reasons": list(dependent.impact_reasons),
            "lineage_complete": lineage_complete,
        }
        if based_on:
            entry["pin_role"] = BASED_ON_CLAIM_PIN_ROLE
        entries.append((dependent.identity, entry))
    return entries


#: The impact reason of a Claim about a keyed Subject whose end is no longer observed.
SUBJECT_END_UNOBSERVED = "cruxible.impact.subject_end_unobserved"


@dataclass(frozen=True)
class SubjectEndClaim:
    """What the subject-end rule reads of one Claim (Layer 1 and the fold alike)."""

    identity: str
    lifecycle: str
    #: A key part of its Subject (its predicate is a key ClaimType of the kind).
    is_key: bool
    visible: bool
    #: For a retired Claim, the version its retirement retired.
    predecessor_digest: str | None = None


def subject_identity_of(path: str) -> str:
    """``subjects/<kind>/<id>.json`` as ``Subject:<kind>/<id>``."""

    return "Subject:" + path.removeprefix("subjects/").removesuffix(".json")


def subject_end_entries(
    source: SubjectEndClaim,
    *,
    end_path: str,
    end_claims: Iterable[SubjectEndClaim],
    pair_claims: Iterable[SubjectEndClaim],
) -> list[tuple[str, dict[str, object]]]:
    """The dependents one retired observation leaves standing on an unobserved end.

    A keyed Subject (a pair such as ``occurrence(inventory, component)``) stands
    on its ends. When an end loses its last live observation -- every non-key
    Claim about it is retired, and ``source`` is one of those retirements --
    each live, visible, non-key Claim about a Subject keyed by that end (a
    judgment on the pair) is left standing on nothing current. Each such
    Claim gets one stale entry per retired observation of the end, so the
    judgment resurfaces in ``next`` until it is revised away, retired, or the
    end is observed again. ``end_claims`` are the Claims about the end;
    ``pair_claims`` the Claims about the Subjects keyed by it (key Claims and
    retired ones are skipped here).
    """

    if source.lifecycle != "retired" or source.is_key:
        return []
    if any(claim.lifecycle == "live" and not claim.is_key for claim in end_claims):
        return []
    entry: dict[str, object] = {
        "source_claim_identity": source.identity,
        "used_artifact_digest": source.predecessor_digest,
        "current_artifact_digest": None,
        "impact_reasons": [SUBJECT_END_UNOBSERVED],
        "lineage_complete": True,
        "subject_end": subject_identity_of(end_path),
    }
    return [
        (claim.identity, dict(entry))
        for claim in sorted(pair_claims, key=lambda item: item.identity.encode("utf-8"))
        if claim.lifecycle == "live" and not claim.is_key and claim.visible
    ]


def claim_dependency_row(
    identity: str, entries: Iterable[Mapping[str, object]]
) -> PlaybillNextItemV1:
    """One dependent's stale-dependency row, from every source's stale-input entry."""

    stale_inputs = sorted(
        (dict(item) for item in entries),
        key=lambda item: (
            str(item["source_claim_identity"]).encode("utf-8"),
            str(item["used_artifact_digest"]).encode("ascii"),
        ),
    )
    related = tuple(
        sorted(
            {str(item["source_claim_identity"]) for item in stale_inputs},
            key=lambda item: item.encode("utf-8"),
        )
    )
    claim_id = identity.removeprefix("Claim:")
    # Read what changed: each unobserved end, else each changed input Claim.
    reads = tuple(
        dict.fromkeys(
            str(item["subject_end"]).removeprefix("Subject:")
            if item.get("subject_end")
            else str(item["source_claim_identity"]).removeprefix("Claim:")
            for item in stale_inputs
        )
    )
    read_repairs = tuple(
        PlaybillNextRepairV1(
            operation="cruxible.get",
            target=identity,
            required_change="read_what_changed_then_judge_the_claim",
            arguments={"claim_id": claim_id, "ref": ref},
        )
        for ref in reads
    )
    retire = _retire_alternative(identity, claim_id)
    repair = (
        read_repairs[0].model_copy(update={"alternatives": (*read_repairs[1:], retire)})
        if read_repairs
        else retire
    )
    return _item(
        severity="repair",
        reason="claim_dependency_stale",
        subject_identity=identity,
        related_identities=related,
        detail={"stale_inputs": stale_inputs},
        # Read what changed first so the caller can judge and revise the
        # dependent against current inputs; retiring stays a secondary option.
        repair=repair,
    )


def _source_scan_defect_notes(
    observed: NextSourceObservation,
) -> tuple[str, ...] | None:
    """Report the notes evidencing a defect in the source's own scan.

    A defect here is source-wide: the evidence ``_source_citation_item``
    consults was never collected, so every citation to this source falls
    through the same gate no matter what the citation says. ``None`` means the
    scan is healthy and an unobserved citation there is a finding about that
    citation, to be repaired one citation at a time.
    """

    notes = tuple(
        note for note in observed.scan_notes if note in _COVERAGE_SOURCE_SCAN_DEFECT_NOTES
    )
    return notes or None


@dataclass(frozen=True)
class _ObservedSourceIndex:
    """Pre-indexed lookup tables for one ``NextSourceObservation``.

    Built once per observed source so checking ``C`` citations on that source
    is ``O(C)`` rather than ``O(C^2)``, while preserving exact occurrence and
    window ordering.
    """

    observed: NextSourceObservation
    scan_defect_notes: tuple[str, ...] | None
    proved_keys: frozenset[tuple[str, str, str, int]]
    occurrences_by_key: Mapping[tuple[str, str, str, int], tuple[WorkingOccurrence, ...]]
    windows_by_citation: Mapping[str, tuple[CitationWindowObservation, ...]]


def _index_source_observation(observed: NextSourceObservation) -> _ObservedSourceIndex:
    proved_keys = frozenset(
        (proof.source.plane, proof.source.identity, proof.commitment_digest, proof.byte_length)
        for proof in observed.commitment_scan_proofs
    )
    occ_buckets: dict[tuple[str, str, str, int], list[WorkingOccurrence]] = defaultdict(list)
    for occ in observed.occurrences:
        occ_buckets[
            (occ.source.plane, occ.source.identity, occ.observed_commitment_digest, occ.byte_length)
        ].append(occ)
    win_buckets: dict[str, list[CitationWindowObservation]] = defaultdict(list)
    for win in observed.citation_window_observations:
        win_buckets[win.citation_id].append(win)
    return _ObservedSourceIndex(
        observed=observed,
        scan_defect_notes=_source_scan_defect_notes(observed),
        proved_keys=proved_keys,
        occurrences_by_key={key: tuple(bucket) for key, bucket in occ_buckets.items()},
        windows_by_citation={key: tuple(bucket) for key, bucket in win_buckets.items()},
    )


def _source_citation_item(
    *,
    citation_id: str,
    commitment: _CitationCommitment,
    observed: NextSourceObservation | None,
    coordinate: AcceptedCoordinate,
    observed_index: _ObservedSourceIndex | None = None,
) -> PlaybillNextItemV1 | None:
    source_id = commitment.source_id
    assert source_id is not None and commitment.source_digest is not None
    if observed is None:
        return _citation_unobserved_item(commitment)
    if commitment.whole:
        if observed.observed_source_digest != commitment.source_digest:
            return _citation_drift_item(
                commitment,
                coordinate=coordinate,
                drift_state="changed",
                observed_window_digest=observed.observed_source_digest,
            )
        defect_notes = (
            observed_index.scan_defect_notes
            if observed_index is not None
            else _source_scan_defect_notes(observed)
        )
        if defect_notes is not None:
            return _citation_unobserved_item(commitment)
        return None
    if observed.unchanged:
        # Never trust `unchanged=True` blindly: verify the client's claimed
        # observed_source_digest against this citation's recorded source_digest.
        # On a mismatch (or a malformed commitment missing digest/length), fall
        # through to the scan-proof check (which has no proof and reports
        # citation_source_unobserved rather than silently passing).
        if (
            observed.observed_source_digest == commitment.source_digest
            and commitment.commitment_digest is not None
            and commitment.byte_length is not None
        ):
            defect_notes = (
                observed_index.scan_defect_notes
                if observed_index is not None
                else _source_scan_defect_notes(observed)
            )
            if defect_notes is not None:
                return _citation_unobserved_item(commitment)
            return None
    if observed_index is not None:
        if commitment.commitment_digest is None or commitment.byte_length is None:
            return _citation_unobserved_item(commitment)
        key = ("external", source_id, commitment.commitment_digest, commitment.byte_length)
        if key not in observed_index.proved_keys:
            return _citation_unobserved_item(commitment)
        occurrences = observed_index.occurrences_by_key.get(key, ())
    else:
        expected_source = LogicalSourceIdentity(plane="external", identity=source_id)
        proved = any(
            proof.source == expected_source
            and proof.commitment_digest == commitment.commitment_digest
            and proof.byte_length == commitment.byte_length
            for proof in observed.commitment_scan_proofs
        )
        if not proved:
            return _citation_unobserved_item(commitment)
        occurrences = tuple(
            item
            for item in observed.occurrences
            if item.source == expected_source
            and item.observed_commitment_digest == commitment.commitment_digest
            and item.byte_length == commitment.byte_length
        )
    if len(occurrences) == 1:
        return None
    if len(occurrences) > 1:
        return _citation_drift_item(
            commitment,
            coordinate=coordinate,
            drift_state="ambiguous",
            occurrences=occurrences,
        )
    if commitment.original_start is None or commitment.original_end is None:
        return _citation_unobserved_item(commitment)
    window_candidates = (
        observed_index.windows_by_citation.get(citation_id, ())
        if observed_index is not None
        else observed.citation_window_observations
    )
    windows = tuple(
        item
        for item in window_candidates
        if item.citation_id == citation_id
        and item.commitment_digest == commitment.commitment_digest
        and item.original_start == commitment.original_start
        and item.original_end == commitment.original_end
    )
    if len(windows) != 1:
        return _citation_unobserved_item(commitment)
    window = windows[0]
    if not window.addressable:
        return _citation_drift_item(
            commitment,
            coordinate=coordinate,
            drift_state="gone",
        )
    if window.observed_window_digest == commitment.commitment_digest:
        raise NextWorkspaceObservationInvalid(
            f"{NextWorkspaceObservationInvalid.code}: "
            "a complete zero-occurrence proof contradicts its unchanged original window"
        )
    return _citation_drift_item(
        commitment,
        coordinate=coordinate,
        drift_state="changed",
        observed_window_digest=window.observed_window_digest,
    )


def _citation_unobserved_item(
    commitment: _CitationCommitment,
    *,
    source_scan_notes: tuple[str, ...] = (),
    collapsed_citation_count: int = 0,
) -> PlaybillNextItemV1:
    source_id = commitment.source_id
    assert source_id is not None
    lineage_detail = (
        {} if commitment.lineage_note is None else {"lineage_note": commitment.lineage_note}
    )
    # A source whose own coverage scan came back defective observes none of its
    # citations, so every one of them reads unobserved for that one reason.
    # Report the cause once, naming what the scan reported and how many
    # citations stand behind it, instead of hundreds of look-alike rows an
    # agent cannot tell apart - and name the *cause*, not a co-symptom: a row
    # that says "the window cap was exceeded" sends a reader to raise a cap
    # that would clear nothing.
    collapsed_detail: dict[str, object] = (
        {}
        if not collapsed_citation_count
        else {
            "unobserved_cause": "source_scan_incomplete",
            "source_scan_notes": list(source_scan_notes),
            "collapsed_citation_count": collapsed_citation_count,
        }
    )
    return _item(
        severity="warning",
        reason="citation_source_unobserved",
        subject_identity=commitment.claim_identity,
        related_identities=(commitment.citation_id,),
        detail={
            "citation_id": commitment.citation_id,
            "source_id": source_id,
            "expected_source_digest": commitment.source_digest,
            **lineage_detail,
            **collapsed_detail,
        },
        repair=_restating_repair(
            "cruxible.rebind",
            target=commitment.claim_identity,
            required_change="observe_cited_source",
            arguments={
                "claim_id": commitment.claim_identity.removeprefix("Claim:"),
                "citation_id": commitment.citation_id,
                "source_id": source_id,
            },
            # A row standing for a whole defective source scan restates no one
            # Claim: the scan is what has to be observed again.
            set_arguments=(
                None
                if commitment.set_arguments is None or source_scan_notes
                else dict(commitment.set_arguments)
            ),
        ),
    )


def _citation_drift_item(
    commitment: _CitationCommitment,
    *,
    coordinate: AcceptedCoordinate,
    drift_state: Literal["changed", "gone", "ambiguous"],
    observed_window_digest: str | None = None,
    occurrences: tuple[WorkingOccurrence, ...] = (),
) -> PlaybillNextItemV1:
    source_id = commitment.source_id
    source = (
        None
        if source_id is None
        else LogicalSourceIdentity(plane="external", identity=source_id).model_dump(mode="json")
    )
    occurrence_spans = [
        {
            "end_byte": item.line_overlay.end_byte,
            "identity_digest": item.identity_digest,
            "start_byte": item.line_overlay.start_byte,
        }
        for item in sorted(
            occurrences,
            key=lambda item: (
                item.line_overlay.start_byte,
                item.line_overlay.end_byte,
                item.identity_digest.encode("ascii"),
            ),
        )
    ]
    detail: dict[str, object] = {
        "accepted_claim_identity": commitment.claim_identity,
        "citation_id": commitment.citation_id,
        "drift_state": drift_state,
        "expected_commitment_digest": commitment.commitment_digest,
        "exact_occurrence_count": len(occurrences),
        "exact_occurrence_spans": occurrence_spans,
        "logical_source": source,
        "original_span": (
            None
            if commitment.original_start is None or commitment.original_end is None
            else {
                "end_byte": commitment.original_end,
                "start_byte": commitment.original_start,
            }
        ),
    }
    if observed_window_digest is not None:
        detail["observed_window_digest"] = observed_window_digest
    if commitment.source_kind is not None:
        detail["source_kind"] = (
            "workspace" if commitment.source_kind == "foreign" else commitment.source_kind
        )
    if commitment.lineage_note is not None:
        detail["lineage_note"] = commitment.lineage_note
    if commitment.predicate is not None:
        # Name what the Claim is about, as every Claim row does: the field here,
        # the Subject among the related identities.
        detail["predicate"] = commitment.predicate
    about = () if commitment.subject_path is None else (commitment.subject_path,)
    claim_id = commitment.claim_identity.removeprefix("Claim:")
    rebind: dict[str, object] = {
        "claim_id": claim_id,
        "citation": commitment.citation_id.partition(":")[2][:12],
        **({} if source_id is None else {"source_id": source_id}),
    }
    if commitment.section is not None and source_id is not None:
        # A section citation names its heading, which locates the new text on
        # its own; a file citation's new anchor is the re-binder's to choose.
        rebind.update({"section_file": source_id, "section": list(commitment.section)})
    # Core resurfaces, the agent judges: re-bind the Claim to the text it rests
    # on now (the statement stays), write a new value with new evidence (which
    # supersedes the drifted Claim and clears the drift), or retire it --
    # whether the text changed, moved or is gone.
    alternatives: list[PlaybillNextRepairV1] = []
    if commitment.set_arguments is not None:
        set_args: dict[str, object] = {
            "claim_id": claim_id,
            **{key: value for key, value in commitment.set_arguments if key != "value"},
        }
        alternatives.append(
            PlaybillNextRepairV1(
                operation="cruxible.set",
                operands_to_add=("value", "file", "because"),
                target=commitment.claim_identity,
                required_change="set_new_value_with_new_evidence",
                arguments=set_args,
            )
        )
    alternatives.append(_retire_alternative(commitment.claim_identity, claim_id))
    return _item(
        severity="repair",
        reason="citation_drifted",
        subject_identity=commitment.claim_identity,
        related_identities=(commitment.citation_id, *about),
        detail=detail,
        repair=PlaybillNextRepairV1(
            operation="cruxible.rebind",
            target=commitment.claim_identity,
            required_change="rebind_or_retire_drifted_claim",
            arguments=rebind,
            # A section citation locates its new text; a file citation's new
            # anchor is the re-binder's to choose.
            operands_to_add=("because",) if "section" in rebind else ("file", "because"),
            alternatives=tuple(alternatives),
        ),
    )


def _refresh_drift_coordinate(
    item: PlaybillNextItemV1, coordinate: AcceptedCoordinate
) -> PlaybillNextItemV1:
    """Strip legacy per-item coordinates from stored snapshot ``citation_drifted`` rows."""

    _ = coordinate
    has_detail_coord = isinstance(item.detail, Mapping) and "accepted_coordinate" in item.detail
    repair = item.repair
    has_alt_coord = bool(
        repair is not None
        and repair.alternatives
        and any(
            alt.operation == "cruxible.claim.retire"
            and isinstance(alt.arguments, Mapping)
            and "expected_coordinate" in alt.arguments
            for alt in repair.alternatives
        )
    )
    if not has_detail_coord and not has_alt_coord:
        return item
    detail = (
        {k: v for k, v in item.detail.items() if k != "accepted_coordinate"}
        if isinstance(item.detail, Mapping)
        else item.detail
    )
    if repair is not None and has_alt_coord:
        new_alternatives = tuple(
            alt.model_copy(
                update={
                    "arguments": {
                        k: v for k, v in alt.arguments.items() if k != "expected_coordinate"
                    }
                }
            )
            if alt.operation == "cruxible.claim.retire"
            and isinstance(alt.arguments, Mapping)
            and "expected_coordinate" in alt.arguments
            else alt
            for alt in repair.alternatives
        )
        repair = repair.model_copy(update={"alternatives": new_alternatives})
    return _item(
        severity=item.severity,
        reason=item.reason,
        subject_identity=item.subject_identity,
        related_identities=item.related_identities,
        detail=detail,
        repair=repair,
    )


def snapshot_source_drift_rows(
    instance: PlaybillInstance,
    *,
    coordinate: AcceptedCoordinate,
    source_id: str,
    registration: SourceRegistration,
    commitments: Sequence[_CitationCommitment],
) -> tuple[tuple[PlaybillNextItemV1, ...], tuple[str, ...]]:
    """Evaluate drift for Claims citing one governed snapshot SourceRegistration.

    Reads the current snapshot body ONCE from CAS only when at least one citing
    Claim was bound to an earlier ``body_digest``. Returns ``(items, read_keys)``.
    """

    if registration.lifecycle.state != "live" or not isinstance(
        registration.spec, SnapshotSourceSpec
    ):
        return (), ()
    target_digest = registration.spec.body_digest
    candidates = [
        commitment
        for commitment in sorted(
            commitments,
            key=lambda item: (
                item.claim_identity.encode("utf-8"),
                item.citation_id.encode("ascii"),
            ),
        )
        if commitment.source_kind == "snapshot"
        and commitment.source_id == source_id
        and commitment.source_digest is not None
        and commitment.source_digest != target_digest
    ]
    if not candidates:
        return (), ()
    read_keys_list: list[str] = [f"capture:{target_digest}"]
    parsed_selectors: list[tuple[_CitationCommitment, Mapping[str, object]]] = []
    whole_items: list[PlaybillNextItemV1] = []
    span_candidates: list[tuple[_CitationCommitment, Mapping[str, object]]] = []
    for commitment in candidates:
        selector_obj: Mapping[str, object]
        if commitment.selector_json is not None:
            parsed = json.loads(commitment.selector_json)
            selector_obj = parsed if isinstance(parsed, Mapping) else {"mode": "whole"}
        else:
            selector_obj = {"mode": "whole"}
        parsed_selectors.append((commitment, selector_obj))
        if selector_obj.get("mode") == "whole":
            # Whole-file drift is known directly from the governed replacement digest
            # even if the replacement CAS body is unavailable or erased.
            whole_items.append(
                _citation_drift_item(
                    commitment,
                    coordinate=coordinate,
                    drift_state="changed",
                )
            )
        else:
            span_candidates.append((commitment, selector_obj))

    if not span_candidates:
        return tuple(whole_items), tuple(read_keys_list)

    items: list[PlaybillNextItemV1] = list(whole_items)
    try:
        new_bytes = read_body(instance.body_store(), target_digest, access=_CITATION_READER)
    except CruxibleError:
        # Replacement bytes are unavailable, so span drift cannot be verified:
        # surface an indeterminate unobserved finding instead of dropping it.
        for commitment, _sel in span_candidates:
            items.append(_citation_unobserved_item(commitment))
        return tuple(items), tuple(read_keys_list)

    from cruxible_core.evidence.capture_erasures import CaptureErasureStore

    erasure_store: CaptureErasureStore | None = None
    for commitment, selector_obj in span_candidates:
        old_selected_bytes: bytes | None = None
        needs_old_bytes = (
            selector_obj.get("mode") == "span"
            and selector_obj.get("selector_kind") == "anchor"
            and not isinstance(selector_obj.get("anchor"), str)
        )
        if needs_old_bytes:
            read_keys_list.append(f"capture:{commitment.commitment_digest}")
            try:
                old_selected_bytes = read_body(
                    instance.body_store(),
                    commitment.commitment_digest,
                    access=_CITATION_READER,
                )
            except CruxibleError:
                if erasure_store is None:
                    erasure_store = CaptureErasureStore(instance)
                if erasure_store.for_bodies((commitment.commitment_digest,)):
                    # Intentionally erased under authorized erasure rule; do not emit drift.
                    continue
                items.append(_citation_unobserved_item(commitment))
                continue
        drift_state = evaluate_snapshot_selector_drift(
            new_bytes,
            selector=selector_obj,
            committed_digest=commitment.commitment_digest,
            old_selected_bytes=old_selected_bytes,
        )
        if drift_state == "intact":
            continue
        items.append(
            _citation_drift_item(
                commitment,
                coordinate=coordinate,
                drift_state=drift_state,
            )
        )
    return tuple(items), tuple(dict.fromkeys(read_keys_list))


def _snapshot_source_drift_items(
    instance: PlaybillInstance,
    *,
    coordinate: AcceptedProjectionCoordinate,
    evaluation_time: datetime,
    access_profile: CoverageAccessProfile | None,
    claims: tuple[ClaimArtifact, ...] | None = None,
    facts_reader: _AcceptedQueryFactsRead | None = None,
) -> tuple[PlaybillNextItemV1, ...]:
    """Oracle fold for governed snapshot SourceRegistration drift (``rows.SNAPSHOT_SOURCE``)."""

    if access_profile is not None and not access_profile.permits("instance"):
        return ()
    with instance.bind_accepted_projection(coordinate) as projection:
        has_snapshot = (
            projection.typed.connection.execute(
                "SELECT 1 FROM sources WHERE source_class='snapshot' AND lifecycle='live' LIMIT 1"
            ).fetchone()
            is not None
        )
    if not has_snapshot:
        return ()
    live_snapshots: dict[str, SourceRegistration] = {}
    after: str | None = None
    while True:
        page, next_cursor = list_registered_sources(
            instance,
            coordinate,
            source_class="snapshot",
            include_retired=False,
            limit=500,
            after=after,
        )
        for reg, _digest in page:
            live_snapshots[reg.source_id] = reg
        if next_cursor is None:
            break
        after = next_cursor
    if not live_snapshots:
        return ()
    public_coordinate = AcceptedCoordinate.from_internal(coordinate)
    inventory = _citation_commitments(
        instance,
        coordinate=public_coordinate,
        evaluation_time=evaluation_time,
        claims=claims,
        facts_reader=facts_reader,
    )
    by_source: dict[str, list[_CitationCommitment]] = defaultdict(list)
    for commitment in inventory.by_id.values():
        if commitment.source_kind == "snapshot" and commitment.source_id in live_snapshots:
            by_source[commitment.source_id].append(commitment)
    items: list[PlaybillNextItemV1] = []
    for source_id in sorted(by_source):
        found, _reads = snapshot_source_drift_rows(
            instance,
            coordinate=public_coordinate,
            source_id=source_id,
            registration=live_snapshots[source_id],
            commitments=by_source[source_id],
        )
        items.extend(found)
    return tuple(items)


def _citation_unavailable_item(item: _UnavailableCitation) -> PlaybillNextItemV1:
    """One citation whose cited Capture envelope cannot be read right now.

    Reuses ``evidence_unavailable``'s reason and row shape: the subject is the
    Capture, named by this one citing Claim, the same repair the evidence
    sweep's own finding carries. The sweep discovers a damaged body on its own
    schedule; this one is discovered where a workspace observation's citation
    inventory walk already has to read the envelope, and is not a duplicate --
    a single cited Capture appears here once per citing Claim.
    """

    subject = f"Capture:{item.capture_digest}"
    return _item(
        severity="repair",
        reason="evidence_unavailable",
        subject_identity=subject,
        related_identities=(item.claim_identity,),
        detail={
            "capture_digest": item.capture_digest,
            "citation_id": item.citation_id,
        },
        repair=PlaybillNextRepairV1(
            operation="hand_edit",
            target=subject,
            required_change="restore_the_capture_from_backup_or_recapture_and_recite_its_claims",
        ),
    )


def _vocabulary_file_item(
    instance: PlaybillInstance,
    observed: NextVocabularyFileObservation,
    *,
    coordinate: AcceptedCoordinate,
) -> PlaybillNextItemV1 | None:
    """A vocabulary file behind accepted state, or naming an export this history lacks.

    Unlike a stale floor (status only), a stale vocabulary file is work: it is an
    input someone edits, so re-exporting or merging needs a person or an agent.
    The check costs the definitions changed since the export, never the instance.
    """

    from cruxible_core.service.discovery.vocabulary_drift import vocabulary_file_drift

    drift = vocabulary_file_drift(instance, baseline=observed.git_oid, coordinate=coordinate)
    if drift.state == "current":
        return None
    repair = PlaybillNextRepairV1(
        operation="cruxible.vocabulary.export",
        target=VOCABULARY_FILE_PATH,
        required_change="export_the_vocabulary_then_merge_local_edits",
        arguments={},
    )
    if drift.state == "invalid":
        # Export keeps a file whose header cannot establish what it meant, so
        # the repair that works is the forced one (or restoring the header).
        repair = repair.model_copy(
            update={
                "required_change": "restore_the_header_or_replace_the_file_with_accepted_state",
                "arguments": {"force": True},
            }
        )
        return _item(
            severity="repair",
            reason="vocabulary_file_baseline_invalid",
            subject_identity=VOCABULARY_FILE_PATH,
            detail={
                "baseline": drift.at,
                "cause": drift.reason,
                "message": (
                    "the vocabulary file's header cannot be read"
                    if drift.reason == "unreadable"
                    else "the vocabulary file names an export this instance does not hold"
                ),
            },
            repair=repair,
        )
    return _item(
        severity="warning",
        reason="vocabulary_file_behind",
        subject_identity=VOCABULARY_FILE_PATH,
        detail={
            "baseline": drift.at,
            "definitions_behind": drift.behind,
            "changed": list(drift.changed),
            "message": f"vocabulary file behind by {drift.behind} definition(s)",
        },
        repair=repair,
    )


def _workspace_items(
    instance: PlaybillInstance,
    *,
    coordinate: AcceptedCoordinate,
    internal_coordinate: AcceptedProjectionCoordinate | None = None,
    evaluation_time: datetime,
    access_profile: CoverageAccessProfile,
    observation: NextWorkspaceObservation | None,
    claims: tuple[ClaimArtifact, ...] | None = None,
    facts_reader: _AcceptedQueryFactsRead | None = None,
    served: ServedRows | None = None,
    scoped_target: ResolvedNextTarget | None = None,
) -> tuple[
    tuple[NextDomain, ...],
    tuple[PlaybillNextItemV1, ...],
    tuple[str, ...],
    tuple[str, ...] | None,
    bool,
]:
    """Workspace rows. ``served`` carries the maintained citation commitments a
    stored-rows read took; without it the inventory is folded from every Claim."""

    if observation is None:
        return (), (), (), None, False

    def commitments() -> CitationInventory:
        if served is not None and served.citations is not None:
            if served.citation_error:
                raise NextAcceptedStateInvalid(
                    f"{NextAcceptedStateInvalid.code}: citation inventory is invalid"
                )
            return CitationInventory(
                by_id=served.citations,
                unavailable=tuple(
                    _UnavailableCitation(
                        citation_id=citation_id, capture_digest=capture_digest, claim_identity=claim
                    )
                    for citation_id, capture_digest, claim in served.citations_unavailable or ()
                ),
            )
        return _citation_commitments(
            instance,
            coordinate=coordinate,
            evaluation_time=evaluation_time,
            claims=claims,
            facts_reader=facts_reader,
        )

    domains: list[NextDomain] = []
    items: list[PlaybillNextItemV1] = []
    unobserved_roots: set[str] = set()
    observed_source_ids: tuple[str, ...] | None = None
    unobserved_sources_omitted = False
    if scoped_target is None and (
        observation.floor_status is not None or observation.installed_coordinate is not None
    ):
        domains.append("workspace_floor")
        status = observation.floor_status
        # A broken floor is work; a missing or stale one is environment status.
        if status == "invalid":
            items.append(
                _item(
                    severity="blocking",
                    reason="floor_invalid",
                    subject_identity=coordinate.git_oid,
                    detail={
                        "installed_coordinate": (
                            None
                            if observation.installed_coordinate is None
                            else observation.installed_coordinate.model_dump(mode="json")
                        ),
                        "reported_status": status,
                    },
                    repair=PlaybillNextRepairV1(
                        operation="cruxible.floor.export",
                        target=instance.descriptor.instance_id,
                        required_change="replace_installed_floor",
                        arguments={},
                    ),
                )
            )
    if scoped_target is None and observation.vocabulary_file is not None:
        vocabulary_item = _vocabulary_file_item(
            instance, observation.vocabulary_file, coordinate=coordinate
        )
        if vocabulary_item is not None:
            items.append(vocabulary_item)
    if observation.drift_observations is not None and access_profile.permits("instance"):
        domains.append("workspace_sources")
        requested_ids = {drift.citation_id for drift in observation.drift_observations}
        inventory = commitments()
        unavailable_ids = {
            item.citation_id for item in inventory.unavailable if item.citation_id in requested_ids
        }
        items.extend(
            _citation_unavailable_item(item)
            for item in inventory.unavailable
            if item.citation_id in requested_ids
        )
        for drift in observation.drift_observations:
            if drift.citation_id in unavailable_ids:
                # Its cited Capture is unreadable, named above; it is not a
                # mismatched or unknown citation and the rest still checks.
                continue
            expected = inventory.by_id.get(drift.citation_id)
            if expected is None or expected.commitment_digest != drift.expected_commitment_digest:
                raise NextWorkspaceObservationInvalid(
                    f"{NextWorkspaceObservationInvalid.code}: "
                    f"citation {drift.citation_id} does not match accepted state"
                )
            if drift.observed_commitment_digest == drift.expected_commitment_digest:
                continue
            items.append(
                _citation_drift_item(
                    expected,
                    coordinate=coordinate,
                    drift_state="changed",
                    observed_window_digest=drift.observed_commitment_digest,
                )
            )
    elif (
        observation.source_observations is not None
        or observation.observed_roots is not None
        or observation.observed_source_ids is not None
    ) and access_profile.permits("instance"):
        domains.append("workspace_sources")
        source_obs = observation.source_observations or ()
        observed = {source.source_id: source for source in source_obs}
        scope = observation.observed_source_ids
        scope_set = None if scope is None else frozenset(scope)
        observed_source_ids = scope
        used_served = served is not None and served.citations is not None
        if used_served and scope is not None and scoped_target is None:
            assert served is not None
            unobserved_sources_omitted = served.unobserved_sources_omitted
        inventory = commitments()
        items.extend(_citation_unavailable_item(item) for item in inventory.unavailable)
        defective_scan_notes = {
            source.source_id: notes
            for source in source_obs
            for notes in (_source_scan_defect_notes(source),)
            if notes is not None
        }
        cited_source_ids = tuple(
            sorted(
                {
                    commitment.source_id
                    for commitment in inventory.by_id.values()
                    if commitment.source_id is not None
                    and commitment.source_digest is not None
                    and commitment.source_kind != "snapshot"
                    and (not used_served or scope_set is None or commitment.source_id in scope_set)
                }
            )
        )
        resolved_internal = (
            internal_coordinate
            if internal_coordinate is not None
            else instance.resolve_accepted_coordinate(
                git_oid=coordinate.git_oid,
                semantic_root=coordinate.semantic_root,
                generation_root=coordinate.generation_root,
                compiler_digest=coordinate.compiler_digest,
            )
        )
        registered_sources = (
            sources_by_ids(instance, resolved_internal, cited_source_ids)
            if cited_source_ids
            else {}
        )
        defective_commitments: dict[str, list[_CitationCommitment]] = defaultdict(list)
        observed_indexes: dict[str, _ObservedSourceIndex] = {}
        for citation_id in sorted(inventory.by_id, key=lambda item: item.encode("ascii")):
            commitment = inventory.by_id[citation_id]
            if (
                commitment.source_id is None
                or commitment.source_digest is None
                or commitment.source_kind == "snapshot"
            ):
                continue
            if (
                used_served
                and scoped_target is None
                and scope_set is not None
                and commitment.source_id not in scope_set
            ):
                continue
            reg = registered_sources.get(commitment.source_id)
            if reg is not None and reg.lifecycle.state != "live":
                reg = None
            if reg is not None and isinstance(reg.spec, (SnapshotSourceSpec, RemoteSourceSpec)):
                continue
            if scope_set is not None and commitment.source_id not in scope_set:
                unobserved_sources_omitted = True
                continue
            if reg is not None and isinstance(reg.spec, WorkspaceSourceSpec):
                if observation.observed_roots is not None:
                    if reg.spec.root not in observation.observed_roots:
                        unobserved_roots.add(reg.spec.root)
                        continue
                    if observed.get(commitment.source_id) is None:
                        items.append(
                            _citation_drift_item(
                                commitment,
                                coordinate=coordinate,
                                drift_state="gone",
                            )
                        )
                        continue
            elif reg is None:
                if observation.observed_roots is not None and not observation.observed_roots:
                    unobserved_roots.add("default")
                    continue
            src_obs = observed.get(commitment.source_id)
            src_index: _ObservedSourceIndex | None = None
            if src_obs is not None:
                src_index = observed_indexes.get(commitment.source_id)
                if src_index is None:
                    src_index = _index_source_observation(src_obs)
                    observed_indexes[commitment.source_id] = src_index
            item = _source_citation_item(
                citation_id=citation_id,
                commitment=commitment,
                observed=src_obs,
                coordinate=coordinate,
                observed_index=src_index,
            )
            if item is None:
                continue
            if (
                item.reason == "citation_source_unobserved"
                and commitment.source_id in defective_scan_notes
            ):
                defective_commitments[commitment.source_id].append(commitment)
                continue
            items.append(item)
        for source_id in sorted(defective_commitments, key=lambda item: item.encode("utf-8")):
            group = defective_commitments[source_id]
            items.append(
                _citation_unobserved_item(
                    group[0],
                    source_scan_notes=defective_scan_notes[source_id],
                    collapsed_citation_count=len(group),
                )
            )
    projection = observation.projection_coverage
    if (
        projection is not None
        and access_profile.permits("instance")
        and projection.coordinate.model_dump(mode="json")
        == AcceptedCoordinate.model_validate(coordinate.model_dump(mode="json")).model_dump(
            mode="json"
        )
        and "workspace_projections" not in domains
    ):
        domains.append("workspace_projections")
    return (
        tuple(domains),
        tuple(items),
        tuple(sorted(unobserved_roots, key=lambda item: item.encode("utf-8"))),
        observed_source_ids,
        unobserved_sources_omitted,
    )


def _citation_request(
    observation: NextWorkspaceObservation | None,
    *,
    scoped_claims: tuple[str, ...] | None = None,
) -> CitationRequest:
    """The citation commitments a workspace observation asks about: its drifted ids,
    its explicit ``observed_source_ids`` scope, specific Claims, or every commitment
    naming a source."""

    if observation is None:
        return None
    if observation.drift_observations is not None:
        return tuple(drift.citation_id for drift in observation.drift_observations)
    if scoped_claims is not None:
        if (
            observation.source_observations is not None
            or observation.observed_roots is not None
            or observation.observed_source_ids is not None
        ):
            from cruxible_core.consumers.next.facts import ClaimCitationRequest

            return ClaimCitationRequest(claim_ids=scoped_claims)
        return None
    if observation.observed_source_ids is not None:
        from cruxible_core.consumers.next.facts import SourceCitationRequest

        return SourceCitationRequest(observation.observed_source_ids)
    if observation.source_observations is not None or observation.observed_roots is not None:
        return "sources"
    return None


def _backed_claims(observation: NextWorkspaceObservation | None) -> tuple[str, ...]:
    """The Claims the observed projection markers are backed by: what their checks read."""

    if observation is None or observation.source_observations is None:
        return ()
    return tuple(
        sorted(
            {
                backing.identity.qualified
                for source in observation.source_observations
                for marker in source.marker_summaries
                for backing in marker.stamp.backing
                if isinstance(backing, ProjectionClaimBacking)
            }
        )
    )


def _consumer_healths(
    instance: PlaybillInstance,
    *,
    evaluation_time: datetime,
    access_profile: CoverageAccessProfile,
) -> tuple[ConsumerHealth, ...]:
    """Every active consumer's health, read once per request for its rows and its facet."""

    if not access_profile.permits("instance"):
        return ()
    from cruxible_core.consumers.runner import consumer_health

    return consumer_health(instance, now=evaluation_time)


def _consumer_stalled_items(
    healths: tuple[ConsumerHealth, ...],
    *,
    exclude_stopped_lines: frozenset[str] = frozenset(),
) -> tuple[PlaybillNextItemV1, ...]:
    """A daemon consumer that stopped by itself, or stopped keeping up with its work.

    Consumers are operational state, measured now, like mirror health: an arm
    that stopped, or a worker that stopped advancing, is invisible anywhere
    else, and automation that quietly stops is the failure it otherwise hides.
    A deliberate disarm is not a finding. Each kind names its own repair.

    Lines already carrying a ``line_disabled_by_upgrade`` item are excluded when
    their arm is merely ``stopped`` so an upgrade does not emit two competing
    findings with the same ``line.enable`` repair.
    """

    return tuple(
        _item(
            severity="repair",
            reason="consumer_stalled",
            subject_identity=health.consumer_id,
            detail={"kind": health.kind, "state": health.state, **health.detail},
            repair=PlaybillNextRepairV1(
                operation=cast(NextRepairOperation, normalize_code(health.repair.operation)),
                target=health.consumer_id,
                required_change=health.repair.required_change,
                arguments=health.repair.arguments,
            ),
        )
        for health in healths
        if health.state in {"stopped", "stalled"}
        and health.repair is not None
        and not (
            health.kind == "lines"
            and health.state == "stopped"
            and health.consumer_id in exclude_stopped_lines
        )
    )


def _line_settled_refusal_items(
    instance: PlaybillInstance,
    *,
    coordinate: AcceptedProjectionCoordinate,
    access_profile: CoverageAccessProfile,
) -> tuple[PlaybillNextItemV1, ...]:
    """Live Lines whose current version settled items matching earlier refusals.

    Settled items skip review, so a receipt on one is easy to miss. One row per
    live Line, read from the count kept for the Line's exact spec digest -- one
    keyed probe per live Line, never a walk of its runs. Counts are computed in
    post from the run journal (the next consumer's tick, and a bounded catch-up
    here), never on settle delivery.

    The repair is the Line successor, because that is what closes the row and
    what the evidence asks for: demote the Line to `max_authority: propose` so
    its results are reviewed again, or point it at a fixed Procedure. Either is a
    new Line version, whose count starts empty. The runs that settled the items
    are named for `get` (the latest in related identities, which `run get` reads
    with each item's receipts) before deciding which.
    """

    if not access_profile.permits("instance"):
        return ()
    with instance.bind_accepted_projection(coordinate) as projection:
        lines = tuple(
            (str(identity), str(digest))
            for identity, digest in projection.typed.connection.execute(
                "SELECT identity,artifact_digest FROM lines WHERE lifecycle='live' "
                "ORDER BY identity"
            )
        )
    if not lines:
        return ()
    from cruxible_core.service.procedures.settled_refusals import (
        NEXT_CATCH_UP_STEPS,
        catch_up_settled_refusals,
        count_settled_refusals_step,
    )

    # Settlements are counted in post; a bounded catch-up makes the row current
    # when it is looked at. The read builds the index if it must (as every read
    # does); a busy index skips the count, and the next read or the consumer's
    # next tick counts what is left, from the persisted cursor.
    index = instance.refusal_index()
    index.coverage(instance)  # a read allowed to wait builds the index if it must
    catch_up_settled_refusals(instance, steps=NEXT_CATCH_UP_STEPS, wait=False)
    # The counts and their coverage come from one final read, after this
    # request's own catch-up: they describe the same snapshot.
    counts, coverage = index.settled_refusals_with_coverage(instance, lines)
    if coverage is None:
        # That read may have completed the retirements the steps were spending
        # themselves on; count what was waiting on them before answering.
        step = count_settled_refusals_step(instance, wait=False)
        if step.records:
            counts, coverage = index.settled_refusals_with_coverage(instance, lines)
    flagged = [found for key in lines if (found := counts.get(key)) is not None]
    if not flagged:
        return ()
    # The repair payload restates each flagged Line from its record: one batched
    # read of the flagged Lines' specs at the coordinate, never of their runs.
    paths = {
        found.line_identity: line_spec_path(found.line_identity.removeprefix("Line:"))
        for found in flagged
    }
    specs = instance.blobs_at(coordinate.git_oid, tuple(sorted(set(paths.values()))))
    items: list[PlaybillNextItemV1] = []
    for found in flagged:
        path = paths[found.line_identity]
        content = specs.get(path)
        spec = None if content is None else parse_line_spec(content, path=path)
        items.append(
            _item(
                severity="warning",
                reason="line_settled_prior_refusals",
                subject_identity=found.line_identity,
                related_identities=(f"ProcedureRun:{found.latest_run_id}",),
                detail={
                    "line_spec_digest": found.line_spec_digest,
                    "settled_items_matching_refusals": found.items,
                    "settled_runs": found.runs,
                    "latest_run_id": found.latest_run_id,
                    "latest_settled_at": found.latest_settled_at,
                    **(
                        {}
                        if coverage is None
                        else {"counted_through_generation": coverage.indexed_through_generation}
                    ),
                    "detail": (
                        f"{found.line_identity} settled {found.items} item"
                        f"{'s' if found.items != 1 else ''} that match earlier refusals "
                        "of the same statement on the same evidence; settled items skip "
                        "review. Read the runs, then submit the repair payload: the same "
                        "Line capped at max_authority: propose, so its results are "
                        "reviewed again. Or bind it to a fixed Procedure: the same payload "
                        "with procedure_name naming the fixed version."
                    ),
                },
                repair=_line_demotion_repair(found.line_identity, spec),
            )
        )
    return tuple(items)


def _line_demotion_repair(line_identity: str, spec: LineSpec | None) -> PlaybillNextRepairV1:
    """The Line successor that closes a settled-prior-refusals row, filled from the Line.

    Same identity, the same Procedure, bindings, acquisition, parameters,
    budgets and trigger input, capped at `max_authority: propose`: lowering
    pins the Procedure by name and makes it the Line's successor, whose count
    starts empty. A Line whose record cannot be read (never at an accepted
    coordinate) keeps the template that starts the payload.
    """

    if spec is None:
        return PlaybillNextRepairV1(
            operation="cruxible.write",
            target=line_identity,
            required_change="demote_the_line_to_propose_or_bind_a_fixed_procedure",
            arguments={"example": "line"},
        )
    budgets = spec.budgets
    payload = LineInput(
        kind="line",
        name=spec.identity.name,
        procedure_name=spec.procedure.target.name,
        bindings={
            key: f"{binding.build.target.name}#{binding.operation}"
            for key, binding in spec.bindings.items()
        },
        acquisition=dict(spec.acquisition),
        max_authority="propose",
        trigger_input=spec.trigger_input,
        parameters=cast(dict[str, object], spec.model_dump(mode="json")["parameters"]),
        budgets=LineBudgetsInput.model_validate(budgets.model_dump(mode="json")),
        occurrence_epoch=spec.occurrence_epoch,
    )
    return PlaybillNextRepairV1(
        operation="cruxible.write",
        operands_to_add=("because",),
        target=line_identity,
        required_change="demote_the_line_to_propose_or_bind_a_fixed_procedure",
        arguments={"line": spec.identity.name, "definitions": [payload.model_dump(mode="json")]},
    )


def _line_upgrade_items(
    instance: PlaybillInstance, *, access_profile: CoverageAccessProfile
) -> tuple[PlaybillNextItemV1, ...]:
    if not access_profile.permits("instance"):
        return ()
    from cruxible_core.consumers.next.line_upgrades import disabled_upgrades, unenabled_lines

    # A Line starts disabled: until its first enablement, name the enable.
    added = tuple(
        _item(
            # A choice the operator owns, not a problem: setup, after every problem.
            severity="setup",
            reason="line_not_enabled",
            subject_identity=line,
            detail={"detail": "accepted but never enabled; enable it to run on its Triggers"},
            repair=PlaybillNextRepairV1(
                operation="cruxible.line.enable",
                target=line,
                required_change="enable_the_line_to_run_it_on_its_triggers",
                arguments={"line": line.removeprefix("Line:")},
            ),
        )
        for line in unenabled_lines(instance)
    )
    return added + tuple(
        _item(
            severity="repair",
            reason="line_disabled_by_upgrade",
            subject_identity=line,
            detail={
                "procedure_version": version,
                "detail": f"disabled by upgrade to {version}; enable to resume",
            },
            repair=PlaybillNextRepairV1(
                operation="cruxible.line.enable",
                target=line,
                required_change="enable_the_upgraded_line_to_resume",
                arguments={"line": line.removeprefix("Line:")},
            ),
        )
        for line, version in disabled_upgrades(instance)
    )


def _line_run_failure_items(
    instance: PlaybillInstance, *, access_profile: CoverageAccessProfile
) -> tuple[PlaybillNextItemV1, ...]:
    """Lines whose latest run of a Trigger's occurrence failed, with the failure's cause.

    A manual ``line run`` is never a row (its caller saw the failure); a later
    succeeded or halted run of the Line clears it. The repair is the declared
    change for the failure code when there is one: a transport error clears
    once the target is reachable, an HTTP status is the input's to revise.
    """

    if not access_profile.permits("instance"):
        return ()
    from cruxible_client.contracts.repairs import DECLARED_HAND_EDIT_CHANGES
    from cruxible_core.consumers.next.run_failures import line_run_failures

    items = []
    for failure in line_run_failures(instance):
        detail: dict[str, object] = {
            "run_id": failure.run_id,
            "finalized_at": failure.finalized_at,
            "failure_code": failure.failure_code,
            "detail": "a run of a Trigger's occurrence failed; the Line's next run that "
            "succeeds or halts clears this",
        }
        if failure.cause is not None:
            detail["cause"] = failure.cause
        items.append(
            _item(
                severity="repair",
                reason="line_run_failed",
                subject_identity=failure.line,
                detail=detail,
                repair=PlaybillNextRepairV1(
                    operation="hand_edit",
                    target=failure.line,
                    required_change=DECLARED_HAND_EDIT_CHANGES.get(
                        failure.failure_code or "",
                        "read_the_failed_run_fix_its_cause_then_let_the_line_run_again",
                    ),
                ),
            )
        )
    return tuple(items)


def _line_input_items(
    instance: PlaybillInstance,
    *,
    workspace_file_reader: WorkspaceFileReader | None,
    access_profile: CoverageAccessProfile,
) -> tuple[PlaybillNextItemV1, ...]:
    """Workspace files that enabled or Runbook-named Lines read and that are not there.

    From the index the line-inputs fold keeps as definitions are accepted, one
    no-follow stat per indexed input with the daemon's own reader: never a
    workspace scan, never run history. A Line that never ran is setup (the
    file was never supplied); one that ran is repair (the file vanished).
    """

    if workspace_file_reader is None or not access_profile.permits("instance"):
        return ()
    from cruxible_core.consumers.next.line_inputs import needed_workspace_inputs
    from cruxible_core.consumers.next.run_failures import lines_that_ran
    from cruxible_core.documents.workspace_file import WorkspaceFileReadRefused
    from cruxible_core.procedures.execution import (
        WorkspaceInputContext,
        workspace_input_repair,
    )

    missing = []
    for needed in needed_workspace_inputs(instance):
        try:
            state, _path_class = workspace_file_reader.presence(
                needed.relative_path, workspace=needed.workspace, max_bytes=needed.max_bytes
            )
        except WorkspaceFileReadRefused:
            continue  # no root to read under: environment status, not this row
        if state == "absent":
            missing.append(needed)
    ran = lines_that_ran(instance, (needed.line for needed in missing))
    items = []
    for needed in missing:
        context = WorkspaceInputContext(
            relative_path=needed.relative_path,
            parameter=needed.parameter,
            description=needed.description,
        )
        change = workspace_input_repair("missing", context)
        assert change is not None
        after_run = needed.line in ran
        items.append(
            _item(
                severity="repair" if after_run else "setup",
                reason="line_input_missing",
                subject_identity=needed.line,
                detail={
                    "node_id": needed.node_id,
                    "relative_path": needed.relative_path,
                    "parameter": needed.parameter,
                    "description": needed.description,
                    "detail": (
                        "the file this Line reads is gone since it last ran"
                        if after_run
                        else "the file this Line reads is not in the workspace yet"
                    ),
                },
                repair=PlaybillNextRepairV1(
                    operation="hand_edit",
                    target=f"workspace file {needed.relative_path}",
                    required_change=change,
                ),
            )
        )
    return tuple(items)


def _line_attention_items(
    instance: PlaybillInstance,
    *,
    evaluation_time: datetime,
    access_profile: CoverageAccessProfile,
    body_access: BodyAccessContext | None = None,
) -> tuple[PlaybillNextItemV1, ...]:
    """What enabled Lines owe explicit work after a daemon restart.

    A restart rolls an enabled Line forward-only: one row per range its
    daemon never matched, naming the exact ``line evaluate`` that covers it,
    and one row per Line whose pending work waits for ``line dispatch``.
    Automatically dispatching work matched before a restart is not done here.
    Only enabled Lines are read; a deliberate disable owes nothing.
    """

    if not access_profile.permits("instance"):
        return ()
    from cruxible_core.service.procedures.line_dispatch import line_attention

    gaps, pending = line_attention(instance, now=evaluation_time)
    items: list[PlaybillNextItemV1] = []
    # A cadence or cron Trigger's instants in the Line's uncovered ranges, summed
    # across every range into one row per Trigger: its first and last missed
    # instant and the count. Its repair evaluates the earliest range holding its
    # instants; once that range is covered the row moves on to the next one.
    missed: dict[tuple[str, str], list[Any]] = {}
    for gap in gaps:
        line = gap.line.removeprefix("Line:")
        since, until = format_datetime(gap.since), format_datetime(gap.until)
        evaluate = PlaybillNextRepairV1(
            operation="cruxible.line.evaluate",
            target=gap.line,
            required_change="evaluate_the_uncovered_range_then_dispatch_what_it_finds",
            arguments={"line": line, "since": since, "until": until},
        )
        if gap.missed:
            for trigger, first, last, count in gap.missed:
                held = missed.get((gap.line, trigger))
                if held is None:
                    missed[(gap.line, trigger)] = [first, last, count, evaluate]
                else:
                    held[0], held[1] = min(held[0], first), max(held[1], last)
                    held[2] += count
            continue
        items.append(
            _item(
                severity="repair",
                reason="line_coverage_gap",
                subject_identity=gap.line,
                detail={
                    "since": since,
                    "until": until,
                    "detail": "Daemon restarted; uncovered ranges require explicit evaluation.",
                },
                repair=PlaybillNextRepairV1(
                    operation="cruxible.line.evaluate",
                    target=gap.line,
                    required_change="evaluate_the_uncovered_range_then_dispatch_what_it_finds",
                    arguments={"line": line, "since": since, "until": until},
                ),
            )
        )
    items.extend(
        _missed_instants_item(
            trigger, target=target, first=first, last=last, count=count, repair=repair
        )
        for (target, trigger), (first, last, count, repair) in missed.items()
    )
    withheld_cache: dict[str, bool] = {}

    def _obligation_repair(item: Any) -> str | None:
        if item.repair is None:
            return None
        if body_access is not None and body_access.can_read_restricted:
            return str(item.repair)
        if item.run_id is None:
            return str(item.repair)
        rid = str(item.run_id)
        if rid not in withheld_cache:
            from cruxible_core.service.discovery.runs import run_values_withheld

            withheld_cache[rid] = run_values_withheld(instance, rid, body_access) is not None
        if not withheld_cache[rid]:
            return str(item.repair)
        if item.obligation_state == "proposal_open" and item.proposal_id is not None:
            return f"cruxible proposal review {item.proposal_id}"
        return "details withheld (body_restricted)"

    for work in pending:
        line_name = work.line.removeprefix("Line:")
        counts = {
            "pending": work.pending_count,
            "proposal_open": work.proposal_open_count,
            "review_required": work.review_required_count,
            "failed": work.failed_count,
        }
        oldest_obligations = []
        for item in work.oldest_obligations:
            visible_repair = _obligation_repair(item)
            oldest_obligations.append(
                {
                    "occurrence_id": item.occurrence_id,
                    "eligible_at": format_datetime(item.eligible_at),
                    "obligation_state": item.obligation_state,
                    **({"run_id": item.run_id} if item.run_id is not None else {}),
                    **({"proposal_id": item.proposal_id} if item.proposal_id is not None else {}),
                    **({"code": item.code} if item.code is not None else {}),
                    **({"repair": visible_repair} if visible_repair is not None else {}),
                }
            )
        detail: dict[str, object] = {
            "due": work.due,
            "oldest_eligible_at": format_datetime(work.oldest_eligible_at),
            "counts": counts,
            "oldest_obligations": oldest_obligations,
        }
        if work.pending_count > 0:
            detail["detail"] = (
                "Matched before a restart or evaluated explicitly; an enabled Line "
                "admits only what it matched itself."
            )
            repair = PlaybillNextRepairV1(
                operation="cruxible.line.dispatch",
                target=work.line,
                required_change="dispatch_the_lines_pending_work",
                arguments={"line": line_name},
            )
        elif work.proposal_open_count > 0:
            first_prop = next(
                (
                    item
                    for item in work.oldest_obligations
                    if item.obligation_state == "proposal_open" and item.proposal_id is not None
                ),
                None,
            )
            detail["detail"] = (
                "Line obligations await review of open proposals; accepting, rejecting, "
                "or withdrawing each proposal closes its obligation."
            )
            if first_prop is not None and first_prop.proposal_id is not None:
                detail["repair_command"] = f"cruxible proposal review {first_prop.proposal_id}"
                if first_prop.proposal_status == "awaiting_readmit":
                    repair = PlaybillNextRepairV1(
                        operation="cruxible.proposal.readmit",
                        target=first_prop.proposal_id,
                        required_change="readmit_the_stale_proposal",
                        arguments={"proposal_id": first_prop.proposal_id},
                    )
                else:
                    repair = PlaybillNextRepairV1(
                        operation="cruxible.get",
                        target=first_prop.proposal_id,
                        required_change="review_and_settle_or_reject_the_lines_open_proposal",
                        arguments={"ref": first_prop.proposal_id},
                    )
            else:
                repair = PlaybillNextRepairV1(
                    operation="cruxible.line.dispatch",
                    target=work.line,
                    required_change="dispatch_the_lines_pending_work",
                    arguments={"line": line_name},
                )
        else:
            first_unresolved = next(
                (
                    item
                    for item in work.oldest_obligations
                    if item.obligation_state in {"review_required", "failed"}
                ),
                None,
            )
            detail["detail"] = (
                "Line obligations stopped on a declared refusal or operational failure; "
                "inspect the run and resolve or re-run each obligation explicitly."
            )
            if first_unresolved is not None:
                detail["repair_command"] = (
                    f"cruxible line dispatch {line_name} "
                    f"--occurrence-id {first_unresolved.occurrence_id} "
                    "--resolve --because <note>"
                )
                target_ref = (
                    f"ProcedureRun:{first_unresolved.run_id}"
                    if first_unresolved.run_id is not None
                    else work.line
                )
                repair = PlaybillNextRepairV1(
                    operation="cruxible.get",
                    target=target_ref,
                    required_change="inspect_failed_or_refused_obligation_then_resolve_or_rerun",
                    arguments={"ref": target_ref},
                )
            else:
                repair = PlaybillNextRepairV1(
                    operation="cruxible.line.dispatch",
                    target=work.line,
                    required_change="dispatch_the_lines_pending_work",
                    arguments={"line": line_name},
                )
        items.append(
            _item(
                severity="repair",
                reason="line_work_pending",
                subject_identity=work.line,
                detail=detail,
                repair=repair,
            )
        )
    return tuple(items)


def _missed_record_binds(row: Any, current: Any) -> bool:
    """Whether a missed-instants record is the live Trigger version's own.

    A v8 record names its Trigger version. One migrated from v7 names none
    (``version=''``): it binds only when it fires the same target and the live
    version was already accepted when its first instant fell due -- otherwise a
    succession (retarget or reschedule) may have come after the outage, and
    the record is conservatively its predecessor's.
    """

    if row.version:
        return bool(row.version == current.version)
    return bool(row.action == current.action and current.accepted_at <= row.first_due)


def _missed_instants_item(
    trigger: str,
    *,
    target: str,
    first: datetime,
    last: datetime,
    count: int,
    repair: PlaybillNextRepairV1,
) -> PlaybillNextItemV1:
    return _item(
        severity="repair",
        reason="trigger_instants_missed",
        subject_identity=trigger,
        # An action is no artifact a reader can `get`; a Runbook or Line is.
        related_identities=() if target.startswith("action ") else (target,),
        detail={
            "since": format_datetime(first),
            "until": format_datetime(last),
            "count": count,
            "target": target,
            "detail": (
                "Its scheduled instants fell due while no daemon ran; they are skipped, "
                "never run late."
            ),
        },
        repair=repair,
    )


def _trigger_missed_items(
    instance: PlaybillInstance,
    *,
    access_profile: CoverageAccessProfile,
) -> tuple[PlaybillNextItemV1, ...]:
    """Authored timer Triggers aimed at a Runbook or an action that missed instants.

    The first evaluation after a restart records, per timer, the instants that
    fell due while no daemon ran; this reads that record (one row per timer),
    the live Triggers at the head (read once per generation), and per row one
    seek for the target's latest run. A row stands until its target runs after
    the restart: a run of the Runbook, or a fire of the action, scheduled or
    by hand. Line targets are read from the Line's own coverage gaps.
    """

    if not access_profile.permits("instance"):
        return ()
    from cruxible_client.contracts.triggers import RUNBOOK_FIRE_PREFIX, UNSERVED_INTERNAL_ACTIONS
    from cruxible_core.service.runbooks import latest_runbook_run
    from cruxible_core.triggers.journal import (
        internal_triggers,
        last_fired_at,
        missed_trigger_instants,
    )

    missed = missed_trigger_instants(instance)
    if not missed:
        return ()
    live = {item.trigger: item for item in internal_triggers(instance)}
    items = []
    for row in missed:
        current = live.get(row.trigger)
        if row.action in UNSERVED_INTERNAL_ACTIONS:
            # An accepted Trigger aimed at an action this release does not
            # serve: nothing runs it, and its repair would refuse.
            continue
        if current is None or not _missed_record_binds(row, current):
            # Retired, or succeeded since (another target or schedule): the
            # record is its predecessor's, and nothing owes it now.
            continue
        if row.action.startswith(RUNBOOK_FIRE_PREFIX):
            runbook = row.action.removeprefix(RUNBOOK_FIRE_PREFIX)
            ran = latest_runbook_run(instance, runbook)
            if ran is not None and ran.started_at >= row.restarted_at:
                continue
            target = f"Runbook:{runbook}"
            repair = PlaybillNextRepairV1(
                operation="cruxible.runbook.run",
                target=target,
                required_change="run_the_target_now_or_let_its_next_instant_run_it",
                arguments={"runbook": runbook},
            )
        else:
            fired = last_fired_at(instance, action=row.action)
            if fired is not None and fired >= row.restarted_at:
                continue
            target = f"action {row.action}"
            repair = PlaybillNextRepairV1(
                operation="cruxible.action.run",
                target=target,
                required_change="run_the_target_now_or_let_its_next_instant_run_it",
                arguments={"action": row.action},
            )
        items.append(
            _missed_instants_item(
                row.trigger,
                target=target,
                first=row.first_due,
                last=row.last_due,
                count=row.count,
                repair=repair,
            )
        )
    return tuple(items)


def _line_inbox_items(
    instance: PlaybillInstance,
    *,
    access_profile: CoverageAccessProfile,
) -> tuple[PlaybillNextItemV1, ...]:
    """One row per Line with unread inbox items: what it sent for judgment, and how many.

    The count is the Line's volume, read from a maintained per-Line tally, so
    the row costs the same however long the inbox's history is. An item that
    recurs after a disposition keeps its status and decision (a re-sighting
    of the same payload is not new work), so it does not count as unread again.
    """

    if not access_profile.permits("instance"):
        return ()
    from cruxible_core.exhaust.line_inbox import InboxUnavailable, LineInboxStore

    try:
        unread = LineInboxStore(instance).unread_by_line()
    except InboxUnavailable as exc:
        return (
            _item(
                severity="repair",
                reason="line_inbox_unread",
                subject_identity="inbox",
                detail={
                    "availability": "unavailable",
                    "payload_digest": exc.payload.digest,
                    "detail": "Inbox volume is unknown because its journal is incomplete.",
                },
                repair=PlaybillNextRepairV1(
                    operation="cruxible.inbox.list",
                    target="inbox",
                    required_change="restore_inbox_payload_and_rebuild_projection",
                ),
            ),
        )
    return tuple(
        _item(
            severity="repair",
            reason="line_inbox_unread",
            subject_identity=line,
            detail={
                "unread": count,
                "detail": f"{count} new inbox item{'s' if count != 1 else ''} from {line}.",
            },
            repair=PlaybillNextRepairV1(
                operation="cruxible.inbox.list",
                target=line,
                required_change="judge_the_lines_unread_inbox_items",
                arguments={"line": line.removeprefix("Line:"), "status": "unread"},
            ),
        )
        for line, count in unread
    )


def _kit_resume_items(
    instance: PlaybillInstance,
    *,
    access_profile: CoverageAccessProfile,
) -> tuple[PlaybillNextItemV1, ...]:
    """One row per recorded kit add whose resume refused, with the refusal and its repair.

    Read from the pending kit-resume rows alone. A kit still waiting on a provider
    install, including one that was rejected or withdrawn, is in ``kit status``
    only.
    """

    if not access_profile.permits("instance"):
        return ()
    from cruxible_core.service.kit_resume import blocked_kit_resumes

    return tuple(
        _item(
            severity="repair",
            reason="kit_resume_blocked",
            subject_identity=f"kit:{resume.kit_id}",
            detail={
                "kit_id": resume.kit_id,
                "version": resume.version,
                "actor_id": resume.actor_id,
                "recorded_at": resume.recorded_at,
                "detail": resume.detail,
            },
            repair=PlaybillNextRepairV1(
                operation="cruxible.kit.add",
                target=f"kit:{resume.kit_id}",
                required_change="resolve_the_refusal_then_add_the_kit_again",
                arguments={} if resume.source is None else {"reference": resume.source},
            ),
        )
        for resume in blocked_kit_resumes(instance)
    )


def _evidence_unavailable_items(
    instance: PlaybillInstance,
    *,
    coordinate: AcceptedProjectionCoordinate,
    access_profile: CoverageAccessProfile,
) -> tuple[PlaybillNextItemV1, ...]:
    """Cited Captures the store can no longer produce, as the evidence worker last saw.

    One row per Capture that live Claims still cite at this coordinate: a
    missing or rotted envelope, a rotted body, or a missing body its contract
    requires. The worker's findings are read, never recomputed here.
    """

    if not access_profile.permits("instance"):
        return ()
    from cruxible_core.consumers.next.evidence import evidence_findings

    findings = evidence_findings(instance)
    if not findings:
        return ()
    items: list[PlaybillNextItemV1] = []
    with instance.bind_accepted_projection(coordinate) as projection:
        for finding in findings:
            claims = tuple(
                row[0]
                for row in projection.typed.connection.execute(
                    "SELECT DISTINCT u.owner_key FROM citation_uses u "
                    "JOIN claims c ON c.identity=u.owner_key "
                    "WHERE u.owner_kind='Claim' AND c.lifecycle='live' AND u.capture_digest=? "
                    "ORDER BY u.owner_key",
                    (finding.capture_digest,),
                ).fetchall()
            )
            if not claims:
                continue
            subject = f"Capture:{finding.capture_digest}"
            items.append(
                _item(
                    severity="repair",
                    reason="evidence_unavailable",
                    subject_identity=subject,
                    related_identities=claims,
                    detail={
                        "capture_digest": finding.capture_digest,
                        "part": finding.part,
                        "object_digest": finding.object_digest,
                        "state": finding.state,
                        "checked_at": format_datetime(finding.checked_at),
                    },
                    repair=PlaybillNextRepairV1(
                        operation="hand_edit",
                        target=subject,
                        required_change=(
                            "restore_the_capture_from_backup_or_recapture_and_recite_its_claims"
                        ),
                    ),
                )
            )
    return tuple(items)


def _evidence_erased_items(
    instance: PlaybillInstance,
    *,
    coordinate: AcceptedProjectionCoordinate,
    access_profile: CoverageAccessProfile,
) -> tuple[PlaybillNextItemV1, ...]:
    """Live Claims left with no retained evidence: every cited Capture's body erased.

    The evidence worker records them as it follows the erasure journal and the
    generations; each row is confirmed here against this coordinate (still live,
    still citing, still erased), one indexed lookup per row. The verdict is not
    reinterpreted: the row resurfaces the Claim, and whoever reads it judges
    what fresh observation, if any, it should rest on.
    """

    if not access_profile.permits("instance"):
        return ()
    from cruxible_core.consumers.next.evidence import erased_claims
    from cruxible_core.evidence.capture_erasures import capture_erased

    found = erased_claims(instance)
    if not found:
        return ()
    items: list[PlaybillNextItemV1] = []
    with instance.bind_accepted_projection(coordinate) as projection:
        connection = projection.typed.connection
        for row in found:
            cited_rows = [
                (str(item[0]), str(item[1]))
                for item in connection.execute(
                    "SELECT u.use_key, u.capture_digest FROM citation_uses u "
                    "JOIN claims c ON c.identity=u.owner_key "
                    "WHERE u.owner_kind='Claim' AND u.owner_key=? AND c.lifecycle='live' "
                    "ORDER BY u.use_key",
                    (row.claim_identity,),
                )
            ]
            cited = {cap for _use_key, cap in cited_rows}
            captures = tuple(digest for digest in row.capture_digests if digest in cited)
            if not captures or not all(capture_erased(instance, digest) for digest in captures):
                continue
            claim_id = row.claim_identity.removeprefix("Claim:")
            content = instance.blob_at(coordinate.git_oid, claim_path(claim_id))
            if content is None:
                continue
            claim = parse_claim(content, path=claim_path(claim_id))
            citation = next(
                (use_key for use_key, cap in cited_rows if cap in captures),
                None,
            )
            items.append(
                _item(
                    severity="warning",
                    reason="claim_evidence_erased",
                    subject_identity=row.claim_identity,
                    related_identities=tuple(sorted(f"Capture:{digest}" for digest in captures)),
                    detail={
                        "erased_capture_digests": list(captures),
                        "predicate": claim.statement.predicate,
                        "checked_at": format_datetime(row.checked_at),
                    },
                    # Re-binding moves the citation onto a fresh Capture under
                    # the same contract. The Claim can also be revised or
                    # retired as it stands (an erased body verifies on the
                    # envelope plus the erasure record); re-binding is the
                    # repair that keeps it current.
                    repair=PlaybillNextRepairV1(
                        operation="cruxible.rebind",
                        target=row.claim_identity,
                        required_change="rebind_onto_a_fresh_capture_under_the_same_contract",
                        operands_to_add=("capture", "because"),
                        arguments={
                            "claim_id": claim_id,
                            **(
                                {}
                                if citation is None
                                else {"citation": citation.partition(":")[2][:12]}
                            ),
                        },
                    ),
                )
            )
    return tuple(items)


def _prediction_items(
    instance: PlaybillInstance,
    *,
    evaluation_time: datetime,
    access_profile: CoverageAccessProfile,
) -> tuple[PlaybillNextItemV1, ...]:
    """Unanswered prediction windows closed at the read instant, and unbindable anchors.

    One row per closed bound window whose own resolution journal holds no
    current answer, and one per anchor Capture whose material no longer binds
    the window its contract asks for. The worker tracks journal answers; reads
    apply the requested evaluation time to each stored window's end.
    """

    if not access_profile.permits("instance"):
        return ()
    from cruxible_core.consumers.next.predictions import settleable_windows, unbindable_anchors

    items: list[PlaybillNextItemV1] = []
    for owed in settleable_windows(instance, evaluation_time=evaluation_time):
        subject = owed.contract.identity.qualified
        event = None if owed.window.event is None else owed.window.event.model_dump(mode="json")
        items.append(
            _item(
                severity="repair",
                reason="prediction_settleable",
                subject_identity=subject,
                related_identities=(owed.hypothesis,),
                detail={
                    "bound_contract_id": owed.bound_contract_id,
                    "window": {
                        "starts_at": format_datetime(owed.window.starts_at),
                        "ends_at": format_datetime(owed.window.ends_at),
                    },
                    "anchor_event": event,
                },
                repair=PlaybillNextRepairV1(
                    operation="cruxible.prediction.settle",
                    target=subject,
                    required_change=(
                        "settle_with_the_claim_id_of_an_accepted_observation_in_its_window"
                    ),
                    # The bound contract id names the exact window; the daemon
                    # resolves its contract and anchor from it.
                    arguments={"prediction_id": owed.bound_contract_id},
                ),
            )
        )
    for anchor in unbindable_anchors(instance):
        subject = anchor.contract.identity.qualified
        items.append(
            _item(
                severity="repair",
                reason="prediction_window_unbindable",
                subject_identity=subject,
                related_identities=(anchor.hypothesis,),
                detail={
                    "anchor_event": anchor.event.model_dump(mode="json"),
                    "code": anchor.code,
                },
                repair=PlaybillNextRepairV1(
                    operation="hand_edit",
                    target=subject,
                    required_change="restore_the_anchor_capture_material_or_retire_the_contract",
                ),
            )
        )
    return tuple(items)


def _ledger_mirror_health(instance: PlaybillInstance) -> PlaybillNextHealthV1:
    """Where this instance's published copy of its ledger stands against the head.

    Measured at the accepted head, never at a coordinate the caller asked to
    read at. A push still in flight is informational (`publishing`); a failed
    push (`behind`) or a mirror nothing was ever published to
    (`never_published`) calls for attention, because what repairs it is off
    this host.
    """

    url = instance.ledger_mirror_url()
    if url is None:
        return PlaybillNextHealthV1(state="not_configured")
    state = instance.ledger_mirror_state()
    head = instance.accepted_coordinate()
    restore = PlaybillNextRepairV1(
        operation="hand_edit",
        target=url,
        required_change="restore_the_ledger_mirror_remote_or_its_credential",
    )
    if state is None or state.url != url:
        return PlaybillNextHealthV1(
            state="never_published",
            detail={"mirror_url": url, "message": "nothing has been published to this remote"},
            repair=restore,
        )
    if state.status == "current" and state.published_main_oid == head.git_oid:
        return PlaybillNextHealthV1(state="current", detail={"mirror_url": url})
    if state.status == "behind":
        return PlaybillNextHealthV1(
            state="behind",
            detail={
                "mirror_url": url,
                "attempted_at": state.attempted_at,
                "requested_sequence": state.requested_sequence,
                "published_sequence": state.published_sequence,
                "message": state.detail or "ledger publication failed",
                "publication_command": "cruxible ledger publish --json",
            },
            repair=restore,
        )
    return PlaybillNextHealthV1(
        state="publishing",
        detail={
            "mirror_url": url,
            "published_main_oid": state.published_main_oid,
            "accepted_git_oid": head.git_oid,
            "status": state.status,
        },
    )


def _compiler_health(instance: PlaybillInstance) -> PlaybillNextHealthV1:
    """The accepted compiler against the one this process writes at genesis.

    ``upgrade_available`` when an explicit edge leads from the accepted
    compiler to the running one (a revision-73 head under this release); an
    instance under a coordinate this release does not install refuses to open.
    """

    from cruxible_core.compiler.upgrades import supported_upgrade_targets

    accepted = instance.accepted_coordinate().compiler
    running = current_compiler_coordinate()
    detail = {
        "accepted_compiler_digest": accepted.rule_digest,
        "accepted_compiler_revision": compiler_revision_label(accepted),
        "running_compiler_digest": running.rule_digest,
        "running_compiler_revision": compiler_revision_label(running),
    }
    if accepted == running:
        return PlaybillNextHealthV1(state="current", detail=detail)
    if running.rule_digest in supported_upgrade_targets(accepted):
        return PlaybillNextHealthV1(
            state="upgrade_available",
            detail=detail,
            repair=PlaybillNextRepairV1(
                operation="cruxible.compiler.upgrade",
                target=running.rule_digest,
                required_change="back_up_then_upgrade_the_compiler",
            ),
        )
    return PlaybillNextHealthV1(state="no_upgrade_path", detail=detail)


#: One `line dispatch` admits at most this many occurrences.
_LINE_DISPATCH_LIMIT = 100


def _line_dispatch_health(
    instance: PlaybillInstance,
    *,
    coordinate: AcceptedProjectionCoordinate,
    evaluation_time: datetime,
    access_profile: CoverageAccessProfile,
) -> PlaybillNextHealthV1:
    """Line occurrences evaluated into the dispatch set and not yet admitted.

    Read from the dispatch projection's unresolved index at the evaluation
    time, never at a coordinate: the set is operational, and nothing admits it
    implicitly. An occurrence whose window has not closed is `waiting`; one
    that could be admitted now makes the facet `due`, and the repair names the
    Line holding the oldest such occurrence. Only live Lines count: a retired
    Line's pending work can never be admitted, so it is neither due nor a
    repair anyone could run.
    """

    if not access_profile.permits("instance"):
        return PlaybillNextHealthV1(state="not_observed")
    # Opening the store creates its directory; an instance that never evaluated
    # a Line has nothing pending and keeps no dispatch state.
    if not dispatch_root(instance).exists():
        return PlaybillNextHealthV1(state="idle")
    with LineDispatchStore(instance).locked() as connection:
        rows = connection.execute(
            "SELECT line_id,SUM(eligible_at<=?),COUNT(*),"
            "MIN(CASE WHEN eligible_at<=? THEN eligible_at END),MIN(eligible_at) "
            "FROM pending WHERE disposition='pending' GROUP BY line_id ORDER BY line_id",
            (format_datetime(evaluation_time),) * 2,
        ).fetchall()
    live: dict[str, str] = {}
    if rows:
        with instance.bind_accepted_projection(coordinate) as projection:
            # Each live Line's name, so the repair names the Line as people
            # type it rather than by its identity digest.
            live = {
                str(row[0]): str(row[1]).removeprefix("Line:")
                for row in projection.typed.connection.execute(
                    "SELECT identity_digest,identity FROM lines "
                    "WHERE lifecycle='live' AND identity_digest IN ("
                    + ",".join("?" for _ in rows)
                    + ")",
                    tuple(row[0] for row in rows),
                ).fetchall()
            }
        rows = [row for row in rows if row[0] in live]
    if not rows:
        return PlaybillNextHealthV1(state="idle")
    lines = [
        {
            "line_identity_digest": line_id,
            "due": due,
            "waiting": pending - due,
            "oldest_eligible_at": oldest,
        }
        for line_id, due, pending, _oldest_due, oldest in rows
    ]
    detail = {
        "due": sum(line["due"] for line in lines),
        "waiting": sum(line["waiting"] for line in lines),
        "lines": lines,
    }
    due_lines = [(oldest_due, line_id, due) for line_id, due, _, oldest_due, _ in rows if due]
    if not due_lines:
        return PlaybillNextHealthV1(state="waiting", detail=detail)
    _oldest, line_id, due = min(due_lines)
    dispatch = PlaybillNextRepairV1(
        operation="cruxible.line.dispatch",
        target=line_id,
        required_change="dispatch_the_due_line_occurrences",
        arguments={"line": live.get(line_id) or line_id, "limit": min(due, _LINE_DISPATCH_LIMIT)},
    )
    return PlaybillNextHealthV1(
        state="due",
        detail=detail,
        repair=dispatch.model_copy(
            update={"command": _repair_command(dispatch.operation, arguments=dispatch.arguments)}
        ),
    )


def _triggers_health(
    instance: PlaybillInstance,
    *,
    coordinate: AcceptedProjectionCoordinate,
    access_profile: CoverageAccessProfile,
) -> PlaybillNextHealthV1:
    """Which internal actions a live Trigger schedules, read at the coordinate.

    Informational, never blocking: an unscheduled action simply never fires,
    so the worker that follows it (evidence sweeps, anchor retries) stops
    advancing. The repair is authoring a Trigger aimed at it.
    """

    if not access_profile.permits("instance"):
        return PlaybillNextHealthV1(state="not_observed")
    with instance.bind_accepted_projection(coordinate) as projection:
        rows = projection.typed.connection.execute(
            "SELECT target,identity FROM triggers WHERE target_kind='action' "
            "AND lifecycle='live' ORDER BY target,identity"
        ).fetchall()
    scheduled: dict[str, list[str]] = {}
    for action, identity in rows:
        scheduled.setdefault(action, []).append(identity)
    from cruxible_core.server.registry import get_registry

    record = get_registry().get(instance.descriptor.instance_id)
    delivery_enabled = record is not None and record.floor_delivery
    # Workspace delivery defaults on when attached: an instance with it disabled
    # needs no floor schedule. Findings actions retain their existing advisory.
    # An opt-in action (curation detection, not served in this release) is
    # expected to be unscheduled.
    unscheduled = [
        action
        for action, spec in INTERNAL_ACTIONS.items()
        if action not in scheduled
        and not spec.opt_in
        and (spec.effect == "findings" or delivery_enabled)
    ]
    detail: dict[str, object] = {"scheduled": scheduled}
    if not unscheduled:
        return PlaybillNextHealthV1(state="scheduled", detail=detail)
    detail.update(
        unscheduled=unscheduled,
        message="; ".join(f"no trigger schedules {action}" for action in unscheduled),
    )
    author = PlaybillNextRepairV1(
        operation="cruxible.write",
        target=unscheduled[0],
        required_change="author_a_trigger_aimed_at_the_unscheduled_action",
        arguments={"example": "trigger"},
    )
    return PlaybillNextHealthV1(
        state="unscheduled",
        detail=detail,
        repair=author.model_copy(
            update={"command": _repair_command(author.operation, arguments=author.arguments)}
        ),
    )


def _consumers_health(
    instance: PlaybillInstance,
    healths: tuple[ConsumerHealth, ...],
    *,
    access_profile: CoverageAccessProfile,
    running: bool,
) -> PlaybillNextHealthV1:
    """How current the built-in workers' findings are that some rows are read from.

    Rows such as `evidence_unavailable` are what a worker last observed, not a
    computation at read time, so this says how far behind that observation is.
    Without a running consumer loop -- a library read, a daemon shutting down --
    those rows are as of each worker's last pass and nothing is advancing them.
    """

    if not access_profile.permits("instance"):
        return PlaybillNextHealthV1(state="not_observed")
    from cruxible_core.consumers.runner import consumer_kinds

    workers: list[dict[str, object]] = []
    for kind in consumer_kinds():
        if kind.effect_class not in {"findings", "workspace_output"}:
            continue
        if not kind.active(instance):
            if kind.effect_class == "findings":
                workers.append({"kind": kind.name, "state": "disabled"})
            continue
        workers.extend(
            {"kind": health.kind, "state": health.state, **health.detail}
            for health in healths
            if health.kind == kind.name
        )
    # Enabled Lines are governed consumers: their health is not a finding the
    # facet's state is about, but an instance caller reads it here without
    # the daemon's registry.
    arms = Counter(health.state for health in healths if health.kind == "line")
    states = {str(worker["state"]) for worker in workers}
    state = (
        "not_running"
        if not running
        else "stalled"
        if "stalled" in states
        else "lagging"
        if "lagging" in states
        else "current"
    )
    detail: dict[str, object] = {"workers": workers}
    if arms:
        detail["line_enablements"] = {
            "running": arms["running"],
            "stalled": arms["stalled"],
            "stopped": arms["stopped"],
        }
    return PlaybillNextHealthV1(state=state, detail=detail)


def _procedure_catalog_health(
    instance: PlaybillInstance,
    *,
    coordinate: AcceptedProjectionCoordinate,
    access_profile: CoverageAccessProfile,
    observation: NextWorkspaceObservation | None,
) -> PlaybillNextHealthV1:
    """Whether a workspace that asked for a complete Procedure catalog has one.

    The advisory is off unless a kit or workspace turns it on; a live Procedure
    missing from a catalog nobody asked to be complete is not a finding.
    """

    if (
        observation is None
        or observation.projection_coverage is None
        or observation.presentation_policy_notes
        or not access_profile.permits("instance")
    ):
        return PlaybillNextHealthV1(state="not_observed")
    coverage = observation.projection_coverage
    if coverage.coordinate.model_dump(mode="json") != AcceptedCoordinate.from_internal(
        coordinate
    ).model_dump(mode="json"):
        return PlaybillNextHealthV1(state="not_observed")
    policy = upgrade_presentation_policy(observation.presentation_policy or PresentationPolicyV1())
    if not policy.projection_advisories.procedure or "Procedure" not in coverage.complete_kinds:
        return PlaybillNextHealthV1(state="not_required")
    covered = {
        item.artifact.qualified for item in coverage.bindings if item.artifact.kind == "Procedure"
    }
    missing: list[tuple[str, dict[str, object]]] = []
    with instance.bind_accepted_projection(coordinate) as projection:
        procedures = projection.typed.procedure_inventory()
    for procedure in procedures:
        if procedure.lifecycle != "live" or procedure.identity in covered:
            continue
        identity = parse_artifact_identity(procedure.identity)
        catalog_entry: dict[str, object] = {
            "kind": "procedure",
            "procedure_identity": identity.model_dump(mode="json"),
            "locator": f"procedures/{identity.name}.md",
        }
        missing.append((identity.qualified, catalog_entry))
    if not missing:
        return PlaybillNextHealthV1(state="complete")
    missing.sort(key=lambda item: item[0].encode("utf-8"))
    identities = [item[0] for item in missing]
    entries = [item[1] for item in missing]
    return PlaybillNextHealthV1(
        state="missing",
        detail={
            "unprojected_procedure_ids": identities,
            "catalog_entries": entries,
            "message": "accepted Procedures have no configured workspace projection",
        },
        repair=PlaybillNextRepairV1(
            operation="hand_edit",
            target=".cruxible/files.yaml",
            required_change="add_procedure_projection_catalog_entries",
            arguments={"catalog_entries": entries},
        ),
    )


def _floor_health(
    instance: PlaybillInstance,
    *,
    coordinate: AcceptedCoordinate,
    observation: NextWorkspaceObservation | None,
) -> PlaybillNextHealthV1:
    """Whether the workspace's installed floor matches the accepted coordinate.

    A workspace that never configured a floor says nothing; a missing or
    stale one names the export that repairs it. An invalid floor is a
    blocking work row, not status.
    """

    if observation is None or (
        observation.floor_status is None and observation.installed_coordinate is None
    ):
        return PlaybillNextHealthV1(state="not_observed")
    status = observation.floor_status
    if status == "not_configured":
        return PlaybillNextHealthV1(state="not_configured")
    installed = observation.installed_coordinate
    detail = {
        "installed_coordinate": None if installed is None else installed.model_dump(mode="json"),
        "reported_status": status,
    }
    export = PlaybillNextRepairV1(
        operation="cruxible.floor.export",
        target=instance.descriptor.instance_id,
        required_change="replace_installed_floor",
        arguments={},
    )
    export = export.model_copy(
        update={"command": _repair_command(export.operation, arguments=export.arguments)}
    )
    if status == "missing":
        return PlaybillNextHealthV1(state="missing", detail=detail, repair=export)
    if status == "invalid":
        # The blocking floor_invalid row carries the repair.
        return PlaybillNextHealthV1(state="invalid", detail=detail)
    stale = (
        installed is not None
        and installed != AcceptedCoordinate.model_validate(coordinate.model_dump(mode="json"))
    ) or (status == "stale" and installed is None)
    if stale:
        return PlaybillNextHealthV1(state="stale", detail=detail, repair=export)
    return PlaybillNextHealthV1(state="current", detail=detail)


def _document_items(
    instance: PlaybillInstance,
    *,
    coordinate: AcceptedProjectionCoordinate,
    access_profile: CoverageAccessProfile,
    observation: NextWorkspaceObservation | None,
) -> tuple[PlaybillNextItemV1, ...]:
    if observation is None or not access_profile.permits("instance"):
        return ()
    items: list[PlaybillNextItemV1] = [
        _item(
            severity="repair",
            reason="workspace_binding_missing",
            subject_identity=binding.source_id,
            related_identities=(
                () if binding.document_id is None else (f"document:{binding.document_id}",)
            ),
            detail={
                "source_id": binding.source_id,
                "document_id": binding.document_id,
                "locator": binding.locator,
                "message": "the file catalog binds a workspace file that does not exist",
            },
            repair=PlaybillNextRepairV1(
                operation="hand_edit",
                target=binding.locator,
                required_change="restore_the_bound_file_or_fix_its_catalog_locator",
                arguments={"source_id": binding.source_id, "locator": binding.locator},
            ),
        )
        for binding in observation.missing_bindings
    ]
    if observation.source_observations is None:
        return tuple(items)
    tree = ClaimVerdictReadContext(instance, coordinate).tree
    for source in observation.source_observations:
        document_id = getattr(source, "document_id", None)
        if document_id is None:
            continue
        path = document_path(document_id)
        content = tree.get(path)
        if content is None:
            continue
        document = parse_document(content, path=path)
        if document.body_digest == source.observed_source_digest:
            continue
        identity = f"document:{document_id}"
        items.append(
            _item(
                severity="warning",
                reason="document_modified",
                subject_identity=identity,
                related_identities=(source.source_id,),
                detail={
                    "document_id": document_id,
                    "source_id": source.source_id,
                    "accepted_body_digest": document.body_digest,
                    "observed_source_digest": source.observed_source_digest,
                },
                # The catalogued file is the Document's next revision: propose
                # it through the source road, which compiles the file's exact
                # bytes against the accepted Document.
                repair=PlaybillNextRepairV1(
                    operation="cruxible.files.propose",
                    target=identity,
                    required_change="repropose_modified_document",
                    arguments={
                        "document_id": document_id,
                        "source_id": source.source_id,
                    },
                ),
            )
        )
    return tuple(items)


def _prior_refusal_detail(instance: PlaybillInstance, proposal_id: str) -> dict[str, object]:
    """How many earlier refusals a proposal's Claims match, when any do.

    A neutral count of receipts (`proposal review` shows each, as recorded); the
    row's reason and repair do not change.
    """

    receipts, coverage = instance.refusal_index().prior_refusals_with_coverage(
        instance, proposal_id
    )
    count = sum(len(items) for items in receipts.values())
    detail: dict[str, object] = {"prior_refusal_count": count} if count else {}
    if coverage is not None:
        # Neutral: the count covers retirements through this generation only.
        detail["prior_refusals_indexed_through"] = coverage.indexed_through_generation
    return detail


def _proposal_items(
    instance: PlaybillInstance,
    *,
    coordinate: AcceptedCoordinate,
    caller_principal_id: str | None,
    access_profile: CoverageAccessProfile,
    stale: tuple[StaleProposal, ...] | None = None,
) -> tuple[PlaybillNextItemV1, ...]:
    """Stale proposals: admitted work the head changed what it touches since its base.

    A proposal whose base merely moved is not here: nothing it touches changed,
    so approval or activation lands it at the head, and it shows as open. A
    stale one names its ``stale_paths``. Readmit recompiles retained
    authoring/write or Procedure inputs at the head, then follows ordinary
    approval policy; exact-byte origins retain byte readmission. Withdraw
    closes work that should never settle. The queue only explains the repair:
    it never recompiles while listing a row.

    Only the author may readmit, so a row shows only to its author: the
    daemon's authenticated caller, never a request field. A queue read
    without one -- an unattributed request -- has no rows here, as with
    approvals.
    """

    if caller_principal_id is None or not access_profile.permits("instance"):
        return ()
    evidence = instance.proposal_evidence()
    items: list[PlaybillNextItemV1] = []
    proposals = (
        stale
        if stale is not None
        else stale_unreadmitted_proposals(instance, coordinate, actor_id=caller_principal_id)
    )
    for proposal in proposals:
        detail: dict[str, object] = {
            "actor_id": proposal.actor_id,
            "admitted_at": proposal.admitted_at,
            "candidate_parent_semantic_root": proposal.candidate_parent_semantic_root,
            "accepted_semantic_root": coordinate.semantic_root,
            "target_ref": proposal.target_ref,
            "stale_paths": list(proposal.stale_paths),
            **_prior_refusal_detail(instance, proposal.proposal_id),
        }
        required_change = "readmit_as_its_author_or_withdraw_the_stale_proposal"
        detail["stale_repair"] = (
            "The head changed what it touches since its base (stale_paths): readmit "
            "recompiles at the head when the origin lowers; review any new candidate "
            "normally, or withdraw."
        )
        # A delegated settle re-lowers retained input and re-verifies its
        # mandate and condition at the head before publication. No authority
        # or human approval carries from the stale candidate.
        settle = evidence.read_admission(proposal.proposal_id).settle_submission
        if settle is not None:
            detail["settle_submission"] = {
                "mode": settle.mode,
                "mandate_digest": settle.mandate_digest,
            }
            if settle.mode == "delegated":
                required_change = (
                    "activate_or_readmit_to_recompile_and_reverify_the_settle_or_withdraw_it"
                )
        items.append(
            _item(
                severity="repair",
                reason="proposal_stale",
                subject_identity=proposal.proposal_id,
                related_identities=(proposal.target_ref,),
                detail=detail,
                repair=PlaybillNextRepairV1(
                    operation="cruxible.proposal.readmit",
                    target=proposal.proposal_id,
                    required_change=required_change,
                    arguments={"proposal_id": proposal.proposal_id},
                ),
            )
        )
    return tuple(items)


def _ordinary_principal_ids(
    instance: PlaybillInstance, coordinate: AcceptedProjectionCoordinate
) -> frozenset[str]:
    with instance.bind_accepted_projection(coordinate) as projection:
        return frozenset(
            row[0]
            for row in projection.typed.connection.execute(
                "SELECT principal_id FROM principals WHERE status='active' AND kind='ordinary'"
            )
        )


def _approval_items(
    instance: PlaybillInstance,
    *,
    coordinate: AcceptedProjectionCoordinate,
    caller_principal_id: str | None,
    access_profile: CoverageAccessProfile,
    ordinary: frozenset[str] | None = None,
    awaiting: tuple[ProposalAwaitingApproval, ...] | None = None,
    stale_awaiting: tuple[tuple[StaleProposal, int, int], ...] | None = None,
) -> tuple[PlaybillNextItemV1, ...]:
    """Open proposals waiting on an approval the calling principal may give.

    The principal is the daemon's authenticated caller, never a request field,
    and must be active and ordinary in the coordinate's registry: only such a
    signer's approval counts toward a candidate's requirement. A queue read
    without one -- an unattributed request -- has no rows here. Approving
    closes the row; so does another signer meeting the requirement first,
    since the candidate then waits on activation instead.
    """

    if caller_principal_id is None or not access_profile.permits("instance"):
        return ()
    resolved_ordinary = (
        ordinary if ordinary is not None else _ordinary_principal_ids(instance, coordinate)
    )
    proposals = (
        awaiting
        if awaiting is not None
        else proposals_awaiting_approval(
            instance,
            AcceptedCoordinate.from_internal(coordinate),
            principal_id=caller_principal_id,
            ordinary_principal_ids=resolved_ordinary,
        )
    )
    return tuple(
        _item(
            severity="repair",
            reason="proposal_awaiting_approval",
            subject_identity=proposal.proposal_id,
            related_identities=(proposal.target_ref,),
            detail={
                "actor_id": proposal.actor_id,
                "admitted_at": proposal.admitted_at,
                "candidate_digest": proposal.candidate_digest,
                "signer_id": caller_principal_id,
                "eligible_approvals": proposal.eligible_approvals,
                "minimum_distinct_signers": proposal.minimum_distinct_signers,
                "target_ref": proposal.target_ref,
                **_touches_detail(instance, proposal.proposal_id),
                **_prior_refusal_detail(instance, proposal.proposal_id),
            },
            repair=PlaybillNextRepairV1(
                operation="cruxible.proposal.approve",
                target=proposal.proposal_id,
                required_change="review_and_approve_the_candidate_with_your_signing_key",
                arguments={
                    "proposal_id": proposal.proposal_id,
                    "signer_id": caller_principal_id,
                },
            ),
        )
        for proposal in proposals
    ) + _stale_approval_items(
        instance,
        coordinate=coordinate,
        caller_principal_id=caller_principal_id,
        ordinary=resolved_ordinary,
        stale_awaiting=stale_awaiting,
    )


def _touches_detail(instance: PlaybillInstance, proposal_id: str) -> dict[str, object]:
    """``touches``: each Subject a proposal's Claims are about and the fields they write.

    As ``kind/id predicate`` strings, so a row names what the proposal would
    change without a review; absent for a proposal with no Claim member. One
    range of the proposal index's maintained Subject rows, by proposal.
    """

    from cruxible_core.service.proposals.proposals import proposal_touches

    touched = [
        f"{subject.removeprefix('subjects/').removesuffix('.json')} {predicate}"
        for subject, predicates in proposal_touches(instance, proposal_id=proposal_id)
        for predicate in predicates
    ]
    return {"touches": touched} if touched else {}


def _stale_approval_items(
    instance: PlaybillInstance,
    *,
    coordinate: AcceptedProjectionCoordinate,
    caller_principal_id: str,
    ordinary: frozenset[str],
    stale_awaiting: tuple[tuple[StaleProposal, int, int], ...] | None = None,
) -> tuple[PlaybillNextItemV1, ...]:
    """Stale proposals the caller would approve: stale, awaiting the author's readmit.

    Approvals are signed over the exact candidate, so a stale one is never
    approvable: the row offers no approve. Its repair, readmit, is withheld
    from the approver as the author's alone (``because: author``); once the
    author readmits, the successor shows here as an ordinary approval row.
    The author's own stale proposals are their ``proposal_stale`` rows.
    """

    tool = _REPAIR_TOOLS["cruxible.proposal.readmit"]
    assert tool is not None
    requires = PlaybillNextRepairRequirementV1(
        operation="cruxible.proposal.readmit",
        tool=tool,
        tier=_TIER_BY_RUNG[min(_tool_rung(tool), len(_TIER_BY_RUNG) - 1)],
        because=("author",),
    )
    proposals = (
        stale_awaiting
        if stale_awaiting is not None
        else stale_proposals_awaiting_approval(
            instance,
            AcceptedCoordinate.from_internal(coordinate),
            principal_id=caller_principal_id,
            ordinary_principal_ids=ordinary,
        )
    )
    return tuple(
        _item(
            severity="warning",
            reason="proposal_stale",
            subject_identity=proposal.proposal_id,
            related_identities=(proposal.target_ref,),
            detail={
                "actor_id": proposal.actor_id,
                "admitted_at": proposal.admitted_at,
                "awaiting": "author_readmit",
                "candidate_digest": proposal.candidate_digest,
                "candidate_parent_semantic_root": proposal.candidate_parent_semantic_root,
                "accepted_semantic_root": coordinate.semantic_root,
                "signer_id": caller_principal_id,
                "eligible_approvals": eligible,
                "minimum_distinct_signers": minimum,
                "target_ref": proposal.target_ref,
                "stale_paths": list(proposal.stale_paths),
                "detail": "stale: the head changed what it touches since its base "
                "(stale_paths); it awaits its author's readmit, then your review. A stale "
                "candidate is never approvable.",
                **_prior_refusal_detail(instance, proposal.proposal_id),
            },
            repair=None,
            repair_requires=requires,
        )
        for proposal, eligible, minimum in proposals
        if proposal.actor_id != caller_principal_id
    )


def _activation_items(
    instance: PlaybillInstance,
    *,
    coordinate: AcceptedProjectionCoordinate,
    caller_principal_id: str | None,
    access_profile: CoverageAccessProfile,
    ordinary: frozenset[str] | None = None,
    ready: tuple[ProposalAwaitingActivation, ...] | None = None,
) -> tuple[PlaybillNextItemV1, ...]:
    """The calling principal's own open proposals that activation is next for.

    The caller is the daemon's authenticated principal, as for approval rows.
    A proposal it authored that needs no approval, or whose requirement other
    signers met, waits only on activation; activating it closes the row. A
    proposal still waiting on others' approval is theirs to approve and shows
    in their queues as ``proposal_awaiting_approval``.
    """

    if caller_principal_id is None or not access_profile.permits("instance"):
        return ()
    resolved_ordinary = (
        ordinary if ordinary is not None else _ordinary_principal_ids(instance, coordinate)
    )
    proposals = (
        ready
        if ready is not None
        else proposals_awaiting_activation(
            instance,
            AcceptedCoordinate.from_internal(coordinate),
            principal_id=caller_principal_id,
            ordinary_principal_ids=resolved_ordinary,
        )
    )
    return tuple(
        _item(
            severity="repair",
            reason="proposal_awaiting_activation",
            subject_identity=proposal.proposal_id,
            related_identities=(proposal.target_ref,),
            detail={
                "admitted_at": proposal.admitted_at,
                "candidate_digest": proposal.candidate_digest,
                "approvals": proposal.approvals,
                "target_ref": proposal.target_ref,
                **_touches_detail(instance, proposal.proposal_id),
                **_prior_refusal_detail(instance, proposal.proposal_id),
            },
            repair=PlaybillNextRepairV1(
                operation="cruxible.proposal.activate",
                target=proposal.proposal_id,
                required_change=(
                    "activate_your_proposal_its_approvals_are_met"
                    if proposal.approval_required or proposal.approvals > 0
                    else "activate_your_proposal_it_needs_no_approval"
                ),
                arguments={"proposal_id": proposal.proposal_id},
            ),
        )
        for proposal in proposals
    )


def _mandate_items(
    instance: PlaybillInstance,
    *,
    coordinate: AcceptedProjectionCoordinate,
    evaluation_time: datetime,
    expiring_within: CanonicalDuration,
    access_profile: CoverageAccessProfile,
    expiring: tuple[str, ...] | None = None,
) -> tuple[PlaybillNextItemV1, ...]:
    """Live ProcedureMandates whose validity window closes within the lead time.

    A mandate is the standing authority a Procedure's terminals run under: once
    `expires_at` passes every run it covers refuses as `procedure_mandate_expired`,
    so an expiring mandate should be renewed in place or retired. Lead time is
    clamped to `min(expiring_within, ttl / 4)` (matching `_expiring_lead` for
    evidence) so short-lived grants do not warn right after creation. A suspended
    mandate authorizes nothing already, so its lapse changes nothing and is not
    reported. ``expiring`` names candidates from the next worker's expiry index,
    at the head; without it the projection is read.
    """

    from cruxible_core.service.discovery.operational import mandate_expiring_lead

    if not access_profile.permits("instance"):
        return ()
    start = utc_microseconds(evaluation_time)
    assert start is not None
    within = timedelta(microseconds=expiring_within.microseconds)
    items: list[PlaybillNextItemV1] = []
    with instance.bind_accepted_projection(coordinate) as projection:
        if expiring is None:
            rows = projection.typed.connection.execute(
                "SELECT identity,artifact_digest,line_identity FROM procedure_mandates "
                "WHERE lifecycle='live' AND expires_at_us>? AND expires_at_us<=? ORDER BY identity",
                (start, start + expiring_within.microseconds),
            ).fetchall()
        else:
            rows = [
                row
                for identity in expiring
                for row in projection.typed.connection.execute(
                    "SELECT identity,artifact_digest,line_identity FROM procedure_mandates "
                    "WHERE identity=?",
                    (identity,),
                )
            ]
        for identity, digest, line_identity in rows:
            mandate = projection.typed.source(identity)
            if not isinstance(mandate, ProcedureMandate):
                raise NextAcceptedStateInvalid(
                    f"{NextAcceptedStateInvalid.code}: accepted ProcedureMandate "
                    f"{identity} has no valid source"
                )
            if mandate.suspended:
                continue
            lead = mandate_expiring_lead(mandate, within=within)
            if evaluation_time < mandate.expires_at - lead:
                continue
            items.append(
                _item(
                    severity="warning",
                    reason="mandate_expiring",
                    subject_identity=identity,
                    related_identities=(line_identity,),
                    detail={
                        "mandate_digest": digest,
                        "line_identity": line_identity,
                        "grants": mandate.grants,
                        "valid_from": format_datetime(mandate.valid_from),
                        "expires_at": format_datetime(mandate.expires_at),
                    },
                    repair=PlaybillNextRepairV1(
                        operation="cruxible.write",
                        operands_to_add=("because",),
                        target=identity,
                        required_change="renew_or_retire_mandate",
                        arguments={
                            "example": "procedure-mandate",
                            "mandate_name": mandate.identity.name,
                            "line": mandate.line.target.name,
                        },
                    ),
                )
            )
    return tuple(items)


def _undeclared_kind_items(
    instance: PlaybillInstance,
    *,
    coordinate: AcceptedProjectionCoordinate,
    access_profile: CoverageAccessProfile,
    live_kinds: tuple[tuple[str, int, str], ...] | None = None,
) -> tuple[PlaybillNextItemV1, ...]:
    """Kinds with live Subjects that no SubjectKind has ever declared (identity D1).

    Such a kind's Subjects stay readable and claimable, but no new one can be
    created until a SubjectKind says how core names it. A kind whose SubjectKind
    was retired was closed on purpose and is not reported. ``live_kinds`` are the
    next worker's per-kind counts, at the head; without them the Subject rows
    are grouped once.
    """

    if not access_profile.permits("instance"):
        return ()
    with instance.bind_accepted_projection(coordinate) as projection:
        connection = projection.typed.connection
        live = (
            connection.execute(
                "SELECT subject_kind, count(*), min(path) FROM subjects WHERE lifecycle='live' "
                "GROUP BY subject_kind ORDER BY subject_kind"
            ).fetchall()
            if live_kinds is None
            else live_kinds
        )
        declared = {
            str(row[0]).removeprefix("SubjectKind:")
            for row in connection.execute("SELECT identity FROM subject_kinds")
        }
    items: list[PlaybillNextItemV1] = []
    for kind, count, first in live:
        if str(kind) in declared:
            continue
        # The row is about the kind, which has no artifact yet: it names the
        # kind's first live Subject, which `get` reads.
        identity = "Subject:" + str(first).removeprefix("subjects/").removesuffix(".json")
        items.append(
            _item(
                severity="warning",
                reason="subject_kind_undeclared",
                subject_identity=identity,
                detail={
                    "kind": str(kind),
                    "live_subjects": int(count),
                    # The single-key unique shape keeps `kind/<slug>` working:
                    # author the slug ClaimType too if the kind has none.
                    "author": {
                        "kind": "subject_kind",
                        "name": str(kind),
                        "keys": [f"{kind}.slug"],
                        "uniqueness": "unique",
                    },
                },
                repair=PlaybillNextRepairV1(
                    operation="cruxible.write",
                    target=f"SubjectKind:{kind}",
                    required_change="author_a_subject_kind_declaring_how_new_subjects_are_named",
                    arguments={"example": "subject-kind"},
                ),
            )
        )
    return tuple(items)


def _registered_blocks(
    instance: PlaybillInstance,
) -> dict[tuple[str, str], ProjectionBlockRegistration] | None:
    """Fold every block this instance registers, keyed on the pair the page names."""

    return registered_projection_blocks(instance)


_DEFAULT_REGISTERED_BLOCKS = _registered_blocks


def _registered_blocks_for_sources(
    instance: PlaybillInstance, source_ids: Sequence[str]
) -> frozenset[tuple[str, str]] | None:
    """Resolve registered block identities only for ``source_ids`` (fail-closed ``None``).

    Verifies that the declaration root itself is accessible and enumerable in O(1)
    (without scanning all ``B_total`` unrelated source directories) before reading
    declarations only for the observed ``source_ids``.
    """

    decl_root = _declaration_root(instance)
    try:
        root_stat = os.stat(decl_root)
    except FileNotFoundError:
        return frozenset()
    except OSError:
        return None
    if not stat.S_ISDIR(root_stat.st_mode):
        return None
    try:
        fd = os.open(decl_root, os.O_RDONLY | os.O_DIRECTORY)
        os.close(fd)
    except OSError:
        return None
    if not os.access(decl_root, os.R_OK | os.X_OK):
        return None
    pairs: set[tuple[str, str]] = set()
    for source_id in dict.fromkeys(source_ids):
        blocks = source_projection_blocks(instance, source_id)
        if blocks is None:
            return None
        for block_id in blocks:
            pairs.add((source_id, block_id))
    return frozenset(pairs)


def _projection_marker_invalid_item(
    *,
    source_id: str,
    block_id: str | None,
    marker_status: Literal["invalid", "registered_marker_missing"],
) -> PlaybillNextItemV1:
    target = f"{source_id}#{block_id}" if block_id is not None else source_id
    detail: dict[str, str] = {
        "source_id": source_id,
        "error_code": "cruxible.projection.marker_invalid",
        "marker_status": marker_status,
    }
    arguments = {"source_id": source_id}
    if block_id is not None:
        detail["block_id"] = block_id
        arguments["block_id"] = block_id
    # A registered block whose marker is not in the page is the author having
    # removed it. The instance is the half that still expects it, so the repair
    # is to release the registration, not to put back a block a ruling may have
    # told the author to delete -- which was the only named repair before
    # `block depublish` existed, and the reason a re-modelled page had none.
    return _item(
        severity="blocking",
        reason="projection_marker_invalid",
        subject_identity=target,
        related_identities=(),
        detail=detail,
        repair=PlaybillNextRepairV1(
            operation=(
                "cruxible.block.depublish"
                if marker_status == "registered_marker_missing"
                else "cruxible.block.repin"
            ),
            target=target,
            required_change=(
                "depublish_or_restore_the_registered_block"
                if marker_status == "registered_marker_missing"
                else "restore_projection_frame_then_repin"
            ),
            arguments=arguments,
        ),
    )


def _projection_items(
    instance: PlaybillInstance,
    *,
    coordinate: AcceptedProjectionCoordinate,
    evaluation_time: datetime,
    access_profile: CoverageAccessProfile,
    observation: NextWorkspaceObservation | None,
    verdicts_by_identity: MutableMapping[str, ClaimVerdictResult] | None = None,
    facts_reader: _AcceptedQueryFactsRead | None = None,
    resolution_statuses: Mapping[str, str] | None = None,
    served: ServedRows | None = None,
) -> tuple[PlaybillNextItemV1, ...]:
    """Report shared currency assessments without suppressing sibling findings.

    With ``served`` stored rows, the Claim backings' statuses and visibility are
    the maintained ones the same read took, and each query backing is evaluated
    over only its own predicates' facts, as the query verb serves it: query
    evaluation reads the verdict inputs of the Claims it selects (and their
    Subjects and Providers), which next's facts do not keep, so no maintained
    state can stand in for it. Folding, they share the request's facts.
    """

    if (
        observation is None
        or observation.source_observations is None
        or not access_profile.permits("instance")
    ):
        return ()
    observed_sources = tuple(observation.source_observations)
    if not observed_sources:
        return ()

    # Resolve registered block declarations only for the observed sources so
    # unrelated declared blocks elsewhere in the instance are never opened.
    # Preserves test monkeypatches on ``_registered_blocks`` directly.
    if _registered_blocks is _DEFAULT_REGISTERED_BLOCKS:
        registrations = _registered_blocks_for_sources(
            instance, tuple(source.source_id for source in observed_sources)
        )
    else:
        folded = _registered_blocks(instance)
        registrations = None if folded is None else frozenset(folded)
    items: list[PlaybillNextItemV1] = []
    for source in observed_sources:
        observed_block_ids = {marker.stamp.block_id for marker in source.marker_summaries}
        registered_block_ids = (
            {block_id for source_id, block_id in registrations if source_id == source.source_id}
            if registrations is not None
            else set()
        )
        missing_block_ids = registered_block_ids - observed_block_ids
        marker_invalid = bool(source.marker_notes)
        if marker_invalid and not missing_block_ids:
            items.append(
                _projection_marker_invalid_item(
                    source_id=source.source_id,
                    block_id=None,
                    marker_status="invalid",
                )
            )
        for block_id in sorted(missing_block_ids, key=lambda value: value.encode("utf-8")):
            items.append(
                _projection_marker_invalid_item(
                    source_id=source.source_id,
                    block_id=block_id,
                    marker_status=("invalid" if marker_invalid else "registered_marker_missing"),
                )
            )

    sources = tuple(source for source in observed_sources if source.marker_summaries)
    if not sources:
        return tuple(items)

    checks = ProjectionCheckContext(
        instance,
        coordinate=coordinate,
        evaluation_time=evaluation_time,
        stamps=tuple(marker.stamp for source in sources for marker in source.marker_summaries),
        facts_reader=facts_reader if served is None else None,
        verdicts_by_identity=verdicts_by_identity,
        resolution_statuses=resolution_statuses,
        backed_states=None if served is None else served.backed,
        registered_blocks=registrations,
    )
    for source in sources:
        for marker in source.marker_summaries:
            registration = (source.source_id, marker.stamp.block_id)
            if registrations is not None and registration not in registrations:
                target = f"{source.source_id}#{marker.stamp.block_id}"
                items.append(
                    _item(
                        severity="warning",
                        reason="unregistered_projection_block",
                        subject_identity=target,
                        related_identities=(),
                        detail={
                            "source_id": source.source_id,
                            "block_id": marker.stamp.block_id,
                        },
                        # A repin declares the block to the instance, so the
                        # verb that registers a marker is the verb that wrote
                        # it. Removing the marker is the other road, and the
                        # required change still names both.
                        repair=PlaybillNextRepairV1(
                            operation="cruxible.block.repin",
                            target=target,
                            required_change="remove_or_register_projection_block",
                            arguments={
                                "source_id": source.source_id,
                                "block_id": marker.stamp.block_id,
                            },
                            # A block taken down by depublish is detached: its
                            # markers come off and its body stays as prose. The
                            # page path is the client's, so detach names it.
                            alternatives=(
                                PlaybillNextRepairV1(
                                    operation="cruxible.block.detach",
                                    target=target,
                                    required_change="detach_projection_block",
                                    arguments={
                                        "source_id": source.source_id,
                                        "block_id": marker.stamp.block_id,
                                    },
                                ),
                            ),
                        ),
                    )
                )
            assessment = checks.read(BlockSyncReadRequest(stamp=marker.stamp))
            severity: NextSeverity = (
                "blocking" if marker.stamp.currency_policy == "require_current" else "warning"
            )
            stale = [b.identity.qualified for b in assessment.moved_backings]
            retired = [
                i.identity.qualified
                for i in assessment.issues
                if i.reason == "block_backing_retired"
            ]
            overturned = [
                i.identity.qualified
                for i in assessment.issues
                if i.reason == "block_backing_overturned"
            ]
            target = f"{source.source_id}#{marker.stamp.block_id}"
            identities = tuple(
                sorted(
                    (backing.identity.qualified for backing in marker.stamp.backing),
                    key=lambda value: value.encode("utf-8"),
                )
            )
            arguments = {"source_id": source.source_id, "block_id": marker.stamp.block_id}
            unresolved = tuple(
                i for i in assessment.issues if i.identity.qualified not in retired + overturned
            )
            if unresolved or (assessment.status == "refused" and not assessment.issues):
                items.append(
                    _item(
                        severity="blocking" if assessment.status == "refused" else severity,
                        reason="projection_backing_stale",
                        subject_identity=target,
                        related_identities=tuple(i.identity.qualified for i in unresolved),
                        detail={
                            "source_id": source.source_id,
                            "block_id": marker.stamp.block_id,
                            "backing_state": "unchecked"
                            if assessment.status == "unchecked"
                            else "invalid"
                            if assessment.status == "refused"
                            else "missing",
                            "issues": [i.model_dump(mode="json") for i in unresolved],
                            "message": assessment.detail,
                            "currency_policy": marker.stamp.currency_policy,
                        },
                        repair=PlaybillNextRepairV1(
                            operation="cruxible.block.repin",
                            target=target,
                            required_change="restore_dependency_check_then_review_and_repin",
                            arguments=arguments,
                        ),
                    )
                )
            if marker.observed_body_digest != marker.stamp.body_digest:
                items.append(
                    _item(
                        severity=severity,
                        reason="projection_dirty",
                        subject_identity=target,
                        related_identities=identities,
                        detail={
                            "source_id": source.source_id,
                            "block_id": marker.stamp.block_id,
                            "expected_body_digest": marker.stamp.body_digest,
                            "observed_body_digest": marker.observed_body_digest,
                        },
                        repair=PlaybillNextRepairV1(
                            operation="cruxible.block.repin",
                            target=target,
                            required_change="verify_alignment_then_repin_or_edit",
                            arguments=arguments,
                        ),
                    )
                )
            # A block holds a LIST. One member of it going away is not the
            # block going away: the proportionate repair is a repin that drops
            # that member and re-authors the prose around the rest. Releasing
            # the whole registration is right only when there is nothing left
            # to hold -- when every held member has retired or been overturned.
            held_members = frozenset(backing.identity.qualified for backing in marker.stamp.backing)
            gone = frozenset(retired) | frozenset(overturned)
            surviving = tuple(sorted(held_members - gone, key=lambda value: value.encode("utf-8")))
            exhausted = bool(held_members) and not surviving
            for moved, detail_key, change in (
                (retired, "retired_backings", "retired"),
                (overturned, "overturned_backings", "overturned"),
            ):
                if not moved:
                    continue
                related = tuple(sorted(moved, key=lambda value: value.encode("utf-8")))
                items.append(
                    _item(
                        severity=severity,
                        reason="projection_backing_stale",
                        subject_identity=target,
                        related_identities=related,
                        detail={
                            "source_id": source.source_id,
                            "block_id": marker.stamp.block_id,
                            detail_key: list(related),
                            # The discriminator the repair follows from: the
                            # row's operation is a function of whether the held
                            # list still has a member to hold.
                            "backing_state": "exhausted" if exhausted else change,
                            "surviving_backings": list(surviving),
                        },
                        # No verb republishes a retired backing. When something
                        # survives, the block is repinned onto exactly that;
                        # when nothing does, the registration is released and
                        # the marker leaves the page.
                        repair=(
                            PlaybillNextRepairV1(
                                operation="cruxible.block.depublish",
                                target=target,
                                required_change=f"depublish_{change}_backing_block",
                                arguments=arguments,
                            )
                            if exhausted
                            else PlaybillNextRepairV1(
                                operation="cruxible.block.repin",
                                target=target,
                                required_change=f"drop_the_{change}_backing_then_repin",
                                arguments={
                                    **arguments,
                                    "claim": [
                                        x.removeprefix("Claim:")
                                        for x in surviving
                                        if x.startswith("Claim:")
                                    ],
                                    "clear_claims": not any(
                                        x.startswith("Claim:") for x in surviving
                                    ),
                                },
                            )
                        ),
                    )
                )
            if stale:
                related = tuple(sorted(stale, key=lambda value: value.encode("utf-8")))
                items.append(
                    _item(
                        severity=severity,
                        reason="projection_backing_stale",
                        subject_identity=target,
                        related_identities=related,
                        detail={
                            "source_id": source.source_id,
                            "block_id": marker.stamp.block_id,
                            "stale_backings": list(related),
                            "backing_state": "revised",
                        },
                        # Nothing renders a block, so nothing converges one: a
                        # member that moved is answered by reading the prose
                        # against the new state and re-stamping the list.
                        repair=PlaybillNextRepairV1(
                            operation="cruxible.block.repin",
                            target=target,
                            required_change="review_block_supersede_prose_then_repin",
                            arguments=arguments,
                        ),
                    )
                )
    return tuple(items)


class _CallerView:
    """What this caller can run, decided once per request and cached per Line."""

    def __init__(
        self,
        instance: PlaybillInstance,
        *,
        surface: NextCallerSurface | None,
        tools: tuple[str, ...] | None,
        caller_rung: int | None,
        authoring_refusal: AuthoringRefusal | None = None,
    ) -> None:
        self.instance = instance
        self.surface = surface
        self.tools = None if tools is None else frozenset(tools)
        self.caller_rung = caller_rung
        self.authoring_refusal = authoring_refusal
        self._line_rungs: dict[str, int] = {}

    def _required_rung(self, repair: PlaybillNextRepairV1, tool: str) -> int:
        static = _tool_rung(tool)
        if repair.operation in {"cruxible.line.evaluate", "cruxible.runbook.run"}:
            # The tool's own tier is a dry-run read; enqueueing the range, or
            # running steps that retain their journals, writes.
            return _GOVERNED_WRITE_RUNG
        if repair.operation == "cruxible.block.sync" and self.surface != "sdk":
            # The tool's own tier is a pure check. The CLI's rendering of this
            # repair (and MCP's CLI fallback) runs `block sync --all` with no
            # `--check`, which converges stale rendered blocks and records their
            # pages' observations (a GOVERNED_WRITE write) by default; the SDK
            # facade never converges or records on its own, so it stays at the
            # tool's own read tier.
            return _GOVERNED_WRITE_RUNG
        if repair.operation != "cruxible.line.dispatch":
            return static
        # A Line dispatch's tier is the Line's own: an observe-only Line
        # dispatches at read, one whose runs propose or settle at governed write.
        line = repair.arguments.get("line") if isinstance(repair.arguments, Mapping) else None
        if not isinstance(line, str):
            return _GOVERNED_WRITE_RUNG
        if line not in self._line_rungs:
            from cruxible_core.service.procedures.procedure_runs import (
                line_run_target_rung,
                run_permission_rung,
            )

            try:
                self._line_rungs[line] = run_permission_rung(
                    line_run_target_rung(self.instance, line)
                )
            except CruxibleError:
                self._line_rungs[line] = _GOVERNED_WRITE_RUNG
        return max(static, self._line_rungs[line])

    def requirement(self, repair: PlaybillNextRepairV1) -> PlaybillNextRepairRequirementV1 | None:
        """What this caller lacks to run ``repair``, or ``None`` when it can run it."""

        from cruxible_core.runtime.permissions import TOOL_PERMISSIONS

        tool = _REPAIR_TOOLS[repair.operation]
        if tool is None:
            return None
        # Only operations backed by one of the 16 MCP tools can be excluded by
        # an MCP allowlist (`CRUXIBLE_MCP_TOOLS`). Retired MCP operations and
        # CLI-only operations have no MCP tool to advertise and instead render
        # as CLI fallbacks, while still enforcing tier and authoring gates.
        unadvertised = (
            self.surface == "mcp"
            and self.tools is not None
            and tool in TOOL_PERMISSIONS
            and tool not in self.tools
            and repair.operation not in _CLI_ONLY_REPAIRS
        )
        unauthored = (
            self.authoring_refusal is not None and repair.operation not in _AUTHORING_FREE_REPAIRS
        )
        if self.caller_rung is None and not unadvertised and not unauthored:
            return None
        rung = self._required_rung(repair, tool)
        because: list[NextRepairGate] = []
        if self.caller_rung is not None and self.caller_rung < rung:
            because.append("tier")
        if unadvertised:
            because.append("allowlist")
        if unauthored:
            because.append("authoring")
        if not because:
            return None
        return PlaybillNextRepairRequirementV1(
            operation=repair.operation,
            tool=tool,
            tier=_TIER_BY_RUNG[min(rung, len(_TIER_BY_RUNG) - 1)],
            profile=None,
            because=tuple(because),
            authoring_refusal=self.authoring_refusal if unauthored else None,
        )

    def can_run(self, repair: PlaybillNextRepairV1) -> bool:
        return self.requirement(repair) is None

    def _shown(self, row: PlaybillNextItemV1 | PlaybillNextFindingV1) -> PlaybillNextItemV1:
        """One row or nested finding as a standalone row, as this caller sees its repair.

        A repair the caller cannot run is withheld and named by what it needs;
        one it can run is rendered for its surface.
        """

        requires = row.repair_requires if row.repair is None else self.requirement(row.repair)
        if row.repair is None or requires is not None:
            return _withheld_item(
                severity=row.severity,
                reason=row.reason,
                subject_identity=row.subject_identity,
                related_identities=row.related_identities,
                detail=row.detail,
                repair_requires=requires,
            )
        # An alternative this caller cannot run is left out; the primary's
        # requirement already speaks for the row.
        runnable = tuple(item for item in row.repair.alternatives if self.can_run(item))
        if self.surface in {None, "cli"} and len(runnable) == len(row.repair.alternatives):
            return row if isinstance(row, PlaybillNextItemV1) else _row_of(row)
        return _item(
            severity=row.severity,
            reason=row.reason,
            subject_identity=row.subject_identity,
            related_identities=row.related_identities,
            detail=row.detail,
            repair=row.repair.model_copy(
                update={
                    "command": None if self.surface not in {None, "cli"} else row.repair.command,
                    "alternatives": runnable,
                }
            ),
            surface=self.surface,
        )

    def _changes(self, row: PlaybillNextItemV1 | PlaybillNextFindingV1) -> bool:
        if self.surface not in {None, "cli"}:
            return True
        return row.repair is not None and any(
            self.requirement(item) is not None for item in (row.repair, *row.repair.alternatives)
        )

    def render(self, items: Iterable[PlaybillNextItemV1]) -> tuple[PlaybillNextItemV1, ...]:
        """Render each row's repair, and each nested finding's, for this caller.

        The one render point: it runs after holds and grouping, which read and
        rebuild rows from their findings with every repair in its default (CLI)
        rendering. No row is left out here. A repair this caller's surface, tool
        profile or tier cannot run is withheld, and the row says what running it
        requires (``repair_requires``); a CLI row whose repairs all run keeps
        its bytes.
        """

        rendered: list[PlaybillNextItemV1] = []
        for item in items:
            if not self._changes(item) and not any(map(self._changes, item.findings)):
                rendered.append(item)
                continue
            head = self._shown(item.model_copy(update={"findings": ()}))
            rendered.append(
                _with_findings(head, map(self._shown, item.findings)) if item.findings else head
            )
        return tuple(rendered)

    def health(self, health: PlaybillNextHealthV1) -> PlaybillNextHealthV1:
        repair = health.repair
        if repair is None or repair.operation == "hand_edit":
            return health
        requires = self.requirement(repair)
        if requires is not None:
            return health.model_copy(
                update={"repair": None, "repair_hidden": True, "repair_requires": requires}
            )
        if self.surface in {None, "cli"}:
            return health
        command = _repair_command(
            repair.operation,
            arguments=repair.arguments,
            surface=self.surface,
            operands=repair.operands_to_add,
        )
        return health.model_copy(update={"repair": repair.model_copy(update={"command": command})})


def _caller_queue(
    found: Iterable[PlaybillNextItemV1], caller: _CallerView, holds: _Holds | None
) -> tuple[tuple[PlaybillNextItemV1, ...], int]:
    """The caller's queue from every row found: held, grouped and rendered.

    Returns the sorted rows with the held count. Nothing is left out for the
    caller: a repair it cannot run is withheld at render, and the row stays.
    """

    kept = tuple(found)
    held = 0
    if holds is not None:
        kept, held = _apply_holds(kept, holds)
    return tuple(sorted(caller.render(_group_items(kept)), key=_item_sort_key)), held


def _scoped_evidence_unavailable_items(
    instance: PlaybillInstance,
    *,
    coordinate: AcceptedProjectionCoordinate,
    access_profile: CoverageAccessProfile,
    claim_identities: tuple[str, ...],
) -> tuple[PlaybillNextItemV1, ...]:
    """Unavailable-evidence rows for ``claim_identities`` only: O(target citations)."""

    if not access_profile.permits("instance") or not claim_identities:
        return ()
    from cruxible_core.consumers.next.evidence import evidence_findings_for

    cited_captures: set[str] = set()
    with instance.bind_accepted_projection(coordinate) as projection:
        conn = projection.typed.connection
        for start in range(0, len(claim_identities), 500):
            chunk = claim_identities[start : start + 500]
            for (digest,) in conn.execute(
                "SELECT DISTINCT capture_digest FROM citation_uses "
                f"WHERE owner_kind='Claim' AND owner_key IN ({','.join('?' for _ in chunk)})",
                chunk,
            ).fetchall():
                cited_captures.add(str(digest))
        if not cited_captures:
            return ()
        findings = evidence_findings_for(instance, cited_captures)
        if not findings:
            return ()
        items: list[PlaybillNextItemV1] = []
        for finding in findings:
            claims = tuple(
                row[0]
                for row in conn.execute(
                    "SELECT DISTINCT u.owner_key FROM citation_uses u "
                    "JOIN claims c ON c.identity=u.owner_key "
                    "WHERE u.owner_kind='Claim' AND c.lifecycle='live' AND u.capture_digest=? "
                    "ORDER BY u.owner_key",
                    (finding.capture_digest,),
                ).fetchall()
            )
            if not claims:
                continue
            subject = f"Capture:{finding.capture_digest}"
            items.append(
                _item(
                    severity="repair",
                    reason="evidence_unavailable",
                    subject_identity=subject,
                    related_identities=claims,
                    detail={
                        "capture_digest": finding.capture_digest,
                        "part": finding.part,
                        "object_digest": finding.object_digest,
                        "state": finding.state,
                        "checked_at": format_datetime(finding.checked_at),
                    },
                    repair=PlaybillNextRepairV1(
                        operation="hand_edit",
                        target=subject,
                        required_change=(
                            "restore_the_capture_from_backup_or_recapture_and_recite_its_claims"
                        ),
                    ),
                )
            )
    return tuple(items)


def _scoped_evidence_erased_items(
    instance: PlaybillInstance,
    *,
    coordinate: AcceptedProjectionCoordinate,
    access_profile: CoverageAccessProfile,
    claim_identities: tuple[str, ...],
) -> tuple[PlaybillNextItemV1, ...]:
    """Erased-evidence rows for ``claim_identities`` only: O(target Claims)."""

    if not access_profile.permits("instance") or not claim_identities:
        return ()
    from cruxible_core.consumers.next.evidence import erased_claims_for
    from cruxible_core.evidence.capture_erasures import capture_erased

    found = erased_claims_for(instance, claim_identities)
    if not found:
        return ()
    items: list[PlaybillNextItemV1] = []
    with instance.bind_accepted_projection(coordinate) as projection:
        connection = projection.typed.connection
        for row in found:
            cited_rows = [
                (str(item[0]), str(item[1]))
                for item in connection.execute(
                    "SELECT u.use_key, u.capture_digest FROM citation_uses u "
                    "JOIN claims c ON c.identity=u.owner_key "
                    "WHERE u.owner_kind='Claim' AND u.owner_key=? AND c.lifecycle='live' "
                    "ORDER BY u.use_key",
                    (row.claim_identity,),
                )
            ]
            cited = {cap for _use_key, cap in cited_rows}
            captures = tuple(digest for digest in row.capture_digests if digest in cited)
            if not captures or not all(capture_erased(instance, digest) for digest in captures):
                continue
            claim_id = row.claim_identity.removeprefix("Claim:")
            content = instance.blob_at(coordinate.git_oid, claim_path(claim_id))
            if content is None:
                continue
            claim = parse_claim(content, path=claim_path(claim_id))
            citation = next(
                (use_key for use_key, cap in cited_rows if cap in captures),
                None,
            )
            items.append(
                _item(
                    severity="warning",
                    reason="claim_evidence_erased",
                    subject_identity=row.claim_identity,
                    related_identities=tuple(sorted(f"Capture:{digest}" for digest in captures)),
                    detail={
                        "erased_capture_digests": list(captures),
                        "predicate": claim.statement.predicate,
                        "checked_at": format_datetime(row.checked_at),
                    },
                    repair=PlaybillNextRepairV1(
                        operation="cruxible.rebind",
                        target=row.claim_identity,
                        required_change="rebind_onto_a_fresh_capture_under_the_same_contract",
                        operands_to_add=("capture", "because"),
                        arguments={
                            "claim_id": claim_id,
                            **(
                                {}
                                if citation is None
                                else {"citation": citation.partition(":")[2][:12]}
                            ),
                        },
                    ),
                )
            )
    return tuple(items)


def _scoped_prediction_items(
    instance: PlaybillInstance,
    *,
    coordinate: AcceptedProjectionCoordinate,
    evaluation_time: datetime,
    access_profile: CoverageAccessProfile,
    claim_identities: tuple[str, ...],
) -> tuple[PlaybillNextItemV1, ...]:
    """Prediction rows whose hypothesis is in ``claim_identities``: O(target Claims)."""

    if not access_profile.permits("instance") or not claim_identities:
        return ()
    from cruxible_core.consumers.next.predictions import (
        settleable_windows_for_contracts,
        unbindable_anchors_for_contracts,
    )

    contracts: list[str] = []
    with instance.bind_accepted_projection(coordinate) as projection:
        conn = projection.typed.connection
        for start in range(0, len(claim_identities), 500):
            chunk = claim_identities[start : start + 500]
            for (ident,) in conn.execute(
                "SELECT identity FROM resolution_contracts "
                f"WHERE hypothesis_identity IN ({','.join('?' for _ in chunk)})",
                chunk,
            ).fetchall():
                contracts.append(str(ident))
    if not contracts:
        return ()
    items: list[PlaybillNextItemV1] = []
    for owed in settleable_windows_for_contracts(
        instance, contracts, evaluation_time=evaluation_time
    ):
        subject = owed.contract.identity.qualified
        event = None if owed.window.event is None else owed.window.event.model_dump(mode="json")
        items.append(
            _item(
                severity="repair",
                reason="prediction_settleable",
                subject_identity=subject,
                related_identities=(owed.hypothesis,),
                detail={
                    "bound_contract_id": owed.bound_contract_id,
                    "window": {
                        "starts_at": format_datetime(owed.window.starts_at),
                        "ends_at": format_datetime(owed.window.ends_at),
                    },
                    "anchor_event": event,
                },
                repair=PlaybillNextRepairV1(
                    operation="cruxible.prediction.settle",
                    target=subject,
                    required_change=(
                        "settle_with_the_claim_id_of_an_accepted_observation_in_its_window"
                    ),
                    arguments={"prediction_id": owed.bound_contract_id},
                ),
            )
        )
    for anchor in unbindable_anchors_for_contracts(instance, contracts):
        subject = anchor.contract.identity.qualified
        items.append(
            _item(
                severity="repair",
                reason="prediction_window_unbindable",
                subject_identity=subject,
                related_identities=(anchor.hypothesis,),
                detail={
                    "anchor_event": anchor.event.model_dump(mode="json"),
                    "code": anchor.code,
                },
                repair=PlaybillNextRepairV1(
                    operation="hand_edit",
                    target=subject,
                    required_change="restore_the_anchor_capture_material_or_retire_the_contract",
                ),
            )
        )
    return tuple(items)


def _scoped_undeclared_kind_items(
    instance: PlaybillInstance,
    *,
    coordinate: AcceptedProjectionCoordinate,
    access_profile: CoverageAccessProfile,
    target: ResolvedNextTarget,
) -> tuple[PlaybillNextItemV1, ...]:
    """Undeclared-kind row when ``target`` is that kind's first live Subject: O(1)."""

    if not access_profile.permits("instance") or target.kind != "subject":
        return ()
    raw_name = target.identity.removeprefix("Subject:")
    subject_kind = raw_name.partition("/")[0]
    if not subject_kind:
        return ()
    with instance.bind_accepted_projection(coordinate) as projection:
        conn = projection.typed.connection
        declared = conn.execute(
            "SELECT 1 FROM subject_kinds WHERE identity=? LIMIT 1",
            (f"SubjectKind:{subject_kind}",),
        ).fetchone()
        if declared is not None:
            return ()
        row = conn.execute(
            "SELECT count(*), min(path) FROM subjects WHERE lifecycle='live' AND subject_kind=?",
            (subject_kind,),
        ).fetchone()
    if row is None or int(row[0]) <= 0 or str(row[1]) != target.path:
        return ()
    count = int(row[0])
    return (
        _item(
            severity="warning",
            reason="subject_kind_undeclared",
            subject_identity=target.identity,
            detail={
                "kind": subject_kind,
                "live_subjects": count,
                "author": {
                    "kind": "subject_kind",
                    "name": subject_kind,
                    "keys": [f"{subject_kind}.slug"],
                    "uniqueness": "unique",
                },
            },
            repair=PlaybillNextRepairV1(
                operation="cruxible.write",
                target=f"SubjectKind:{subject_kind}",
                required_change="author_a_subject_kind_declaring_how_new_subjects_are_named",
                arguments={"example": "subject-kind"},
            ),
        ),
    )


def _load_target_claims(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    claim_identities: tuple[str, ...],
) -> tuple[ClaimArtifact, ...]:
    """Load exact ``ClaimArtifact`` objects for ``claim_identities``: O(target Claims)."""

    loaded: list[ClaimArtifact] = []
    for identity in claim_identities:
        claim_id = identity.removeprefix("Claim:")
        path = claim_path(claim_id)
        raw = instance.blob_at(coordinate.git_oid, path)
        if raw is not None:
            loaded.append(parse_claim(raw, path=path))
    return tuple(loaded)


@dataclass(frozen=True)
class _NextQueue:
    coordinate: AcceptedProjectionCoordinate
    attestation_head: str
    observed: tuple[NextDomain, ...]
    unobserved: tuple[NextDomain, ...]
    consumer_healths: tuple[ConsumerHealth, ...]
    caller: _CallerView
    items: tuple[PlaybillNextItemV1, ...]
    held: int
    unobserved_roots: tuple[str, ...] = ()
    observed_source_ids: tuple[str, ...] | None = None
    unobserved_sources_omitted: bool = False
    target_identity: str | None = None


def _next_queue(
    instance: PlaybillInstance,
    *,
    request: NextRequest,
    caller_principal_id: str | None,
    caller_rung: int | None,
    read_context: ClaimVerdictReadContext | None = None,
    caller_authoring_refusal: AuthoringRefusal | None = None,
    heads: ReadHeads | None = None,
    workspace_file_reader: WorkspaceFileReader | None = None,
    body_access: BodyAccessContext | None = None,
    resolved_target: ResolvedNextTarget | None = None,
) -> _NextQueue:
    """The single fold for full next and its bounded attention summary: a point-in-time read.

    The read records once where every log stands -- at the coordinate and door
    head the request names (its pins, R8), else where they stand now -- and
    answers as of exactly those heads: the stored rows served at them, or the
    fold at them when the worker cannot serve (cold, disabled, already past a
    pin). Every family read after the Claim rows (workspace, projection, holds)
    reads at the same heads; body presence and re-observations count through
    the recorded positions. Writes that land meanwhile are not in this answer.
    ``heads`` an encompassing read (orient) already recorded are read at instead
    of recording them here.
    """

    from cruxible_core.consumers.next.facts import read_heads, served_claim_rows
    from cruxible_core.storage.read_positions import reading_at

    named = None if request.at is None else _resolve_coordinate(instance, request.at)
    target = resolved_target
    scoped_claims: tuple[str, ...] | None = None
    if request.ref is not None:
        if heads is None:
            heads = read_heads(
                instance, coordinate=named, door_head=request.at_attestation_head_digest
            )
        if target is None:
            target = resolve_next_ref(
                instance, heads.coordinate, request.ref, surface=request.caller_surface
            )
        scoped_claims = target_live_claim_identities(instance, heads.coordinate, target)
    # The stored rows serve the read; the fold serves the rest at the same heads.
    stored = (
        served_claim_rows(
            instance,
            coordinate=heads.coordinate if heads is not None else named,
            door_head=request.at_attestation_head_digest,
            evaluation_time=request.evaluation_time,
            expiring_within=request.expiring_within,
            claims=scoped_claims,
            holds_only=False,
            citations=_citation_request(
                request.workspace_observation,
                scoped_claims=scoped_claims,
            ),
            backed=() if target is not None else _backed_claims(request.workspace_observation),
            heads=heads,
        )
        if request.access_profile.permits("instance")
        else None
    )
    if stored is not None and stored.heads is not None:
        heads = stored.heads
    elif heads is None:
        heads = read_heads(instance, coordinate=named, door_head=request.at_attestation_head_digest)
    with reading_at(heads.positions):
        return _queue_at(
            instance,
            request=request,
            stored=stored,
            coordinate=heads.coordinate,
            attestation_head=heads.door_root,
            caller_principal_id=caller_principal_id,
            caller_rung=caller_rung,
            read_context=read_context,
            caller_authoring_refusal=caller_authoring_refusal,
            workspace_file_reader=workspace_file_reader,
            body_access=body_access,
            scoped_target=target,
            scoped_claims=scoped_claims,
        )


def _queue_at(
    instance: PlaybillInstance,
    *,
    request: NextRequest,
    stored: ServedRows | None,
    coordinate: AcceptedProjectionCoordinate,
    attestation_head: str,
    caller_principal_id: str | None,
    caller_rung: int | None,
    read_context: ClaimVerdictReadContext | None,
    caller_authoring_refusal: AuthoringRefusal | None,
    workspace_file_reader: WorkspaceFileReader | None = None,
    body_access: BodyAccessContext | None = None,
    scoped_target: ResolvedNextTarget | None = None,
    scoped_claims: tuple[str, ...] | None = None,
) -> _NextQueue:
    """The queue at one read's recorded heads (``_next_queue``)."""

    store = instance.claim_attestation_evidence_store()
    public_coordinate = AcceptedCoordinate.from_internal(coordinate)
    if scoped_target is not None:
        target_claims = (
            scoped_claims
            if scoped_claims is not None
            else target_live_claim_identities(instance, coordinate, scoped_target)
        )
        target_claim_set = frozenset(target_claims)
        scoped_verdicts: dict[str, ClaimVerdictResult] = {}
        scoped_facts_reader = _AcceptedQueryFactsRead(instance, coordinate=coordinate)
        target_artifacts: tuple[ClaimArtifact, ...] | None = None
        population: tuple[ClaimArtifact, ...] | None = None
        scoped_statuses: Mapping[str, str] | None = None
        door_events: tuple[tuple[ClaimAttestationEvent, ClaimAttestationEventPayload], ...] = ()
        if stored is None:
            target_artifacts = _load_target_claims(instance, coordinate, target_claims)
            population = _with_slot_contenders(instance, coordinate, target_artifacts)
            population_ids = {claim.identity.qualified for claim in population}
            door_events = tuple(
                pair
                for pair in store.fold_events(at_head=attestation_head)
                if pair[1].attestation.statement.claim_identity.qualified in population_ids
            )
            try:
                scoped_statuses = claim_resolution_statuses(
                    instance,
                    claims=population,
                    at=public_coordinate,
                    evaluation_time=request.evaluation_time,
                    verdicts_by_identity=scoped_verdicts,
                    read_context=read_context,
                )
            except CruxibleError:
                scoped_verdicts.clear()
        (
            workspace_domains,
            workspace_items,
            unobserved_roots,
            observed_source_ids,
            unobserved_sources_omitted,
        ) = _workspace_items(
            instance,
            coordinate=public_coordinate,
            internal_coordinate=coordinate,
            evaluation_time=request.evaluation_time,
            access_profile=request.access_profile,
            observation=request.workspace_observation,
            claims=target_artifacts,
            facts_reader=scoped_facts_reader,
            served=stored,
            scoped_target=scoped_target,
        )
        observed = tuple(
            domain
            for domain in _ALL_DOMAINS
            if domain == "accepted_state" or domain in workspace_domains
        )
        unobserved = tuple(domain for domain in _ALL_DOMAINS if domain not in observed)
        consumer_healths = _consumer_healths(
            instance, evaluation_time=request.evaluation_time, access_profile=request.access_profile
        )
        if stored is not None:
            claim_rows = stored.rows
        else:
            raw_claim_rows = (
                _oracle_claim_rows(
                    instance,
                    coordinate=coordinate,
                    evaluation_time=request.evaluation_time,
                    expiring_within=request.expiring_within,
                    door_events=door_events,
                    verdicts_by_identity=scoped_verdicts,
                    claims=population,
                    resolution_statuses=scoped_statuses,
                    access_profile=request.access_profile,
                    facts_reader=scoped_facts_reader,
                )
                if population
                else ()
            )
            claim_rows = tuple(
                item
                for item in raw_claim_rows
                if item.subject_identity in target_claim_set
                or (
                    item.reason == "claim_conflicted"
                    and any(rel in target_claim_set for rel in item.related_identities)
                )
            )
        found = (
            *claim_rows,
            *workspace_items,
            *_scoped_evidence_unavailable_items(
                instance,
                coordinate=coordinate,
                access_profile=request.access_profile,
                claim_identities=target_claims,
            ),
            *_scoped_evidence_erased_items(
                instance,
                coordinate=coordinate,
                access_profile=request.access_profile,
                claim_identities=target_claims,
            ),
            *_scoped_undeclared_kind_items(
                instance,
                coordinate=coordinate,
                access_profile=request.access_profile,
                target=scoped_target,
            ),
            *_scoped_prediction_items(
                instance,
                coordinate=coordinate,
                evaluation_time=request.evaluation_time,
                access_profile=request.access_profile,
                claim_identities=target_claims,
            ),
        )
        caller = _CallerView(
            instance,
            surface=request.caller_surface,
            tools=request.caller_tools,
            caller_rung=caller_rung,
            authoring_refusal=caller_authoring_refusal,
        )
        holds = (
            stored.holds
            if stored is not None
            else _Holds(
                instance,
                coordinate=coordinate,
                claims=population or (),
                door_events=door_events,
                door_history=lambda: store.events(at_head=attestation_head),
                evaluation_time=request.evaluation_time,
            )
            if population is not None and request.access_profile.permits("instance")
            else None
        )
        items, held = _caller_queue(found, caller, holds)
        return _NextQueue(
            coordinate,
            attestation_head,
            observed,
            unobserved,
            consumer_healths,
            caller,
            items,
            held,
            unobserved_roots,
            observed_source_ids,
            unobserved_sources_omitted,
            target_identity=scoped_target.identity,
        )

    door_events = () if stored is not None else store.fold_events(at_head=attestation_head)
    # One request evaluates a Claim's verdict at exactly one coordinate and one
    # evaluation time, so the folds that need it share the result instead of
    # each walking all 740 Claims. The map dies with the request.
    verdicts_by_identity: dict[str, ClaimVerdictResult] = {}
    # Derive the whole population ONCE, here, through the same fold `orient`
    # uses. `_claim_items` used to walk every live Claim itself and evaluate
    # whatever the map did not already hold, so a `next` paid for the entire
    # derivation even when an `orient` at the same state had just done it: the
    # memo could not serve a fold that never asked it. Asking it first shares
    # one answer with every fold in this request and with every later read of
    # the same state.
    # These inputs belong to this evaluation only. A later request constructs a
    # fresh reader so body availability and other mutable evidence are observed.
    facts_reader = _AcceptedQueryFactsRead(instance, coordinate=coordinate)
    parsed_claims: tuple[ClaimArtifact, ...] | None = None
    resolution_statuses: Mapping[str, str] | None = None
    if stored is None:
        try:
            parsed_claims = (
                read_context.claims()
                if read_context is not None
                else tuple(
                    _claim_from_view(view)
                    for view in service_list_playbill_claims(
                        instance, at=public_coordinate, include_retired=True
                    ).claims
                )
            )
            resolution_statuses = claim_resolution_statuses(
                instance,
                claims=parsed_claims,
                at=public_coordinate,
                evaluation_time=request.evaluation_time,
                verdicts_by_identity=verdicts_by_identity,
                read_context=read_context,
            )
        except CruxibleError:
            # A queue is a read of whatever resolves. If the population cannot be
            # resolved as a whole -- a missing ClaimType, an unreadable store --
            # each fold falls back to deriving what it needs and reporting on it.
            verdicts_by_identity.clear()
    (
        workspace_domains,
        workspace_items,
        unobserved_roots,
        observed_source_ids,
        unobserved_sources_omitted,
    ) = _workspace_items(
        instance,
        coordinate=public_coordinate,
        internal_coordinate=coordinate,
        evaluation_time=request.evaluation_time,
        access_profile=request.access_profile,
        observation=request.workspace_observation,
        claims=parsed_claims,
        facts_reader=facts_reader,
        served=stored,
    )
    observed = tuple(
        domain
        for domain in _ALL_DOMAINS
        if domain == "accepted_state" or domain in workspace_domains
    )
    unobserved = tuple(domain for domain in _ALL_DOMAINS if domain not in observed)
    # Upgrade findings catch up their projection on a read. Capture health
    # afterward so the first response and its continuation see the same cursor.
    line_upgrade_items = _line_upgrade_items(instance, access_profile=request.access_profile)
    consumer_healths = _consumer_healths(
        instance, evaluation_time=request.evaluation_time, access_profile=request.access_profile
    )
    ordinary_principals: frozenset[str] | None = None
    proposal_work = None
    if caller_principal_id is not None and request.access_profile.permits("instance"):
        ordinary_principals = _ordinary_principal_ids(instance, coordinate)
        proposal_work = caller_proposal_work(
            instance,
            public_coordinate,
            principal_id=caller_principal_id,
            ordinary_principal_ids=ordinary_principals,
        )
    found = (
        *(
            stored.rows
            if stored is not None
            else _oracle_claim_rows(
                instance,
                coordinate=coordinate,
                evaluation_time=request.evaluation_time,
                expiring_within=request.expiring_within,
                door_events=door_events,
                verdicts_by_identity=verdicts_by_identity,
                claims=parsed_claims,
                resolution_statuses=resolution_statuses,
                access_profile=request.access_profile,
                facts_reader=facts_reader,
            )
        ),
        *workspace_items,
        *_projection_items(
            instance,
            coordinate=coordinate,
            evaluation_time=request.evaluation_time,
            access_profile=request.access_profile,
            observation=request.workspace_observation,
            verdicts_by_identity=verdicts_by_identity,
            facts_reader=facts_reader,
            resolution_statuses=resolution_statuses,
            served=stored,
        ),
        *_document_items(
            instance,
            coordinate=coordinate,
            access_profile=request.access_profile,
            observation=request.workspace_observation,
        ),
        *_proposal_items(
            instance,
            coordinate=public_coordinate,
            caller_principal_id=caller_principal_id,
            access_profile=request.access_profile,
            stale=None if proposal_work is None else proposal_work.stale_authored,
        ),
        *_approval_items(
            instance,
            coordinate=coordinate,
            caller_principal_id=caller_principal_id,
            access_profile=request.access_profile,
            ordinary=ordinary_principals,
            awaiting=None if proposal_work is None else proposal_work.awaiting_approval,
            stale_awaiting=None if proposal_work is None else proposal_work.stale_awaiting_approval,
        ),
        *_activation_items(
            instance,
            coordinate=coordinate,
            caller_principal_id=caller_principal_id,
            access_profile=request.access_profile,
            ordinary=ordinary_principals,
            ready=None if proposal_work is None else proposal_work.awaiting_activation,
        ),
        *_mandate_items(
            instance,
            coordinate=coordinate,
            evaluation_time=request.evaluation_time,
            expiring_within=request.expiring_within,
            access_profile=request.access_profile,
            expiring=None if stored is None else stored.expiring_mandates,
        ),
        *_evidence_unavailable_items(
            instance,
            coordinate=coordinate,
            access_profile=request.access_profile,
        ),
        *_evidence_erased_items(
            instance,
            coordinate=coordinate,
            access_profile=request.access_profile,
        ),
        *_undeclared_kind_items(
            instance,
            coordinate=coordinate,
            access_profile=request.access_profile,
            live_kinds=None if stored is None else stored.subject_kinds,
        ),
        *_prediction_items(
            instance, evaluation_time=request.evaluation_time, access_profile=request.access_profile
        ),
        *_consumer_stalled_items(
            consumer_healths,
            exclude_stopped_lines=frozenset(
                item.subject_identity
                for item in line_upgrade_items
                if item.reason == "line_disabled_by_upgrade"
            ),
        ),
        *_line_attention_items(
            instance,
            evaluation_time=request.evaluation_time,
            access_profile=request.access_profile,
            body_access=body_access,
        ),
        *_trigger_missed_items(instance, access_profile=request.access_profile),
        *_line_settled_refusal_items(
            instance, coordinate=coordinate, access_profile=request.access_profile
        ),
        *line_upgrade_items,
        *_line_run_failure_items(instance, access_profile=request.access_profile),
        *_line_input_items(
            instance,
            workspace_file_reader=workspace_file_reader,
            access_profile=request.access_profile,
        ),
        *_line_inbox_items(instance, access_profile=request.access_profile),
        *_kit_resume_items(instance, access_profile=request.access_profile),
    )
    caller = _CallerView(
        instance,
        surface=request.caller_surface,
        tools=request.caller_tools,
        caller_rung=caller_rung,
        authoring_refusal=caller_authoring_refusal,
    )
    holds = (
        stored.holds
        if stored is not None
        else _Holds(
            instance,
            coordinate=coordinate,
            claims=parsed_claims or (),
            door_events=door_events,
            door_history=lambda: store.events(at_head=attestation_head),
            evaluation_time=request.evaluation_time,
        )
        if (stored is not None or parsed_claims is not None)
        and request.access_profile.permits("instance")
        else None
    )
    items, held = _caller_queue(found, caller, holds)
    return _NextQueue(
        coordinate,
        attestation_head,
        observed,
        unobserved,
        consumer_healths,
        caller,
        items,
        held,
        unobserved_roots,
        observed_source_ids,
        unobserved_sources_omitted,
    )


#: Reasons whose row's own detail records when its condition began, by key path:
#: an uncovered range's start, the oldest pending match, the failed run's
#: finalization, the attestation's instant, the proposal's admission (from
#: which it awaits approval), and the prediction window's close.
_SINCE_FROM_DETAIL: Mapping[str, tuple[str, ...]] = {
    "line_coverage_gap": ("since",),
    "trigger_instants_missed": ("since",),
    "line_work_pending": ("oldest_eligible_at",),
    "line_run_failed": ("finalized_at",),
    "claim_contradicting_evidence_available": ("attested_at",),
    "claim_new_evidence_supporting": ("attested_at",),
    "claim_new_evidence_unreviewed": ("attested_at",),
    "proposal_awaiting_approval": ("admitted_at",),
    "prediction_settleable": ("window", "ends_at"),
}
#: Line findings whose opening instant the line-upgrades fold keeps, by its table.
_SINCE_FROM_LINE_FOLD: Mapping[str, str] = {
    "line_not_enabled": "unenabled",
    "line_disabled_by_upgrade": "disabled",
}


def _detail_instant(detail: object, keys: tuple[str, ...]) -> str | None:
    value = detail
    for key in keys:
        if not isinstance(value, Mapping):
            return None
        value = value.get(key)
    if not isinstance(value, str):
        return None
    try:
        return format_datetime(parse_datetime(value))
    except ValueError:
        return None


def _conflict_paths(item: PlaybillNextItemV1) -> tuple[str, ...] | None:
    """What a conflict is judged from: its contenders and their ClaimType, as paths."""

    predicate = _detail_value(item, "predicate")
    claims = tuple(
        identity.removeprefix("Claim:")
        for identity in item.related_identities
        if identity.startswith("Claim:")
    )
    if predicate is None or not claims:
        return None
    try:
        return (claim_type_path(predicate), *(claim_path(claim_id) for claim_id in claims))
    except CruxibleError:
        return None


def _stamp_since(
    instance: PlaybillInstance,
    items: tuple[PlaybillNextItemV1, ...],
    *,
    coordinate: AcceptedCoordinate,
) -> tuple[PlaybillNextItemV1, ...]:
    """Each final row with ``since``: when the condition its reason reports began.

    Read only from state that already records it, at a cost per row and never
    per history: a field of the row's own detail, the instant the line-upgrades
    fold kept when it opened the finding (one keyed lookup per Line), or, for a
    conflict, the acceptance of the newest of its inputs -- its contenders and
    their ClaimType as they stand -- one index seek per input (the contest, as
    judged now, has held since then). Every other reason stays absent.
    """

    line_rows: dict[str, list[str]] = defaultdict(list)
    conflicts: dict[int, tuple[str, ...]] = {}
    for position, item in enumerate(items):
        table = _SINCE_FROM_LINE_FOLD.get(item.reason)
        if table is not None:
            line_rows[table].append(item.subject_identity)
        elif item.reason == "claim_conflicted":
            paths = _conflict_paths(item)
            if paths is not None:
                conflicts[position] = paths
    from cruxible_core.consumers.next.line_upgrades import finding_since

    folded = finding_since(
        instance,
        unenabled=line_rows.get("unenabled", ()),
        disabled=line_rows.get("disabled", ()),
    )
    conflict_since: dict[int, str] = {}
    if conflicts:
        from cruxible_core.service.discovery.generation_rows import generation_accepted_at

        records = instance.retained_record_reader()
        with instance.accepted_history_reader(at=coordinate) as history:
            changed = history.last_changed(
                tuple(path for paths in conflicts.values() for path in paths)
            )
            # Each generation's instant from its record's small facts, memoized
            # per generation: never the whole change-set record a recovered
            # generation's own instant would load, so the cost does not grow
            # with how many members the accepting change set carried.
            accepted = {
                sequence: generation_accepted_at(
                    instance, history, records, history.generation(sequence)
                )
                for sequence in set(changed.values())
            }
        for position, paths in conflicts.items():
            sequences = [changed[path] for path in paths if path in changed]
            if sequences:
                conflict_since[position] = str(format_datetime(accepted[max(sequences)]))
    stamped: list[PlaybillNextItemV1] = []
    for position, item in enumerate(items):
        keys = _SINCE_FROM_DETAIL.get(item.reason)
        table = _SINCE_FROM_LINE_FOLD.get(item.reason)
        since = (
            _detail_instant(item.detail, keys)
            if keys is not None
            else folded.get((table, item.subject_identity))
            if table is not None
            else conflict_since.get(position)
        )
        stamped.append(item if since is None else item.model_copy(update={"since": since}))
    return tuple(stamped)


def _collect_claim_ids_from_value(value: Any, out: set[str]) -> None:
    from cruxible_client.contracts.claim_handles import CLAIM_FULL_RE

    if isinstance(value, str):
        bare = value.removeprefix("Claim:")
        if CLAIM_FULL_RE.fullmatch(bare):
            out.add(bare)
        return
    if isinstance(value, Mapping):
        for item in value.values():
            _collect_claim_ids_from_value(item, out)
    elif isinstance(value, list | tuple):
        for item in value:
            _collect_claim_ids_from_value(item, out)


def _collect_next_claim_ids(items: Sequence[PlaybillNextItemV1]) -> set[str]:
    found: set[str] = set()

    def scan_repair(repair: PlaybillNextRepairV1 | None) -> None:
        if repair is None:
            return
        _collect_claim_ids_from_value(repair.target, found)
        _collect_claim_ids_from_value(repair.arguments, found)
        for alt in repair.alternatives:
            scan_repair(alt)

    def scan_row(row: PlaybillNextItemV1 | PlaybillNextFindingV1) -> None:
        _collect_claim_ids_from_value(row.subject_identity, found)
        _collect_claim_ids_from_value(row.related_identities, found)
        _collect_claim_ids_from_value(row.detail, found)
        scan_repair(row.repair)

    for item in items:
        scan_row(item)
        for finding in item.findings:
            scan_row(finding)
    return found


def _humanize_next_items(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    items: tuple[PlaybillNextItemV1, ...],
    *,
    surface: Literal["cli", "mcp", "sdk"] | None,
) -> tuple[PlaybillNextItemV1, ...]:
    """Replace 32-hex Claim IDs in ``next`` items with ``kind/id#field`` and 12-hex handles.

    Single-live-Claim slots surface as ``kind/id#field`` for display
    (``subject_identity``, ``related_identities``, ``repair.target``), while
    executable Claim arguments (``claim_id``, ``ref``, ``claim``, ``claim_ids``,
    ``changes[].target``) always resolve to unambiguous 12-hex ``CLM-<12 hex>``
    handles so emitted CLI/MCP/SDK commands never fail with slot ambiguity on
    many-valued or newly contested fields. Cost: O(rows).
    """

    from cruxible_client.contracts.claim_handles import (
        CLAIM_FULL_RE,
        short_claim_handles_in_text,
        short_claim_id,
        shorten_claim_ids_in_data,
    )
    from cruxible_core.service.claims.claim_refs import ClaimDisplayRef, claim_display_refs

    claim_ids = _collect_next_claim_ids(items)
    if not claim_ids:
        return items
    refs: dict[str, ClaimDisplayRef] = claim_display_refs(instance, coordinate, claim_ids)

    def preferred(raw: str) -> str:
        info = refs.get(raw)
        return info.preferred_ref if info is not None else short_claim_id(raw)

    def handle(raw: str) -> str:
        info = refs.get(raw)
        return info.handle if info is not None else short_claim_id(raw).removeprefix("Claim:")

    def claim_arg_handle(raw: str) -> str:
        """Exact 12-hex handle when ``raw`` names a Claim; non-Claim refs stay intact."""

        info = refs.get(raw)
        if info is not None:
            return info.handle
        bare = raw.removeprefix("Claim:")
        if CLAIM_FULL_RE.fullmatch(bare):
            return short_claim_id(bare)
        return raw

    def rewrite_repair(repair: PlaybillNextRepairV1) -> PlaybillNextRepairV1:
        new_target = preferred(repair.target)
        new_args: dict[str, Any] = {}
        raw_args = repair.arguments if isinstance(repair.arguments, Mapping) else {}
        for key, val in raw_args.items():
            if key in {"claim_id", "ref"} and isinstance(val, str):
                new_args[key] = claim_arg_handle(val)
            elif key == "claim_ids" and isinstance(val, list):
                new_args[key] = [
                    claim_arg_handle(item) if isinstance(item, str) else item for item in val
                ]
            elif key == "claim" and isinstance(val, list):
                new_args[key] = [
                    claim_arg_handle(item) if isinstance(item, str) else item for item in val
                ]
            elif key == "changes" and isinstance(val, list):
                rewritten_changes: list[Any] = []
                for change in val:
                    if isinstance(change, Mapping) and isinstance(change.get("target"), str):
                        target_val = change["target"]
                        bare_target = target_val.removeprefix("Claim:")
                        if CLAIM_FULL_RE.fullmatch(bare_target):
                            rewritten_changes.append({**change, "target": handle(target_val)})
                        else:
                            rewritten_changes.append(dict(change))
                    else:
                        rewritten_changes.append(change)
                new_args[key] = rewritten_changes
            else:
                new_args[key] = shorten_claim_ids_in_data(val)
        new_command = (
            None
            if repair.command is None
            else _repair_command(
                repair.operation,
                arguments=new_args,
                surface=surface,
                operands=repair.operands_to_add,
            )
            or short_claim_handles_in_text(repair.command)
        )
        new_alts = tuple(rewrite_repair(alt) for alt in repair.alternatives)
        return repair.model_copy(
            update={
                "target": new_target,
                "arguments": new_args,
                "command": new_command,
                "alternatives": new_alts,
            }
        )

    def rewrite_detail(detail: Any, orig_subject: str, new_subject: str) -> dict[str, Any]:
        out: dict[str, Any] = {}
        items_iter = detail.items() if isinstance(detail, Mapping) else ()
        for key, val in items_iter:
            if key in {"accepted_claim_identity", "claim_identity", "claim_id"} and isinstance(
                val, str
            ):
                out[key] = handle(val)
            elif key == "stale_inputs" and isinstance(val, list):
                new_inputs: list[Any] = []
                for entry in val:
                    if isinstance(entry, Mapping):
                        updated = dict(entry)
                        src = updated.get("source_claim_identity")
                        if isinstance(src, str):
                            updated["source_claim_identity"] = preferred(src)
                        new_inputs.append(shorten_claim_ids_in_data(updated))
                    else:
                        new_inputs.append(entry)
                out[key] = new_inputs
            else:
                out[key] = shorten_claim_ids_in_data(val)
        subject_info = refs.get(orig_subject)
        if subject_info is not None:
            if subject_info.slot_ref is not None and subject_info.slot_ref != new_subject:
                out.setdefault("field_ref", subject_info.slot_ref)
            if subject_info.unambiguous_slot and not any(
                k in out for k in ("claim", "claim_id", "claim_identity", "accepted_claim_identity")
            ):
                out["claim"] = subject_info.handle
        return out

    def rewrite_finding(finding: PlaybillNextFindingV1) -> PlaybillNextFindingV1:
        new_subject = preferred(finding.subject_identity)
        return finding.model_copy(
            update={
                "subject_identity": new_subject,
                "related_identities": tuple(preferred(r) for r in finding.related_identities),
                "detail": rewrite_detail(finding.detail, finding.subject_identity, new_subject),
                "repair": None if finding.repair is None else rewrite_repair(finding.repair),
            }
        )

    humanized: list[PlaybillNextItemV1] = []
    for item in items:
        new_subject = preferred(item.subject_identity)
        new_related = tuple(
            sorted(
                {preferred(r) for r in item.related_identities},
                key=lambda value: value.encode("utf-8"),
            )
        )
        new_detail = rewrite_detail(item.detail, item.subject_identity, new_subject)
        new_repair = None if item.repair is None else rewrite_repair(item.repair)
        new_findings = tuple(rewrite_finding(f) for f in item.findings)
        if (
            new_subject == item.subject_identity
            and new_related == item.related_identities
            and new_detail == item.detail
            and new_repair == item.repair
            and new_findings == item.findings
        ):
            humanized.append(item)
            continue
        updated = item.model_copy(
            update={
                "subject_identity": new_subject,
                "related_identities": new_related,
                "detail": new_detail,
                "repair": new_repair,
                "findings": new_findings,
            }
        )
        # Preserve the canonical pre-humanization item_id so work leases match
        # identically between humanized (default) and full_ids=True reads.
        humanized.append(updated)
    return tuple(sorted(humanized, key=_item_sort_key))


@dataclass(frozen=True)
class PlaybillNextSummary:
    """A bounded view of the same grouped queue, without health, paging or digest work.

    ``items`` and ``total_items`` are the queue's problems; ``setup_items``
    counts its setup rows (choices the operator owns), which sort after them.
    """

    items: tuple[PlaybillNextItemV1, ...]
    total_items: int
    setup_items: int = 0


def summarize_playbill_next(
    instance: PlaybillInstance,
    *,
    request: NextRequest,
    caller_principal_id: str | None = None,
    caller_rung: int | None = None,
    heads: ReadHeads | None = None,
) -> PlaybillNextSummary:
    """Count the queue and return its first three problem rows.

    Setup rows are counted apart (``setup_items``): a choice the operator owns
    is not a problem, and sorts after every one.

    Claim rows at the current heads come from the worker's stored rows, with
    whatever it has not yet followed derived on read; a disabled or cold
    worker falls back to the full fold. Other inputs are observed per request.
    The summary reads at one coordinate, ``request.at`` or the head now, and
    at the door head the request names or the one now: a point-in-time read
    like next's, served from the stored rows while the worker has not passed
    those heads and folded there otherwise. ``heads`` an encompassing read
    already recorded are read at instead (orient's attention and its Claim
    tally answer at one set).
    """

    if request.cursor is not None or request.since_result_digest is not None:
        raise ValueError("a next summary reads the current queue, not a page or delta")
    coordinate = _resolve_coordinate(instance, request.at)
    request = request.model_copy(update={"at": AcceptedCoordinate.from_internal(coordinate)})
    with instance.historical_read(coordinate):
        queue = _next_queue(
            instance,
            request=request,
            caller_principal_id=caller_principal_id,
            caller_rung=caller_rung,
            read_context=ClaimVerdictReadContext(instance, coordinate),
            heads=heads,
        )
        setup = sum(item.severity == "setup" for item in queue.items)
        problems = queue.items[: len(queue.items) - setup]
        top = problems[:3]
        if not request.full_ids:
            top = _humanize_next_items(
                instance, queue.coordinate, top, surface=request.caller_surface
            )
    return PlaybillNextSummary(top, len(problems), setup)


def service_playbill_next(
    instance: PlaybillInstance,
    *,
    request: NextRequest,
    provider_lane: ProviderLaneStatus | None = None,
    consumers_running: bool = False,
    caller_principal_id: str | None = None,
    caller_rung: int | None = None,
    caller_authoring_refusal: AuthoringRefusal | None = None,
    workspace_file_reader: WorkspaceFileReader | None = None,
    body_access: BodyAccessContext | None = None,
) -> PlaybillNextResultV2:
    """Fold accepted state and explicit client observations into one repair queue.

    `caller_principal_id` is the daemon's authenticated caller, passed beside
    the request rather than inside it so no request can name someone else.
    `caller_rung` is that caller's permission tier (``PermissionMode.value -
    1``): a row whose repair the tier cannot perform, or whose MCP tool the
    request's ``caller_tools`` does not list, stays in the queue with its repair
    withheld and ``repair_requires`` naming the tool and the tier or profile it
    needs. ``None`` is an in-process caller that holds every tier.
    `caller_authoring_refusal` is why that caller cannot author here (whoami's
    refusal, less the tier, which `caller_rung` already gates): every repair
    that writes is then withheld with it, since running it would be refused.
    `workspace_file_reader` is the daemon's own reader: with it, each workspace
    file an enabled or Runbook-named Line reads is stat'ed once, and an absent
    one is a ``line_input_missing`` row.
    """

    continuation = None if request.cursor is None else _continuation_of(request.cursor)
    if continuation is not None:
        if continuation.at_head and _heads_moved(instance, continuation):
            # A queue read at the head is gone once the head moves: refuse
            # rather than fold the whole past queue only to find it moved (R8).
            raise _cursor_mismatch("the queue moved since the cursor's first page")
        if (request.ref is None) != (continuation.target is None):
            raise _cursor_mismatch("the cursor belongs to a different ref scope")
        request = _continued(request, continuation)
    resolved_coord = _resolve_coordinate(instance, request.at)
    with instance.historical_read(resolved_coord):
        resolved_target: ResolvedNextTarget | None = None
        if request.ref is not None:
            resolved_target = resolve_next_ref(
                instance, resolved_coord, request.ref, surface=request.caller_surface
            )
            if continuation is not None and resolved_target.identity != continuation.target:
                raise _cursor_mismatch("the cursor belongs to a different ref")
        queue = _next_queue(
            instance,
            request=request,
            caller_principal_id=caller_principal_id,
            caller_rung=caller_rung,
            caller_authoring_refusal=caller_authoring_refusal,
            workspace_file_reader=workspace_file_reader,
            body_access=body_access,
            resolved_target=resolved_target,
        )
        coordinate = queue.coordinate
        public_coordinate = AcceptedCoordinate.from_internal(coordinate)
        attestation_head = queue.attestation_head
        observed, unobserved = queue.observed, queue.unobserved
        consumer_healths, caller = queue.consumer_healths, queue.caller
        items = _stamp_since(instance, queue.items, coordinate=public_coordinate)
        if not request.full_ids:
            items = _humanize_next_items(
                instance, coordinate, items, surface=request.caller_surface
            )
    # Match only the rows this queue actually carries. Resolved findings cannot
    # reserve space or contribute to leased_count. Never enumerate the lease table.
    from cruxible_core.exhaust.work_leases import active_work_leases

    active = active_work_leases(instance.work_lease_path(), (item.item_id for item in items))
    if active:
        items = tuple(
            item.model_copy(update={"lease": active[item.item_id]})
            if item.item_id in active
            else item
            for item in items
            if request.include_claimed or item.item_id not in active
        )
    held = queue.held
    terminal = instance.descriptor.decommissioned
    status = PlaybillNextStatusV1(
        blocking=terminal is not None,
        held=held,
        prior_refusal_coverage=instance.refusal_index().peek_coverage(instance),
        unobserved_roots=queue.unobserved_roots,
        observed_source_ids=queue.observed_source_ids,
        unobserved_sources_omitted=queue.unobserved_sources_omitted,
        instance=(
            PlaybillNextHealthV1(state="active")
            if terminal is None
            else PlaybillNextHealthV1(
                state="decommissioned",
                detail={
                    "reason": terminal.reason,
                    "decommissioned_at": terminal.decommissioned_at,
                    "decommissioned_by": terminal.decommissioned_by,
                },
                repair=PlaybillNextRepairV1(
                    operation="hand_edit",
                    target="instance.json",
                    required_change=(
                        "allocate_a_new_instance_with_playbill_host_create_or_"
                        "archive_this_directory_yourself"
                    ),
                ),
            )
        ),
        floor=caller.health(
            _floor_health(
                instance, coordinate=public_coordinate, observation=request.workspace_observation
            )
        ),
        ledger_mirror=caller.health(_ledger_mirror_health(instance)),
        provider_lane=(
            PlaybillNextHealthV1(state="not_reported")
            if provider_lane is None
            else PlaybillNextHealthV1(state="available")
            if provider_lane.state != "unavailable"
            else PlaybillNextHealthV1(
                state="unavailable",
                detail={"code": provider_lane.code, "detail": provider_lane.detail},
                repair=PlaybillNextRepairV1(
                    operation="hand_edit",
                    target="daemon/provider-runtime.json",
                    required_change=(
                        "repair_provider_runtime_configuration_or_use_a_shorter_"
                        "state_root_then_retry"
                    ),
                ),
            )
        ),
        procedure_catalog=caller.health(
            _procedure_catalog_health(
                instance,
                coordinate=coordinate,
                access_profile=request.access_profile,
                observation=request.workspace_observation,
            )
        ),
        compiler=caller.health(_compiler_health(instance)),
        line_dispatch=caller.health(
            _line_dispatch_health(
                instance,
                coordinate=coordinate,
                evaluation_time=request.evaluation_time,
                access_profile=request.access_profile,
            )
        ),
        consumers=caller.health(
            _consumers_health(
                instance,
                consumer_healths,
                access_profile=request.access_profile,
                running=consumers_running,
            )
        ),
        triggers=caller.health(
            _triggers_health(instance, coordinate=coordinate, access_profile=request.access_profile)
        ),
    )
    values = {
        "ref": queue.target_identity,
        "coordinate": public_coordinate,
        "evaluation_time": request.evaluation_time,
        "observed_domains": observed,
        "unobserved_domains": unobserved,
        "status": status,
        "items": items,
        "total_items": len(items),
        "leased_count": len(active),
        "attestation_head_digest": attestation_head,
    }
    provisional = PlaybillNextResultV2.model_construct(
        _fields_set=None,
        result_digest="sha256:" + "0" * 64,
        **values,
    )
    result_digest = playbill_next_result_digest(provisional)
    full = PlaybillNextResultV2.model_validate({**values, "result_digest": result_digest})
    scope = _queue_scope(
        instance,
        request,
        target_identity=queue.target_identity,
        observed_domains=observed,
        observed_source_ids=queue.observed_source_ids,
        workspace_files_observed=workspace_file_reader is not None,
        caller_principal_id=caller_principal_id,
        caller_rung=caller_rung,
        caller_authoring_refusal=caller_authoring_refusal,
    )
    _remember_queue(result_digest, full.items, scope=scope)
    answer = (
        full
        if request.since_result_digest is None
        else _delta_of(full, since=request.since_result_digest, scope=scope)
    )
    at_head = (
        continuation.at_head
        if continuation is not None
        else coordinate == instance.accepted_coordinate()
        and attestation_head == instance.claim_attestation_evidence_store().head()
    )
    return _page_of(answer, limit=request.limit, continuation=continuation, at_head=at_head)


# Bounded, per-process memory of which rows each queue digest stood for. A miss
# -- restart, eviction, a digest minted elsewhere -- is not an error: it yields
# the whole queue, which answers the caller's question either way. Entries are
# scoped to the instance and access profile that produced them: a delta names
# removed rows, so diffing against a queue read with wider access would hand
# this caller rows its own read withholds. The caller's principal is in the
# scope too, since approval and stale-proposal rows are that principal's alone.
_QUEUE_MEMO: OrderedDict[tuple[str, str], tuple[PlaybillNextItemV1, ...]] = OrderedDict()
_QUEUE_MEMO_LIMIT = 32
_QUEUE_MEMO_LOCK = RLock()


def _queue_scope(
    instance: PlaybillInstance,
    request: NextRequest,
    *,
    target_identity: str | None = None,
    observed_domains: tuple[NextDomain, ...],
    observed_source_ids: tuple[str, ...] | None = None,
    workspace_files_observed: bool = False,
    caller_principal_id: str | None,
    caller_rung: int | None = None,
    caller_authoring_refusal: AuthoringRefusal | None = None,
) -> str:
    obs = request.workspace_observation
    payload: dict[str, object] = {
        "instance_id": instance.descriptor.instance_id,
        "access_profile": request.access_profile.model_dump(mode="json"),
        "caller_principal_id": caller_principal_id,
        # A delta names removed rows, so a queue filtered or rendered for one
        # caller -- or one observation scope -- never diffs against a wider one.
        "caller_surface": request.caller_surface,
        "caller_tools": None if request.caller_tools is None else sorted(request.caller_tools),
        "caller_rung": caller_rung,
        "caller_authoring_refusal": (
            None if caller_authoring_refusal is None else caller_authoring_refusal.code
        ),
        "full_ids": request.full_ids,
        "include_claimed": request.include_claimed,
        "expiring_within_us": request.expiring_within.microseconds,
        "observed_domains": list(observed_domains),
        "observed_roots": (
            None if obs is None or obs.observed_roots is None else list(obs.observed_roots)
        ),
        "observed_source_ids": (None if observed_source_ids is None else list(observed_source_ids)),
        "source_observations_present": obs is not None and obs.source_observations is not None,
        "drift_citation_ids": (
            None
            if obs is None or obs.drift_observations is None
            else [item.citation_id for item in obs.drift_observations]
        ),
        "vocabulary_file_observed": obs is not None and obs.vocabulary_file is not None,
        "workspace_files_observed": workspace_files_observed,
    }
    if target_identity is not None:
        payload["target"] = target_identity
    return typed_digest(
        Sha256Value,
        "playbill-next-queue-scope-v1",
        payload,
    ).tagged


def _remember_queue(
    result_digest: str, items: tuple[PlaybillNextItemV1, ...], *, scope: str
) -> None:
    with _QUEUE_MEMO_LOCK:
        _QUEUE_MEMO.pop((scope, result_digest), None)
        _QUEUE_MEMO[(scope, result_digest)] = items
        while len(_QUEUE_MEMO) > _QUEUE_MEMO_LIMIT:
            _QUEUE_MEMO.popitem(last=False)


def _delta_of(
    full: PlaybillNextResultV2,
    *,
    since: str,
    scope: str,
) -> PlaybillNextResultV2:
    """Return the reproducible symmetric difference from a remembered queue.

    A row kept under the same ``item_id`` whose ``since`` moved is carried too
    (and not removed): a reader replaces it by ID.
    """

    with _QUEUE_MEMO_LOCK:
        previous = _QUEUE_MEMO.get((scope, since))
    if previous is None:
        return full
    previous_by_id = {item.item_id: item for item in previous}
    current_ids = frozenset(item.item_id for item in full.items)
    previous_ids = frozenset(previous_by_id)
    changed = tuple(
        sorted(
            (
                # A new row, or a kept one whose presentation changed (since,
                # lease, repair, or humanized ref): those sit outside item_id
                # (the row is the same finding), so a delta carries the row's
                # current rendering to its reader. Removed rows are reported
                # solely in ``removed_item_ids`` and never echoed into ``items``.
                item
                for item in full.items
                if item.item_id not in previous_ids or previous_by_id[item.item_id] != item
            ),
            key=_item_sort_key,
        )
    )
    # The digest is the whole-queue cursor, not a digest of the displayed
    # symmetric-difference subset. That base invariant keeps a repeated delta
    # request idempotent and prevents a subset from overwriting the full queue
    # in the per-process memo (delta_since is intentionally outside v2's
    # accepted-state digest preimage).
    return full.model_copy(
        update={
            "items": changed,
            "total_items": len(changed),
            "delta_since": since,
            "removed_item_ids": tuple(
                sorted(previous_ids - current_ids, key=lambda item: item.encode("ascii"))
            ),
        }
    )


@dataclass(frozen=True)
class _Continuation:
    """What a page cursor pins: the answer it continues and where it stopped."""

    result_digest: str
    evaluation_time: datetime
    at: AcceptedCoordinate
    attestation_head_digest: str
    delta_since: str | None
    offset: int
    #: Whether the first page was read at the then-current accepted and door heads.
    at_head: bool
    #: Canonical target identity when the queue was narrowed to one Subject or Claim.
    target: str | None = None


def _heads_moved(instance: PlaybillInstance, continuation: _Continuation) -> bool:
    current = AcceptedCoordinate.from_internal(instance.accepted_coordinate())
    return (
        current != continuation.at
        or instance.claim_attestation_evidence_store().head()
        != continuation.attestation_head_digest
    )


def _cursor_mismatch(detail: str) -> NextCursorMismatch:
    return NextCursorMismatch(
        f"{NextCursorMismatch.code}: {detail}; read the queue again without a cursor"
    )


def _cursor(answer: PlaybillNextResultV2, *, offset: int, at_head: bool) -> str:
    payload: dict[str, object] = {
        "result_digest": answer.result_digest,
        "evaluation_time": format_datetime(answer.evaluation_time),
        "at": answer.coordinate.model_dump(mode="json"),
        "attestation_head_digest": answer.attestation_head_digest,
        "delta_since": answer.delta_since,
        "offset": offset,
        "at_head": at_head,
    }
    if answer.ref is not None:
        payload["target"] = answer.ref
    return base64.urlsafe_b64encode(canonical_json(payload).encode()).decode()


def _continuation_of(cursor: str) -> _Continuation:
    try:
        payload = json.loads(base64.urlsafe_b64decode(cursor.encode("ascii")))
        if not isinstance(payload, dict):
            raise ValueError("cursor is not an object")
        result_digest = payload["result_digest"]
        head = payload["attestation_head_digest"]
        since = payload["delta_since"]
        offset = payload["offset"]
        at_head = payload["at_head"]
        raw_time = payload["evaluation_time"]
        target = payload.get("target")
        # A decoded cursor is caller input: every field is typed before use.
        if (
            not isinstance(result_digest, str)
            or not isinstance(head, str)
            or not isinstance(raw_time, str)
            or not isinstance(at_head, bool)
            or (target is not None and not isinstance(target, str))
        ):
            raise ValueError("cursor fields are malformed")
        for digest in (result_digest, head, since):
            if digest is not None:
                if not isinstance(digest, str):
                    raise ValueError("cursor digest is malformed")
                Sha256Value.from_tagged(digest)
        evaluation_time = parse_datetime(raw_time)
        if (
            evaluation_time is None
            or not isinstance(offset, int)
            or isinstance(offset, bool)
            or offset < 1
        ):
            raise ValueError("cursor continuation is malformed")
        at = AcceptedCoordinate.model_validate(payload["at"])
    except (KeyError, TypeError, ValueError, UnicodeError, ValidationError) as exc:
        raise _cursor_mismatch("the cursor is not a next page cursor") from exc
    return _Continuation(
        result_digest=result_digest,
        evaluation_time=ensure_utc(evaluation_time),
        at=at,
        attestation_head_digest=head,
        delta_since=since,
        offset=offset,
        at_head=at_head,
        target=target,
    )


def _continued(
    request: NextRequest,
    continuation: _Continuation,
) -> NextRequest:
    """Re-read exactly the answer the cursor's first page was answered from."""

    return request.model_copy(
        update={
            "at": continuation.at,
            "evaluation_time": continuation.evaluation_time,
            "since_result_digest": continuation.delta_since,
            "at_attestation_head_digest": continuation.attestation_head_digest,
        }
    )


def _page_of(
    answer: PlaybillNextResultV2,
    *,
    limit: int,
    continuation: _Continuation | None,
    at_head: bool,
) -> PlaybillNextResultV2:
    """Return one page of the answer, refusing a cursor minted for another one.

    The cursor's pins re-read the same queue unless accepted state, the
    workspace observation or the environment moved; any move changes the
    whole-queue digest, and a delta whose base the memo has since forgotten
    would silently become the whole queue, so both refuse rather than page a
    different answer at the old offset.
    """

    offset = 0
    if continuation is not None:
        if continuation.result_digest != answer.result_digest:
            raise _cursor_mismatch("the queue moved since the cursor's first page")
        if continuation.delta_since != answer.delta_since:
            raise _cursor_mismatch("the delta base is no longer remembered")
        if continuation.offset >= len(answer.items):
            raise _cursor_mismatch("the cursor points past the end of the answer")
        offset = continuation.offset
    rows = answer.items[offset : offset + limit]
    end = offset + len(rows)
    update: dict[str, object] = {
        "items": rows,
        "total_items": len(answer.items),
        "next_cursor": (
            None if end >= len(answer.items) else _cursor(answer, offset=end, at_head=at_head)
        ),
    }
    if answer.removed_item_ids:
        update["removed_item_ids"] = answer.removed_item_ids if offset == 0 else ()
    return answer.model_copy(update=update)


__all__ = [
    "DEFAULT_EXPIRING_WITHIN_MICROSECONDS",
    "claim_unsure_holds",
    "NEXT_ITEM_ID_DOMAIN",
    "NEXT_RESULT_V2_DIGEST_DOMAIN",
    "NextAccessProfileInvalid",
    "NextAcceptedStateInvalid",
    "NextCoordinateNotAccepted",
    "NextCursorMismatch",
    "NextDriftObservation",
    "PlaybillNextItemV1",
    "NextRequest",
    "PlaybillNextResultV2",
    "NextSourceObservation",
    "NextWorkspaceObservationInvalid",
    "NextWorkspaceObservation",
    "ResolvedNextTarget",
    "cited_source_ids_for_target",
    "playbill_next_item_id",
    "playbill_next_result_digest",
    "resolve_next_ref",
    "service_playbill_next",
    "target_live_claim_identities",
    "validate_playbill_next_request",
]
