"""One writer-side observe/submit/CAS seam shared by CLI, MCP and SDK.

Work is bounded by the supplied files/operations and their section bytes. Catalog
parsing/indexing is cached by revision; nothing inventories instance Claims.
"""

from __future__ import annotations

import base64
import hashlib
import shlex
import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from weakref import WeakKeyDictionary

from cruxible_client._safe_files import ContainmentError, HeldRoot, read_regular_file
from cruxible_client.authoring.files import (
    CatalogEnsured,
    FileCatalogEditError,
    default_catalog_name,
    ensure_catalog_entries,
    media_type_for,
)
from cruxible_client.authoring.page_writes import PageWriteError, replace_page_file
from cruxible_client.authoring.sdk_types import (
    SourceAnchorNotFound,
    SourceAnchorNotUnique,
    SourceSelectionError,
)
from cruxible_client.authoring.selectors import (
    FileSelector,
    StaleFileSelectionError,
    catalog_file_paths,
    catalogued_path,
    source_content_for_observation,
    workspace_files,
)
from cruxible_client.authoring.source_file import (
    load_local_root_aliases,
    read_governed_sources,
    resolve_workspace_source_path,
)
from cruxible_client.contracts.authoring.models import (
    WorkingAnchorWindow,
    WorkingDigestCoordinate,
    WorkingSelectionObservation,
)
from cruxible_client.contracts.captures import FOREIGN_SOURCE_MAX_BYTES
from cruxible_client.contracts.declared_blocks import (
    declares_projection_block,
    stamped_projection_windows,
)
from cruxible_client.contracts.doc_sections import (
    DocSectionError,
    SectionDocument,
    SectionEdit,
    append_section,
    heading_level,
    heading_text,
    parse_sections,
    replace_section,
    section_digest,
)
from cruxible_client.contracts.errors import WriteRefusalError
from cruxible_client.contracts.file_catalog import FileCatalogEntry
from cruxible_client.contracts.get_reads import ReadSurface
from cruxible_client.contracts.repair_spelling import render_repair
from cruxible_client.contracts.repairs import RepairOperation
from cruxible_client.contracts.snapshot_selectors import (
    SnapshotSelectionError,
    select_snapshot_observation,
)
from cruxible_client.contracts.sources import (
    SNAPSHOT_SOURCE_MAX_BYTES,
    SnapshotSourceSpec,
    SourceFormatError,
    SourceRegistration,
    WorkspaceSourceSpec,
    default_snapshot_source_id,
    default_workspace_source_id,
    source_path,
)
from cruxible_client.contracts.workspace_layout import workspace_path
from cruxible_client.contracts.write import (
    AboutChange,
    AddChange,
    AppendSection,
    CataloguedFile,
    Change,
    CreateChange,
    DocEditObservation,
    DocOp,
    DocOutcome,
    Evidence,
    FileEvidence,
    RebindChange,
    ReplaceSection,
    SectionEvidence,
    SetChange,
    SnapshotEvidence,
    WriteOutcome,
    WriteRefusal,
    WriteRequest,
    WriteSourceRegistration,
)

#: Immutable compiler rule digests shipped prior to revision 76 (`source-registry`).
#: Preimages never change; instances whose accepted head carries one of these digests
#: do not admit governed source records (`sources/<source_id>.json`).
PRE_SOURCE_REGISTRY_COMPILER_DIGESTS: frozenset[str] = frozenset(
    {
        # rev 73: retiring-query-traversal (0.5.x)
        "sha256:5b1e93a005c680b1709f9c58c6fba03ef8ff87f9ec4b38b1b7fab6fb04891be8",
        # rev 74: based-on-observation-carry (0.6.x)
        "sha256:5925eaa1f538489f6de2befc2bc44718d8d317eefa12a192d16af1f94c884dac",
        # rev 75: provider-credentials (0.7.0 pre-rev-76)
        "sha256:3f1f8582a81c3f5f4d89090a6f26086d2bdf2db7c1fd5bd0d6a96bc6c5b7d464",
    }
)

_SOURCE_ADMISSION_LOCK = threading.Lock()
# Per-client cache: instance_id -> (accepted head git_oid, admits_governed_sources).
# Keying by head git_oid ensures a live client refreshes immediately after a governed
# compiler upgrade advances the accepted head.
_SOURCE_ADMISSION_CACHE: WeakKeyDictionary[Any, dict[str, tuple[str, bool]]] = WeakKeyDictionary()


def _compiler_admits_governed_sources(compiler_digest: str) -> bool:
    return compiler_digest not in PRE_SOURCE_REGISTRY_COMPILER_DIGESTS


def _cached_source_admission(
    client: Any, instance_id: str, head_git_oid: str | None
) -> bool | None:
    if client is None or not head_git_oid:
        return None
    with _SOURCE_ADMISSION_LOCK:
        try:
            by_instance = _SOURCE_ADMISSION_CACHE.get(client)
        except TypeError:
            return None
        if by_instance is None:
            return None
        cached = by_instance.get(instance_id)
        if cached is not None and cached[0] == head_git_oid:
            return cached[1]
    return None


def _store_source_admission(
    client: Any, instance_id: str, head_git_oid: str | None, admits: bool
) -> None:
    if client is None or not head_git_oid:
        return
    with _SOURCE_ADMISSION_LOCK:
        try:
            by_instance = _SOURCE_ADMISSION_CACHE.get(client)
            if by_instance is None:
                by_instance = {}
                _SOURCE_ADMISSION_CACHE[client] = by_instance
            by_instance[instance_id] = (head_git_oid, admits)
        except TypeError:
            return


def _path(workspace: Path, file: str) -> Path:
    candidate = Path(file).expanduser()
    if not candidate.is_absolute():
        candidate = workspace / candidate
    resolved = candidate.resolve()
    if not resolved.is_relative_to(workspace) or resolved == workspace:
        raise DocSectionError(
            "path_outside_workspace",
            f"{file} is outside the workspace",
            repair=(
                f"Name a file inside the workspace ({workspace}), or use "
                "--evidence-snapshot PATH[#ANCHOR] (SnapshotEvidence) to snapshot an "
                "external file into CAS"
            ),
        )
    rel_parts = resolved.relative_to(workspace).parts
    cand_rel_parts = (
        candidate.relative_to(workspace).parts if candidate.is_relative_to(workspace) else ()
    )
    if any(part.casefold() in {".cruxible", ".git"} for part in (*cand_rel_parts, *rel_parts)):
        raise DocSectionError(
            "protected_path",
            "Choose a workspace Markdown path outside .cruxible and .git",
        )
    # The reader below opens the agent's path with O_NOFOLLOW, including when
    # the real name check above followed a final symlink.
    if candidate.is_symlink():
        raise DocSectionError("protected_path", "Choose a regular Markdown file, not a symlink.")
    return resolved


