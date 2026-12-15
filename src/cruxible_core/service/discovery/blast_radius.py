"""O(min(affected, budget)) transitive ``based_on`` blast-radius queries over typed SQLite state.

Every query walks maintained index prefixes in exact index order (no temporary B-trees,
no Git blob reads, no JSON parses, and no full-population scans):

* ``pins INDEXED BY pins_by_target`` streamed per ``edge_kind`` and merged lazily by
  ``source_identity``
* ``pins INDEXED BY pins_by_target_digest`` for unresolved legacy ``consumed_claim_input`` rows
* primary-key lookups on ``claims(identity)`` and ``artifact_versions(identity, ...)``
* ``claims INDEXED BY claims_by_subject_predicate`` in index order for Subject inspection

Both emitted nodes AND inspected candidate rows (including retired dependents) are bounded
by explicit budgets so hub premises cost O(budget) regardless of live or retired fan-out.
"""

from __future__ import annotations

import contextlib
import sqlite3
from collections import deque
from collections.abc import Callable, Generator, Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from cruxible_client.contracts.blast_radius import (
    BLAST_RADIUS_DEFAULT_MAX_DEPTH,
    BLAST_RADIUS_DEFAULT_MAX_INSPECTED,
    BLAST_RADIUS_DEFAULT_MAX_NODES,
    BLAST_RADIUS_DEFAULT_MAX_ROOTS,
    BlastRadius,
    BlastRadiusDependent,
    BlastRadiusEdgeKind,
    BlastRadiusRoot,
    BlastRadiusTrigger,
)
from cruxible_client.contracts.claims import BASED_ON_CLAIM_PIN_ROLE, claim_path
from cruxible_client.contracts.primitives import canonical_json
from cruxible_core.indexes.subject_identity import subject_kind_of
from cruxible_core.service.discovery.field_names import is_reserved_field_name

if TYPE_CHECKING:
    from cruxible_client.contracts.write import ChangeOutcome
    from cruxible_core.indexes.projection import AcceptedProjectionCoordinate
    from cruxible_core.runtime.instance import PlaybillInstance

_TRIGGER_PRIORITY: dict[BlastRadiusTrigger, int] = {
    "retired": 0,
    "revised": 1,
    "contended": 2,
    "inspected": 3,
}

#: Raw index-row cap for the O(1) Claim-card ``has_live_dependents`` hint.
_HAS_DEPENDENTS_SCAN_LIMIT = 64
HAS_DEPENDENTS_SCAN_LIMIT = _HAS_DEPENDENTS_SCAN_LIMIT

#: Cap on historical revision digests probed per Claim for legacy digest-only inputs.
_MAX_PRIOR_DIGESTS = 32

#: Single-claim metadata lookup by primary key.
_CLAIM_META_SQL = (
    "SELECT identity, artifact_digest, predecessor_digest, revision, lifecycle, subject_path, "
    "predicate, qualifier, role FROM claims WHERE identity = ?"
)

#: Claims owned by one Subject in exact ``claims_by_subject_predicate`` index order.
_SUBJECT_CLAIMS_INDEXED_SQL = (
    "SELECT identity, artifact_digest, predecessor_digest, revision, lifecycle, subject_path, "
    "predicate, qualifier, role "
    "FROM claims INDEXED BY claims_by_subject_predicate "
    "WHERE subject_path = ? "
    "ORDER BY predicate, subject_selector_scheme, subject_selector_value, identity "
    "LIMIT ?"
)

#: Claims on one Subject/predicate slot in exact ``claims_by_subject_predicate`` index order.
_SUBJECT_FIELD_CLAIMS_INDEXED_SQL = (
    "SELECT identity, artifact_digest, predecessor_digest, revision, lifecycle, subject_path, "
    "predicate, qualifier, role "
    "FROM claims INDEXED BY claims_by_subject_predicate "
    "WHERE subject_path = ? AND predicate = ? "
    "ORDER BY subject_selector_scheme, subject_selector_value, identity "
    "LIMIT ?"
)

#: Claims on one Subject/predicate slot in exact ``claims_by_subject_predicate`` order (bounded).
_SLOT_LIVE_CLAIMS_SQL = (
    "SELECT identity, lifecycle, qualifier FROM claims INDEXED BY claims_by_subject_predicate "
    "WHERE subject_path = ? AND predicate = ? "
    "ORDER BY subject_selector_scheme, subject_selector_value, identity "
    "LIMIT ?"
)

#: Index-order stream of Claim ``required_pin`` rows for ``target_identity`` (no temp B-tree).
_DIRECT_REQUIRED_BY_TARGET_SQL = (
    "SELECT p.source_identity, p.pin_role, p.target_digest, "
    "c.artifact_digest, c.predecessor_digest, c.revision, c.lifecycle, "
    "c.subject_path, c.predicate, c.qualifier, c.role "
    "FROM pins AS p INDEXED BY pins_by_target "
    "LEFT JOIN claims AS c ON c.identity = p.source_identity "
    "WHERE p.target_identity = ? AND p.edge_kind = 'required_pin' "
    "AND p.source_identity >= 'Claim:' AND p.source_identity < 'Claim;' "
    "ORDER BY p.source_identity, p.ordinal"
)

#: Index-order stream of resolved Claim ``consumed_claim_input`` rows for ``target_identity``.
_DIRECT_CONSUMED_BY_TARGET_SQL = (
    "SELECT p.source_identity, p.target_digest, "
    "c.artifact_digest, c.predecessor_digest, c.revision, c.lifecycle, "
    "c.subject_path, c.predicate, c.qualifier, c.role "
    "FROM pins AS p INDEXED BY pins_by_target "
    "LEFT JOIN claims AS c ON c.identity = p.source_identity "
    "WHERE p.target_identity = ? AND p.edge_kind = 'consumed_claim_input' "
    "AND p.source_identity >= 'Claim:' AND p.source_identity < 'Claim;' "
    "ORDER BY p.source_identity, p.ordinal"
)

#: Index-order stream of Claim ``consumed_claim_input`` rows matching a ``target_digest``.
_DIRECT_UNRESOLVED_BY_DIGEST_SQL = (
    "SELECT p.source_identity, p.target_identity, p.target_digest, "
    "c.artifact_digest, c.predecessor_digest, c.revision, c.lifecycle, "
    "c.subject_path, c.predicate, c.qualifier, c.role "
    "FROM pins AS p INDEXED BY pins_by_target_digest "
    "LEFT JOIN claims AS c ON c.identity = p.source_identity "
    "WHERE p.target_digest = ? AND p.edge_kind = 'consumed_claim_input' "
    "AND p.source_identity >= 'Claim:' AND p.source_identity < 'Claim;' "
    "ORDER BY p.source_identity, p.ordinal"
)

