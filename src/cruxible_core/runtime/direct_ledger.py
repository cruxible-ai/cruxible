"""Direct-ledger historical reads without building or retaining a projection piece.

Implements ``dev.roadmap_item/reads-without-projection`` and the governing
decision ``ledger-reads-080-2026-12-11``:

1. **Narrow point reads** (exact Claim / Document / artifact paths at an
   evicted historical coordinate): serve directly from the accepted ledger tree
   via ``blob_at`` / ``blobs_at``, the cutoff-bound history index, and CAS
   without building a SQLite projection piece or scanning unrelated tree
   families.
2. **General direct-ledger fallback** (Subject cards, Claim summaries, compact
   and paginated queries, Claim batch/value reads): when an ephemeral
   projection build exceeds its memory or temp byte budget (or
   ``budget.prefer_direct_ledger`` is enabled), evaluate whether an exact
   scoped direct-ledger read fits within bounds, surface a notice BEFORE slow
   scanning work starts, and build an ephemeral in-memory-only scoped view over
   only the semantic subtrees needed (never loading ``changesets/`` or
   ``cards/``, never writing temporary projection files, and discarding the
   in-memory handle immediately at request exit).

Both paths enforce conservative memory and per-input CAS envelope bounds,
preserve compiler, trust, C14 access, and evidence/citation semantics, and
never substitute HEAD, omit rows, or bypass integrity refusals.
"""

from __future__ import annotations

import contextlib
import contextvars
import re
import sqlite3
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

import structlog

from cruxible_client.contracts.accepted_attestations import (
    parse_accepted_attestation,
)
from cruxible_client.contracts.captures import (
    AcceptedCaptureContract,
    capture_body_access,
    capture_contract_digest,
    capture_contract_is_self_asserted,
    parse_capture_contract,
)
from cruxible_client.contracts.cas_contracts import BodyAccessContext
from cruxible_client.contracts.claim_attestations import ClaimAttestation
from cruxible_client.contracts.claim_types import (
    claim_type_path,
    parse_claim_type,
)
from cruxible_client.contracts.claim_verdicts import verify_claim_verdict_freshness
from cruxible_client.contracts.claims import (
    ClaimArtifact,
    SubjectClaimObject,
    claim_artifact_digest,
    claim_citation_references,
    claim_path,
    parse_claim,
)
from cruxible_client.contracts.errors import (
    CasError,
    PrincipalIntegrityError,
    ProjectionCoordinateError,
    ProjectionIntegrityError,
    ProposalIntegrityError,
    ReadRefusalError,
)
from cruxible_client.contracts.principals import parse_principal_record
from cruxible_client.contracts.shapes import subject_value_kinds
from cruxible_client.contracts.subject_kinds import parse_subject_kind
from cruxible_core.compiler.compiler import require_installed_compiler
from cruxible_core.compiler.projection_artifacts import ARTIFACT_KINDS
from cruxible_core.indexes.projection import (
    PROJECTION_STORAGE_SCHEMA_VERSION,
    AcceptedCoordinate,
    AcceptedProjectionCoordinate,
    AssemblerRequest,
    MVCCProjectionPiece,
    ProjectionManifest,
)
from cruxible_core.indexes.sqlite import ProjectionHandle
from cruxible_core.runtime.historical_projections import (
    _MIN_SQLITE_DB_BASE_BYTES,
    _PER_CITATION_ENVELOPE_OVERHEAD_BYTES,
    _PER_GENERATION_MEMORY_BYTES,
    _SQLITE_TEMP_AND_JOURNAL_MULTIPLIER,
    _TREE_MEMORY_AMPLIFICATION,
    HistoricalProjectionBudget,
    _refusal_memory_budget,
    _stat_cas_size,
)

if TYPE_CHECKING:
    from cruxible_core.runtime.instance import PlaybillInstance

logger = structlog.get_logger(__name__)

#: Base in-memory working set for a general scoped direct-ledger scan (SQLite
#: schema, Python runtime structures, and evaluator state).
_DIRECT_LEDGER_SCAN_BASE_BYTES = 2 * 1024 * 1024

#: Conservative per-Claim evaluation overhead during a general direct-ledger scan
#: (parsed ClaimArtifact, ClaimLawEvidence, ClaimVerdictResult, and row state).
_DIRECT_LEDGER_PER_CLAIM_BYTES = 64 * 1024

#: Maximum blobs read in one batch while streaming a direct-ledger scan.
_DIRECT_LEDGER_BLOB_BATCH = 256

#: Projection refusal error codes eligible to fall back to bounded direct ledger.
FALLBACK_ELIGIBLE_ERROR_CODES = frozenset(
    {
        "cruxible.read.historical_build_memory_budget_exceeded",
        "cruxible.read.historical_build_temp_budget_exceeded",
    }
)

_CLAIM_FULL_RE = re.compile(r"^CLM-[0-9a-f]{32}$")
_CLAIM_PREFIX_RE = re.compile(r"^CLM-[0-9a-f]{4,31}$")
_CLAIM_PATH_RE = re.compile(r"^claims/[0-9a-f]{2}/(CLM-[0-9a-f]{32})\.json$")

#: Active direct-ledger in-memory ProjectionHandles keyed by coordinate identity
#: on the current execution context (request-scoped, never shared across threads
#: or retained past request exit).
_ACTIVE_DIRECT_LEDGER_HANDLES: contextvars.ContextVar[
    dict[tuple[object, ...], ProjectionHandle] | None
] = contextvars.ContextVar("cruxible_direct_ledger_handles", default=None)

#: Request-scoped notices emitted when switching to direct-ledger reads.
_ACTIVE_DIRECT_LEDGER_NOTICES: contextvars.ContextVar[list[str] | None] = contextvars.ContextVar(
    "cruxible_direct_ledger_notices", default=None
)


def estimate_direct_ledger_memory_bytes(
    *,
    scanned_bytes: int,
    claim_count: int = 0,
    history_generations: int = 0,
    retained_citation_bytes: int = 0,
    extra_sqlite_memory_bytes: int = 0,
    narrow: bool = False,
) -> int:
    """Conservative working-set memory estimate for a direct-ledger read.

    Narrow point reads read O(1) exact blobs without scanning ``claims/`` or
    allocating an in-memory SQLite index. General scans account for the base
    in-memory evaluator, amplified raw bytes, per-Claim evaluation working set,
    history metadata, and retained citations.
    """

    base = 0 if narrow else _DIRECT_LEDGER_SCAN_BASE_BYTES
    per_claim = 0 if narrow else max(0, claim_count) * _DIRECT_LEDGER_PER_CLAIM_BYTES
    history = 0 if narrow else max(0, history_generations) * _PER_GENERATION_MEMORY_BYTES
    sqlite_mem = 0 if narrow else max(_MIN_SQLITE_DB_BASE_BYTES, max(0, extra_sqlite_memory_bytes))
    return (
        base
        + max(0, scanned_bytes) * _TREE_MEMORY_AMPLIFICATION
        + per_claim
        + history
        + max(0, retained_citation_bytes)
        + sqlite_mem
    )


def _coordinate_key(
    instance: PlaybillInstance, coordinate: AcceptedProjectionCoordinate
) -> tuple[object, ...]:
    return (
        id(instance),
        coordinate.git_oid,
        coordinate.semantic_root,
        coordinate.generation_root,
        coordinate.compiler.rule_digest,
    )


def active_direct_ledger_handle(
    instance: PlaybillInstance, coordinate: AcceptedProjectionCoordinate
) -> ProjectionHandle | None:
    """Return the current context's active direct-ledger handle for ``coordinate``, if any."""

    handles = _ACTIVE_DIRECT_LEDGER_HANDLES.get()
    if not handles:
        return None
    return handles.get(_coordinate_key(instance, coordinate))


@contextlib.contextmanager
def collect_direct_ledger_notices() -> Iterator[list[str]]:
    """Collect any direct-ledger notices emitted within one top-level read request."""

    existing = _ACTIVE_DIRECT_LEDGER_NOTICES.get()
    if existing is not None:
        yield existing
        return
    notices: list[str] = []
    token = _ACTIVE_DIRECT_LEDGER_NOTICES.set(notices)
    try:
        yield notices
    finally:
        _ACTIVE_DIRECT_LEDGER_NOTICES.reset(token)


def record_direct_ledger_notice(notice: str) -> None:
    """Append ``notice`` once to the active read request's notice collector."""

    notices = _ACTIVE_DIRECT_LEDGER_NOTICES.get()
    if notices is not None and notice not in notices:
        notices.append(notice)


def format_direct_ledger_fallback_notice(
    coordinate: AcceptedProjectionCoordinate,
    *,
    reason: str,
) -> str:
    """Human- and agent-readable notice emitted before a slow direct-ledger fallback."""

    oid_prefix = coordinate.git_oid[:12]
    if reason == "direct_ledger_preferred":
        return (
            f"Reading historical coordinate {oid_prefix} via the slower direct ledger path "
            "(projection build disabled by policy); continuing at the requested coordinate."
        )
    return (
        f"Historical projection build at {oid_prefix} exceeded budget ({reason}); "
        "switching to the slower direct ledger path and continuing automatically at the "
        "requested coordinate."
    )


def _projection_directory(instance: PlaybillInstance) -> Path:
    return instance._validated_paths(instance.root, instance.descriptor.storage)["projections"]


def needs_historical_rebuild(
    instance: PlaybillInstance, coordinate: AcceptedProjectionCoordinate
) -> bool:
    """Whether ``coordinate`` has neither a retained projection nor a warm ephemeral cache."""

    if active_direct_ledger_handle(instance, coordinate) is not None:
        return False
    if instance.has_retained_projection(coordinate):
        return False
    directory = _projection_directory(instance)
    return not instance.historical_projections.has_cached_snapshot(directory, coordinate)


def verify_direct_ledger_coordinate(
    instance: PlaybillInstance, coordinate: AcceptedProjectionCoordinate
) -> AcceptedProjectionCoordinate:
    """Verify accepted membership, installed compiler, and commit signature."""

    verified = instance.resolve_accepted_coordinate(
        git_oid=coordinate.git_oid,
        semantic_root=coordinate.semantic_root,
        generation_root=coordinate.generation_root,
        compiler_digest=coordinate.compiler.rule_digest,
    )
    require_installed_compiler(verified.compiler)
    ledger = instance._ledger
    verify_with_key = getattr(ledger, "verify_commit_with_public_key", None)
    blobs_at = getattr(ledger, "blobs_at", None)
    if callable(verify_with_key) and callable(blobs_at):
        parent_oid = ledger.parent_of(verified.git_oid)
        signer_tree_oid = parent_oid if parent_oid is not None else verified.git_oid
        raw = blobs_at(signer_tree_oid, ("principals/daemon.json",)).get("principals/daemon.json")
        if raw is None:
            raise ProjectionCoordinateError("requested generation commit signature does not verify")
        try:
            daemon = parse_principal_record(raw, path="principals/daemon.json")
        except PrincipalIntegrityError as exc:
            raise ProjectionCoordinateError(
                "requested generation commit signature does not verify"
            ) from exc
        if (
            daemon.kind != "daemon"
            or daemon.status != "active"
            or not verify_with_key(
                verified.git_oid,
                principal_id="daemon",
                public_key_hex=daemon.public_key,
            )
        ):
            raise ProjectionCoordinateError("requested generation commit signature does not verify")
    elif not ledger.verify_commit(verified.git_oid):
        raise ProjectionCoordinateError("requested generation commit signature does not verify")
    return verified