def _coordinate(content: bytes) -> WorkingDigestCoordinate:
    return WorkingDigestCoordinate(
        source_content_digest=section_digest(content), source_byte_length=len(content)
    )


def _read(held: HeldRoot | None, workspace: Path, path: Path) -> bytes | None:
    """``path``'s bytes, opened beneath the held workspace descriptor, or None if absent.

    Every parent is walked without following a symbolic link, so a parent
    swapped for one after ``_path`` checked the name is refused, never read.
    """

    if held is None:  # no workspace folder yet: nothing in it to read
        return None
    try:
        return held.read(path.relative_to(workspace).as_posix())
    except FileNotFoundError:
        return None
    except ContainmentError as exc:
        raise DocSectionError(
            "protected_path",
            "Choose a regular file inside the workspace, not one under a symbolic link.",
        ) from exc


def _default_under(document: SectionDocument, op: AppendSection) -> tuple[str, ...]:
    """Where an SDK append that named no parent goes: under a file's one H1.

    A file whose first heading is its only level-1 heading (a title over the
    whole file) takes a named section (``heading=``) under that title, at the
    next depth; any other file, a new one, a section given as text with its
    own heading line, or a heading that is the title itself, appends at the root.
    """

    if op.heading is None or not document.sections:
        return ()
    first = document.sections[0]
    if first.level != 1 or any(item.level == 1 for item in document.sections[1:]):
        return ()
    if first.path[-1] == op.heading:
        return ()
    return first.path


def _scaffold_blank_under(content: bytes | None, *, under: tuple[str, ...], file: str) -> bytes:
    """Initialize missing parent headings on a missing or empty Markdown file.

    Only called when the file does not exist or holds no non-whitespace text;
    any populated document keeps strict heading lookup so misspelled ``under=``
    paths continue to refuse with the file's real headings.
    """

    if len(under) >= 6:
        raise DocSectionError(
            "section_invalid",
            f"{under[-1]!r} is a level-6 heading; Markdown headings go six deep.",
            repair="Append under a shallower section",
        )
    scaffold: bytes | None = None if content is None else b""
    for depth, title in enumerate(under, start=1):
        scaffold = append_section(
            scaffold,
            under=under[: depth - 1],
            text=heading_text(title, "", level=depth),
            file=file,
        ).content
    assert scaffold is not None
    return scaffold


def _apply(
    content: bytes | None, op: DocOp, surface: ReadSurface = "cli"
) -> tuple[SectionEdit, int, int]:
    document = parse_sections(content or b"", file=op.file)
    text = op.text
    if isinstance(op, AppendSection):
        under = op.under
        if surface == "sdk" and "under" not in op.model_fields_set:
            under = _default_under(document, op)
        target_content = content
        if under and (content is None or not content.strip()):
            target_content = _scaffold_blank_under(content, under=under, file=op.file)
            document = parse_sections(target_content, file=op.file)
            start = end = len(content or b"")
        else:
            parent = document.section(under)
            start = end = parent.end if under else len(content or b"")
        if op.heading is not None:
            level = heading_level(document, under=under)
            text = heading_text(op.heading, op.text, level=level)
        result = append_section(target_content, under=under, text=text, file=op.file)
    else:
        if content is None:
            raise DocSectionError(
                "section_not_found",
                "Replace requires an existing file.",
                repair="Append the section instead (op append at the root): it creates the file.",
            )
        if op.heading is not None:
            level = heading_level(document, under=op.section, replaces=True)
            text = heading_text(op.heading, op.text, level=level)
        result = replace_section(
            content, section=op.section, text=text, expect=op.expect, file=op.file
        )
        target = document.section(op.section if result.changed else result.section)
        start, end = target.start, target.end
    overlapping = [
        w
        for w in stamped_projection_windows(content or b"")
        if (start < w.end_byte and end > w.start_byte)
        or (start == end and w.start_byte <= start < w.end_byte)
    ]
    if declares_projection_block(text.encode()) or overlapping:
        raise DocSectionError(
            "projection_edit",
            "A doc write edits prose only; a projection block changes through its backing",
            repair=(
                render_repair(
                    RepairOperation(
                        operation="cruxible.block.repin",
                        arguments={"source_id": op.file, "block_id": overlapping[0].block_id},
                    ),
                    surface=surface,
                )
                if overlapping
                else "write the section without block markers; declare blocks with block repin"
            ),
        )
    return result, start, end


@dataclass
class _File:
    path: Path
    source_id: str
    original: bytes | None
    current: bytes | None
    entry: FileCatalogEntry | None
    ws_root: str = "default"
    rel_path: str = ""
    ops: list[DocOp] = field(default_factory=list)
    edits: list[SectionEdit] = field(default_factory=list)
    record_indices: list[int] = field(default_factory=list)
    citations: dict[tuple[str, ...], bytes] = field(default_factory=dict)
    #: Cited and newly registered into the governed ledger on this write.
    catalogue: bool = False
    #: Whether this write needs to emit a governed WriteSourceRegistration.
    register_in_ledger: bool = False


def _observe_about(
    change: AboutChange,
    *,
    sections: dict[str, tuple[str, tuple[str, ...]]],
    load: Callable[[str], _File],
) -> AboutChange:
    """Observe an about link's section exactly as section evidence observes it.

    A pure unlink of a section that is gone (or a file no longer on disk)
    goes without an observation: the note is named by its source and heading
    path, and unlinking needs no bytes.
    """

    file, section = change.file, change.section
    if change.ref is not None:
        target = sections.get(change.ref)
        if target is None:
            raise DocSectionError("section_ref_unknown", f"No doc operation has id {change.ref!r}.")
        file, section = target
    state = load(file)
    observation = None
    try:
        if state.current is None:
            raise DocSectionError(
                "file_missing", "Read or create the Markdown file before linking it."
            )
        selection = FileSelector(state.path, state.source_id, state.current).section(*section)
        observation = selection.observation()
        state.citations[section] = observation.selected_content
    except ValueError:
        # DocSectionError and the selector's refusals are both ValueErrors.
        if change.subjects:
            raise
    return AboutChange(
        file=state.source_id,
        section=section,
        subjects=change.subjects,
        unlink=change.unlink,
        observation=observation,
    )