#: Bounded O(1) index-order probes for Claim-card ``has_live_dependents``.
_HAS_REQUIRED_CANDIDATES_SQL = (
    "SELECT p.pin_role, c.lifecycle "
    "FROM pins AS p INDEXED BY pins_by_target "
    "LEFT JOIN claims AS c ON c.identity = p.source_identity "
    "WHERE p.target_identity = ? AND p.edge_kind = 'required_pin' "
    "AND p.source_identity >= 'Claim:' AND p.source_identity < 'Claim;' "
    "ORDER BY p.source_identity, p.ordinal "
    "LIMIT ?"
)

_HAS_CONSUMED_CANDIDATES_SQL = (
    "SELECT c.lifecycle "
    "FROM pins AS p INDEXED BY pins_by_target "
    "LEFT JOIN claims AS c ON c.identity = p.source_identity "
    "WHERE p.target_identity = ? AND p.edge_kind = 'consumed_claim_input' "
    "AND p.source_identity >= 'Claim:' AND p.source_identity < 'Claim;' "
    "ORDER BY p.source_identity, p.ordinal "
    "LIMIT ?"
)

_HAS_UNRESOLVED_DIGEST_CANDIDATES_SQL = (
    "SELECT p.target_identity, c.lifecycle "
    "FROM pins AS p INDEXED BY pins_by_target_digest "
    "LEFT JOIN claims AS c ON c.identity = p.source_identity "
    "WHERE p.target_digest = ? AND p.edge_kind = 'consumed_claim_input' "
    "AND p.source_identity >= 'Claim:' AND p.source_identity < 'Claim;' "
    "ORDER BY p.source_identity, p.ordinal "
    "LIMIT ?"
)


@dataclass(frozen=True)
class BlastRadiusSeed:
    """One root Claim ID and the trigger that puts its dependents in scope."""

    claim_id: str
    trigger: BlastRadiusTrigger = "inspected"


@dataclass(frozen=True)
class _ClaimRow:
    identity: str
    claim_id: str
    artifact_digest: str
    predecessor_digest: str | None
    revision: int
    lifecycle: str
    subject_path: str
    predicate: str
    qualifier: str | None
    role: str


@dataclass(frozen=True)
class _NeighborRow:
    source_identity: str
    edge_kind: BlastRadiusEdgeKind
    pinned_digest: str | None
    artifact_digest: str
    predecessor_digest: str | None
    revision: int
    subject_path: str
    predicate: str
    qualifier: str | None
    role: str


@dataclass
class _ScanBudget:
    max_inspected: int
    inspected: int = 0
    exhausted: bool = False

    def consume(self) -> bool:
        if self.inspected >= self.max_inspected:
            self.exhausted = True
            return False
        self.inspected += 1
        return True


def _claim_identity(claim_id: str) -> str:
    return claim_id if claim_id.startswith("Claim:") else f"Claim:{claim_id}"


def _short_claim_id(identity: str) -> str:
    return identity.removeprefix("Claim:")


def _subject_ref(path: str) -> tuple[str, str]:
    if path.startswith("subjects/"):
        kind, subject_id = subject_kind_of(path)
        return kind, f"{kind}/{subject_id}"
    if path.startswith("claim-types/"):
        return "semantic.claim_type", path.removesuffix(".json")
    return path.split("/", 1)[0], path.removesuffix(".json")


def _field_name(predicate: str, kind: str) -> str:
    short = predicate.removeprefix(f"{kind}.")
    if short != predicate and "." not in short and not is_reserved_field_name(short):
        return short
    return predicate


def _row_to_claim(row: tuple[Any, ...]) -> _ClaimRow:
    ident = str(row[0])
    return _ClaimRow(
        identity=ident,
        claim_id=_short_claim_id(ident),
        artifact_digest=str(row[1]),
        predecessor_digest=None if row[2] is None else str(row[2]),
        revision=int(row[3]),
        lifecycle=str(row[4]),
        subject_path=str(row[5]),
        predicate=str(row[6]),
        qualifier=None if row[7] is None else str(row[7]),
        role=str(row[8]),
    )


def _load_claim(connection: sqlite3.Connection, identity: str) -> _ClaimRow | None:
    row = connection.execute(_CLAIM_META_SQL, (identity,)).fetchone()
    return None if row is None else _row_to_claim(row)


@dataclass(frozen=True)
class PriorDigestsResult:
    """Bounded historical digests returned for a Claim, with truncation flag."""

    digests: tuple[str, ...]
    truncated: bool = False


PriorDigestsLookup = Callable[[str], PriorDigestsResult | Iterable[str]]


def prior_digests_from_history(
    history: Any,
    identity: str,
    *,
    limit: int | None = None,
) -> PriorDigestsResult:
    """Bounded per-identity lookup of prior Claim digests via an open history reader."""

    cap = max(1, _MAX_PRIOR_DIGESTS if limit is None else limit)
    path = claim_path(_short_claim_id(identity))
    digests, truncated = history.recent_digests_by_path(path, identity=identity, limit=cap)
    return PriorDigestsResult(digests=digests, truncated=truncated)


def claim_candidate_digests(
    identity: str,
    *,
    artifact_digest: str | None,
    predecessor_digest: str | None,
    revision: int,
    prior_digests: PriorDigestsLookup | None = None,
) -> PriorDigestsResult:
    """Bounded candidate digests for ``identity`` (current + predecessor + capped history).

    Shared across MVCC ``has_live_dependents`` / ``compute_blast_radius`` and direct-ledger
    scoped reads so prior-revision ``claim_input_digest`` discovery and truncation semantics
    never drift.
    """

    digests: list[str] = []
    seen: set[str] = set()
    for d in (artifact_digest, predecessor_digest):
        if d is not None and d not in seen:
            seen.add(d)
            digests.append(d)
    truncated = False
    if prior_digests is not None and (
        revision > 2 or (revision > 1 and predecessor_digest is None)
    ):
        raw = prior_digests(identity)
        if isinstance(raw, PriorDigestsResult):
            extra: Iterable[str] = raw.digests
            truncated = raw.truncated
        else:
            extra = raw
        for d in extra:
            if d and d not in seen:
                seen.add(d)
                digests.append(d)
    return PriorDigestsResult(digests=tuple(digests), truncated=truncated)


def _candidate_digests(
    identity: str,
    artifact_digest: str | None,
    predecessor_digest: str | None,
    revision: int,
    prior_digests: PriorDigestsLookup | None,
) -> tuple[tuple[str, ...], bool]:
    result = claim_candidate_digests(
        identity,
        artifact_digest=artifact_digest,
        predecessor_digest=predecessor_digest,
        revision=revision,
        prior_digests=prior_digests,
    )
    return result.digests, result.truncated


