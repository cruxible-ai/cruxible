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

from pathlib import Path
from typing import Any, TypeVar

from cruxible_client._safe_files import read_regular_file
from cruxible_client.authoring.selectors import workspace_files
from cruxible_client.authoring.source_file import resolve_workspace_sources
from cruxible_client.contracts.backlinks import Backlink, BacklinksResult
from cruxible_client.contracts.doc_sections import (
    DocSectionError,
    SectionDocument,
    parse_sections,
    section_digest,
)
from cruxible_client.contracts.get_reads import GetNoteLink, GetResult


def section_source(
    workspace: Path | None,
    file: str,
    *,
    client: Any = None,
    instance_id: str | None = None,
) -> str:
    """The registered source_id of ``file``: itself when registered by name, else by its path."""

    if workspace is None:
        return file
    root = workspace.expanduser().resolve()
    resolved = resolve_workspace_sources(root, client=client, instance_id=instance_id)
    if file in resolved:
        return file
    path = Path(file).expanduser()
    target = path.resolve() if path.is_absolute() else (root / path).resolve()
    matches = [sid for sid, (_shown, local_p) in resolved.items() if local_p == target]
    if len(matches) == 1:
        return matches[0]
    try:
        catalog = workspace_files(root)
    except ValueError:
        return file
    if file in {entry.name for entry in catalog.file_entries}:
        return file
    legacy_matches = catalog.entries_for_path(
        path if path.is_absolute() else catalog.workspace / path
    )
    return legacy_matches[0].name if len(legacy_matches) == 1 else file


def observe_drift(
    result: BacklinksResult,
    workspace: Path | None,
    *,
    client: Any = None,
    instance_id: str | None = None,
) -> BacklinksResult:
    """Each section row's drift against the workspace file as it is now."""

    links = _observed(result.links, workspace, client=client, instance_id=instance_id)
    return result if links is None else result.model_copy(update={"links": links})


def observe_get_drift(
    result: GetResult,
    workspace: Path | None,
    *,
    client: Any = None,
    instance_id: str | None = None,
) -> GetResult:
    """``get``: the same drift the backlinks read shows, so one note reads one status
    whichever read asked -- ``detail="backlinks"`` rows, ``detail="notes"`` and the
    note pointers on a Subject card. Anything else comes back unchanged."""

    from cruxible_client.contracts.get_reads import GetSubjectCard

    update: dict[str, object] = {}
    page = result.backlinks
    if page is not None:
        links = _observed(page.links, workspace, client=client, instance_id=instance_id)
        if links is not None:
            update["backlinks"] = page.model_copy(update={"links": links})
    notes = result.notes
    if notes is not None:
        observed = _observed(notes.notes, workspace, client=client, instance_id=instance_id)
        if observed is not None:
            update["notes"] = notes.model_copy(update={"notes": observed})
    card = result.card
    if isinstance(card, GetSubjectCard) and card.notes:
        pointers = _observed(card.notes, workspace, client=client, instance_id=instance_id)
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
) -> tuple[_Link, ...] | None:
    """The rows with each section row's drift now; None when none can be checked here."""

    if workspace is None or not any(link.file for link in links):
        return None
    root = workspace.expanduser().resolve()
    resolved = resolve_workspace_sources(root, client=client, instance_id=instance_id)
    catalog = None
    if not resolved:
        try:
            catalog = workspace_files(root)
        except ValueError:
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
