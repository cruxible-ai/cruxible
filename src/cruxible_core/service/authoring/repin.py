"""Governed ``repin`` write verb: safe classified batch-repin of ``based-on`` pins.

Implements all four Astra Run 4 rules:
1. Classify meaning as well as value by comparing the exact pinned historical
   Claim artifact (and ClaimType) against the current revision of the same
   Claim identity. Bulk ``all_stale=True`` permits only proven meaning-preserving
   changes (same canonical value, governed enum member meaning/order, role,
   qualifier, and effective interval). Semantic changes route to
   ``value_changed`` (requiring explicit ``allow_value_changed=True`` on an
   unambiguous Claim target, never whole-Subject expansion). Missing historical
   proof, retired, contested, or non-``supported`` upstreams route to
   ``retired_or_unverified`` (always refused).
2. Per-Claim all-or-nothing eligibility and ``based-on``-only scope: if any
   required edge on a downstream Claim is blocked, leave that Claim untouched
   (including under ``from_upstream``). Never touch derivation inputs or
   unobserved Subject ends that can appear on the same ``claim_dependency_stale``
   row.
3. Preserve complete statement, backing, citations, and non-``based-on`` pins
   via ``InheritedBackingSource``. Check freshness, drift (referent, governed
   snapshot citations, unavailable/erased Captures), contention (slot conflicts,
   contradicting attestations, door events, consequence thresholds), and support
   (including version-bound attestation loss on an authored successor) before
   allowing a Claim to repin or serve as an intermediate in a chain. Never
   manufacture a re-observation or silently perform a rebind. Bind approval to
   the exact candidate via ``AuthoringReferenceExpectation`` and
   ``AuthoringSlotExpectation`` so moved inputs force replanning.
4. Seed from ``next`` stale rows, then traverse indexed reverse ``based-on``
   edges (``pins_by_target``) so grandchildren that become stale when their
   parent repins are included in one atomic closure. Deduplicate diamonds,
   report exact topological closure, reuse ``claim_staging_order``, and
   explicitly refuse cycles and batches exceeding the 500-change atomic write
   limit.
"""

from __future__ import annotations

import contextvars
import hashlib
import heapq
import json
import secrets
import shlex
from collections import ChainMap, deque
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, cast

from pydantic import ValidationError

from cruxible_client.contracts.artifacts import ArtifactPin
from cruxible_client.contracts.authoring.models import (
    AuthoringChangeSetMember,
    AuthoringClaimStatement,
    AuthoringExistingClaimDisposition,
    AuthoringNoneClaimObject,
    AuthoringReferenceExpectation,
    AuthoringSlotExpectation,
    ChangeSetAuthoringPayload,
    ClaimAuthoringPayload,
    InheritedBackingPin,
    InheritedBackingSource,
    authoring_member_identity,
)
from cruxible_client.contracts.candidates import CandidateRecord, canonical_candidate_timestamp
from cruxible_client.contracts.canonical import canonical_bytes
from cruxible_client.contracts.claim_handles import (
    CLAIM_FULL_RE,
    CLAIM_PREFIX_RE,
    distinguishing_claim_handles,
    parse_claim_slot_ref,
    short_claim_handles_in_text,
    short_claim_id,
)
from cruxible_client.contracts.claim_types import (
    ClaimType,
    claim_type_digest,
    claim_type_path,
    parse_claim_type,
)
from cruxible_client.contracts.claim_verdicts import ClaimVerdictResult, evaluate_claim_verdict
from cruxible_client.contracts.claims import (
    BASED_ON_CLAIM_PIN_ROLE,
    ClaimArtifact,
    LiteralClaimObject,
    NoneClaimObject,
    claim_artifact_digest,
    claim_path,
    parse_claim,
)
from cruxible_client.contracts.errors import (
    CruxibleError,
    ProposalStale,
    ReadRefusalError,
    SettlementIntegrityError,
    WriteRefusalError,
)
from cruxible_client.contracts.get_reads import ReadSurface
from cruxible_client.contracts.recompilation import ProposalRecompiled
from cruxible_client.contracts.repin import (
    MAX_REPIN_CHANGES,
    RepinBlockedClaim,
    RepinBlockedReason,
    RepinClaimOutcome,
    RepinEdgeClassification,
    RepinEdgeReport,
    RepinOutcome,
    RepinRequest,
    RepinSummary,
)
from cruxible_client.contracts.shapes import EnumOfType, EnumType, FieldType, ListType
from cruxible_client.contracts.sources import (
    RemoteSourceSpec,
    SnapshotSourceSpec,
    SourceFormatError,
    WorkspaceSourceSpec,
    parse_source,
    source_path,
)
from cruxible_client.contracts.temporal import utc_now
from cruxible_client.contracts.write import (
    ApprovalNeeded,
    WriteProposalRef,
    WriteRefusal,
    WriteStatus,
)
from cruxible_core.authoring.coordinator import AuthoringIntentCoordinator
from cruxible_core.authoring.lowering import (
    AuthoringLoweringError,
    _based_on_of,
    build_inherited_backing_successor,
    claim_staging_order,
)
from cruxible_core.compiler.compiler import admits_revision_74
from cruxible_core.derived.derived_state import edited_paths
from cruxible_core.evidence.claim_reobservations import reobservations_at
from cruxible_core.indexes.projection import AcceptedCoordinate, AcceptedProjectionCoordinate
from cruxible_core.indexes.subject_identity import (
    IdentityView,
    subject_kind_of,
    tree_key_reader,
)
from cruxible_core.indexes.typed_state import LIVE_SLOT_CLAIMS_SQL
from cruxible_core.proposals.prepared_evaluation import SettlementHandoff
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.runtime.phase_timing import timed_operation
from cruxible_core.runtime.request_scope import projection_request
from cruxible_core.service.authoring.write_verbs import (
    WriteCaller,
    _approval,
    _approval_reason,
    _candidate_verdicts,
    _eligible_approvers,
    _evaluated_head,
    _full,
    _preflight_refusal,
    _refusal,
    _requires_approval,
)
from cruxible_core.service.change_preview import compact_coordinate, preview_guards
from cruxible_core.service.claims.claims import claim_law_evidence_by_artifact_for_path
from cruxible_core.service.discovery.claim_status import ClaimStatus, claim_resolution_statuses
from cruxible_core.service.discovery.field_names import resolve_field_in
from cruxible_core.service.discovery.next import (
    NextWorkspaceObservation,
    NextWorkspaceObservationInvalid,
    _claim_threshold_rows,
    _DoorFold,
    _historical_claim,
    _source_citation_item,
    claim_citation_commitments,
    snapshot_source_drift_rows,
)
from cruxible_core.service.discovery.query_vocabulary import (
    PredicateInfo,
    QueryVocabulary,
    load_query_vocabulary,
)
from cruxible_core.service.evidence.evidence import (
    ClaimVerdictReadContext,
    _accepted_claim_artifact,
    _current_replay_available,
    _referent_digests,
    _reproduced_claim_adjudication_rule,
    accepted_claim_attestations,
)
from cruxible_core.service.identity import require_authoring_principal
from cruxible_core.service.read_refusals import nearest, resolve_read_coordinate
from cruxible_core.storage.read_positions import read_request, unpositioned_operation

#: Maximum nodes visited during reverse-pin BFS before refusing batch-limit overflow.
_MAX_CLOSURE_VISIT = MAX_REPIN_CHANGES * 4
_MAX_CANDIDATES = 8


def _refuse(
    code: str,
    message: str,
    *,
    candidates: Sequence[str] = (),
    repair: str | None = None,
    field_path: str | None = None,
) -> WriteRefusalError:
    return WriteRefusalError(
        code,
        message,
        candidates=tuple(candidates)[:_MAX_CANDIDATES],
        repair_line=repair,
        field_path=field_path,
    )


def _bare_claim_id(raw: str) -> str:
    return raw.removeprefix("Claim:")


def _subject_ref_of(path: str) -> str:
    return path.removeprefix("subjects/").removesuffix(".json")


def _render_repin_allow_value_changed(surface: ReadSurface, claim_id: str) -> str:
    short_id = short_claim_id(claim_id)
    if surface == "cli":
        return f'cruxible repin {shlex.quote(short_id)} --allow-value-changed --because "<reason>"'
    if surface == "sdk":
        return (
            f"cx.repin(targets=[{json.dumps(short_id)}], allow_value_changed=True, "
            'because="<reason>")'
        )
    return f'cruxible repin {shlex.quote(short_id)} --allow-value-changed --because "<reason>"'


def _render_commit_hint(surface: ReadSurface, git_oid: str) -> str:
    if surface == "cli":
        return f"Re-run without --dry-run (pinning --at {git_oid[:12]}) to commit."
    if surface == "sdk":
        return f'Re-run with dry_run=False (at="{git_oid[:12]}") to commit.'
    return f"Re-run with dry_run=False at {git_oid[:12]} to commit."


@dataclass(frozen=True)
class _ClaimEvidenceCheck:
    """Combined current + proposed-successor evaluation for one Claim."""

    current_verdict: ClaimVerdictResult
    proposed_verdict: ClaimVerdictResult | None
    referent_current: bool
    replay_unavailable: bool


@dataclass
class _PlannedRepin:
    claim_id: str
    claim: ClaimArtifact
    subject: str
    field: str
    predicate: str
    before_digest: str
    after_digest: str
    based_on: tuple[str, ...]
    repinned_edges: tuple[RepinEdgeReport, ...]
    propagated: bool
    slot_live_claims: tuple[str, ...]
    upstream_slots: tuple[tuple[str, str, str, str | None, tuple[str, ...]], ...] = ()
    expected_upstream_pins: tuple[InheritedBackingPin, ...] = ()


@dataclass
class _RepinPlan:
    eligible: dict[str, _PlannedRepin] = field(default_factory=dict)
    blocked: dict[str, RepinBlockedClaim] = field(default_factory=dict)
    explicit_claim_ids: set[str] = field(default_factory=set)
    #: Earliest input change index that explicitly targeted each Claim ID (multi-entry write mode).
    explicit_origins: dict[str, int] = field(default_factory=dict)
    upstream_filter_id: str | None = None
    strict_whole_subject_refusal: bool = False
    #: First input change index that selected or propagated each Claim ID (multi-entry write mode).
    claim_origins: dict[str, int] = field(default_factory=dict)
    #: Every ``(change_index, claim_id)`` resolved by explicit/slot/subject/upstream selectors
    #: BEFORE filtering out already-current non-stale Claims.
    resolved_claims: list[tuple[int, str]] = field(default_factory=list)
    #: Every ``(change_index, upstream_claim_id)`` resolved by ``from_upstream`` selectors.
    from_upstreams: list[tuple[int, str]] = field(default_factory=list)
    #: Per-entry metadata for blocked refusal enforcement in multi-entry write mode.
    entry_seeds: dict[int, set[str]] = field(default_factory=dict)
    strict_whole_subject_entries: set[int] = field(default_factory=set)
    upstream_filter_by_entry: dict[int, str] = field(default_factory=dict)


class _PerPathClaimLawMap(Mapping[tuple[str, str], Any]):
    """Lazy per-path Claim law lookup backed by ``claim_law_evidence_by_artifact_for_path``.

    Avoids scanning every accepted Claim law account across the instance when
    ``_DoorFold`` evaluates a contradicting ``new_capture`` observation on one Claim.
    """

    def __init__(self, instance: PlaybillInstance, *, at: AcceptedProjectionCoordinate) -> None:
        self._instance = instance
        self._at = at
        self._by_path: dict[str, dict[tuple[str, str], Any]] = {}

    def _for_path(self, path: str) -> dict[tuple[str, str], Any]:
        cached = self._by_path.get(path)
        if cached is None:
            cached = claim_law_evidence_by_artifact_for_path(self._instance, at=self._at, path=path)
            self._by_path[path] = cached
        return cached

    def __getitem__(self, key: tuple[str, str]) -> Any:
        return self._for_path(key[0])[key]

    def get(self, key: tuple[str, str], default: Any = None) -> Any:
        return self._for_path(key[0]).get(key, default)

    def __iter__(self) -> Iterator[tuple[str, str]]:
        return iter(())

    def __len__(self) -> int:
        return 0


def _check_staged_citation_only_rebind(
    instance: PlaybillInstance,
    *,
    base: AcceptedProjectionCoordinate,
    candidate_base_tree: Mapping[str, bytes],
    head_claim: ClaimArtifact,
    staged_claim: ClaimArtifact,
    store: Any,
    staged_paths: frozenset[str] = frozenset(),
) -> tuple[bool, str | None]:
    """Return ``(True, None)`` iff ``staged_claim`` is a citation-only rebind of ``head_claim``.

    Rejects value/role/qualifier/effective-interval/ClaimType changes, derivations,
    based-on pin mutations, non-capture-contract pin mutations, and citation-accumulating
    revisions that drop no citation. When a citation is dropped but fails
    ``_rebind_replaces``, returns ``(False, mismatch_message)``.
    """

    from cruxible_client.contracts.claims import (
        _describe_rebind_mismatch,
        _rebind_replaces,
        claim_referent_context_digest,
    )
    from cruxible_core.authoring.lowering import AuthoringLoweringError, _capture_contract_at_base
    from cruxible_core.compiler.compiler import admits_revision_76

    if staged_claim.lifecycle.state != "live" or staged_claim.retirement is not None:
        return False, None
    if staged_claim.lifecycle.predecessor_digest != claim_artifact_digest(head_claim).tagged:
        return False, None
    if staged_claim.statement != head_claim.statement:
        return False, None
    if staged_claim.statement.role == "derivation" or head_claim.statement.role == "derivation":
        return False, None
    if _based_on_of(staged_claim) != _based_on_of(head_claim):
        return False, None
    other_pins_head = tuple(
        p for p in head_claim.pins if p.role not in (BASED_ON_CLAIM_PIN_ROLE, "capture-contract")
    )
    other_pins_staged = tuple(
        p for p in staged_claim.pins if p.role not in (BASED_ON_CLAIM_PIN_ROLE, "capture-contract")
    )
    if other_pins_staged != other_pins_head:
        return False, None
    hb = head_claim.backing
    sb = staged_claim.backing
    if (
        claim_referent_context_digest(sb.referent_context)
        != claim_referent_context_digest(hb.referent_context)
        or sb.attestation_digests != hb.attestation_digests
        or sb.input_claim_digests != hb.input_claim_digests
        or sb.reducer_digest != hb.reducer_digest
        or sb.procedure_evidence != hb.procedure_evidence
        or sb.procedure_evidence is not None
    ):
        return False, None
    prev_ids = {item.citation_id for item in hb.citations}
    curr_ids = {item.citation_id for item in sb.citations}
    dropped = [item for item in hb.citations if item.citation_id not in curr_ids]
    if not dropped:
        return False, None
    added = [item for item in sb.citations if item.citation_id not in prev_ids]
    if len(added) > 1:
        return False, None

    def _resolve_contract(digest: str) -> Any:
        try:
            return _capture_contract_at_base(
                instance,
                base=base,
                base_tree=candidate_base_tree,
                contract_digest=digest,
                staged_paths=staged_paths,
            )
        except AuthoringLoweringError:
            return None

    allow_held = admits_revision_76(base.compiler)
    if not _rebind_replaces(
        dropped,
        sb.citations,
        hb.citations,
        store=store,
        capture_contracts={},
        historical_capture_contract=_resolve_contract,
        claim_id=head_claim.identity.name,
        allow_held=allow_held,
    ):
        msg = _describe_rebind_mismatch(
            dropped,
            sb.citations,
            hb.citations,
            store=store,
            capture_contracts={},
            historical_capture_contract=_resolve_contract,
            claim_id=head_claim.identity.name,
            allow_held=allow_held,
        )
        return False, msg
    return True, None