def _catalogue_cited(
    request: WriteRequest,
    outcome: WriteOutcome,
    workspace: Path,
    states: Iterable[_File],
    *,
    persist_legacy_catalog: bool = False,
) -> WriteOutcome:
    """Report newly registered workspace sources in ``outcome.catalogued``.

    On revision 76+ instances, writes auto-register workspace sources directly
    into the governed ledger (``sources/<source_id>.json``) via
    ``WriteRequest.sources`` and never mutate ``.cruxible/files.yaml``.
    On pre-revision-76 instances (``persist_legacy_catalog=True``), newly cited
    files are persisted to the local portable ``.cruxible/files.yaml`` catalog
    to preserve pre-0.7.0 behavior without requiring a compiler upgrade.
    """

    cited = [state for state in states if state.catalogue and not state.ops]
    if not cited:
        return outcome
    if outcome.status in ("accepted", "awaiting_approval") and not request.dry_run:
        written = True
    elif outcome.status in ("would_accept", "would_await_approval"):
        written = False
    else:
        return outcome
    if not persist_legacy_catalog:
        catalogued = tuple(
            CataloguedFile(
                file=state.rel_path or state.path.relative_to(workspace).as_posix(),
                name=state.source_id,
                written=written,
            )
            for state in cited
        )
        return outcome.model_copy(update={"catalogued": catalogued})
    entries: list[CataloguedFile] = []
    missed: list[str] = []
    ensured: dict[Path, CatalogEnsured] = {}
    if written:
        # One locked read-modify-write for every cited file, not one per file.
        try:
            results = ensure_catalog_entries(
                workspace, [(state.source_id, state.path) for state in cited]
            )
        except (FileCatalogEditError, OSError) as exc:
            results = tuple(
                CatalogEnsured(
                    state.source_id,
                    state.path,
                    "refused",
                    error=exc
                    if isinstance(exc, FileCatalogEditError)
                    else FileCatalogEditError("catalog_invalid", str(exc)),
                )
                for state in cited
            )
        ensured = {item.path: item for item in results}
    for state in cited:
        relative = state.rel_path or state.path.relative_to(workspace).as_posix()
        added = written
        result = ensured.get(state.path)
        if result is not None and result.status == "path_catalogued":
            added = False
            missed.append(
                f"{relative} is catalogued as {result.catalogued_as} now; re-cite it "
                "to name it that way"
            )
        elif result is not None and result.status == "refused":
            added = False
            taken = result.error is not None and result.error.reason == "entry_exists"
            missed.append(
                f"{state.source_id} is catalogued for another file; catalogue "
                f"{relative} under another name in .cruxible/files.yaml and re-cite it"
                if taken
                else f"add {state.source_id}: {relative} to .cruxible/files.yaml"
            )
        entries.append(CataloguedFile(file=relative, name=state.source_id, written=added))
    update: dict[str, object] = {"catalogued": tuple(entries)}
    if missed:
        update["next"] = "; ".join(filter(None, [outcome.next, *missed]))
    return outcome.model_copy(update=update)


def _observe_snapshot_evidence(
    evidence: SnapshotEvidence,
    *,
    workspace: Path,
    client: Any,
    instance_id: str | None,
    client_factory: Callable[[], tuple[Any, str | None]] | None = None,
    dry_run: bool = False,
    surface: Literal["cli", "mcp", "sdk"] = "cli",
    pending_uploads: dict[str, tuple[bytes, str]] | None = None,
) -> tuple[SnapshotEvidence, WriteSourceRegistration | None]:
    """Upload a local file (inside or outside workspace) to CAS and build its observation.

    If ``evidence.snapshot`` is not an existing file and looks like a registered
    ``source_id`` (no path separator), convert it to a registered-snapshot citation
    so the daemon resolves it directly from CAS without re-uploading.
    """

    if evidence.observation is not None or evidence.snapshot is None:
        return evidence, None
    raw_path, has_hash, inline_anchor = evidence.snapshot.partition("#")
    anchor = inline_anchor if has_hash else evidence.anchor
    candidate = Path(raw_path).expanduser()
    try:
        resolved = (
            candidate.resolve() if candidate.is_absolute() else (workspace / candidate).resolve()
        )
    except OSError:
        resolved = candidate if candidate.is_absolute() else workspace / candidate
    if resolved.is_relative_to(workspace) and any(
        part.casefold() in {".cruxible", ".git"} for part in resolved.relative_to(workspace).parts
    ):
        raise WriteRefusalError(
            "cruxible.doc.protected_path",
            f"Snapshot path {raw_path!r} targets a protected workspace directory.",
            repair_line="Choose a regular file outside .cruxible/ and .git/.",
        )
    try:
        is_resolved_file = resolved.is_file()
    except OSError:
        is_resolved_file = False
    if not is_resolved_file:
        # Check cwd fallback for relative CLI paths when workspace != cwd
        try:
            cwd_candidate = candidate.resolve()
            is_cwd_file = cwd_candidate.is_file()
        except OSError:
            cwd_candidate = candidate
            is_cwd_file = False
        if is_cwd_file:
            resolved = cwd_candidate
        else:
            # If it has no path separator and is a valid source_id (and caller did not
            # request a new explicit slot via --snapshot-id), treat as registered source_id.
            if evidence.source_id is None and "/" not in raw_path and "\\" not in raw_path:
                try:
                    source_path(raw_path)
                except SourceFormatError:
                    pass
                else:
                    return (
                        SnapshotEvidence(
                            source_id=raw_path,
                            anchor=anchor,
                            lines=evidence.lines,
                            section=evidence.section,
                            whole=evidence.whole
                            or (
                                anchor is None
                                and evidence.lines is None
                                and evidence.section is None
                            ),
                            replace=evidence.replace,
                            media_type=evidence.media_type,
                        ),
                        None,
                    )
            raise WriteRefusalError(
                "cruxible.snapshot.file_missing",
                f"No snapshot file at {raw_path!r}.",
                repair_line=(
                    "Pass an existing local file path to --evidence-snapshot / SnapshotEvidence, "
                    "or cite an already-ingested snapshot source_id."
                ),
            )
    from cruxible_client.authoring.source_file import SourceFileError, read_bounded_snapshot_file

    try:
        content = read_bounded_snapshot_file(resolved, max_bytes=SNAPSHOT_SOURCE_MAX_BYTES)
    except SourceFileError as exc:
        raise WriteRefusalError(exc.error_code, str(exc), repair_line=exc.repair_line) from exc
    digest = "sha256:" + hashlib.sha256(content).hexdigest()
    source_id = evidence.source_id or default_snapshot_source_id(resolved.name, body_digest=digest)
    # Validate the selector locally BEFORE uploading bytes to CAS so a refused
    # selector (e.g. binary anchor or missing heading) leaves zero orphaned CAS data.
    try:
        obs = select_snapshot_observation(
            content,
            source_id=source_id,
            anchor=anchor,
            lines=evidence.lines,
            section=evidence.section,
            whole=evidence.whole,
        )
    except SnapshotSelectionError as exc:
        raise WriteRefusalError(exc.code, str(exc), repair_line=exc.repair_line) from exc
    if not dry_run:
        if pending_uploads is not None:
            pending_uploads.setdefault(digest, (content, resolved.name))
        else:
            if (client is None or instance_id is None) and client_factory is not None:
                client, instance_id = client_factory()
            if client is None or instance_id is None or not hasattr(client, "upload_cas_bytes"):
                from cruxible_client.authoring.files import catalog_step

                raise WriteRefusalError(
                    "cruxible.snapshot.upload_unavailable",
                    "Uploading a local snapshot requires an active daemon client connection.",
                    repair_line=(
                        "Connect to the daemon or ingest the snapshot first: "
                        + catalog_step(surface, "ingest", str(resolved))
                    ),
                )
            stored = client.upload_cas_bytes(instance_id, content, filename=resolved.name)
            if stored.digest != digest:
                raise WriteRefusalError(
                    "cruxible.snapshot.digest_mismatch",
                    "Uploaded CAS digest did not match local snapshot bytes.",
                )
    updated = SnapshotEvidence(
        source_id=source_id,
        observation=obs,
        replace=evidence.replace,
        media_type=evidence.media_type,
    )
    reg = WriteSourceRegistration(
        source_id=source_id,
        spec=SnapshotSourceSpec(
            body_digest=digest,
            byte_length=len(content),
            label=resolved.name,
        ),
        media_type=evidence.media_type or media_type_for(resolved),
        replace=evidence.replace,
    )
    return updated, reg


