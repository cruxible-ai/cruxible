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
from cruxible_client.contracts.claims import BASED_ON_CLAIM_PIN_ROLE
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

#: Live Claims on one Subject slot (for detecting contended incumbents).
_SLOT_LIVE_CLAIMS_SQL = (
    "SELECT identity, qualifier FROM claims INDEXED BY claims_by_subject_predicate "
    "WHERE subject_path = ? AND predicate = ? AND lifecycle = 'live' "
    "ORDER BY subject_selector_scheme, subject_selector_value, identity"
)

#: Index-order stream of ``required_pin`` rows pointing to ``target_identity`` (NO temp B-tree).
_DIRECT_REQUIRED_BY_TARGET_SQL = (
    "SELECT p.source_identity, p.pin_role, p.target_digest, "
    "c.artifact_digest, c.predecessor_digest, c.revision, c.lifecycle, "
    "c.subject_path, c.predicate, c.qualifier, c.role "
    "FROM pins AS p INDEXED BY pins_by_target "
    "JOIN claims AS c ON c.identity = p.source_identity "
    "WHERE p.target_identity = ? AND p.edge_kind = 'required_pin' "
    "ORDER BY p.source_identity, p.ordinal"
)

#: Index-order stream of resolved ``consumed_claim_input`` rows pointing to ``target_identity``.
_DIRECT_CONSUMED_BY_TARGET_SQL = (
    "SELECT p.source_identity, p.target_digest, "
    "c.artifact_digest, c.predecessor_digest, c.revision, c.lifecycle, "
    "c.subject_path, c.predicate, c.qualifier, c.role "
    "FROM pins AS p INDEXED BY pins_by_target "
    "JOIN claims AS c ON c.identity = p.source_identity "
    "WHERE p.target_identity = ? AND p.edge_kind = 'consumed_claim_input' "
    "ORDER BY p.source_identity, p.ordinal"
)

#: Index-order stream of ``consumed_claim_input`` rows matching a ``target_digest``.
_DIRECT_UNRESOLVED_BY_DIGEST_SQL = (
    "SELECT p.source_identity, p.target_identity, p.target_digest, "
    "c.artifact_digest, c.predecessor_digest, c.revision, c.lifecycle, "
    "c.subject_path, c.predicate, c.qualifier, c.role "
    "FROM pins AS p INDEXED BY pins_by_target_digest "
    "JOIN claims AS c ON c.identity = p.source_identity "
    "WHERE p.target_digest = ? AND p.edge_kind = 'consumed_claim_input' "
    "ORDER BY p.source_identity, p.ordinal"
)

#: Bounded O(1) index-order probes for Claim-card ``has_live_dependents``.
_HAS_REQUIRED_CANDIDATES_SQL = (
    "SELECT p.pin_role, c.lifecycle "
    "FROM pins AS p INDEXED BY pins_by_target "
    "JOIN claims AS c ON c.identity = p.source_identity "
    "WHERE p.target_identity = ? AND p.edge_kind = 'required_pin' "
    "ORDER BY p.source_identity, p.ordinal "
    "LIMIT ?"
)

_HAS_CONSUMED_CANDIDATES_SQL = (
    "SELECT c.lifecycle "
    "FROM pins AS p INDEXED BY pins_by_target "
    "JOIN claims AS c ON c.identity = p.source_identity "
    "WHERE p.target_identity = ? AND p.edge_kind = 'consumed_claim_input' "
    "ORDER BY p.source_identity, p.ordinal "
    "LIMIT ?"
)