class _RepinPlanner:
    """Plan, classify, and verify one atomic based-on repin closure in O(affected)."""

    def __init__(
        self,
        instance: PlaybillInstance,
        *,
        head: AcceptedProjectionCoordinate,
        read_at: AcceptedProjectionCoordinate,
        evaluation_time: datetime,
        request: RepinRequest,
        proposal_id: str | None = None,
        allow_same_request_token: str | None = None,
        request_id: str | None = None,
        staged_rebinds: Mapping[str, ClaimArtifact] | None = None,
        staged_source_tree: Mapping[str, bytes] | None = None,
        staged_changed_paths: Iterable[str] | None = None,
    ) -> None:
        self.instance = instance
        self.head = head
        self.public_head = AcceptedCoordinate.from_internal(head)
        self.read_at = read_at
        self.evaluation_time = evaluation_time
        self.request = request
        self._proposal_id = proposal_id
        self._allow_same_request_token = allow_same_request_token
        self._request_id = request_id
        self.read_context = ClaimVerdictReadContext(instance, head)
        self.head_tree = self.read_context.tree
        self._vocabulary: QueryVocabulary | None = None
        self._claims: dict[str, ClaimArtifact | None] = {}
        self._claim_types: dict[str, ClaimType | None] = {}
        self._hist_claims: dict[
            tuple[str, str], tuple[ClaimArtifact, AcceptedProjectionCoordinate] | None
        ] = {}
        self._hist_claim_types: dict[tuple[str, str], ClaimType | None] = {}
        self._evidence_checks: dict[tuple[str, str | None], _ClaimEvidenceCheck | None] = {}
        self._slot_statuses: dict[tuple[str, str, str | None], dict[str, ClaimStatus]] = {}
        self._slot_live_ids: dict[tuple[str, str, str | None], tuple[str, ...]] = {}
        self._door_fold: _DoorFold | None = None
        self._staged_rebinds: dict[str, ClaimArtifact] = (
            dict(staged_rebinds) if staged_rebinds else {}
        )
        self._staged_source_tree: Mapping[str, bytes] | None = staged_source_tree
        self._staged_changed_paths: tuple[str, ...] | None = (
            None if staged_changed_paths is None else tuple(staged_changed_paths)
        )
        self._staged_attachments_by_claim: dict[str, tuple[str, ...]] | None = None
        self._door_contradictions: dict[str, bool] = {}
        self._citation_drift_cache: dict[tuple[str, str], str | None] = {}
        self._workspace_observation_parsed: bool = False
        self._workspace_observation: NextWorkspaceObservation | None = None
        self._workspace_observation_invalid: bool = False
        self._required_workspace_sources: set[str] = set()
        self._unobserved_workspace_claims: set[str] = set()
        self._stale_workspace_observation_reason: str | None = None
        self._upstream_health: dict[tuple[str, str], tuple[bool, str | None]] = {}
        self._own_evidence_failure: dict[
            str, tuple[RepinBlockedReason, str, str | None] | None
        ] = {}

    @property
    def vocabulary(self) -> QueryVocabulary:
        if self._vocabulary is None:
            self._vocabulary = load_query_vocabulary(self.instance, self.head)
        return self._vocabulary

    @property
    def required_workspace_sources(self) -> tuple[str, ...]:
        return tuple(
            sorted(self._required_workspace_sources, key=lambda item: item.encode("utf-8"))
        )

    def _source_blob(self, source_id: str) -> bytes | None:
        path = source_path(source_id)
        if self._staged_source_tree is not None and path in self._staged_source_tree:
            return self._staged_source_tree[path]
        return self.head_tree.get(path)

    def _staged_attachment_paths_by_claim(self) -> dict[str, tuple[str, ...]]:
        """Group only changed staged ``claim-evidence/`` paths by owning Claim identity."""

        if self._staged_attachments_by_claim is not None:
            return self._staged_attachments_by_claim
        grouped: dict[str, list[str]] = {}
        if self._staged_source_tree is not None:
            candidate_paths: Iterable[str] | None = self._staged_changed_paths
            if candidate_paths is None:
                candidate_paths = edited_paths(self.head_tree, self._staged_source_tree)
            if candidate_paths is None:
                candidate_paths = self._staged_source_tree
            att_candidates = [
                path for path in candidate_paths if path.startswith("claim-evidence/")
            ]
            if att_candidates:
                from cruxible_client.contracts.claim_evidence_attachments import (
                    parse_claim_evidence,
                )

                for path in att_candidates:
                    raw = self._staged_source_tree.get(path)
                    if raw is None:
                        continue
                    att = parse_claim_evidence(raw, path=path)
                    grouped.setdefault(att.claim.qualified, []).append(path)
        self._staged_attachments_by_claim = {
            claim_id: tuple(sorted(paths)) for claim_id, paths in grouped.items()
        }
        return self._staged_attachments_by_claim

    def _live_attachments_for_claim(self, claim: ClaimArtifact) -> tuple[Any, ...]:
        """Return live ClaimEvidenceAttachments for ``claim`` in O(accepted + changed)."""

        from cruxible_client.contracts.claim_evidence_attachments import parse_claim_evidence
        from cruxible_core.service.evidence.attachments import active_claim_evidence_rows

        overlay_tree: Mapping[str, bytes] = (
            self.head_tree
            if self._staged_source_tree is None
            else ChainMap(cast(Any, self._staged_source_tree), cast(Any, self.head_tree))
        )
        with self.instance.bind_accepted_projection(self.head) as proj:
            att_rows = active_claim_evidence_rows(
                proj.typed.connection, (claim.identity.qualified,)
            ).get(claim.identity.qualified, ())
        att_paths = {att_path for att_path, _digest in att_rows}
        att_paths.update(self._staged_attachment_paths_by_claim().get(claim.identity.qualified, ()))
        live_atts: list[Any] = []
        for att_path in sorted(att_paths):
            raw_att = overlay_tree.get(att_path)
            if raw_att is None:
                continue
            att = parse_claim_evidence(raw_att, path=att_path)
            if att.lifecycle.state == "live" and att.claim == claim.identity:
                live_atts.append(att)
        return tuple(live_atts)

    def collect_workspace_sources(self, claim: ClaimArtifact, *, is_staged: bool = False) -> None:
        """Record any live workspace source IDs cited by ``claim`` for scoped client observation."""

        live_atts: tuple[Any, ...] | None = None
        effective_override: set[str] | None = None
        if is_staged:
            live_atts = self._live_attachments_for_claim(claim)
            effective_override = set(claim.backing.capture_digests)
            for att in live_atts:
                effective_override.update(att.backing.capture_digests)
        try:
            commitments, _unavailable = claim_citation_commitments(
                self.instance,
                claim=claim,
                coordinate=self.head,
                store=self.read_context.body_store(),
                claim_types={},
                effective_captures_override=effective_override,
                include_accepted_inline=not is_staged,
                staged_live_attachments=live_atts,
            )
        except CruxibleError:
            return
        for commitment in commitments:
            if (
                commitment.source_id is None
                or commitment.source_digest is None
                or commitment.source_kind == "snapshot"
            ):
                continue
            src_raw = self._source_blob(commitment.source_id)
            if src_raw is not None:
                try:
                    parsed_reg = parse_source(src_raw, path=source_path(commitment.source_id))
                except SourceFormatError:
                    continue
                if parsed_reg.lifecycle.state == "live" and isinstance(
                    parsed_reg.spec, (SnapshotSourceSpec, RemoteSourceSpec)
                ):
                    continue
            self._required_workspace_sources.add(commitment.source_id)

    # -- O(1) indexed readers and caches -------------------------------------------------

    def _claim(self, claim_id: str) -> ClaimArtifact | None:
        bare = _bare_claim_id(claim_id)
        if bare not in self._claims:
            path = claim_path(bare)
            raw = self.head_tree.get(path)
            self._claims[bare] = None if raw is None else parse_claim(raw, path=path)
        return self._claims[bare]

    def _claim_type(self, predicate: str) -> ClaimType | None:
        if predicate not in self._claim_types:
            path = claim_type_path(predicate)
            raw = self.head_tree.get(path)
            self._claim_types[predicate] = None if raw is None else parse_claim_type(raw, path=path)
        return self._claim_types[predicate]

    def _claim_type_at(self, git_oid: str, predicate: str) -> ClaimType | None:
        key = (git_oid, predicate)
        if key not in self._hist_claim_types:
            path = claim_type_path(predicate)
            raw = self.instance.blob_at(git_oid, path)
            self._hist_claim_types[key] = None if raw is None else parse_claim_type(raw, path=path)
        return self._hist_claim_types[key]

    def _historical_claim_version(
        self, identity: str, digest: str
    ) -> tuple[ClaimArtifact, AcceptedProjectionCoordinate] | None:
        key = (identity, digest)
        if key not in self._hist_claims:
            try:
                self._hist_claims[key] = _historical_claim(
                    self.instance,
                    coordinate=self.head,
                    identity=identity,
                    digest=digest,
                )
            except CruxibleError:
                self._hist_claims[key] = None
        return self._hist_claims[key]

    def _historical_claim_type_by_digest(self, identity: str, digest: str) -> ClaimType | None:
        key = (identity, digest)
        if key not in self._hist_claim_types:
            found: ClaimType | None = None
            try:
                with self.instance.accepted_history_reader(at=self.public_head) as history:
                    location = history.artifact(digest, identity=identity)
                    if location is not None:
                        generation = history.generation(location.occurrence_sequence)
                        raw = self.instance.blob_at(generation.git_oid, location.path)
                        if raw is not None:
                            parsed = parse_claim_type(raw, path=location.path)
                            if (
                                parsed.identity.qualified == identity
                                and claim_type_digest(parsed).tagged == digest
                            ):
                                found = parsed
            except (CruxibleError, ValueError):
                found = None
            self._hist_claim_types[key] = found
        return self._hist_claim_types[key]

    def _claim_display(self, claim: ClaimArtifact) -> tuple[str, str, str]:
        subject_path_val = claim.statement.subject.artifact_path
        subject = _subject_ref_of(subject_path_val)
        kind = subject.partition("/")[0]
        predicate = claim.statement.predicate
        info = self.vocabulary.predicates.get(predicate)
        field_name = predicate if info is None else self.vocabulary.field_name(info, (kind,))
        return subject, field_name, predicate

    def _slot_live(
        self, subject_path: str, predicate: str, qualifier: str | None
    ) -> tuple[str, ...]:
        key = (subject_path, predicate, qualifier)
        if key not in self._slot_live_ids:
            with self.instance.bind_accepted_projection(self.head) as projection:
                rows = projection.typed.connection.execute(
                    LIVE_SLOT_CLAIMS_SQL,
                    (subject_path, predicate, qualifier),
                ).fetchall()
            self._slot_live_ids[key] = tuple(
                sorted(
                    {_bare_claim_id(str(row[0])) for row in rows},
                    key=lambda item: item.encode("ascii"),
                )
            )
        return self._slot_live_ids[key]

    def _slot_status(self, claim: ClaimArtifact) -> ClaimStatus:
        subject_path = claim.statement.subject.artifact_path
        predicate = claim.statement.predicate
        qualifier = claim.statement.qualifier
        key = (subject_path, predicate, qualifier)
        if key not in self._slot_statuses:
            live_ids = self._slot_live(subject_path, predicate, qualifier)
            live_claims = tuple(
                loaded for cid in live_ids if (loaded := self._claim(cid)) is not None
            )
            if not live_claims:
                self._slot_statuses[key] = {}
            else:
                try:
                    self._slot_statuses[key] = claim_resolution_statuses(
                        self.instance,
                        claims=live_claims,
                        at=self.public_head,
                        evaluation_time=self.evaluation_time,
                        read_context=self.read_context,
                    )
                except CruxibleError:
                    self._slot_statuses[key] = {
                        item.identity.name: "ineligible" for item in live_claims
                    }
        return self._slot_statuses[key].get(claim.identity.name, "ineligible")

    def _evaluate_claim_evidence(
        self,
        claim: ClaimArtifact,
        *,
        successor: ClaimArtifact | None = None,
    ) -> _ClaimEvidenceCheck | None:
        """Evaluate current verdict and, when given, the actual lowered successor verdict."""

        cid = claim.identity.name
        successor_digest = None if successor is None else claim_artifact_digest(successor).tagged
        cache_key = (cid, successor_digest)
        if cache_key in self._evidence_checks:
            return self._evidence_checks[cache_key]
        try:
            accepted = _accepted_claim_artifact(self.read_context.claim(claim.identity.qualified))
            history = self.read_context.history()
            law_evidence = history.law_evidence.get(accepted.path)
            if law_evidence is None:
                self._evidence_checks[cache_key] = None
                return None
            claim_type = self.read_context.claim_type(claim_type_path(claim.statement.predicate))
            rule = _reproduced_claim_adjudication_rule(
                claim_type=claim_type,
                evidence_digest=law_evidence.adjudication_rule_digest,
                history=history,
                law_digest=law_evidence.law_digest,
            )
            store = self.read_context.body_store()
            from cruxible_core.service.evidence.attachments import (
                active_attachment_verdict_captures,
                merge_verdict_captures,
            )

            self.read_context.note_claim_attachments(claim.identity.qualified)
            attached_verdict_captures = active_attachment_verdict_captures(
                self.instance,
                self.head,
                claim.identity.qualified,
                note_paths=self.read_context.note_paths,
            )
            all_verdict_captures = merge_verdict_captures(
                law_evidence.verdict_captures,
                attached_verdict_captures,
            )
            captures = tuple(
                item.model_copy(
                    update={
                        "current_replay_available": _current_replay_available(
                            self.instance,
                            item.capture_digest,
                            readers={},
                            store=store,
                        )
                    }
                )
                for item in all_verdict_captures
            )
            subject_digest, object_digest = _referent_digests(self.head_tree, claim)
            referent_current = (
                claim.backing.referent_context.subject_content_digest == subject_digest
                and claim.backing.referent_context.object_content_digest == object_digest
            )
            attestations = accepted_claim_attestations(
                self.instance,
                coordinate=self.head,
                tree=self.head_tree,
                claim=claim,
                envelopes=self.read_context.attestation_envelopes(claim),
            )
            reading = reobservations_at(
                self.instance,
                coordinate=self.head,
                claim=claim,
                captures=captures,
                at=self.evaluation_time,
            )
            providers = self.read_context.providers()
            current_verdict = evaluate_claim_verdict(
                claim_statement_digest=accepted.statement_digest,
                rule=rule,
                evaluation_time=self.evaluation_time,
                captures=captures,
                attestations=attestations,
                providers=providers,
                claim_effective_from=claim.statement.effective_from,
                claim_effective_until=claim.statement.effective_until,
                referent_current=referent_current,
                resolved_authority_basis=(),
                reobservations=reading.evidence,
            )
            # Authored successors get a new claim_artifact_digest, so both version-bound
            # accepted ClaimAttestations and version-bound per-Claim reobservation records
            # attached to the predecessor digest do not carry over to the successor.
            proposed_verdict: ClaimVerdictResult | None = None
            if successor is not None:
                successor_captures = captures
                if set(successor.backing.capture_digests) != set(claim.backing.capture_digests):
                    rebuilt = self._staged_successor_verdict_captures(
                        successor=successor,
                        claim_type=claim_type,
                        predecessor_captures=captures,
                        providers=providers,
                        store=store,
                    )
                    if rebuilt is None:
                        self._evidence_checks[cache_key] = None
                        return None
                    successor_captures = rebuilt
                successor_reading = reobservations_at(
                    self.instance,
                    coordinate=self.head,
                    claim=successor,
                    captures=successor_captures,
                    at=self.evaluation_time,
                )
                proposed_verdict = evaluate_claim_verdict(
                    claim_statement_digest=accepted.statement_digest,
                    rule=rule,
                    evaluation_time=self.evaluation_time,
                    captures=successor_captures,
                    attestations=(),
                    providers=providers,
                    claim_effective_from=successor.statement.effective_from,
                    claim_effective_until=successor.statement.effective_until,
                    referent_current=referent_current,
                    resolved_authority_basis=(),
                    reobservations=successor_reading.evidence,
                )
            # Check if any direct/derivational backing capture (or required supporting
            # capture when not origin_replay_exempt) lost its body via erasure/damage.
            replay_unavailable = any(
                not item.current_replay_available
                and not (rule.origin_replay_exempt and item.admission == "origin_only")
                and (
                    item.admission in {"direct", "derivational"}
                    or item.capture_digest in current_verdict.supporting_evidence_digests
                )
                for item in captures
            )
            check = _ClaimEvidenceCheck(
                current_verdict=current_verdict,
                proposed_verdict=proposed_verdict,
                referent_current=referent_current,
                replay_unavailable=replay_unavailable,
            )
        except (CruxibleError, ValueError):
            check = None
        self._evidence_checks[cache_key] = check
        return check

    def _staged_successor_verdict_captures(
        self,
        *,
        successor: ClaimArtifact,
        claim_type: Any,
        predecessor_captures: tuple[Any, ...],
        providers: Mapping[str, Any],
        store: Any,
    ) -> tuple[Any, ...] | None:
        """Build exact ``CaptureVerdictEvidence`` for a staged citation-only rebind successor."""

        from cruxible_client.contracts.captures import (
            capture_contract_is_self_asserted,
            capture_contract_path,
            parse_capture_envelope,
        )
        from cruxible_client.contracts.claim_types import effective_evidence_requirement
        from cruxible_client.contracts.claims import (
            _request_verdict_capture,
            capture_citation_eligible,
            evaluate_capture_evidence_admissions,
        )
        from cruxible_core.authoring.lowering import (
            AuthoringLoweringError,
            _capture_contract_at_base,
        )
        from cruxible_core.service.discovery.next import _CITATION_READER
        from cruxible_core.storage.read_positions import read_body

        prev_by_digest = {item.capture_digest: item for item in predecessor_captures}
        kept_set = set(successor.backing.capture_digests)
        from cruxible_core.service.evidence.attachments import merge_claim_with_attachments

        overlay_tree: Mapping[str, bytes] = (
            self.head_tree
            if self._staged_source_tree is None
            else ChainMap(cast(Any, self._staged_source_tree), cast(Any, self.head_tree))
        )
        live_atts = self._live_attachments_for_claim(successor)
        for att in live_atts:
            kept_set.update(att.backing.capture_digests)
        effective_successor = (
            merge_claim_with_attachments(successor, live_atts) if live_atts else successor
        )
        evidence_items = [item for item in predecessor_captures if item.capture_digest in kept_set]
        new_digests = sorted(
            (digest for digest in kept_set if digest not in prev_by_digest),
            key=lambda item: item.encode("ascii"),
        )
        if not new_digests:
            return tuple(
                sorted(evidence_items, key=lambda item: item.capture_digest.encode("ascii"))
            )
        staged_cc_paths = frozenset(
            capture_contract_path(pin.target.name)
            for pin in effective_successor.pins
            if pin.role == "capture-contract"
        )
        contract_cache: dict[str, Any] = {}

        def _resolve_contract(digest: str) -> Any:
            if digest in contract_cache:
                return contract_cache[digest]
            try:
                resolved = _capture_contract_at_base(
                    self.instance,
                    base=self.head,
                    base_tree=overlay_tree,
                    contract_digest=digest,
                    staged_paths=staged_cc_paths,
                )
            except AuthoringLoweringError:
                resolved = None
            contract_cache[digest] = resolved
            return resolved

        evidence_requirement = effective_evidence_requirement(claim_type)
        for cap_digest in new_digests:
            try:
                envelope = parse_capture_envelope(
                    read_body(store, cap_digest, access=_CITATION_READER)
                )
            except (CruxibleError, ValueError):
                return None
            resolved_contract = _resolve_contract(envelope.capture_contract_digest)
            if resolved_contract is None:
                return None
            eligible = capture_citation_eligible(
                effective_successor,
                claim_type=claim_type,
                capture_contract=resolved_contract,
                capture_digest=cap_digest,
                envelope=envelope,
                historical_capture_contract=_resolve_contract,
            )
            if not eligible and evidence_requirement != "none":
                continue
            decisions = (
                evaluate_capture_evidence_admissions(
                    effective_successor,
                    claim_type=claim_type,
                    capture_digest=cap_digest,
                    capture_contract=resolved_contract,
                    envelope=envelope,
                    verified_attestations=(),
                    historical_capture_contract=_resolve_contract,
                )
                if eligible
                else ()
            )
            capture_admissions: set[str] = set()
            for decision in decisions:
                admission = decision.trace.result
                if admission.verdict == "eligible" and admission.admission is not None:
                    capture_admissions.add(admission.admission)
            if "derivational" in capture_admissions:
                capture_admission: Literal["origin_only", "direct", "derivational"] = "derivational"
            elif "direct" in capture_admissions:
                capture_admission = "direct"
            else:
                capture_admission = "origin_only"
            producer_provider = providers.get(envelope.producer.qualified)
            control_domain = (
                producer_provider.control_domain
                if producer_provider is not None
                else f"{envelope.producer.kind.casefold()}.{envelope.producer.name}"
            )
            upstream_prov = (
                () if producer_provider is None else producer_provider.upstream_provenance
            )
            replay_ok = _current_replay_available(
                self.instance, cap_digest, readers={}, store=store
            )
            evidence_items.append(
                _request_verdict_capture(
                    capture_digest=cap_digest,
                    admission=capture_admission,
                    basis_kind=(
                        "arithmetic_derived"
                        if capture_admission == "derivational"
                        else ("replay_verified" if capture_admission == "direct" else "origin_only")
                    ),
                    producer=envelope.producer,
                    control_domain=control_domain,
                    upstream_provenance=upstream_prov,
                    epistemic_grade=resolved_contract.contract.epistemic_grade,
                    provenance_grade=(
                        "self-asserted"
                        if capture_contract_is_self_asserted(resolved_contract.contract)
                        else "daemon-fetched"
                    ),
                    observed_at=envelope.observed_at,
                    source_effective_until=(
                        None
                        if envelope.source_effective_time is None
                        else envelope.source_effective_time.effective_until
                    ),
                    current_replay_available=replay_ok,
                )
            )
        return tuple(sorted(evidence_items, key=lambda item: item.capture_digest.encode("ascii")))

    def _has_door_or_threshold_block(self, claim: ClaimArtifact) -> bool:
        """Check contradicting door attestations and consequence thresholds for one Claim."""

        cid = claim.identity.name
        if cid in self._door_contradictions:
            return self._door_contradictions[cid]
        claim_qualified = claim.identity.qualified
        claim_door = self.instance.claim_attestation_evidence_store().fold_events_for_claim(
            claim_qualified
        )
        with self.instance.bind_accepted_projection(self.head) as projection:
            claim_accepted_new = projection.typed.claim_attestations(
                claim_identities=(claim_qualified,),
                basis="new_capture",
            )
        blocked = False
        # 1. Check threshold / examined_existing contradicting door attestations.
        ct = self._claim_type(claim.statement.predicate)
        if ct is not None and (claim_door or ct.attestation_consequence_policy is not None):
            law_map: dict[str, Any] = {}
            if ct.attestation_consequence_policy is not None:
                ev = self.read_context.history().law_evidence.get(claim_path(cid))
                if ev is not None:
                    law_map[claim_path(cid)] = ev
            ct_map = {claim.statement.predicate: ct}
            try:
                threshold_rows = _claim_threshold_rows(
                    self.instance,
                    accepted=self.head,
                    tree=self.head_tree,
                    claim=claim,
                    law_evidence=law_map,
                    claim_types=ct_map,
                    evaluation_time=self.evaluation_time,
                    door_events=claim_door,
                    time_boundaries=None,
                )
                if threshold_rows:
                    blocked = True
            except CruxibleError:
                blocked = True
        # 2. Check new_capture contradicting door / accepted attestations.
        if not blocked and (claim_door or claim_accepted_new):
            from cruxible_client.contracts.claim_attestations import (
                claim_attestation_v2_envelope_digest,
            )

            observations: list[tuple[Any, str | None, bool | None]] = [
                (payload.attestation, event.event_digest, payload.current_at_append)
                for event, payload in claim_door
                if payload.attestation.statement.attestation_basis == "new_capture"
                and payload.attestation.statement.stance == "contradict"
            ]
            seen = {claim_attestation_v2_envelope_digest(env) for env, _, _ in observations}
            observations.extend(
                (env, None, None)
                for env in claim_accepted_new
                if env.statement.stance == "contradict"
                and claim_attestation_v2_envelope_digest(env) not in seen
            )
            if observations:
                if self._door_fold is None:
                    per_path_law = _PerPathClaimLawMap(self.instance, at=self.head)
                    self._door_fold = _DoorFold(
                        self.instance,
                        self.head,
                        law_by_artifact=lambda: per_path_law,
                        claim_types={},
                    )
                for env, event_digest, current_at_append in observations:
                    try:
                        door_rows = self._door_fold.rows(
                            env,
                            event_digest=event_digest,
                            current_at_append=current_at_append,
                            evaluation_time=self.evaluation_time,
                            time_boundaries=None,
                        )
                    except CruxibleError:
                        blocked = True
                        break
                    if any(
                        row.subject_identity == claim_qualified
                        and row.reason == "claim_contradicting_evidence_available"
                        for row in door_rows
                    ):
                        blocked = True
                        break
        self._door_contradictions[cid] = blocked
        return blocked

    def _parse_workspace_observation(self) -> tuple[NextWorkspaceObservation | None, bool]:
        """Validate ``request.workspace_observation`` lazily once per planner."""

        if self._workspace_observation_parsed:
            return self._workspace_observation, self._workspace_observation_invalid
        self._workspace_observation_parsed = True
        raw = self.request.workspace_observation
        if raw is None:
            return None, False
        try:
            self._workspace_observation = NextWorkspaceObservation.model_validate(raw)
        except ValidationError:
            self._workspace_observation_invalid = True
            return None, True
        return self._workspace_observation, False

    def _citation_drift_reason(
        self,
        claim: ClaimArtifact,
        *,
        rebind_predecessor: ClaimArtifact | None = None,
    ) -> str | None:
        """Check governed snapshot and workspace citation drift or unavailable envelopes."""

        cid = claim.identity.name
        cache_key = (cid, claim_artifact_digest(claim).tagged)
        if cache_key in self._citation_drift_cache:
            return self._citation_drift_cache[cache_key]
        added_citation_ids: set[str] | None = None
        effective_override: set[str] | None = None
        staged_live_atts: tuple[Any, ...] | None = None
        if rebind_predecessor is not None:
            staged_live_atts = self._live_attachments_for_claim(claim)
            effective_override = set(claim.backing.capture_digests)
            for att in staged_live_atts:
                effective_override.update(att.backing.capture_digests)
            prev_ids = {item.citation_id for item in rebind_predecessor.backing.citations}
            added_citation_ids = {
                item.citation_id
                for item in claim.backing.citations
                if item.citation_id not in prev_ids
            }
            for att in staged_live_atts:
                for item in att.backing.citations:
                    if item.citation_id not in prev_ids:
                        added_citation_ids.add(item.citation_id)
        reason: str | None = None
        try:
            commitments, unavailable = claim_citation_commitments(
                self.instance,
                claim=claim,
                coordinate=self.head,
                store=self.read_context.body_store(),
                claim_types={},
                effective_captures_override=effective_override,
                include_accepted_inline=rebind_predecessor is None,
                staged_live_attachments=staged_live_atts,
            )
        except CruxibleError:
            self._citation_drift_cache[cache_key] = "unavailable_citation"
            return "unavailable_citation"
        if unavailable:
            self._citation_drift_cache[cache_key] = "unavailable_citation"
            return "unavailable_citation"

        snapshot_by_source: dict[str, list[Any]] = {}
        foreign_commitments: list[Any] = []
        for commitment in commitments:
            if commitment.source_kind == "snapshot" and commitment.source_id is not None:
                snapshot_by_source.setdefault(commitment.source_id, []).append(commitment)
            elif (
                commitment.source_id is not None
                and commitment.source_digest is not None
                and commitment.source_kind != "snapshot"
            ):
                foreign_commitments.append(commitment)

        for source_id, source_commitments in snapshot_by_source.items():
            raw = self._source_blob(source_id)
            if raw is None:
                reason = "snapshot_citation_drifted"
                break
            try:
                registration = parse_source(raw, path=source_path(source_id))
            except SourceFormatError:
                reason = "snapshot_citation_drifted"
                break
            if registration.lifecycle.state != "live" or not isinstance(
                registration.spec, SnapshotSourceSpec
            ):
                reason = "snapshot_citation_drifted"
                break
            items, _reads = snapshot_source_drift_rows(
                self.instance,
                coordinate=self.public_head,
                source_id=source_id,
                registration=registration,
                commitments=source_commitments,
            )
            if items:
                reason = "snapshot_citation_drifted"
                break

        if reason is None and foreign_commitments:
            workspace_commitments: list[tuple[Any, Any]] = []
            for commitment in foreign_commitments:
                s_path = source_path(commitment.source_id)
                head_src_raw = self.head_tree.get(s_path)
                staged_src_raw = (
                    None
                    if self._staged_source_tree is None
                    else self._staged_source_tree.get(s_path)
                )
                reg: Any = None
                if staged_src_raw is not None and staged_src_raw != head_src_raw:
                    try:
                        staged_reg = parse_source(staged_src_raw, path=s_path)
                    except SourceFormatError:
                        reason = "workspace_citation_drifted"
                        break
                    head_reg: Any = None
                    if head_src_raw is not None:
                        try:
                            head_reg = parse_source(head_src_raw, path=s_path)
                        except SourceFormatError:
                            head_reg = None
                    if staged_reg.lifecycle.state != "live":
                        reason = "workspace_citation_gone"
                        break
                    if isinstance(staged_reg.spec, (SnapshotSourceSpec, RemoteSourceSpec)):
                        if head_reg is not None and isinstance(head_reg.spec, WorkspaceSourceSpec):
                            if self._stale_workspace_observation_reason is None:
                                self._stale_workspace_observation_reason = (
                                    f"Workspace source {commitment.source_id!r} changed class in "
                                    "the same write; commit the source update before repinning "
                                    "dependents."
                                )
                            reason = "workspace_observation_stale"
                            break
                        continue
                    if (
                        head_reg is None
                        or head_reg.lifecycle.state != "live"
                        or not isinstance(head_reg.spec, WorkspaceSourceSpec)
                        or (staged_reg.spec.root, staged_reg.spec.path)
                        != (head_reg.spec.root, head_reg.spec.path)
                    ):
                        if self._stale_workspace_observation_reason is None:
                            self._stale_workspace_observation_reason = (
                                f"Workspace source {commitment.source_id!r} changed locator in "
                                "the same write; commit the source move before repinning "
                                "dependents."
                            )
                        reason = "workspace_observation_stale"
                        break
                    reg = staged_reg
                elif head_src_raw is not None:
                    try:
                        parsed_reg = parse_source(head_src_raw, path=s_path)
                    except SourceFormatError:
                        reason = "workspace_citation_drifted"
                        break
                    if parsed_reg.lifecycle.state == "live":
                        if isinstance(parsed_reg.spec, (SnapshotSourceSpec, RemoteSourceSpec)):
                            continue
                        reg = parsed_reg
                workspace_commitments.append((commitment, reg))

            if reason is None and workspace_commitments:
                obs, obs_invalid = self._parse_workspace_observation()
                if obs_invalid:
                    reason = "workspace_citation_unobserved"
                elif obs is None:
                    for commitment, _reg in workspace_commitments:
                        if commitment.source_id is not None:
                            self._required_workspace_sources.add(commitment.source_id)
                    self._unobserved_workspace_claims.add(cid)
                    reason = "workspace_citation_unobserved"
                elif (
                    obs.source_observations is not None
                    or obs.observed_roots is not None
                    or obs.observed_source_ids is not None
                ):
                    observed_by_source = {
                        src.source_id: src for src in (obs.source_observations or ())
                    }
                    scoped_sources = (
                        None
                        if obs.observed_source_ids is None
                        else frozenset(obs.observed_source_ids)
                    )
                    missing_scope: list[str] = []
                    in_scope_commitments: list[tuple[Any, Any]] = []
                    for commitment, reg in workspace_commitments:
                        if (
                            scoped_sources is not None
                            and commitment.source_id is not None
                            and commitment.source_id not in scoped_sources
                        ):
                            missing_scope.append(commitment.source_id)
                        else:
                            in_scope_commitments.append((commitment, reg))
                    in_scope_unobserved = False
                    for commitment, reg in in_scope_commitments:
                        if reg is not None and isinstance(reg.spec, WorkspaceSourceSpec):
                            if obs.observed_roots is not None:
                                if reg.spec.root not in obs.observed_roots:
                                    in_scope_unobserved = True
                                    continue
                                if observed_by_source.get(commitment.source_id) is None:
                                    reason = "workspace_citation_gone"
                                    break
                        elif reg is None:
                            if obs.observed_roots is not None and not obs.observed_roots:
                                in_scope_unobserved = True
                                continue
                        src_obs = observed_by_source.get(commitment.source_id)
                        if (
                            added_citation_ids is not None
                            and commitment.citation_id in added_citation_ids
                            and src_obs is not None
                            and commitment.source_digest == src_obs.observed_source_digest
                        ):
                            from cruxible_core.service.discovery.next import (
                                _source_scan_defect_notes,
                            )

                            if _source_scan_defect_notes(src_obs) is not None:
                                in_scope_unobserved = True
                                continue
                            continue
                        try:
                            item = _source_citation_item(
                                citation_id=commitment.citation_id,
                                commitment=commitment,
                                observed=src_obs,
                                coordinate=self.public_head,
                            )
                        except NextWorkspaceObservationInvalid:
                            reason = "workspace_citation_drifted"
                            break
                        if item is not None:
                            if item.reason == "citation_source_unobserved":
                                in_scope_unobserved = True
                                continue
                            reason = "workspace_citation_drifted"
                            break
                    if reason is None:
                        if missing_scope:
                            self._required_workspace_sources.update(missing_scope)
                            self._unobserved_workspace_claims.add(cid)
                            reason = "workspace_citation_unobserved"
                        elif in_scope_unobserved:
                            reason = "workspace_citation_unobserved"
                    if reason is None:
                        from cruxible_core.service.discovery.next import _CITATION_READER
                        from cruxible_core.storage.read_positions import read_body

                        required_by_source: dict[str, tuple[str, set[tuple[str, int]]]] = {}
                        required_staged_spans: dict[str, tuple[str, set[tuple[str, bytes]]]] = {}
                        body_store = self.read_context.body_store()
                        for commitment, _reg in workspace_commitments:
                            if commitment.source_id is None:
                                continue
                            src_obs = observed_by_source.get(commitment.source_id)
                            if src_obs is None:
                                reason = "workspace_citation_unobserved"
                                break
                            pair_entry = required_by_source.get(commitment.source_id)
                            if pair_entry is None:
                                pair_entry = (src_obs.observed_source_digest, set())
                                required_by_source[commitment.source_id] = pair_entry
                            # Newly added staged-rebind citations are not yet in the accepted
                            # head when /coverage/resolve runs: keep the digest-only check for
                            # whole-file citations, and verify exact unique byte occurrence in
                            # the receipt's server-verified working bytes for span citations.
                            exact_staged_addition = (
                                added_citation_ids is not None
                                and commitment.citation_id in added_citation_ids
                                and commitment.source_digest == src_obs.observed_source_digest
                            )
                            if not exact_staged_addition:
                                pair_entry[1].add(
                                    (commitment.commitment_digest, commitment.byte_length)
                                )
                            elif not commitment.whole:
                                try:
                                    needle = read_body(
                                        body_store,
                                        commitment.commitment_digest,
                                        access=_CITATION_READER,
                                    )
                                except CruxibleError:
                                    reason = "unavailable_citation"
                                    break
                                if (
                                    not needle
                                    or len(needle) != commitment.byte_length
                                    or "sha256:" + hashlib.sha256(needle).hexdigest()
                                    != commitment.commitment_digest
                                ):
                                    reason = "workspace_citation_drifted"
                                    break
                                span_entry = required_staged_spans.get(commitment.source_id)
                                if span_entry is None:
                                    span_entry = (src_obs.observed_source_digest, set())
                                    required_staged_spans[commitment.source_id] = span_entry
                                span_entry[1].add((commitment.commitment_digest, needle))
                        if reason is None and required_by_source:
                            ok, stale_detail = self.instance.verify_coverage_observation_receipt(
                                obs.observation_receipt,
                                coordinate_oid=self.head.git_oid,
                                required_commitments=required_by_source,
                                required_staged_spans=required_staged_spans or None,
                                proposal_id=self._proposal_id,
                                allow_same_request_token=self._allow_same_request_token,
                                request_id=self._request_id,
                            )
                            if not ok:
                                if stale_detail and stale_detail.startswith("staged_span_drifted:"):
                                    reason = "workspace_citation_drifted"
                                elif stale_detail and stale_detail.startswith(
                                    "staged_span_unobserved:"
                                ):
                                    reason = "workspace_citation_unobserved"
                                else:
                                    if self._stale_workspace_observation_reason is None:
                                        self._stale_workspace_observation_reason = (
                                            stale_detail
                                            or "workspace_observation does not carry a fresh "
                                            "single-use server coverage receipt."
                                        )
                                    reason = "workspace_observation_stale"
                elif obs.drift_observations is not None:
                    if self._stale_workspace_observation_reason is None:
                        self._stale_workspace_observation_reason = (
                            "Repin does not accept self-asserted drift_observations; supply a "
                            "fresh coverage-backed workspace_observation."
                        )
                    reason = "workspace_observation_stale"
                else:
                    reason = "workspace_citation_unobserved"

        self._citation_drift_cache[cache_key] = reason
        return reason

    def _reverse_based_on_dependents(self, target_claim_id: str) -> list[tuple[str, str]]:
        """Live Claims pinning ``target_claim_id`` via ``based-on``, using ``pins_by_target``."""

        qualified = f"Claim:{_bare_claim_id(target_claim_id)}"
        with self.instance.bind_accepted_projection(self.head) as projection:
            rows = projection.typed.connection.execute(
                "SELECT DISTINCT p.source_identity, p.target_digest "
                "FROM pins p INDEXED BY pins_by_target "
                "JOIN claims c ON c.identity = p.source_identity "
                "WHERE p.target_identity = ? "
                "  AND p.edge_kind = 'required_pin' "
                "  AND p.pin_role = ? "
                "  AND c.lifecycle = 'live' "
                "ORDER BY p.source_identity",
                (qualified, BASED_ON_CLAIM_PIN_ROLE),
            ).fetchall()
        return [(_bare_claim_id(str(row[0])), str(row[1])) for row in rows]

    # -- Target resolution ---------------------------------------------------------------

    def _resolve_claim_prefix(
        self, raw_id: str, *, field_path: str, allow_retired: bool = False
    ) -> str:
        bare = _bare_claim_id(raw_id)
        if CLAIM_FULL_RE.fullmatch(bare):
            loaded = self._claim(bare)
            if loaded is None:
                raise _refuse(
                    "cruxible.repin.target_not_found",
                    f"No accepted Claim {bare}.",
                    repair="Pass a live Claim ID (CLM-...), kind/id#field slot, or Subject ref.",
                    field_path=field_path,
                )
            if not allow_retired and loaded.lifecycle.state != "live":
                raise _refuse(
                    "cruxible.repin.claim_retired",
                    f"{short_claim_id(bare)} is retired and cannot be repinned.",
                    repair="Repin only live Claims, or omit retired targets.",
                    field_path=field_path,
                )
            return bare
        if not CLAIM_PREFIX_RE.fullmatch(bare):
            raise _refuse(
                "cruxible.repin.target_not_found",
                f"No accepted Claim {bare}.",
                repair="Pass a live Claim ID (CLM-...), kind/id#field slot, or Subject ref.",
                field_path=field_path,
            )
        lower = f"Claim:{bare}"
        with self.instance.bind_accepted_projection(self.head) as projection:
            rows = projection.typed.connection.execute(
                "SELECT identity FROM claims WHERE identity >= ? AND identity < ? "
                "ORDER BY identity LIMIT ?",
                (lower, lower + "\uffff", 11),
            ).fetchall()
        matches = [_bare_claim_id(str(row[0])) for row in rows]
        if not matches:
            raise _refuse(
                "cruxible.repin.target_not_found",
                f"No accepted Claim matches prefix {bare}.",
                repair="Pass a unique CLM-<12+ hex> handle or kind/id#field slot.",
                field_path=field_path,
            )
        if len(matches) > 1:
            raise _refuse(
                "cruxible.repin.target_ambiguous",
                f"Prefix {bare!r} matches {len(matches)} Claims; name a longer prefix.",
                candidates=distinguishing_claim_handles(matches[:10]),
                repair="Pass one of the listed Claims, or pass kind/id#field.",
                field_path=field_path,
            )
        resolved = matches[0]
        if not allow_retired:
            loaded = self._claim(resolved)
            if loaded is None or loaded.lifecycle.state != "live":
                raise _refuse(
                    "cruxible.repin.claim_retired",
                    f"{short_claim_id(resolved)} is retired and cannot be repinned.",
                    repair="Repin only live Claims, or omit retired targets.",
                    field_path=field_path,
                )
        return resolved

    def _resolve_subject_path(self, raw_subject: str, *, field_path: str) -> tuple[str, str]:
        cleaned = raw_subject.removeprefix("Subject:")
        if cleaned.startswith("subjects/") and cleaned.endswith(".json"):
            cleaned = _subject_ref_of(cleaned)
        kind, sep, subject_id = cleaned.partition("/")
        if not sep or not kind or not subject_id:
            raise _refuse(
                "cruxible.repin.target_not_found",
                f"{raw_subject!r} is not a valid Claim ID, kind/id#field slot, or Subject ref.",
                repair="Pass CLM-..., kind/id#field, or kind/id.",
                field_path=field_path,
            )
        if kind not in self.vocabulary.kinds:
            raise _refuse(
                "cruxible.repin.target_not_found",
                f"No accepted Subject kind is named {kind!r}.",
                candidates=nearest(kind, self.vocabulary.kinds),
                repair="Use one of the listed Subject kinds; orient lists every kind.",
                field_path=field_path,
            )
        with self.instance.bind_accepted_projection(self.head) as projection:
            view = IdentityView(
                projection.typed.connection,
                key_reader=tree_key_reader(self.head_tree),
            )
            resolution = view.resolve(kind, subject_id)
        if resolution.ambiguous:
            raise _refuse(
                "cruxible.repin.target_ambiguous",
                f"{raw_subject!r} matches {len(resolution.candidates)} Subjects.",
                candidates=resolution.candidates,
                repair="Name one of the listed Subjects as kind/id.",
                field_path=field_path,
            )
        if resolution.path is None or resolution.path not in self.head_tree:
            raise _refuse(
                "cruxible.repin.target_not_found",
                f"Subject {raw_subject!r} does not exist at the accepted head.",
                repair="Check the Subject reference with get or orient.",
                field_path=field_path,
            )
        resolved_kind, _resolved_id = subject_kind_of(resolution.path)
        return resolved_kind, resolution.path

    def _resolve_field(self, kind: str, name: str, *, field_path: str) -> PredicateInfo:
        descriptor = self.vocabulary.descriptor(name)
        if descriptor is not None:
            return descriptor
        applicable = {kind: {info.predicate: info for info in self.vocabulary.predicates_of(kind)}}
        found = resolve_field_in(name, applicable)
        if len(found) == 1:
            return self.vocabulary.predicates[found[0]]
        if found:
            raise _refuse(
                "cruxible.repin.target_ambiguous",
                f"{name!r} names more than one field of {kind}.",
                candidates=found,
                repair="Name the predicate in full.",
                field_path=field_path,
            )
        shown = [self.vocabulary.field_name(info, (kind,)) for info in applicable[kind].values()]
        raise _refuse(
            "cruxible.repin.target_not_found",
            f"{kind} has no field {name!r}.",
            candidates=nearest(name, (*shown, *applicable[kind])),
            repair=f"Use a field of {kind}.",
            field_path=field_path,
        )

    def _live_claims_for_slot(self, subject_path: str, predicate: str) -> list[str]:
        with self.instance.bind_accepted_projection(self.head) as projection:
            rows = projection.typed.connection.execute(
                "SELECT identity FROM claims INDEXED BY claims_by_subject_predicate "
                "WHERE subject_path = ? AND predicate = ? AND lifecycle = 'live' "
                "ORDER BY identity",
                (subject_path, predicate),
            ).fetchall()
        return [_bare_claim_id(str(row[0])) for row in rows]

    def _live_based_on_claims_for_subject(self, subject_path: str) -> list[str]:
        with self.instance.bind_accepted_projection(self.head) as projection:
            rows = projection.typed.connection.execute(
                "SELECT DISTINCT c.identity "
                "FROM claims c INDEXED BY claims_by_subject_predicate "
                "JOIN pins p ON p.source_identity = c.identity "
                "WHERE c.subject_path = ? AND c.lifecycle = 'live' "
                "  AND p.edge_kind = 'required_pin' AND p.pin_role = ? "
                "ORDER BY c.identity",
                (subject_path, BASED_ON_CLAIM_PIN_ROLE),
            ).fetchall()
        return [_bare_claim_id(str(row[0])) for row in rows]

    def _seed_all_stale_from_next(self) -> list[str]:
        """Seed stale based-on Claims from indexed dependency rows or stale_based_on_pins."""

        from cruxible_core.consumers.next.facts import served_stale_based_on_claims

        served = served_stale_based_on_claims(
            self.instance,
            coordinate=self.head,
            door_head=None,
            evaluation_time=self.evaluation_time,
        )
        if served is not None:
            return list(served)

        # Cold fallback when the next worker has not materialized facts yet:
        # read the maintained stale_based_on_pins table directly in O(stale)
        # without joining the healthy pins population.
        seed_set: set[str] = set()
        with self.instance.bind_accepted_projection(self.head) as projection:
            conn = projection.typed.connection
            rows = conn.execute(
                "SELECT DISTINCT source_identity FROM stale_based_on_pins ORDER BY source_identity"
            ).fetchall()
            seed_set.update(_bare_claim_id(str(row[0])) for row in rows)
            # Also include based-on dependents whose pinned target received a contradicting
            # accepted or door attestation (SOURCE_CONTRADICTED even when digest matches).
            contradicted_targets = {
                str(row[0])
                for row in conn.execute(
                    "SELECT DISTINCT claim_identity "
                    "FROM attestations INDEXED BY attestations_contradicting "
                    "WHERE stance = 'contradict'"
                ).fetchall()
            }
            contradicted_targets.update(
                self.instance.claim_attestation_evidence_store().contradicted_claim_identities()
            )
            for target_q in sorted(contradicted_targets):
                for dep_id, _digest in self._reverse_based_on_dependents(target_q):
                    seed_set.add(dep_id)
        return sorted(seed_set, key=lambda item: item.encode("ascii"))

    # -- Rule 1: Classify meaning as well as value ---------------------------------------

    def _check_upstream_health(self, upstream: ClaimArtifact) -> tuple[bool, str | None]:
        """Verify an upstream Claim is live, uncontested, current, and supported."""

        uid = upstream.identity.name
        staged = self._staged_rebinds.get(uid)
        effective_digest = claim_artifact_digest(staged if staged is not None else upstream).tagged
        cache_key = (uid, effective_digest)
        if cache_key in self._upstream_health:
            return self._upstream_health[cache_key]
        result: tuple[bool, str | None]
        if upstream.lifecycle.state != "live" or upstream.retirement is not None:
            result = (False, "upstream_retired")
            self._upstream_health[cache_key] = result
            return result
        if staged is not None and (
            staged.lifecycle.state != "live" or staged.retirement is not None
        ):
            result = (False, "upstream_retired")
            self._upstream_health[cache_key] = result
            return result
        status = self._slot_status(upstream)
        if status != "accepted":
            reason = "upstream_contested" if status == "conflicted" else f"upstream_{status}"
            result = (False, reason)
            self._upstream_health[cache_key] = result
            return result
        evidence = self._evaluate_claim_evidence(upstream, successor=staged)
        if evidence is None:
            result = (False, "upstream_unverified")
            self._upstream_health[cache_key] = result
            return result
        if evidence.current_verdict.verdict != "supported":
            result = (False, f"upstream_verdict_{evidence.current_verdict.verdict}")
            self._upstream_health[cache_key] = result
            return result
        if evidence.current_verdict.currency != "current":
            result = (False, f"upstream_currency_{evidence.current_verdict.currency}")
            self._upstream_health[cache_key] = result
            return result
        if staged is not None:
            if evidence.proposed_verdict is None or (
                evidence.proposed_verdict.verdict != "supported"
                or evidence.proposed_verdict.currency != "current"
            ):
                result = (False, "upstream_rebind_loses_support")
                self._upstream_health[cache_key] = result
                return result
            store = self.read_context.body_store()
            if any(
                not _current_replay_available(self.instance, cap_digest, readers={}, store=store)
                for cap_digest in staged.backing.capture_digests
            ):
                result = (False, "upstream_evidence_unavailable")
                self._upstream_health[cache_key] = result
                return result
            drift_reason = self._citation_drift_reason(staged, rebind_predecessor=upstream)
        else:
            if evidence.replay_unavailable:
                result = (False, "upstream_evidence_unavailable")
                self._upstream_health[cache_key] = result
                return result
            drift_reason = self._citation_drift_reason(upstream)
        if drift_reason is not None:
            result = (False, f"upstream_{drift_reason}")
            self._upstream_health[cache_key] = result
            return result
        if self._has_door_or_threshold_block(upstream):
            result = (False, "upstream_contradicted")
            self._upstream_health[cache_key] = result
            return result
        result = (True, None)
        self._upstream_health[cache_key] = result
        return result

    def _classify_enum_meaning(
        self,
        *,
        hist_claim: ClaimArtifact,
        hist_coord: AcceptedProjectionCoordinate,
        curr_claim: ClaimArtifact,
    ) -> tuple[RepinEdgeClassification, str | None]:
        """Check governed enum member descriptions and ordered-enum rank meaning."""

        curr_ct = self._claim_type(curr_claim.statement.predicate)
        if curr_ct is None:
            return "retired_or_unverified", "current_claim_type_missing"
        if hist_claim.statement.claim_type_digest == curr_claim.statement.claim_type_digest:
            hist_ct = curr_ct
        else:
            loaded_hist_ct = self._historical_claim_type_by_digest(
                hist_claim.statement.claim_type.qualified,
                hist_claim.statement.claim_type_digest,
            )
            if loaded_hist_ct is None:
                return "retired_or_unverified", "historical_claim_type_missing"
            hist_ct = loaded_hist_ct

        # Check shell referent sensitivity changes.
        if hist_ct.referent_sensitivity == "shell" or curr_ct.referent_sensitivity == "shell":
            if (
                hist_claim.backing.referent_context.subject_content_digest
                != curr_claim.backing.referent_context.subject_content_digest
                or hist_claim.backing.referent_context.object_content_digest
                != curr_claim.backing.referent_context.object_content_digest
            ):
                return "value_changed", "shell_referent_changed"

        # Extract enum values to compare against governed enum member definitions.
        val_obj = curr_claim.statement.object
        literal_val: object | None = None
        has_literal = False
        if isinstance(val_obj, LiteralClaimObject):
            literal_val = val_obj.value
            has_literal = True
        elif isinstance(val_obj, NoneClaimObject) and isinstance(val_obj.of, LiteralClaimObject):
            literal_val = val_obj.of.value
            has_literal = True
        if not has_literal:
            return "value_unchanged", None

        return self._compare_enum_field_types(
            hist_field=hist_ct.value,
            curr_field=curr_ct.value,
            hist_owner_ct=hist_ct,
            curr_owner_ct=curr_ct,
            hist_coord=hist_coord,
            value=literal_val,
        )

    def _compare_enum_field_types(
        self,
        *,
        hist_field: FieldType,
        curr_field: FieldType,
        hist_owner_ct: ClaimType,
        curr_owner_ct: ClaimType,
        hist_coord: AcceptedProjectionCoordinate,
        value: object,
    ) -> tuple[RepinEdgeClassification, str | None]:
        if isinstance(hist_field, ListType) and isinstance(curr_field, ListType):
            if not isinstance(value, list):
                return "value_changed", "value_shape_changed"
            for item in value:
                classification, reason = self._compare_enum_field_types(
                    hist_field=hist_field.item,
                    curr_field=curr_field.item,
                    hist_owner_ct=hist_owner_ct,
                    curr_owner_ct=curr_owner_ct,
                    hist_coord=hist_coord,
                    value=item,
                )
                if classification != "value_unchanged":
                    return classification, reason
            return "value_unchanged", None

        hist_is_enum = isinstance(hist_field, EnumType | EnumOfType)
        curr_is_enum = isinstance(curr_field, EnumType | EnumOfType)
        if not hist_is_enum and not curr_is_enum:
            return "value_unchanged", None
        if hist_is_enum != curr_is_enum:
            return "value_changed", "enum_type_changed"

        hist_enum_ct: ClaimType | None
        curr_enum_ct: ClaimType | None
        if isinstance(hist_field, EnumType):
            hist_enum_ct = hist_owner_ct
            hist_enum_type: EnumType | None = hist_field
        else:
            assert isinstance(hist_field, EnumOfType)
            hist_enum_ct = self._claim_type_at(hist_coord.git_oid, hist_field.claim_type)
            hist_enum_type = (
                hist_enum_ct.value
                if hist_enum_ct is not None and isinstance(hist_enum_ct.value, EnumType)
                else None
            )
        if isinstance(curr_field, EnumType):
            curr_enum_ct = curr_owner_ct
            curr_enum_type: EnumType | None = curr_field
        else:
            assert isinstance(curr_field, EnumOfType)
            curr_enum_ct = self._claim_type(curr_field.claim_type)
            curr_enum_type = (
                curr_enum_ct.value
                if curr_enum_ct is not None and isinstance(curr_enum_ct.value, EnumType)
                else None
            )
        if (
            hist_enum_ct is None
            or curr_enum_ct is None
            or hist_enum_type is None
            or curr_enum_type is None
        ):
            return "retired_or_unverified", "historical_enum_definition_missing"

        # 1. Compare governed member description for this exact member.
        member_key = canonical_bytes(value)
        hist_desc = next(
            (
                item.description
                for item in hist_enum_ct.member_descriptions
                if canonical_bytes(item.member) == member_key
            ),
            None,
        )
        curr_desc = next(
            (
                item.description
                for item in curr_enum_ct.member_descriptions
                if canonical_bytes(item.member) == member_key
            ),
            None,
        )
        if hist_desc != curr_desc:
            return "value_changed", "enum_member_meaning_changed"

        # 2. Compare ordered-enum semantics, governed ordinal rank, and relative order.
        if hist_enum_type.ordered != curr_enum_type.ordered:
            return "value_changed", "enum_ordering_changed"
        if hist_enum_type.ordered and curr_enum_type.ordered:
            hist_members = [canonical_bytes(m) for m in hist_enum_type.members]
            curr_members = [canonical_bytes(m) for m in curr_enum_type.members]
            if member_key not in hist_members or member_key not in curr_members:
                return "value_changed", "enum_member_changed"
            hist_pos = hist_members.index(member_key)
            curr_pos = curr_members.index(member_key)
            shared = set(hist_members) & set(curr_members)
            hist_before = {m for m in hist_members[:hist_pos] if m in shared}
            curr_before = {m for m in curr_members[:curr_pos] if m in shared}
            if (
                hist_pos != curr_pos
                or hist_before != curr_before
                or set(hist_members[:hist_pos]) != set(curr_members[:curr_pos])
            ):
                return "value_changed", "enum_member_order_changed"

        return "value_unchanged", None

    def _classify_edge(
        self,
        *,
        upstream_id: str,
        used_digest: str,
        propagated: bool = False,
    ) -> RepinEdgeReport:
        """Classify one based-on edge (Rule 1)."""

        upstream = self._claim(upstream_id)
        if upstream is None:
            return RepinEdgeReport(
                upstream_claim=upstream_id,
                used_artifact_digest=used_digest,
                current_artifact_digest=None,
                classification="retired_or_unverified",
                reason="upstream_not_found",
                stale=True,
                propagated=propagated,
            )
        current_digest = claim_artifact_digest(upstream).tagged
        staged_rebind = self._staged_rebinds.get(upstream_id)
        effective_propagated = propagated or (staged_rebind is not None)
        effective_digest = (
            claim_artifact_digest(staged_rebind).tagged
            if staged_rebind is not None
            else current_digest
        )
        if upstream.lifecycle.state != "live" or upstream.retirement is not None:
            return RepinEdgeReport(
                upstream_claim=upstream_id,
                used_artifact_digest=used_digest,
                current_artifact_digest=effective_digest,
                classification="retired_or_unverified",
                reason="upstream_retired",
                stale=True,
                propagated=effective_propagated,
            )

        healthy, health_reason = self._check_upstream_health(upstream)
        if not healthy:
            return RepinEdgeReport(
                upstream_claim=upstream_id,
                used_artifact_digest=used_digest,
                current_artifact_digest=effective_digest,
                classification="retired_or_unverified",
                reason=health_reason,
                stale=True,
                propagated=effective_propagated,
            )

        if used_digest == current_digest:
            # Pin matches accepted head digest; stale when upstream repins or
            # performs a citation-only rebind in this same write.
            return RepinEdgeReport(
                upstream_claim=upstream_id,
                used_artifact_digest=used_digest,
                current_artifact_digest=effective_digest,
                classification="value_unchanged",
                reason=(
                    "propagated_rebind"
                    if staged_rebind is not None
                    else ("propagated_repin" if propagated else None)
                ),
                stale=effective_propagated,
                propagated=effective_propagated,
            )

        historical = self._historical_claim_version(upstream.identity.qualified, used_digest)
        if historical is None:
            return RepinEdgeReport(
                upstream_claim=upstream_id,
                used_artifact_digest=used_digest,
                current_artifact_digest=current_digest,
                classification="retired_or_unverified",
                reason="historical_proof_missing",
                stale=True,
                propagated=propagated,
            )
        hist_claim, hist_coord = historical
        h_stmt = hist_claim.statement
        c_stmt = upstream.statement
        if h_stmt.subject != c_stmt.subject or h_stmt.predicate != c_stmt.predicate:
            return RepinEdgeReport(
                upstream_claim=upstream_id,
                used_artifact_digest=used_digest,
                current_artifact_digest=current_digest,
                classification="value_changed",
                reason="statement_identity_changed",
                stale=True,
                propagated=propagated,
            )
        if canonical_bytes(h_stmt.object.model_dump(mode="json")) != canonical_bytes(
            c_stmt.object.model_dump(mode="json")
        ):
            return RepinEdgeReport(
                upstream_claim=upstream_id,
                used_artifact_digest=used_digest,
                current_artifact_digest=current_digest,
                classification="value_changed",
                reason="canonical_value_changed",
                stale=True,
                propagated=propagated,
            )
        if h_stmt.role != c_stmt.role:
            return RepinEdgeReport(
                upstream_claim=upstream_id,
                used_artifact_digest=used_digest,
                current_artifact_digest=current_digest,
                classification="value_changed",
                reason="role_changed",
                stale=True,
                propagated=propagated,
            )
        if h_stmt.qualifier != c_stmt.qualifier:
            return RepinEdgeReport(
                upstream_claim=upstream_id,
                used_artifact_digest=used_digest,
                current_artifact_digest=current_digest,
                classification="value_changed",
                reason="qualifier_changed",
                stale=True,
                propagated=propagated,
            )
        if (
            h_stmt.effective_from != c_stmt.effective_from
            or h_stmt.effective_until != c_stmt.effective_until
        ):
            return RepinEdgeReport(
                upstream_claim=upstream_id,
                used_artifact_digest=used_digest,
                current_artifact_digest=current_digest,
                classification="value_changed",
                reason="effective_interval_changed",
                stale=True,
                propagated=propagated,
            )

        enum_class, enum_reason = self._classify_enum_meaning(
            hist_claim=hist_claim,
            hist_coord=hist_coord,
            curr_claim=upstream,
        )
        return RepinEdgeReport(
            upstream_claim=upstream_id,
            used_artifact_digest=used_digest,
            current_artifact_digest=effective_digest,
            classification=enum_class,
            reason=enum_reason,
            stale=True,
            propagated=effective_propagated,
        )

    # -- Rule 3: Check repinned Claim's own evidence -------------------------------------

    def _check_own_evidence(
        self,
        claim: ClaimArtifact,
        *,
        successor: ClaimArtifact,
    ) -> tuple[RepinBlockedReason, str, str | None] | None:
        """Verify freshness, drift, contention, and support on both current and successor."""

        cid = claim.identity.name
        if cid in self._own_evidence_failure:
            return self._own_evidence_failure[cid]

        short_id = short_claim_id(cid)
        failure: tuple[RepinBlockedReason, str, str | None] | None = None

        ct: ClaimType | None = None
        if claim.lifecycle.state != "live" or claim.retirement is not None:
            failure = ("claim_retired", f"{short_id} is retired and cannot be repinned.", None)
        elif claim.statement.role == "derivation" or claim.backing.procedure_evidence is not None:
            failure = (
                "derivation_unsupported",
                f"{short_id} is a derivation; repin revises only based-on pins, never "
                "derivation inputs.",
                "Run the authorized Procedure to refresh this derivation.",
            )
        else:
            ct = self._claim_type(claim.statement.predicate)
            if ct is None or claim_type_digest(ct).tagged != claim.statement.claim_type_digest:
                failure = (
                    "claim_not_supported",
                    f"{short_id}'s ClaimType is unavailable or does not match the Claim.",
                    f"Inspect {short_id} with get before revising it.",
                )

        if failure is None:
            check = self._evaluate_claim_evidence(claim, successor=successor)
            if check is None or check.proposed_verdict is None:
                failure = (
                    "claim_not_supported",
                    f"{short_id}'s evidence or law record could not be verified.",
                    f"Inspect {short_id} with get before revising it.",
                )
            elif not check.referent_current:
                failure = (
                    "claim_referent_drifted",
                    f"{short_id}'s Subject or object Subject shell changed since backing; "
                    "repin refuses drifted referents.",
                    f"Review and restate {short_id} with set against the current Subject.",
                )
            elif (
                check.current_verdict.verdict in {"stale_evidence", "stale"}
                or check.current_verdict.currency == "stale"
            ):
                failure = (
                    "claim_evidence_stale",
                    f"{short_id}'s own evidence is stale (verdict={check.current_verdict.verdict}, "
                    f"currency={check.current_verdict.currency}); repin never refreshes evidence "
                    "or manufactures re-observations.",
                    f"Re-observe fresh evidence for {short_id} before repinning.",
                )
            elif check.current_verdict.verdict in {"contradicted", "unresolved"}:
                failure = (
                    "claim_contested",
                    f"{short_id} is {check.current_verdict.verdict}; adjudicate contention "
                    "before repinning.",
                    f"Inspect {short_id} with get and resolve the contradiction.",
                )
            elif (
                check.current_verdict.verdict != "supported"
                or check.current_verdict.currency != "current"
            ):
                failure = (
                    "claim_not_supported",
                    f"{short_id} is {check.current_verdict.verdict} "
                    f"(currency={check.current_verdict.currency}); only supported current "
                    "Claims may be repinned.",
                    f"Back {short_id} with admitted current evidence first.",
                )
            else:
                slot_status = self._slot_status(claim)
                required_basis = (
                    set(ct.resolution_policy.required_basis_kinds) if ct is not None else set()
                )
                if slot_status == "conflicted":
                    failure = (
                        "claim_contested",
                        f"{short_id} is conflicted in its slot; resolve contention before "
                        "repinning.",
                        "Resolve the slot conflict by retiring or qualifying contenders first.",
                    )
                elif slot_status != "accepted":
                    failure = (
                        "claim_not_supported",
                        f"{short_id} has resolution status {slot_status!r} (not accepted).",
                        f"Inspect {short_id} with get before revising it.",
                    )
                elif check.replay_unavailable:
                    failure = (
                        "evidence_unavailable",
                        f"{short_id} cites a Capture whose bytes are erased or unavailable; "
                        "repin never silently rebinds.",
                        f"Rebind {short_id} onto fresh evidence with rebind, or retire it.",
                    )
                elif (drift_reason := self._citation_drift_reason(claim)) is not None:
                    if drift_reason == "workspace_observation_stale":
                        failure = (
                            "citation_drifted",
                            self._stale_workspace_observation_reason
                            or (
                                f"{short_id} cites a workspace file whose workspace_observation "
                                "could not be verified as a fresh single-use coverage scan."
                            ),
                            "Run a fresh coverage observation for the required workspace sources "
                            "and retry.",
                        )
                    elif drift_reason == "workspace_citation_unobserved":
                        failure = (
                            "citation_drifted",
                            f"{short_id} cites a workspace file whose current bytes could not be "
                            "established from workspace observation; repin refuses unverified "
                            "workspace citations.",
                            "Run repin from an attached workspace with current source observation, "
                            f"or rebind {short_id}.",
                        )
                    elif drift_reason in {"workspace_citation_drifted", "workspace_citation_gone"}:
                        failure = (
                            "citation_drifted",
                            f"{short_id} has a drifted or missing workspace file citation; repin "
                            "never silently performs a rebind.",
                            f"Review and rebind {short_id}'s drifted workspace citation with "
                            "rebind first.",
                        )
                    elif drift_reason == "unavailable_citation":
                        failure = (
                            "citation_drifted",
                            f"{short_id} cites an unavailable or unreadable Capture envelope; "
                            "repin never silently performs a rebind.",
                            f"Review and rebind {short_id}'s citation with rebind first.",
                        )
                    else:
                        failure = (
                            "citation_drifted",
                            f"{short_id} has a drifted or unavailable snapshot citation; repin "
                            "never silently performs a rebind.",
                            f"Review and rebind {short_id}'s drifted citation with rebind first.",
                        )
                elif self._has_door_or_threshold_block(claim):
                    failure = (
                        "contradicting_evidence",
                        f"{short_id} has active contradicting evidence or an unmet attestation "
                        "threshold; repinning would write an authored successor over it.",
                        f"Inspect and adjudicate contradicting evidence on {short_id} first.",
                    )
                elif (
                    check.proposed_verdict.verdict != "supported"
                    or check.proposed_verdict.currency != "current"
                    or not required_basis.issubset(check.proposed_verdict.basis_kinds)
                ):
                    failure = (
                        "successor_loses_support",
                        f"Repinning {short_id} creates an authored successor that loses "
                        "version-bound attestations or re-observations and would no longer stay "
                        f"supported and current (verdict={check.proposed_verdict.verdict}, "
                        f"currency={check.proposed_verdict.currency}, "
                        f"basis={sorted(check.proposed_verdict.basis_kinds)}).",
                        f"Restate {short_id} with enduring fresh admitted evidence, or re-attest "
                        "after manual revision.",
                    )

        self._own_evidence_failure[cid] = failure
        return failure

    # -- Full closure planning (Rules 1-4) -----------------------------------------------

    def _claim_has_any_stale_based_on(self, claim: ClaimArtifact) -> bool:
        for pin in _based_on_of(claim):
            uid = pin.target.name
            upstream = self._claim(uid)
            if upstream is None or upstream.lifecycle.state != "live":
                return True
            staged = self._staged_rebinds.get(uid)
            effective_digest = claim_artifact_digest(
                staged if staged is not None else upstream
            ).tagged
            if effective_digest != pin.artifact_digest:
                return True
            healthy, _reason = self._check_upstream_health(upstream)
            if not healthy:
                return True
        return False

    def build(self) -> _RepinPlan:
        return self.build_entries(((None, self.request),))

    def _validate_selector_request(self, req: RepinRequest) -> None:
        modes = int(bool(req.targets)) + int(req.all_stale) + int(req.from_upstream is not None)
        if modes == 0:
            raise _refuse(
                "cruxible.repin.selector_required",
                "Specify targets, all_stale=True (--all-unchanged), or from_upstream.",
                repair="Pass one or more TARGETs, --all-unchanged, or --from-upstream REF.",
                field_path="targets",
            )
        if modes > 1:
            raise _refuse(
                "cruxible.repin.selector_conflict",
                "Pass only one of targets, all_stale=True (--all-unchanged), or from_upstream.",
                repair="Choose exactly one selector mode.",
                field_path="targets",
            )
        if req.allow_value_changed and (
            req.all_stale or req.from_upstream is not None or not req.targets
        ):
            raise _refuse(
                "cruxible.repin.value_changed_requires_claim_target",
                "allow_value_changed=True requires explicit unambiguous Claim targets; it "
                "cannot be combined with all_stale or from_upstream.",
                repair="Name the exact Claim ID (CLM-...) or single-Claim kind/id#field slot.",
                field_path="allow_value_changed",
            )

    def _resolve_selector_entry(
        self,
        req: RepinRequest,
        *,
        plan: _RepinPlan,
        change_index: int | None,
        allow_value_changed_claims: set[str],
    ) -> list[str]:
        self._validate_selector_request(req)
        seed_ids: list[str] = []
        if req.all_stale:
            seed_set = set(self._seed_all_stale_from_next())
            for uid in sorted(self._staged_rebinds, key=lambda item: item.encode("ascii")):
                for dep_id, _pinned_digest in self._reverse_based_on_dependents(uid):
                    seed_set.add(dep_id)
            seed_ids = sorted(seed_set, key=lambda item: item.encode("ascii"))
        elif req.from_upstream is not None:
            raw_up = req.from_upstream
            if (slot := parse_claim_slot_ref(raw_up)) is not None:
                kind, s_path = self._resolve_subject_path(slot[0], field_path="from_upstream")
                info = self._resolve_field(kind, slot[1], field_path="from_upstream")
                slot_claims = self._live_claims_for_slot(s_path, info.predicate)
                if not slot_claims:
                    raise _refuse(
                        "cruxible.repin.target_not_found",
                        f"No live Claim exists at {raw_up!r}.",
                        repair="Name a Claim ID (CLM-...) or a live single-Claim slot.",
                        field_path="from_upstream",
                    )
                if len(slot_claims) > 1:
                    raise _refuse(
                        "cruxible.repin.target_ambiguous",
                        f"{raw_up!r} holds {len(slot_claims)} live Claims.",
                        candidates=distinguishing_claim_handles(slot_claims[:10]),
                        repair="Pass one unambiguous Claim ID to --from-upstream.",
                        field_path="from_upstream",
                    )
                upstream_id = slot_claims[0]
            else:
                upstream_id = self._resolve_claim_prefix(
                    raw_up, field_path="from_upstream", allow_retired=True
                )
            plan.upstream_filter_id = upstream_id
            if change_index is not None:
                plan.from_upstreams.append((change_index, upstream_id))
                plan.upstream_filter_by_entry[change_index] = upstream_id
            upstream_claim = self._claim(upstream_id)
            assert upstream_claim is not None
            staged_up = self._staged_rebinds.get(upstream_id)
            current_up_digest = claim_artifact_digest(
                staged_up if staged_up is not None else upstream_claim
            ).tagged
            up_healthy, _up_reason = self._check_upstream_health(upstream_claim)
            dependents = self._reverse_based_on_dependents(upstream_id)
            for dep_id, pinned_digest in dependents:
                if change_index is not None:
                    plan.resolved_claims.append((change_index, dep_id))
                if pinned_digest != current_up_digest or not up_healthy:
                    seed_ids.append(dep_id)
            # If the upstream itself is retired/contested/non-supported and has no
            # dependents, still refuse explicitly instead of answering unchanged.
            if not up_healthy and not seed_ids:
                raise _refuse(
                    "cruxible.repin.retired_or_unverified",
                    f"Upstream {short_claim_id(upstream_id)} is not live and supported "
                    f"({_up_reason}); cannot repin onto it.",
                    repair="Inspect the upstream Claim and retire or restate dependents manually.",
                    field_path="from_upstream",
                )
        else:
            # Explicit targets: Claim IDs, kind/id#field slots, or whole Subject refs.
            for idx, raw_target in enumerate(req.targets):
                fp = f"targets[{idx}]"
                bare = _bare_claim_id(raw_target)
                if CLAIM_FULL_RE.fullmatch(bare) or CLAIM_PREFIX_RE.fullmatch(bare):
                    cid = self._resolve_claim_prefix(raw_target, field_path=fp)
                    plan.explicit_claim_ids.add(cid)
                    if change_index is not None:
                        plan.explicit_origins.setdefault(cid, change_index)
                    if req.allow_value_changed:
                        allow_value_changed_claims.add(cid)
                    if change_index is not None:
                        plan.resolved_claims.append((change_index, cid))
                    seed_ids.append(cid)
                elif (slot := parse_claim_slot_ref(raw_target)) is not None:
                    kind, s_path = self._resolve_subject_path(slot[0], field_path=fp)
                    info = self._resolve_field(kind, slot[1], field_path=fp)
                    slot_claims = self._live_claims_for_slot(s_path, info.predicate)
                    if not slot_claims:
                        raise _refuse(
                            "cruxible.repin.target_not_found",
                            f"No live Claim exists at {raw_target!r}.",
                            repair="Name a live Claim ID or populated slot.",
                            field_path=fp,
                        )
                    if req.allow_value_changed and len(slot_claims) > 1:
                        raise _refuse(
                            "cruxible.repin.value_changed_requires_claim_target",
                            f"Slot {raw_target!r} holds {len(slot_claims)} live Claims; "
                            "allow_value_changed=True requires an unambiguous single Claim.",
                            candidates=distinguishing_claim_handles(slot_claims[:10]),
                            repair=(
                                "Pass the exact Claim ID (CLM-...) with allow_value_changed=True."
                            ),
                            field_path=fp,
                        )
                    if len(slot_claims) == 1 or info.claim_type.cardinality == "one":
                        for cid in slot_claims:
                            plan.explicit_claim_ids.add(cid)
                            if change_index is not None:
                                plan.explicit_origins.setdefault(cid, change_index)
                            if req.allow_value_changed:
                                allow_value_changed_claims.add(cid)
                            if change_index is not None:
                                plan.resolved_claims.append((change_index, cid))
                            seed_ids.append(cid)
                    else:
                        # Many-valued slot in mechanical mode: seed stale based-on Claims,
                        # and record all live based-on Claims for same-write conflict checks.
                        for cid in slot_claims:
                            loaded = self._claim(cid)
                            if loaded is not None:
                                if change_index is not None and _based_on_of(loaded):
                                    plan.resolved_claims.append((change_index, cid))
                                if self._claim_has_any_stale_based_on(loaded):
                                    seed_ids.append(cid)
                else:
                    if req.allow_value_changed:
                        raise _refuse(
                            "cruxible.repin.value_changed_requires_claim_target",
                            f"Target {raw_target!r} expands a whole Subject; "
                            "allow_value_changed=True requires an unambiguous Claim target.",
                            repair="Name the exact Claim ID (CLM-...) or single-Claim "
                            "kind/id#field slot.",
                            field_path=fp,
                        )
                    _kind, s_path = self._resolve_subject_path(raw_target, field_path=fp)
                    plan.strict_whole_subject_refusal = True
                    if change_index is not None:
                        plan.strict_whole_subject_entries.add(change_index)
                    for cid in self._live_based_on_claims_for_subject(s_path):
                        loaded = self._claim(cid)
                        if loaded is not None:
                            if change_index is not None:
                                plan.resolved_claims.append((change_index, cid))
                            if self._claim_has_any_stale_based_on(loaded):
                                seed_ids.append(cid)
        return seed_ids

    def build_entries(
        self,
        entries: Sequence[tuple[int | None, RepinRequest]],
    ) -> _RepinPlan:
        plan = _RepinPlan()
        first_change = entries[0][0] if entries else None

        # Validate workspace observation eagerly when supplied so malformed payloads refuse cleanly.
        if self.request.workspace_observation is not None:
            _obs, obs_invalid = self._parse_workspace_observation()
            if obs_invalid:
                raise WriteRefusalError(
                    "cruxible.repin.workspace_observation_invalid",
                    "workspace_observation is not a valid playbill-next-workspace-observation-v1.",
                    repair_line="Observe the current workspace with the client and retry repin.",
                    field_path="workspace_observation",
                    change=first_change,
                )

        if not admits_revision_74(self.head.compiler):
            raise WriteRefusalError(
                "cruxible.authoring.based_on_requires_compiler_upgrade",
                "Based-on Claim pins require compiler revision 74; this instance is on an "
                "earlier revision.",
                repair_line="Back up the instance, then run `cruxible compiler upgrade`.",
                change=first_change,
            )

        # 1. Resolve seeds across all selectors in one pass while tracking per-entry
        # origins and per-selector allow_value_changed authority.
        seed_ids: list[str] = []
        allow_value_changed_claims: set[str] = set()
        for change_index, entry_req in entries:
            try:
                entry_seeds = self._resolve_selector_entry(
                    entry_req,
                    plan=plan,
                    change_index=change_index,
                    allow_value_changed_claims=allow_value_changed_claims,
                )
            except WriteRefusalError as exc:
                if change_index is not None and exc.change is None:
                    raise WriteRefusalError(
                        exc.error_code,
                        exc.detail,
                        change=change_index,
                        candidates=exc.candidates,
                        repair_line=exc.repair_line,
                        field_path=exc.field_path,
                    ) from exc
                raise
            for cid in entry_seeds:
                seed_ids.append(cid)
                if change_index is not None:
                    prev = plan.claim_origins.get(cid)
                    if prev is None or change_index < prev:
                        plan.claim_origins[cid] = change_index
                    plan.entry_seeds.setdefault(change_index, set()).add(cid)

        # Deduplicate seeds in canonical order, keeping explicit targets that are
        # derivation/retired so they get explicit blocked reports, and dropping
        # already-current non-stale seeds.
        active_seeds: list[str] = []
        seen_seeds: set[str] = set()
        for cid in sorted(set(seed_ids), key=lambda item: item.encode("ascii")):
            loaded = self._claim(cid)
            if loaded is None:
                if cid in plan.explicit_claim_ids:
                    active_seeds.append(cid)
                    seen_seeds.add(cid)
                continue
            if loaded.statement.role == "derivation" or loaded.backing.procedure_evidence:
                if cid in plan.explicit_claim_ids:
                    active_seeds.append(cid)
                    seen_seeds.add(cid)
                continue
            if self._claim_has_any_stale_based_on(loaded):
                active_seeds.append(cid)
                seen_seeds.add(cid)

        if not active_seeds:
            return plan

        # 2. Traverse indexed reverse based-on edges (Rule 4) to discover the complete
        # atomic closure (including grandchildren and deduplicated diamonds).
        closure_nodes: set[str] = set(active_seeds)
        queue: deque[str] = deque(active_seeds)
        while queue:
            current_id = queue.popleft()
            current_origin = plan.claim_origins.get(current_id)
            current_claim = self._claim(current_id)
            if (
                current_claim is None
                or current_claim.lifecycle.state != "live"
                or current_claim.statement.role == "derivation"
            ):
                continue
            for dep_id, _pinned_digest in self._reverse_based_on_dependents(current_id):
                if current_origin is not None:
                    prev_dep = plan.claim_origins.get(dep_id)
                    if prev_dep is None or current_origin < prev_dep:
                        plan.claim_origins[dep_id] = current_origin
                if dep_id not in closure_nodes:
                    closure_nodes.add(dep_id)
                    if len(closure_nodes) > _MAX_CLOSURE_VISIT:
                        raise WriteRefusalError(
                            "cruxible.repin.batch_limit_exceeded",
                            f"The affected reverse based-on closure exceeds {MAX_REPIN_CHANGES} "
                            "atomic Claim revisions.",
                            repair_line="Repin a smaller subset with explicit targets or "
                            "--from-upstream.",
                            change=current_origin,
                        )
                    queue.append(dep_id)

        # 3. Build intra-closure dependency graph and detect cycles via Kahn's sort.
        deps: dict[str, set[str]] = {cid: set() for cid in closure_nodes}
        children: dict[str, list[str]] = {cid: [] for cid in closure_nodes}
        for cid in sorted(closure_nodes, key=lambda item: item.encode("ascii")):
            loaded = self._claim(cid)
            if loaded is None:
                continue
            for pin in _based_on_of(loaded):
                parent_id = pin.target.name
                if parent_id in closure_nodes:
                    if parent_id == cid:
                        raise _refuse(
                            "cruxible.repin.based_on_cycle",
                            f"Claim {short_claim_id(cid)} rests on itself in a based-on cycle.",
                            candidates=(short_claim_id(cid),),
                            repair="Revise the Claim to drop its self-referencing based-on pin.",
                        )
                    if parent_id not in deps[cid]:
                        deps[cid].add(parent_id)
                        children[parent_id].append(cid)

        in_degree = {cid: len(parents) for cid, parents in deps.items()}
        ready = [cid for cid, deg in in_degree.items() if deg == 0]
        heapq.heapify(ready)
        topo_order: list[str] = []
        while ready:
            cid = heapq.heappop(ready)
            topo_order.append(cid)
            for child in children[cid]:
                in_degree[child] -= 1
                if in_degree[child] == 0:
                    heapq.heappush(ready, child)

        if len(topo_order) != len(closure_nodes):
            cyclic = sorted(
                closure_nodes - set(topo_order),
                key=lambda item: item.encode("ascii"),
            )
            short_cyclic = tuple(short_claim_id(cid) for cid in cyclic)
            raise _refuse(
                "cruxible.repin.based_on_cycle",
                "Based-on cycle detected across Claims: "
                + ", ".join(short_cyclic[:_MAX_CANDIDATES]),
                candidates=short_cyclic[:_MAX_CANDIDATES],
                repair="Break the based-on cycle by revising one Claim to drop its based-on pin.",
            )

        # 4. Evaluate every node in topological order (parents before children).
        seed_set = set(active_seeds)
        for cid in topo_order:
            claim = self._claim(cid)
            if claim is None or claim.lifecycle.state != "live" or claim.retirement is not None:
                plan.blocked[cid] = RepinBlockedClaim(
                    claim=cid,
                    reason="claim_retired",
                    message=f"{short_claim_id(cid)} is absent or retired and cannot be repinned.",
                    repair="Omit retired Claims or author a new Claim lineage.",
                )
                continue

            subject, field_name, predicate = self._claim_display(claim)
            if claim.statement.role == "derivation" or claim.backing.procedure_evidence is not None:
                plan.blocked[cid] = RepinBlockedClaim(
                    claim=cid,
                    subject=subject,
                    field=field_name,
                    predicate=predicate,
                    reason="derivation_unsupported",
                    message=f"{short_claim_id(cid)} is a derivation; repin revises only "
                    "based-on pins, never derivation inputs.",
                    repair="Run the authorized Procedure to refresh this derivation.",
                )
                continue

            pins = _based_on_of(claim)
            edges: list[RepinEdgeReport] = []
            blocked_by_claims: list[str] = []
            has_retired_or_unverified = False
            has_disallowed_value_changed = False
            has_update_needed = False
            propagated_from_parent = cid not in seed_set

            for pin in pins:
                u_id = pin.target.name
                if u_id in plan.blocked:
                    blocked_by_claims.append(u_id)
                    u_claim = self._claim(u_id)
                    u_curr_digest = (
                        None if u_claim is None else claim_artifact_digest(u_claim).tagged
                    )
                    u_block = plan.blocked[u_id]
                    edge_class: RepinEdgeClassification = (
                        u_block.classification
                        if u_block.classification is not None
                        else "retired_or_unverified"
                    )
                    edges.append(
                        RepinEdgeReport(
                            upstream_claim=u_id,
                            used_artifact_digest=pin.artifact_digest,
                            current_artifact_digest=u_curr_digest,
                            classification=edge_class,
                            reason=f"upstream_blocked:{u_block.reason}",
                            stale=True,
                            propagated=True,
                        )
                    )
                    continue

                is_parent_repinning = u_id in plan.eligible or u_id in self._staged_rebinds
                edge = self._classify_edge(
                    upstream_id=u_id,
                    used_digest=pin.artifact_digest,
                    propagated=is_parent_repinning,
                )
                edges.append(edge)
                if edge.classification == "retired_or_unverified":
                    has_retired_or_unverified = True
                elif edge.classification == "value_changed":
                    if cid not in allow_value_changed_claims:
                        has_disallowed_value_changed = True
                    else:
                        has_update_needed = True
                elif edge.stale or is_parent_repinning:
                    has_update_needed = True

            # Rule 2: if ANY required edge on this downstream Claim is blocked,
            # leave this Claim completely untouched.
            if blocked_by_claims or has_retired_or_unverified or has_disallowed_value_changed:
                if has_retired_or_unverified:
                    reason: RepinBlockedReason = "retired_or_unverified"
                    classification: RepinEdgeClassification | None = "retired_or_unverified"
                    bad_edges = [e for e in edges if e.classification == "retired_or_unverified"]
                    names = ", ".join(
                        f"{short_claim_id(e.upstream_claim)} ({e.reason or 'unverified'})"
                        for e in bad_edges[:4]
                    )
                    message = (
                        f"{short_claim_id(cid)} rests on retired, contested, non-supported, or "
                        f"historically unverified upstream(s): {names}."
                    )
                    repair = (
                        f"Inspect the upstream Claim(s), then revise or retire "
                        f"{short_claim_id(cid)} manually."
                    )
                elif has_disallowed_value_changed:
                    reason = "value_changed"
                    classification = "value_changed"
                    bad_edges = [e for e in edges if e.classification == "value_changed"]
                    names = ", ".join(
                        f"{short_claim_id(e.upstream_claim)} ({e.reason or 'changed'})"
                        for e in bad_edges[:4]
                    )
                    message = (
                        f"{short_claim_id(cid)} rests on upstream Claim(s) with semantic or value "
                        f"changes: {names}."
                    )
                    repair = (
                        "Review the upstream change, then repin explicitly: "
                        + _render_repin_allow_value_changed(self.request.surface, cid)
                    )
                else:
                    reason = "upstream_blocked"
                    # Propagate the most severe upstream classification if available.
                    upstream_classes = [plan.blocked[u].classification for u in blocked_by_claims]
                    if "retired_or_unverified" in upstream_classes:
                        classification = "retired_or_unverified"
                    elif "value_changed" in upstream_classes:
                        classification = "value_changed"
                    else:
                        classification = None
                    names = ", ".join(short_claim_id(u) for u in blocked_by_claims[:4])
                    message = (
                        f"{short_claim_id(cid)} rests on blocked upstream Claim(s) in this "
                        f"closure ({names}); left untouched."
                    )
                    repair = (
                        f"Resolve blocked upstream(s) ({names}) before repinning "
                        f"{short_claim_id(cid)}."
                    )
                plan.blocked[cid] = RepinBlockedClaim(
                    claim=cid,
                    subject=subject,
                    field=field_name,
                    predicate=predicate,
                    reason=reason,
                    classification=classification,
                    message=message,
                    edges=tuple(e for e in edges if e.stale),
                    blocked_by_claims=tuple(sorted(set(blocked_by_claims))),
                    repair=repair,
                )
                continue

            if not has_update_needed:
                # Non-seed node whose parents did not move and whose own pins are current.
                continue

            new_based_on = tuple(
                sorted(
                    {pin.target.name for pin in pins},
                    key=lambda item: item.encode("ascii"),
                )
            )
            replacement_pins: list[ArtifactPin] = []
            for u_id in new_based_on:
                u_claim = self._claim(u_id)
                assert u_claim is not None
                u_target_digest = (
                    plan.eligible[u_id].after_digest
                    if u_id in plan.eligible
                    else (
                        claim_artifact_digest(self._staged_rebinds[u_id]).tagged
                        if u_id in self._staged_rebinds
                        else claim_artifact_digest(u_claim).tagged
                    )
                )
                replacement_pins.append(
                    ArtifactPin(
                        role=BASED_ON_CLAIM_PIN_ROLE,
                        target=u_claim.identity,
                        artifact_digest=u_target_digest,
                    )
                )
            successor_claim = build_inherited_backing_successor(claim, tuple(replacement_pins))
            successor_digest = claim_artifact_digest(successor_claim).tagged

            # Rule 3: Check this Claim's own evidence (freshness, drift, contention,
            # support, and version-bound attestation / re-observation loss on the
            # actual lowered successor) BEFORE allowing it to repin or serve as an
            # intermediate in a chain.
            own_failure = self._check_own_evidence(claim, successor=successor_claim)
            if own_failure is not None:
                own_reason, own_msg, own_repair = own_failure
                plan.blocked[cid] = RepinBlockedClaim(
                    claim=cid,
                    subject=subject,
                    field=field_name,
                    predicate=predicate,
                    reason=own_reason,
                    classification=None,
                    message=own_msg,
                    edges=tuple(e for e in edges if e.stale),
                    repair=own_repair,
                )
                continue

            if len(plan.eligible) >= MAX_REPIN_CHANGES:
                raise _refuse(
                    "cruxible.repin.batch_limit_exceeded",
                    f"This repin closure requires more than {MAX_REPIN_CHANGES} atomic Claim "
                    "revisions, exceeding the atomic write limit.",
                    repair="Repin a smaller subset with explicit targets or --from-upstream.",
                )

            slot_live = self._slot_live(
                claim.statement.subject.artifact_path,
                claim.statement.predicate,
                claim.statement.qualifier,
            )
            edge_by_upstream = {edge.upstream_claim: edge for edge in edges}
            upstream_slots: list[tuple[str, str, str, str | None, tuple[str, ...]]] = []
            expected_pins: list[InheritedBackingPin] = []
            for u_id in new_based_on:
                u_claim = self._claim(u_id)
                if u_claim is not None:
                    u_stmt = u_claim.statement
                    upstream_slots.append(
                        (
                            u_id,
                            u_stmt.subject.artifact_path,
                            u_stmt.predicate,
                            u_stmt.qualifier,
                            self._slot_live(
                                u_stmt.subject.artifact_path,
                                u_stmt.predicate,
                                u_stmt.qualifier,
                            ),
                        )
                    )
                    u_target_digest = (
                        plan.eligible[u_id].after_digest
                        if u_id in plan.eligible
                        else (
                            claim_artifact_digest(self._staged_rebinds[u_id]).tagged
                            if u_id in self._staged_rebinds
                            else claim_artifact_digest(u_claim).tagged
                        )
                    )
                    edge_report = edge_by_upstream.get(u_id)
                    pin_classification: Literal["value_unchanged", "value_changed"] = (
                        "value_changed"
                        if edge_report is not None and edge_report.classification == "value_changed"
                        else "value_unchanged"
                    )
                    expected_pins.append(
                        InheritedBackingPin(
                            claim_id=u_id,
                            artifact_digest=u_target_digest,
                            classification=pin_classification,
                        )
                    )
            plan.eligible[cid] = _PlannedRepin(
                claim_id=cid,
                claim=claim,
                subject=subject,
                field=field_name,
                predicate=predicate,
                before_digest=claim_artifact_digest(claim).tagged,
                after_digest=successor_digest,
                based_on=new_based_on,
                repinned_edges=tuple(e for e in edges if e.stale),
                propagated=propagated_from_parent,
                slot_live_claims=slot_live,
                upstream_slots=tuple(upstream_slots),
                expected_upstream_pins=tuple(expected_pins),
            )

        return plan