def history_prior_digests_lookup(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    *,
    limit: int | None = None,
) -> Callable[[str], PriorDigestsResult]:
    """Lazy, bounded per-identity lookup of prior Claim digests via ``versions_by_path``."""

    from cruxible_core.indexes.projection import AcceptedCoordinate

    cache: dict[str, PriorDigestsResult] = {}
    served = AcceptedCoordinate.from_internal(coordinate)
    cap = max(1, _MAX_PRIOR_DIGESTS if limit is None else limit)

    def lookup(identity: str) -> PriorDigestsResult:
        cached = cache.get(identity)
        if cached is not None:
            return cached
        with instance.accepted_history_reader(at=served) as history:
            result = prior_digests_from_history(history, identity, limit=cap)
        cache[identity] = result
        return result

    return lookup


def _iter_direct_neighbors(
    connection: sqlite3.Connection,
    identity: str,
    digests: tuple[str, ...],
    budget: _ScanBudget,
) -> Generator[_NeighborRow, None, None]:
    """Stream live direct dependents in deterministic index order within ``budget``."""

    seen_sources: set[str] = set()

    def _next_required(cursor: sqlite3.Cursor) -> _NeighborRow | None:
        while True:
            row = cursor.fetchone()
            if row is None:
                return None
            if not budget.consume():
                return None
            (
                source_identity,
                pin_role,
                target_digest,
                dep_digest,
                dep_pred,
                dep_rev,
                lifecycle,
                subject_path,
                predicate,
                qualifier,
                role,
            ) = row
            if (
                pin_role != BASED_ON_CLAIM_PIN_ROLE
                or lifecycle != "live"
                or dep_digest is None
                or dep_rev is None
            ):
                continue
            return _NeighborRow(
                source_identity=str(source_identity),
                edge_kind="based_on",
                pinned_digest=None if target_digest is None else str(target_digest),
                artifact_digest=str(dep_digest),
                predecessor_digest=None if dep_pred is None else str(dep_pred),
                revision=int(dep_rev),
                subject_path=str(subject_path),
                predicate=str(predicate),
                qualifier=None if qualifier is None else str(qualifier),
                role=str(role),
            )

    def _next_consumed(cursor: sqlite3.Cursor) -> _NeighborRow | None:
        while True:
            row = cursor.fetchone()
            if row is None:
                return None
            if not budget.consume():
                return None
            (
                source_identity,
                target_digest,
                dep_digest,
                dep_pred,
                dep_rev,
                lifecycle,
                subject_path,
                predicate,
                qualifier,
                role,
            ) = row
            if lifecycle != "live" or dep_digest is None or dep_rev is None:
                continue
            return _NeighborRow(
                source_identity=str(source_identity),
                edge_kind="backing_input",
                pinned_digest=None if target_digest is None else str(target_digest),
                artifact_digest=str(dep_digest),
                predecessor_digest=None if dep_pred is None else str(dep_pred),
                revision=int(dep_rev),
                subject_path=str(subject_path),
                predicate=str(predicate),
                qualifier=None if qualifier is None else str(qualifier),
                role=str(role),
            )

    with (
        contextlib.closing(
            connection.execute(_DIRECT_REQUIRED_BY_TARGET_SQL, (identity,))
        ) as req_cur,
        contextlib.closing(
            connection.execute(_DIRECT_CONSUMED_BY_TARGET_SQL, (identity,))
        ) as con_cur,
    ):
        req_head = _next_required(req_cur)
        con_head = _next_consumed(con_cur)
        while req_head is not None or con_head is not None:
            if con_head is None or (
                req_head is not None and req_head.source_identity <= con_head.source_identity
            ):
                chosen = req_head
                assert chosen is not None
                req_head = _next_required(req_cur)
            else:
                chosen = con_head
                con_head = _next_consumed(con_cur)
            if chosen.source_identity in seen_sources:
                continue
            seen_sources.add(chosen.source_identity)
            yield chosen
            if budget.exhausted:
                return

    if budget.exhausted:
        return

    for digest in digests:
        with contextlib.closing(
            connection.execute(_DIRECT_UNRESOLVED_BY_DIGEST_SQL, (digest,))
        ) as dig_cur:
            while True:
                row = dig_cur.fetchone()
                if row is None:
                    break
                if not budget.consume():
                    return
                (
                    source_identity,
                    target_identity,
                    target_digest,
                    dep_digest,
                    dep_pred,
                    dep_rev,
                    lifecycle,
                    subject_path,
                    predicate,
                    qualifier,
                    role,
                ) = row
                if (
                    target_identity is not None
                    or lifecycle != "live"
                    or dep_digest is None
                    or dep_rev is None
                ):
                    continue
                source = str(source_identity)
                if source in seen_sources:
                    continue
                seen_sources.add(source)
                yield _NeighborRow(
                    source_identity=source,
                    edge_kind="backing_input",
                    pinned_digest=None if target_digest is None else str(target_digest),
                    artifact_digest=str(dep_digest),
                    predecessor_digest=None if dep_pred is None else str(dep_pred),
                    revision=int(dep_rev),
                    subject_path=str(subject_path),
                    predicate=str(predicate),
                    qualifier=None if qualifier is None else str(qualifier),
                    role=str(role),
                )


def claim_has_live_dependency_on(
    candidate: Any,
    *,
    target_identity: str,
    candidate_digests: Iterable[str],
) -> bool:
    """Whether ``candidate`` (a parsed ``ClaimArtifact``) is a live direct dependent of target.

    Matches the exact edge predicates checked by SQL ``has_live_dependents``
    (``BASED_ON_CLAIM_PIN_ROLE`` pin targeting ``target_identity`` or a
    ``backing.input_claim_digests`` digest matching ``candidate_digests``).
    """
    if candidate.lifecycle.state != "live":
        return False
    for pin in candidate.pins:
        if pin.role == BASED_ON_CLAIM_PIN_ROLE and pin.target.qualified == target_identity:
            return True
    digest_set = (
        candidate_digests
        if isinstance(candidate_digests, (set, frozenset))
        else set(candidate_digests)
    )
    if digest_set and any(d in digest_set for d in candidate.backing.input_claim_digests):
        return True
    return False


@dataclass(frozen=True)
class BoundedDependentCandidates:
    """Shared bounded reverse-link candidate set from ``history.sqlite3``."""

    target_identity: str
    candidate_digests: frozenset[str]
    candidate_paths: tuple[str, ...]
    truncated: bool


