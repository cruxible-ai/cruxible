"""Direct-ledger historical reads without building or retaining a projection piece.

Implements ``dev.roadmap_item/reads-without-projection`` and the governing
decision ``ledger-reads-080-2026-12-11`` via one shared scoped in-memory
``ProjectionHandle`` path:

1. **Exact historical lookups** (default production routing for Claim/Subject
   point reads, Claim evidence/summary/proof, and exact ``subject_id`` queries
   at an evicted historical coordinate): resolve only the exact target blobs
   and coordinate-bounded ``artifact_links`` into a throwaway ``:memory:``
   SQLite ``ProjectionHandle`` (never scanning ``claims/``, ``changesets/``, or
   ``cards/``, never writing temporary projection files, and discarding the
   handle immediately at request exit) and execute the canonical service layer
   over it.
2. **General direct-ledger fallback** (Subject cards, Claim details, compact
   and paginated queries, Claim batch/value reads, read-only SQL): when an
   ephemeral projection build exceeds its memory or temp byte budget (or
   ``budget.prefer_direct_ledger`` is enabled), surface a notice BEFORE slow
   scanning work starts and evaluate over the scoped in-memory handle.

Every read enforces conservative memory and per-input CAS envelope bounds,
preserves compiler, trust, C14 access, and evidence/citation semantics, and
never substitutes HEAD, omits rows, or bypasses integrity refusals.
"""

from __future__ import annotations

import contextlib
import contextvars
import re
import sqlite3
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

import structlog