class DirectLedgerBudgetGuard:
    """Enforces memory and per-input CAS bounds for one direct-ledger read."""

    def __init__(
        self,
        instance: PlaybillInstance,
        coordinate: AcceptedProjectionCoordinate,
        *,
        budget: HistoricalProjectionBudget,
        narrow: bool,
        history_generations: int = 0,
        reason: str = "direct_ledger_read",
    ) -> None:
        self._instance = instance
        self._coordinate = coordinate
        self._directory = _projection_directory(instance)
        self._budget = budget
        self._narrow = narrow
        self._history_generations = max(0, int(history_generations))
        self._reason = reason
        self._scanned_bytes = 0
        self._claim_count = 0
        self._retained_citation_bytes = 0
        self._extra_sqlite_memory_bytes = 0
        self._seen_citation_digests: set[str] = set()
        self._peak_estimated_memory_bytes = 0

    @property
    def scanned_bytes(self) -> int:
        return self._scanned_bytes

    @property
    def retained_citation_bytes(self) -> int:
        return self._retained_citation_bytes

    @property
    def peak_estimated_memory_bytes(self) -> int:
        return self._peak_estimated_memory_bytes

    @property
    def extra_sqlite_memory_bytes(self) -> int:
        return self._extra_sqlite_memory_bytes

    def _estimate(
        self,
        *,
        scanned_bytes: int | None = None,
        claim_count: int | None = None,
        retained_citation_bytes: int | None = None,
        extra_sqlite_memory_bytes: int | None = None,
        transient_bytes: int = 0,
    ) -> int:
        est = estimate_direct_ledger_memory_bytes(
            scanned_bytes=self._scanned_bytes if scanned_bytes is None else scanned_bytes,
            claim_count=self._claim_count if claim_count is None else claim_count,
            history_generations=self._history_generations,
            retained_citation_bytes=(
                self._retained_citation_bytes
                if retained_citation_bytes is None
                else retained_citation_bytes
            ),
            extra_sqlite_memory_bytes=(
                self._extra_sqlite_memory_bytes
                if extra_sqlite_memory_bytes is None
                else extra_sqlite_memory_bytes
            ),
            narrow=self._narrow,
        ) + max(0, transient_bytes)
        self._peak_estimated_memory_bytes = max(self._peak_estimated_memory_bytes, est)
        return est

    def _refuse(
        self,
        *,
        observed_bytes: int,
        limit_bytes: int,
        limit_kind: str,
        detail: str,
    ) -> None:
        self._instance.historical_projections.record_direct_ledger_event(
            directory=self._directory,
            coordinate=self._coordinate,
            reason=self._reason,
            outcome="direct_ledger_refused",
            scanned_bytes=self._scanned_bytes,
            estimated_memory_bytes=max(self._peak_estimated_memory_bytes, observed_bytes),
            retained_citation_bytes=self._retained_citation_bytes,
            detail=detail,
        )
        exc = _refusal_memory_budget(
            observed_bytes=observed_bytes,
            limit_bytes=limit_bytes,
            limit_kind=limit_kind,
            detail=f"direct ledger path: {detail}",
        )
        raise ReadRefusalError(
            exc.error_code,
            (
                f"direct ledger historical read exceeded the estimated memory or input budget "
                f"({observed_bytes} bytes > {limit_bytes} bytes) ({detail})"
            ),
            http_status=exc.http_status,
            repair_line=(
                "Use a narrower point read (for example get CLM-<id>), read a retained or "
                "current head coordinate, or raise the historical memory or input budget"
            ),
            context={**(exc.context or {}), "direct_ledger_attempted": True},
        )

    def charge_tree_bytes(
        self, added_bytes: int, *, claim_count: int = 0, detail: str = "ledger tree read"
    ) -> None:
        projected_bytes = self._scanned_bytes + max(0, int(added_bytes))
        projected_claims = self._claim_count + max(0, int(claim_count))
        est = self._estimate(scanned_bytes=projected_bytes, claim_count=projected_claims)
        if est > self._budget.max_build_memory_bytes:
            self._refuse(
                observed_bytes=est,
                limit_bytes=self._budget.max_build_memory_bytes,
                limit_kind="max_build_memory_bytes",
                detail=(
                    f"{detail} ({projected_bytes} scanned bytes, {projected_claims} claims) "
                    "exceeds memory budget"
                ),
            )
        self._scanned_bytes = projected_bytes
        self._claim_count = projected_claims

    def record_sqlite_memory(self, observed_bytes: int) -> None:
        self._extra_sqlite_memory_bytes = max(
            self._extra_sqlite_memory_bytes, max(0, int(observed_bytes))
        )
        est = self._estimate()
        if est > self._budget.max_build_memory_bytes:
            self._refuse(
                observed_bytes=est,
                limit_bytes=self._budget.max_build_memory_bytes,
                limit_kind="max_build_memory_bytes",
                detail=(
                    f"in-memory scoped ledger index ({self._extra_sqlite_memory_bytes} bytes) "
                    "exceeds memory budget"
                ),
            )

    # -- ProjectionBuildInputGuard protocol ------------------------------------

    def before_document_metadata(self, digest: str, bodies: Any) -> None:
        byte_length = _stat_cas_size(digest, bodies)
        if byte_length is None:
            return
        est = self._estimate(transient_bytes=byte_length)
        if est > self._budget.max_build_memory_bytes:
            self._refuse(
                observed_bytes=est,
                limit_bytes=self._budget.max_build_memory_bytes,
                limit_kind="max_build_memory_bytes",
                detail=f"Document body ({byte_length} bytes) exceeds memory budget",
            )

    def before_promotion_output(self, digest: str, bodies: Any) -> None:
        byte_length = _stat_cas_size(digest, bodies)
        if byte_length is None:
            return
        if byte_length > self._budget.max_promotion_output_bytes:
            self._refuse(
                observed_bytes=byte_length,
                limit_bytes=self._budget.max_promotion_output_bytes,
                limit_kind="max_promotion_output_bytes",
                detail=(
                    f"CAS promotion output {digest[:19]} ({byte_length} bytes) exceeds "
                    "per-input limit"
                ),
            )
        est = self._estimate(transient_bytes=byte_length * _TREE_MEMORY_AMPLIFICATION)
        if est > self._budget.max_build_memory_bytes:
            self._refuse(
                observed_bytes=est,
                limit_bytes=self._budget.max_build_memory_bytes,
                limit_kind="max_build_memory_bytes",
                detail=f"CAS promotion output {digest[:19]} ({byte_length} bytes) exceeds cap",
            )

    def after_promotion_output_read(self, digest: str, byte_length: int) -> None:
        size = max(0, int(byte_length))
        if size > self._budget.max_promotion_output_bytes:
            self._refuse(
                observed_bytes=size,
                limit_bytes=self._budget.max_promotion_output_bytes,
                limit_kind="max_promotion_output_bytes",
                detail=f"CAS promotion output {digest[:19]} ({size} bytes) exceeds per-input limit",
            )

    def before_citation_envelope(self, digest: str, bodies: Any) -> None:
        byte_length = _stat_cas_size(digest, bodies)
        if byte_length is None:
            return
        if byte_length > self._budget.max_citation_envelope_bytes:
            self._refuse(
                observed_bytes=byte_length,
                limit_bytes=self._budget.max_citation_envelope_bytes,
                limit_kind="max_citation_envelope_bytes",
                detail=(
                    f"CAS capture envelope {digest[:19]} ({byte_length} bytes) exceeds "
                    "per-input limit"
                ),
            )
        added = (
            0
            if digest in self._seen_citation_digests
            else byte_length + _PER_CITATION_ENVELOPE_OVERHEAD_BYTES
        )
        projected_retained = self._retained_citation_bytes + added
        if projected_retained > self._budget.max_retained_citation_bytes:
            self._refuse(
                observed_bytes=projected_retained,
                limit_bytes=self._budget.max_retained_citation_bytes,
                limit_kind="max_retained_citation_bytes",
                detail=(
                    f"retained citation data across {len(self._seen_citation_digests) + 1} "
                    "distinct Capture envelopes exceeds retained citation limit"
                ),
            )
        est = self._estimate(
            retained_citation_bytes=projected_retained,
            transient_bytes=byte_length * _TREE_MEMORY_AMPLIFICATION,
        )
        if est > self._budget.max_build_memory_bytes:
            self._refuse(
                observed_bytes=est,
                limit_bytes=self._budget.max_build_memory_bytes,
                limit_kind="max_build_memory_bytes",
                detail=(
                    f"CAS capture envelope {digest[:19]} ({byte_length} bytes) pushes "
                    "working memory over cap"
                ),
            )

    def record_retained_citation_envelope(self, digest: str, byte_length: int) -> None:
        size = max(0, int(byte_length))
        if size > self._budget.max_citation_envelope_bytes:
            self._refuse(
                observed_bytes=size,
                limit_bytes=self._budget.max_citation_envelope_bytes,
                limit_kind="max_citation_envelope_bytes",
                detail=f"CAS capture envelope {digest[:19]} ({size} bytes) exceeds per-input limit",
            )
        if digest not in self._seen_citation_digests:
            self._seen_citation_digests.add(digest)
            self._retained_citation_bytes += size + _PER_CITATION_ENVELOPE_OVERHEAD_BYTES
        if self._retained_citation_bytes > self._budget.max_retained_citation_bytes:
            self._refuse(
                observed_bytes=self._retained_citation_bytes,
                limit_bytes=self._budget.max_retained_citation_bytes,
                limit_kind="max_retained_citation_bytes",
                detail=(
                    f"retained citation data across {len(self._seen_citation_digests)} "
                    "distinct Capture envelopes exceeds retained citation limit"
                ),
            )
        est = self._estimate(transient_bytes=size * _TREE_MEMORY_AMPLIFICATION)
        if est > self._budget.max_build_memory_bytes:
            self._refuse(
                observed_bytes=est,
                limit_bytes=self._budget.max_build_memory_bytes,
                limit_kind="max_build_memory_bytes",
                detail=(
                    f"retained citation data ({self._retained_citation_bytes} bytes) pushes "
                    "working memory over cap"
                ),
            )


