"""Governed SourceRegistration reads: `get Source:<id>` card and O(page)/O(1) queries."""

from __future__ import annotations

from typing import Any

from cruxible_client.contracts.get_reads import GetSourceCard
from cruxible_client.contracts.sources import (
    RemoteSourceSpec,
    SnapshotSourceSpec,
    SourceClass,
    SourceRegistration,
    WorkspaceSourceSpec,
)
from cruxible_core.indexes.projection import AcceptedProjectionCoordinate
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.service.discovery.operational import RenderGet


def source_card(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    identity: str,
    *,
    render: RenderGet,
) -> GetSourceCard:
    """Build one `GetSourceCard` from accepted projection state (O(1) seek)."""

    with instance.bind_accepted_projection(coordinate) as projection:
        raw = projection.typed.source(identity)
        row = projection.typed.envelope(identity)
    assert isinstance(raw, SourceRegistration)
    spec = raw.spec
    root = spec.root if isinstance(spec, WorkspaceSourceSpec) else None
    path = spec.path if isinstance(spec, WorkspaceSourceSpec) else None
    uri = spec.uri if isinstance(spec, RemoteSourceSpec) else None
    provider = spec.provider if isinstance(spec, RemoteSourceSpec) else None
    body_digest = spec.body_digest if isinstance(spec, SnapshotSourceSpec) else None
    byte_length = spec.byte_length if isinstance(spec, SnapshotSourceSpec) else None
    label = spec.label if isinstance(spec, SnapshotSourceSpec) else None
    return GetSourceCard(
        source=raw.identity.qualified,
        source_id=raw.source_id,
        source_class=raw.source_class,
        observation=raw.observation,
        lifecycle=raw.lifecycle.state,
        root=root,
        path=path,
        uri=uri,
        provider=provider,
        body_digest=body_digest,
        byte_length=byte_length,
        label=label,
        media_type=raw.media_type,
        document_id=raw.document_id,
        artifact_digest=row.artifact_digest if row else None,
        next=(render(raw.identity.qualified, "history"),),
    )


def source_by_id(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    *,
    source_id: str,
    source_class: SourceClass | None = None,
    include_retired: bool = False,
) -> tuple[SourceRegistration, str] | None:
    """O(1) primary-key lookup of one governed SourceRegistration by ``source_id``."""

    identity = source_id if source_id.startswith("Source:") else f"Source:{source_id}"
    with instance.bind_accepted_projection(coordinate) as projection:
        row = projection.typed.connection.execute(
            "SELECT identity, artifact_digest, source_class, lifecycle FROM sources "
            "WHERE identity=? LIMIT 1",
            (identity,),
        ).fetchone()
        if row is None:
            return None
        if source_class is not None and str(row[2]) != source_class:
            return None
        if not include_retired and str(row[3]) != "live":
            return None
        source = projection.typed.source(str(row[0]))
    if not isinstance(source, SourceRegistration):
        return None
    return source, str(row[1])


def list_registered_sources(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    *,
    source_class: SourceClass | None = None,
    include_retired: bool = False,
    cited_only: bool = False,
    root: str | None = None,
    limit: int = 200,
    after: str | None = None,
) -> tuple[tuple[tuple[SourceRegistration, str], ...], str | None]:
    """Keyset-paged governed SourceRegistrations from the accepted projection.

    Returns ``(((source, artifact_digest), ...), next_cursor)`` in deterministic
    ``identity`` order, O(page size) via the ``sources`` / ``sources_by_class`` index.
    When ``cited_only=True``, drives from a materialized indexed UNION of cited,
    noted, and Document-linked identities via ``CROSS JOIN`` so uncited sources
    are never scanned (O(relevant) even when zero rows match).
    """

    if root is not None and source_class is not None and source_class != "workspace":
        return (), None

    clauses: list[str] = []
    params: list[Any] = []
    effective_class = "workspace" if root is not None else source_class
    if effective_class is not None:
        clauses.append("s.source_class=?")
        params.append(effective_class)
    if root is not None:
        clauses.append("s.workspace_root=?")
        params.append(root)
    if not include_retired:
        clauses.append("s.lifecycle='live'")
    if after is not None:
        clauses.append("s.identity>?")
        params.append(after)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    if cited_only:
        sql = (
            "WITH relevant(identity) AS MATERIALIZED ("
            "SELECT identity FROM sources INDEXED BY sources_by_document "
            "WHERE document_id IS NOT NULL "
            "UNION "
            "SELECT 'Source:' || logical_source_id FROM captures "
            "INDEXED BY captures_by_logical_source "
            "WHERE logical_source_id IS NOT NULL "
            "UNION "
            "SELECT 'Source:' || source_id FROM notes INDEXED BY notes_by_source_id "
            "WHERE lifecycle='live'"
            ") "
            f"SELECT s.identity, s.artifact_digest FROM relevant r "
            f"CROSS JOIN sources s ON s.identity = r.identity {where} "
            "ORDER BY s.identity LIMIT ?"
        )
    else:
        sql = (
            f"SELECT s.identity, s.artifact_digest FROM sources s {where} ORDER BY s.identity "
            "LIMIT ?"
        )
    params.append(limit + 1)
    with instance.bind_accepted_projection(coordinate) as projection:
        rows = list(projection.typed.connection.execute(sql, params))
        truncated = len(rows) > limit
        page_rows = rows[:limit]
        identities = [str(row[0]) for row in page_rows]
        parsed = (
            projection.typed.sources_batch(identities)
            if hasattr(projection.typed, "sources_batch")
            else {ident: projection.typed.source(ident) for ident in identities}
        )
    items: list[tuple[SourceRegistration, str]] = []
    for ident, digest in page_rows:
        source = parsed.get(str(ident))
        if isinstance(source, SourceRegistration):
            items.append((source, str(digest)))
    next_cursor = str(page_rows[-1][0]) if truncated and page_rows else None
    return tuple(items), next_cursor