def collect_bounded_dependent_candidates(
    history: Any,
    *,
    target_identity: str,
    target_path: str,
    artifact_digest: str | None,
    predecessor_digest: str | None = None,
    revision: int = 1,
    prior_digests: PriorDigestsLookup | None = None,
    scan_limit: int = _HAS_DEPENDENTS_SCAN_LIMIT,
) -> BoundedDependentCandidates:
    """Shared O(1) bounded reverse-link probe over ``history.sqlite3``.

    Used identically by BOTH retained MVCC (``has_live_dependents`` with ``history``)
    and evicted direct-ledger (``_probe_direct_ledger_live_dependents``) so both
    paths evaluate the exact same distinct-path cap, raw-row cap, and conservative
    truncation policy.
    """
    limit = max(1, int(scan_limit))
    lookup = prior_digests or (lambda ident: prior_digests_from_history(history, ident))
    candidates = claim_candidate_digests(
        target_identity,
        artifact_digest=artifact_digest,
        predecessor_digest=predecessor_digest,
        revision=revision,
        prior_digests=lookup,
    )
    digest_set = frozenset(candidates.digests)
    if candidates.truncated:
        return BoundedDependentCandidates(
            target_identity=target_identity,
            candidate_digests=digest_set,
            candidate_paths=(),
            truncated=True,
        )
    pin_paths, pin_truncated = history.linked_paths_bounded(
        target_keys=(target_identity,),
        link_kinds=("claim_pin",),
        limit=limit,
    )
    if pin_truncated:
        return BoundedDependentCandidates(
            target_identity=target_identity,
            candidate_digests=digest_set,
            candidate_paths=(),
            truncated=True,
        )
    dig_paths, dig_truncated = history.linked_paths_bounded(
        target_keys=candidates.digests,
        link_kinds=("claim_input_digest",),
        limit=limit,
    )
    if dig_truncated:
        return BoundedDependentCandidates(
            target_identity=target_identity,
            candidate_digests=digest_set,
            candidate_paths=(),
            truncated=True,
        )
    merged = tuple(p for p in dict.fromkeys((*pin_paths, *dig_paths)) if p and p != target_path)
    if len(merged) > limit:
        return BoundedDependentCandidates(
            target_identity=target_identity,
            candidate_digests=digest_set,
            candidate_paths=(),
            truncated=True,
        )
    return BoundedDependentCandidates(
        target_identity=target_identity,
        candidate_digests=digest_set,
        candidate_paths=merged,
        truncated=False,
    )


def has_live_dependents(
    connection: sqlite3.Connection,
    claim_id: str,
    *,
    claim_digest: str | None = None,
    predecessor_digest: str | None = None,
    revision: int = 1,
    prior_digests: PriorDigestsLookup | None = None,
    history: Any = None,
    scan_limit: int = _HAS_DEPENDENTS_SCAN_LIMIT,
) -> bool:
    """Bounded O(1) check whether a live Claim directly depends on ``claim_id``.

    Returns ``True`` when a live dependent is found OR when the bounded probe hits its
    scan cap / prior-digest cap before exhausting all candidates (conservative: never
    suppresses the discovery hint on an incomplete scan).

    When ``history`` (a coordinate-bound ``HistoryReader``) is provided, drives
    candidate discovery through ``collect_bounded_dependent_candidates`` — the exact
    same bounded policy used by direct-ledger reads — then verifies only the bounded
    candidates against ``claims`` and ``pins`` via indexed PK seeks.
    """

    identity = _claim_identity(claim_id)
    limit = max(1, scan_limit)
    digest = claim_digest
    pred = predecessor_digest
    rev = revision
    if digest is None:
        loaded = _load_claim(connection, identity)
        if loaded is not None:
            digest = loaded.artifact_digest
            pred = loaded.predecessor_digest
            rev = loaded.revision

    if history is not None:
        from cruxible_core.indexes.sql_batch import select_in

        probe = collect_bounded_dependent_candidates(
            history,
            target_identity=identity,
            target_path=claim_path(_short_claim_id(identity)),
            artifact_digest=digest,
            predecessor_digest=pred,
            revision=rev,
            prior_digests=prior_digests,
            scan_limit=limit,
        )
        if probe.truncated:
            return True
        if not probe.candidate_paths:
            return False
        cand_ids = tuple(
            "Claim:" + p.rsplit("/", 1)[-1].removesuffix(".json")
            for p in probe.candidate_paths
            if p.startswith("claims/") and p.endswith(".json")
        )
        if not cand_ids:
            return False
        live_ids = tuple(
            str(row[0])
            for row in select_in(
                connection,
                "SELECT identity FROM claims WHERE identity IN ({}) AND lifecycle = 'live'",
                cand_ids,
            )
        )
        if not live_ids:
            return False
        placeholders = ",".join("?" for _ in live_ids)
        if (
            connection.execute(
                f"SELECT 1 FROM pins WHERE source_identity IN ({placeholders}) "
                "AND edge_kind = 'required_pin' AND target_identity = ? AND pin_role = ? LIMIT 1",
                (*live_ids, identity, BASED_ON_CLAIM_PIN_ROLE),
            ).fetchone()
            is not None
        ):
            return True
        if (
            connection.execute(
                f"SELECT 1 FROM pins WHERE source_identity IN ({placeholders}) "
                "AND edge_kind = 'consumed_claim_input' AND target_identity = ? LIMIT 1",
                (*live_ids, identity),
            ).fetchone()
            is not None
        ):
            return True
        if probe.candidate_digests:
            for candidate_digest in sorted(probe.candidate_digests):
                if (
                    connection.execute(
                        "SELECT 1 FROM pins INDEXED BY pins_by_target_digest "
                        "WHERE target_digest = ? AND edge_kind = 'consumed_claim_input' "
                        f"AND source_identity IN ({placeholders}) LIMIT 1",
                        (candidate_digest, *live_ids),
                    ).fetchone()
                    is not None
                ):
                    return True
        return False

    inconclusive = False

    req_rows = connection.execute(_HAS_REQUIRED_CANDIDATES_SQL, (identity, limit + 1)).fetchall()
    for pin_role, lifecycle in req_rows[:limit]:
        if pin_role == BASED_ON_CLAIM_PIN_ROLE and lifecycle == "live":
            return True
    if len(req_rows) > limit:
        inconclusive = True

    con_rows = connection.execute(_HAS_CONSUMED_CANDIDATES_SQL, (identity, limit + 1)).fetchall()
    for (lifecycle,) in con_rows[:limit]:
        if lifecycle == "live":
            return True
    if len(con_rows) > limit:
        inconclusive = True

    candidate_digests, prior_truncated = _candidate_digests(
        identity, digest, pred, rev, prior_digests
    )
    if prior_truncated:
        inconclusive = True
    for candidate_digest in candidate_digests:
        dig_rows = connection.execute(
            _HAS_UNRESOLVED_DIGEST_CANDIDATES_SQL, (candidate_digest, limit + 1)
        ).fetchall()
        for target_identity, lifecycle in dig_rows[:limit]:
            if target_identity is None and lifecycle == "live":
                return True
        if len(dig_rows) > limit:
            inconclusive = True
    return inconclusive