# -- Direct-ledger narrow helpers (zero SQLite, zero projection piece) ---------


def _resolve_capture_contracts_direct(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    contract_digests: Iterable[str],
    guard: DirectLedgerBudgetGuard,
) -> dict[str, AcceptedCaptureContract | None]:
    """Resolve accepted CaptureContract versions by digest without a projection."""

    at = AcceptedCoordinate.from_internal(coordinate)
    resolved: dict[str, AcceptedCaptureContract | None] = {}
    unresolved: list[str] = []
    for digest in dict.fromkeys(contract_digests):
        found = instance.accepted_capture_contract_version(at, digest)
        if found is not None:
            resolved[digest] = found
        else:
            unresolved.append(digest)
    if unresolved:
        entries = instance._ledger.list_tree_with_sizes(
            coordinate.git_oid, paths=("capture-contracts",)
        )
        total = sum(max(0, int(entry.size or 0)) for entry in entries)
        if total:
            guard.charge_tree_bytes(total, detail="capture-contracts tree lookup")
            blobs = instance.blobs_at(coordinate.git_oid, tuple(entry.path for entry in entries))
            by_digest: dict[str, AcceptedCaptureContract] = {}
            for path, raw in blobs.items():
                contract = parse_capture_contract(raw, path=path)
                digest_val = capture_contract_digest(contract).tagged
                by_digest[digest_val] = AcceptedCaptureContract(
                    path=path,
                    contract=contract,
                    artifact_digest=digest_val,
                )
            for digest in unresolved:
                resolved[digest] = by_digest.get(digest)
        else:
            for digest in unresolved:
                resolved[digest] = None
    return resolved


class DirectLedgerCaptureAccessResolver:
    """C14 Capture access resolver backed by envelope index + ledger history (no projection)."""

    def __init__(
        self,
        instance: PlaybillInstance,
        coordinate: AcceptedProjectionCoordinate,
        guard: DirectLedgerBudgetGuard,
    ) -> None:
        from cruxible_core.service.evidence.body_access import (
            CaptureKindAccess,
            CaptureKindVersion,
        )

        self._instance = instance
        self._coordinate = coordinate
        self._guard = guard
        self._store = instance.body_store()
        self._versions: dict[str, CaptureKindVersion | None] = {}
        self._captures: dict[str, CaptureKindAccess] = {}

    def capture(self, digest: str) -> Any:
        known = self._captures.get(digest)
        return known if known is not None else self.captures((digest,))[digest]

    def captures(self, digests: Iterable[str]) -> dict[str, Any]:
        wanted = tuple(dict.fromkeys(digests))
        missing = [digest for digest in wanted if digest not in self._captures]
        if missing:
            unsettled = set(missing)
            try:
                self._resolve_own_kind(missing)
                self._inherit(missing, unsettled=unsettled)
            except BaseException:
                for digest in unsettled:
                    self._captures.pop(digest, None)
                raise
        return {digest: self._captures[digest] for digest in wanted}

    def _resolve_own_kind(self, digests: Sequence[str]) -> None:
        from cruxible_core.service.evidence.body_access import (
            CaptureKindAccess,
            CaptureKindVersion,
        )

        named = self._store.capture_envelopes.contracts_of(digests)
        missing_contracts = sorted(set(named.values()) - set(self._versions))
        if missing_contracts:
            resolved = _resolve_capture_contracts_direct(
                self._instance, self._coordinate, missing_contracts, self._guard
            )
            for digest, found in resolved.items():
                if found is None:
                    self._versions[digest] = None
                else:
                    self._versions[digest] = CaptureKindVersion(
                        identity=found.contract.identity.qualified,
                        path=found.path,
                        access=capture_body_access(found.contract),
                        epistemic_grade=found.contract.epistemic_grade,
                        self_asserted=capture_contract_is_self_asserted(found.contract),
                    )
        for digest in digests:
            contract = named.get(digest)
            self._captures[digest] = CaptureKindAccess(
                capture_digest=digest,
                contract_digest=contract,
                kind=None if contract is None else self._versions[contract],
            )

    def _inherit(self, digests: Iterable[str], *, unsettled: set[str]) -> None:
        import dataclasses

        def open_derived(digest: str) -> bool:
            item = self._captures[digest]
            return (
                item.kind is not None
                and item.kind.epistemic_grade == "derived"
                and not item.restricted
            )

        frontier = [digest for digest in dict.fromkeys(digests) if open_derived(digest)]
        if not frontier:
            return
        envelopes = self._store.capture_envelopes
        graph: dict[str, tuple[str, ...] | None] = {}
        queued = set(frontier)
        while frontier:
            recorded = envelopes.derivation_inputs(frontier)
            unknown: dict[str, None] = {}
            for digest in frontier:
                sources = recorded.get(digest)
                graph[digest] = sources
                for source in sources or ():
                    if source not in self._captures:
                        unknown[source] = None
            if unknown:
                unsettled.update(unknown)
                self._resolve_own_kind(tuple(unknown))
            next_frontier: list[str] = []
            for digest in frontier:
                for source in graph[digest] or ():
                    if source not in queued and source in unsettled and open_derived(source):
                        queued.add(source)
                        next_frontier.append(source)
            frontier = next_frontier

        dependents: dict[str, list[str]] = {}
        restricted: list[str] = []
        for digest, sources in graph.items():
            if sources is None:
                self._captures[digest] = dataclasses.replace(
                    self._captures[digest], inherited_restricted=True
                )
                restricted.append(digest)
                continue
            for source in sources:
                dependents.setdefault(source, []).append(digest)
        restricted.extend(
            source
            for source in dependents
            if source not in graph and self._captures[source].restricted
        )
        while restricted:
            for digest in dependents.get(restricted.pop(), ()):
                if not self._captures[digest].inherited_restricted:
                    self._captures[digest] = dataclasses.replace(
                        self._captures[digest], inherited_restricted=True
                    )
                    restricted.append(digest)

    def withheld(
        self, digests: Iterable[str], access: BodyAccessContext
    ) -> tuple[dict[str, Any], Any]:
        from cruxible_core.service.evidence.body_access import body_restricted_notice

        listed = tuple(digests)
        if access.can_read_restricted or not listed:
            return {}, None
        withheld = {
            digest: item
            for digest, item in self.captures(listed).items()
            if item.withheld_from(access)
        }
        return withheld, body_restricted_notice(withheld.values())


def _direct_ledger_claim_attestations(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    claim: ClaimArtifact,
    guard: DirectLedgerBudgetGuard,
) -> tuple[ClaimAttestation, ...]:
    """Read accepted ClaimAttestation artifacts for one Claim directly from ledger.

    Uses the coordinate-bounded ``artifact_links`` index in ``history.sqlite3``
    so only attestations targeting ``claim.identity`` are listed and read from
    the authenticated ledger commit (never scanning unrelated attestations).
    """

    target_identity = claim.identity.qualified
    with instance.accepted_history_reader(at=AcceptedCoordinate.from_internal(coordinate)) as hist:
        candidate_paths = hist.linked_paths(
            target_keys=(target_identity,),
            link_kinds=("attestation_claim",),
        )
    if not candidate_paths:
        return ()
    entries = instance._ledger.list_tree_with_sizes(coordinate.git_oid, paths=candidate_paths)
    if not entries:
        return ()
    total = sum(max(0, int(entry.size or 0)) for entry in entries)
    guard.charge_tree_bytes(total, detail="attestations indexed lookup")
    target_digest = claim_artifact_digest(claim).tagged
    matched: list[ClaimAttestation] = []
    for start in range(0, len(entries), _DIRECT_LEDGER_BLOB_BATCH):
        chunk = entries[start : start + _DIRECT_LEDGER_BLOB_BATCH]
        blobs = instance.blobs_at(coordinate.git_oid, tuple(entry.path for entry in chunk))
        for path, raw in blobs.items():
            parsed = parse_accepted_attestation(raw, path=path)
            if (
                parsed.statement.claim_identity.qualified == target_identity
                and parsed.statement.claim_artifact_digest == target_digest
            ):
                matched.append(parsed)
    return tuple(matched)


def resolve_narrow_claim_ref_direct(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    raw_ref: str,
    *,
    surface: Any,
    guard: DirectLedgerBudgetGuard,
) -> tuple[str, str] | None:
    """Resolve an exact ``CLM-<32hex>``, ``Claim:CLM-...``, path, or unique ``CLM-`` prefix.

    Returns ``(claim_id, path)`` if the ref is a Claim ref that exists in the
    ledger tree at ``coordinate.git_oid``. Raises ``ReadRefusalError`` on miss
    or ambiguity when the ref syntactically targets a Claim. Returns ``None``
    when ``raw_ref`` does not target a Claim.
    """
    from cruxible_client.contracts.claim_handles import distinguishing_claim_handles
    from cruxible_core.service.discovery.get import _ambiguous, _not_found

    value = raw_ref.strip()
    claim_text: str | None = None
    exact_path_ref = False
    if value.startswith("Claim:"):
        claim_text = value.removeprefix("Claim:")
    elif value.startswith("CLM-"):
        claim_text = value
    elif value.startswith("claims/") and value.endswith(".json"):
        match = _CLAIM_PATH_RE.fullmatch(value)
        if match is None or value != claim_path(match.group(1)):
            raise _not_found("artifact at path", raw_ref, (), surface=surface)
        claim_text = match.group(1)
        exact_path_ref = True
    else:
        return None

    if _CLAIM_FULL_RE.fullmatch(claim_text):
        path = claim_path(claim_text)
        entries = instance._ledger.list_tree_with_sizes(coordinate.git_oid, paths=(path,))
        if not entries:
            what = "artifact at path" if exact_path_ref else "Claim"
            raise _not_found(what, raw_ref, (), surface=surface)
        guard.charge_tree_bytes(
            sum(max(0, int(e.size or 0)) for e in entries),
            detail=f"Claim point read {claim_text}",
        )
        return claim_text, path

    if _CLAIM_PREFIX_RE.fullmatch(claim_text):
        shard = claim_text[4:6]
        shard_entries = instance._ledger.list_tree_with_sizes(
            coordinate.git_oid, paths=(f"claims/{shard}",)
        )
        prefix_file = f"claims/{shard}/{claim_text}"
        matches = [
            entry
            for entry in shard_entries
            if entry.path.startswith(prefix_file) and entry.path.endswith(".json")
        ]
        if not matches:
            raise _not_found("Claim with prefix", raw_ref, (), surface=surface)
        if len(matches) > 1:
            identities = [
                "Claim:" + entry.path.rsplit("/", 1)[-1].removesuffix(".json")
                for entry in matches[:10]
            ]
            raise _ambiguous(raw_ref, distinguishing_claim_handles(identities))
        chosen = matches[0]
        guard.charge_tree_bytes(
            max(0, int(chosen.size or 0)),
            detail=f"Claim prefix point read {claim_text}",
        )
        cid = chosen.path.rsplit("/", 1)[-1].removesuffix(".json")
        return cid, chosen.path

    return None