_HAS_UNRESOLVED_DIGEST_CANDIDATES_SQL = (
    "SELECT p.target_identity, c.lifecycle "
    "FROM pins AS p INDEXED BY pins_by_target_digest "
    "JOIN claims AS c ON c.identity = p.source_identity "
    "WHERE p.target_digest = ? AND p.edge_kind = 'consumed_claim_input' "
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


def _candidate_digests(
    identity: str,
    artifact_digest: str | None,
    predecessor_digest: str | None,
    revision: int,
    prior_digests: Callable[[str], Iterable[str]] | None,
) -> tuple[str, ...]:
    digests: list[str] = []
    seen: set[str] = set()
    for d in (artifact_digest, predecessor_digest):
        if d is not None and d not in seen:
            seen.add(d)
            digests.append(d)
    if revision > 1 and prior_digests is not None:
        for d in prior_digests(identity):
            if d and d not in seen:
                seen.add(d)
                digests.append(d)
    return tuple(digests)


def history_prior_digests_lookup(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
) -> Callable[[str], tuple[str, ...]]:
    """Lazy per-identity lookup of prior Claim digests from the accepted history index."""

    from cruxible_core.indexes.projection import AcceptedCoordinate

    cache: dict[str, tuple[str, ...]] = {}
    served = AcceptedCoordinate.from_internal(coordinate)

    def lookup(identity: str) -> tuple[str, ...]:
        cached = cache.get(identity)
        if cached is not None:
            return cached
        with instance.accepted_history_reader(at=served) as history:
            occurrences = history.occurrences(identity)
        found: list[str] = []
        seen: set[str] = set()
        for occ in reversed(occurrences):
            digest = occ.artifact_digest
            if digest and digest not in seen:
                seen.add(digest)
                found.append(digest)
                if len(found) >= _MAX_PRIOR_DIGESTS:
                    break
        result = tuple(found)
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
            if pin_role != BASED_ON_CLAIM_PIN_ROLE or lifecycle != "live":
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
            if lifecycle != "live":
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
                if target_identity is not None or lifecycle != "live":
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


def has_live_dependents(
    connection: sqlite3.Connection,
    claim_id: str,
    *,
    claim_digest: str | None = None,
    predecessor_digest: str | None = None,
    revision: int = 1,
    prior_digests: Callable[[str], Iterable[str]] | None = None,
    scan_limit: int = _HAS_DEPENDENTS_SCAN_LIMIT,
) -> bool:
    """Bounded O(1) check whether a live Claim directly depends on ``claim_id``."""

    identity = _claim_identity(claim_id)
    limit = max(1, scan_limit)
    for pin_role, lifecycle in connection.execute(_HAS_REQUIRED_CANDIDATES_SQL, (identity, limit)):
        if pin_role == BASED_ON_CLAIM_PIN_ROLE and lifecycle == "live":
            return True
    for (lifecycle,) in connection.execute(_HAS_CONSUMED_CANDIDATES_SQL, (identity, limit)):
        if lifecycle == "live":
            return True

    digest = claim_digest
    pred = predecessor_digest
    rev = revision
    if digest is None:
        loaded = _load_claim(connection, identity)
        if loaded is not None:
            digest = loaded.artifact_digest
            pred = loaded.predecessor_digest
            rev = loaded.revision
    for candidate_digest in _candidate_digests(identity, digest, pred, rev, prior_digests):
        for target_identity, lifecycle in connection.execute(
            _HAS_UNRESOLVED_DIGEST_CANDIDATES_SQL, (candidate_digest, limit)
        ):
            if target_identity is None and lifecycle == "live":
                return True
    return False


def live_slot_incumbents(
    connection: sqlite3.Connection,
    *,
    subject_path: str,
    predicate: str,
    qualifier: str | None = None,
    exclude_claim_ids: Iterable[str] = (),
) -> tuple[str, ...]:
    """Live Claim IDs currently occupying ``(subject_path, predicate, qualifier)``."""

    excluded = {_claim_identity(cid) for cid in exclude_claim_ids}
    found: list[str] = []
    for identity, row_qualifier in connection.execute(
        _SLOT_LIVE_CLAIMS_SQL, (subject_path, predicate)
    ):
        ident = str(identity)
        if ident in excluded:
            continue
        norm_qual = None if row_qualifier is None else str(row_qualifier)
        if norm_qual == qualifier:
            found.append(_short_claim_id(ident))
    return tuple(found)


def _walk_blast_radius(
    connection: sqlite3.Connection,
    loaded_roots: list[tuple[_ClaimRow, BlastRadiusTrigger]],
    *,
    max_nodes: int,
    max_depth: int,
    max_inspected: int,
    include_empty: bool,
    exclude_roots_from_dependents: bool,
    roots_truncated: bool,
    prior_digests: Callable[[str], Iterable[str]] | None,
) -> BlastRadius | None:
    if not loaded_roots:
        return (
            BlastRadius(
                truncated=roots_truncated,
                truncated_reason="root_limit" if roots_truncated else None,
            )
            if include_empty
            else None
        )

    roots: list[BlastRadiusRoot] = []
    enqueued: set[str] = set()
    emitted: set[str] = set()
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
        if exclude_roots_from_dependents:
            emitted.add(claim.identity)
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
    truncated = roots_truncated
    truncated_reason: Literal["node_limit", "depth_limit", "root_limit", "scan_limit"] | None = (
        "root_limit" if roots_truncated else None
    )

    while queue:
        upstream_identity, upstream_digest, upstream_pred, upstream_rev, root_claim_id, depth = (
            queue.popleft()
        )
        next_depth = depth + 1
        digests = _candidate_digests(
            upstream_identity, upstream_digest, upstream_pred, upstream_rev, prior_digests
        )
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

    if not dependents and not include_empty:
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
    prior_digests: Callable[[str], Iterable[str]] | None = None,
) -> BlastRadius | None:
    """Walk bounded transitive downstream dependents from ``seeds`` over typed SQLite state.

    Returns ``None`` when ``include_empty`` is False and no live downstream dependents exist.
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
        return BlastRadius() if include_empty else None

    sorted_ids = sorted(deduped)
    roots_truncated = len(sorted_ids) > max_roots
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
        exclude_roots_from_dependents=exclude_roots_from_dependents,
        roots_truncated=roots_truncated,
        prior_digests=prior_digests,
    )


def compute_subject_blast_radius(
    connection: sqlite3.Connection,
    subject_path: str,
    *,
    max_nodes: int = BLAST_RADIUS_DEFAULT_MAX_NODES,
    max_depth: int = BLAST_RADIUS_DEFAULT_MAX_DEPTH,
    max_roots: int = BLAST_RADIUS_DEFAULT_MAX_ROOTS,
    max_inspected: int | None = None,
    prior_digests: Callable[[str], Iterable[str]] | None = None,
) -> BlastRadius:
    """Aggregate bounded transitive dependents across live Claims on ``subject_path``."""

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
    with contextlib.closing(
        connection.execute(_SUBJECT_CLAIMS_INDEXED_SQL, (subject_path, row_limit))
    ) as cursor:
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
        exclude_roots_from_dependents=False,
        roots_truncated=roots_truncated,
        prior_digests=prior_digests,
    )
    assert result is not None
    return result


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


def write_outcome_blast_radius(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    changes: Iterable[ChangeOutcome],
    *,
    skip_reobserve_claims: frozenset[str] = frozenset(),
) -> BlastRadius | None:
    """Compute bounded blast radius for revised, retired, or contended Claims in a write.

    Returns ``None`` immediately with zero projection binds when no change revises,
    retires, or contends with an existing live Claim.
    """

    seeds = write_outcome_seeds(changes, skip_reobserve_claims=skip_reobserve_claims)
    if not seeds:
        return None
    prior_digests = history_prior_digests_lookup(instance, coordinate)
    with instance.bind_accepted_projection(coordinate) as projection:
        return compute_blast_radius(
            projection.typed.connection,
            seeds,
            prior_digests=prior_digests,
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
        if op == "rebind":
            return None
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


def resolve_proposal_slot_targets(
    instance: PlaybillInstance,
    targets: Iterable[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Resolve candidate ``slot`` targets once into concrete contended ``claim`` targets.

    An ordinary first value on an existing Subject finds no live incumbent and drops out
    here, so subsequent warm summary pages do zero projection binds for it. Actual
    contending proposals keep concrete ``claim`` targets whose downstream graphs are
    still walked live on every review read.
    """

    target_list = [dict(item) for item in targets]
    slot_targets = [item for item in target_list if item.get("kind") == "slot"]
    if not slot_targets:
        return target_list
    resolved: list[dict[str, Any]] = [item for item in target_list if item.get("kind") != "slot"]
    seen_claims: set[tuple[str, str]] = {
        (str(item["claim"]), str(item["trigger"]))
        for item in resolved
        if item.get("kind") == "claim"
    }
    head = instance.accepted_coordinate()
    with instance.bind_accepted_projection(head) as projection:
        connection = projection.typed.connection
        for target in slot_targets:
            subject_path = target.get("subject_path")
            predicate = target.get("predicate")
            qualifier = target.get("qualifier")
            exclude = target.get("exclude")
            if not isinstance(subject_path, str) or not isinstance(predicate, str):
                continue
            incumbents = live_slot_incumbents(
                connection,
                subject_path=subject_path,
                predicate=predicate,
                qualifier=None if qualifier is None else str(qualifier),
                exclude_claim_ids=(str(exclude),) if isinstance(exclude, str) else (),
            )
            for incumbent in incumbents:
                key = (incumbent, "contended")
                if key not in seen_claims:
                    seen_claims.add(key)
                    resolved.append({"kind": "claim", "claim": incumbent, "trigger": "contended"})
    return resolved