def live_slot_incumbents_bounded(
    connection: sqlite3.Connection,
    *,
    subject_path: str,
    predicate: str,
    qualifier: str | None = None,
    exclude_claim_ids: Iterable[str] = (),
    scan_limit: int = BLAST_RADIUS_DEFAULT_MAX_INSPECTED,
) -> tuple[tuple[str, ...], bool]:
    """Bounded lookup of live Claim IDs occupying ``(subject_path, predicate, qualifier)``.

    Returns ``(incumbent_ids, truncated)`` where ``truncated`` is True if more than
    ``scan_limit`` rows exist on ``(subject_path, predicate)`` in index order.
    """

    cap = max(1, scan_limit)
    excluded = {_claim_identity(cid) for cid in exclude_claim_ids}
    rows = connection.execute(_SLOT_LIVE_CLAIMS_SQL, (subject_path, predicate, cap + 1)).fetchall()
    truncated = len(rows) > cap
    found: list[str] = []
    for identity, lifecycle, row_qualifier in rows[:cap]:
        if str(lifecycle) != "live":
            continue
        ident = str(identity)
        if ident in excluded:
            continue
        norm_qual = None if row_qualifier is None else str(row_qualifier)
        if norm_qual == qualifier:
            found.append(_short_claim_id(ident))
    return tuple(found), truncated


def live_slot_incumbents(
    connection: sqlite3.Connection,
    *,
    subject_path: str,
    predicate: str,
    qualifier: str | None = None,
    exclude_claim_ids: Iterable[str] = (),
    scan_limit: int = BLAST_RADIUS_DEFAULT_MAX_INSPECTED,
) -> tuple[str, ...]:
    """Live Claim IDs currently occupying ``(subject_path, predicate, qualifier)``."""

    incumbents, _truncated = live_slot_incumbents_bounded(
        connection,
        subject_path=subject_path,
        predicate=predicate,
        qualifier=qualifier,
        exclude_claim_ids=exclude_claim_ids,
        scan_limit=scan_limit,
    )
    return incumbents


def _walk_blast_radius(
    connection: sqlite3.Connection,
    loaded_roots: list[tuple[_ClaimRow, BlastRadiusTrigger]],
    *,
    max_nodes: int,
    max_depth: int,
    max_inspected: int,
    include_empty: bool,
    excluded_identities: frozenset[str],
    pre_truncated_reason: Literal["root_limit", "scan_limit"] | None,
    prior_digests: PriorDigestsLookup | None,
) -> BlastRadius | None:
    if not loaded_roots:
        return (
            BlastRadius(
                truncated=pre_truncated_reason is not None,
                truncated_reason=pre_truncated_reason,
            )
            if (include_empty or pre_truncated_reason is not None)
            else None
        )

    roots: list[BlastRadiusRoot] = []
    enqueued: set[str] = set()
    emitted: set[str] = set(excluded_identities)
    # Queue: (upstream_identity, upstream_digest, predecessor_digest, rev, root_id, depth)
    queue: deque[tuple[str, str, str | None, int, str, int]] = deque()
    for claim, trigger in loaded_roots:
        kind, subject = _subject_ref(claim.subject_path)
        roots.append(
            BlastRadiusRoot(
                claim=claim.claim_id,
                subject=subject,
                field=_field_name(claim.predicate, kind),
                predicate=claim.predicate,
                qualifier=claim.qualifier,
                trigger=trigger,
                revision=claim.revision,
            )
        )
        enqueued.add(claim.identity)
        queue.append(
            (
                claim.identity,
                claim.artifact_digest,
                claim.predecessor_digest,
                claim.revision,
                claim.claim_id,
                0,
            )
        )

    budget = _ScanBudget(max_inspected=max_inspected)
    dependents: list[BlastRadiusDependent] = []
    affected_subjects_set: set[str] = set()
    direct_count = 0
    transitive_count = 0
    max_depth_reached = 0
    truncated = pre_truncated_reason is not None
    truncated_reason: Literal["node_limit", "depth_limit", "root_limit", "scan_limit"] | None = (
        pre_truncated_reason
    )

    while queue:
        upstream_identity, upstream_digest, upstream_pred, upstream_rev, root_claim_id, depth = (
            queue.popleft()
        )
        next_depth = depth + 1
        digests, prior_truncated = _candidate_digests(
            upstream_identity, upstream_digest, upstream_pred, upstream_rev, prior_digests
        )
        if prior_truncated:
            truncated = True
            if truncated_reason in (None, "root_limit"):
                truncated_reason = "scan_limit"
        neighbors = _iter_direct_neighbors(connection, upstream_identity, digests, budget)
        with contextlib.closing(neighbors):
            for neighbor in neighbors:
                if neighbor.source_identity in emitted:
                    continue
                if next_depth > max_depth:
                    truncated = True
                    if truncated_reason in (None, "root_limit"):
                        truncated_reason = "depth_limit"
                    break
                if len(dependents) >= max_nodes:
                    truncated = True
                    truncated_reason = "node_limit"
                    break
                emitted.add(neighbor.source_identity)
                kind, subject = _subject_ref(neighbor.subject_path)
                already_stale = (
                    neighbor.pinned_digest is not None and neighbor.pinned_digest != upstream_digest
                )
                dependents.append(
                    BlastRadiusDependent(
                        claim=_short_claim_id(neighbor.source_identity),
                        subject=subject,
                        field=_field_name(neighbor.predicate, kind),
                        predicate=neighbor.predicate,
                        qualifier=neighbor.qualifier,
                        role=neighbor.role,
                        depth=next_depth,
                        via=_short_claim_id(upstream_identity),
                        root=root_claim_id,
                        edge_kind=neighbor.edge_kind,
                        pinned_digest=neighbor.pinned_digest,
                        already_stale=already_stale,
                    )
                )
                affected_subjects_set.add(subject)
                if next_depth == 1:
                    direct_count += 1
                else:
                    transitive_count += 1
                if next_depth > max_depth_reached:
                    max_depth_reached = next_depth
                if neighbor.source_identity not in enqueued:
                    enqueued.add(neighbor.source_identity)
                    queue.append(
                        (
                            neighbor.source_identity,
                            neighbor.artifact_digest,
                            neighbor.predecessor_digest,
                            neighbor.revision,
                            root_claim_id,
                            next_depth,
                        )
                    )
        if truncated_reason == "node_limit":
            break
        if budget.exhausted:
            truncated = True
            if truncated_reason in (None, "root_limit"):
                truncated_reason = "scan_limit"
            break

    if not dependents and not truncated and not include_empty:
        return None

    affected_subjects = tuple(sorted(affected_subjects_set))
    return BlastRadius(
        roots=tuple(roots),
        dependents=tuple(dependents),
        direct_count=direct_count,
        transitive_count=transitive_count,
        affected_subjects=affected_subjects,
        affected_subject_count=len(affected_subjects),
        max_depth_reached=max_depth_reached,
        truncated=truncated,
        truncated_reason=truncated_reason,
    )