def _direct_ledger_claim_evidence_attachments(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    claim: ClaimArtifact,
    guard: DirectLedgerBudgetGuard,
) -> ClaimArtifact:
    """Merge any active live ClaimEvidenceAttachments for ``claim`` directly from ledger.

    Uses the coordinate-bounded ``artifact_links`` index so Claims without
    attachments incur zero extra Git blob reads.
    """
    from cruxible_client.contracts.claim_evidence_attachments import (
        ClaimEvidenceAttachment,
        parse_claim_evidence,
    )
    from cruxible_core.service.evidence.attachments import merge_claim_with_attachments

    target_identity = claim.identity.qualified
    with instance.accepted_history_reader(at=AcceptedCoordinate.from_internal(coordinate)) as hist:
        candidate_paths = hist.linked_paths(
            target_keys=(target_identity,),
            link_kinds=("claim_evidence_claim",),
        )
    if not candidate_paths:
        return claim
    entries = instance._ledger.list_tree_with_sizes(coordinate.git_oid, paths=candidate_paths)
    if not entries:
        return claim
    total = sum(max(0, int(entry.size or 0)) for entry in entries)
    guard.charge_tree_bytes(total, detail="claim-evidence indexed lookup")
    live_attachments: list[ClaimEvidenceAttachment] = []
    for start in range(0, len(entries), _DIRECT_LEDGER_BLOB_BATCH):
        chunk = entries[start : start + _DIRECT_LEDGER_BLOB_BATCH]
        blobs = instance.blobs_at(coordinate.git_oid, tuple(entry.path for entry in chunk))
        for path in sorted(blobs):
            parsed = parse_claim_evidence(blobs[path], path=path)
            if parsed.claim.qualified == target_identity and parsed.lifecycle.state == "live":
                live_attachments.append(parsed)
    if not live_attachments:
        return claim
    return merge_claim_with_attachments(claim, tuple(live_attachments))


def direct_ledger_claim_evidence(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    *,
    claim_id: str,
    path: str,
    evaluation_time: datetime,
    access: BodyAccessContext,
    include_citation_id: bool,
    guard: DirectLedgerBudgetGuard,
) -> Any:
    """Compute exact ``GetEvidence`` for one Claim directly from ledger + CAS + history.

    Builds zero SQLite projection pieces and never scans unrelated claims or
    changesets. Preserves ClaimType admission rules, law evidence verification,
    C14 restricted capture withholding, attestations, citations, erasure status,
    and rationale identically to projected reads.
    """
    from cruxible_client.contracts.get_reads import (
        GetAttestationEvidence,
        GetCaptureErasure,
        GetCaptureEvidence,
        GetEvidence,
    )
    from cruxible_client.contracts.operational_reads import capture_handle
    from cruxible_core.evidence.capture_erasures import erased_body
    from cruxible_core.service.claims.claims import (
        _claim_admission_accounts,
        claim_attestation_accounts,
    )
    from cruxible_core.service.discovery.contract_names import CaptureContractNames
    from cruxible_core.service.discovery.get import (
        _SERVICE_ACCESS,
        _artifact_value,
        _claim_rationale,
    )
    from cruxible_core.service.evidence.evidence import (
        _claim_read_history_index,
        _referent_digests,
        _reproduced_claim_adjudication_rule,
        accepted_claim_attestations,
    )
    from cruxible_core.service.proposals.review_view import CitedText
    from cruxible_core.storage.capture_metadata import capture_envelope

    raw_claim = instance.blob_at(coordinate.git_oid, path)
    if raw_claim is None:
        raise ProjectionIntegrityError(f"accepted Claim source is unavailable: {path}")
    claim = parse_claim(raw_claim, path=path)

    # Read ClaimType + referent Subject shell(s) directly from ledger (size-checked first).
    ct_path = claim_type_path(claim.statement.predicate)
    needed_paths = [ct_path, claim.statement.subject.artifact_path]
    obj = claim.statement.object
    if isinstance(obj, SubjectClaimObject):
        needed_paths.append(obj.address.artifact_path)
    else:
        obj_of = getattr(obj, "of", None)
        if isinstance(obj_of, SubjectClaimObject):
            needed_paths.append(obj_of.address.artifact_path)
    unique_paths = tuple(dict.fromkeys(needed_paths))
    dep_entries = instance._ledger.list_tree_with_sizes(coordinate.git_oid, paths=unique_paths)
    guard.charge_tree_bytes(
        sum(max(0, int(e.size or 0)) for e in dep_entries),
        detail=f"Claim dependencies for {claim_id}",
    )
    dep_blobs = instance.blobs_at(coordinate.git_oid, unique_paths)
    if ct_path not in dep_blobs:
        raise ProposalIntegrityError(f"ClaimType is absent at coordinate: {ct_path}")
    claim_type = parse_claim_type(dep_blobs[ct_path], path=ct_path)

    # Verify referent shells parse cleanly and law evidence reproduces identically.
    small_tree: dict[str, bytes] = {path: raw_claim, **dep_blobs}
    _referent_digests(small_tree, claim)

    history_index = _claim_read_history_index(instance, coordinate=coordinate)
    law = history_index.law_evidence.get(path)
    if law is None:
        raise ProposalIntegrityError("accepted Claim has no reproducible Claim law evidence")
    rule = _reproduced_claim_adjudication_rule(
        claim_type=claim_type,
        evidence_digest=law.adjudication_rule_digest,
        history=history_index,
        law_digest=law.law_digest,
    )
    if law.verdict_result is not None:
        verify_claim_verdict_freshness(
            law.verdict_result,
            rule=rule,
            captures=law.verdict_captures,
        )

    # Merge any active live ClaimEvidenceAttachments for citations/captures/spans while
    # keeping unmerged ``claim`` for attestation ``claim_artifact_digest`` matching.
    effective_claim = _direct_ledger_claim_evidence_attachments(instance, coordinate, claim, guard)

    # Bound and read cited Capture envelopes and resolve their CaptureContracts.
    bodies = instance.body_store()
    cited_digests = tuple(
        dict.fromkeys(c.capture_digest for c in claim_citation_references(effective_claim))
    )
    envelopes_by_digest: dict[str, Any] = {}
    contract_digests: list[str] = []
    for digest in cited_digests:
        guard.before_citation_envelope(digest, bodies)
        try:
            env = capture_envelope(bodies, digest, access=_SERVICE_ACCESS)
        except CasError:
            envelopes_by_digest[digest] = None
            continue
        size = _stat_cas_size(digest, bodies)
        if size is not None:
            guard.record_retained_citation_envelope(digest, size)
        envelopes_by_digest[digest] = env
        contract_digests.append(env.capture_contract_digest)

    resolved_contracts_raw = _resolve_capture_contracts_direct(
        instance, coordinate, contract_digests, guard
    )
    contracts: dict[str, AcceptedCaptureContract] = {
        dig: found for dig, found in resolved_contracts_raw.items() if found is not None
    }

    admission_accounts = _claim_admission_accounts(
        instance,
        claim=effective_claim,
        tree=small_tree,
        law=law,
        bodies=bodies,
        coordinate=coordinate,
        claim_types={ct_path: claim_type},
        contracts=contracts,
        envelopes=envelopes_by_digest,
    )

    # C14 withholding over cited captures (zero projection).
    resolver = DirectLedgerCaptureAccessResolver(instance, coordinate, guard)
    withheld, _notice = resolver.withheld(
        [account.capture_digest for account in admission_accounts],
        access,
    )

    # Accepted attestations + door events.
    raw_attestations = _direct_ledger_claim_attestations(instance, coordinate, claim, guard)
    exact_attestations = accepted_claim_attestations(
        instance,
        coordinate=coordinate,
        tree=small_tree,
        claim=claim,
        envelopes=raw_attestations,
    )
    attestation_accounts = claim_attestation_accounts(
        instance,
        claim=claim,
        claim_type=claim_type,
        exact_attestations=exact_attestations,
        admission_accounts=admission_accounts,
        evaluation_time=evaluation_time,
    )

    names = CaptureContractNames(instance, coordinate)
    spans = sorted(
        {
            (span.content_digest, span.start_byte, span.end_byte)
            for mapping in effective_claim.backing.source_mappings
            for span in mapping.spans
        }
    )
    cited = CitedText(instance, access, withheld=False)
    captures: list[GetCaptureEvidence] = []
    for account in admission_accounts:
        version = names.version_of(account.capture_contract_digest)
        erasure = None
        byte_length: int | None = None
        envelope = envelopes_by_digest.get(account.capture_digest)
        if envelope is None:
            guard.before_citation_envelope(account.capture_digest, bodies)
            envelope = capture_envelope(bodies, account.capture_digest, access=_SERVICE_ACCESS)
        if account.capture_digest in withheld:
            source = getattr(envelope.source, "source_identity", None)
            if source is None and version is not None:
                source = envelope.producer.qualified
            observed_at = envelope.observed_at
        else:
            erasure = erased_body(instance, envelope)
            source = getattr(envelope.source, "source_identity", None)
            if source is None and version is not None:
                source = envelope.producer.qualified
            observed_at = envelope.observed_at
            byte_length = envelope.commitment.byte_length
        shown = (
            None
            if account.capture_digest in withheld or erasure is not None or not spans
            else cited.citation(
                {"capture": account.capture_digest, "origin": account.citation_origin},
                [list(span) for span in spans],
            )
        )
        captures.append(
            GetCaptureEvidence(
                capture=capture_handle(account.capture_digest),
                citation_id=account.citation_id if include_citation_id else None,
                contract=account.capture_contract_identity,
                version=names.version_number(
                    account.capture_contract_identity, account.capture_contract_digest
                ),
                source=str(source or "unknown"),
                observed_at=observed_at,
                role=account.citation_role,
                origin=account.citation_origin,
                status=account.status,
                byte_length=byte_length,
                erased=(
                    None
                    if erasure is None
                    else GetCaptureErasure(
                        by=erasure.erased_by, at=erasure.erased_at, because=erasure.because
                    )
                ),
                passage=None if shown is None else shown.text,
                passage_truncated=False if shown is None else shown.text_truncated,
            )
        )
    attestations = tuple(
        GetAttestationEvidence(
            stance=item.stance,
            principal=item.principal,
            at=item.attested_at,
            current=item.current,
            record=item.record,
            basis=item.basis,
            counts=item.counts,
            counts_reason=item.counts_reason,
            event=item.event_digest,
            rule=item.rule_id,
        )
        for item in attestation_accounts
    )
    return GetEvidence(
        value=_artifact_value(claim),
        captures=tuple(captures),
        attestations=attestations,
        rationale=_claim_rationale(instance, coordinate, claim_id),
    )