_ACTIVE_REPIN_PLANNER: contextvars.ContextVar[_RepinPlanner | None] = contextvars.ContextVar(
    "cruxible_active_repin_planner", default=None
)
_REPIN_WORKSPACE_OBSERVATION: contextvars.ContextVar[
    tuple[dict[str, Any] | None, str | None, str | None, str | None]
] = contextvars.ContextVar("cruxible_repin_workspace_observation", default=(None, None, None, None))


def observation_receipt_from_payload(workspace_observation: Mapping[str, Any] | None) -> str | None:
    """Extract the server-issued coverage observation receipt token from a payload, if present."""

    if not isinstance(workspace_observation, Mapping):
        return None
    token = workspace_observation.get("observation_receipt")
    return token if isinstance(token, str) and token else None


@contextmanager
def _active_repin_planner(planner: _RepinPlanner) -> Iterator[None]:
    token = _ACTIVE_REPIN_PLANNER.set(planner)
    try:
        yield
    finally:
        _ACTIVE_REPIN_PLANNER.reset(token)


@contextmanager
def active_repin_workspace_observation(
    workspace_observation: dict[str, Any] | None,
    *,
    proposal_id: str | None = None,
    allow_same_request_token: str | None = None,
    request_id: str | None = None,
) -> Iterator[None]:
    """Bind a caller-supplied workspace observation across repin recompilation lowering."""

    token = _REPIN_WORKSPACE_OBSERVATION.set(
        (workspace_observation, proposal_id, allow_same_request_token, request_id)
    )
    try:
        yield
    finally:
        _REPIN_WORKSPACE_OBSERVATION.reset(token)