def compute_blast_radius(
    connection: sqlite3.Connection,
    seeds: Iterable[BlastRadiusSeed],
    *,
    max_nodes: int = BLAST_RADIUS_DEFAULT_MAX_NODES,
    max_depth: int = BLAST_RADIUS_DEFAULT_MAX_DEPTH,
    max_roots: int = BLAST_RADIUS_DEFAULT_MAX_ROOTS,
    max_inspected: int | None = None,
    include_empty: bool = False,
    exclude_roots_from_dependents: bool = True,
    pre_truncated_reason: Literal["root_limit", "scan_limit"] | None = None,
    prior_digests: PriorDigestsLookup | None = None,
) -> BlastRadius | None:
    """Walk bounded transitive downstream dependents from ``seeds`` over typed SQLite state.

    Returns ``None`` when ``include_empty`` is False, no live downstream dependents exist,
    and the walk completed without truncation.
    """

    max_nodes = max(1, max_nodes)
    max_depth = max(1, max_depth)
    max_roots = max(1, max_roots)
    scan_budget = (
        max(1, max_inspected)
        if max_inspected is not None
        else min(BLAST_RADIUS_DEFAULT_MAX_INSPECTED, max(max_nodes * 16, 64))
    )

    deduped: dict[str, BlastRadiusTrigger] = {}
    for seed in seeds:
        identity = _claim_identity(seed.claim_id)
        existing = deduped.get(identity)
        if existing is None or _TRIGGER_PRIORITY[seed.trigger] < _TRIGGER_PRIORITY[existing]:
            deduped[identity] = seed.trigger
    if not deduped:
        if include_empty or pre_truncated_reason is not None:
            return BlastRadius(
                truncated=pre_truncated_reason is not None,
                truncated_reason=pre_truncated_reason,
            )
        return None

    sorted_ids = sorted(deduped)
    roots_truncated = len(sorted_ids) > max_roots
    excluded_identities = frozenset(deduped) if exclude_roots_from_dependents else frozenset()
    effective_pre_truncated: Literal["root_limit", "scan_limit"] | None = pre_truncated_reason
    if roots_truncated and effective_pre_truncated is None:
        effective_pre_truncated = "root_limit"
    loaded_roots: list[tuple[_ClaimRow, BlastRadiusTrigger]] = []
    for identity in sorted_ids[:max_roots]:
        claim = _load_claim(connection, identity)
        if claim is None:
            continue
        loaded_roots.append((claim, deduped[identity]))

    return _walk_blast_radius(
        connection,
        loaded_roots,
        max_nodes=max_nodes,
        max_depth=max_depth,
        max_inspected=scan_budget,
        include_empty=include_empty,
        excluded_identities=excluded_identities,
        pre_truncated_reason=effective_pre_truncated,
        prior_digests=prior_digests,
    )


def _walk_bounded_subject_query(
    connection: sqlite3.Connection,
    sql: str,
    params: tuple[Any, ...],
    *,
    max_nodes: int,
    max_depth: int,
    max_roots: int,
    max_inspected: int | None,
    prior_digests: PriorDigestsLookup | None,
) -> BlastRadius:
    max_nodes = max(1, max_nodes)
    max_depth = max(1, max_depth)
    max_roots = max(1, max_roots)
    scan_budget = (
        max(1, max_inspected)
        if max_inspected is not None
        else min(BLAST_RADIUS_DEFAULT_MAX_INSPECTED, max(max_nodes * 16, 64))
    )
    row_limit = max(max_roots + 1, scan_budget)

    loaded_roots: list[tuple[_ClaimRow, BlastRadiusTrigger]] = []
    roots_truncated = False
    scanned = 0
    with contextlib.closing(connection.execute(sql, (*params, row_limit))) as cursor:
        for row in cursor:
            scanned += 1
            if str(row[4]) != "live":
                continue
            if len(loaded_roots) >= max_roots:
                roots_truncated = True
                break
            loaded_roots.append((_row_to_claim(row), "inspected"))
    if not roots_truncated and scanned >= row_limit:
        roots_truncated = True

    result = _walk_blast_radius(
        connection,
        loaded_roots,
        max_nodes=max_nodes,
        max_depth=max_depth,
        max_inspected=scan_budget,
        include_empty=True,
        excluded_identities=frozenset(),
        pre_truncated_reason="root_limit" if roots_truncated else None,
        prior_digests=prior_digests,
    )
    assert result is not None
    return result


def compute_subject_blast_radius(
    connection: sqlite3.Connection,
    subject_path: str,
    *,
    max_nodes: int = BLAST_RADIUS_DEFAULT_MAX_NODES,
    max_depth: int = BLAST_RADIUS_DEFAULT_MAX_DEPTH,
    max_roots: int = BLAST_RADIUS_DEFAULT_MAX_ROOTS,
    max_inspected: int | None = None,
    prior_digests: PriorDigestsLookup | None = None,
) -> BlastRadius:
    """Aggregate bounded transitive dependents across live Claims on ``subject_path``."""

    return _walk_bounded_subject_query(
        connection,
        _SUBJECT_CLAIMS_INDEXED_SQL,
        (subject_path,),
        max_nodes=max_nodes,
        max_depth=max_depth,
        max_roots=max_roots,
        max_inspected=max_inspected,
        prior_digests=prior_digests,
    )


def compute_subject_field_blast_radius(
    connection: sqlite3.Connection,
    subject_path: str,
    predicate: str,
    *,
    max_nodes: int = BLAST_RADIUS_DEFAULT_MAX_NODES,
    max_depth: int = BLAST_RADIUS_DEFAULT_MAX_DEPTH,
    max_roots: int = BLAST_RADIUS_DEFAULT_MAX_ROOTS,
    max_inspected: int | None = None,
    prior_digests: PriorDigestsLookup | None = None,
) -> BlastRadius:
    """Aggregate bounded transitive dependents across live Claims on one Subject/field slot."""

    return _walk_bounded_subject_query(
        connection,
        _SUBJECT_FIELD_CLAIMS_INDEXED_SQL,
        (subject_path, predicate),
        max_nodes=max_nodes,
        max_depth=max_depth,
        max_roots=max_roots,
        max_inspected=max_inspected,
        prior_digests=prior_digests,
    )


def _based_on_pins_signature(artifact: Mapping[str, Any] | None) -> tuple[tuple[str, str], ...]:
    if artifact is None:
        return ()
    pins = artifact.get("pins")
    if not isinstance(pins, (list, tuple)):
        return ()
    found: list[tuple[str, str]] = []
    for pin in pins:
        if not isinstance(pin, Mapping) or pin.get("role") != BASED_ON_CLAIM_PIN_ROLE:
            continue
        target = pin.get("target")
        name = target.get("name") if isinstance(target, Mapping) else None
        digest = pin.get("artifact_digest")
        if isinstance(name, str):
            found.append((name, str(digest or "")))
    return tuple(sorted(set(found)))


def claim_statement_and_pins_unchanged(
    old: Mapping[str, Any] | None,
    new: Mapping[str, Any] | None,
) -> bool:
    """Match lowering's re-observation check: identical statement AND ``based-on`` pins."""

    if old is None or new is None:
        return False
    old_stmt = old.get("statement")
    new_stmt = new.get("statement")
    if not isinstance(old_stmt, Mapping) or not isinstance(new_stmt, Mapping):
        return False
    return canonical_json(old_stmt) == canonical_json(new_stmt) and (
        _based_on_pins_signature(old) == _based_on_pins_signature(new)
    )