def try_narrow_direct_ledger_get(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    *,
    request: Any,
    evaluation_time: datetime,
    access: BodyAccessContext,
    extended: bool,
) -> tuple[Any, str | None] | None:
    """Serve narrow point reads on an evicted coordinate directly from the ledger tree.

    Returns ``(GetResult, consumed_path)`` when handled directly without
    building a projection piece, or ``None`` if the request requires general
    resolution / fallback handling.
    """
    from cruxible_client.contracts import AcceptedCoordinate as ClientCoordinate
    from cruxible_client.contracts.get_reads import GetCoordinate, GetResult
    from cruxible_core.service.claims.shorten_payloads import shorten_get_result

    if request.detail not in {"evidence"}:
        return None
    budget = instance.historical_projections.budget
    if not budget.prefer_direct_ledger and not budget.direct_ledger_exact_lookups:
        return None
    if not needs_historical_rebuild(instance, coordinate):
        return None

    started = time.monotonic()
    verified = verify_direct_ledger_coordinate(instance, coordinate)
    guard = DirectLedgerBudgetGuard(
        instance,
        verified,
        budget=budget,
        narrow=True,
        reason="narrow_direct_ledger_get",
    )
    resolved_claim = resolve_narrow_claim_ref_direct(
        instance,
        verified,
        request.ref,
        surface=request.surface,
        guard=guard,
    )
    if resolved_claim is None:
        return None
    claim_id, path = resolved_claim
    evidence = direct_ledger_claim_evidence(
        instance,
        verified,
        claim_id=claim_id,
        path=path,
        evaluation_time=evaluation_time,
        access=access,
        include_citation_id=extended,
        guard=guard,
    )
    served = AcceptedCoordinate.from_internal(verified)
    with instance.accepted_history_reader(at=served) as history:
        generation = int(history.sequence)
    fields: dict[str, Any] = {"evidence": evidence}
    if request.full_coordinate:
        fields["accepted_coordinate"] = ClientCoordinate.model_validate(
            served.model_dump(mode="json")
        )
    wall_ms = (time.monotonic() - started) * 1000.0
    instance.historical_projections.record_direct_ledger_event(
        directory=_projection_directory(instance),
        coordinate=verified,
        reason="narrow_direct_ledger_get",
        outcome="direct_ledger",
        wall_ms=wall_ms,
        scanned_bytes=guard.scanned_bytes,
        estimated_memory_bytes=guard.peak_estimated_memory_bytes,
        retained_citation_bytes=guard.retained_citation_bytes,
        detail=f"claim={claim_id} detail={request.detail}",
    )
    result = GetResult(
        ref=claim_id,
        kind="claim",
        detail=request.detail,
        coordinate=GetCoordinate(git_oid=served.git_oid[:12], generation=generation),
        evaluation_time=evaluation_time,
        **fields,
    )
    if not request.full_ids:
        result = shorten_get_result(result)
    return result, path


# -- General bounded direct-ledger scoped handle (zero disk files/pieces) ------


@dataclass(frozen=True)
class DirectLedgerReadScope:
    """Declares the minimal semantic subtrees needed by one general historical read."""

    tree_prefixes: tuple[str, ...]
    #: Exact canonical Subject paths targeted by a point read (resolved via
    #: coordinate-bounded ``artifact_links`` instead of scanning all Claims).
    target_subject_paths: frozenset[str] = field(default_factory=frozenset)
    #: Raw Claim refs (bare, ``Claim:``-qualified, or ``CLM-`` prefixes) targeted
    #: by a point or batch read.
    target_claim_ids: frozenset[str] = field(default_factory=frozenset)
    #: Subject kinds targeted by a kind-scoped query or alias fallback.
    target_subject_kinds: frozenset[str] = field(default_factory=frozenset)
    #: When True and none of ``target_subject_paths`` exist at the coordinate,
    #: fall back to ``target_subject_kinds`` for alias/key lookup parity.
    allow_alias_fallback: bool = False
    include_citations: bool = True
    include_backlinks: bool = True
    query_only: bool = True
    #: When True, this scope targets an O(1) exact historical lookup eligible
    #: for production default direct-ledger routing (zero projection builds).
    exact_lookup: bool = False
    label: str = "general_direct_ledger_read"


def _canonical_tree_prefix(pattern: str) -> str:
    raw = pattern.removeprefix("^")
    if "/" in raw:
        return raw.split("/", 1)[0].replace("\\.", ".")
    return raw.removesuffix("$").replace("\\.", ".")


#: Canonical ledger tree prefix for every registered semantic artifact kind,
#: derived directly from ``ARTIFACT_KINDS`` so scope lists can never drift.
_ARTIFACT_KIND_PREFIXES: dict[str, str] = {
    entry.kind: _canonical_tree_prefix(entry.pattern.pattern)
    for entry in ARTIFACT_KINDS.entries()
    if entry.kind != "changeset"
}

_BASE_VOCABULARY_PREFIXES: tuple[str, ...] = tuple(
    dict.fromkeys(
        _ARTIFACT_KIND_PREFIXES[kind]
        for kind in (
            "principal",
            "approval-policy",
            "procedure-runtime-policy",
            "subject-kind",
            "claim-type",
            "capture-contract",
            "provider",
        )
    )
)

_ALL_SEMANTIC_PREFIXES: tuple[str, ...] = tuple(
    dict.fromkeys((*_BASE_VOCABULARY_PREFIXES, *_ARTIFACT_KIND_PREFIXES.values()))
)

#: Bulk artifact families indexed via ``history.sqlite3`` ``artifact_links`` so
#: point and kind-scoped historical reads never scan the full tree population.
_BULK_INDEXED_PREFIXES = frozenset(
    {
        _ARTIFACT_KIND_PREFIXES["subject"],
        _ARTIFACT_KIND_PREFIXES["claim"],
        _ARTIFACT_KIND_PREFIXES["attestation"],
        _ARTIFACT_KIND_PREFIXES["claim-evidence"],
        _ARTIFACT_KIND_PREFIXES["note"],
        _ARTIFACT_KIND_PREFIXES["document"],
    }
)


def scope_for_sql() -> DirectLedgerReadScope:
    """Compute the bounded direct-ledger scope for read-only ``cx.sql`` queries.

    ``query_only=False`` allows ``execute_bounded_sql`` to create per-query
    nonce ``TEMP VIEW``s immediately before installing its read-only SQLite
    authorizer on the throwaway in-memory connection.
    """

    return DirectLedgerReadScope(
        tree_prefixes=_ALL_SEMANTIC_PREFIXES,
        include_citations=True,
        include_backlinks=False,
        query_only=False,
        label="sql_direct_ledger",
    )


def scope_for_query(request: Any) -> DirectLedgerReadScope:
    """Compute the minimal semantic tree scope for one ``QueryRequest``."""

    kind = getattr(request, "kind", None)
    mode_name = getattr(request, "name", None)
    mode_spec = getattr(request, "spec", None)
    if mode_name is not None or mode_spec is not None or kind is None:
        return DirectLedgerReadScope(
            tree_prefixes=_ALL_SEMANTIC_PREFIXES,
            label="query_direct_ledger",
        )
    if kind in {"ClaimType", "Procedure"}:
        prefixes = (
            *_BASE_VOCABULARY_PREFIXES,
            _ARTIFACT_KIND_PREFIXES["procedure"],
            _ARTIFACT_KIND_PREFIXES["document"],
            _ARTIFACT_KIND_PREFIXES["exhaust-promotion"],
        )
        return DirectLedgerReadScope(tree_prefixes=prefixes, label=f"query_artifact_{kind}")
    if kind in {
        "Trigger",
        "Line",
        "Source",
        "Document",
        "Runbook",
        "QueryDefinition",
        "CaptureContract",
        "SubjectKind",
        "Contract",
        "Capability",
        "ResolutionContract",
        "Mandate",
        "Provider",
    }:
        return DirectLedgerReadScope(
            tree_prefixes=_ALL_SEMANTIC_PREFIXES,
            label=f"query_listed_{kind}",
        )
    # Compact Subject-kind query: needs vocabulary + subjects + claims + attestations
    # + claim-evidence (NEVER changesets/ or cards/). When follow/named-query is present,
    # keep all kinds' claims so cross-kind joins preserve exact parity.
    follows = getattr(request, "follow", ()) or ()
    where = getattr(request, "where", ()) or ()
    contains = getattr(request, "contains", None)
    needs_cross_kind = bool(follows or getattr(request, "query", None))
    prefixes = (
        *_BASE_VOCABULARY_PREFIXES,
        _ARTIFACT_KIND_PREFIXES["subject"],
        _ARTIFACT_KIND_PREFIXES["claim"],
        _ARTIFACT_KIND_PREFIXES["attestation"],
        _ARTIFACT_KIND_PREFIXES["claim-evidence"],
        _ARTIFACT_KIND_PREFIXES["query-definition"],
    )
    if not needs_cross_kind and contains is None and where:
        exact_subject_ids: list[str] = []
        has_other_slash_ref = False
        for item in where:
            field_name = getattr(item, "field", None)
            operator = getattr(item, "operator", None)
            value = getattr(item, "value", None)
            if field_name == "subject_id" and operator == "eq" and isinstance(value, str) and value:
                exact_subject_ids.append(value)
            elif (
                field_name == "subject_id"
                and operator == "in"
                and isinstance(value, (tuple, list))
                and value
                and all(isinstance(v, str) and v for v in value)
            ):
                exact_subject_ids.extend(value)
            elif operator in {"eq", "ne", "in"}:
                vals = value if isinstance(value, (tuple, list)) else (value,)
                if any(isinstance(v, str) and "/" in v for v in vals):
                    has_other_slash_ref = True
        if exact_subject_ids and not has_other_slash_ref:
            return DirectLedgerReadScope(
                tree_prefixes=prefixes,
                target_subject_paths=frozenset(
                    f"subjects/{kind}/{sid}.json" for sid in dict.fromkeys(exact_subject_ids)
                ),
                target_subject_kinds=frozenset({str(kind)}),
                allow_alias_fallback=True,
                include_backlinks=False,
                exact_lookup=True,
                label=f"query_exact_subject_{kind}",
            )
        if has_other_slash_ref:
            needs_cross_kind = True
    return DirectLedgerReadScope(
        tree_prefixes=prefixes,
        target_subject_kinds=frozenset() if needs_cross_kind else frozenset({str(kind)}),
        include_backlinks=False,
        label=f"query_kind_{kind}",
    )