def proposal_blast_radius(
    instance: PlaybillInstance,
    targets: Iterable[Mapping[str, Any]],
) -> BlastRadius | None:
    """Resolve proposal blast-radius targets live against current accepted head."""

    target_list = list(targets)
    if not target_list:
        return None
    head = instance.accepted_coordinate()
    prior_digests = history_prior_digests_lookup(instance, head)
    with instance.bind_accepted_projection(head) as projection:
        connection = projection.typed.connection
        seeds: list[BlastRadiusSeed] = []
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
                    incumbents = live_slot_incumbents(
                        connection,
                        subject_path=subject_path,
                        predicate=predicate,
                        qualifier=None if qualifier is None else str(qualifier),
                        exclude_claim_ids=(str(exclude),) if isinstance(exclude, str) else (),
                    )
                    for incumbent in incumbents:
                        seeds.append(BlastRadiusSeed(incumbent, "contended"))
        if not seeds:
            return None
        return compute_blast_radius(connection, seeds, prior_digests=prior_digests)


__all__ = [
    "BlastRadiusSeed",
    "claim_statement_and_pins_unchanged",
    "compute_blast_radius",
    "compute_subject_blast_radius",
    "has_live_dependents",
    "history_prior_digests_lookup",
    "live_slot_incumbents",
    "proposal_blast_radius",
    "proposal_member_blast_radius_target",
    "resolve_proposal_slot_targets",
    "write_outcome_blast_radius",
    "write_outcome_seeds",
]
