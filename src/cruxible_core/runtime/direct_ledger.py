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
import json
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
from cruxible_core.compiler.compiler import require_installed_compiler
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
    _PER_CITATION_ENVELOPE_OVERHEAD_BYTES,
    _PER_GENERATION_MEMORY_BYTES,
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
    return (
        base
        + max(0, scanned_bytes) * _TREE_MEMORY_AMPLIFICATION
        + per_claim
        + history
        + max(0, retained_citation_bytes)
        + max(0, extra_sqlite_memory_bytes)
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
    """Read accepted ClaimAttestation artifacts for one Claim directly from ledger."""

    entries = instance._ledger.list_tree_with_sizes(coordinate.git_oid, paths=("attestations",))
    if not entries:
        return ()
    total = sum(max(0, int(entry.size or 0)) for entry in entries)
    guard.charge_tree_bytes(total, detail="attestations subtree lookup")
    target_identity = claim.identity.qualified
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
    if value.startswith("Claim:"):
        claim_text = value.removeprefix("Claim:")
    elif value.startswith("CLM-"):
        claim_text = value
    elif (match := _CLAIM_PATH_RE.fullmatch(value)) is not None:
        claim_text = match.group(1)
    else:
        return None

    if _CLAIM_FULL_RE.fullmatch(claim_text):
        path = claim_path(claim_text)
        entries = instance._ledger.list_tree_with_sizes(coordinate.git_oid, paths=(path,))
        if not entries:
            raise _not_found("Claim", raw_ref, (), surface=surface)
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

    # Bound and read cited Capture envelopes and resolve their CaptureContracts.
    bodies = instance.body_store()
    cited_digests = tuple(dict.fromkeys(c.capture_digest for c in claim_citation_references(claim)))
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
        claim=claim,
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
            for mapping in claim.backing.source_mappings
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
    if not needs_historical_rebuild(instance, coordinate):
        return None

    started = time.monotonic()
    verified = verify_direct_ledger_coordinate(instance, coordinate)
    budget = instance.historical_projections.budget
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
    #: When set, stream ``claims/`` and keep only Claims touching these subjects
    #: (plus Claims referencing them as object or pair ends) or named Claim IDs.
    target_subject_paths: frozenset[str] = field(default_factory=frozenset)
    target_claim_ids: frozenset[str] = field(default_factory=frozenset)
    target_subject_kinds: frozenset[str] = field(default_factory=frozenset)
    include_citations: bool = True
    include_backlinks: bool = True
    query_only: bool = True
    label: str = "general_direct_ledger_read"


_BASE_VOCABULARY_PREFIXES: tuple[str, ...] = (
    "principals",
    "governance",
    "subject-kinds",
    "claim-types",
    "capture-contracts",
    "providers",
)

_ALL_SEMANTIC_PREFIXES: tuple[str, ...] = (
    *_BASE_VOCABULARY_PREFIXES,
    "subjects",
    "claims",
    "attestations",
    "documents",
    "notes",
    "queries",
    "procedures",
    "lines",
    "triggers",
    "sources",
    "contracts",
    "capabilities",
    "runbooks",
    "resolution-contracts",
    "mandates",
    "promotions",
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
        prefixes = (*_BASE_VOCABULARY_PREFIXES, "procedures", "documents", "promotions")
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
    # (NEVER changesets/ or cards/). When follow/named-query/dotted traversal is present,
    # keep all kinds' claims so cross-kind joins preserve exact parity.
    follows = getattr(request, "follow", ()) or ()
    where = getattr(request, "where", None) or {}
    select = getattr(request, "select", None) or ()
    order_by = getattr(request, "order_by", None) or ()
    has_dotted = (
        any("." in str(k) for k in where)
        or any("." in str(f) for f in select)
        or any("." in str(f) for f in order_by)
    )
    needs_cross_kind = bool(follows or getattr(request, "query", None) or has_dotted)
    prefixes = (
        *_BASE_VOCABULARY_PREFIXES,
        "subjects",
        "claims",
        "attestations",
        "queries",
    )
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
    # Exact Subject ref (kind/id or kind/id#field)
    base_ref = ref.split("#", 1)[0].removeprefix("Subject:").removeprefix("@")
    if (
        "/" in base_ref
        and not base_ref.startswith(("claims/", "subjects/", "refs/", "sha256:"))
        and not base_ref.endswith(".json")
    ):
        kind, _sep, sid = base_ref.partition("/")
        if kind and sid and ":" not in kind:
            prefixes = (
                *_BASE_VOCABULARY_PREFIXES,
                "subjects",
                "claims",
                "attestations",
                "notes",
                "documents",
                "procedures",
            )
            full_claim_graph = detail in {"dependents", "why"}
            return DirectLedgerReadScope(
                tree_prefixes=prefixes,
                target_subject_paths=(
                    frozenset() if full_claim_graph else frozenset({f"subjects/{kind}/{sid}.json"})
                ),
                target_subject_kinds=frozenset() if full_claim_graph else frozenset({kind}),
                include_backlinks=detail in {"summary", "backlinks", "notes"},
                label=f"get_subject_{detail}",
            )
    if base_ref.startswith(("CLM-", "Claim:CLM-")):
        cid = base_ref.removeprefix("Claim:")
        prefixes = (
            *_BASE_VOCABULARY_PREFIXES,
            "subjects",
            "claims",
            "attestations",
            "procedures",
        )
        full_claim_graph = detail in {"dependents", "why"}
        return DirectLedgerReadScope(
            tree_prefixes=prefixes,
            target_claim_ids=(
                frozenset({cid})
                if (not full_claim_graph and _CLAIM_FULL_RE.fullmatch(cid))
                else frozenset()
            ),
            include_backlinks=False,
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

    prefixes: list[str] = [*_BASE_VOCABULARY_PREFIXES, "claims", "attestations"]
    if subject_paths:
        prefixes.extend(subject_paths)
        prefixes.append("subjects")
    else:
        prefixes.append("subjects")
    return DirectLedgerReadScope(
        tree_prefixes=tuple(dict.fromkeys(prefixes)),
        target_subject_paths=frozenset(subject_paths),
        target_claim_ids=frozenset(claim_ids),
        include_backlinks=False,
        label="claim_reads_direct_ledger",
    )


def _claim_blob_matches_scope(
    raw: bytes,
    path: str,
    *,
    target_subjects: frozenset[str],
    target_kinds: frozenset[str],
    target_claim_ids: frozenset[str],
    pair_subject_paths: frozenset[str],
) -> bool:
    """Fast JSON check deciding whether one Claim blob belongs in the scoped view."""

    if not target_subjects and not target_kinds and not target_claim_ids:
        return True
    cid = path.rsplit("/", 1)[-1].removesuffix(".json")
    if cid in target_claim_ids:
        return True
    try:
        doc = json.loads(raw)
    except ValueError:
        return True  # let canonical parser raise exact integrity error
    stmt = doc.get("statement")
    if not isinstance(stmt, dict):
        return True
    subj = stmt.get("subject")
    subj_path = subj.get("artifact_path") if isinstance(subj, dict) else None
    if isinstance(subj_path, str):
        if subj_path in target_subjects or subj_path in pair_subject_paths:
            return True
        if target_kinds and subj_path.startswith("subjects/"):
            subj_kind = subj_path[len("subjects/") :].split("/", 1)[0]
            if subj_kind in target_kinds:
                return True
    obj = stmt.get("object")
    if isinstance(obj, dict):
        addr = obj.get("address")
        obj_path = addr.get("artifact_path") if isinstance(addr, dict) else None
        if isinstance(obj_path, str) and obj_path in target_subjects:
            return True
    if target_claim_ids:
        # Keep potential contenders or dependents of target claims by checking pins/backing.
        backing = doc.get("backing")
        if isinstance(backing, dict) and backing.get("input_claim_digests"):
            return True
        pins = doc.get("pins")
        if isinstance(pins, list):
            for pin in pins:
                if isinstance(pin, dict):
                    tgt = pin.get("target")
                    if isinstance(tgt, dict) and tgt.get("name") in target_claim_ids:
                        return True
    return False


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

    Reads only the declared semantic subtrees (never ``changesets/`` or
    ``cards/``), enforces ``guard`` before and during blob reads, emits the
    fallback notice BEFORE reading blobs, and writes ZERO files to disk.
    """
    from cruxible_core.indexes.typed_sqlite import (
        complete_schema_sql,
        parse_static_owners,
        replace_rows,
    )

    verified = verify_direct_ledger_coordinate(instance, coordinate)
    ledger = instance._ledger

    # 1. Hash-checked subtree listing with declared sizes (never touches changesets/ or cards/).
    entries = ledger.list_tree_with_sizes(verified.git_oid, paths=scope.tree_prefixes)
    scanned_bytes = sum(max(0, int(e.size or 0)) for e in entries)
    claim_entries = [e for e in entries if e.path.startswith("claims/")]
    non_claim_entries = [e for e in entries if not e.path.startswith("claims/")]

    # Pre-read memory admission check BEFORE emitting notice or reading blobs!
    guard.charge_tree_bytes(
        scanned_bytes,
        claim_count=len(claim_entries),
        detail=f"{scope.label} subtree scan",
    )

    # 2. Emit notice BEFORE starting the slower blob read / in-memory index work.
    notice: str | None = None
    if emit_notice:
        notice = format_direct_ledger_fallback_notice(verified, reason=fallback_reason)
        record_direct_ledger_notice(notice)
        instance.historical_projections.notify_direct_ledger_fallback(notice)
        logger.info(
            "historical_read_direct_ledger_fallback",
            instance_id=verified.instance_id,
            git_oid=verified.git_oid[:12],
            reason=fallback_reason,
            scope=scope.label,
            scanned_bytes=scanned_bytes,
            claim_entries=len(claim_entries),
            estimated_memory_bytes=guard.peak_estimated_memory_bytes,
        )

    # 3. Read non-claim blobs in bounded chunks.
    sources: dict[str, bytes] = {}
    for start in range(0, len(non_claim_entries), _DIRECT_LEDGER_BLOB_BATCH):
        chunk = non_claim_entries[start : start + _DIRECT_LEDGER_BLOB_BATCH]
        blobs = instance.blobs_at(verified.git_oid, tuple(e.path for e in chunk))
        sources.update(blobs)

    # If targeting a single Subject by exact path that doesn't exist directly (alias or
    # key lookup), keep all subjects/claims of that kind so alias/key resolution matches 100%.
    target_subjects = scope.target_subject_paths
    target_kinds = scope.target_subject_kinds
    if target_subjects and not any(p in sources for p in target_subjects):
        # Could be an alias/key ref; keep all claims of the kind (and subjects of that kind).
        target_subjects = frozenset()

    # If targeting exact Claim ID(s), read those first so we also keep contenders on
    # the same (subject_path, predicate) slot!
    extra_target_subjects: set[str] = set(target_subjects)
    if scope.target_claim_ids:
        direct_claim_paths = [claim_path(cid) for cid in scope.target_claim_ids]
        target_claim_blobs = instance.blobs_at(verified.git_oid, tuple(direct_claim_paths))
        for cpath, raw in target_claim_blobs.items():
            sources[cpath] = raw
            parsed_c = parse_claim(raw, path=cpath)
            extra_target_subjects.add(parsed_c.statement.subject.artifact_path)
    effective_target_subjects = frozenset(extra_target_subjects)

    # Discover pair Subject kinds (keyed by Subject-valued key ClaimTypes) when scoping to
    # a single Subject so pair cards stay exact without retaining unrelated regular kinds.
    subject_valued_predicates: set[str] = set()
    if effective_target_subjects and target_kinds:
        for path, raw in sources.items():
            if path.startswith("claim-types/"):
                try:
                    ct_doc = json.loads(raw)
                except ValueError:
                    continue
                obj_spec = ct_doc.get("object") if isinstance(ct_doc, dict) else None
                if isinstance(obj_spec, dict) and obj_spec.get("kind") == "subject":
                    pred = ct_doc.get("predicate")
                    if isinstance(pred, str):
                        subject_valued_predicates.add(pred)
    pair_kinds: set[str] = set()
    if effective_target_subjects and subject_valued_predicates:
        for path, raw in sources.items():
            if path.startswith("subject-kinds/"):
                try:
                    sk_doc = json.loads(raw)
                except ValueError:
                    continue
                keys = sk_doc.get("keys") if isinstance(sk_doc, dict) else None
                if isinstance(keys, list) and any(k in subject_valued_predicates for k in keys):
                    pair_kinds.add(path.removeprefix("subject-kinds/").removesuffix(".json"))
    pair_subject_paths: set[str] = set()
    if pair_kinds:
        for path in sources:
            if path.startswith("subjects/"):
                sk = path[len("subjects/") :].split("/", 1)[0]
                if sk in pair_kinds:
                    pair_subject_paths.add(path)

    # 4. Stream claims/ in bounded batches, retaining only claims matching scope!
    #    When scope has no narrow subject filter (e.g. general query), filter by target_kinds.
    filter_active = bool(
        effective_target_subjects or scope.target_claim_ids or (target_kinds and not pair_kinds)
    )
    for start in range(0, len(claim_entries), _DIRECT_LEDGER_BLOB_BATCH):
        chunk = claim_entries[start : start + _DIRECT_LEDGER_BLOB_BATCH]
        blobs = instance.blobs_at(verified.git_oid, tuple(e.path for e in chunk))
        if not filter_active:
            sources.update(blobs)
            continue
        for cpath, raw in blobs.items():
            if cpath in sources or _claim_blob_matches_scope(
                raw,
                cpath,
                target_subjects=effective_target_subjects,
                target_kinds=target_kinds if not effective_target_subjects else frozenset(),
                target_claim_ids=scope.target_claim_ids,
                pair_subject_paths=frozenset(pair_subject_paths),
            ):
                sources[cpath] = raw

    # Prune attestations to only those for retained Claims (saves work & memory).
    retained_claim_identities = {
        "Claim:" + path.rsplit("/", 1)[-1].removesuffix(".json")
        for path in sources
        if path.startswith("claims/")
    }
    for path in list(sources):
        if path.startswith("attestations/"):
            att = parse_accepted_attestation(sources[path], path=path)
            if att.statement.claim_identity.qualified not in retained_claim_identities:
                del sources[path]

    # 5. Populate a throwaway in-memory SQLite connection (ZERO files on disk!).
    at = AcceptedCoordinate.from_internal(verified)
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    try:
        conn.executescript(complete_schema_sql())
        with instance.accepted_history_reader(at=at) as history:
            digest_memo: dict[str, tuple[str, ...]] = {}

            def _resolve_digest(digest: str) -> tuple[str, ...]:
                found = digest_memo.get(digest)
                if found is None:
                    found = history.identities_for_digest(digest)
                    digest_memo[digest] = found
                return found

            def _indexed_revision(path: str, artifact_digest: str) -> int:
                return history.revision_of(path, artifact_digest)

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
                on_memory_check=guard.record_sqlite_memory,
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

    started = time.monotonic()
    with instance._state_lock:
        history_generations = len(instance._recovered.history)
    budget = instance.historical_projections.budget
    guard = DirectLedgerBudgetGuard(
        instance,
        coordinate,
        budget=budget,
        narrow=False,
        history_generations=history_generations,
        reason=scope.label,
    )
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
        handle._release = None
        handle.close()
        wall_ms = (time.monotonic() - started) * 1000.0
        instance.historical_projections.record_direct_ledger_event(
            directory=_projection_directory(instance),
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
            detail=f"reason={fallback_reason}",
        )


_T = TypeVar("_T")


def run_with_direct_ledger_fallback(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    *,
    scope_factory: Callable[[], DirectLedgerReadScope],
    operation: Callable[[], _T],
) -> tuple[_T, tuple[str, ...]]:
    """Run ``operation`` with automatic bounded fallback to direct-ledger reads.

    - Head, retained MVCC, and already-cached ephemeral coordinates run
      ``operation`` directly with zero fallback overhead.
    - When ``budget.prefer_direct_ledger`` is True on an evicted coordinate,
      skips projection assembly completely and runs on the direct-ledger path.
    - When an ephemeral projection build refuses with memory or temp budget
      exceeded, emits a notice before slow work and automatically re-runs
      ``operation`` on the bounded direct-ledger path at the exact requested
      coordinate.
    - Integrity, coordinate, access, busy, and timeout refusals are never
      swallowed.
    """

    with collect_direct_ledger_notices() as notices:
        if not needs_historical_rebuild(instance, coordinate):
            return operation(), tuple(notices)
        budget = instance.historical_projections.budget
        if budget.prefer_direct_ledger:
            with direct_ledger_projection_context(
                instance,
                coordinate,
                scope=scope_factory(),
                fallback_reason="direct_ledger_preferred",
                emit_notice=True,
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
                scope=scope_factory(),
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
