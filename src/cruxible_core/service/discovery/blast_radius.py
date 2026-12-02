"""O(min(affected, budget)) transitive ``based_on`` blast-radius queries over typed SQLite state.

Every step uses the maintained reverse-pin indexes on the bound typed projection:

* ``pins INDEXED BY pins_by_target`` for ``based-on`` pins and resolved ``consumed_claim_input``
* ``pins INDEXED BY pins_by_target_digest`` for unresolved legacy ``consumed_claim_input`` rows
* primary-key lookups on ``claims(identity)``

No Git blob reads, no JSON parses, and no full-population scans occur on any path.
"""

from __future__ import annotations

import contextlib
import sqlite3
from collections import deque
from collections.abc import Callable, Generator, Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from cruxible_client.contracts.blast_radius import (
    BLAST_RADIUS_DEFAULT_MAX_DEPTH,
    BLAST_RADIUS_DEFAULT_MAX_NODES,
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

#: Single-claim metadata lookup by primary key.
_CLAIM_META_SQL = (
    "SELECT identity, artifact_digest, predecessor_digest, revision, lifecycle, subject_path, "
    "predicate, qualifier, role FROM claims WHERE identity = ?"
)

#: Live Claims owned by one Subject, via the maintained subject-predicate index.
_SUBJECT_LIVE_CLAIMS_SQL = (
    "SELECT identity, artifact_digest, revision, lifecycle, subject_path, predicate, qualifier, "
    "role FROM claims INDEXED BY claims_by_subject_predicate "
    "WHERE subject_path = ? AND lifecycle = 'live' ORDER BY predicate, identity"
)

#: Live Claims on one Subject slot (for detecting contended incumbents).
_SLOT_LIVE_CLAIMS_SQL = (
    "SELECT identity, qualifier FROM claims INDEXED BY claims_by_subject_predicate "
    "WHERE subject_path = ? AND predicate = ? AND lifecycle = 'live' ORDER BY identity"
)

#: Direct live dependents by target identity (based-on pins + resolved backing inputs).
_DIRECT_BY_TARGET_SQL = (
    "SELECT p.source_identity, p.edge_kind, p.target_digest, "
    "c.artifact_digest, c.subject_path, c.predicate, c.qualifier, c.role "
    "FROM pins AS p INDEXED BY pins_by_target "
    "JOIN claims AS c ON c.identity = p.source_identity "
    "WHERE p.target_identity = ? "
    "AND ((p.edge_kind = 'required_pin' AND p.pin_role = ?) "
    "     OR p.edge_kind = 'consumed_claim_input') "
    "AND c.lifecycle = 'live' "
    "ORDER BY p.source_identity, p.edge_kind, p.ordinal"
)

#: Direct live dependents for unresolved legacy backing inputs (target_identity IS NULL).
_DIRECT_UNRESOLVED_BY_DIGEST_SQL = (
    "SELECT p.source_identity, p.edge_kind, p.target_digest, "
    "c.artifact_digest, c.subject_path, c.predicate, c.qualifier, c.role "
    "FROM pins AS p INDEXED BY pins_by_target_digest "
    "JOIN claims AS c ON c.identity = p.source_identity "
    "WHERE p.target_digest = ? "
    "AND p.edge_kind = 'consumed_claim_input' "
    "AND p.target_identity IS NULL "
    "AND c.lifecycle = 'live' "
    "ORDER BY p.source_identity, p.ordinal"
)

#: Fast O(1) existence check by target identity.
_HAS_DIRECT_BY_TARGET_SQL = (
    "SELECT 1 FROM pins AS p INDEXED BY pins_by_target "
    "JOIN claims AS c ON c.identity = p.source_identity "
    "WHERE p.target_identity = ? "
    "AND ((p.edge_kind = 'required_pin' AND p.pin_role = ?) "
    "     OR p.edge_kind = 'consumed_claim_input') "
    "AND c.lifecycle = 'live' "
    "LIMIT 1"
)

#: Fast O(1) existence check for unresolved legacy backing inputs by digest.
_HAS_DIRECT_UNRESOLVED_BY_DIGEST_SQL = (
    "SELECT 1 FROM pins AS p INDEXED BY pins_by_target_digest "
    "JOIN claims AS c ON c.identity = p.source_identity "
    "WHERE p.target_digest = ? "
    "AND p.edge_kind = 'consumed_claim_input' "
    "AND p.target_identity IS NULL "
    "AND c.lifecycle = 'live' "
    "LIMIT 1"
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
    subject_path: str
    predicate: str
    qualifier: str | None
    role: str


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


def _load_claim(connection: sqlite3.Connection, identity: str) -> _ClaimRow | None:
    row = connection.execute(_CLAIM_META_SQL, (identity,)).fetchone()
    if row is None:
        return None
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


def _iter_direct_neighbors(
    connection: sqlite3.Connection,
    identity: str,
    artifact_digest: str | None,
) -> Generator[_NeighborRow, None, None]:
    seen_sources: set[str] = set()
    with contextlib.closing(
        connection.execute(_DIRECT_BY_TARGET_SQL, (identity, BASED_ON_CLAIM_PIN_ROLE))
    ) as cursor:
        for (
            source_identity,
            edge_kind,
            target_digest,
            dep_digest,
            subject_path,
            predicate,
            qualifier,
            role,
        ) in cursor:
            source = str(source_identity)
            if source in seen_sources:
                continue
            seen_sources.add(source)
            mapped_kind: BlastRadiusEdgeKind = (
                "based_on" if edge_kind == "required_pin" else "backing_input"
            )
            yield _NeighborRow(
                source_identity=source,
                edge_kind=mapped_kind,
                pinned_digest=None if target_digest is None else str(target_digest),
                artifact_digest=str(dep_digest),
                subject_path=str(subject_path),
                predicate=str(predicate),
                qualifier=None if qualifier is None else str(qualifier),
                role=str(role),
            )
    if artifact_digest is not None:
        with contextlib.closing(
            connection.execute(_DIRECT_UNRESOLVED_BY_DIGEST_SQL, (artifact_digest,))
        ) as cursor:
            for (
                source_identity,
                _edge_kind,
                target_digest,
                dep_digest,
                subject_path,
                predicate,
                qualifier,
                role,
            ) in cursor:
                source = str(source_identity)
                if source in seen_sources:
                    continue
                seen_sources.add(source)
                yield _NeighborRow(
                    source_identity=source,
                    edge_kind="backing_input",
                    pinned_digest=None if target_digest is None else str(target_digest),
                    artifact_digest=str(dep_digest),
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
) -> bool:
    """Return True iff at least one live Claim directly depends on ``claim_id`` (O(1) seek)."""

    identity = _claim_identity(claim_id)
    if (
        connection.execute(
            _HAS_DIRECT_BY_TARGET_SQL, (identity, BASED_ON_CLAIM_PIN_ROLE)
        ).fetchone()
        is not None
    ):
        return True
    digest = claim_digest
    if digest is None:
        loaded = _load_claim(connection, identity)
        digest = None if loaded is None else loaded.artifact_digest
    if digest is None:
        return False
    return (
        connection.execute(_HAS_DIRECT_UNRESOLVED_BY_DIGEST_SQL, (digest,)).fetchone() is not None
    )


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


def compute_blast_radius(
    connection: sqlite3.Connection,
    seeds: Iterable[BlastRadiusSeed],
    *,
    max_nodes: int = BLAST_RADIUS_DEFAULT_MAX_NODES,
    max_depth: int = BLAST_RADIUS_DEFAULT_MAX_DEPTH,
    include_empty: bool = False,
    use_predecessor_digest_for_revised: bool = False,
) -> BlastRadius | None:
    """Walk bounded transitive downstream dependents from ``seeds`` over typed SQLite state.

    Returns ``None`` when ``include_empty`` is False and no live downstream dependents exist.
    """

    max_nodes = max(1, max_nodes)
    max_depth = max(1, max_depth)

    # Deduplicate seeds deterministically, keeping the strongest trigger per Claim.
    deduped: dict[str, BlastRadiusTrigger] = {}
    for seed in seeds:
        identity = _claim_identity(seed.claim_id)
        existing = deduped.get(identity)
        if existing is None or _TRIGGER_PRIORITY[seed.trigger] < _TRIGGER_PRIORITY[existing]:
            deduped[identity] = seed.trigger
    if not deduped:
        return BlastRadius() if include_empty else None

    loaded_roots: list[tuple[_ClaimRow, BlastRadiusTrigger]] = []
    for identity in sorted(deduped):
        claim = _load_claim(connection, identity)
        if claim is None:
            continue
        loaded_roots.append((claim, deduped[identity]))

    if not loaded_roots:
        return BlastRadius() if include_empty else None

    roots: list[BlastRadiusRoot] = []
    visited: set[str] = set()
    # Queue entries: (upstream_identity, upstream_digest, root_claim_id, depth)
    queue: deque[tuple[str, str, str, int]] = deque()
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
        visited.add(claim.identity)
        effective_digest = (
            claim.predecessor_digest
            if use_predecessor_digest_for_revised
            and trigger == "revised"
            and claim.predecessor_digest is not None
            else claim.artifact_digest
        )
        queue.append((claim.identity, effective_digest, claim.claim_id, 0))

    dependents: list[BlastRadiusDependent] = []
    affected_subjects_set: set[str] = set()
    direct_count = 0
    transitive_count = 0
    max_depth_reached = 0
    truncated = False
    truncated_reason: str | None = None

    while queue:
        upstream_identity, upstream_digest, root_claim_id, depth = queue.popleft()
        next_depth = depth + 1
        neighbors = _iter_direct_neighbors(connection, upstream_identity, upstream_digest)
        with contextlib.closing(neighbors):
            for neighbor in neighbors:
                if neighbor.source_identity in visited:
                    continue
                if next_depth > max_depth:
                    truncated = True
                    if truncated_reason is None:
                        truncated_reason = "depth_limit"
                    break
                if len(dependents) >= max_nodes:
                    truncated = True
                    truncated_reason = "node_limit"
                    break
                visited.add(neighbor.source_identity)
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
                queue.append(
                    (
                        neighbor.source_identity,
                        neighbor.artifact_digest,
                        root_claim_id,
                        next_depth,
                    )
                )
        if truncated_reason == "node_limit":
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
        truncated_reason=truncated_reason,  # type: ignore[arg-type]
    )


def compute_subject_blast_radius(
    connection: sqlite3.Connection,
    subject_path: str,
    *,
    max_nodes: int = BLAST_RADIUS_DEFAULT_MAX_NODES,
    max_depth: int = BLAST_RADIUS_DEFAULT_MAX_DEPTH,
) -> BlastRadius:
    """Aggregate bounded transitive dependents across all live Claims on ``subject_path``."""

    seeds = [
        BlastRadiusSeed(claim_id=_short_claim_id(str(row[0])), trigger="inspected")
        for row in connection.execute(_SUBJECT_LIVE_CLAIMS_SQL, (subject_path,))
    ]
    result = compute_blast_radius(
        connection,
        seeds,
        max_nodes=max_nodes,
        max_depth=max_depth,
        include_empty=True,
    )
    assert result is not None
    return result


def write_outcome_blast_radius(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    changes: Iterable[ChangeOutcome],
    *,
    skip_reobserve_claims: frozenset[str] = frozenset(),
    use_predecessor_digest_for_revised: bool = False,
) -> BlastRadius | None:
    """Compute bounded blast radius for revised, retired, or contended Claims in a write.

    Returns ``None`` immediately with zero projection binds when no change revises,
    retires, or contends with an existing live Claim.
    """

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
    if not seeds:
        return None
    with instance.bind_accepted_projection(coordinate) as projection:
        return compute_blast_radius(
            projection.typed.connection,
            seeds,
            use_predecessor_digest_for_revised=use_predecessor_digest_for_revised,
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
        if old is not None and new is not None:
            old_stmt = old.get("statement")
            new_stmt = new.get("statement")
            if isinstance(old_stmt, Mapping) and isinstance(new_stmt, Mapping):
                same_object = canonical_json(old_stmt.get("object")) == canonical_json(
                    new_stmt.get("object")
                )
                same_role = old_stmt.get("role") == new_stmt.get("role")
                if same_object and same_role:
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


def proposal_blast_radius(
    instance: PlaybillInstance,
    targets: Iterable[Mapping[str, Any]],
) -> BlastRadius | None:
    """Resolve proposal blast-radius targets live against current accepted head."""

    target_list = list(targets)
    if not target_list:
        return None
    head = instance.accepted_coordinate()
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
        return compute_blast_radius(connection, seeds)


__all__ = [
    "BlastRadiusSeed",
    "compute_blast_radius",
    "compute_subject_blast_radius",
    "has_live_dependents",
    "live_slot_incumbents",
    "proposal_blast_radius",
    "proposal_member_blast_radius_target",
    "write_outcome_blast_radius",
]