def write_outcome_seeds(
    changes: Iterable[ChangeOutcome],
    *,
    skip_reobserve_claims: frozenset[str] = frozenset(),
) -> list[BlastRadiusSeed]:
    """Extract blast-radius seeds for revised, retired, or contended Claims in a write."""

    seeds: list[BlastRadiusSeed] = []
    for change in changes:
        if change.already_live:
            continue
        if change.op in ("set", "add"):
            if change.revises is not None and change.revises not in skip_reobserve_claims:
                seeds.append(BlastRadiusSeed(change.revises, "revised"))
            for incumbent in change.contenders_created:
                seeds.append(BlastRadiusSeed(incumbent, "contended"))
        elif change.op == "retire":
            if change.claim is not None:
                seeds.append(BlastRadiusSeed(change.claim, "retired"))
            for retired_dep in change.retired:
                seeds.append(BlastRadiusSeed(retired_dep, "retired"))
    return seeds


def _resolve_slots_bounded(
    connection: sqlite3.Connection,
    slot_specs: Iterable[tuple[str, str, str | None, str | None]],
    *,
    scan_limit: int = BLAST_RADIUS_DEFAULT_MAX_INSPECTED,
) -> tuple[list[str], bool]:
    """Resolve multiple slot specs within one shared bounded scan budget."""

    remaining = max(1, scan_limit)
    found: list[str] = []
    truncated = False
    for subject_path, predicate, qualifier, exclude in slot_specs:
        if remaining <= 0:
            truncated = True
            break
        cap = remaining
        rows = connection.execute(
            _SLOT_LIVE_CLAIMS_SQL, (subject_path, predicate, cap + 1)
        ).fetchall()
        if len(rows) > cap:
            truncated = True
            remaining = 0
        else:
            remaining -= len(rows)
        excluded = {_claim_identity(exclude)} if exclude is not None else set()
        for identity, lifecycle, row_qualifier in rows[:cap]:
            if str(lifecycle) != "live":
                continue
            ident = str(identity)
            if ident in excluded:
                continue
            norm_qual = None if row_qualifier is None else str(row_qualifier)
            if norm_qual == qualifier:
                found.append(_short_claim_id(ident))
    return found, truncated


def write_outcome_blast_radius(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    changes: Iterable[ChangeOutcome],
    *,
    skip_reobserve_claims: frozenset[str] = frozenset(),
    extra_slot_targets: Iterable[tuple[str, str, str | None, str | None]] = (),
) -> BlastRadius | None:
    """Compute bounded blast radius for revised, retired, or contended Claims in a write.

    Returns ``None`` immediately with zero projection binds when no change revises,
    retires, or contends with an existing live Claim.
    """

    seeds = write_outcome_seeds(changes, skip_reobserve_claims=skip_reobserve_claims)
    slot_list = list(extra_slot_targets)
    if not seeds and not slot_list:
        return None
    prior_digests = history_prior_digests_lookup(instance, coordinate)
    with instance.bind_accepted_projection(coordinate) as projection:
        connection = projection.typed.connection
        slots_truncated = False
        if slot_list:
            incumbents, slots_truncated = _resolve_slots_bounded(connection, slot_list)
            for incumbent in incumbents:
                seeds.append(BlastRadiusSeed(incumbent, "contended"))
        if not seeds:
            return (
                BlastRadius(truncated=True, truncated_reason="scan_limit")
                if slots_truncated
                else None
            )
        return compute_blast_radius(
            connection,
            seeds,
            prior_digests=prior_digests,
            pre_truncated_reason="scan_limit" if slots_truncated else None,
        )


def proposal_member_blast_radius_target(
    *,
    path: str,
    disposition: str,
    old: Mapping[str, Any] | None,
    new: Mapping[str, Any] | None,
    op: str | None,
    cardinality: Callable[[str], str | None],
) -> dict[str, Any] | None:
    """Extract one compact blast-radius target descriptor for a proposed Claim member."""

    claim_id = path.rsplit("/", 1)[-1].removesuffix(".json")
    live_new = (
        new is not None
        and isinstance(new.get("lifecycle"), Mapping)
        and new["lifecycle"].get("state", "live") == "live"
    )
    if disposition in {"retire", "delete"} or (disposition == "replace" and not live_new):
        return {"kind": "claim", "claim": claim_id, "trigger": "retired"}
    if disposition == "replace":
        if claim_statement_and_pins_unchanged(old, new):
            return None
        return {"kind": "claim", "claim": claim_id, "trigger": "revised"}
    if disposition == "create" and new is not None:
        stmt = new.get("statement")
        if not isinstance(stmt, Mapping):
            return None
        predicate = str(stmt.get("predicate", ""))
        if not predicate or cardinality(predicate) == "many":
            return None
        subject = stmt.get("subject")
        if not isinstance(subject, Mapping):
            return None
        subject_path = subject.get("artifact_path")
        if not isinstance(subject_path, str) or not subject_path:
            return None
        qualifier = stmt.get("qualifier")
        return {
            "kind": "slot",
            "subject_path": subject_path,
            "predicate": predicate,
            "qualifier": None if qualifier is None else str(qualifier),
            "exclude": claim_id,
        }
    return None


def resolve_proposal_slot_targets_at_head(
    instance: PlaybillInstance,
    targets: Iterable[Mapping[str, Any]],
    *,
    head: AcceptedProjectionCoordinate | None = None,
    scan_limit: int = BLAST_RADIUS_DEFAULT_MAX_INSPECTED,
) -> tuple[str | None, list[dict[str, Any]], bool]:
    """Resolve candidate ``slot`` targets at ``head`` into ``(head_oid, resolved, truncated)``.

    Callers persist the raw ``targets`` alongside ``(head_oid, resolved, truncated)`` so warm
    summary pages at the same ``head_oid`` skip projection binds when empty while automatically
    invalidating and re-resolving whenever accepted state advances.
    """

    target_list = [dict(item) for item in targets]
    slot_specs: list[tuple[str, str, str | None, str | None]] = []
    resolved: list[dict[str, Any]] = []
    for item in target_list:
        if item.get("kind") == "slot":
            subject_path = item.get("subject_path")
            predicate = item.get("predicate")
            qualifier = item.get("qualifier")
            exclude = item.get("exclude")
            if isinstance(subject_path, str) and isinstance(predicate, str):
                slot_specs.append(
                    (
                        subject_path,
                        predicate,
                        None if qualifier is None else str(qualifier),
                        str(exclude) if isinstance(exclude, str) else None,
                    )
                )
        else:
            resolved.append(item)
    if not slot_specs:
        return (None if head is None else head.git_oid), resolved, False
    resolved_head = instance.accepted_coordinate() if head is None else head
    seen_claims: set[tuple[str, str]] = {
        (str(item["claim"]), str(item["trigger"]))
        for item in resolved
        if item.get("kind") == "claim"
    }
    with instance.bind_accepted_projection(resolved_head) as projection:
        incumbents, truncated = _resolve_slots_bounded(
            projection.typed.connection, slot_specs, scan_limit=scan_limit
        )
    for incumbent in incumbents:
        key = (incumbent, "contended")
        if key not in seen_claims:
            seen_claims.add(key)
            resolved.append({"kind": "claim", "claim": incumbent, "trigger": "contended"})
    return resolved_head.git_oid, resolved, truncated