def validate_inherited_backing_lowering(
    instance: PlaybillInstance,
    *,
    base: AcceptedProjectionCoordinate,
    candidate_base_tree: Mapping[str, bytes],
    predecessor: ClaimArtifact,
    successor: ClaimArtifact,
    expected_upstream_pins: tuple[InheritedBackingPin, ...],
    evaluation_time: datetime | None = None,
    staged_changed_paths: Iterable[str] | None = None,
) -> tuple[str, str, str, str, str] | None:
    """Enforce full repin classification and eligibility checks during generic lowering.

    Returns ``(code, element, message, repair_kind, repair_description)`` on refusal,
    or ``None`` when every upstream edge and own-evidence check passes.
    """

    prev_pins = {pin.target.name: pin.artifact_digest for pin in _based_on_of(predecessor)}
    if not prev_pins:
        return (
            "cruxible.authoring.repin_targets_changed",
            "based_on",
            "A backing-preserving repin requires a predecessor with at least one based-on pin.",
            "replace_based_on",
            "Use set instead of repin on Claims without based-on pins.",
        )
    supplied_ids = {item.claim_id for item in expected_upstream_pins}
    if supplied_ids != set(prev_pins):
        return (
            "cruxible.authoring.repin_targets_changed",
            "based_on",
            "A backing-preserving repin must preserve the predecessor's exact based-on "
            "target Claim identities (no added, dropped, or swapped targets).",
            "replace_based_on",
            "Bind every based-on target Claim currently pinned by the predecessor.",
        )

    active = _ACTIVE_REPIN_PLANNER.get()
    if active is not None and active.instance is instance and active.head.git_oid == base.git_oid:
        planner = active
    else:
        bound_obs, bound_proposal_id, bound_same_req, bound_request_id = (
            _REPIN_WORKSPACE_OBSERVATION.get()
        )
        planner = _RepinPlanner(
            instance,
            head=base,
            read_at=base,
            evaluation_time=evaluation_time if evaluation_time is not None else utc_now(),
            request=RepinRequest(
                all_stale=True,
                because="Validate inherited-backing repin lowering.",
                workspace_observation=bound_obs,
            ),
            proposal_id=bound_proposal_id,
            allow_same_request_token=bound_same_req,
            request_id=bound_request_id,
            staged_source_tree=candidate_base_tree,
            staged_changed_paths=staged_changed_paths,
        )
    if planner._staged_source_tree is None:
        planner._staged_source_tree = candidate_base_tree
        if staged_changed_paths is not None:
            planner._staged_changed_paths = tuple(staged_changed_paths)
            planner._staged_attachments_by_claim = None

    for expected_pin in expected_upstream_pins:
        u_id = expected_pin.claim_id
        prev_digest = prev_pins[u_id]
        u_path = claim_path(u_id)
        head_raw = planner.head_tree.get(u_path)
        staged_raw = candidate_base_tree.get(u_path)
        propagated = staged_raw is not None and head_raw != staged_raw
        is_staged_rebind = False
        head_claim_parsed: ClaimArtifact | None = None
        staged_claim_parsed: ClaimArtifact | None = None
        if propagated:
            if head_raw is None or staged_raw is None:
                return (
                    "cruxible.repin.retired_or_unverified",
                    "source.expected_upstream_pins",
                    f"Upstream Claim {short_claim_id(u_id)} is not live at the accepted base.",
                    "inspect_upstream",
                    "Repin only against live accepted upstream Claims.",
                )
            head_claim_parsed = parse_claim(head_raw, path=u_path)
            staged_claim_parsed = parse_claim(staged_raw, path=u_path)
            if (
                staged_claim_parsed.lifecycle.state != "live"
                or staged_claim_parsed.retirement is not None
            ):
                return (
                    "cruxible.repin.retired_or_unverified",
                    "source.expected_upstream_pins",
                    f"Staged upstream Claim {short_claim_id(u_id)} is retired.",
                    "inspect_upstream",
                    "Cannot repin onto a retired upstream Claim.",
                )
            non_based_on_head = tuple(
                p for p in head_claim_parsed.pins if p.role != BASED_ON_CLAIM_PIN_ROLE
            )
            non_based_on_staged = tuple(
                p for p in staged_claim_parsed.pins if p.role != BASED_ON_CLAIM_PIN_ROLE
            )
            if (
                staged_claim_parsed.statement != head_claim_parsed.statement
                or staged_claim_parsed.backing != head_claim_parsed.backing
                or staged_claim_parsed.lifecycle.predecessor_digest
                != claim_artifact_digest(head_claim_parsed).tagged
                or non_based_on_staged != non_based_on_head
            ):
                from cruxible_client.contracts.captures import capture_contract_path

                rebind_cc_paths = frozenset(
                    capture_contract_path(p.target.name)
                    for p in staged_claim_parsed.pins
                    if p.role == "capture-contract"
                )
                rebind_ok, _rebind_msg = _check_staged_citation_only_rebind(
                    instance,
                    base=base,
                    candidate_base_tree=candidate_base_tree,
                    head_claim=head_claim_parsed,
                    staged_claim=staged_claim_parsed,
                    store=planner.read_context.body_store(),
                    staged_paths=rebind_cc_paths,
                )
                if not rebind_ok:
                    return (
                        "cruxible.repin.retired_or_unverified",
                        "source.expected_upstream_pins",
                        f"Staged upstream Claim {short_claim_id(u_id)} was revised outside "
                        "inherited-backing repin or citation-only rebind; accept the upstream "
                        "revision first before repinning dependents onto it.",
                        "inspect_upstream",
                        "Accept the upstream Claim revision first, then run repin against the "
                        "accepted head.",
                    )
                is_staged_rebind = True
                planner._staged_rebinds[u_id] = staged_claim_parsed
                if planner._staged_source_tree is None:
                    planner._staged_source_tree = candidate_base_tree
                    if staged_changed_paths is not None:
                        planner._staged_changed_paths = tuple(staged_changed_paths)
                        planner._staged_attachments_by_claim = None

        edge = planner._classify_edge(
            upstream_id=u_id,
            used_digest=prev_digest,
            propagated=propagated,
        )
        if edge.classification == "retired_or_unverified":
            if planner._stale_workspace_observation_reason is not None:
                return (
                    "cruxible.repin.workspace_observation_stale",
                    "workspace_observation",
                    planner._stale_workspace_observation_reason,
                    "observe_workspace",
                    "Run a fresh coverage observation for the required workspace sources "
                    "and retry.",
                )
            return (
                "cruxible.repin.retired_or_unverified",
                "source.expected_upstream_pins",
                f"Upstream Claim {short_claim_id(u_id)} is retired, contested, non-supported, "
                f"or historically unverified ({edge.reason or 'unverified'}).",
                "inspect_upstream",
                "Inspect the upstream Claim, then revise or retire the dependent manually.",
            )

        effective_class: Literal["value_unchanged", "value_changed"] = (
            "value_changed" if edge.classification == "value_changed" else "value_unchanged"
        )
        if propagated and not is_staged_rebind:
            assert head_claim_parsed is not None and staged_claim_parsed is not None
            staged_own_failure = planner._check_own_evidence(
                head_claim_parsed, successor=staged_claim_parsed
            )
            if staged_own_failure is not None:
                _s_reason, s_msg, _s_repair = staged_own_failure
                return (
                    "cruxible.repin.retired_or_unverified",
                    "source.expected_upstream_pins",
                    f"Staged upstream Claim {short_claim_id(u_id)} cannot serve as a repin "
                    f"intermediate: {s_msg}",
                    "inspect_upstream",
                    "Resolve the upstream Claim's own evidence or attestation issue first.",
                )

        if effective_class == "value_changed" and expected_pin.classification != "value_changed":
            return (
                "cruxible.repin.value_changed",
                "source.expected_upstream_pins",
                f"Upstream Claim {short_claim_id(u_id)} had a semantic or value change "
                f"({edge.reason or 'changed'}) and requires explicit classification.",
                "replan_repin",
                "Review the upstream change and repin explicitly with allow_value_changed=True.",
            )
        if (
            effective_class == "value_unchanged"
            and expected_pin.classification != "value_unchanged"
        ):
            return (
                "cruxible.authoring.repin_classification_mismatch",
                "source.expected_upstream_pins",
                f"Upstream Claim {short_claim_id(u_id)} classified as value_unchanged, "
                f"not {expected_pin.classification}.",
                "replan_repin",
                "Re-run repin against the current accepted head.",
            )

    own_failure = planner._check_own_evidence(predecessor, successor=successor)
    if own_failure is not None:
        if planner._stale_workspace_observation_reason is not None:
            return (
                "cruxible.repin.workspace_observation_stale",
                "workspace_observation",
                planner._stale_workspace_observation_reason,
                "observe_workspace",
                "Run a fresh coverage observation for the required workspace sources and retry.",
            )
        own_reason, own_msg, own_repair = own_failure
        return (
            f"cruxible.repin.{own_reason}",
            "revises",
            own_msg,
            "replan_repin",
            own_repair or "Inspect the Claim and resolve its evidence issue before repinning.",
        )
    return None