def write_workspace(
    request: WriteRequest,
    *,
    workspace: Path,
    submit: Callable[[WriteRequest], WriteOutcome],
    client: Any = None,
    instance_id: str | None = None,
    client_factory: Callable[[], tuple[Any, str | None]] | None = None,
) -> WriteOutcome:
    """Observe Q, submit without paths, then write Q only after admission.

    A file that moved is rebased once when all target sections and cited own
    bodies still agree. Conflicts after admission report written=false; accepted
    Claims retain their basis and the outcome names the repair.
    """

    def _needs_observation(ev: object) -> bool:
        if isinstance(ev, tuple):
            return any(_needs_observation(item) for item in ev)
        return isinstance(ev, FileEvidence | SectionEvidence | SnapshotEvidence)

    if not request.docs and not any(
        isinstance(c, AboutChange) or _needs_observation(getattr(c, "evidence", None))
        for c in request.changes
    ):
        return submit(request)
    resolved_client: list[tuple[Any, str | None]] = [(client, instance_id)]

    def _get_client() -> tuple[Any, str | None]:
        cur_client, cur_id = resolved_client[0]
        if (cur_client is None or cur_id is None) and client_factory is not None:
            cur_client, cur_id = client_factory()
            resolved_client[0] = (cur_client, cur_id)
        return cur_client, cur_id

    root = workspace.expanduser().resolve()
    known_paths: dict[str, str] = {}
    if not root.is_dir():
        return _write_workspace(
            request,
            workspace=root,
            submit=submit,
            held=None,
            client=client,
            instance_id=instance_id,
            client_factory=_get_client if client_factory is not None else None,
            known_paths=known_paths,
        )
    with HeldRoot(root) as held:
        outcome = _write_workspace(
            request,
            workspace=root,
            submit=submit,
            held=held,
            client=client,
            instance_id=instance_id,
            client_factory=_get_client if client_factory is not None else None,
            known_paths=known_paths,
        )
    cur_client, cur_id = resolved_client[0]
    return _with_file_paths(
        outcome,
        root,
        client=cur_client,
        instance_id=cur_id,
        known_paths=known_paths,
    )


def _with_file_paths(
    outcome: WriteOutcome,
    workspace: Path,
    *,
    client: Any = None,
    instance_id: str | None = None,
    known_paths: Mapping[str, str] | None = None,
) -> WriteOutcome:
    """The outcome, its text naming a note's (or edited section's) file by workspace path.

    Only an outcome naming a file by source name reads the governed registry or catalog.
    """

    if not any(change.file for change in outcome.changes) and all(doc.file for doc in outcome.docs):
        return outcome
    paths: dict[str, str] = dict(catalog_file_paths(workspace))
    if known_paths:
        for source_id, rel_path in known_paths.items():
            paths.setdefault(source_id, rel_path)
    needed_ids = {
        *(change.file for change in outcome.changes if change.file),
        *(doc.source_id for doc in outcome.docs if not doc.file and doc.source_id),
    }
    missing_ids = [sid for sid in needed_ids if sid not in paths]
    if (
        missing_ids
        and client is not None
        and instance_id is not None
        and hasattr(client, "list_sources")
    ):
        try:
            _coord, governed = read_governed_sources(
                client,
                instance_id,
                source_class="workspace",
                include_retired=False,
                need_coordinate=False,
            )
        except Exception:  # noqa: BLE001 - best-effort display paths
            governed = {}
        for source_id, reg in governed.items():
            if isinstance(reg.spec, WorkspaceSourceSpec) and reg.spec.root == "default":
                paths.setdefault(source_id, reg.spec.path)
    return outcome.with_file_paths(paths) if paths else outcome