def scope_for_get(request: Any) -> DirectLedgerReadScope:
    """Compute the minimal semantic tree scope for one ``GetRequest``."""

    ref = str(getattr(request, "ref", "")).strip()
    detail = str(getattr(request, "detail", "summary"))
    full_claim_graph = detail == "dependents"
    # Exact Claim artifact path: require canonical shard equality; wrong-shard paths
    # can never exist as accepted Claims so avoid scanning bulk subtrees.
    if ref.startswith("claims/") and ref.endswith(".json"):
        match = _CLAIM_PATH_RE.fullmatch(ref)
        if match is None or ref != claim_path(match.group(1)):
            return DirectLedgerReadScope(
                tree_prefixes=_BASE_VOCABULARY_PREFIXES,
                include_citations=False,
                include_backlinks=False,
                exact_lookup=True,
                label=f"get_claim_invalid_path_{detail}",
            )
        cid = match.group(1)
        prefixes = (
            *_BASE_VOCABULARY_PREFIXES,
            _ARTIFACT_KIND_PREFIXES["subject"],
            _ARTIFACT_KIND_PREFIXES["claim"],
            _ARTIFACT_KIND_PREFIXES["attestation"],
            _ARTIFACT_KIND_PREFIXES["claim-evidence"],
            _ARTIFACT_KIND_PREFIXES["procedure"],
        )
        return DirectLedgerReadScope(
            tree_prefixes=prefixes,
            target_claim_ids=frozenset() if full_claim_graph else frozenset({cid}),
            include_backlinks=False,
            exact_lookup=not full_claim_graph,
            label=f"get_claim_{detail}",
        )
    # Exact Subject ref: canonical artifact path (`subjects/<kind>/<id>.json`),
    # or shorthand `<kind>/<id>` / `<kind>/<id>#<field>` (including `.json`-suffixed IDs).
    base_ref = ref.split("#", 1)[0].removeprefix("Subject:").removeprefix("@")
    subject_scope: tuple[str, str, bool] | None = None
    if base_ref.startswith("subjects/") and base_ref.endswith(".json"):
        inner = base_ref[len("subjects/") : -len(".json")]
        if "/" in inner:
            kind, _sep, sid = inner.partition("/")
            if kind and sid and ":" not in kind:
                subject_scope = (kind, base_ref, False)
    elif "/" in base_ref and not base_ref.startswith(("claims/", "subjects/", "refs/", "sha256:")):
        kind, _sep, sid = base_ref.partition("/")
        if kind and sid and ":" not in kind and ("." in kind or not base_ref.endswith(".json")):
            subject_scope = (kind, f"subjects/{kind}/{sid}.json", True)
    if subject_scope is not None:
        kind, subject_artifact_path, allow_alias = subject_scope
        prefixes = (
            *_BASE_VOCABULARY_PREFIXES,
            _ARTIFACT_KIND_PREFIXES["subject"],
            _ARTIFACT_KIND_PREFIXES["claim"],
            _ARTIFACT_KIND_PREFIXES["attestation"],
            _ARTIFACT_KIND_PREFIXES["claim-evidence"],
            _ARTIFACT_KIND_PREFIXES["note"],
            _ARTIFACT_KIND_PREFIXES["document"],
            _ARTIFACT_KIND_PREFIXES["procedure"],
        )
        # Backlinks/notes check global `changed_since_cited` across all backlinks
        # for a `(source_id, section)`, so keep them on wide/fallback routing.
        is_exact_subject = not full_claim_graph and detail not in {"backlinks", "notes"}
        return DirectLedgerReadScope(
            tree_prefixes=prefixes,
            target_subject_paths=(
                frozenset() if full_claim_graph else frozenset({subject_artifact_path})
            ),
            target_subject_kinds=frozenset() if full_claim_graph else frozenset({kind}),
            allow_alias_fallback=allow_alias and not full_claim_graph,
            include_backlinks=detail in {"summary", "backlinks", "notes"},
            exact_lookup=is_exact_subject,
            label=f"get_subject_{detail}",
        )
    if base_ref.startswith(("CLM-", "Claim:CLM-")):
        cid = base_ref.removeprefix("Claim:")
        prefixes = (
            *_BASE_VOCABULARY_PREFIXES,
            _ARTIFACT_KIND_PREFIXES["subject"],
            _ARTIFACT_KIND_PREFIXES["claim"],
            _ARTIFACT_KIND_PREFIXES["attestation"],
            _ARTIFACT_KIND_PREFIXES["claim-evidence"],
            _ARTIFACT_KIND_PREFIXES["procedure"],
        )
        return DirectLedgerReadScope(
            tree_prefixes=prefixes,
            target_claim_ids=frozenset() if full_claim_graph else frozenset({cid}),
            include_backlinks=False,
            exact_lookup=not full_claim_graph,
            label=f"get_claim_{detail}",
        )
    return DirectLedgerReadScope(
        tree_prefixes=_ALL_SEMANTIC_PREFIXES,
        label=f"get_general_{detail}",
    )


def scope_for_claim_reads(
    *,
    subject_paths: Sequence[str] = (),
    claim_ids: Sequence[str] = (),
) -> DirectLedgerReadScope:
    """Compute the minimal semantic tree scope for claim values/batch reads."""

    prefixes: list[str] = [
        *_BASE_VOCABULARY_PREFIXES,
        _ARTIFACT_KIND_PREFIXES["subject"],
        _ARTIFACT_KIND_PREFIXES["claim"],
        _ARTIFACT_KIND_PREFIXES["attestation"],
        _ARTIFACT_KIND_PREFIXES["claim-evidence"],
    ]
    return DirectLedgerReadScope(
        tree_prefixes=tuple(dict.fromkeys(prefixes)),
        target_subject_paths=frozenset(subject_paths),
        target_claim_ids=frozenset(claim_ids),
        allow_alias_fallback=False,
        include_backlinks=False,
        exact_lookup=bool(subject_paths or claim_ids),
        label="claim_reads_direct_ledger",
    )


def _resolve_target_claim_entries(
    ledger: Any,
    git_oid: str,
    raw_claim_ids: Iterable[str],
) -> list[Any]:
    """Resolve full, ``Claim:``-qualified, or abbreviated Claim IDs via exact/shard lookups.

    Malformed or too-short IDs are skipped cleanly rather than raising
    ``ClaimFormatError`` so the downstream resolver produces its canonical refusal.
    """
    exact_paths: list[str] = []
    prefix_by_shard: dict[str, list[str]] = {}
    for raw_id in sorted(set(raw_claim_ids)):
        bare = str(raw_id).strip().removeprefix("Claim:")
        if _CLAIM_FULL_RE.fullmatch(bare):
            exact_paths.append(claim_path(bare))
        elif _CLAIM_PREFIX_RE.fullmatch(bare):
            shard = bare[4:6]
            prefix_by_shard.setdefault(shard, []).append(f"claims/{shard}/{bare}")
    found: dict[str, Any] = {}
    if exact_paths:
        for entry in ledger.list_tree_with_sizes(git_oid, paths=tuple(dict.fromkeys(exact_paths))):
            found[entry.path] = entry
    for shard, prefixes in sorted(prefix_by_shard.items()):
        shard_entries = ledger.list_tree_with_sizes(git_oid, paths=(f"claims/{shard}",))
        for entry in shard_entries:
            if entry.path.endswith(".json") and any(
                entry.path.startswith(prefix) for prefix in prefixes
            ):
                found[entry.path] = entry
    return list(found.values())


def _sqlite_memory_usage_bytes(conn: sqlite3.Connection) -> int:
    """Measure resident in-memory SQLite main + temp pages with temp/journal headroom."""
    page_size_row = conn.execute("PRAGMA main.page_size").fetchone()
    page_count_row = conn.execute("PRAGMA main.page_count").fetchone()
    main_bytes = (
        int(page_size_row[0]) * int(page_count_row[0]) if page_size_row and page_count_row else 0
    )
    temp_bytes = 0
    try:
        temp_ps = conn.execute("PRAGMA temp.page_size").fetchone()
        temp_pc = conn.execute("PRAGMA temp.page_count").fetchone()
        if temp_ps and temp_pc:
            temp_bytes = int(temp_ps[0]) * int(temp_pc[0])
    except sqlite3.Error:
        pass
    return (main_bytes + temp_bytes) * _SQLITE_TEMP_AND_JOURNAL_MULTIPLIER