def inherited_backing_members_for_proposal(
    instance: PlaybillInstance,
    proposal: Any,
) -> tuple[ClaimAuthoringPayload, ...]:
    """Return every ``InheritedBackingSource`` member carried by ``proposal``'s origin intent.

    Fails closed with ``ProposalStale`` (``input_unavailable`` / ``origin_cycle``) when a
    proposal names a readmission or authoring origin that cannot be established, so
    missing or corrupt origin evidence can never suppress repin settlement guards.
    """

    from pydantic import ValidationError

    from cruxible_core.authoring.preflight import authoring_intent_id_for_proposal_ref
    from cruxible_core.authoring.store import AuthoringIntentStoreError
    from cruxible_core.service.proposals.recompile import lowering_origin

    origin = lowering_origin(instance, proposal)
    if origin is None or origin.admission.procedure_operation is not None:
        return ()
    intent_id = authoring_intent_id_for_proposal_ref(
        origin.admission.target_ref, actor_id=origin.admission.actor_id
    )
    if intent_id is None:
        return ()
    try:
        intent = AuthoringIntentCoordinator.for_instance(instance).store.get(
            intent_id, actor_id=origin.admission.actor_id
        )
    except (AuthoringIntentStoreError, ValidationError) as exc:
        raise ProposalStale(
            str(proposal.admission.proposal_id),
            reason="input_unavailable",
            detail=(
                f"Authoring origin intent {intent_id} is unavailable: {exc}. "
                "Cannot verify whether this proposal carries inherited-backing repins; "
                "resubmit or replan against the current head."
            ),
        ) from exc
    payload = intent.payload
    if isinstance(payload, ClaimAuthoringPayload):
        return (payload,) if isinstance(payload.source, InheritedBackingSource) else ()
    if isinstance(payload, ChangeSetAuthoringPayload):
        return tuple(
            member
            for member in payload.members
            if isinstance(member, ClaimAuthoringPayload)
            and isinstance(member.source, InheritedBackingSource)
        )
    return ()