def _write_workspace(
    request: WriteRequest,
    *,
    workspace: Path,
    submit: Callable[[WriteRequest], WriteOutcome],
    held: HeldRoot | None,
    client: Any = None,
    instance_id: str | None = None,
    client_factory: Callable[[], tuple[Any, str | None]] | None = None,
    known_paths: dict[str, str] | None = None,
) -> WriteOutcome:
    files: dict[Path, _File] = {}
    records: list[tuple[str, _File, DocEditObservation]] = []
    auto_sources: dict[str, WriteSourceRegistration] = {
        item.source_id: item for item in request.sources
    }
    catalog = None
    if any(
        p.is_file() for p in (workspace_path(workspace, "files.yaml"), workspace / "files.yaml")
    ):
        try:
            catalog = workspace_files(workspace)
        except (OSError, ValueError, SourceSelectionError):
            catalog = None

    governed_by_id: dict[str, SourceRegistration | None] = {}
    governed_by_locator: dict[tuple[str, str], SourceRegistration | None] = {}
    loaded_by_source_id: dict[str, _File] = {}
    loaded_by_locator: dict[tuple[str, str], _File] = {}
    client_initialized = False
    admits_governed_sources: bool | None = None
    observed_head_oid: str | None = None
    local_aliases: Mapping[str, Path] = (
        load_local_root_aliases(workspace) if workspace.is_dir() else {"default": workspace}
    )

    def _record_governed(reg: SourceRegistration) -> None:
        if isinstance(reg.spec, WorkspaceSourceSpec):
            governed_by_id[reg.source_id] = reg
            governed_by_locator[(reg.spec.root, reg.spec.path)] = reg
            if known_paths is not None and reg.spec.root == "default":
                known_paths.setdefault(reg.source_id, reg.spec.path)

    def _ensure_client() -> tuple[Any, str | None]:
        nonlocal client_initialized, client, instance_id
        if not client_initialized:
            client_initialized = True
            if (client is None or instance_id is None) and client_factory is not None:
                client, instance_id = client_factory()
        return client, instance_id

    def _admits_governed_sources() -> bool:
        nonlocal admits_governed_sources, observed_head_oid
        if admits_governed_sources is not None:
            return admits_governed_sources
        c, iid = _ensure_client()
        if c is None or iid is None or not hasattr(c, "head"):
            admits_governed_sources = True
            return True
        cached = _cached_source_admission(c, iid, observed_head_oid)
        if cached is not None:
            admits_governed_sources = cached
            return cached
        try:
            head = c.head(iid)
        except Exception:  # noqa: BLE001 - fall back when client does not expose head
            admits_governed_sources = True
            return True
        coord = getattr(head, "coordinate", None)
        digest = getattr(coord, "compiler_digest", None)
        git_oid = getattr(coord, "git_oid", None)
        if isinstance(git_oid, str) and git_oid:
            observed_head_oid = git_oid
        admits = (
            _compiler_admits_governed_sources(digest)
            if isinstance(digest, str) and digest
            else True
        )
        admits_governed_sources = admits
        _store_source_admission(c, iid, observed_head_oid, admits)
        return admits

    def _lookup_source_by_id(candidate_id: str) -> SourceRegistration | None:
        nonlocal admits_governed_sources, observed_head_oid
        if candidate_id in governed_by_id:
            return governed_by_id[candidate_id]
        if admits_governed_sources is False:
            governed_by_id[candidate_id] = None
            return None
        try:
            source_path(candidate_id)
        except SourceFormatError:
            governed_by_id[candidate_id] = None
            return None
        c, iid = _ensure_client()
        found: SourceRegistration | None = None
        if c is not None and iid is not None and hasattr(c, "list_sources"):
            try:
                page = c.list_sources(
                    iid,
                    source_class="workspace",
                    source_id=candidate_id,
                    include_retired=False,
                    limit=1,
                )
            except Exception:  # noqa: BLE001 - fall back when client does not expose list_sources
                page = None
            if page is not None:
                page_oid = getattr(page, "git_oid", None)
                if isinstance(page_oid, str) and page_oid:
                    observed_head_oid = page_oid
                if page.items:
                    admits_governed_sources = True
                    _store_source_admission(c, iid, observed_head_oid, True)
                    reg = SourceRegistration.model_validate(
                        page.items[0].source.model_dump(mode="json")
                    )
                    if reg.source_id == candidate_id and isinstance(reg.spec, WorkspaceSourceSpec):
                        found = reg
                        _record_governed(found)
        governed_by_id[candidate_id] = found
        return found

    def _lookup_source_by_locator(root_name: str, rel_posix: str) -> SourceRegistration | None:
        nonlocal admits_governed_sources, observed_head_oid
        key = (root_name, rel_posix)
        if key in governed_by_locator:
            return governed_by_locator[key]
        if admits_governed_sources is False:
            governed_by_locator[key] = None
            return None
        c, iid = _ensure_client()
        found: SourceRegistration | None = None
        if c is not None and iid is not None and hasattr(c, "list_sources"):
            try:
                page = c.list_sources(
                    iid,
                    source_class="workspace",
                    root=root_name,
                    path=rel_posix,
                    include_retired=False,
                    limit=1,
                )
            except Exception:  # noqa: BLE001 - fall back when client does not expose list_sources
                page = None
            if page is not None:
                page_oid = getattr(page, "git_oid", None)
                if isinstance(page_oid, str) and page_oid:
                    observed_head_oid = page_oid
                if page.items:
                    admits_governed_sources = True
                    _store_source_admission(c, iid, observed_head_oid, True)
                    reg = SourceRegistration.model_validate(
                        page.items[0].source.model_dump(mode="json")
                    )
                    if isinstance(reg.spec, WorkspaceSourceSpec):
                        found = reg
                        _record_governed(found)
        governed_by_locator[key] = found
        return found

    def load(
        file: str, *, name: str | None = None, editing: bool = False, citing: bool = False
    ) -> _File:
        ws_root = "default"
        rel_path = ""
        gov_reg: SourceRegistration | None = None
        # Paths with separators or leading dots cannot be governed source_ids:
        # validate protected/escape rules locally BEFORE ever contacting the daemon.
        prechecked_path: Path | None = None
        if "/" in file or "\\" in file or file.startswith("."):
            prechecked_path = _path(workspace, catalogued_path(workspace, file))
        if prechecked_path is None:
            gov_reg = _lookup_source_by_id(file)
            if gov_reg is None and name is None and file in loaded_by_source_id:
                return loaded_by_source_id[file]
        if gov_reg is not None and isinstance(gov_reg.spec, WorkspaceSourceSpec):
            ws_root = gov_reg.spec.root
            rel_path = gov_reg.spec.path
            if name is None and gov_reg.source_id in loaded_by_source_id:
                return loaded_by_source_id[gov_reg.source_id]
            if name is None and (ws_root, rel_path) in loaded_by_locator:
                return loaded_by_locator[(ws_root, rel_path)]
            resolved_gov = resolve_workspace_source_path(
                workspace, root=ws_root, path=rel_path, aliases=local_aliases
            )
            if resolved_gov is None:
                raise DocSectionError(
                    "root_unmapped",
                    f"Source {file!r} lives in root {ws_root!r}, which is not mapped on this host.",
                    repair=f"Map {ws_root!r} under root_aliases in .cruxible/files.local.yaml.",
                )
            path = resolved_gov
        else:
            # A path or a catalog name, as every citation names a file.
            path = (
                prechecked_path
                if prechecked_path is not None
                else _path(workspace, catalogued_path(workspace, file))
            )
            rel_path = path.relative_to(workspace).as_posix()
            if name is None and ("default", rel_path) in loaded_by_locator:
                return loaded_by_locator[("default", rel_path)]
            gov_reg = _lookup_source_by_locator("default", rel_path)
        if path in files:
            existing_state = files[path]
            loaded_by_source_id[existing_state.source_id] = existing_state
            if existing_state.rel_path:
                loaded_by_locator[(existing_state.ws_root, existing_state.rel_path)] = (
                    existing_state
                )
            return existing_state
        matches = () if catalog is None else catalog.entries_for_path(path)
        if len(matches) > 1 and gov_reg is None:
            raise DocSectionError(
                "catalog_ambiguous", "The file has multiple catalog names; choose one binding."
            )
        entry = matches[0] if matches else None
        if gov_reg is None and entry is None and not editing and not citing:
            raise DocSectionError(
                "file_uncatalogued",
                "Register the file before linking its existing sections.",
                repair=f"Register it first: cruxible source add {shlex.quote(file)}",
            )
        if gov_reg is not None:
            source_id = gov_reg.source_id
            needs_ledger_reg = False
        else:
            source_id = (
                entry.name
                if entry is not None
                else name
                or (
                    default_workspace_source_id(rel_path, root=ws_root)
                    if rel_path
                    else default_catalog_name(workspace, path)
                )
            )
            needs_ledger_reg = _admits_governed_sources()
            if needs_ledger_reg and _lookup_source_by_id(source_id) is not None:
                raise DocSectionError(
                    "catalog_name_exists",
                    f"Another file is already registered as {source_id}.",
                    repair=(
                        f"Register {file} under another name first (cruxible source add "
                        f"NAME {shlex.quote(file)}), then cite it"
                        if citing and not editing
                        else "Choose a distinct name for the new file"
                    ),
                )
            if entry is None and catalog is not None and source_id in catalog._by_name:
                raise DocSectionError(
                    "catalog_name_exists",
                    f"Another file is already catalogued as {source_id}.",
                    repair=(
                        f"Register {file} under another name first (cruxible source add "
                        f"NAME {shlex.quote(file)}), then cite it"
                        if citing and not editing
                        else "Choose a distinct name for the new file"
                    ),
                )
        if any(f.source_id == source_id and f.path != path for f in files.values()):
            raise DocSectionError(
                "catalog_name_exists", "Choose distinct source names for the new files."
            )
        if ws_root == "default" and path.is_relative_to(workspace):
            content = _read(held, workspace, path)
        else:
            content = read_regular_file(path) if path.is_file() else None
        state = _File(
            path,
            source_id,
            content,
            content,
            entry,
            ws_root=ws_root,
            rel_path=rel_path,
        )
        state.catalogue = gov_reg is None and entry is None and not editing
        state.register_in_ledger = needs_ledger_reg
        files[path] = state
        loaded_by_source_id[state.source_id] = state
        if state.rel_path:
            loaded_by_locator[(state.ws_root, state.rel_path)] = state
            if known_paths is not None and state.ws_root == "default":
                known_paths.setdefault(state.source_id, state.rel_path)
        return state

    try:
        observations: list[DocEditObservation] = []
        sections: dict[str, tuple[str, tuple[str, ...]]] = {}
        for op in request.docs:
            if isinstance(op, DocEditObservation):
                raise DocSectionError(
                    "already_observed",
                    "Supply local doc operations to a workspace adapter, not wire observations.",
                )
            state = load(
                op.file, name=op.name if isinstance(op, AppendSection) else None, editing=True
            )
            before = state.current
            result, start, end = _apply(before, op, request.surface)
            if op.id is not None:
                if op.id in sections:
                    raise DocSectionError("section_ref_ambiguous", f"Duplicate doc id {op.id!r}.")
                sections[op.id] = (op.file, result.section)
            observation = DocEditObservation(
                source_id=state.source_id,
                op=op.op,
                section=result.section,
                before_digest=result.before_digest,
                before_content_base64=(
                    base64.b64encode((before or b"")[start:end]).decode()
                    if isinstance(op, ReplaceSection)
                    else None
                ),
                before_section=(op.section if result.changed else result.section)
                if isinstance(op, ReplaceSection)
                else None,
                after_digest=result.after_digest,
                content_base64=base64.b64encode(
                    parse_sections(result.content, file=op.file).subtree(result.section)
                ).decode(),
                before_coordinate=None if before is None else _coordinate(before),
                after_coordinate=_coordinate(result.content),
                start_byte=start,
                end_byte=end,
                source_content_base64=source_content_for_observation(before or b""),
            )
            state.current = result.content
            state.ops.append(op)
            state.edits.append(result)
            observations.append(observation)
            state.record_indices.append(len(records))
            records.append((op.file, state, observation))
        changes: list[Change] = []
        pending_uploads: dict[str, tuple[bytes, str]] = {}

        def _observe_one_evidence(ev: Evidence) -> Evidence:
            if isinstance(ev, SectionEvidence) and ev.ref is not None:
                target = sections.get(ev.ref)
                if target is None:
                    raise DocSectionError(
                        "section_ref_unknown", f"No doc operation has id {ev.ref!r}."
                    )
                ev = SectionEvidence(file=target[0], section=target[1], own_words=ev.own_words)
            # Snapshot evidence: validate locally first; defer CAS uploads until the
            # entire batch passes local checks so a refused change leaves zero CAS bytes.
            if isinstance(ev, SnapshotEvidence):
                updated_snap, snap_reg = _observe_snapshot_evidence(
                    ev,
                    workspace=workspace,
                    client=client,
                    instance_id=instance_id,
                    client_factory=client_factory,
                    dry_run=request.dry_run,
                    surface=request.surface,
                    pending_uploads=pending_uploads,
                )
                if snap_reg is not None and snap_reg.source_id not in auto_sources:
                    auto_sources[snap_reg.source_id] = snap_reg
                return updated_snap
            # A rebind's new text is read here too, so one write re-cites every
            # Claim an edited section drifted (and sees this write's own edits).
            if isinstance(ev, SectionEvidence | FileEvidence):
                cited = ev.file if isinstance(ev, SectionEvidence) else ev.path
                prior_obs = ev.observation
                locked_obs = (
                    prior_obs
                    if prior_obs is not None
                    and isinstance(prior_obs.coordinate, WorkingDigestCoordinate)
                    else None
                )
                state = load(cited, citing=True)
                if state.current is None:
                    if locked_obs is not None:
                        assert isinstance(locked_obs.coordinate, WorkingDigestCoordinate)
                        raise StaleFileSelectionError(
                            path=cited,
                            expected_digest=locked_obs.coordinate.source_content_digest,
                            current_digest=None,
                            reason="file is missing from the workspace at commit time",
                        )
                    raise DocSectionError(
                        "file_missing",
                        f"No file {cited} in the workspace.",
                        repair="Cite a file that exists, by its path from the workspace root",
                    )

                def _assert_locked_unchanged(new_obs: WorkingSelectionObservation) -> None:
                    if locked_obs is None:
                        return
                    assert isinstance(locked_obs.coordinate, WorkingDigestCoordinate)
                    expected_digest = locked_obs.coordinate.source_content_digest
                    actual_digest = (
                        new_obs.coordinate.source_content_digest
                        if isinstance(new_obs.coordinate, WorkingDigestCoordinate)
                        else None
                    )
                    if (
                        new_obs.source_id != locked_obs.source_id
                        or new_obs.coordinate != locked_obs.coordinate
                        or new_obs.selected_bytes_digest != locked_obs.selected_bytes_digest
                        or new_obs.selector != locked_obs.selector
                    ):
                        raise StaleFileSelectionError(
                            path=cited,
                            expected_digest=expected_digest,
                            current_digest=actual_digest,
                            reason=(
                                "selection no longer matches the bytes or source recorded when "
                                "cx.file(...) created it"
                            ),
                        )

                if locked_obs is not None:
                    assert isinstance(locked_obs.coordinate, WorkingDigestCoordinate)
                    actual_file_digest = "sha256:" + hashlib.sha256(state.current).hexdigest()
                    if (
                        actual_file_digest != locked_obs.coordinate.source_content_digest
                        or len(state.current) != locked_obs.coordinate.source_byte_length
                    ):
                        raise StaleFileSelectionError(
                            path=cited,
                            expected_digest=locked_obs.coordinate.source_content_digest,
                            current_digest=actual_file_digest,
                            reason=(
                                "changed before commit (either on disk or by an edit in the "
                                "same transaction)"
                            ),
                        )
                    if locked_obs.source_id and state.source_id != locked_obs.source_id:
                        raise StaleFileSelectionError(
                            path=cited,
                            expected_digest=locked_obs.coordinate.source_content_digest,
                            current_digest=actual_file_digest,
                            reason=(
                                f"resolved to source {state.source_id!r} instead of "
                                f"{locked_obs.source_id!r}"
                            ),
                        )

                selector = FileSelector(state.path, state.source_id, state.current)
                if isinstance(ev, SectionEvidence):
                    selection = selector.section(*ev.section)
                    authored = any(
                        (not edit.section and not ev.section)
                        or bool(edit.section and ev.section[: len(edit.section)] == edit.section)
                        for edit in state.edits
                    )
                    new_obs = selection.observation()
                    _assert_locked_unchanged(new_obs)
                    state.citations[ev.section] = new_obs.selected_content
                    return ev.model_copy(
                        update={
                            "observation": new_obs,
                            "own_words": authored if ev.own_words is None else ev.own_words,
                            "file": state.source_id,
                        }
                    )
                if ev.whole:
                    content = state.current
                    if not content:
                        raise DocSectionError(
                            "file_empty",
                            f"{cited} is empty; a whole-file citation requires at least one byte.",
                            repair="Cite a non-empty workspace file",
                        )
                    if len(content) > FOREIGN_SOURCE_MAX_BYTES:
                        raise DocSectionError(
                            "file_too_large",
                            f"{cited} is {len(content)} bytes, which exceeds the "
                            f"{FOREIGN_SOURCE_MAX_BYTES}-byte workspace citation budget.",
                            repair=(
                                "Cite a line range, anchor, or section, or pass "
                                "snapshot=True for a CAS snapshot"
                            ),
                        )
                    digest = "sha256:" + hashlib.sha256(content).hexdigest()
                    observation = WorkingSelectionObservation(
                        source_id=state.source_id,
                        coordinate=WorkingDigestCoordinate(
                            source_content_digest=digest,
                            source_byte_length=len(content),
                        ),
                        source_content_base64=source_content_for_observation(content),
                        selected_content_base64=base64.b64encode(content).decode("ascii"),
                        selected_bytes_digest=digest,
                        selector=WorkingAnchorWindow(
                            anchor="(whole file)",
                            start_byte=0,
                            end_byte=len(content),
                            observed_occurrence_count=1,
                            whole=True,
                        ),
                    )
                    _assert_locked_unchanged(observation)
                    return ev.model_copy(update={"observation": observation})
                if ev.lines is not None:
                    start, end = ev.lines
                    try:
                        selection = selector.lines(start, end)
                    except SourceAnchorNotUnique as exc:
                        raise DocSectionError(
                            "lines_not_unique",
                            f"{cited}:{start}-{end}: {exc}",
                            repair="Widen the line range until its text occurs once in the file",
                        ) from exc
                    except SourceSelectionError as exc:
                        raise DocSectionError(
                            "lines_invalid", f"{cited}:{start}-{end}: {exc}"
                        ) from exc
                    new_obs = selection.observation()
                    _assert_locked_unchanged(new_obs)
                    return ev.model_copy(update={"observation": new_obs})
                try:
                    selection = selector.anchor(ev.anchor)
                except SourceAnchorNotFound as exc:
                    raise DocSectionError(
                        "anchor_not_found",
                        f"{ev.anchor!r} in {cited}: {exc}",
                        repair="Quote text as the file reads now: copy one line "
                        "(leading indentation may stay)",
                    ) from exc
                except SourceSelectionError as exc:
                    raise DocSectionError(
                        "anchor_not_unique",
                        f"{ev.anchor!r} in {cited}: {exc}",
                        repair="Quote text that occurs exactly once in the file "
                        "(a longer phrase, a whole line, or the line with its "
                        "indentation)",
                    ) from exc
                new_obs = selection.observation()
                _assert_locked_unchanged(new_obs)
                return ev.model_copy(update={"observation": new_obs})
            return ev

        for change in request.changes:
            if isinstance(change, AboutChange):
                changes.append(_observe_about(change, sections=sections, load=load))
                continue
            if isinstance(change, SetChange | AddChange | CreateChange | RebindChange):
                evidence = change.evidence
                if isinstance(evidence, tuple):
                    observed_tuple = tuple(_observe_one_evidence(item) for item in evidence)
                    change = change.model_copy(update={"evidence": observed_tuple})
                elif evidence is not None:
                    observed_item = _observe_one_evidence(evidence)
                    if observed_item is not evidence:
                        change = change.model_copy(update={"evidence": observed_item})
            changes.append(change)
    except StaleFileSelectionError:
        raise
    except (ValueError, OSError) as exc:
        # Each code carries its own repair; a refusal whose message already says
        # what to do (a protected path, an invalid section) carries none.
        raise WriteRefusalError(
            exc.code if isinstance(exc, DocSectionError) else "cruxible.doc.file_unavailable",
            str(exc).rstrip("."),
            repair_line=exc.repair if isinstance(exc, DocSectionError) else None,
        ) from exc

    for state in files.values():
        if state.register_in_ledger and state.source_id not in auto_sources and state.rel_path:
            auto_sources[state.source_id] = WriteSourceRegistration(
                source_id=state.source_id,
                spec=WorkspaceSourceSpec(root=state.ws_root, path=state.rel_path),
                media_type=(
                    state.entry.media_type
                    if state.entry is not None and state.entry.media_type is not None
                    else media_type_for(state.path)
                ),
                document_id=state.entry.document_id if state.entry is not None else None,
            )

    if pending_uploads and not request.dry_run:
        c, iid = _ensure_client()
        if c is None or iid is None or not hasattr(c, "upload_cas_bytes"):
            from cruxible_client.authoring.files import catalog_step

            first_name = next(iter(pending_uploads.values()))[1]
            raise WriteRefusalError(
                "cruxible.snapshot.upload_unavailable",
                "Uploading a local snapshot requires an active daemon client connection.",
                repair_line=(
                    "Connect to the daemon or ingest the snapshot first: "
                    + catalog_step(request.surface, "ingest", first_name)
                ),
            )
        for digest, (content, filename) in pending_uploads.items():
            stored = c.upload_cas_bytes(iid, content, filename=filename)
            if stored.digest != digest:
                raise WriteRefusalError(
                    "cruxible.snapshot.digest_mismatch",
                    "Uploaded CAS digest did not match local snapshot bytes.",
                )

    observed = request.model_copy(
        update={
            "changes": tuple(changes),
            **({"docs": tuple(observations)} if request.docs else {}),
            **({"sources": tuple(auto_sources.values())} if auto_sources else {}),
        }
    )
    outcome = submit(observed)
    accepted_coord = outcome.accepted_coordinate
    if accepted_coord is not None:
        c, iid = _ensure_client()
        if c is not None and iid is not None:
            _store_source_admission(
                c,
                iid,
                accepted_coord.git_oid,
                _compiler_admits_governed_sources(accepted_coord.compiler_digest),
            )
    persist_legacy_catalog = admits_governed_sources is False
    outcome = _catalogue_cited(
        request,
        outcome,
        workspace,
        files.values(),
        persist_legacy_catalog=persist_legacy_catalog,
    )
    if not records:
        return outcome
    outcomes = [
        DocOutcome(
            file=file,
            source_id=state.source_id,
            section=obs.section,
            before_digest=obs.before_digest,
            after_digest=obs.after_digest,
            confirmation=outcome.docs[index].confirmation if index < len(outcome.docs) else None,
        )
        for index, (file, state, obs) in enumerate(records)
    ]
    if request.dry_run or outcome.status not in ("accepted", "awaiting_approval"):
        return outcome.model_copy(update={"docs": tuple(outcomes)})
    confirmations: list[str] = []
    for state in files.values():
        if not state.ops:
            continue
        failure = None
        followup = None
        try:
            applied = [True] * len(state.ops)
            _path(workspace, str(state.path))
            state.path.parent.mkdir(parents=True, exist_ok=True)
            try:
                replace_page_file(
                    state.path, expected=state.original, replacement=state.current or b""
                )
            except PageWriteError:
                rebase_original = moved = _read(held, workspace, state.path)
                for index, (op, previous) in enumerate(zip(state.ops, state.edits, strict=True)):
                    rebased, _, _ = _apply(moved, op, request.surface)
                    applied[index] = rebased.changed
                    if (
                        isinstance(op, ReplaceSection)
                        and rebased.changed
                        and rebased.before_digest != previous.before_digest
                    ):
                        raise DocSectionError(
                            "section_changed",
                            "The target section changed while the write was admitted.",
                        )
                    moved = rebased.content
                assert moved is not None
                for section, selected in state.citations.items():
                    if parse_sections(moved, file=str(state.path)).own_body(section) != selected:
                        raise DocSectionError(
                            "section_changed", "Rebase would change cited section bytes."
                        )
                replace_page_file(state.path, expected=rebase_original, replacement=moved)
            confirmations.extend(
                token
                for index, changed in zip(state.record_indices, applied, strict=True)
                if changed and (token := outcomes[index].confirmation) is not None
            )
            if persist_legacy_catalog and state.entry is None:
                # One locked, idempotent catalog merge after the file is written on
                # pre-revision-76 instances that cannot hold governed sources yet.
                (ensured,) = ensure_catalog_entries(workspace, [(state.source_id, state.path)])
                if ensured.error is not None:
                    raise ensured.error
            elif state.entry is not None and state.entry.is_document:
                followup = (
                    f"cruxible files propose --file {shlex.quote(state.source_id)} "
                    f"--name doc-revision --root {shlex.quote(str(workspace))}"
                )
        except (OSError, ValueError, FileCatalogEditError) as exc:
            failure = WriteRefusal(
                code="cruxible.doc.doc_write_conflict",
                message=str(exc),
                repair=(
                    "Re-read this section, revise or re-cite the retained Claim, "
                    "and retry with its current expect digest"
                ),
            )
        for index in state.record_indices:
            outcomes[index] = outcomes[index].model_copy(
                update={"written": failure is None, "refusal": failure, "next": followup}
            )
    if confirmations:
        confirmed = submit(
            WriteRequest(
                because=request.because,
                doc_confirmations=tuple(confirmations),
                surface=request.surface,
                full_coordinate=request.full_coordinate,
            )
        )
        if confirmed.status != "accepted":
            raise WriteRefusalError(
                "cruxible.doc.history_unconfirmed",
                "The file was written, but some history confirmations were refused",
                repair_line=(
                    confirmed.refusal.repair
                    if confirmed.refusal is not None
                    else (
                        "Inspect each doc_confirmations result, then resend only the "
                        "tokens still unconfirmed: " + ", ".join(confirmations)
                    )
                ),
                outcome=confirmed,
            )
    next_steps = [
        item.refusal.repair if item.refusal else item.next
        for item in outcomes
        if item.refusal or item.next
    ]
    return outcome.model_copy(
        update={
            "docs": tuple(outcomes),
            **(
                {"next": "; ".join(filter(None, [outcome.next, *next_steps]))} if next_steps else {}
            ),
        }
    )