def resolve_proposal_slot_targets(
    instance: PlaybillInstance,
    targets: Iterable[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Resolve candidate ``slot`` targets once into concrete contended ``claim`` targets."""

    _head_oid, resolved, _truncated = resolve_proposal_slot_targets_at_head(instance, targets)
    return resolved


def proposal_blast_radius(
    instance: PlaybillInstance,
    targets: Iterable[Mapping[str, Any]],
    *,
    head: AcceptedProjectionCoordinate | None = None,
    pre_truncated: bool = False,
) -> BlastRadius | None:
    """Resolve proposal blast-radius targets live against current accepted head."""

    target_list = list(targets)
    if not target_list:
        return BlastRadius(truncated=True, truncated_reason="scan_limit") if pre_truncated else None
    resolved_head = instance.accepted_coordinate() if head is None else head
    prior_digests = history_prior_digests_lookup(instance, resolved_head)
    with instance.bind_accepted_projection(resolved_head) as projection:
        connection = projection.typed.connection
        seeds: list[BlastRadiusSeed] = []
        slot_specs: list[tuple[str, str, str | None, str | None]] = []
        for target in target_list:
            kind = target.get("kind")
            if kind == "claim":
                claim_id = target.get("claim")
                trigger = target.get("trigger")
                if isinstance(claim_id, str) and trigger in ("revised", "retired", "contended"):
                    seeds.append(BlastRadiusSeed(claim_id, trigger))
            elif kind == "slot":
                subject_path = target.get("subject_path")
                predicate = target.get("predicate")
                qualifier = target.get("qualifier")
                exclude = target.get("exclude")
                if isinstance(subject_path, str) and isinstance(predicate, str):
                    slot_specs.append(
                        (
                            subject_path,
                            predicate,
                            None if qualifier is None else str(qualifier),
                            str(exclude) if isinstance(exclude, str) else None,
                        )
                    )
        slots_truncated = pre_truncated
        if slot_specs:
            incumbents, truncated = _resolve_slots_bounded(connection, slot_specs)
            slots_truncated = slots_truncated or truncated
            for incumbent in incumbents:
                seeds.append(BlastRadiusSeed(incumbent, "contended"))
        if not seeds:
            return (
                BlastRadius(truncated=True, truncated_reason="scan_limit")
                if slots_truncated
                else None
            )
        return compute_blast_radius(
            connection,
            seeds,
            prior_digests=prior_digests,
            pre_truncated_reason="scan_limit" if slots_truncated else None,
        )


def proposal_blast_radius_with_slot_snapshot(
    instance: PlaybillInstance,
    targets: Iterable[Mapping[str, Any]],
    *,
    head: AcceptedProjectionCoordinate | None = None,
    scan_limit: int = BLAST_RADIUS_DEFAULT_MAX_INSPECTED,
) -> tuple[BlastRadius | None, str, list[dict[str, Any]], bool]:
    """Resolve slot targets AND walk blast radius in one projection bind at ``head``.

    Returns ``(blast_radius, head_oid, resolved_claim_targets, slots_truncated)`` so
    callers can cache the head-pinned slot snapshot without binding the projection twice.
    """

    target_list = [dict(item) for item in targets]
    resolved_head = instance.accepted_coordinate() if head is None else head
    if not target_list:
        return None, resolved_head.git_oid, [], False
    claim_targets: list[dict[str, Any]] = []
    slot_specs: list[tuple[str, str, str | None, str | None]] = []
    seeds: list[BlastRadiusSeed] = []
    seen_claims: set[tuple[str, str]] = set()
    for target in target_list:
        kind = target.get("kind")
        if kind == "claim":
            claim_id = target.get("claim")
            trigger = target.get("trigger")
            if isinstance(claim_id, str) and trigger in ("revised", "retired", "contended"):
                key = (claim_id, trigger)
                if key not in seen_claims:
                    seen_claims.add(key)
                    claim_targets.append({"kind": "claim", "claim": claim_id, "trigger": trigger})
                seeds.append(BlastRadiusSeed(claim_id, trigger))
        elif kind == "slot":
            subject_path = target.get("subject_path")
            predicate = target.get("predicate")
            qualifier = target.get("qualifier")
            exclude = target.get("exclude")
            if isinstance(subject_path, str) and isinstance(predicate, str):
                slot_specs.append(
                    (
                        subject_path,
                        predicate,
                        None if qualifier is None else str(qualifier),
                        str(exclude) if isinstance(exclude, str) else None,
                    )
                )
    prior_digests = history_prior_digests_lookup(instance, resolved_head)
    with instance.bind_accepted_projection(resolved_head) as projection:
        connection = projection.typed.connection
        slots_truncated = False
        if slot_specs:
            incumbents, slots_truncated = _resolve_slots_bounded(
                connection, slot_specs, scan_limit=scan_limit
            )
            for incumbent in incumbents:
                key = (incumbent, "contended")
                if key not in seen_claims:
                    seen_claims.add(key)
                    claim_targets.append(
                        {"kind": "claim", "claim": incumbent, "trigger": "contended"}
                    )
                seeds.append(BlastRadiusSeed(incumbent, "contended"))
        if not seeds:
            br = (
                BlastRadius(truncated=True, truncated_reason="scan_limit")
                if slots_truncated
                else None
            )
            return br, resolved_head.git_oid, claim_targets, slots_truncated
        br = compute_blast_radius(
            connection,
            seeds,
            prior_digests=prior_digests,
            pre_truncated_reason="scan_limit" if slots_truncated else None,
        )
        return br, resolved_head.git_oid, claim_targets, slots_truncated


__all__ = [
    "BlastRadiusSeed",
    "BoundedDependentCandidates",
    "HAS_DEPENDENTS_SCAN_LIMIT",
    "PriorDigestsResult",
    "claim_candidate_digests",
    "claim_has_live_dependency_on",
    "claim_statement_and_pins_unchanged",
    "collect_bounded_dependent_candidates",
    "compute_blast_radius",
    "compute_subject_blast_radius",
    "compute_subject_field_blast_radius",
    "has_live_dependents",
    "history_prior_digests_lookup",
    "live_slot_incumbents",
    "live_slot_incumbents_bounded",
    "prior_digests_from_history",
    "proposal_blast_radius",
    "proposal_blast_radius_with_slot_snapshot",
    "proposal_member_blast_radius_target",
    "resolve_proposal_slot_targets",
    "resolve_proposal_slot_targets_at_head",
    "write_outcome_blast_radius",
    "write_outcome_seeds",
]
