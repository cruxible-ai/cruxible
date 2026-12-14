"""Writer-side halves of the backlinks read: naming a section, and its drift now.

The daemon never reads workspace files, so an adapter beside the workspace
(CLI, MCP, SDK) does two things for a backlinks read:

- ``section_source`` turns a workspace path the agent typed into the catalog
  name the daemon keys sections by (a catalog name passes through);
- ``observe_drift`` compares each section row's cited bytes with the section
  in the file now: ``unchanged`` or ``changed_since_cited`` (a section that is
  gone has changed). A row whose file is not catalogued here keeps the
  daemon's answer. ``observe_get_drift`` does the same for ``get``: its
  ``detail="backlinks"`` and ``detail="notes"`` rows and a Subject card's notes.

Cost: one catalog parse (cached by revision) and one parse per distinct file
on the page.
"""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any, TypeVar

from cruxible_client._safe_files import read_regular_file
from cruxible_client.authoring.selectors import workspace_files
from cruxible_client.authoring.source_file import (
    resolve_workspace_source_ref,
    resolve_workspace_sources_for_ids,
)
from cruxible_client.contracts.backlinks import Backlink, BacklinksResult
from cruxible_client.contracts.doc_sections import (
    DocSectionError,
    SectionDocument,
    parse_sections,
    section_digest,
)
from cruxible_client.contracts.get_reads import GetNoteLink, GetResult


def _cursor_at_oid(cursor: str | None) -> str | None:
    """Best-effort extraction of the pinned git_oid carried inside a list cursor."""

    if not cursor:
        return None
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
        coord = payload.get("coordinate") if isinstance(payload, dict) else None
        git_oid = coord.get("git_oid") if isinstance(coord, dict) else None
        return git_oid if isinstance(git_oid, str) and git_oid else None
    except Exception:  # noqa: BLE001
        return None


def section_source(
    workspace: Path | None,
    file: str,
    *,
    client: Any = None,
    instance_id: str | None = None,
    at: Any = None,
    cursor: str | None = None,
    allow_multiple: bool = False,
) -> str:
    """The registered source_id of ``file`` via O(1) keyed lookups at ``at`` / cursor."""

    if workspace is None:
        return file
    root = workspace.expanduser().resolve()
    effective_at = at if at is not None else _cursor_at_oid(cursor)
    return resolve_workspace_source_ref(
        root,
        file,
        client=client,
        instance_id=instance_id,
        at=effective_at,
        allow_multiple=allow_multiple,
    )


def observe_drift(
    result: BacklinksResult,
    workspace: Path | None,
    *,
    client: Any = None,
    instance_id: str | None = None,
    at: Any = None,
) -> BacklinksResult:
    """Each section row's drift against the workspace file as it is now."""

    links = _observed(result.links, workspace, client=client, instance_id=instance_id, at=at)
    return result if links is None else result.model_copy(update={"links": links})


def observe_get_drift(
    result: GetResult,
    workspace: Path | None,
    *,
    client: Any = None,
    instance_id: str | None = None,
    at: Any = None,
) -> GetResult:
    """``get``: the same drift the backlinks read shows, so one note reads one status
    whichever read asked -- ``detail="backlinks"`` rows, ``detail="notes"`` and the
    note pointers on a Subject card. Anything else comes back unchanged."""

    from cruxible_client.contracts.get_reads import GetSubjectCard

    update: dict[str, object] = {}
    page = result.backlinks
    if page is not None:
        links = _observed(page.links, workspace, client=client, instance_id=instance_id, at=at)
        if links is not None:
            update["backlinks"] = page.model_copy(update={"links": links})
    notes = result.notes
    if notes is not None:
        observed = _observed(notes.notes, workspace, client=client, instance_id=instance_id, at=at)
        if observed is not None:
            update["notes"] = notes.model_copy(update={"notes": observed})
    card = result.card
    if isinstance(card, GetSubjectCard) and card.notes:
        pointers = _observed(card.notes, workspace, client=client, instance_id=instance_id, at=at)
        if pointers is not None:
            update["card"] = card.model_copy(update={"notes": pointers})
    return result.model_copy(update=update) if update else result


_Link = TypeVar("_Link", Backlink, GetNoteLink)


def _observed(
    links: tuple[_Link, ...],
    workspace: Path | None,
    *,
    client: Any = None,
    instance_id: str | None = None,
    at: Any = None,
) -> tuple[_Link, ...] | None:
    """The rows with each section row's drift now; None when none can be checked here."""

    page_files = sorted(
        {
            link.file
            for link in links
            if link.file is not None and link.section is not None and link.cited_digest is not None
        }
    )
    if workspace is None or not page_files:
        return None
    root = workspace.expanduser().resolve()
    resolved = resolve_workspace_sources_for_ids(
        root, page_files, client=client, instance_id=instance_id, at=at
    )
    catalog = None
    if not resolved:
        allow_catalog = True
        if at is not None:
            from cruxible_client.authoring.source_file import (
                _default_sources_file_path,
                load_source_file,
            )

            files_yaml = _default_sources_file_path(root)
            if files_yaml.is_file():
                try:
                    _entries, is_legacy = load_source_file(files_yaml)
                except Exception:  # noqa: BLE001
                    is_legacy = False
                allow_catalog = is_legacy
        if allow_catalog:
            try:
                catalog = workspace_files(root)
            except ValueError:
                return None
        else:
            return None
    documents: dict[str, SectionDocument | None] = {}
    observed: list[_Link] = []
    for link in links:
        if link.file is None or link.section is None or link.cited_digest is None:
            observed.append(link)
            continue
        if link.file not in documents:
            try:
                if link.file in resolved:
                    path = resolved[link.file][1]
                elif catalog is not None:
                    path = catalog.path_for_file(link.file)
                else:
                    documents[link.file] = None
                    observed.append(link)
                    continue
                documents[link.file] = parse_sections(read_regular_file(path), file=str(path))
            except (OSError, ValueError):
                documents[link.file] = None
        document = documents[link.file]
        if document is None:
            observed.append(link)
            continue
        try:
            current = section_digest(document.own_body(link.section))
        except DocSectionError:
            current = None
        drift = "unchanged" if current == link.cited_digest else "changed_since_cited"
        observed.append(link.model_copy(update={"drift": drift}))
    return tuple(observed)


__all__ = ["observe_drift", "observe_get_drift", "section_source"]