def required_workspace_sources_for_inherited_members(
    instance: PlaybillInstance,
    *,
    base: AcceptedProjectionCoordinate,
    inherited_members: Sequence[ClaimAuthoringPayload],
) -> tuple[str, ...]:
    """Return every live workspace source ID cited by ``inherited_members`` or their upstreams."""

    if not inherited_members:
        return ()
    planner = _RepinPlanner(
        instance,
        head=base,
        read_at=base,
        evaluation_time=utc_now(),
        request=RepinRequest(
            all_stale=True,
            because="Collect affected workspace sources for repin settlement.",
        ),
    )
    for member in inherited_members:
        source = member.source
        if not isinstance(source, InheritedBackingSource):
            continue
        if member.revises:
            bare = _bare_claim_id(member.revises)
            if CLAIM_FULL_RE.fullmatch(bare):
                pred = planner._claim(bare)
                if pred is not None:
                    planner.collect_workspace_sources(pred)
                    for pin in _based_on_of(pred):
                        up = planner._claim(pin.target.name)
                        if up is not None:
                            planner.collect_workspace_sources(up)
        for expected_pin in source.expected_upstream_pins:
            up = planner._claim(expected_pin.claim_id)
            if up is not None:
                planner.collect_workspace_sources(up)
    return planner.required_workspace_sources