def _build_scoped_in_memory_handle(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    *,
    scope: DirectLedgerReadScope,
    guard: DirectLedgerBudgetGuard,
    fallback_reason: str,
    emit_notice: bool,
) -> tuple[ProjectionHandle, str | None]:
    """Assemble a throwaway, strictly bounded in-memory ``ProjectionHandle``.

    For narrow Subject, Claim, or Subject-kind scopes, uses the coordinate-bounded
    ``artifact_links`` index in ``history.sqlite3`` to read only matching Claims,
    pair subjects, referenced Subjects, linked Notes/Documents, and Attestations
    (zero population-wide scans of ``claims/`` or ``attestations/``). Enforces
    ``guard`` before and during blob reads, emits the fallback notice BEFORE
    reading any blobs, configures ``PRAGMA temp_store = MEMORY``, and writes
    ZERO files to disk.
    """
    from cruxible_core.indexes.typed_sqlite import (
        complete_schema_sql,
        parse_static_owners,
        replace_rows,
    )

    verified = verify_direct_ledger_coordinate(instance, coordinate)
    ledger = instance._ledger
    at = AcceptedCoordinate.from_internal(verified)

    sources: dict[str, bytes] = {}
    checked_missing: set[str] = set()

    def _emit_fallback_notice(*, scanned_bytes: int, claim_entries: int) -> str | None:
        if not emit_notice:
            return None
        msg = format_direct_ledger_fallback_notice(verified, reason=fallback_reason)
        record_direct_ledger_notice(msg)
        instance.historical_projections.notify_direct_ledger_fallback(msg)
        logger.info(
            "historical_read_direct_ledger_fallback",
            instance_id=verified.instance_id,
            git_oid=verified.git_oid[:12],
            reason=fallback_reason,
            scope=scope.label,
            scanned_bytes=scanned_bytes,
            claim_entries=claim_entries,
            estimated_memory_bytes=guard.peak_estimated_memory_bytes,
        )
        return msg

    def _read_entries(entries_to_read: Sequence[Any]) -> dict[str, bytes]:
        loaded: dict[str, bytes] = {}
        ordered = [e for e in entries_to_read if e.path not in sources]
        for start in range(0, len(ordered), _DIRECT_LEDGER_BLOB_BATCH):
            chunk = ordered[start : start + _DIRECT_LEDGER_BLOB_BATCH]
            blobs = instance.blobs_at(verified.git_oid, tuple(e.path for e in chunk))
            sources.update(blobs)
            loaded.update(blobs)
        return loaded

    def _fetch_extra_paths(paths: Iterable[str], *, detail: str) -> dict[str, bytes]:
        missing = sorted({p for p in paths if p and p not in sources and p not in checked_missing})
        if not missing:
            return {}
        extra_entries = ledger.list_tree_with_sizes(verified.git_oid, paths=tuple(missing))
        found_paths = {e.path for e in extra_entries}
        for p in missing:
            if p not in found_paths:
                checked_missing.add(p)
        if not extra_entries:
            return {}
        extra_bytes = sum(max(0, int(e.size or 0)) for e in extra_entries)
        extra_claims = sum(1 for e in extra_entries if e.path.startswith("claims/"))
        guard.charge_tree_bytes(extra_bytes, claim_count=extra_claims, detail=detail)
        return _read_entries(extra_entries)

    has_narrow_targets = bool(
        scope.target_subject_paths or scope.target_claim_ids or scope.target_subject_kinds
    )

    with instance.accepted_history_reader(at=at) as history:
        if not has_narrow_targets:
            # Unscoped read (e.g. cx.sql, cross-kind query, named query, dependents/why):
            # read only canonical semantic subtrees (never changesets/ or cards/).
            entries = ledger.list_tree_with_sizes(verified.git_oid, paths=scope.tree_prefixes)
            scanned_bytes = sum(max(0, int(e.size or 0)) for e in entries)
            claim_count = sum(1 for e in entries if e.path.startswith("claims/"))
            guard.charge_tree_bytes(
                scanned_bytes,
                claim_count=claim_count,
                detail=f"{scope.label} subtree scan",
            )
            notice = _emit_fallback_notice(scanned_bytes=scanned_bytes, claim_entries=claim_count)
            _read_entries(entries)
        else:
            # Coordinate-bounded indexed lookup: never scan all claims/ or attestations/.
            vocab_prefixes = tuple(
                p for p in scope.tree_prefixes if p not in _BULK_INDEXED_PREFIXES
            )
            initial_entries: dict[str, Any] = {}
            if vocab_prefixes:
                for entry in ledger.list_tree_with_sizes(verified.git_oid, paths=vocab_prefixes):
                    initial_entries[entry.path] = entry

            def _stage_paths(paths: Sequence[str]) -> None:
                pending = tuple(dict.fromkeys(p for p in paths if p and p not in initial_entries))
                if not pending:
                    return
                for entry in ledger.list_tree_with_sizes(verified.git_oid, paths=pending):
                    initial_entries[entry.path] = entry

            exact_subject_paths = scope.target_subject_paths
            if exact_subject_paths:
                subj_entries = ledger.list_tree_with_sizes(
                    verified.git_oid, paths=tuple(sorted(exact_subject_paths))
                )
                for entry in subj_entries:
                    initial_entries[entry.path] = entry
                if len(subj_entries) < len(exact_subject_paths) and scope.allow_alias_fallback:
                    exact_subject_paths = frozenset()

            if exact_subject_paths:
                hop1_claims = history.linked_paths(
                    target_keys=exact_subject_paths,
                    link_kinds=("claim_subject", "claim_object"),
                )
                _stage_paths(hop1_claims)
                if "notes" in scope.tree_prefixes:
                    _stage_paths(
                        history.linked_paths(
                            target_keys=exact_subject_paths,
                            link_kinds=("note_about",),
                        )
                    )
                if "documents" in scope.tree_prefixes:
                    _stage_paths(
                        history.linked_paths(
                            target_keys=exact_subject_paths,
                            link_kinds=("doc_about",),
                        )
                    )

            target_claim_entries: list[Any] = []
            if scope.target_claim_ids:
                target_claim_entries = _resolve_target_claim_entries(
                    ledger, verified.git_oid, scope.target_claim_ids
                )
                for entry in target_claim_entries:
                    initial_entries[entry.path] = entry

            kind_scoped_mode = bool(
                not exact_subject_paths
                and not scope.target_claim_ids
                and scope.target_subject_kinds
            )
            if kind_scoped_mode:
                kind_prefixes = tuple(f"subjects/{k}" for k in sorted(scope.target_subject_kinds))
                _stage_paths(kind_prefixes)
                _stage_paths(
                    history.linked_paths(
                        target_keys=scope.target_subject_kinds,
                        link_kinds=("claim_subject_kind",),
                    )
                )

            staged_list = list(initial_entries.values())
            initial_bytes = sum(max(0, int(e.size or 0)) for e in staged_list)
            initial_claims = sum(1 for e in staged_list if e.path.startswith("claims/"))
            guard.charge_tree_bytes(
                initial_bytes,
                claim_count=initial_claims,
                detail=f"{scope.label} bounded lookup",
            )
            notice = _emit_fallback_notice(
                scanned_bytes=initial_bytes, claim_entries=initial_claims
            )
            _read_entries(staged_list)

            # Follow-up 1: For targeted Claim reads, fetch slot contenders on the same
            # Subject(s), direct pin/backing dependents, and upstream pinned Claims.
            if target_claim_entries:
                claim_subjects: set[str] = set()
                claim_identities: set[str] = set()
                claim_digests: set[str] = set()
                upstream_claim_paths: set[str] = set()
                for entry in target_claim_entries:
                    raw = sources.get(entry.path)
                    if raw is None:
                        continue
                    parsed_c = parse_claim(raw, path=entry.path)
                    claim_subjects.add(parsed_c.statement.subject.artifact_path)
                    claim_identities.add(parsed_c.identity.qualified)
                    claim_digests.add(claim_artifact_digest(parsed_c).tagged)
                    for pin in parsed_c.pins:
                        if pin.target.kind == "Claim" and _CLAIM_FULL_RE.fullmatch(pin.target.name):
                            upstream_claim_paths.add(claim_path(pin.target.name))
                extra_claim_paths: set[str] = set(upstream_claim_paths)
                if claim_subjects:
                    extra_claim_paths.update(
                        history.linked_paths(
                            target_keys=claim_subjects,
                            link_kinds=("claim_subject",),
                        )
                    )
                if claim_identities:
                    extra_claim_paths.update(
                        history.linked_paths(
                            target_keys=claim_identities,
                            link_kinds=("claim_pin",),
                        )
                    )
                if claim_digests:
                    extra_claim_paths.update(
                        history.linked_paths(
                            target_keys=claim_digests,
                            link_kinds=("claim_input_digest",),
                        )
                    )
                _fetch_extra_paths(
                    extra_claim_paths, detail=f"{scope.label} claim contenders and dependents"
                )

            # Follow-up 2: For exact Subject point reads, discover pair-Subject kinds from
            # loaded vocabulary and pull only pair Subjects linked to this Subject.
            if exact_subject_paths:
                subject_valued_predicates: set[str] = set()
                for path, raw in sources.items():
                    if path.startswith("claim-types/"):
                        try:
                            ct = parse_claim_type(raw, path=path)
                        except Exception:
                            continue
                        if subject_value_kinds(ct.value):
                            subject_valued_predicates.add(ct.predicate)
                pair_kinds: set[str] = set()
                if subject_valued_predicates:
                    for path, raw in sources.items():
                        if path.startswith("subject-kinds/"):
                            try:
                                parsed_sk = parse_subject_kind(raw, path=path)
                            except Exception:
                                continue
                            if any(k in subject_valued_predicates for k in parsed_sk.keys):
                                pair_kinds.add(parsed_sk.subject_kind)
                if pair_kinds:
                    matched_pair_subjects: set[str] = set()
                    for path, raw in list(sources.items()):
                        if not path.startswith("claims/"):
                            continue
                        parsed_c = parse_claim(raw, path=path)
                        subj_path = parsed_c.statement.subject.artifact_path
                        if subj_path.startswith("subjects/"):
                            sk = subj_path[len("subjects/") :].split("/", 1)[0]
                            if sk in pair_kinds:
                                matched_pair_subjects.add(subj_path)
                    if matched_pair_subjects:
                        pair_claims = history.linked_paths(
                            target_keys=matched_pair_subjects,
                            link_kinds=("claim_subject",),
                        )
                        _fetch_extra_paths(
                            (*matched_pair_subjects, *pair_claims),
                            detail=f"{scope.label} pair subject claims",
                        )

            # Follow-up 3: Fetch every Subject referenced by loaded Claims (subject & object
            # endpoints) plus notes/documents for kind-scoped alias lookups.
            referenced_subjects: set[str] = set()
            for path, raw in list(sources.items()):
                if not path.startswith("claims/"):
                    continue
                parsed_c = parse_claim(raw, path=path)
                referenced_subjects.add(parsed_c.statement.subject.artifact_path)
                obj = parsed_c.statement.object
                if isinstance(obj, SubjectClaimObject):
                    referenced_subjects.add(obj.address.artifact_path)
                else:
                    obj_of = getattr(obj, "of", None)
                    if isinstance(obj_of, SubjectClaimObject):
                        referenced_subjects.add(obj_of.address.artifact_path)
            if referenced_subjects:
                _fetch_extra_paths(referenced_subjects, detail=f"{scope.label} referenced subjects")
            if kind_scoped_mode:
                loaded_subjects = [p for p in sources if p.startswith("subjects/")]
                if loaded_subjects:
                    extra_links: list[str] = []
                    if "notes" in scope.tree_prefixes:
                        extra_links.extend(
                            history.linked_paths(
                                target_keys=loaded_subjects,
                                link_kinds=("note_about",),
                            )
                        )
                    if "documents" in scope.tree_prefixes:
                        extra_links.extend(
                            history.linked_paths(
                                target_keys=loaded_subjects,
                                link_kinds=("doc_about",),
                            )
                        )
                    if extra_links:
                        _fetch_extra_paths(
                            extra_links, detail=f"{scope.label} linked notes and documents"
                        )

            # Follow-up 4: Fetch ONLY Attestations and ClaimEvidenceAttachments targeting
            # the loaded Claims.
            want_attestations = "attestations" in scope.tree_prefixes
            want_attachments = "claim-evidence" in scope.tree_prefixes
            if want_attestations or want_attachments:
                retained_claim_identities = sorted(
                    {
                        "Claim:" + path.rsplit("/", 1)[-1].removesuffix(".json")
                        for path in sources
                        if path.startswith("claims/")
                    }
                )
                if retained_claim_identities:
                    link_kinds: list[str] = []
                    if want_attestations:
                        link_kinds.append("attestation_claim")
                    if want_attachments:
                        link_kinds.append("claim_evidence_claim")
                    linked_paths = history.linked_paths(
                        target_keys=retained_claim_identities,
                        link_kinds=tuple(link_kinds),
                    )
                    _fetch_extra_paths(
                        linked_paths,
                        detail=f"{scope.label} claim attestations and evidence attachments",
                    )

        # 5. Populate a throwaway in-memory SQLite connection (ZERO files on disk!).
        conn = sqlite3.connect(":memory:")
        conn.execute("PRAGMA temp_store = MEMORY")
        conn.execute("PRAGMA journal_mode = MEMORY")
        conn.row_factory = sqlite3.Row
        try:
            conn.executescript(complete_schema_sql())
            digest_memo: dict[str, tuple[str, ...]] = {}

            def _resolve_digest(digest: str) -> tuple[str, ...]:
                found = digest_memo.get(digest)
                if found is None:
                    found = history.identities_for_digest(digest)
                    digest_memo[digest] = found
                return found

            def _indexed_revision(path: str, artifact_digest: str) -> int:
                return history.revision_of(path, artifact_digest)

            def _record_sqlite_with_temp(observed_bytes: int) -> None:
                guard.record_sqlite_memory(
                    max(0, int(observed_bytes)) * _SQLITE_TEMP_AND_JOURNAL_MULTIPLIER
                )

            parsed = parse_static_owners(
                sources,
                accepted=verified,
                indexed_revision=_indexed_revision,
            )
            req = AssemblerRequest(
                instance_id=verified.instance_id,
                repository_path=verified.repository_path,
                git_object_format=verified.git_object_format,
                git_oid=verified.git_oid,
                semantic_root=verified.semantic_root,
                generation_root=verified.generation_root,
                compiler_digest=verified.compiler.rule_digest,
                schema_version=verified.compiler.schema_version,
                output_staging_directory=str(_projection_directory(instance).resolve()),
            )
            replace_rows(
                conn,
                request=req,
                parsed=parsed,
                sources=sources,
                resolve_digest=_resolve_digest,
                bodies=instance._disk_body_store() if scope.include_citations else None,
                whole_checks=False,
                input_guard=guard,
                on_memory_check=_record_sqlite_with_temp,
            )
            conn.execute(
                "INSERT OR REPLACE INTO compiler_coordinates("
                "singleton, schema_version, compiler_digest) VALUES (1, ?, ?)",
                (verified.compiler.schema_version, verified.compiler.rule_digest),
            )
            conn.execute(
                "INSERT OR REPLACE INTO assembler_metadata("
                "singleton, implementation, contract_version) "
                "VALUES (1, 'direct-ledger-scoped', 1)"
            )
            conn.execute(
                "INSERT OR REPLACE INTO generation_metadata("
                "singleton, instance_id, git_object_format, git_oid, semantic_root, generation_root"
                ") VALUES (1, ?, ?, ?, ?, ?)",
                (
                    verified.instance_id,
                    verified.git_object_format,
                    verified.git_oid,
                    verified.semantic_root,
                    verified.generation_root,
                ),
            )
            conn.execute(
                "INSERT OR REPLACE INTO tree_inventory(singleton, file_count, byte_total) "
                "VALUES (1, ?, ?)",
                (len(sources), sum(len(raw) for raw in sources.values())),
            )
            conn.commit()
            guard.record_sqlite_memory(_sqlite_memory_usage_bytes(conn))
            if scope.query_only:
                conn.execute("PRAGMA query_only = ON")
        except BaseException:
            conn.close()
            raise

    synthetic_digest = "sha256:" + "0" * 64
    manifest = ProjectionManifest(
        storage_schema_version=PROJECTION_STORAGE_SCHEMA_VERSION,
        instance_id=verified.instance_id,
        git_object_format=verified.git_object_format,
        git_oid=verified.git_oid,
        semantic_root=verified.semantic_root,
        generation_root=verified.generation_root,
        compiler_digest=verified.compiler.rule_digest,
        schema_version=verified.compiler.schema_version,
        logical_digest=synthetic_digest,
        pieces=(
            MVCCProjectionPiece(
                ordinal=0,
                mvcc_gen=0,
                byte_length=0,
            ),
        ),
        row_counts={},
    )
    handle = ProjectionHandle(
        manifest_path=Path(":memory:"),
        manifest=manifest,
        piece_paths=(),
        connection=conn,
        accepted=verified,
    )
    handle._direct_ledger = True
    # Prevent nested ``with instance.bind_accepted_projection(coordinate):`` blocks
    # from closing the shared in-memory handle while the outer scope is active.
    handle._release = lambda _h: True
    instance._projection_sources(handle)
    return handle, notice


