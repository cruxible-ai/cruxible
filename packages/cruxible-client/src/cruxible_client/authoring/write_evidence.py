"""Read file evidence on the writer's side, before a write reaches the daemon.

The daemon never reads workspace files. A ``FileEvidence`` (``PATH#ANCHOR``)
names a catalogued workspace file and text that occurs once in it; the CLI, the
SDK and the MCP adapter read the file here, select the anchor, and send what
they observed as the evidence's ``observation``.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from cruxible_client.authoring.selectors import catalogued_path, workspace_files
from cruxible_client.contracts.errors import WriteRefusalError
from cruxible_client.contracts.workspace_layout import workspace_path
from cruxible_client.contracts.write import (
    AddChange,
    CaptureEvidence,
    Change,
    CreateChange,
    Evidence,
    FileEvidence,
    RebindChange,
    SectionEvidence,
    SetChange,
    SnapshotEvidence,
)


def observe_evidence(evidence: Evidence | None, *, workspace: Path) -> Evidence | None:
    """Fill a file evidence's observation from the workspace; other evidence passes through."""

    if not isinstance(evidence, FileEvidence | SectionEvidence) or evidence.observation is not None:
        return evidence
    from cruxible_client._safe_files import read_regular_file
    from cruxible_client.authoring.selectors import FileSelector
    from cruxible_client.authoring.source_file import load_local_workspace_sources

    root = workspace.expanduser().resolve()
    named = evidence.file if isinstance(evidence, SectionEvidence) else evidence.path
    # A path or a source/catalog name: one resolver for every citation.
    cited = catalogued_path(root, named)
    path = Path(cited) if Path(cited).is_absolute() else root / cited
    resolved = path.resolve()
    local_sources = load_local_workspace_sources(root)
    selector: FileSelector | None = None
    if named in local_sources and local_sources[named][1].is_file():
        local_p = local_sources[named][1]
        selector = FileSelector(path=local_p, source_id=named, content=read_regular_file(local_p))
    elif path.is_file():
        matches = [
            (sid, local_p)
            for sid, (_shown, local_p) in local_sources.items()
            if local_p == resolved
        ]
        if len(matches) == 1:
            selector = FileSelector(
                path=matches[0][1],
                source_id=matches[0][0],
                content=read_regular_file(matches[0][1]),
            )
    if selector is None:
        catalogs = (workspace_path(root, "files.yaml"), root / "files.yaml")
        catalogued = any(item.is_file() for item in catalogs)
        if path.is_file() and (
            not catalogued or not workspace_files(root).entries_for_path(resolved)
        ):
            # Re-binds read a file already cited; a write citing a new file registers it.
            raise WriteRefusalError(
                "cruxible.doc.file_uncatalogued",
                f"{cited} is not registered as a workspace source",
                repair_line=f"Register it first: cruxible source add {cited}",
            )
        selector = workspace_files(root).select(cited)
    if isinstance(evidence, SectionEvidence):
        selection = selector.section(*evidence.section)
        return evidence.model_copy(
            update={
                "observation": selection.observation(),
                "file": selection.source_id,
                "own_words": evidence.own_words or False,
            }
        )
    selection = (
        selector.lines(*evidence.lines)
        if evidence.lines is not None
        else selector.anchor(evidence.anchor)
    )
    return evidence.model_copy(update={"observation": selection.observation()})


def observe_changes(changes: Sequence[Change], *, workspace: Path) -> tuple[Change, ...]:
    """Every change with its file evidence observed from ``workspace``."""

    observed: list[Change] = []
    for change in changes:
        if isinstance(change, SetChange | AddChange | CreateChange | RebindChange):
            ev = change.evidence
            if isinstance(ev, tuple):
                updated_items = tuple(
                    observe_evidence(item, workspace=workspace) or item for item in ev
                )
                change = change.model_copy(update={"evidence": updated_items})
            elif isinstance(ev, FileEvidence | SectionEvidence):
                change = change.model_copy(
                    update={"evidence": observe_evidence(ev, workspace=workspace)}
                )
        observed.append(change)
    return tuple(observed)


def rebind_evidence(
    *,
    file: str | None = None,
    section: str | None = None,
    capture: str | None = None,
    snapshot: str | None = None,
    snapshot_id: str | None = None,
    snapshot_section: str | None = None,
    snapshot_replace: bool = False,
    workspace: Path,
) -> FileEvidence | SectionEvidence | CaptureEvidence | SnapshotEvidence:
    """What a re-bind cites now: ``FILE#ANCHOR`` or ``FILE:START-END`` (file),
    ``FILE#Heading/Path`` (section), ``PATH[#ANCHOR|:LINES]`` or registered snapshot
    ``SOURCE_ID[#ANCHOR|:LINES]`` (snapshot), or a fresh Capture (a digest or ``CAP-``
    handle) under the replaced citation's contract.

    FILE is a workspace file's path or source name; ``FILE#`` names a
    file's preamble. A heading that itself holds ``/`` is cited through a
    ``write`` change instead, whose section is a heading list.
    """

    if sum(item is not None for item in (file, section, capture, snapshot)) != 1:
        raise ValueError(
            "pass one of file (FILE#ANCHOR), section (FILE#Heading/Path), "
            "snapshot (PATH[#ANCHOR|:LINES]), or capture (CAP-...)"
        )
    if snapshot is not None:
        parsed_section = (
            tuple(part.strip() for part in snapshot_section.split("/") if part.strip())
            if snapshot_section is not None
            else None
        )
        return SnapshotEvidence.parse(
            snapshot,
            source_id=snapshot_id,
            section=parsed_section,
            replace=snapshot_replace,
        )
    if capture is not None:
        return CaptureEvidence(capture=capture)
    spec = file if file is not None else section
    assert spec is not None
    if file is not None and "#" not in file:
        if not file.strip():
            raise ValueError("file takes FILE, FILE#ANCHOR, FILE:LINE or FILE:START-END")
        # FILE:LINE or FILE:START-END cites lines; a bare path cites the whole file.
        from cruxible_client.contracts.write import _LINE_SPEC

        if _LINE_SPEC.fullmatch(file) is not None:
            lined = FileEvidence.parse(file)
            assert lined.lines is not None
            return FileEvidence(file=catalogued_path(workspace, lined.path), lines=lined.lines)
        return FileEvidence(file=catalogued_path(workspace, file), whole=True)
    path, mark, rest = spec.partition("#")
    if not path or not mark or (file is not None and not rest):
        raise ValueError(
            "file takes FILE, FILE#ANCHOR, FILE:LINE or FILE:START-END"
            if file is not None
            else "section takes FILE#Heading/Path (FILE# for the preamble)"
        )
    located = catalogued_path(workspace, path)
    if file is not None:
        return FileEvidence.from_anchor(located, rest)
    return SectionEvidence(file=located, section=tuple(item for item in rest.split("/") if item))


__all__ = ["observe_changes", "observe_evidence", "rebind_evidence"]
