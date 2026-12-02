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


def list_registered_sources(
    instance: PlaybillInstance,
    coordinate: AcceptedProjectionCoordinate,
    *,
    source_class: SourceClass | None = None,
    include_retired: bool = False,
    limit: int = 200,
    after: str | None = None,
) -> tuple[tuple[tuple[SourceRegistration, str], ...], str | None]:
    """Keyset-paged governed SourceRegistrations from the accepted projection.

    Returns ``(((source, artifact_digest), ...), next_cursor)`` in deterministic
    ``identity`` order, O(page size) via the ``sources`` / ``sources_by_class`` index.
    """

    clauses: list[str] = []
    params: list[Any] = []
    if source_class is not None:
        clauses.append("source_class=?")
        params.append(source_class)
    if not include_retired:
        clauses.append("lifecycle='live'")
    if after is not None:
        clauses.append("identity>?")
        params.append(after)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = f"SELECT identity, artifact_digest FROM sources {where} ORDER BY identity LIMIT ?"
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


__all__ = [
    "list_registered_sources",
    "source_card",
    "sources_by_ids",
    "workspace_source_by_locator",
]