def validate_repin_settlement_eligibility(
    instance: PlaybillInstance,
    *,
    proposal: Any,
    base: AcceptedProjectionCoordinate,
    candidate_tree: Mapping[str, bytes],
    inherited_members: Sequence[ClaimAuthoringPayload] | None = None,
    evaluation_time: datetime | None = None,
    workspace_observation: dict[str, Any] | None = None,
    allow_same_request_token: str | None = None,
    request_id: str | None = None,
) -> None:
    """Re-verify operational evidence, freshness, and workspace citations for repin settlement.

    Runs on the same-head approval path and inside ``settle_and_activate`` under the
    attestation serialization lock so contradicting door attestations, consequence
    thresholds, freshness expiry, or workspace/snapshot citation drift arriving while
    approval is pending invalidate the plan and refuse settlement even when Git head
    has not moved.
    """

    members = (
        inherited_backing_members_for_proposal(instance, proposal)
        if inherited_members is None
        else tuple(inherited_members)
    )
    if not members:
        return

    proposal_id = str(proposal.admission.proposal_id)
    now = evaluation_time if evaluation_time is not None else utc_now()
    proposal_candidate = getattr(proposal, "candidate", None)
    proposal_changed_paths: tuple[str, ...] | None = (
        tuple(member.path for member in proposal_candidate.members)
        if proposal_candidate is not None
        else None
    )
    planner = _RepinPlanner(
        instance,
        head=base,
        read_at=base,
        evaluation_time=now,
        request=RepinRequest(
            all_stale=True,
            because="Revalidate inherited-backing repin eligibility before settlement.",
            workspace_observation=workspace_observation,
        ),
        proposal_id=proposal_id,
        allow_same_request_token=allow_same_request_token,
        request_id=request_id,
        staged_source_tree=candidate_tree,
        staged_changed_paths=proposal_changed_paths,
    )
    if workspace_observation is not None:
        _obs, obs_invalid = planner._parse_workspace_observation()
        if obs_invalid:
            raise ProposalStale(
                proposal_id,
                reason="cruxible.repin.workspace_observation_invalid",
                detail=(
                    "The supplied workspace_observation payload is not a valid "
                    "playbill-next-workspace-observation-v1 object."
                ),
            )
    needs_workspace_observation = False
    checked_pairs: list[tuple[ClaimArtifact, tuple[InheritedBackingPin, ...]]] = []
    with _active_repin_planner(planner):
        for member in members:
            source = member.source
            if not isinstance(source, InheritedBackingSource):
                continue
            if not member.revises:
                raise ProposalStale(
                    proposal_id,
                    reason="cruxible.repin.inputs_moved",
                    detail="Inherited-backing member is missing its predecessor Claim reference; "
                    "replan repin against the current state.",
                )
            bare = _bare_claim_id(member.revises)
            if CLAIM_FULL_RE.fullmatch(bare):
                predecessor_id = bare
            else:
                try:
                    predecessor_id = planner._resolve_claim_prefix(
                        member.revises, field_path="revises", allow_retired=True
                    )
                except WriteRefusalError as exc:
                    raise ProposalStale(
                        proposal_id,
                        reason="cruxible.repin.inputs_moved",
                        detail=f"Unable to resolve repinned Claim {member.revises!r}: {exc}",
                    ) from exc
            c_path = claim_path(predecessor_id)
            predecessor_raw = planner.head_tree.get(c_path)
            if predecessor_raw is None:
                raise ProposalStale(
                    proposal_id,
                    reason="cruxible.repin.inputs_moved",
                    detail=f"Repinned Claim {short_claim_id(predecessor_id)} is no longer at "
                    "the accepted base; replan repin.",
                )
            predecessor = parse_claim(predecessor_raw, path=c_path)
            if claim_artifact_digest(predecessor).tagged != source.expected_predecessor_digest:
                raise ProposalStale(
                    proposal_id,
                    reason="cruxible.repin.inputs_moved",
                    detail=f"Repinned Claim {short_claim_id(predecessor_id)} moved since "
                    "planning; replan repin.",
                )
            successor_raw = candidate_tree.get(c_path)
            if successor_raw is None:
                raise ProposalStale(
                    proposal_id,
                    reason="cruxible.repin.inputs_moved",
                    detail=f"Candidate tree is missing repinned Claim "
                    f"{short_claim_id(predecessor_id)}; replan repin.",
                )
            successor = parse_claim(successor_raw, path=c_path)
            checked_pairs.append((predecessor, source.expected_upstream_pins))
            refusal = validate_inherited_backing_lowering(
                instance,
                base=base,
                candidate_base_tree=candidate_tree,
                predecessor=predecessor,
                successor=successor,
                expected_upstream_pins=source.expected_upstream_pins,
                evaluation_time=now,
                staged_changed_paths=proposal_changed_paths,
            )
            if refusal is not None:
                code, _element, message, _repair_kind, _repair_description = refusal
                if code == "cruxible.repin.workspace_observation_stale":
                    raise ProposalStale(
                        proposal_id,
                        reason=code,
                        detail=message,
                    )
                unobserved_here = (
                    workspace_observation is None
                    and code
                    in {"cruxible.repin.citation_drifted", "cruxible.repin.retired_or_unverified"}
                    and (
                        predecessor.identity.name in planner._unobserved_workspace_claims
                        or any(
                            pin.claim_id in planner._unobserved_workspace_claims
                            for pin in source.expected_upstream_pins
                        )
                    )
                )
                if unobserved_here:
                    needs_workspace_observation = True
                    continue
                raise ProposalStale(
                    proposal_id,
                    reason=code,
                    detail=f"{message} Replan repin against the current state.",
                )
    if needs_workspace_observation:
        for predecessor, expected_pins in checked_pairs:
            planner.collect_workspace_sources(predecessor)
            for pin in expected_pins:
                staged_up = planner._staged_rebinds.get(pin.claim_id)
                if staged_up is not None:
                    planner.collect_workspace_sources(staged_up, is_staged=True)
                else:
                    up = planner._claim(pin.claim_id)
                    if up is not None:
                        planner.collect_workspace_sources(up)
        raise ProposalStale(
            proposal_id,
            reason="cruxible.repin.workspace_observation_required",
            detail=(
                "Fresh workspace observation is required to verify affected workspace citations "
                "before approving or activating this repin proposal."
            ),
            required_workspace_sources=planner.required_workspace_sources,
        )


# -- Lowering, expectations, summary, and shortening ------------------------------------


class RepinNeedsWorkspaceError(Exception):
    """Raised when a repin inside ``/write`` needs a scoped client workspace observation."""

    def __init__(
        self,
        *,
        refusal: WriteRefusal,
        required_workspace_sources: tuple[str, ...],
    ) -> None:
        self.refusal = refusal
        self.required_workspace_sources = required_workspace_sources
        super().__init__(refusal.message)


def build_repin_member(item: _PlannedRepin, *, because: str) -> ClaimAuthoringPayload:
    """Build the canonical ``ClaimAuthoringPayload`` for one eligible ``_PlannedRepin``."""
    claim = item.claim
    dispositions = tuple(
        AuthoringExistingClaimDisposition(claim_id=other_id, disposition="not_tested")
        for other_id in sorted(
            (other for other in item.slot_live_claims if other != item.claim_id),
            key=lambda val: val.encode("ascii"),
        )
    )
    authored_obj = (
        AuthoringNoneClaimObject(of=claim.statement.object.of)
        if isinstance(claim.statement.object, NoneClaimObject)
        else claim.statement.object
    )
    return ClaimAuthoringPayload(
        statement=AuthoringClaimStatement(
            subject=claim.statement.subject,
            predicate=claim.statement.predicate,
            qualifier=claim.statement.qualifier,
            object=authored_obj,
            role=claim.statement.role,
            effective_from=claim.statement.effective_from,
            effective_until=claim.statement.effective_until,
        ),
        rationale=because,
        source=InheritedBackingSource(
            expected_predecessor_digest=item.before_digest,
            expected_upstream_pins=item.expected_upstream_pins,
        ),
        revises=item.claim_id,
        existing_claim_dispositions=dispositions,
        based_on=item.based_on,
    )


def repin_member_expectations(
    member_obj: ClaimAuthoringPayload,
    planned: _PlannedRepin,
    *,
    position: int,
    planned_at: AcceptedProjectionCoordinate,
) -> list[AuthoringReferenceExpectation | AuthoringSlotExpectation]:
    """Return all reference and slot expectations pinning one repin member at ``position``."""
    public_coord = AcceptedCoordinate.from_internal(planned_at)
    prefix = f"members[{position}]"
    expectations: list[AuthoringReferenceExpectation | AuthoringSlotExpectation] = [
        AuthoringReferenceExpectation(
            payload_path=f"{prefix}.revises",
            artifact_kind="Claim",
            address=planned.claim_id,
            minted_coordinate=public_coord,
        )
    ]
    upstream_slot_by_id = {row[0]: row[1:] for row in planned.upstream_slots}
    for ordinal, upstream_id in enumerate(member_obj.based_on or ()):
        expectations.append(
            AuthoringReferenceExpectation(
                payload_path=f"{prefix}.based_on[{ordinal}]",
                artifact_kind="Claim",
                address=upstream_id,
                minted_coordinate=public_coord,
            )
        )
        u_slot = upstream_slot_by_id.get(upstream_id)
        if u_slot is not None:
            u_subject_path, u_predicate, u_qualifier, u_live = u_slot
            expectations.append(
                AuthoringSlotExpectation(
                    payload_path=f"{prefix}.based_on[{ordinal}].slot",
                    subject_path=u_subject_path,
                    predicate=u_predicate,
                    qualifier=u_qualifier,
                    live_claims=u_live,
                    minted_coordinate=public_coord,
                )
            )
    expectations.append(
        AuthoringReferenceExpectation(
            payload_path=f"{prefix}.statement.predicate",
            artifact_kind="ClaimType",
            address=planned.predicate,
            minted_coordinate=public_coord,
        )
    )
    subject_path_val = planned.claim.statement.subject.artifact_path
    if subject_path_val.startswith("subjects/"):
        expectations.append(
            AuthoringReferenceExpectation(
                payload_path=f"{prefix}.statement.subject",
                artifact_kind="Subject",
                address=_subject_ref_of(subject_path_val),
                minted_coordinate=public_coord,
            )
        )
    elif subject_path_val.startswith("claim-types/"):
        expectations.append(
            AuthoringReferenceExpectation(
                payload_path=f"{prefix}.statement.subject",
                artifact_kind="ClaimType",
                address=subject_path_val.removeprefix("claim-types/").removesuffix(".json"),
                minted_coordinate=public_coord,
            )
        )
    for ordinal, disp in enumerate(member_obj.existing_claim_dispositions):
        expectations.append(
            AuthoringReferenceExpectation(
                payload_path=f"{prefix}.existing_claim_dispositions[{ordinal}].claim_id",
                artifact_kind="Claim",
                address=disp.claim_id,
                minted_coordinate=public_coord,
            )
        )
    expectations.append(
        AuthoringSlotExpectation(
            payload_path=prefix,
            subject_path=subject_path_val,
            predicate=planned.predicate,
            qualifier=planned.claim.statement.qualifier,
            live_claims=planned.slot_live_claims,
            minted_coordinate=public_coord,
        )
    )
    return expectations


def plan_repins_for_write(
    instance: PlaybillInstance,
    *,
    head: AcceptedProjectionCoordinate,
    read_at: AcceptedProjectionCoordinate,
    evaluation_time: datetime,
    entries: Sequence[tuple[int | None, RepinRequest]],
    request_id: str | None = None,
    staged_rebinds: Mapping[str, ClaimArtifact] | None = None,
    staged_source_tree: Mapping[str, bytes] | None = None,
    staged_changed_paths: Iterable[str] | None = None,
) -> tuple[_RepinPlanner, _RepinPlan, tuple[str, ...], WriteRefusal | None]:
    """Run one unified topologically ordered ``_RepinPlanner`` across all ``RepinChange`` items.

    Preserves each selector's ``allow_value_changed`` authority and originating input change
    index, avoids order-dependent chained repin digests, and exposes all resolved targets
    (including fresh Claims) on ``plan.resolved_claims`` for same-write conflict checks.
    """
    base_request = entries[0][1]
    first_change = entries[0][0]
    planner = _RepinPlanner(
        instance,
        head=head,
        read_at=read_at,
        evaluation_time=evaluation_time,
        request=base_request,
        request_id=request_id,
        staged_rebinds=staged_rebinds,
        staged_source_tree=staged_source_tree,
        staged_changed_paths=staged_changed_paths,
    )
    plan = planner.build_entries(entries)
    blocked_items = tuple(plan.blocked.values())

    if planner._stale_workspace_observation_reason is not None:
        raise WriteRefusalError(
            "cruxible.repin.workspace_observation_stale",
            planner._stale_workspace_observation_reason,
            repair_line=(
                "Run a fresh coverage observation for the required workspace sources and retry."
            ),
            change=first_change,
        )

    if base_request.workspace_observation is None and planner.required_workspace_sources:
        for cid in (*plan.eligible, *plan.blocked):
            loaded = planner._claim(cid)
            if loaded is not None:
                planner.collect_workspace_sources(loaded)
                for pin in _based_on_of(loaded):
                    staged_up = planner._staged_rebinds.get(pin.target.name)
                    if staged_up is not None:
                        planner.collect_workspace_sources(staged_up, is_staged=True)
                    else:
                        up = planner._claim(pin.target.name)
                        if up is not None:
                            planner.collect_workspace_sources(up)
        required_sources = planner.required_workspace_sources
        first_blocked = next(
            (item for item in blocked_items if item.reason == "citation_drifted"),
            blocked_items[0] if blocked_items else None,
        )
        ws_change = (
            plan.claim_origins.get(first_blocked.claim, first_change)
            if first_blocked is not None
            else first_change
        )
        ws_refusal = WriteRefusal(
            code=(
                f"cruxible.repin.{first_blocked.reason}"
                if first_blocked is not None
                else "cruxible.repin.citation_drifted"
            ),
            message=(
                first_blocked.message
                if first_blocked is not None
                else (
                    "Fresh workspace observation is required to verify affected workspace "
                    "citations."
                )
            ),
            repair=(
                first_blocked.repair
                if first_blocked is not None
                else (
                    "Supply a scoped workspace_observation covering the required workspace sources."
                )
            ),
            change=ws_change,
        )
        return planner, plan, required_sources, ws_refusal

    blocked_explicit = [
        plan.blocked[cid]
        for cid in sorted(plan.explicit_claim_ids, key=lambda val: val.encode("ascii"))
        if cid in plan.blocked
    ]
    if blocked_explicit:
        first = blocked_explicit[0]
        raise WriteRefusalError(
            f"cruxible.repin.{first.reason}",
            first.message,
            repair_line=first.repair,
            change=plan.explicit_origins.get(
                first.claim, plan.claim_origins.get(first.claim, first_change)
            ),
        )

    for entry_idx in sorted(plan.strict_whole_subject_entries):
        seeds = plan.entry_seeds.get(entry_idx, set())
        if seeds and not any(cid in plan.eligible for cid in seeds):
            blocked_for_entry = [
                plan.blocked[cid]
                for cid in sorted(seeds, key=lambda val: val.encode("ascii"))
                if cid in plan.blocked
            ]
            if blocked_for_entry:
                first = blocked_for_entry[0]
                raise WriteRefusalError(
                    f"cruxible.repin.{first.reason}",
                    first.message,
                    repair_line=first.repair,
                    change=entry_idx,
                )

    for entry_idx, upstream_id in sorted(plan.upstream_filter_by_entry.items()):
        seeds = plan.entry_seeds.get(entry_idx, set())
        if seeds and not any(cid in plan.eligible for cid in seeds):
            upstream_caused = [
                plan.blocked[cid]
                for cid in sorted(seeds, key=lambda val: val.encode("ascii"))
                if cid in plan.blocked
                and any(
                    edge.upstream_claim == upstream_id
                    and edge.classification in {"value_changed", "retired_or_unverified"}
                    for edge in plan.blocked[cid].edges
                )
            ]
            if upstream_caused:
                first = upstream_caused[0]
                raise WriteRefusalError(
                    f"cruxible.repin.{first.reason}",
                    first.message,
                    repair_line=first.repair,
                    change=entry_idx,
                )

    if not plan.eligible and blocked_items:
        if plan.strict_whole_subject_refusal and not plan.strict_whole_subject_entries:
            first = blocked_items[0]
            raise WriteRefusalError(
                f"cruxible.repin.{first.reason}",
                first.message,
                repair_line=first.repair,
                change=plan.claim_origins.get(first.claim, first_change),
            )
        if plan.upstream_filter_id is not None and not plan.upstream_filter_by_entry:
            upstream_caused = [
                item
                for item in blocked_items
                if any(
                    edge.upstream_claim == plan.upstream_filter_id
                    and edge.classification in {"value_changed", "retired_or_unverified"}
                    for edge in item.edges
                )
            ]
            if upstream_caused:
                first = upstream_caused[0]
                raise WriteRefusalError(
                    f"cruxible.repin.{first.reason}",
                    first.message,
                    repair_line=first.repair,
                    change=plan.claim_origins.get(first.claim, first_change),
                )

    if plan.eligible and not _check_inputs_unchanged_since(
        instance, read_at=read_at, head=head, plan=plan
    ):
        raise WriteRefusalError(
            "cruxible.repin.inputs_moved",
            "One or more repin targets or upstreams changed since the coordinate you read at.",
            repair_line="Re-read the stale queue and run repin again against the current head.",
            field_path="at",
            change=first_change,
        )

    return planner, plan, (), None


def plan_repin_for_write(
    instance: PlaybillInstance,
    *,
    head: AcceptedProjectionCoordinate,
    read_at: AcceptedProjectionCoordinate,
    evaluation_time: datetime,
    request: RepinRequest,
    request_id: str | None = None,
    change_index: int | None = None,
) -> tuple[_RepinPlanner, _RepinPlan, tuple[str, ...], WriteRefusal | None]:
    """Run ``_RepinPlanner`` and all Astra Run 4 gates for one ``RepinChange`` inside ``/write``."""
    return plan_repins_for_write(
        instance,
        head=head,
        read_at=read_at,
        evaluation_time=evaluation_time,
        entries=((change_index, request),),
        request_id=request_id,
    )


def _build_repin_change_set(
    plan: _RepinPlan,
    *,
    because: str,
    planned_at: AcceptedProjectionCoordinate,
) -> tuple[
    ChangeSetAuthoringPayload,
    tuple[AuthoringReferenceExpectation | AuthoringSlotExpectation, ...],
    dict[str, str],
]:
    """Lower eligible repins into one canonical ChangeSetAuthoringPayload with pinned inputs."""

    members_by_identity: dict[str, tuple[ClaimAuthoringPayload, _PlannedRepin]] = {}
    for item in plan.eligible.values():
        member = build_repin_member(item, because=because)
        members_by_identity[authoring_member_identity(member)] = (member, item)

    ordered_identities = sorted(members_by_identity, key=lambda val: val.encode("utf-8"))
    members: list[AuthoringChangeSetMember] = [
        members_by_identity[identity][0] for identity in ordered_identities
    ]
    claim_id_of = {
        identity: members_by_identity[identity][1].claim_id for identity in ordered_identities
    }
    # Reuse lowering's canonical same-write topological ordering to double-check acyclicity.
    claim_staging_order(members, range(len(members)), claim_id_of)

    expectations: list[AuthoringReferenceExpectation | AuthoringSlotExpectation] = []
    for position, identity in enumerate(ordered_identities):
        member_obj, planned = members_by_identity[identity]
        expectations.extend(
            repin_member_expectations(
                member_obj,
                planned,
                position=position,
                planned_at=planned_at,
            )
        )

    sorted_expectations = tuple(
        sorted(
            expectations,
            key=lambda item: (
                item.payload_path.encode("utf-8"),
                item.artifact_kind.encode("ascii"),
                item.address.encode("utf-8"),
            ),
        )
    )
    payload = ChangeSetAuthoringPayload(members=tuple(members), rationale=because.strip())
    return payload, sorted_expectations, claim_id_of


def _repin_summary(
    repinned: Sequence[RepinClaimOutcome],
    blocked: Sequence[RepinBlockedClaim],
) -> RepinSummary:
    unchanged = 0
    changed = 0
    unverified = 0
    for item in repinned:
        for edge in item.repinned_edges:
            if edge.classification == "value_unchanged":
                unchanged += 1
            elif edge.classification == "value_changed":
                changed += 1
            else:
                unverified += 1
    for blocked_item in blocked:
        for edge in blocked_item.edges:
            if edge.classification == "value_unchanged":
                unchanged += 1
            elif edge.classification == "value_changed":
                changed += 1
            else:
                unverified += 1
    return RepinSummary(
        repinned=len(repinned),
        blocked=len(blocked),
        value_unchanged=unchanged,
        value_changed=changed,
        retired_or_unverified=unverified,
    )


def _check_inputs_unchanged_since(
    instance: PlaybillInstance,
    *,
    read_at: AcceptedProjectionCoordinate,
    head: AcceptedProjectionCoordinate,
    plan: _RepinPlan,
) -> bool:
    """Return False if any planned Claim, upstream Claim, or ClaimType moved since read_at."""

    if read_at.git_oid == head.git_oid:
        return True
    paths: set[str] = set()
    for item in plan.eligible.values():
        paths.add(claim_path(item.claim_id))
        paths.add(claim_type_path(item.predicate))
        paths.add(item.claim.statement.subject.artifact_path)
        for upstream_id in item.based_on:
            paths.add(claim_path(upstream_id))
    for path in sorted(paths):
        if instance.blob_at(read_at.git_oid, path) != instance.blob_at(head.git_oid, path):
            return False
    return True


def _claim_outcomes(
    plan: _RepinPlan,
    *,
    after_digests: Mapping[str, str] | None = None,
    verdicts: Mapping[str, str] | None = None,
) -> tuple[RepinClaimOutcome, ...]:
    digest_map = dict(after_digests or {})
    verdict_map = dict(verdicts or {})
    return tuple(
        RepinClaimOutcome(
            claim=item.claim_id,
            subject=item.subject,
            field=item.field,
            predicate=item.predicate,
            before_digest=item.before_digest,
            after_digest=digest_map.get(item.claim_id),
            verdict=verdict_map.get(item.claim_id),
            based_on=item.based_on,
            repinned_edges=item.repinned_edges,
            propagated=item.propagated,
        )
        for item in plan.eligible.values()
    )