from cruxible_client.contracts.captures import (
    capture_contract_digest,
    parse_capture_contract,
)
from cruxible_client.contracts.cas_contracts import BodyAccessContext
from cruxible_client.contracts.claim_types import (
    ClaimTypeFormatError,
    claim_type_path,
    parse_claim_type,
)
from cruxible_client.contracts.claims import (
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

#: Active direct-ledger budget guard on the current execution context so
#: downstream mapped-body readers (``CitedText``) enforce memory caps before read.
_ACTIVE_DIRECT_LEDGER_GUARD: contextvars.ContextVar[DirectLedgerBudgetGuard | None] = (
    contextvars.ContextVar("cruxible_direct_ledger_guard", default=None)
)


class _NeedsCompleteBacklinksError(Exception):
    """Internal signal when a file has too many captures for bounded exact backlink resolution."""


class _NeedsCompleteCitationNeighborsError(Exception):
    """Internal signal when citation-neighbor discovery exceeds bounded caps or lacks HEAD proof."""


#: Strict bounds on citation-neighbor fan-out and scanned rows for `why` / explain reads.
_CITATION_NEIGHBOR_PATH_CAP = 64
_CITATION_NEIGHBOR_ROW_CAP = 128
_POST_AT_MUTATION_ROW_CAP = 256


def estimate_direct_ledger_memory_bytes(
    *,
    scanned_bytes: int,
    claim_count: int = 0,
    history_generations: int = 0,
    retained_citation_bytes: int = 0,
    mapped_body_bytes: int = 0,
    extra_sqlite_memory_bytes: int = 0,
    narrow: bool = False,
) -> int:
    """Conservative working-set memory estimate for a direct-ledger read.

    Narrow point reads read O(1) exact blobs without scanning ``claims/``,
    charging actual in-memory SQLite pages rather than the wide scan baseline.
    General scans account for the base in-memory evaluator, amplified raw bytes,
    per-Claim evaluation working set, history metadata, retained citations, and
    mapped CAS body buffers.
    """

    base = 0 if narrow else _DIRECT_LEDGER_SCAN_BASE_BYTES
    per_claim = 0 if narrow else max(0, claim_count) * _DIRECT_LEDGER_PER_CLAIM_BYTES
    history = 0 if narrow else max(0, history_generations) * _PER_GENERATION_MEMORY_BYTES
    sqlite_mem = (
        max(0, extra_sqlite_memory_bytes)
        if narrow
        else max(_MIN_SQLITE_DB_BASE_BYTES, max(0, extra_sqlite_memory_bytes))
    )
    return (
        base
        + max(0, scanned_bytes) * _TREE_MEMORY_AMPLIFICATION
        + per_claim
        + history
        + max(0, retained_citation_bytes)
        + max(0, mapped_body_bytes)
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


def active_direct_ledger_guard() -> DirectLedgerBudgetGuard | None:
    """Return the active request's direct-ledger budget guard, if any."""

    return _ACTIVE_DIRECT_LEDGER_GUARD.get()


def guard_direct_ledger_citation_envelope(digest: str, bodies: Any) -> None:
    """Enforce active direct-ledger Capture envelope budgets before any CAS read."""

    guard = active_direct_ledger_guard()
    if guard is not None:
        guard.before_citation_envelope(digest, bodies)


def record_direct_ledger_citation_envelope(digest: str, bodies: Any) -> None:
    """Record retained Capture envelope bytes after a guarded downstream CAS read."""

    guard = active_direct_ledger_guard()
    if guard is None:
        return
    size = _stat_cas_size(digest, bodies)
    if size is None:
        size = _stat_cas_size(digest, guard._instance._disk_body_store())
    if size is not None:
        guard.record_retained_citation_envelope(digest, size)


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
        self._mapped_body_bytes = 0
        self._extra_sqlite_memory_bytes = 0
        self._sqlite_write_tx_active = False
        self._seen_citation_digests: set[str] = set()
        self._seen_mapped_body_digests: set[str] = set()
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
        mapped_body_bytes: int | None = None,
        extra_sqlite_memory_bytes: int | None = None,
        transient_bytes: int = 0,
    ) -> int:
        sqlite_bytes = (
            self._extra_sqlite_memory_bytes
            if extra_sqlite_memory_bytes is None
            else extra_sqlite_memory_bytes
        )
        write_tx_journal = (
            max(0, sqlite_bytes) * (_SQLITE_TEMP_AND_JOURNAL_MULTIPLIER - 1)
            if self._sqlite_write_tx_active
            else 0
        )
        est = (
            estimate_direct_ledger_memory_bytes(
                scanned_bytes=self._scanned_bytes if scanned_bytes is None else scanned_bytes,
                claim_count=self._claim_count if claim_count is None else claim_count,
                history_generations=self._history_generations,
                retained_citation_bytes=(
                    self._retained_citation_bytes
                    if retained_citation_bytes is None
                    else retained_citation_bytes
                ),
                mapped_body_bytes=(
                    self._mapped_body_bytes if mapped_body_bytes is None else mapped_body_bytes
                ),
                extra_sqlite_memory_bytes=sqlite_bytes,
                narrow=self._narrow,
            )
            + write_tx_journal
            + max(0, transient_bytes)
        )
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

    def check_transient_bytes(self, byte_length: int, *, detail: str = "transient probe") -> None:
        """Check transient working-set bytes against memory budget without retaining them."""
        transient = max(0, int(byte_length))
        est = self._estimate(transient_bytes=transient)
        if est > self._budget.max_build_memory_bytes:
            self._refuse(
                observed_bytes=est,
                limit_bytes=self._budget.max_build_memory_bytes,
                limit_kind="max_build_memory_bytes",
                detail=f"{detail} ({transient} transient bytes) exceeds memory budget",
            )

    def begin_sqlite_write_transaction(self) -> None:
        """Reserve write-phase SQLite rollback-journal headroom until ``COMMIT`` completes."""
        self._sqlite_write_tx_active = True

    def end_sqlite_write_transaction(
        self, post_commit_resident_bytes: int, *, keep_temp_headroom: bool = False
    ) -> None:
        """Release write-phase journal headroom only after ``COMMIT`` completes."""
        self._sqlite_write_tx_active = keep_temp_headroom
        self._extra_sqlite_memory_bytes = max(0, int(post_commit_resident_bytes))
        est = self._estimate()
        if est > self._budget.max_build_memory_bytes:
            self._refuse(
                observed_bytes=est,
                limit_bytes=self._budget.max_build_memory_bytes,
                limit_kind="max_build_memory_bytes",
                detail=(
                    f"in-memory scoped ledger index "
                    f"({self._extra_sqlite_memory_bytes} bytes) exceeds memory budget"
                ),
            )

    def record_sqlite_memory(
        self, observed_bytes: int, *, transient_journal_bytes: int = 0
    ) -> None:
        observed = max(0, int(observed_bytes))
        transient = 0 if self._sqlite_write_tx_active else max(0, int(transient_journal_bytes))
        self._extra_sqlite_memory_bytes = max(self._extra_sqlite_memory_bytes, observed)
        est = self._estimate(transient_bytes=transient)
        if est > self._budget.max_build_memory_bytes:
            write_journal = (
                self._extra_sqlite_memory_bytes * (_SQLITE_TEMP_AND_JOURNAL_MULTIPLIER - 1)
                if self._sqlite_write_tx_active
                else transient
            )
            self._refuse(
                observed_bytes=est,
                limit_bytes=self._budget.max_build_memory_bytes,
                limit_kind="max_build_memory_bytes",
                detail=(
                    f"in-memory scoped ledger index "
                    f"({self._extra_sqlite_memory_bytes + write_journal} bytes) "
                    "exceeds memory budget"
                ),
            )

    def before_ledger_replay(
        self,
        instance: PlaybillInstance,
        *,
        src_oid: str,
        src_path: str,
        declared_byte_length: int | None = None,
    ) -> bool:
        """Fail-closed size guard BEFORE materializing a ledger-backed replay blob.

        Returns ``True`` only when ``src_path`` exists at ``src_oid`` and its size
        fits within budget. Returns ``False`` when the source is genuinely absent.
        Raises typed ``ReadRefusalError`` (503) when the size exceeds budget or
        cannot be measured (``GitError``, unknown size, or empty size listing for
        an existing path).
        """
        from cruxible_client.contracts.errors import GitError

        if declared_byte_length is not None and declared_byte_length > 0:
            est = self._estimate(
                transient_bytes=int(declared_byte_length) * _TREE_MEMORY_AMPLIFICATION
            )
            if est > self._budget.max_build_memory_bytes:
                self._refuse(
                    observed_bytes=est,
                    limit_bytes=self._budget.max_build_memory_bytes,
                    limit_kind="max_build_memory_bytes",
                    detail=(
                        f"ledger-backed replay source {src_path} "
                        f"({declared_byte_length} declared bytes) exceeds memory budget"
                    ),
                )
        try:
            src_entries = instance._ledger.list_tree_with_sizes(src_oid, paths=(src_path,))
        except (KeyError, ValueError):
            return False
        except GitError as exc:
            self._refuse(
                observed_bytes=self._budget.max_build_memory_bytes + 1,
                limit_bytes=self._budget.max_build_memory_bytes,
                limit_kind="max_build_memory_bytes",
                detail=(
                    f"ledger-backed replay source {src_path} size could not be measured "
                    f"before read ({exc})"
                ),
            )
        if not src_entries:
            try:
                exists = instance._ledger.tree_has_path(src_oid, src_path)
            except (KeyError, ValueError):
                return False
            except GitError as exc:
                self._refuse(
                    observed_bytes=self._budget.max_build_memory_bytes + 1,
                    limit_bytes=self._budget.max_build_memory_bytes,
                    limit_kind="max_build_memory_bytes",
                    detail=(
                        f"ledger-backed replay source {src_path} presence could not be "
                        f"verified before read ({exc})"
                    ),
                )
            if not exists:
                return False
            self._refuse(
                observed_bytes=self._budget.max_build_memory_bytes + 1,
                limit_bytes=self._budget.max_build_memory_bytes,
                limit_kind="max_build_memory_bytes",
                detail=(
                    f"ledger-backed replay source {src_path} returned empty size listing "
                    "for an existing path"
                ),
            )
        matched = next((e for e in src_entries if e.path == src_path), src_entries[0])
        raw_size = matched.size
        if raw_size is None:
            self._refuse(
                observed_bytes=self._budget.max_build_memory_bytes + 1,
                limit_bytes=self._budget.max_build_memory_bytes,
                limit_kind="max_build_memory_bytes",
                detail=f"ledger-backed replay source {src_path} has unknown blob size",
            )
            return False
        src_size = max(0, int(raw_size))
        est = self._estimate(transient_bytes=src_size * _TREE_MEMORY_AMPLIFICATION)
        if est > self._budget.max_build_memory_bytes:
            self._refuse(
                observed_bytes=est,
                limit_bytes=self._budget.max_build_memory_bytes,
                limit_kind="max_build_memory_bytes",
                detail=(
                    f"ledger-backed replay source {src_path} ({src_size} bytes) "
                    "exceeds memory budget"
                ),
            )
        return True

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
            byte_length = _stat_cas_size(digest, self._instance._disk_body_store())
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

    def before_mapped_body(
        self,
        digest: str,
        bodies: Any,
        *,
        declared_byte_length: int | None = None,
    ) -> None:
        """Check and bound a mapped CAS body BEFORE full in-memory allocation."""
        if digest in self._seen_mapped_body_digests:
            return
        stat_size = _stat_cas_size(digest, bodies)
        byte_length = max(
            0,
            int(declared_byte_length or 0),
            int(stat_size or 0),
        )
        if byte_length <= 0:
            return
        projected_mapped = self._mapped_body_bytes + byte_length
        # Account for retained cached bytes plus transient decode/slice buffer.
        est = self._estimate(mapped_body_bytes=projected_mapped, transient_bytes=byte_length)
        if est > self._budget.max_build_memory_bytes:
            self._refuse(
                observed_bytes=est,
                limit_bytes=self._budget.max_build_memory_bytes,
                limit_kind="max_build_memory_bytes",
                detail=(
                    f"mapped CAS body {digest[:19]} ({byte_length} bytes) pushes "
                    "working memory over cap"
                ),
            )

    def record_mapped_body(self, digest: str, byte_length: int) -> None:
        """Record actual bytes retained for one mapped CAS body."""
        size = max(0, int(byte_length))
        if digest not in self._seen_mapped_body_digests:
            self._seen_mapped_body_digests.add(digest)
            self._mapped_body_bytes += size
        est = self._estimate(transient_bytes=size)
        if est > self._budget.max_build_memory_bytes:
            self._refuse(
                observed_bytes=est,
                limit_bytes=self._budget.max_build_memory_bytes,
                limit_kind="max_build_memory_bytes",
                detail=(
                    f"mapped CAS body {digest[:19]} ({self._mapped_body_bytes} retained bytes) "
                    "pushes working memory over cap"
                ),
            )

    def refuse_incomplete_backlinks(self, *, observed_captures: int, limit_captures: int) -> None:
        """Refuse when a truncated capture scan cannot guarantee complete drift evaluation."""
        observed = max(self._estimate(), self._budget.max_retained_citation_bytes + 1)
        self._refuse(
            observed_bytes=observed,
            limit_bytes=self._budget.max_retained_citation_bytes,
            limit_kind="max_retained_citation_bytes",
            detail=(
                f"bounded section-capture lookup truncated at {observed_captures} captures "
                f"(cap {limit_captures}); cannot guarantee complete changed_since_cited drift"
            ),
        )

    def refuse_incomplete_citation_neighbors(self, *, reason: str) -> None:
        """Refuse when bounded citation-neighbor discovery cannot guarantee complete relations."""
        observed = max(self._estimate(), self._budget.max_retained_citation_bytes + 1)
        self._refuse(
            observed_bytes=observed,
            limit_bytes=self._budget.max_retained_citation_bytes,
            limit_kind="max_retained_citation_bytes",
            detail=(
                f"bounded citation-neighbor discovery incomplete ({reason}); "
                "cannot guarantee complete historical retirement_context"
            ),
        )


# -- General bounded direct-ledger scoped handle (zero disk files/pieces) ------


@dataclass(frozen=True)
class DirectLedgerReadScope:
    """Declares the minimal semantic subtrees needed by one general historical read."""

    tree_prefixes: tuple[str, ...]
    #: Exact canonical Subject paths targeted by a point read (resolved via
    #: coordinate-bounded ``artifact_links`` instead of scanning all Claims).
    target_subject_paths: frozenset[str] = field(default_factory=frozenset)
    #: Additional Subject paths validated by filters (e.g. ``subject_id ne``)
    #: that need identity/alias/key resolution without full Claim/pair expansion.
    validation_subject_paths: frozenset[str] = field(default_factory=frozenset)
    #: Raw Claim refs (bare, ``Claim:``-qualified, or ``CLM-`` prefixes) targeted
    #: by a point or batch read.
    target_claim_ids: frozenset[str] = field(default_factory=frozenset)
    #: Subject kinds targeted by a kind-scoped query or alias fallback.
    target_subject_kinds: frozenset[str] = field(default_factory=frozenset)
    #: When True, shorthand ``<kind>/<id>`` resolves through cutoff-bound MVCC
    #: precedence (live ID -> live alias -> live single key -> retired ID).
    allow_alias_fallback: bool = False
    #: When set, an untyped ``<kind>/<id>.json`` ref whose raw path may be a
    #: non-Subject artifact path in the ledger tree (checked before exact routing).
    raw_artifact_path_candidate: str | None = None
    include_citations: bool = True
    include_backlinks: bool = True
    #: When True, targeted Claim point reads also fetch slot contenders on the
    #: same Subject and upstream pinned Claims (omitted by evidence/proof/history).
    include_claim_neighbors: bool = True
    #: When True (e.g. ``detail="why"`` / ``service_explain_playbill_claim``), preserve
    #: cross-predicate same-Subject Claims and Claims sharing cited Captures so
    #: ``retirement_context`` (``capture``, ``exact_external``, ``same_version_span``)
    #: matches retained MVCC without widening ``evidence``/``summary``/``proof``.
    include_citation_neighbors: bool = False
    #: When True, targeted Claim summary reads run a bounded streaming reverse-link
    #: probe for the ``detail="dependents"`` discovery hint without materializing
    #: dependent Claims into the scoped SQLite handle.
    include_dependents_hint: bool = False
    #: When True, exact Claim reads avoid enumerating ``_BASE_VOCABULARY_PREFIXES``
    #: and instead fetch only the exact ``ClaimType``, ``SubjectKind``, and
    #: ``CaptureContract`` artifacts referenced by loaded Claims/Citations (Providers
    #: resolve lazily on demand). Keeps work strictly O(1) w.r.t. unrelated vocabulary.
    lazy_vocabulary: bool = False
    #: Optional ``#field`` suffix from ``Subject#field`` refs when ``lazy_vocabulary``
    #: is enabled so the exact targeted ClaimType is staged even if no Claim exists yet.
    slot_field_hint: str | None = None
    #: When True, apply narrow point-read memory accounting (actual measured SQLite
    #: pages + amplified scanned blobs + citations + mapped bodies, without the
    #: 2 MiB general full-scan base penalty).
    narrow_memory_budget: bool = False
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


_LISTED_KIND_ARTIFACT_KEYS: dict[str, str] = {
    "Trigger": "trigger",
    "Line": "line",
    "SubjectKind": "subject-kind",
    "CaptureContract": "capture-contract",
    "ProcedureMandate": "procedure-mandate",
    "QueryDefinition": "query-definition",
}


def listed_kind_tree_prefixes() -> dict[str, str]:
    """Return the canonical ledger tree folder for every compact-query ``LISTED_KINDS`` entry.

    Enforces structural exhaustiveness against ``listed_kinds.LISTED_KINDS`` and
    ``_ARTIFACT_KIND_PREFIXES`` so adding a new listed kind can never silently omit its
    ledger folder from direct-ledger query scopes.
    """
    from cruxible_core.service.discovery.listed_kinds import LISTED_KINDS

    listed_set: set[str] = set(LISTED_KINDS)
    mapped_set: set[str] = set(_LISTED_KIND_ARTIFACT_KEYS)
    if listed_set != mapped_set:
        missing = sorted(listed_set - mapped_set)
        extra = sorted(mapped_set - listed_set)
        raise AssertionError(
            "Direct-ledger listed-kind table drifted from LISTED_KINDS "
            f"(missing={missing}, extra={extra})"
        )
    return {
        kind: _ARTIFACT_KIND_PREFIXES[art_key]
        for kind, art_key in _LISTED_KIND_ARTIFACT_KEYS.items()
    }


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
    if kind in listed_kind_tree_prefixes():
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
        validation_subject_ids: list[str] = []
        has_other_slash_ref = False
        for item in where:
            field_name = getattr(item, "field", None)
            operator = getattr(item, "operator", None)
            value = getattr(item, "value", None)
            if field_name == "subject_id" and operator == "eq" and isinstance(value, str) and value:
                exact_subject_ids.append(value)
            elif (
                field_name == "subject_id" and operator == "ne" and isinstance(value, str) and value
            ):
                validation_subject_ids.append(value)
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
            target_paths = frozenset(
                f"subjects/{kind}/{sid}.json" for sid in dict.fromkeys(exact_subject_ids)
            )
            validation_paths = (
                frozenset(
                    f"subjects/{kind}/{sid}.json" for sid in dict.fromkeys(validation_subject_ids)
                )
                - target_paths
            )
            return DirectLedgerReadScope(
                tree_prefixes=prefixes,
                target_subject_paths=target_paths,
                validation_subject_paths=validation_paths,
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
                tree_prefixes=(),
                include_citations=False,
                include_backlinks=False,
                lazy_vocabulary=True,
                narrow_memory_budget=True,
                exact_lookup=True,
                label=f"get_claim_invalid_path_{detail}",
            )
        cid = match.group(1)
        is_exact_claim = not full_claim_graph
        prefixes = (
            *_BASE_VOCABULARY_PREFIXES,
            _ARTIFACT_KIND_PREFIXES["subject"],
            _ARTIFACT_KIND_PREFIXES["claim"],
            _ARTIFACT_KIND_PREFIXES["attestation"],
            _ARTIFACT_KIND_PREFIXES["claim-evidence"],
            *(() if is_exact_claim else (_ARTIFACT_KIND_PREFIXES["procedure"],)),
        )
        return DirectLedgerReadScope(
            tree_prefixes=prefixes,
            target_claim_ids=frozenset() if full_claim_graph else frozenset({cid}),
            include_backlinks=False,
            include_claim_neighbors=detail in {"summary", "why"},
            include_citation_neighbors=detail == "why",
            include_dependents_hint=detail == "summary",
            lazy_vocabulary=is_exact_claim,
            narrow_memory_budget=detail in {"evidence", "summary", "proof", "history"},
            exact_lookup=is_exact_claim,
            label=f"get_claim_{detail}",
        )
    # Exact Subject ref: canonical artifact path (`subjects/<kind>/<id>.json`),
    # or shorthand `<kind>/<id>` / `<kind>/<id>#<field>` (including `.json`-suffixed
    # IDs under both dotted and undotted declared SubjectKinds).
    ref_without_slot = ref.split("#", 1)[0]
    explicit_subject_prefix = ref_without_slot.startswith(("Subject:", "@"))
    base_ref = ref_without_slot.removeprefix("Subject:").removeprefix("@")
    subject_scope: tuple[str, str, bool, str | None] | None = None
    if base_ref.startswith("subjects/") and base_ref.endswith(".json"):
        inner = base_ref[len("subjects/") : -len(".json")]
        if "/" in inner:
            kind, _sep, sid = inner.partition("/")
            if kind and sid and ":" not in kind:
                subject_scope = (kind, base_ref, False, None)
    elif "/" in base_ref and not base_ref.startswith(("claims/", "subjects/", "refs/", "sha256:")):
        kind, _sep, sid = base_ref.partition("/")
        if kind and sid and ":" not in kind:
            raw_candidate = (
                base_ref if (not explicit_subject_prefix and base_ref.endswith(".json")) else None
            )
            subject_scope = (kind, f"subjects/{kind}/{sid}.json", True, raw_candidate)
    if subject_scope is not None:
        kind, subject_artifact_path, allow_alias, raw_candidate = subject_scope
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
        lazy_subject_vocab = is_exact_subject and detail in {"evidence", "proof", "history"}
        slot_field_hint = ref.split("#", 1)[1].strip() if "#" in ref else None
        return DirectLedgerReadScope(
            tree_prefixes=prefixes,
            target_subject_paths=(
                frozenset() if full_claim_graph else frozenset({subject_artifact_path})
            ),
            target_subject_kinds=frozenset() if full_claim_graph else frozenset({kind}),
            allow_alias_fallback=allow_alias and not full_claim_graph,
            raw_artifact_path_candidate=raw_candidate if not full_claim_graph else None,
            include_backlinks=detail in {"summary", "backlinks", "notes"},
            include_citation_neighbors=detail == "why" and bool(slot_field_hint),
            lazy_vocabulary=lazy_subject_vocab,
            slot_field_hint=slot_field_hint if (lazy_subject_vocab or detail == "why") else None,
            exact_lookup=is_exact_subject,
            label=f"get_subject_{detail}",
        )
    if base_ref.startswith(("CLM-", "Claim:CLM-")):
        cid = base_ref.removeprefix("Claim:")
        is_exact_claim = not full_claim_graph
        prefixes = (
            *_BASE_VOCABULARY_PREFIXES,
            _ARTIFACT_KIND_PREFIXES["subject"],
            _ARTIFACT_KIND_PREFIXES["claim"],
            _ARTIFACT_KIND_PREFIXES["attestation"],
            _ARTIFACT_KIND_PREFIXES["claim-evidence"],
            *(() if is_exact_claim else (_ARTIFACT_KIND_PREFIXES["procedure"],)),
        )
        return DirectLedgerReadScope(
            tree_prefixes=prefixes,
            target_claim_ids=frozenset() if full_claim_graph else frozenset({cid}),
            include_backlinks=False,
            include_claim_neighbors=detail in {"summary", "why"},
            include_citation_neighbors=detail == "why",
            include_dependents_hint=detail == "summary",
            lazy_vocabulary=is_exact_claim,
            narrow_memory_budget=detail in {"evidence", "summary", "proof", "history"},
            exact_lookup=is_exact_claim,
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
    include_citation_neighbors: bool = False,
) -> DirectLedgerReadScope:
    """Compute the minimal semantic tree scope for claim values/batch reads."""

    prefixes: list[str] = [
        *_BASE_VOCABULARY_PREFIXES,
        _ARTIFACT_KIND_PREFIXES["subject"],
        _ARTIFACT_KIND_PREFIXES["claim"],
        _ARTIFACT_KIND_PREFIXES["attestation"],
        _ARTIFACT_KIND_PREFIXES["claim-evidence"],
    ]
    claim_only = bool(claim_ids) and not bool(subject_paths)
    return DirectLedgerReadScope(
        tree_prefixes=tuple(dict.fromkeys(prefixes)),
        target_subject_paths=frozenset(subject_paths),
        target_claim_ids=frozenset(claim_ids),
        allow_alias_fallback=False,
        include_backlinks=False,
        include_claim_neighbors=True,
        include_citation_neighbors=include_citation_neighbors,
        include_dependents_hint=False,
        lazy_vocabulary=claim_only,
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


def _sqlite_memory_usage_bytes(conn: sqlite3.Connection, *, include_journal: bool = True) -> int:
    """Measure resident in-memory SQLite main + temp pages (plus journal headroom while writing)."""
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
    resident = main_bytes + temp_bytes
    return resident * _SQLITE_TEMP_AND_JOURNAL_MULTIPLIER if include_journal else resident


class _PreloadedCitationBodies:
    """In-memory view of pre-guarded Capture envelopes for scoped SQLite population."""

    def __init__(self, wrapped: Any, preloaded: Mapping[str, bytes]) -> None:
        self._wrapped = wrapped
        self._preloaded = preloaded

    def read(self, digest: str, *, access: BodyAccessContext) -> bytes:
        if not access.can_read_body:
            raise CasError("body access is denied")
        cached = self._preloaded.get(digest)
        if cached is None:
            raise CasError(f"capture envelope {digest} was not preloaded for scoped citation index")
        return cached

    def __getattr__(self, name: str) -> Any:
        return getattr(self._wrapped, name)


_SOURCE_REF_COLUMNS = (
    "source_ref_key, kind, source_identity, producer_binding_digest, coordinate_type, "
    "source_version_key, selector_type, start_byte, end_byte, start_byte_decimal, "
    "end_byte_decimal, ledger_git_oid, ledger_semantic_root, ledger_generation_root, "
    "ledger_compiler_digest, ledger_path, cas_content_digest, replayability, "
    "external_source_content_digest"
)
_CAPTURE_COLUMNS = (
    "capture_digest, contract_digest, evidence_commitment_digest, "
    "commitment_byte_length_decimal, logical_source_id, source_ref_key, "
    "producer_identity, observed_at_us, commitment_digest_kind, observed_content_digest"
)


def _read_retained_mvcc_captures(
    instance: PlaybillInstance,
    verified: AcceptedProjectionCoordinate,
    digests: Iterable[str],
) -> tuple[
    list[tuple[Any, ...]],
    list[tuple[Any, ...]],
    dict[str, tuple[str | None, str, str, tuple[tuple[str, str], ...]]],
]:
    """Read immutable ``source_references`` and ``captures`` rows from retained MVCC.

    Capture digests are SHA-256 content addresses of immutable Capture envelopes, so
    their citation metadata rows never vary across generations. Performs O(len(digests))
    PK lookups on the already-retained head projection with ZERO builds, ZERO writes,
    and ZERO CAS reads.
    """
    from cruxible_core.indexes.sql_batch import select_in

    wanted = sorted({str(d) for d in digests if d})
    if not wanted:
        return [], [], {}
    head_coord = instance.accepted_coordinate()
    if head_coord == verified or not instance.has_retained_projection(head_coord):
        return [], [], {}
    hydrated: dict[str, tuple[str | None, str, str, tuple[tuple[str, str], ...]]] = {}
    with instance.bind_accepted_projection(head_coord) as head_proj:
        cap_rows = [
            tuple(row)
            for row in select_in(
                head_proj.typed.connection,
                f"SELECT {_CAPTURE_COLUMNS} FROM captures WHERE capture_digest IN ({{}})",
                wanted,
            )
        ]
        if not cap_rows:
            return [], [], {}
        ref_keys = sorted({str(row[5]) for row in cap_rows})
        src_rows = [
            tuple(row)
            for row in select_in(
                head_proj.typed.connection,
                f"SELECT {_SOURCE_REF_COLUMNS} FROM source_references "
                "WHERE source_ref_key IN ({})",
                ref_keys,
            )
        ]
        groups_by_digest: dict[str, set[tuple[str, str]]] = {}
        for row in cap_rows:
            cap_digest = str(row[0])
            sample_use = head_proj.typed.connection.execute(
                "SELECT owner_key, use_key FROM citation_uses "
                "WHERE capture_digest = ? AND owner_kind = 'Claim' LIMIT 1",
                (cap_digest,),
            ).fetchone()
            if sample_use is None:
                continue
            groups_for_cap = groups_by_digest.setdefault(cap_digest, set())
            for g_kind, g_key in head_proj.typed.connection.execute(
                "SELECT group_kind, group_key FROM citation_group_members "
                "WHERE claim_identity = ? AND citation_id = ?",
                (sample_use[0], sample_use[1]),
            ):
                groups_for_cap.add((str(g_kind), str(g_key)))
    src_by_key = {str(row[0]): row for row in src_rows}
    for row in cap_rows:
        digest = str(row[0])
        evidence_commitment = str(row[2])
        logical_source_id = None if row[4] is None else str(row[4])
        source_ref_key = str(row[5])
        digest_kind = str(row[8])
        groups: set[tuple[str, str]] = {("capture", digest)}
        groups.update(groups_by_digest.get(digest, ()))
        src = src_by_key.get(source_ref_key)
        if src is not None and str(src[1]) == "external":
            version_key = src[5]
            if version_key is not None and (src[7] is not None or src[9] is not None):
                groups.add(("same_version_span", str(version_key)))
        hydrated[digest] = (
            logical_source_id,
            evidence_commitment,
            digest_kind,
            tuple(sorted(groups)),
        )
    return src_rows, cap_rows, hydrated


def _write_hydrated_captures(
    conn: sqlite3.Connection,
    src_rows: Sequence[tuple[Any, ...]],
    cap_rows: Sequence[tuple[Any, ...]],
) -> None:
    """Insert pre-read immutable MVCC capture metadata rows inside the active write tx."""
    if src_rows:
        src_placeholders = ",".join("?" for _ in range(19))
        conn.executemany(
            f"INSERT OR IGNORE INTO source_references({_SOURCE_REF_COLUMNS}) "
            f"VALUES ({src_placeholders})",
            src_rows,
        )
    if cap_rows:
        cap_placeholders = ",".join("?" for _ in range(10))
        conn.executemany(
            f"INSERT OR IGNORE INTO captures({_CAPTURE_COLUMNS}) VALUES ({cap_placeholders})",
            cap_rows,
        )


def _populate_direct_ledger_citations(
    instance: PlaybillInstance,
    verified: AcceptedProjectionCoordinate,
    *,
    conn: sqlite3.Connection,
    handle: ProjectionHandle,
    parsed: Any,
    sources: Mapping[str, bytes],
    scope: DirectLedgerReadScope,
    guard: DirectLedgerBudgetGuard,
    access: BodyAccessContext | None,
    on_memory_check: Callable[[int], None] | None = None,
) -> frozenset[str]:
    """Populate scoped citation/backlink/evidence-count rows with C14 & CAS tolerance.

    1. Resolves C14 withholding via canonical ``CaptureAccessResolver`` strictly
       BEFORE opening any Capture envelope; unindexed withheld Captures are
       never read from CAS.
    2. Hydrates immutable ``captures`` / ``source_references`` metadata from
       retained MVCC (O(cited digests), zero CAS reads) for withheld or missing
       envelopes so mixed-Capture proofs and freshness lines preserve parity.
    3. Pre-guards and loads remaining available Capture envelopes once via
       ``capture_envelope`` and resamples SQLite write-phase memory throughout
       citation insertion.
    """
    from cruxible_client.contracts.accepted_attestations import parse_accepted_attestation
    from cruxible_client.contracts.captures import render_capture_envelope
    from cruxible_client.contracts.claim_attestations import claim_attestation_v2_envelope_digest
    from cruxible_client.contracts.claim_evidence_attachments import parse_claim_evidence
    from cruxible_client.contracts.notes import parse_note
    from cruxible_client.contracts.source_references import LedgerSourceReference
    from cruxible_core.indexes.evidence.backlinks import refresh_backlinks
    from cruxible_core.indexes.evidence.citation_sql import (
        _active_claim_evidence_citations,
        _insert_capture,
        populate_citations,
    )
    from cruxible_core.indexes.evidence.evidence_counts import rebuild_evidence_counts
    from cruxible_core.indexes.sql_batch import select_in
    from cruxible_core.service.discovery.get import _SERVICE_ACCESS
    from cruxible_core.storage.capture_metadata import capture_envelope
    from cruxible_core.storage.read_positions import body_present

    def _sample_sqlite_memory() -> None:
        if on_memory_check is not None:
            on_memory_check(_sqlite_memory_usage_bytes(conn, include_journal=False))

    claims: list[tuple[str, Any]] = []
    attestations: list[tuple[str, Any]] = []
    attached_live_claims: list[tuple[str, tuple[tuple[str, str, str], ...]]] = []
    live_note_digests: list[str] = []
    ordered_digests: list[str] = []
    seen_digests: set[str] = set()

    def _note_digest(digest: str) -> None:
        if digest and digest not in seen_digests:
            seen_digests.add(digest)
            ordered_digests.append(digest)

    for path in sorted(sources):
        raw = sources[path]
        if path.startswith("claims/"):
            claim = parse_claim(raw, path=path)
            claims.append((claim.identity.qualified, claim))
            for ref in claim_citation_references(claim):
                _note_digest(ref.capture_digest)
        elif path.startswith("claim-evidence/"):
            attachment = parse_claim_evidence(raw, path=path)
            if attachment.lifecycle.state == "live":
                attached_live_claims.append(
                    (
                        attachment.claim.qualified,
                        tuple(
                            (c.citation_id, c.capture_digest, c.role)
                            for c in attachment.backing.citations
                        ),
                    )
                )
                for citation in attachment.backing.citations:
                    _note_digest(citation.capture_digest)
        elif path.startswith("attestations/"):
            att = parse_accepted_attestation(raw, path=path)
            att_key = claim_attestation_v2_envelope_digest(att)
            attestations.append((att_key, att))
            for digest in att.statement.cited_capture_digests:
                _note_digest(digest)
        elif scope.include_backlinks and path.startswith("notes/"):
            note = parse_note(raw, path=path)
            if note.lifecycle.state == "live":
                live_note_digests.append(note.capture_digest)
                _note_digest(note.capture_digest)

    if not ordered_digests:
        return frozenset()

    # 1. C14 access-order: resolve withheld status from maintained metadata
    #    before reading any Capture envelope from CAS.
    from cruxible_core.service.evidence.body_access import (
        NO_RESTRICTED_ACCESS,
        capture_access_resolver,
    )

    effective_access = NO_RESTRICTED_ACCESS if access is None else access
    withheld_digests: set[str] = set()
    unindexed_withheld: set[str] = set()
    if not effective_access.can_read_restricted:
        withheld_map, _ = capture_access_resolver(instance, verified, projection=handle).withheld(
            ordered_digests, effective_access
        )
        withheld_digests = set(withheld_map)
        unindexed_withheld = {
            digest
            for digest, item in withheld_map.items()
            if item.contract_digest is None or item.kind is None
        }

    # 2. Phase 2a (READ-ONLY — no SQLite write transaction open yet):
    #    Read immutable Capture rows from retained MVCC for withheld Captures
    #    (zero CAS reads), then pre-guard and load remaining available Capture
    #    envelopes once via capture_envelope before entering the SQLite write tx.
    hydrated_src_rows: list[tuple[Any, ...]] = []
    hydrated_cap_rows: list[tuple[Any, ...]] = []
    hydrated_summaries: dict[str, tuple[str | None, str, str, tuple[tuple[str, str], ...]]] = {}
    if withheld_digests:
        src_r, cap_r, hydrated_summaries = _read_retained_mvcc_captures(
            instance, verified, withheld_digests
        )
        hydrated_src_rows.extend(src_r)
        hydrated_cap_rows.extend(cap_r)
    disk_bodies = instance._disk_body_store()
    preloaded_bytes: dict[str, bytes] = {}
    unavailable_captures: set[str] = set()
    for digest in ordered_digests:
        if digest in unindexed_withheld or digest in hydrated_summaries:
            continue
        if body_present(disk_bodies, digest) is False:
            unavailable_captures.add(digest)
            continue
        guard.before_citation_envelope(digest, disk_bodies)
        try:
            env = capture_envelope(disk_bodies, digest, access=_SERVICE_ACCESS)
        except CasError:
            unavailable_captures.add(digest)
            continue
        raw_env = render_capture_envelope(env)
        size = _stat_cas_size(digest, disk_bodies)
        guard.record_retained_citation_envelope(digest, len(raw_env) if size is None else size)
        if isinstance(env.source, LedgerSourceReference):
            guard.before_ledger_replay(
                instance,
                src_oid=env.source.coordinate.git_oid,
                src_path=env.source.address.artifact_path,
                declared_byte_length=env.commitment.byte_length,
            )
        preloaded_bytes[digest] = raw_env

    if unavailable_captures:
        extra_src, extra_cap, extra_hydrated = _read_retained_mvcc_captures(
            instance, verified, unavailable_captures - set(hydrated_summaries)
        )
        hydrated_src_rows.extend(extra_src)
        hydrated_cap_rows.extend(extra_cap)
        hydrated_summaries.update(extra_hydrated)

    # 3. Phase 2b (SQLite WRITE TRANSACTION): issue explicit BEGIN so nested
    #    SAVEPOINT / RELEASE inside `populate_citations` merges into this outer
    #    transaction rather than committing early, keeping rollback-journal
    #    headroom active through the final pre-commit memory sample and COMMIT.
    guard.begin_sqlite_write_transaction()
    conn.execute("BEGIN")
    try:
        _write_hydrated_captures(conn, hydrated_src_rows, hydrated_cap_rows)

        preloaded_bodies = _PreloadedCitationBodies(disk_bodies, preloaded_bytes)
        capture_sections: dict[str, tuple[str, tuple[str, ...], str] | None] = {}
        capture_observed_at: dict[str, int] = {}

        if not unavailable_captures and not unindexed_withheld and not hydrated_summaries:
            incoming_claims = {row.identity for row in parsed.envelopes if row.kind == "claim"}
            published = {
                "Claim": {
                    str(row[0])
                    for row in select_in(
                        conn,
                        "SELECT identity FROM claims WHERE identity IN ({})",
                        sorted(incoming_claims),
                    )
                },
                "attestation": {
                    str(row[0])
                    for row in select_in(
                        conn,
                        "SELECT envelope_digest FROM attestations WHERE identity IN ({})",
                        [row.identity for row in parsed.envelopes if row.kind == "attestation"],
                    )
                },
            }
            populate_citations(
                conn,
                sources,
                bodies=preloaded_bodies,
                owner_exists=lambda kind, identity: identity in published[kind],
                input_guard=None,
                capture_sections=capture_sections,
                capture_observed_at=capture_observed_at,
            )
            _sample_sqlite_memory()
            if scope.include_backlinks:
                refresh_backlinks(
                    conn,
                    parsed=parsed,
                    sources=sources,
                    replaced=(),
                    bodies=preloaded_bodies,
                    input_guard=None,
                    capture_sections=capture_sections,
                    capture_observed_at=capture_observed_at,
                    attached_live_claims=attached_live_claims,
                )
            rebuild_evidence_counts(conn)
            _sample_sqlite_memory()
            if not conn.in_transaction:
                raise RuntimeError("citation write transaction ended before pre-commit COMMIT")
            conn.commit()
        else:
            # Degraded or MVCC-hydrated path: index all loaded envelopes via canonical
            # `_insert_capture`, preserve hydrated immutable Capture rows, and record
            # `citation_uses` for every cited Capture so Subject/Claim evidence, proof,
            # and freshness reads stay aligned with retained MVCC without failing.
            summaries: dict[str, Any] = dict(hydrated_summaries)
            for idx, digest in enumerate(sorted(preloaded_bytes), start=1):
                summaries[digest] = _insert_capture(
                    conn,
                    digest,
                    preloaded_bodies,
                    capture_sections=capture_sections,
                    capture_observed_at=capture_observed_at,
                )
                if idx % 16 == 0:
                    _sample_sqlite_memory()
            _sample_sqlite_memory()
            owned = [identity for identity, _claim in claims]
            active_attached = _active_claim_evidence_citations(conn, owned)
            added_claim_captures: dict[str, tuple[str | None, str, str]] = {}
            for identity, claim in claims:
                seen_cids: set[str] = set()
                for ref in claim_citation_references(claim):
                    seen_cids.add(ref.citation_id)
                    conn.execute(
                        "INSERT OR IGNORE INTO claim_inline_citations VALUES (?,?)",
                        (identity, ref.citation_id),
                    )
                    conn.execute(
                        "INSERT OR IGNORE INTO citation_uses VALUES ('Claim',?,?,?,?,?)",
                        (identity, ref.citation_id, ref.capture_digest, ref.origin, ref.role),
                    )
                    summary = summaries.get(ref.capture_digest)
                    if summary is not None:
                        logical_source_id, commitment_digest, digest_kind, groups = summary
                        added_claim_captures.setdefault(
                            ref.capture_digest,
                            (logical_source_id, commitment_digest, digest_kind),
                        )
                        if groups:
                            conn.executemany(
                                "INSERT OR IGNORE INTO citation_group_members VALUES (?,?,?,?)",
                                [(kind, key, identity, ref.citation_id) for kind, key in groups],
                            )
                for citation_id, digest, origin, role in active_attached.get(identity, ()):
                    if citation_id in seen_cids:
                        continue
                    seen_cids.add(citation_id)
                    conn.execute(
                        "INSERT OR IGNORE INTO citation_uses VALUES ('Claim',?,?,?,?,?)",
                        (identity, citation_id, digest, origin, role),
                    )
                    summary = summaries.get(digest)
                    if summary is not None:
                        logical_source_id, commitment_digest, digest_kind, groups = summary
                        added_claim_captures.setdefault(
                            digest, (logical_source_id, commitment_digest, digest_kind)
                        )
                        if groups:
                            conn.executemany(
                                "INSERT OR IGNORE INTO citation_group_members VALUES (?,?,?,?)",
                                [(kind, key, identity, citation_id) for kind, key in groups],
                            )
            for att_key, att in attestations:
                for digest in att.statement.cited_capture_digests:
                    conn.execute(
                        "INSERT OR IGNORE INTO citation_uses "
                        "VALUES ('attestation',?,?,?,NULL,NULL)",
                        (att_key, digest, digest),
                    )
            if added_claim_captures:
                conn.executemany(
                    "INSERT OR IGNORE INTO claim_cited_captures VALUES (?,?,?,?)",
                    [
                        (digest, logical_id, commitment_digest, digest_kind)
                        for digest, (logical_id, commitment_digest, digest_kind) in sorted(
                            added_claim_captures.items()
                        )
                    ],
                )
            if scope.include_backlinks:
                all_preloaded = all(d in preloaded_bytes for d in ordered_digests)
                refresh_backlinks(
                    conn,
                    parsed=parsed,
                    sources=sources,
                    replaced=(),
                    bodies=preloaded_bodies if all_preloaded else None,
                    input_guard=None,
                    capture_sections=capture_sections if all_preloaded else None,
                    capture_observed_at=capture_observed_at if all_preloaded else None,
                    attached_live_claims=attached_live_claims,
                )
            rebuild_evidence_counts(conn)
            _sample_sqlite_memory()
            if not conn.in_transaction:
                raise RuntimeError("citation write transaction ended before pre-commit COMMIT")
            conn.commit()
    except BaseException:
        if conn.in_transaction:
            conn.rollback()
        raise
    guard.end_sqlite_write_transaction(
        _sqlite_memory_usage_bytes(conn, include_journal=False),
        keep_temp_headroom=not scope.query_only,
    )
    return frozenset(unindexed_withheld)


def _probe_direct_ledger_live_dependents(
    instance: PlaybillInstance,
    verified: AcceptedProjectionCoordinate,
    *,
    history: Any,
    target_path: str,
    target_claim: Any,
    loaded_sources: Mapping[str, bytes],
    guard: DirectLedgerBudgetGuard,
    label: str,
) -> bool:
    """Bounded O(1) probe whether any live Claim directly depends on ``target_claim``.

    Streams candidate Claim blobs in small transient batches without materializing
    dependent Claims, Subjects, Attestations, or Captures into the scoped SQLite
    handle. Short-circuits conservatively to ``True`` on prior-digest truncation or
    bounded reverse-link cap, matching MVCC ``has_live_dependents``.
    """
    from cruxible_core.service.discovery import blast_radius as blast_radius_mod

    scan_limit = max(1, int(blast_radius_mod._HAS_DEPENDENTS_SCAN_LIMIT))
    target_identity = target_claim.identity.qualified
    current_digest = claim_artifact_digest(target_claim).tagged
    probe = blast_radius_mod.collect_bounded_dependent_candidates(
        history,
        target_identity=target_identity,
        target_path=target_path,
        artifact_digest=current_digest,
        predecessor_digest=target_claim.lifecycle.predecessor_digest,
        revision=history.revision_of(target_path, current_digest),
        scan_limit=scan_limit,
    )
    if probe.truncated:
        return True
    candidate_paths = probe.candidate_paths
    if not candidate_paths:
        return False
    candidate_digest_set = probe.candidate_digests
    unloaded: list[str] = []
    for path in candidate_paths:
        raw = loaded_sources.get(path)
        if raw is None:
            unloaded.append(path)
            continue
        parsed_dep = parse_claim(raw, path=path)
        if blast_radius_mod.claim_has_live_dependency_on(
            parsed_dep,
            target_identity=target_identity,
            candidate_digests=candidate_digest_set,
        ):
            return True
    ledger = instance._ledger
    batch_size = 16
    for start in range(0, len(unloaded), batch_size):
        batch = tuple(unloaded[start : start + batch_size])
        entries = ledger.list_tree_with_sizes(verified.git_oid, paths=batch)
        if not entries:
            continue
        batch_bytes = sum(max(0, int(e.size or 0)) for e in entries)
        guard.check_transient_bytes(
            batch_bytes * _TREE_MEMORY_AMPLIFICATION,
            detail=f"{label} bounded dependent hint probe",
        )
        blobs = instance.blobs_at(verified.git_oid, tuple(e.path for e in entries))
        for path, raw in blobs.items():
            parsed_dep = parse_claim(raw, path=path)
            if blast_radius_mod.claim_has_live_dependency_on(
                parsed_dep,
                target_identity=target_identity,
                candidate_digests=candidate_digest_set,
            ):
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
    access: BodyAccessContext | None = None,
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
    dependents_hint: dict[str, bool] = {}

    notice: str | None = None
    notice_emitted = False

    def _emit_fallback_notice(*, scanned_bytes: int, claim_entries: int) -> str | None:
        nonlocal notice, notice_emitted
        if notice_emitted:
            return notice
        notice_emitted = True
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
        notice = msg
        return msg

    def _read_entries(entries_to_read: Sequence[Any]) -> dict[str, bytes]:
        loaded: dict[str, bytes] = {}
        ordered = [e for e in entries_to_read if e.path not in sources]
        if ordered and not notice_emitted:
            _emit_fallback_notice(
                scanned_bytes=guard.scanned_bytes,
                claim_entries=sum(1 for e in ordered if e.path.startswith("claims/")),
            )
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
        scope.target_subject_paths
        or scope.validation_subject_paths
        or scope.target_claim_ids
        or scope.target_subject_kinds
    )
    partial_subjects = has_narrow_targets or ("subjects" not in scope.tree_prefixes)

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
            _emit_fallback_notice(scanned_bytes=scanned_bytes, claim_entries=claim_count)
            _read_entries(entries)
        else:
            import hashlib

            from cruxible_client.contracts.claims import LiteralClaimObject
            from cruxible_client.contracts.discovery import normalize_discovery_term
            from cruxible_client.contracts.semantic import SemanticAddress
            from cruxible_client.contracts.subject_kinds import subject_kind_path
            from cruxible_client.contracts.subjects import parse_subject
            from cruxible_core.indexes.subject_identity import (
                single_key,
                single_key_value,
                subject_kind_of,
            )

            # Coordinate-bounded indexed lookup: never scan all claims/ or attestations/.
            # When ``scope.lazy_vocabulary`` is set, also skip full vocabulary directory
            # scans and fetch only exact ClaimTypes/SubjectKinds/CaptureContracts by ID.
            initial_entries: dict[str, Any] = {}
            if not scope.lazy_vocabulary:
                vocab_prefixes = tuple(
                    p for p in scope.tree_prefixes if p not in _BULK_INDEXED_PREFIXES
                )
                if vocab_prefixes:
                    for entry in ledger.list_tree_with_sizes(
                        verified.git_oid, paths=vocab_prefixes
                    ):
                        initial_entries[entry.path] = entry

            def _stage_paths(paths: Sequence[str]) -> None:
                pending = tuple(
                    dict.fromkeys(
                        p for p in paths if p and p not in initial_entries and p not in sources
                    )
                )
                if not pending:
                    return
                for entry in ledger.list_tree_with_sizes(verified.git_oid, paths=pending):
                    initial_entries[entry.path] = entry

            resolved_subject_paths: set[str] = set()
            unknown_suggestion_kinds: set[str] = set()
            all_requested_subjects = tuple(
                sorted(scope.target_subject_paths | scope.validation_subject_paths)
            )
            if all_requested_subjects:
                if not scope.allow_alias_fallback:
                    _stage_paths(all_requested_subjects)
                    resolved_subject_paths.update(scope.target_subject_paths)
                else:
                    # Resolve shorthand `<kind>/<id>` using exact MVCC precedence:
                    # 1) live exact Subject ID
                    # 2) live semantic.alias on a live Subject of that kind
                    # 3) live single-key holder on a live Subject of that kind
                    # 4) retired exact Subject ID (when no live alias/key supersedes it)
                    _fetch_extra_paths(
                        all_requested_subjects,
                        detail=f"{scope.label} target subject probe",
                    )

                    def _resolve_shorthand_one(req_path: str) -> str | None:
                        kind, sid = subject_kind_of(req_path)
                        raw_exact = sources.get(req_path)
                        exact_retired = False
                        if raw_exact is not None:
                            exact_subj = parse_subject(raw_exact, path=req_path)
                            if exact_subj.lifecycle.state == "live":
                                return req_path
                            exact_retired = True

                        # 2) Live semantic.alias lookup (O(1) via artifact_links).
                        norm_term = normalize_discovery_term(sid)
                        alias_claim_paths = history.linked_paths(
                            target_keys=(f"{kind}\x00{norm_term}",),
                            link_kinds=("subject_alias",),
                        )
                        if alias_claim_paths:
                            _fetch_extra_paths(
                                alias_claim_paths,
                                detail=f"{scope.label} alias candidates for {kind}/{sid}",
                            )
                            alias_subj_candidates: set[str] = set()
                            for c_path in alias_claim_paths:
                                c_raw = sources.get(c_path)
                                if c_raw is None:
                                    continue
                                parsed_c = parse_claim(c_raw, path=c_path)
                                if (
                                    parsed_c.lifecycle.state == "live"
                                    and parsed_c.statement.predicate == "semantic.alias"
                                    and isinstance(parsed_c.statement.object, LiteralClaimObject)
                                    and isinstance(parsed_c.statement.object.value, str)
                                    and normalize_discovery_term(parsed_c.statement.object.value)
                                    == norm_term
                                    and parsed_c.statement.subject
                                    == SemanticAddress.whole_artifact(
                                        parsed_c.statement.subject.artifact_path
                                    )
                                    and parsed_c.statement.subject.artifact_path.startswith(
                                        f"subjects/{kind}/"
                                    )
                                ):
                                    alias_subj_candidates.add(
                                        parsed_c.statement.subject.artifact_path
                                    )
                            if alias_subj_candidates:
                                _fetch_extra_paths(
                                    alias_subj_candidates,
                                    detail=f"{scope.label} alias target subjects",
                                )
                                live_alias_targets = sorted(
                                    sp
                                    for sp in alias_subj_candidates
                                    if sp in sources
                                    and parse_subject(sources[sp], path=sp).lifecycle.state
                                    == "live"
                                )
                                if len(live_alias_targets) == 1:
                                    return live_alias_targets[0]
                                if len(live_alias_targets) > 1:
                                    # Ambiguous alias: candidates are staged in `sources` so
                                    # IdentityView produces the exact MVCC ambiguity refusal.
                                    return None

                        # 3) Live single-key lookup (O(1) via artifact_links).
                        sk_path = subject_kind_path(kind)
                        _fetch_extra_paths((sk_path,), detail=f"{scope.label} subject-kind {kind}")
                        if sk_path in sources:
                            try:
                                parsed_sk = parse_subject_kind(sources[sk_path], path=sk_path)
                            except Exception:
                                parsed_sk = None
                            if (
                                parsed_sk is not None
                                and parsed_sk.lifecycle.state == "live"
                                and len(parsed_sk.keys) == 1
                            ):
                                key_pred = parsed_sk.keys[0]
                                _fetch_extra_paths(
                                    (claim_type_path(key_pred),),
                                    detail=f"{scope.label} key claim-type {key_pred}",
                                )
                        sk = single_key(sources, kind)
                        key_val = None if sk is None else single_key_value(sk, sid)
                        if sk is not None and isinstance(key_val, str) and key_val:
                            val_hash = hashlib.sha256(key_val.encode("utf-8")).hexdigest()[:32]
                            key_claim_paths = history.linked_paths(
                                target_keys=(f"{kind}\x00{sk.predicate}\x00{val_hash}",),
                                link_kinds=("claim_key_literal",),
                            )
                            if key_claim_paths:
                                _fetch_extra_paths(
                                    key_claim_paths,
                                    detail=f"{scope.label} single-key candidates",
                                )
                                key_subj_candidates: set[str] = set()
                                for c_path in key_claim_paths:
                                    c_raw = sources.get(c_path)
                                    if c_raw is None:
                                        continue
                                    parsed_c = parse_claim(c_raw, path=c_path)
                                    if (
                                        parsed_c.lifecycle.state == "live"
                                        and parsed_c.statement.qualifier is None
                                        and parsed_c.statement.predicate == sk.predicate
                                        and isinstance(
                                            parsed_c.statement.object, LiteralClaimObject
                                        )
                                        and parsed_c.statement.object.value == key_val
                                        and parsed_c.statement.subject
                                        == SemanticAddress.whole_artifact(
                                            parsed_c.statement.subject.artifact_path
                                        )
                                        and parsed_c.statement.subject.artifact_path.startswith(
                                            f"subjects/{kind}/"
                                        )
                                    ):
                                        key_subj_candidates.add(
                                            parsed_c.statement.subject.artifact_path
                                        )
                                if key_subj_candidates:
                                    _fetch_extra_paths(
                                        key_subj_candidates,
                                        detail=f"{scope.label} key target subjects",
                                    )
                                    live_key_cands = sorted(
                                        sp
                                        for sp in key_subj_candidates
                                        if sp in sources
                                        and parse_subject(sources[sp], path=sp).lifecycle.state
                                        == "live"
                                    )
                                    if live_key_cands:
                                        # Load candidate Subjects' own claims so conflicting key
                                        # claims disqualify a holder identically to subject_key_of.
                                        cand_claims = history.linked_paths(
                                            target_keys=live_key_cands,
                                            link_kinds=("claim_subject",),
                                        )
                                        _fetch_extra_paths(
                                            cand_claims,
                                            detail=f"{scope.label} key holder conflict check",
                                        )
                                        live_key_cand_set = set(live_key_cands)
                                        vals_by_subject: dict[str, list[object]] = {
                                            sp: [] for sp in live_key_cands
                                        }
                                        for cp in cand_claims:
                                            c_raw = sources.get(cp)
                                            if c_raw is None:
                                                continue
                                            pc = parse_claim(c_raw, path=cp)
                                            sp = pc.statement.subject.artifact_path
                                            if (
                                                sp in live_key_cand_set
                                                and pc.lifecycle.state == "live"
                                                and pc.statement.qualifier is None
                                                and pc.statement.predicate == sk.predicate
                                                and pc.statement.subject
                                                == SemanticAddress.whole_artifact(sp)
                                            ):
                                                if isinstance(
                                                    pc.statement.object, LiteralClaimObject
                                                ):
                                                    vals_by_subject[sp].append(
                                                        pc.statement.object.value
                                                    )
                                                else:
                                                    vals_by_subject[sp].append(None)
                                        live_key_targets = [
                                            sp
                                            for sp in live_key_cands
                                            if len(vals_by_subject[sp]) == 1
                                            and vals_by_subject[sp][0] == key_val
                                        ]
                                        if len(live_key_targets) == 1:
                                            return live_key_targets[0]
                                        if len(live_key_targets) > 1:
                                            return None

                        # 4) Exact retired Subject wins if no live alias or single key matched.
                        if exact_retired:
                            return req_path
                        unknown_suggestion_kinds.add(kind)
                        return None

                    for req_path in sorted(scope.target_subject_paths):
                        resolved = _resolve_shorthand_one(req_path)
                        if resolved is not None:
                            resolved_subject_paths.add(resolved)
                    for req_path in sorted(scope.validation_subject_paths):
                        _resolve_shorthand_one(req_path)

            if unknown_suggestion_kinds:
                # Stage Subject shells only (no Claims) so unknown-ref nearest
                # suggestions match MVCC exactly.
                _stage_paths(tuple(f"subjects/{k}" for k in sorted(unknown_suggestion_kinds)))

            exact_subject_paths = frozenset(resolved_subject_paths)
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
                not scope.target_subject_paths
                and not scope.validation_subject_paths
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

            staged_list = [e for e in initial_entries.values() if e.path not in sources]
            initial_bytes = sum(max(0, int(e.size or 0)) for e in staged_list)
            initial_claims = sum(1 for e in staged_list if e.path.startswith("claims/"))
            guard.charge_tree_bytes(
                initial_bytes,
                claim_count=initial_claims,
                detail=f"{scope.label} bounded lookup",
            )
            _emit_fallback_notice(scanned_bytes=initial_bytes, claim_entries=initial_claims)
            _read_entries(staged_list)

            # Follow-up 1: For targeted Claim reads that display slot contenders or
            # upstream provenance, fetch slot contenders on the same Subject(s) and
            # upstream pinned Claims. Dependent discovery is NEVER materialized into
            # the scoped SQLite handle; summary cards run a bounded streaming hint probe.
            if target_claim_entries and scope.include_claim_neighbors:
                claim_subjects: set[str] = set()
                target_slots: set[tuple[str, str]] = set()
                upstream_claim_paths: set[str] = set()
                for entry in target_claim_entries:
                    raw = sources.get(entry.path)
                    if raw is None:
                        continue
                    parsed_c = parse_claim(raw, path=entry.path)
                    subj_p = parsed_c.statement.subject.artifact_path
                    claim_subjects.add(subj_p)
                    target_slots.add((subj_p, parsed_c.statement.predicate))
                    for pin in parsed_c.pins:
                        if pin.target.kind == "Claim" and _CLAIM_FULL_RE.fullmatch(pin.target.name):
                            upstream_claim_paths.add(claim_path(pin.target.name))
                if upstream_claim_paths:
                    _fetch_extra_paths(
                        upstream_claim_paths, detail=f"{scope.label} upstream pinned claims"
                    )
                if claim_subjects:
                    cand_paths = sorted(
                        p
                        for p in history.linked_paths(
                            target_keys=claim_subjects,
                            link_kinds=("claim_subject",),
                        )
                        if p.startswith("claims/") and p not in sources
                    )
                    if cand_paths:
                        cand_entries = [
                            e
                            for e in ledger.list_tree_with_sizes(
                                verified.git_oid, paths=tuple(cand_paths)
                            )
                            if e.path not in sources
                        ]
                        for start in range(0, len(cand_entries), _DIRECT_LEDGER_BLOB_BATCH):
                            batch = cand_entries[start : start + _DIRECT_LEDGER_BLOB_BATCH]
                            batch_bytes = sum(max(0, e.size or 0) for e in batch)
                            guard.check_transient_bytes(
                                batch_bytes * _TREE_MEMORY_AMPLIFICATION,
                                detail=f"{scope.label} slot contender scan",
                            )
                            blobs = ledger.read_blobs(tuple(e.oid for e in batch))
                            for e in batch:
                                c_raw = blobs.get(e.oid)
                                if c_raw is None:
                                    continue
                                cand = parse_claim(c_raw, path=e.path)
                                if (
                                    cand.statement.subject.artifact_path,
                                    cand.statement.predicate,
                                ) in target_slots:
                                    guard.charge_tree_bytes(
                                        len(c_raw),
                                        claim_count=1,
                                        detail=f"{scope.label} slot contender",
                                    )
                                    sources[e.path] = c_raw
            if target_claim_entries and scope.include_dependents_hint:
                for entry in target_claim_entries:
                    raw = sources.get(entry.path)
                    if raw is None:
                        continue
                    parsed_c = parse_claim(raw, path=entry.path)
                    dependents_hint[parsed_c.identity.qualified] = (
                        _probe_direct_ledger_live_dependents(
                            instance,
                            verified,
                            history=history,
                            target_path=entry.path,
                            target_claim=parsed_c,
                            loaded_sources=sources,
                            guard=guard,
                            label=scope.label,
                        )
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

            # Follow-up 4a: For `why` / explain reads, discover retired citation
            # neighbors across all three retirement-context relation kinds
            # (`capture`, `exact_external`, `same_version_span`) — both same-Subject
            # and cross-Subject — under strict bounds, verifying every candidate
            # strictly at `verified`. If any bound truncates or completeness cannot
            # be proven, fall back to a bounded ephemeral build under
            # `direct_ledger_exact` or refuse explicitly with 503.
            seed_claim_paths: tuple[str, ...] = (
                tuple(entry.path for entry in target_claim_entries)
                if target_claim_entries
                else tuple(sorted(path for path in sources if path.startswith("claims/")))
            )
            if seed_claim_paths and scope.include_citation_neighbors:
                from cruxible_client.contracts.claim_evidence_attachments import (
                    parse_claim_evidence as _parse_ce_neighbor,
                )
                from cruxible_client.contracts.source_references import ExternalSourceReference
                from cruxible_core.evidence.citation_relations import (
                    _same_version_span_key,
                    external_source_relation_subject,
                )
                from cruxible_core.indexes.sql_batch import select_in
                from cruxible_core.service.discovery.get import (
                    _SERVICE_ACCESS,
                    _predicate_applies_to_kind,
                )
                from cruxible_core.service.evidence.body_access import (
                    NO_RESTRICTED_ACCESS,
                    CaptureAccessResolver,
                )
                from cruxible_core.storage.capture_metadata import capture_envelope
                from cruxible_core.storage.read_positions import body_present

                def _require_complete_citation_neighbors(reason: str) -> None:
                    if fallback_reason == "direct_ledger_exact":
                        raise _NeedsCompleteCitationNeighborsError(reason)
                    guard.refuse_incomplete_citation_neighbors(reason=reason)

                live_seed_claims: list[Any] = []
                for path in seed_claim_paths:
                    raw = sources.get(path)
                    if raw is None:
                        continue
                    parsed_c = parse_claim(raw, path=path)
                    if parsed_c.lifecycle.state == "live":
                        live_seed_claims.append(parsed_c)
                if not target_claim_entries and scope.slot_field_hint:
                    base_hint = scope.slot_field_hint.split("[", 1)[0].strip()
                    resolved_pred_by_kind: dict[str, str | None] = {}

                    def _resolve_slot_predicate(subj_kind: str) -> str | None:
                        if subj_kind in resolved_pred_by_kind:
                            return resolved_pred_by_kind[subj_kind]
                        candidates = (
                            (base_hint, f"{subj_kind}.{base_hint}") if subj_kind else (base_hint,)
                        )
                        matched_pred: str | None = None
                        for candidate in candidates:
                            try:
                                ct_path = claim_type_path(candidate)
                            except (ClaimTypeFormatError, ValueError):
                                continue
                            ct_raw = sources.get(ct_path)
                            if ct_raw is None:
                                continue
                            try:
                                ct_obj = parse_claim_type(ct_raw, path=ct_path)
                            except Exception:
                                continue
                            if _predicate_applies_to_kind(ct_obj, subj_kind):
                                matched_pred = candidate
                                break
                        resolved_pred_by_kind[subj_kind] = matched_pred
                        return matched_pred

                    narrowed: list[Any] = []
                    if exact_subject_paths:
                        for c in live_seed_claims:
                            subj_path = c.statement.subject.artifact_path
                            if subj_path not in exact_subject_paths:
                                continue
                            subj_kind = (
                                subj_path[len("subjects/") :].split("/", 1)[0]
                                if subj_path.startswith("subjects/")
                                else ""
                            )
                            resolved_pred = _resolve_slot_predicate(subj_kind)
                            if resolved_pred is not None and c.statement.predicate == resolved_pred:
                                narrowed.append(c)
                    # Only a single live Claim in the requested slot renders a `why` card;
                    # empty (`ref_not_found`) and ambiguous (`ref_ambiguous`) slots must not
                    # fall back to unrelated live Claims on the Subject.
                    live_seed_claims = narrowed if len(narrowed) == 1 else []
                live_target_identities: set[str] = set()
                target_capture_digests: set[str] = set()
                for parsed_c in live_seed_claims:
                    live_target_identities.add(parsed_c.identity.qualified)
                    for ref in claim_citation_references(parsed_c):
                        target_capture_digests.add(ref.capture_digest)
                if live_target_identities:
                    for path, raw in list(sources.items()):
                        if not path.startswith("claim-evidence/"):
                            continue
                        ce_obj = _parse_ce_neighbor(raw, path=path)
                        if (
                            ce_obj.lifecycle.state == "live"
                            and ce_obj.claim.qualified in live_target_identities
                        ):
                            for cit in ce_obj.backing.citations:
                                target_capture_digests.add(cit.capture_digest)

                if target_capture_digests:
                    neighbor_claim_ids: set[str] = set()
                    neighbor_subjects: set[str] = set()

                    def _collect_claim_subjects(parsed_n: Any) -> None:
                        neighbor_subjects.add(parsed_n.statement.subject.artifact_path)
                        n_obj = parsed_n.statement.object
                        if isinstance(n_obj, SubjectClaimObject):
                            neighbor_subjects.add(n_obj.address.artifact_path)
                        else:
                            n_obj_of = getattr(n_obj, "of", None)
                            if isinstance(n_obj_of, SubjectClaimObject):
                                neighbor_subjects.add(n_obj_of.address.artifact_path)

                    # Part A: Bounded `capture` neighbor lookup via artifact_links.
                    shared_cap_paths, shared_truncated = history.linked_paths_bounded(
                        target_keys=target_capture_digests,
                        link_kinds=("claim_capture", "claim_evidence_capture"),
                        limit=_CITATION_NEIGHBOR_PATH_CAP,
                        max_rows=_CITATION_NEIGHBOR_ROW_CAP,
                    )
                    if shared_truncated:
                        _require_complete_citation_neighbors(
                            f"shared-capture lookup exceeded cap "
                            f"({_CITATION_NEIGHBOR_PATH_CAP} paths / "
                            f"{_CITATION_NEIGHBOR_ROW_CAP} rows)"
                        )
                    newly_fetched = _fetch_extra_paths(
                        shared_cap_paths,
                        detail=f"{scope.label} shared-capture citation neighbors",
                    )
                    extra_owners: set[str] = set()
                    for n_path, n_raw in newly_fetched.items():
                        if n_path.startswith("claim-evidence/"):
                            ce_obj = _parse_ce_neighbor(n_raw, path=n_path)
                            if ce_obj.lifecycle.state == "live":
                                extra_owners.add(claim_path(ce_obj.claim.name))
                    if extra_owners:
                        newly_fetched.update(
                            _fetch_extra_paths(
                                extra_owners,
                                detail=f"{scope.label} shared-capture attachment owners",
                            )
                        )
                    for n_path, n_raw in newly_fetched.items():
                        if not n_path.startswith("claims/"):
                            continue
                        parsed_n = parse_claim(n_raw, path=n_path)
                        neighbor_claim_ids.add(parsed_n.identity.qualified)
                        _collect_claim_subjects(parsed_n)

                    # Part B: Bounded `exact_external` and `same_version_span`
                    # discovery (same-Subject and cross-Subject) seeded from HEAD's
                    # `citation_group_members` plus a bounded post-`at` delta of
                    # `(claim, claim-evidence)` mutations, then verified at `verified`.
                    head_coord = instance.accepted_coordinate()
                    if not instance.has_retained_projection(head_coord):
                        _require_complete_citation_neighbors(
                            "head retained projection is unavailable; cannot prove "
                            "complete external/span retirement relations"
                        )
                    ext_candidate_claims: set[str] = set()
                    with instance.bind_accepted_projection(head_coord) as head_proj:
                        head_conn = head_proj.typed.connection
                        # Claim retirement is terminal and accepted Claims are never
                        # deleted, so zero retired Claims at HEAD proves zero retired
                        # Claims existed at `verified` in O(1).
                        has_retired_at_head = (
                            head_conn.execute(
                                "SELECT 1 FROM claims WHERE lifecycle = 'retired' LIMIT 1"
                            ).fetchone()
                            is not None
                        )
                        if has_retired_at_head:
                            target_ext_groups: set[tuple[str, str]] = set()
                            sorted_target_caps = sorted(target_capture_digests)
                            head_cap_rows = list(
                                select_in(
                                    head_conn,
                                    "SELECT c.capture_digest, s.kind "
                                    "FROM captures c "
                                    "JOIN source_references s "
                                    "ON s.source_ref_key = c.source_ref_key "
                                    "WHERE c.capture_digest IN ({})",
                                    sorted_target_caps,
                                )
                            )
                            head_cap_kind = {str(row[0]): str(row[1]) for row in head_cap_rows}
                            unresolved_target_caps: list[str] = []
                            for cap_dig in sorted_target_caps:
                                src_kind = head_cap_kind.get(cap_dig)
                                if src_kind is None:
                                    unresolved_target_caps.append(cap_dig)
                                    continue
                                if src_kind != "external":
                                    continue
                                sample_use = head_conn.execute(
                                    "SELECT owner_key, use_key FROM citation_uses "
                                    "WHERE capture_digest = ? AND owner_kind = 'Claim' LIMIT 1",
                                    (cap_dig,),
                                ).fetchone()
                                if sample_use is None:
                                    unresolved_target_caps.append(cap_dig)
                                    continue
                                for g_kind, g_key in head_conn.execute(
                                    "SELECT group_kind, group_key "
                                    "FROM citation_group_members "
                                    "WHERE claim_identity = ? AND citation_id = ?",
                                    (sample_use[0], sample_use[1]),
                                ):
                                    if g_kind in ("exact_external", "same_version_span"):
                                        target_ext_groups.add((str(g_kind), str(g_key)))

                            if unresolved_target_caps:
                                effective_access = (
                                    NO_RESTRICTED_ACCESS if access is None else access
                                )
                                withheld_unresolved: set[str] = set()
                                if not effective_access.can_read_restricted:
                                    withheld_map, _ = CaptureAccessResolver(
                                        instance, verified, projection=head_proj
                                    ).withheld(unresolved_target_caps, effective_access)
                                    withheld_unresolved = set(withheld_map)
                                disk_bodies = instance._disk_body_store()
                                for cap_dig in unresolved_target_caps:
                                    if body_present(disk_bodies, cap_dig) is False:
                                        continue
                                    if cap_dig in withheld_unresolved:
                                        _require_complete_citation_neighbors(
                                            f"restricted target Capture {cap_dig[:19]} is absent "
                                            "from HEAD; cannot resolve external/span groups "
                                            "without reading restricted CAS bytes"
                                        )
                                    guard.before_citation_envelope(cap_dig, disk_bodies)
                                    try:
                                        env = capture_envelope(
                                            disk_bodies, cap_dig, access=_SERVICE_ACCESS
                                        )
                                    except CasError:
                                        continue
                                    cap_size = _stat_cas_size(cap_dig, disk_bodies)
                                    if cap_size is not None:
                                        guard.record_retained_citation_envelope(cap_dig, cap_size)
                                    if isinstance(env.source, ExternalSourceReference):
                                        target_ext_groups.add(
                                            (
                                                "exact_external",
                                                external_source_relation_subject(env.source),
                                            )
                                        )
                                        span = _same_version_span_key(
                                            {"source": env.source.model_dump(mode="json")}
                                        )
                                        if span is not None:
                                            target_ext_groups.add(("same_version_span", span[0]))

                            if target_ext_groups:
                                # Seed 1: Bounded scan of HEAD's citation_group_members
                                # for target groups (capped on raw rows scanned so large
                                # live-heavy groups never cause O(N) SQLite scans).
                                scanned_group_rows = 0
                                raw_group_claims: set[str] = set()
                                for g_kind, g_key in sorted(target_ext_groups):
                                    remaining_rows = (
                                        _CITATION_NEIGHBOR_ROW_CAP - scanned_group_rows + 1
                                    )
                                    rows = head_conn.execute(
                                        "SELECT claim_identity "
                                        "FROM citation_group_members "
                                        "WHERE group_kind = ? AND group_key = ? "
                                        "LIMIT ?",
                                        (g_kind, g_key, remaining_rows),
                                    ).fetchall()
                                    scanned_group_rows += len(rows)
                                    if scanned_group_rows > _CITATION_NEIGHBOR_ROW_CAP:
                                        _require_complete_citation_neighbors(
                                            f"HEAD citation group ({g_kind}) exceeded bounded "
                                            f"row cap ({_CITATION_NEIGHBOR_ROW_CAP} rows)"
                                        )
                                    for (cid,) in rows:
                                        raw_group_claims.add(str(cid))
                                if raw_group_claims:
                                    for (cid,) in select_in(
                                        head_conn,
                                        "SELECT identity FROM claims "
                                        "WHERE lifecycle = 'retired' AND identity IN ({})",
                                        sorted(raw_group_claims),
                                    ):
                                        ext_candidate_claims.add(str(cid))

                                # Seed 2: Bounded post-`at` mutation delta proving
                                # completeness against any Claim or attachment mutated,
                                # retired, or removed between `verified` and `head_coord`.
                                at_seq = history.sequence
                                if head_coord != verified:
                                    with instance.accepted_history_reader(
                                        at=AcceptedCoordinate.from_internal(head_coord)
                                    ) as head_history:
                                        head_seq = head_history.sequence
                                        if head_seq > at_seq:
                                            (
                                                mutated_claims,
                                                mutated_atts,
                                                delta_truncated,
                                            ) = head_history.post_sequence_claim_members_bounded(
                                                after_sequence=at_seq,
                                                up_to_sequence=head_seq,
                                                limit=_POST_AT_MUTATION_ROW_CAP,
                                            )
                                            if delta_truncated:
                                                _require_complete_citation_neighbors(
                                                    "post-coordinate member delta exceeded "
                                                    f"bounded cap ({_POST_AT_MUTATION_ROW_CAP} "
                                                    "member rows)"
                                                )
                                            if mutated_claims:
                                                claim_ids_mut = sorted(
                                                    {
                                                        ident
                                                        or (
                                                            "Claim:"
                                                            + path.rsplit("/", 1)[-1].removesuffix(
                                                                ".json"
                                                            )
                                                        )
                                                        for path, ident in mutated_claims
                                                    }
                                                )
                                                head_lifecycles = {
                                                    str(row[0]): str(row[1])
                                                    for row in select_in(
                                                        head_conn,
                                                        "SELECT identity, lifecycle FROM claims "
                                                        "WHERE identity IN ({})",
                                                        claim_ids_mut,
                                                    )
                                                }
                                                for cid in claim_ids_mut:
                                                    if head_lifecycles.get(cid) != "live":
                                                        ext_candidate_claims.add(cid)
                                            if mutated_atts:
                                                att_by_id = {
                                                    (
                                                        ident
                                                        or (
                                                            "ClaimEvidence:"
                                                            + path.rsplit("/", 1)[-1].removesuffix(
                                                                ".json"
                                                            )
                                                        )
                                                    ): path
                                                    for path, ident in mutated_atts
                                                }
                                                att_rows = {
                                                    str(row[0]): (
                                                        str(row[1]),
                                                        None if row[2] is None else str(row[2]),
                                                    )
                                                    for row in select_in(
                                                        head_conn,
                                                        "SELECT ce.identity, ce.claim_identity, "
                                                        "c.lifecycle "
                                                        "FROM claim_evidence ce "
                                                        "LEFT JOIN claims c "
                                                        "ON c.identity = ce.claim_identity "
                                                        "WHERE ce.identity IN ({})",
                                                        sorted(att_by_id),
                                                    )
                                                }
                                                missing_att_paths: list[str] = []
                                                for eid, att_path in sorted(att_by_id.items()):
                                                    found_att = att_rows.get(eid)
                                                    if found_att is None:
                                                        missing_att_paths.append(att_path)
                                                    elif found_att[1] != "live":
                                                        ext_candidate_claims.add(found_att[0])
                                                if missing_att_paths:
                                                    hist_att_entries = ledger.list_tree_with_sizes(
                                                        verified.git_oid,
                                                        paths=tuple(missing_att_paths),
                                                    )
                                                    if hist_att_entries:
                                                        att_blobs = ledger.read_blobs(
                                                            tuple(e.oid for e in hist_att_entries)
                                                        )
                                                        for e in hist_att_entries:
                                                            a_raw = att_blobs.get(e.oid)
                                                            if a_raw is None:
                                                                continue
                                                            att_obj = _parse_ce_neighbor(
                                                                a_raw, path=e.path
                                                            )
                                                            ext_candidate_claims.add(
                                                                att_obj.claim.qualified
                                                            )

                    ext_candidate_claims.difference_update(live_target_identities)
                    if len(ext_candidate_claims) > _CITATION_NEIGHBOR_PATH_CAP:
                        _require_complete_citation_neighbors(
                            f"external/span candidate set exceeded cap "
                            f"({len(ext_candidate_claims)} > {_CITATION_NEIGHBOR_PATH_CAP})"
                        )
                    new_ext_paths = sorted(
                        {
                            claim_path(cid.removeprefix("Claim:"))
                            for cid in ext_candidate_claims
                            if claim_path(cid.removeprefix("Claim:")) not in sources
                        }
                    )
                    if new_ext_paths:
                        ext_entries = [
                            e
                            for e in ledger.list_tree_with_sizes(
                                verified.git_oid, paths=tuple(new_ext_paths)
                            )
                            if e.path not in sources
                        ]
                        for start in range(0, len(ext_entries), _DIRECT_LEDGER_BLOB_BATCH):
                            batch = ext_entries[start : start + _DIRECT_LEDGER_BLOB_BATCH]
                            batch_bytes = sum(max(0, e.size or 0) for e in batch)
                            guard.check_transient_bytes(
                                batch_bytes * _TREE_MEMORY_AMPLIFICATION,
                                detail=f"{scope.label} external/span candidate verification",
                            )
                            blobs = ledger.read_blobs(tuple(e.oid for e in batch))
                            for e in batch:
                                c_raw = blobs.get(e.oid)
                                if c_raw is None:
                                    continue
                                cand = parse_claim(c_raw, path=e.path)
                                if cand.lifecycle.state != "retired":
                                    continue
                                guard.charge_tree_bytes(
                                    len(c_raw),
                                    claim_count=1,
                                    detail=f"{scope.label} external/span retired neighbor",
                                )
                                sources[e.path] = c_raw
                                neighbor_claim_ids.add(cand.identity.qualified)
                                _collect_claim_subjects(cand)

                    if neighbor_subjects:
                        _fetch_extra_paths(
                            neighbor_subjects,
                            detail=f"{scope.label} citation neighbor subjects",
                        )
                    if neighbor_claim_ids and want_attachments:
                        neighbor_atts, att_truncated = history.linked_paths_bounded(
                            target_keys=neighbor_claim_ids,
                            link_kinds=("claim_evidence_claim",),
                            limit=_CITATION_NEIGHBOR_PATH_CAP,
                            max_rows=_CITATION_NEIGHBOR_ROW_CAP,
                        )
                        if att_truncated:
                            _require_complete_citation_neighbors(
                                f"citation neighbor attachment lookup exceeded cap "
                                f"({_CITATION_NEIGHBOR_PATH_CAP} paths / "
                                f"{_CITATION_NEIGHBOR_ROW_CAP} rows)"
                            )
                        if neighbor_atts:
                            _fetch_extra_paths(
                                neighbor_atts,
                                detail=f"{scope.label} citation neighbor attachments",
                            )

            # Follow-up 4b: When ``scope.lazy_vocabulary`` is enabled, fetch ONLY the
            # exact ClaimTypes (plus short-name collision probes), SubjectKinds, and
            # CaptureContracts referenced by loaded Claims, Subjects, Attachments, and
            # cited Captures — zero full-directory enumeration of vocabulary prefixes.
            if scope.lazy_vocabulary:
                from cruxible_client.contracts.accepted_attestations import (
                    parse_accepted_attestation,
                )
                from cruxible_client.contracts.captures import capture_contract_path
                from cruxible_client.contracts.claim_evidence_attachments import (
                    parse_claim_evidence,
                )
                from cruxible_core.storage.capture_envelope_index import CaptureEnvelopeIndex

                exact_vocab_paths: set[str] = set()
                cited_for_contracts: list[str] = []
                for path, raw in list(sources.items()):
                    if path.startswith("claims/"):
                        parsed_c = parse_claim(raw, path=path)
                        pred = parsed_c.statement.predicate
                        exact_vocab_paths.add(claim_type_path(pred))
                        subj_path = parsed_c.statement.subject.artifact_path
                        if subj_path.startswith("subjects/"):
                            subj_kind = subj_path[len("subjects/") :].split("/", 1)[0]
                            exact_vocab_paths.add(subject_kind_path(subj_kind))
                            prefix = f"{subj_kind}."
                            if pred.startswith(prefix):
                                short_pred = pred[len(prefix) :]
                                try:
                                    exact_vocab_paths.add(claim_type_path(short_pred))
                                except (ClaimTypeFormatError, ValueError):
                                    pass
                        for pin in parsed_c.pins:
                            if pin.target.kind == "ClaimType":
                                exact_vocab_paths.add(claim_type_path(pin.target.name))
                            elif pin.target.kind == "CaptureContract":
                                exact_vocab_paths.add(capture_contract_path(pin.target.name))
                            elif pin.target.kind == "SubjectKind":
                                exact_vocab_paths.add(subject_kind_path(pin.target.name))
                        for ref in claim_citation_references(parsed_c):
                            cited_for_contracts.append(ref.capture_digest)
                    elif path.startswith("subjects/"):
                        subj_kind = path[len("subjects/") :].split("/", 1)[0]
                        exact_vocab_paths.add(subject_kind_path(subj_kind))
                        if scope.slot_field_hint:
                            for candidate_pred in (
                                scope.slot_field_hint,
                                f"{subj_kind}.{scope.slot_field_hint}",
                            ):
                                try:
                                    exact_vocab_paths.add(claim_type_path(candidate_pred))
                                except (ClaimTypeFormatError, ValueError):
                                    pass
                    elif path.startswith("claim-evidence/"):
                        att_ev = parse_claim_evidence(raw, path=path)
                        for pin in att_ev.pins:
                            if pin.target.kind == "CaptureContract":
                                exact_vocab_paths.add(capture_contract_path(pin.target.name))
                        if att_ev.lifecycle.state == "live":
                            for citation in att_ev.backing.citations:
                                cited_for_contracts.append(citation.capture_digest)
                    elif path.startswith("attestations/"):
                        att_rec = parse_accepted_attestation(raw, path=path)
                        cited_for_contracts.extend(att_rec.statement.cited_capture_digests)
                if cited_for_contracts:
                    contract_digests = sorted(
                        set(
                            CaptureEnvelopeIndex(instance._disk_body_store())
                            .contracts_of(cited_for_contracts)
                            .values()
                        )
                    )
                    for c_digest in contract_digests:
                        loc = history.artifact(c_digest)
                        if loc is not None and loc.path.startswith("capture-contracts/"):
                            exact_vocab_paths.add(loc.path)
                if exact_vocab_paths:
                    loaded_vocab = _fetch_extra_paths(
                        exact_vocab_paths,
                        detail=f"{scope.label} referenced vocabulary",
                    )
                    extra_ct_contracts: set[str] = set()
                    for v_path, v_raw in loaded_vocab.items():
                        if v_path.startswith("claim-types/"):
                            try:
                                parsed_ct = parse_claim_type(v_raw, path=v_path)
                            except Exception:
                                continue
                            for pin in parsed_ct.pins:
                                if pin.target.kind == "CaptureContract":
                                    extra_ct_contracts.add(capture_contract_path(pin.target.name))
                    if extra_ct_contracts:
                        _fetch_extra_paths(
                            extra_ct_contracts,
                            detail=f"{scope.label} claim-type capture contracts",
                        )

            # Follow-up 5: For Subject summaries displaying Notes, load bounded latest
            # observations for those displayed `(source_id, section)` pairs so
            # `changed_since_cited` matches MVCC even when an unrelated Subject holds
            # the newer observation (zero work when the Subject has no Notes).
            if scope.include_backlinks and exact_subject_paths:
                from cruxible_client.contracts.captures import (
                    FOREIGN_SOURCE_SELECTOR_TYPE,
                    foreign_source_capture_contract,
                )
                from cruxible_client.contracts.claim_evidence_attachments import (
                    parse_claim_evidence,
                )
                from cruxible_client.contracts.get_reads import GET_CARD_LINKS
                from cruxible_client.contracts.notes import capture_section, parse_note
                from cruxible_core.indexes.evidence.backlinks import _section_text, section_target
                from cruxible_core.service.discovery.get import (
                    _SERVICE_ACCESS,
                    _predicate_applies_to_kind,
                )
                from cruxible_core.storage.capture_metadata import capture_envelope

                target_identities = {
                    "Subject:" + p.removeprefix("subjects/").removesuffix(".json")
                    for p in exact_subject_paths
                }
                live_target_notes = []
                for path, raw in sorted(sources.items()):
                    if not path.startswith("notes/"):
                        continue
                    parsed_note = parse_note(raw, path=path)
                    if parsed_note.lifecycle.state == "live" and any(
                        t.qualified in target_identities for t in parsed_note.about
                    ):
                        live_target_notes.append(parsed_note)
                if live_target_notes:
                    live_target_notes.sort(key=lambda n: n.identity.qualified)
                    displayed_notes = live_target_notes[:GET_CARD_LINKS]
                    displayed_section_targets = tuple(
                        dict.fromkeys(
                            section_target(n.source_id, n.section) for n in displayed_notes
                        )
                    )
                    displayed_section_keys = {
                        (n.source_id, _section_text(n.section)) for n in displayed_notes
                    }
                    displayed_source_ids = sorted({n.source_id for n in displayed_notes})
                    # 5a: Other Notes on the same `(source_id, section)` via `note_section`.
                    peer_notes = history.linked_paths(
                        target_keys=displayed_section_targets,
                        link_kinds=("note_section",),
                    )
                    if peer_notes:
                        _fetch_extra_paths(peer_notes, detail=f"{scope.label} peer section notes")
                    # 5b: Other Claims/Attachments citing a section Capture of those files.
                    bodies = instance._disk_body_store()
                    expected_contract_ids = {
                        foreign_source_capture_contract(src_id).identity.qualified
                        for src_id in displayed_source_ids
                    }
                    section_contract_digests: set[str] = set()
                    for path, raw in sources.items():
                        if not path.startswith("capture-contracts/"):
                            continue
                        try:
                            cc = parse_capture_contract(raw, path=path)
                        except Exception:
                            continue
                        is_matching_foreign = cc.identity.qualified in expected_contract_ids
                        has_foreign_selector = any(
                            getattr(pin, "target_kind", None) == "selector-schema"
                            and getattr(pin, "target_id", None) == FOREIGN_SOURCE_SELECTOR_TYPE
                            for pin in getattr(cc, "component_pins", ()) or ()
                        )
                        is_generic_foreign = (
                            has_foreign_selector
                            and not cc.identity.name.startswith("foreign-source.")
                        )
                        if is_matching_foreign or is_generic_foreign:
                            section_contract_digests.add(capture_contract_digest(cc).tagged)
                            for occ in history.occurrences(cc.identity.qualified):
                                section_contract_digests.add(occ.artifact_digest)
                    for ident in expected_contract_ids:
                        for occ in history.occurrences(ident):
                            section_contract_digests.add(occ.artifact_digest)
                    if section_contract_digests:
                        cand_caps, complete = bodies.capture_envelopes.captures(
                            section_contract_digests, limit=4096
                        )
                        if not complete:
                            if fallback_reason == "direct_ledger_exact":
                                raise _NeedsCompleteBacklinksError()
                            guard.refuse_incomplete_backlinks(
                                observed_captures=len(cand_caps),
                                limit_captures=4096,
                            )
                        if cand_caps:
                            cap_pairs = history.linked_pairs(
                                target_keys=cand_caps,
                                link_kinds=("claim_capture", "claim_evidence_capture"),
                            )
                            paths_by_cap: dict[str, list[str]] = {}
                            for cap_dig, src_path in cap_pairs:
                                paths_by_cap.setdefault(cap_dig, []).append(src_path)
                            citing_paths: set[str] = set()
                            for cap_dig, linked in paths_by_cap.items():
                                if all(p in sources for p in linked):
                                    continue
                                guard.before_citation_envelope(cap_dig, bodies)
                                try:
                                    env = capture_envelope(bodies, cap_dig, access=_SERVICE_ACCESS)
                                except CasError:
                                    continue
                                cap_size = _stat_cas_size(cap_dig, bodies)
                                if cap_size is not None:
                                    guard.record_retained_citation_envelope(cap_dig, cap_size)
                                found_sec = capture_section(env)
                                if (
                                    found_sec is not None
                                    and (found_sec[0], _section_text(found_sec[1]))
                                    in displayed_section_keys
                                ):
                                    citing_paths.update(linked)
                            if citing_paths:
                                loaded_citing = _fetch_extra_paths(
                                    citing_paths,
                                    detail=f"{scope.label} peer section citations",
                                )
                                parent_claims: set[str] = set()
                                for c_path, c_raw in loaded_citing.items():
                                    if c_path.startswith("claim-evidence/"):
                                        ce = parse_claim_evidence(c_raw, path=c_path)
                                        if ce.lifecycle.state == "live":
                                            parent_claims.add(claim_path(ce.claim.name))
                                if parent_claims:
                                    _fetch_extra_paths(
                                        parent_claims,
                                        detail=f"{scope.label} peer attachment parent claims",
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
                guard.record_sqlite_memory(observed_bytes)

            guard.begin_sqlite_write_transaction()
            conn.execute("BEGIN")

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
                bodies=None,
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
            # Sample write-phase SQLite memory (including rollback journal headroom)
            # strictly BEFORE COMMIT, and release it only AFTER static COMMIT completes.
            pre_static_commit = _sqlite_memory_usage_bytes(conn, include_journal=False)
            guard.record_sqlite_memory(pre_static_commit)
            if not conn.in_transaction:
                raise RuntimeError("static write transaction ended before pre-commit COMMIT")
            conn.commit()
            post_static_commit = _sqlite_memory_usage_bytes(conn, include_journal=False)
            guard.end_sqlite_write_transaction(
                post_static_commit,
                keep_temp_headroom=(not scope.include_citations and not scope.query_only),
            )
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
    setattr(handle, "_partial_subjects", partial_subjects)
    setattr(handle, "_direct_ledger_sources", sources)
    if dependents_hint:
        setattr(handle, "_direct_ledger_dependents_hint", dependents_hint)
    # Prevent nested ``with instance.bind_accepted_projection(coordinate):`` blocks
    # from closing the shared in-memory handle while the outer scope is active.
    handle._release = lambda _h: True
    try:
        unindexed_withheld: frozenset[str] = frozenset()
        if scope.include_citations:
            unindexed_withheld = _populate_direct_ledger_citations(
                instance,
                verified,
                conn=conn,
                handle=handle,
                parsed=parsed,
                sources=sources,
                scope=scope,
                guard=guard,
                access=access,
                on_memory_check=_record_sqlite_with_temp,
            )
        setattr(handle, "_direct_ledger_unindexed_withheld", unindexed_withheld)
        if not scope.query_only and not guard._sqlite_write_tx_active:
            guard.end_sqlite_write_transaction(
                _sqlite_memory_usage_bytes(conn, include_journal=False),
                keep_temp_headroom=True,
            )
        if scope.query_only:
            conn.execute("PRAGMA query_only = ON")
    except BaseException:
        handle._release = None
        handle.close()
        raise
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
    access: BodyAccessContext | None = None,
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
        narrow=scope.narrow_memory_budget,
        history_generations=history_generations,
        reason=scope.label,
    )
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
            access=access,
        )
        existing = _ACTIVE_DIRECT_LEDGER_HANDLES.get()
        updated = dict(existing) if existing is not None else {}
        key = _coordinate_key(instance, coordinate)
        updated[key] = handle
        token = _ACTIVE_DIRECT_LEDGER_HANDLES.set(updated)
        guard_token = _ACTIVE_DIRECT_LEDGER_GUARD.set(guard)
        try:
            yield notice
        finally:
            _ACTIVE_DIRECT_LEDGER_GUARD.reset(guard_token)
            _ACTIVE_DIRECT_LEDGER_HANDLES.reset(token)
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


def _resolve_scope_for_coordinate(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    scope: DirectLedgerReadScope,
) -> DirectLedgerReadScope:
    """Resolve raw artifact-path precedence before selecting ANY direct scope.

    Mirrors ``get.py:635`` across exact, preferred, and budget-refusal fallback
    routes: if an untyped ``<prefix>/<id>.json`` ref actually names a ledger
    artifact (such as ``documents/guide.json`` or ``subject-kinds/pkg.json``),
    switch from Subject-scoped routing to general artifact scope so preferred
    and fallback direct reads never drop the target artifact.
    """

    if scope.raw_artifact_path_candidate is None:
        return scope
    raw_hits = instance._ledger.list_tree_with_sizes(
        coordinate.git_oid, paths=(scope.raw_artifact_path_candidate,)
    )
    if raw_hits:
        return DirectLedgerReadScope(
            tree_prefixes=_ALL_SEMANTIC_PREFIXES,
            include_citations=scope.include_citations,
            include_backlinks=scope.include_backlinks,
            query_only=scope.query_only,
            exact_lookup=False,
            label=f"get_raw_artifact_{scope.label}",
        )
    return replace(scope, raw_artifact_path_candidate=None)


def _is_eligible_exact_lookup(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    scope: DirectLedgerReadScope,
) -> bool:
    """Whether ``scope`` qualifies for default direct-ledger exact routing."""

    if not scope.exact_lookup:
        return False
    if scope.raw_artifact_path_candidate is not None:
        raw_hits = instance._ledger.list_tree_with_sizes(
            coordinate.git_oid, paths=(scope.raw_artifact_path_candidate,)
        )
        if raw_hits:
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
    access: BodyAccessContext | None,
) -> tuple[_T, tuple[str, ...]]:
    """Run ``operation`` with default exact direct-ledger routing and bounded fallback.

    - Requires an explicit ``access`` argument (``None`` fails closed to
      ``NO_RESTRICTED_ACCESS``) and binds ``scoped_body_access(effective_access)``
      across both retained and evicted execution paths so unindexed restricted
      Captures never diverge between retained MVCC and evicted direct-ledger reads.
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
    from cruxible_core.service.evidence.body_access import (
        NO_RESTRICTED_ACCESS,
        scoped_body_access,
    )

    effective_access = access or NO_RESTRICTED_ACCESS
    with scoped_body_access(effective_access), collect_direct_ledger_notices() as notices:
        if not needs_historical_rebuild(instance, coordinate):
            return operation(), tuple(notices)
        budget = instance.historical_projections.budget
        scope = _resolve_scope_for_coordinate(instance, coordinate, scope_factory())
        if budget.prefer_direct_ledger:
            with direct_ledger_projection_context(
                instance,
                coordinate,
                scope=scope,
                fallback_reason="direct_ledger_preferred",
                emit_notice=True,
                access=effective_access,
            ):
                return operation(), tuple(notices)
        if budget.direct_ledger_exact_lookups and _is_eligible_exact_lookup(
            instance, coordinate, scope
        ):
            try:
                with direct_ledger_projection_context(
                    instance,
                    coordinate,
                    scope=scope,
                    fallback_reason="direct_ledger_exact",
                    emit_notice=False,
                    access=effective_access,
                ):
                    return operation(), tuple(notices)
            except (_NeedsCompleteBacklinksError, _NeedsCompleteCitationNeighborsError):
                pass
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
                access=effective_access,
            ):
                return operation(), tuple(notices)


__all__ = [
    "DirectLedgerBudgetGuard",
    "DirectLedgerReadScope",
    "FALLBACK_ELIGIBLE_ERROR_CODES",
    "active_direct_ledger_guard",
    "active_direct_ledger_handle",
    "collect_direct_ledger_notices",
    "direct_ledger_projection_context",
    "estimate_direct_ledger_memory_bytes",
    "format_direct_ledger_fallback_notice",
    "guard_direct_ledger_citation_envelope",
    "listed_kind_tree_prefixes",
    "needs_historical_rebuild",
    "record_direct_ledger_citation_envelope",
    "record_direct_ledger_notice",
    "run_with_direct_ledger_fallback",
    "scope_for_claim_reads",
    "scope_for_get",
    "scope_for_query",
    "scope_for_sql",
    "verify_direct_ledger_coordinate",
]