def list_unregistered_cited_source_ids(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
) -> tuple[str, ...]:
    """Return sorted cited/noted external source IDs with no live SourceRegistration.

    Drives strictly from covering indexes (``captures_by_logical_source`` and
    ``notes_by_source_id``) with PK lookups into ``sources``, so uncited
    registrations are never scanned (O(cited)).
    """

    sql = (
        "WITH relevant(source_id) AS MATERIALIZED ("
        "SELECT logical_source_id FROM captures "
        "INDEXED BY captures_by_logical_source "
        "WHERE logical_source_id IS NOT NULL "
        "UNION "
        "SELECT source_id FROM notes INDEXED BY notes_by_source_id "
        "WHERE lifecycle='live'"
        ") "
        "SELECT r.source_id FROM relevant r "
        "LEFT JOIN sources s ON s.identity = 'Source:' || r.source_id "
        "AND s.lifecycle='live' "
        "WHERE s.identity IS NULL "
        "ORDER BY r.source_id"
    )
    with instance.bind_accepted_projection(coordinate) as projection:
        rows = projection.typed.connection.execute(sql).fetchall()
    return tuple(sorted({str(row[0]) for row in rows}, key=lambda item: item.encode("utf-8")))


def workspace_source_by_locator(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    *,
    root: str,
    path: str,
) -> tuple[SourceRegistration, str] | None:
    """O(1) lookup of a live governed workspace Source by `(root, path)`."""

    with instance.bind_accepted_projection(coordinate) as projection:
        row = projection.typed.connection.execute(
            "SELECT identity, artifact_digest FROM sources "
            "WHERE source_class='workspace' AND lifecycle='live' "
            "AND workspace_root=? AND workspace_path=? "
            "ORDER BY identity LIMIT 1",
            (root, path),
        ).fetchone()
        if row is None:
            return None
        source = projection.typed.source(str(row[0]))
    if not isinstance(source, SourceRegistration):
        return None
    return source, str(row[1])


def sources_by_ids(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    source_ids: tuple[str, ...],
) -> dict[str, SourceRegistration]:
    """Batched O(len(source_ids)) lookup of governed SourceRegistrations by source_id."""

    if not source_ids:
        return {}
    identities = tuple(f"Source:{sid}" for sid in dict.fromkeys(source_ids))
    with instance.bind_accepted_projection(coordinate) as projection:
        found: dict[str, SourceRegistration] = {}
        for ident in identities:
            raw = projection.typed.source(ident)
            if isinstance(raw, SourceRegistration):
                found[raw.source_id] = raw
    return found


def sources_by_ids_with_digests(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    source_ids: tuple[str, ...],
    *,
    source_class: SourceClass | None = None,
    include_retired: bool = False,
    after: str | None = None,
    limit: int | None = None,
) -> tuple[tuple[tuple[SourceRegistration, str], ...], str | None]:
    """Batched O(len(source_ids)) lookup returning ``(items, next_cursor)``."""

    if not source_ids:
        return (), None
    identities = tuple(
        dict.fromkeys(
            sid if sid.startswith("Source:") else f"Source:{sid}" for sid in source_ids if sid
        )
    )
    if not identities:
        return (), None
    placeholders = ",".join("?" for _ in identities)
    clauses = [f"identity IN ({placeholders})"]
    params: list[Any] = list(identities)
    if source_class is not None:
        clauses.append("source_class=?")
        params.append(source_class)
    if not include_retired:
        clauses.append("lifecycle='live'")
    if after is not None:
        clauses.append("identity>?")
        params.append(after)
    sql = (
        "SELECT identity, artifact_digest FROM sources "
        f"WHERE {' AND '.join(clauses)} ORDER BY identity"
    )
    if limit is not None:
        sql += " LIMIT ?"
        params.append(limit + 1)
    with instance.bind_accepted_projection(coordinate) as projection:
        raw_rows = list(projection.typed.connection.execute(sql, params))
        truncated = limit is not None and len(raw_rows) > limit
        page_rows = raw_rows[:limit] if limit is not None else raw_rows
        rows = [(str(row[0]), str(row[1])) for row in page_rows]
        matched_ids = [ident for ident, _ in rows]
        parsed = (
            projection.typed.sources_batch(matched_ids)
            if hasattr(projection.typed, "sources_batch")
            else {ident: projection.typed.source(ident) for ident in matched_ids}
        )
    items: list[tuple[SourceRegistration, str]] = []
    for ident, digest in rows:
        source = parsed.get(ident)
        if isinstance(source, SourceRegistration):
            items.append((source, digest))
    next_cursor = rows[-1][0] if truncated and rows else None
    return tuple(items), next_cursor


__all__ = [
    "list_registered_sources",
    "list_unregistered_cited_source_ids",
    "source_by_id",
    "source_card",
    "sources_by_ids",
    "sources_by_ids_with_digests",
    "workspace_source_by_locator",
]