@contextlib.contextmanager
def direct_ledger_projection_context(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    *,
    scope: DirectLedgerReadScope,
    fallback_reason: str,
    emit_notice: bool = True,
) -> Iterator[str | None]:
    """Bind a bounded, throwaway in-memory direct-ledger handle for one request."""

    if active_direct_ledger_handle(instance, coordinate) is not None:
        yield None
        return

    started = time.monotonic()
    with instance._state_lock:
        history_generations = len(instance._recovered.history)
    directory = _projection_directory(instance)
    budget = instance.historical_projections.budget
    guard = DirectLedgerBudgetGuard(
        instance,
        coordinate,
        budget=budget,
        narrow=False,
        history_generations=history_generations,
        reason=scope.label,
    )
    has_narrow_targets = bool(
        scope.target_subject_paths or scope.target_claim_ids or scope.target_subject_kinds
    )
    partial_subjects = has_narrow_targets or ("subjects" not in scope.tree_prefixes)
    vocab_memo = getattr(instance, "query_vocabulary_memo", None)
    vocab_key = (
        coordinate.git_oid,
        coordinate.semantic_root,
        coordinate.generation_root,
        coordinate.compiler.rule_digest,
    )
    had_vocab_before = vocab_memo is not None and vocab_memo.get(vocab_key) is not None
    with instance.historical_projections.acquire_direct_ledger_slot(
        directory=directory,
        coordinate=coordinate,
        reason=scope.label,
    ):
        handle, notice = _build_scoped_in_memory_handle(
            instance,
            coordinate,
            scope=scope,
            guard=guard,
            fallback_reason=fallback_reason,
            emit_notice=emit_notice,
        )
        existing = _ACTIVE_DIRECT_LEDGER_HANDLES.get()
        updated = dict(existing) if existing is not None else {}
        key = _coordinate_key(instance, coordinate)
        updated[key] = handle
        token = _ACTIVE_DIRECT_LEDGER_HANDLES.set(updated)
        try:
            yield notice
        finally:
            _ACTIVE_DIRECT_LEDGER_HANDLES.reset(token)
            if partial_subjects and not had_vocab_before and vocab_memo is not None:
                vocab_memo.pop(vocab_key)
            handle._release = None
            handle.close()
            wall_ms = (time.monotonic() - started) * 1000.0
            instance.historical_projections.record_direct_ledger_event(
                directory=directory,
                coordinate=coordinate,
                reason=scope.label,
                outcome=(
                    "direct_ledger_fallback"
                    if fallback_reason in FALLBACK_ELIGIBLE_ERROR_CODES
                    else "direct_ledger"
                ),
                wall_ms=wall_ms,
                scanned_bytes=guard.scanned_bytes,
                estimated_memory_bytes=guard.peak_estimated_memory_bytes,
                retained_citation_bytes=guard.retained_citation_bytes,
                estimated_sqlite_memory_bytes=guard.extra_sqlite_memory_bytes,
                detail=f"reason={fallback_reason}",
            )


_T = TypeVar("_T")


def _is_eligible_exact_lookup(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    scope: DirectLedgerReadScope,
) -> bool:
    """Whether ``scope`` qualifies for default direct-ledger exact routing."""

    if not scope.exact_lookup:
        return False
    if scope.allow_alias_fallback and scope.target_subject_paths:
        # Shorthand `<kind>/<id>` (or exact `query` on `subject_id`): confirm
        # either an exact Subject path exists or its SubjectKind is declared at
        # this coordinate so non-Subject slash refs never misroute.
        probe_paths = tuple(
            dict.fromkeys(
                (
                    *sorted(scope.target_subject_paths),
                    *(f"subject-kinds/{kind}.json" for kind in sorted(scope.target_subject_kinds)),
                )
            )
        )
        if not instance._ledger.list_tree_with_sizes(coordinate.git_oid, paths=probe_paths):
            return False
    return True


def run_with_direct_ledger_fallback(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    *,
    scope_factory: Callable[[], DirectLedgerReadScope],
    operation: Callable[[], _T],
) -> tuple[_T, tuple[str, ...]]:
    """Run ``operation`` with default exact direct-ledger routing and bounded fallback.

    - Head, retained MVCC, and already-cached ephemeral coordinates run
      ``operation`` directly with zero fallback overhead.
    - When ``budget.prefer_direct_ledger`` is True on an evicted coordinate,
      skips projection assembly completely and runs on the direct-ledger path.
    - When ``budget.direct_ledger_exact_lookups`` is True (production default)
      and the read's scope is an eligible exact historical lookup, routes
      directly to the bounded direct-ledger path with zero projection builds.
    - Wide/general historical queries run on the bounded ephemeral projection
      coordinator (single reconstruction, concurrent sharing, short-lived cache);
      when a build refuses with memory or temp budget exceeded, emits a notice
      before slow work and automatically re-runs ``operation`` on the bounded
      direct-ledger path at the exact requested coordinate.
    - Integrity, coordinate, access, busy, and timeout refusals are never
      swallowed.
    """

    with collect_direct_ledger_notices() as notices:
        if not needs_historical_rebuild(instance, coordinate):
            return operation(), tuple(notices)
        budget = instance.historical_projections.budget
        scope = scope_factory()
        if budget.prefer_direct_ledger:
            with direct_ledger_projection_context(
                instance,
                coordinate,
                scope=scope,
                fallback_reason="direct_ledger_preferred",
                emit_notice=True,
            ):
                return operation(), tuple(notices)
        if budget.direct_ledger_exact_lookups and _is_eligible_exact_lookup(
            instance, coordinate, scope
        ):
            with direct_ledger_projection_context(
                instance,
                coordinate,
                scope=scope,
                fallback_reason="direct_ledger_exact",
                emit_notice=False,
            ):
                return operation(), tuple(notices)
        try:
            return operation(), tuple(notices)
        except ReadRefusalError as exc:
            if exc.error_code not in FALLBACK_ELIGIBLE_ERROR_CODES:
                raise
            # Evict any partial/stale state and continue automatically on direct ledger.
            with direct_ledger_projection_context(
                instance,
                coordinate,
                scope=scope,
                fallback_reason=exc.error_code,
                emit_notice=True,
            ):
                return operation(), tuple(notices)


__all__ = [
    "DirectLedgerBudgetGuard",
    "DirectLedgerCaptureAccessResolver",
    "DirectLedgerReadScope",
    "FALLBACK_ELIGIBLE_ERROR_CODES",
    "active_direct_ledger_handle",
    "collect_direct_ledger_notices",
    "direct_ledger_claim_evidence",
    "direct_ledger_projection_context",
    "estimate_direct_ledger_memory_bytes",
    "format_direct_ledger_fallback_notice",
    "needs_historical_rebuild",
    "record_direct_ledger_notice",
    "resolve_narrow_claim_ref_direct",
    "run_with_direct_ledger_fallback",
    "scope_for_claim_reads",
    "scope_for_get",
    "scope_for_query",
    "scope_for_sql",
    "try_narrow_direct_ledger_get",
    "verify_direct_ledger_coordinate",
]