def _after_digests_from_members(changed_members: Iterable[tuple[str, bytes]]) -> dict[str, str]:
    found: dict[str, str] = {}
    for member_path, raw in changed_members:
        if member_path.startswith("claims/") and member_path.endswith(".json"):
            parsed = parse_claim(raw, path=member_path)
            found[parsed.identity.name] = claim_artifact_digest(parsed).tagged
    return found


def _after_digests_at_coordinate(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    plan: _RepinPlan,
) -> dict[str, str]:
    found: dict[str, str] = {}
    for cid in plan.eligible:
        raw = instance.blob_at(coordinate.git_oid, claim_path(cid))
        if raw is not None:
            found[cid] = claim_artifact_digest(parse_claim(raw, path=claim_path(cid))).tagged
    return found


def _candidate_claim_digests(candidate: CandidateRecord | None) -> dict[str, str]:
    if candidate is None:
        return {}
    found: dict[str, str] = {}
    for member in getattr(candidate, "members", ()):
        path = getattr(member, "path", "")
        if path.startswith("claims/") and path.endswith(".json"):
            cid = path.removeprefix("claims/").removesuffix(".json")
            digest = getattr(member, "artifact_digest", None)
            if isinstance(digest, str):
                found[cid] = digest
    return found


def _shorten_edge(edge: RepinEdgeReport) -> RepinEdgeReport:
    return edge.model_copy(
        update={
            "upstream_claim": short_claim_id(edge.upstream_claim),
        }
    )


def _shorten_repin_outcome(outcome: RepinOutcome) -> RepinOutcome:
    repinned = tuple(
        item.model_copy(
            update={
                "claim": short_claim_id(item.claim),
                "based_on": tuple(short_claim_id(cid) for cid in item.based_on),
                "repinned_edges": tuple(_shorten_edge(e) for e in item.repinned_edges),
            }
        )
        for item in outcome.repinned
    )
    blocked = tuple(
        item.model_copy(
            update={
                "claim": short_claim_id(item.claim),
                "message": short_claim_handles_in_text(item.message),
                "edges": tuple(_shorten_edge(e) for e in item.edges),
                "blocked_by_claims": tuple(short_claim_id(cid) for cid in item.blocked_by_claims),
                "repair": None if item.repair is None else short_claim_handles_in_text(item.repair),
            }
        )
        for item in outcome.blocked
    )
    refusal = outcome.refusal
    if refusal is not None:
        refusal = refusal.model_copy(
            update={
                "message": short_claim_handles_in_text(refusal.message),
                "candidates": tuple(
                    short_claim_id(c) if c.startswith(("CLM-", "Claim:CLM-")) else c
                    for c in refusal.candidates
                ),
                "repair": (
                    None if refusal.repair is None else short_claim_handles_in_text(refusal.repair)
                ),
            }
        )
    return outcome.model_copy(
        update={
            "repinned": repinned,
            "blocked": blocked,
            "closure": tuple(short_claim_id(cid) for cid in outcome.closure),
            "refusal": refusal,
            "hint": None if outcome.hint is None else short_claim_handles_in_text(outcome.hint),
            "next": None if outcome.next is None else short_claim_handles_in_text(outcome.next),
        }
    )


# -- Public service entry point ----------------------------------------------------------


@timed_operation("repin")
@unpositioned_operation
@projection_request
def service_playbill_repin(
    instance: PlaybillInstance,
    *,
    request: RepinRequest,
    caller: WriteCaller,
) -> RepinOutcome:
    """Resolve, classify, check, and atomically repin stale based-on Claims."""

    instance.require_writable()
    require_authoring_principal(instance, caller.actor.actor_id)
    obs_token = observation_receipt_from_payload(request.workspace_observation)
    request_id = secrets.token_hex(8)
    try:
        with (
            preview_guards(request.dry_run),
            read_request(instance) if request.dry_run else nullcontext(),
            instance.capture_verification_request(),
        ):
            outcome = _service_repin(
                instance,
                request=request,
                caller=caller,
                obs_token=obs_token,
                request_id=request_id,
            )
            if request.full_coordinate and outcome.accepted_coordinate is None:
                pinned = resolve_read_coordinate(instance, outcome.coordinate.git_oid)
                outcome = outcome.model_copy(update={"accepted_coordinate": _full(pinned)})
    finally:
        instance.consume_coverage_observation_receipt(obs_token, request_id=request_id)
    if not request.full_ids:
        outcome = _shorten_repin_outcome(outcome)
    return outcome


def _service_repin(
    instance: PlaybillInstance,
    *,
    request: RepinRequest,
    caller: WriteCaller,
    obs_token: str | None = None,
    request_id: str | None = None,
) -> RepinOutcome:
    head = instance.accepted_coordinate()
    evaluation_time = utc_now()
    refused_status: WriteStatus = "would_refuse" if request.dry_run else "refused"
    compact_head = compact_coordinate(instance, head)

    def make_refusal(
        refusal: WriteRefusal,
        *,
        blocked: tuple[RepinBlockedClaim, ...] = (),
        required_workspace_sources: tuple[str, ...] = (),
    ) -> RepinOutcome:
        return RepinOutcome(
            status=refused_status,
            coordinate=compact_head,
            accepted_coordinate=_full(head) if request.full_coordinate else None,
            blocked=blocked,
            summary=_repin_summary((), blocked),
            refusal=refusal,
            required_workspace_sources=required_workspace_sources,
        )

    try:
        read_at = resolve_read_coordinate(instance, request.at) if request.at is not None else head
        planner = _RepinPlanner(
            instance,
            head=head,
            read_at=read_at,
            evaluation_time=evaluation_time,
            request=request,
            request_id=request_id,
        )
        plan = planner.build()
    except (WriteRefusalError, ReadRefusalError) as error:
        return make_refusal(_refusal(error))

    blocked_items = tuple(plan.blocked.values())

    if planner._stale_workspace_observation_reason is not None:
        return make_refusal(
            WriteRefusal(
                code="cruxible.repin.workspace_observation_stale",
                message=planner._stale_workspace_observation_reason,
                repair="Run a fresh coverage observation for the required workspace sources "
                "and retry.",
            ),
            blocked=blocked_items,
        )

    # When the caller omitted workspace_observation and any inspected Claim or upstream
    # cites a workspace file, collect every affected workspace source ID across the
    # planned closure and refuse before any commit so clients observe only O(affected).
    if request.workspace_observation is None and planner.required_workspace_sources:
        for cid in (*plan.eligible, *plan.blocked):
            loaded = planner._claim(cid)
            if loaded is not None:
                planner.collect_workspace_sources(loaded)
                for pin in _based_on_of(loaded):
                    staged_up = planner._staged_rebinds.get(pin.target.name)
                    if staged_up is not None:
                        planner.collect_workspace_sources(staged_up, is_staged=True)
                    else:
                        up = planner._claim(pin.target.name)
                        if up is not None:
                            planner.collect_workspace_sources(up)
        required_sources = planner.required_workspace_sources
        first_blocked = next(
            (item for item in blocked_items if item.reason == "citation_drifted"),
            blocked_items[0] if blocked_items else None,
        )
        refusal_code = (
            f"cruxible.repin.{first_blocked.reason}"
            if first_blocked is not None
            else "cruxible.repin.citation_drifted"
        )
        refusal_msg = (
            first_blocked.message
            if first_blocked is not None
            else "Fresh workspace observation is required to verify affected workspace citations."
        )
        refusal_repair = (
            first_blocked.repair
            if first_blocked is not None
            else "Supply a scoped workspace_observation covering the required workspace sources."
        )
        return make_refusal(
            WriteRefusal(
                code=refusal_code,
                message=refusal_msg,
                repair=refusal_repair,
            ),
            blocked=blocked_items,
            required_workspace_sources=required_sources,
        )

    # If any explicitly named Claim target was blocked, refuse the request atomically.
    blocked_explicit = [
        plan.blocked[cid]
        for cid in sorted(plan.explicit_claim_ids, key=lambda val: val.encode("ascii"))
        if cid in plan.blocked
    ]
    if blocked_explicit:
        first = blocked_explicit[0]
        return make_refusal(
            WriteRefusal(
                code=f"cruxible.repin.{first.reason}",
                message=first.message,
                repair=first.repair,
            ),
            blocked=blocked_items,
        )

    if not plan.eligible:
        if not blocked_items:
            return RepinOutcome(
                status="unchanged",
                coordinate=compact_head,
                accepted_coordinate=_full(head) if request.full_coordinate else None,
                summary=RepinSummary(),
                hint="No stale based-on pins require repinning.",
            )
        if plan.strict_whole_subject_refusal:
            first = blocked_items[0]
            return make_refusal(
                WriteRefusal(
                    code=f"cruxible.repin.{first.reason}",
                    message=first.message,
                    repair=first.repair,
                ),
                blocked=blocked_items,
            )
        if plan.upstream_filter_id is not None:
            upstream_caused = [
                item
                for item in blocked_items
                if any(
                    edge.upstream_claim == plan.upstream_filter_id
                    and edge.classification in {"value_changed", "retired_or_unverified"}
                    for edge in item.edges
                )
            ]
            if upstream_caused:
                first = upstream_caused[0]
                return make_refusal(
                    WriteRefusal(
                        code=f"cruxible.repin.{first.reason}",
                        message=first.message,
                        repair=first.repair,
                    ),
                    blocked=blocked_items,
                )
        return RepinOutcome(
            status="unchanged",
            coordinate=compact_head,
            accepted_coordinate=_full(head) if request.full_coordinate else None,
            blocked=blocked_items,
            summary=_repin_summary((), blocked_items),
            hint=(
                f"Zero eligible Claims to repin; {len(blocked_items)} stale Claim(s) remain "
                "blocked and untouched."
            ),
        )

    if not _check_inputs_unchanged_since(instance, read_at=read_at, head=head, plan=plan):
        return make_refusal(
            WriteRefusal(
                code="cruxible.repin.inputs_moved",
                message="One or more repin targets or upstreams changed since the coordinate "
                "you read at.",
                repair="Re-read the stale queue and run repin again against the current head.",
                field_path="at",
            ),
            blocked=blocked_items,
        )

    try:
        payload, expectations, _claim_id_of = _build_repin_change_set(
            plan, because=request.because, planned_at=head
        )
    except AuthoringLoweringError as exc:
        repair_text = exc.repairs[0].description if exc.repairs else None
        return make_refusal(
            WriteRefusal(
                code=exc.code,
                message=exc.message,
                field_path=exc.offending_element,
                repair=repair_text,
            ),
            blocked=blocked_items,
        )

    closure = tuple(plan.eligible.keys())
    admitted: list[CandidateRecord] = []
    coordinator = AuthoringIntentCoordinator(
        instance=instance,
        store=AuthoringIntentCoordinator.for_instance(instance).store,
        on_admitted=admitted.append,
    )
    operation = coordinator.store.mint_intent_id()
    timestamp = canonical_candidate_timestamp(evaluation_time)

    # Dry run: preview everything through lowering, preflight, and candidate evaluation,
    # writing nothing to disk.
    if request.dry_run:
        with _active_repin_planner(planner):
            _intent, computed = coordinator.preview(
                actor=caller.actor,
                payload=payload,
                canonical_timestamp=timestamp,
                reference_expectations=expectations,
                intent_id=operation,
            )
        if computed.result.verdict != "passed":
            return make_refusal(
                _preflight_refusal(computed.result),
                blocked=blocked_items,
            )
        after_digests = (
            _after_digests_from_members(computed.lowered.changed_members)
            if computed.lowered is not None
            else {}
        )
        cand_verdicts = (
            {}
            if computed.evaluation is None or computed.evaluation.candidate is None
            else _candidate_verdicts(computed.evaluation.candidate)
        )
        repinned_items = _claim_outcomes(
            plan,
            after_digests=after_digests,
            verdicts=cand_verdicts,
        )
        summary = _repin_summary(repinned_items, blocked_items)
        requires_approval = _requires_approval(computed)
        reason = _approval_reason(
            requires_approval=requires_approval, caller=caller, accept=request.accept
        )
        commit_hint = _render_commit_hint(request.surface, head.git_oid)
        if reason is None:
            return RepinOutcome(
                status="would_accept",
                coordinate=compact_head,
                accepted_coordinate=_full(head) if request.full_coordinate else None,
                repinned=repinned_items,
                blocked=blocked_items,
                closure=closure,
                summary=summary,
                next=commit_hint,
            )
        approvers = (
            _eligible_approvers(instance, head, creator=caller.actor.actor_id)
            if reason == "independent_approval_required"
            else ()
        )
        return RepinOutcome(
            status="would_await_approval",
            coordinate=compact_head,
            accepted_coordinate=_full(head) if request.full_coordinate else None,
            repinned=repinned_items,
            blocked=blocked_items,
            closure=closure,
            summary=summary,
            approval=ApprovalNeeded(
                reason=reason,
                minimum_approvals=1 if requires_approval else 0,
                eligible_approvers=approvers,
                activate="Submit it first; the outcome then names the activate call",
            ),
            next=commit_hint,
        )

    # Live submit + govern + optional activation.
    with _active_repin_planner(planner):
        view = coordinator.create(
            actor=caller.actor,
            payload=payload,
            canonical_timestamp=timestamp,
            reference_expectations=expectations,
            intent_id=operation,
        )
        handoff = SettlementHandoff(instance.prepared_evaluations)
        submitted = coordinator.submit(
            view.intent.intent_id, actor=caller.actor, settlement=handoff
        )
    intent = submitted.intent
    status = submitted.status

    if status.state in {"preflight_refused", "conflicted_after_rebase"} or (
        status.proposal_id is None and status.state != "accepted"
    ):
        refusal = (
            _preflight_refusal(intent.last_preflight)
            if status.state == "preflight_refused" and intent.last_preflight is not None
            else WriteRefusal(
                code="cruxible.repin.inputs_moved",
                message="Accepted state moved while this repin was being submitted.",
                repair="Run the same repin again; it is checked against the new head.",
            )
        )
        return make_refusal(refusal, blocked=blocked_items)

    if status.state == "accepted":
        accepted_coord = (
            instance.accepted_coordinate()
            if status.accepted_generation is None
            else instance.resolve_accepted_coordinate(
                git_oid=status.accepted_generation.git_oid,
                semantic_root=status.accepted_generation.semantic_root,
                generation_root=status.accepted_generation.generation_root,
                compiler_digest=status.accepted_generation.compiler_digest,
            )
        )
        cand = admitted[-1] if admitted else None
        cand_verdicts = {} if cand is None else _candidate_verdicts(cand)
        repinned_items = _claim_outcomes(
            plan,
            after_digests=_after_digests_at_coordinate(instance, accepted_coord, plan),
            verdicts=cand_verdicts,
        )
        return RepinOutcome(
            status="accepted",
            coordinate=compact_coordinate(instance, accepted_coord),
            base=compact_head,
            accepted_coordinate=_full(accepted_coord) if request.full_coordinate else None,
            repinned=repinned_items,
            blocked=blocked_items,
            closure=closure,
            summary=_repin_summary(repinned_items, blocked_items),
        )

    assert status.proposal_id is not None
    proposal_id = status.proposal_id
    instance.mark_repin_proposal_epoch(proposal_id)
    evaluated_at = _evaluated_head(instance, intent, head)
    reason = _approval_reason(
        requires_approval=status.state == "awaiting_external_approval",
        caller=caller,
        accept=request.accept,
    )
    if reason is None and status.state == "ready_to_activate":
        from cruxible_core.service.authoring.documents import service_activate_playbill_proposal

        try:
            receipt = service_activate_playbill_proposal(
                instance,
                proposal_id=proposal_id,
                activated_by=caller.actor.actor_id,
                handoff=handoff,
                workspace_observation=request.workspace_observation,
                _same_request_observation_receipt=obs_token,
                _same_request_id=request_id,
            )
        except (SettlementIntegrityError, ProposalStale) as exc:
            detail = exc.detail if isinstance(exc, ProposalStale) and exc.detail else None
            exc_reason = exc.reason if isinstance(exc, ProposalStale) else None
            refusal_code = (
                exc_reason
                if exc_reason is not None and exc_reason.startswith("cruxible.repin.")
                else "cruxible.repin.inputs_moved"
            )
            return make_refusal(
                WriteRefusal(
                    code=refusal_code,
                    message=(
                        detail
                        if exc_reason == "cruxible.repin.workspace_observation_stale" and detail
                        else f"Repin inputs or operational evidence changed before activation: "
                        f"{detail}"
                        if detail
                        else "Repin inputs moved before activation; replan against the new head."
                    ),
                    repair="Run repin again against the current accepted head.",
                ),
                blocked=blocked_items,
            )
        if isinstance(receipt, ProposalRecompiled):
            if receipt.proposal_id is None:
                current_head = instance.accepted_coordinate()
                return RepinOutcome(
                    status="unchanged",
                    coordinate=compact_coordinate(instance, current_head),
                    accepted_coordinate=_full(current_head) if request.full_coordinate else None,
                    blocked=blocked_items,
                    summary=_repin_summary((), blocked_items),
                    hint="Repinned versions were already live at the new head.",
                )
            checked_at = instance.coordinate_for_oid(receipt.accepted_coordinate.git_oid)
            approval = _approval(
                instance,
                checked_at,
                reason="independent_approval_required",
                minimum=1,
                caller=caller,
                surface=request.surface,
                proposal_id=receipt.proposal_id,
            )
            repinned_items = _claim_outcomes(plan)
            return RepinOutcome(
                status="awaiting_approval",
                coordinate=compact_coordinate(instance, checked_at),
                accepted_coordinate=_full(checked_at) if request.full_coordinate else None,
                repinned=repinned_items,
                blocked=blocked_items,
                closure=closure,
                summary=_repin_summary(repinned_items, blocked_items),
                proposal=WriteProposalRef(
                    proposal_id=receipt.proposal_id, state="awaiting_external_approval"
                ),
                approval=approval,
                next=approval.approve or approval.activate,
            )
        if receipt.status == "accepted" and receipt.accepted_coordinate is not None:
            accepted_coord = instance.resolve_accepted_coordinate(
                git_oid=receipt.accepted_coordinate.git_oid,
                semantic_root=receipt.accepted_coordinate.semantic_root,
                generation_root=receipt.accepted_coordinate.generation_root,
                compiler_digest=receipt.accepted_coordinate.compiler_digest,
            )
            cand = admitted[-1] if admitted else None
            cand_verdicts = {} if cand is None else _candidate_verdicts(cand)
            repinned_items = _claim_outcomes(
                plan,
                after_digests=_after_digests_at_coordinate(instance, accepted_coord, plan),
                verdicts=cand_verdicts,
            )
            return RepinOutcome(
                status="accepted",
                coordinate=compact_coordinate(instance, accepted_coord),
                base=compact_coordinate(instance, evaluated_at),
                accepted_coordinate=_full(accepted_coord) if request.full_coordinate else None,
                repinned=repinned_items,
                blocked=blocked_items,
                closure=closure,
                summary=_repin_summary(repinned_items, blocked_items),
                proposal=WriteProposalRef(proposal_id=receipt.proposal_id, state="accepted"),
            )
        return make_refusal(
            WriteRefusal(
                code="cruxible.repin.inputs_moved",
                message="Another change was accepted first, so this repin was not activated.",
                repair="Run repin again against the current accepted head.",
            ),
            blocked=blocked_items,
        )

    approval = _approval(
        instance,
        evaluated_at,
        reason=reason or "independent_approval_required",
        minimum=1 if status.state == "awaiting_external_approval" else 0,
        caller=caller,
        surface=request.surface,
        proposal_id=proposal_id,
    )
    candidate = (
        None
        if status.candidate_digest is None
        else instance.proposal_evidence().read_candidate(status.candidate_digest)
    )
    repinned_items = _claim_outcomes(
        plan,
        after_digests=_candidate_claim_digests(candidate),
        verdicts={} if candidate is None else _candidate_verdicts(candidate),
    )
    return RepinOutcome(
        status="awaiting_approval",
        coordinate=compact_coordinate(instance, evaluated_at),
        accepted_coordinate=_full(evaluated_at) if request.full_coordinate else None,
        repinned=repinned_items,
        blocked=blocked_items,
        closure=closure,
        summary=_repin_summary(repinned_items, blocked_items),
        proposal=WriteProposalRef(proposal_id=proposal_id, state=status.state),
        approval=approval,
        next=approval.approve or approval.activate,
    )


__all__ = [
    "inherited_backing_members_for_proposal",
    "service_playbill_repin",
    "validate_inherited_backing_lowering",
    "validate_repin_settlement_eligibility",
]
