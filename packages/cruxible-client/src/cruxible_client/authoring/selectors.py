"""Deterministic local source selectors for Flow A and Flow B."""

from __future__ import annotations

import base64
import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cached_property, lru_cache
from pathlib import Path
from types import MappingProxyType

import yaml
from pydantic import ValidationError

from cruxible_client._error_base import CoreError
from cruxible_client._safe_files import read_regular_file
from cruxible_client.authoring.sdk_types import (
    SourceAnchorNotFound,
    SourceAnchorNotUnique,
    SourceSelectionError,
)
from cruxible_client.contracts.authoring.models import (
    WorkingAnchorWindow,
    WorkingDigestCoordinate,
    WorkingSelectionObservation,
)
from cruxible_client.contracts.declared_blocks import stamped_projection_windows
from cruxible_client.contracts.file_catalog import (
    FileCatalog,
    FileCatalogEntry,
    FileCatalogEntryAny,
    ProcedureProjectionCatalogEntry,
    merge_file_catalogs,
    refuse_legacy_file_catalogs,
)
from cruxible_client.contracts.workspace_layout import workspace_path


def _digest(content: bytes) -> str:
    return "sha256:" + hashlib.sha256(content).hexdigest()


def _validation_path(location: tuple[str | int, ...]) -> str:
    path = "$"
    for item in location:
        if isinstance(item, str) and item.startswith("function-after["):
            continue
        path += f"[{item}]" if isinstance(item, int) else f".{item}"
    return path


def _format_catalog_validation(error: ValidationError) -> str:
    rendered = []
    for item in error.errors(include_url=False, include_context=False, include_input=False):
        rendered.append(f"{_validation_path(item['loc'])}: {item['msg']}")
    return "; ".join(rendered)


def _offsets(content: bytes, needle: bytes) -> tuple[int, ...]:
    if not needle:
        raise SourceSelectionError("an anchor must not be empty")
    found: list[int] = []
    cursor = 0
    while cursor <= len(content) - len(needle):
        offset = content.find(needle, cursor)
        if offset < 0:
            break
        found.append(offset)
        cursor = offset + 1
    return tuple(found)


def working_anchor(text: str) -> str:
    """An anchor as it is searched for and kept: leading indentation stays.

    A quoted code line keeps its indentation, so two equal lines at different
    nesting depths stay apart. A trailing line break (LF or CRLF) or trailing
    spaces, and a leading line break, are dropped; a blank anchor refuses.
    """

    anchor = text.rstrip().lstrip("\r\n")
    if not anchor.strip():
        raise SourceSelectionError(
            "an anchor must not be blank; repair: quote text of the file after the #"
        )
    return anchor


def _unique_window(content: bytes, anchor: str) -> tuple[int, int]:
    encoded = anchor.encode("utf-8")
    found = _offsets(content, encoded)
    if not found:
        raise SourceAnchorNotFound(
            f"anchor {anchor!r} does not occur in the file; repair: copy one line of the "
            "file as it reads now (after the #) as the anchor"
        )
    if len(found) > 1:
        raise SourceAnchorNotUnique(
            f"anchor {anchor!r} occurs {len(found)} times (byte offsets {list(found)}); "
            "repair: quote more of the line, so the anchor occurs once"
        )
    return found[0], found[0] + len(encoded)


def source_content_for_observation(content: bytes) -> str | None:
    """The whole source, base64, when it declares a projection block; else nothing.

    A citation into a page that carries stamped blocks has to be proved outside
    every window by the daemon, not just by this client, and the daemon holds
    only the selected bytes. Sending the page lets it read the windows itself:
    the capture is the manifest. A page with no stamped block sends nothing, so
    the common citation costs what it always did.
    """

    if not stamped_projection_windows(content):
        return None
    return base64.b64encode(content).decode("ascii")


@dataclass(frozen=True)
class EvidenceSelection:
    path: Path
    source_id: str
    content: bytes
    anchor_text: str
    start_byte: int
    end_byte: int
    section_path: tuple[str, ...] | None = None

    def observation(self) -> WorkingSelectionObservation:
        selected = self.content[self.start_byte : self.end_byte]
        selector = WorkingAnchorWindow(
            anchor=self.anchor_text,
            start_byte=self.start_byte,
            end_byte=self.end_byte,
            observed_occurrence_count=1,
        )
        if self.section_path is not None:
            from cruxible_client.contracts.authoring.models import SectionSelector

            offsets = _offsets(self.content, self.anchor_text.encode("utf-8"))
            chosen = next(
                (
                    i + 1
                    for i, offset in enumerate(offsets)
                    if self.start_byte <= offset < self.end_byte
                ),
                None,
            )
            selector = selector.model_copy(
                update={
                    "section": SectionSelector(path=self.section_path),
                    "observed_occurrence_count": len(offsets),
                    "selected_occurrence": chosen if len(offsets) > 1 else None,
                }
            )
        return WorkingSelectionObservation(
            source_id=self.source_id,
            coordinate=WorkingDigestCoordinate(
                source_content_digest=_digest(self.content),
                source_byte_length=len(self.content),
            ),
            source_content_base64=source_content_for_observation(self.content),
            selected_content_base64=base64.b64encode(selected).decode("ascii"),
            selected_bytes_digest=_digest(selected),
            selector=selector,
        )


@dataclass(frozen=True)
class FileSelector:
    path: Path
    source_id: str
    content: bytes

    def section(self, *path: str) -> EvidenceSelection:
        """Select a heading and its own body. Next: supported_by= on a Claim."""
        from cruxible_client.contracts.doc_sections import parse_sections

        document = parse_sections(self.content, file=str(self.path))
        selected = document.section(path)
        body = document.own_body(path)
        if not body:
            raise SourceSelectionError("the selected preamble is empty; cite a nonempty section")
        anchor = body.splitlines()[0].decode("utf-8").strip()
        if not anchor:
            anchor = body.decode("utf-8").strip()
        return EvidenceSelection(
            self.path,
            self.source_id,
            self.content,
            anchor,
            selected.start,
            selected.own_end,
            path,
        )

    def lines(self, start: int, end: int) -> EvidenceSelection:
        """Select lines START..END (1-indexed, inclusive) by their content.

        The lines' text (leading blank lines and trailing whitespace dropped, as
        a quoted anchor drops them) must occur exactly once in the file: the
        citation is anchored on those bytes, so an edit elsewhere never drifts
        it and an edit inside it does. Past ``FILE_EVIDENCE_MAX_BYTES`` the
        passage refuses: cite its section, or propose the file as a Document.
        """

        from cruxible_client.contracts.write import (
            FILE_EVIDENCE_MAX_BYTES,
            FILE_EVIDENCE_MAX_LINES,
        )

        if start < 1 or end < start or end - start + 1 > FILE_EVIDENCE_MAX_LINES:
            raise SourceSelectionError(
                f"lines {start}-{end}: lines count from 1, END is at least START, and a "
                f"line citation takes at most {FILE_EVIDENCE_MAX_LINES} lines"
            )
        starts = [0]
        cursor = self.content.find(b"\n")
        while cursor >= 0 and len(starts) <= end:
            starts.append(cursor + 1)
            cursor = self.content.find(b"\n", cursor + 1)
        total = self.content.count(b"\n") + (0 if self.content.endswith(b"\n") else 1)
        if not self.content or end > total:
            raise SourceSelectionError(
                f"lines {start}-{end}: the file has {total if self.content else 0} lines; "
                "repair: cite lines that exist"
            )
        stop = starts[end] if end < len(starts) else len(self.content)
        span = self.content[starts[start - 1] : stop]
        try:
            text = span.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise SourceSelectionError(
                f"lines {start}-{end} are not UTF-8 text; repair: cite a text passage"
            ) from exc
        if not text.strip():
            raise SourceSelectionError(
                f"lines {start}-{end} are blank; repair: cite lines that hold text"
            )
        anchor = working_anchor(text)
        size = len(anchor.encode("utf-8"))
        if size > FILE_EVIDENCE_MAX_BYTES:
            raise SourceSelectionError(
                f"lines {start}-{end} hold {size} bytes; a line citation takes at most "
                f"{FILE_EVIDENCE_MAX_BYTES}: cite the section, or propose the file as a "
                "governed Document"
            )
        found = _offsets(self.content, anchor.encode("utf-8"))
        if len(found) > 1:
            wider = f"{max(1, start - 1)}-{min(total, end + 1)}"
            raise SourceAnchorNotUnique(
                f"lines {start}-{end} occur {len(found)} times in the file; repair: widen "
                f"the range (for example {wider}) until the lines occur once"
            )
        offset = found[0]
        return EvidenceSelection(
            path=self.path,
            source_id=self.source_id,
            content=self.content,
            anchor_text=anchor,
            start_byte=offset,
            end_byte=offset + len(anchor.encode("utf-8")),
        )

    def anchor(self, text: str) -> EvidenceSelection:
        """Select the one occurrence of ``text``; leading indentation is matched as given."""

        anchor = working_anchor(text)
        start, end = _unique_window(self.content, anchor)
        return EvidenceSelection(
            path=self.path,
            source_id=self.source_id,
            content=self.content,
            anchor_text=anchor,
            start_byte=start,
            end_byte=end,
        )


@lru_cache(maxsize=32)
def _cached_workspace_files(workspace: Path, signature: tuple[object, ...]) -> WorkspaceFiles:
    return WorkspaceFiles(workspace)


def workspace_files(workspace: Path) -> WorkspaceFiles:
    """Parse/index a catalog once per revision; validity costs three stats, not a fold."""
    root = workspace.expanduser().resolve()
    signature: list[object] = []
    for path in (
        workspace_path(root, "files.yaml"),
        root / "files.yaml",
        workspace_path(root, "files.local.yaml"),
    ):
        try:
            stat = path.stat()
            signature.append((stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns))
        except FileNotFoundError:
            signature.append(None)
    return _cached_workspace_files(root, tuple(signature))


class WorkspaceFiles:
    def __init__(self, workspace: Path) -> None:
        self.workspace = workspace.expanduser().resolve()
        refuse_legacy_file_catalogs(self.workspace)
        portable_paths = tuple(
            path
            for path in (
                workspace_path(self.workspace, "files.yaml"),
                self.workspace / "files.yaml",
            )
            if path.is_file()
        )
        if len(portable_paths) != 1:
            raise SourceSelectionError(
                "workspace must contain exactly one .cruxible/files.yaml or files.yaml"
            )
        self._root_aliases: dict[str, Path] = {}
        try:
            raw_portable = yaml.safe_load(read_regular_file(portable_paths[0]))
            local_path = workspace_path(self.workspace, "files.local.yaml")
            local: FileCatalog | None = None
            if local_path.is_file():
                raw_local = yaml.safe_load(read_regular_file(local_path))
                if (
                    isinstance(raw_local, dict)
                    and "root_aliases" in raw_local
                    and "catalog_kind" not in raw_local
                ):
                    from cruxible_client.authoring.source_file import load_local_root_aliases

                    self._root_aliases = load_local_root_aliases(self.workspace)
                else:
                    local = FileCatalog.model_validate(raw_local)
            if (
                isinstance(raw_portable, dict)
                and raw_portable.get("format") == "cruxible-sources-v1"
            ):
                from cruxible_client.authoring.source_file import load_source_file_full
                from cruxible_client.contracts.sources import WorkspaceSourceSpec

                entries: list[FileCatalogEntryAny] = []
                parsed = load_source_file_full(portable_paths[0])
                for sid, item in parsed.entries.items():
                    if not item.retired and isinstance(item.spec, WorkspaceSourceSpec):
                        if item.has_document_declaration:
                            entries.append(
                                FileCatalogEntry(
                                    name=sid,
                                    locator=item.spec.path,
                                    root_alias=(
                                        None if item.spec.root == "default" else item.spec.root
                                    ),
                                    document_id=item.document_id,
                                    document_kind=item.document_kind,
                                    title=item.title,
                                    media_type=item.media_type,
                                    governance_scope=item.governance_scope,
                                    compiler_profile=item.compiler_profile or "document-v1",
                                    required_tier=item.required_tier or "graph_write",
                                    public_uri=item.public_uri,
                                    links=item.links,
                                )
                            )
                        else:
                            entries.append(
                                FileCatalogEntry(
                                    name=sid,
                                    locator=item.spec.path,
                                    root_alias=(
                                        None if item.spec.root == "default" else item.spec.root
                                    ),
                                )
                            )
                entries.extend(parsed.procedure_projections)
                portable = FileCatalog(catalog_kind="portable", entries=tuple(entries))
            else:
                portable = FileCatalog.model_validate(raw_portable)
            self.catalog = merge_file_catalogs(portable, local)
        except ValidationError as exc:
            raise SourceSelectionError(
                f"file catalog is invalid: {_format_catalog_validation(exc)}"
            ) from exc
        except (OSError, ValueError, yaml.YAMLError, CoreError) as exc:
            raise SourceSelectionError(f"file catalog is invalid: {exc}") from exc
        self._file_entries = tuple(
            entry for entry in self.catalog.entries if isinstance(entry, FileCatalogEntry)
        )
        self._by_name = {entry.name: entry for entry in self._file_entries}
        self._by_path: dict[Path, list[FileCatalogEntry]] = {}
        for entry in self.file_entries:
            if entry.root_alias is None or entry.root_alias in self._root_aliases:
                try:
                    resolved = self._resolved_path(entry)
                except SourceSelectionError:
                    # Inventory callers report/refuse an invalid entry on its
                    # own; it must not abort unrelated catalogued sources.
                    continue
                self._by_path.setdefault(resolved, []).append(entry)

    def entries_for_path(self, path: Path) -> tuple[FileCatalogEntry, ...]:
        resolved = path.resolve()
        matches = []
        for entry in self._by_path.get(resolved, ()):
            try:
                if self._resolved_path(entry) == resolved:
                    matches.append(entry)
            except SourceSelectionError:
                continue
        return tuple(matches)

    @property
    def file_entries(self) -> tuple[FileCatalogEntry, ...]:
        return self._file_entries

    @property
    def procedure_projection_entries(self) -> tuple[ProcedureProjectionCatalogEntry, ...]:
        return tuple(
            entry
            for entry in self.catalog.entries
            if isinstance(entry, ProcedureProjectionCatalogEntry)
        )

    def _resolved_path(self, entry: FileCatalogEntryAny) -> Path:
        label = (
            entry.name
            if isinstance(entry, FileCatalogEntry)
            else entry.procedure_identity.qualified
        )
        if entry.root_alias is not None:
            alias_root = self._root_aliases.get(entry.root_alias)
            if alias_root is None:
                raise SourceSelectionError(
                    f"catalog entry {label!r} uses root_alias; "
                    "S1 requires a merged absolute overlay"
                )
            resolved = (alias_root / entry.locator).expanduser().resolve()
            if not resolved.is_relative_to(alias_root):
                raise SourceSelectionError(
                    f"catalog entry {label!r} escapes root {entry.root_alias!r}"
                )
            return resolved
        locator = Path(entry.locator)
        path = locator if locator.is_absolute() else self.workspace / locator
        resolved = path.expanduser().resolve()
        if not locator.is_absolute() and not resolved.is_relative_to(self.workspace):
            raise SourceSelectionError(f"catalog entry {label!r} escapes the workspace")
        return resolved

    def locate(self, requested: str | Path) -> Path:
        """A workspace file named by its path or by its catalog name, resolved.

        An existing path wins; otherwise a catalog name maps to its file;
        otherwise ``requested`` is read as a path (which the caller then finds
        missing or uncatalogued). The one rule every citation follows.
        """

        path = Path(requested).expanduser()
        resolved = (path if path.is_absolute() else self.workspace / path).resolve()
        if not resolved.exists() and str(requested) in self._by_name:
            return self._resolved_path(self._by_name[str(requested)])
        return resolved

    def select(self, requested: str | Path) -> FileSelector:
        """A catalogued file to cite, by its path or its catalog name."""

        resolved = self.locate(requested)
        matches = self.entries_for_path(resolved)
        if not matches:
            # F8: a write citing the file registers it itself; a selection does not.
            raise SourceSelectionError(
                f"path {requested!s} is not in the workspace file catalog, and a selection "
                "reads only catalogued files; cite it in a write instead "
                '(evidence=FileEvidence(file="PATH#ANCHOR")), which registers it, or '
                "register it first: cruxible source add PATH"
            )
        if len(matches) != 1:
            raise SourceSelectionError(
                f"path {requested!s} maps to {len(matches)} catalogued files; exactly one required"
            )
        try:
            content = read_regular_file(resolved)
        except OSError as exc:
            raise SourceSelectionError(f"could not read {requested!s}: {exc}") from exc
        return FileSelector(path=resolved, source_id=matches[0].name, content=content)

    def entry_for_file(self, file: str) -> FileCatalogEntry:
        """The one catalog entry named ``file``, or a refusal naming the known ones."""

        matches = () if file not in self._by_name else (self._by_name[file],)
        if len(matches) != 1:
            known = ", ".join(entry.name for entry in self.file_entries) or "none"
            raise SourceSelectionError(
                f"catalogued file {file!r} maps to {len(matches)} local files "
                f"(catalogued files: {known})"
            )
        return matches[0]

    def path_for_file(self, file: str) -> Path:
        return self._resolved_path(self.entry_for_file(file))

    def file_name(self, file: str | Path) -> str:
        """The catalog name of ``file``: a catalog name, or the page's path.

        People read and type workspace paths; the catalog name is the handle a
        block's stamp records. A name in the catalog wins; otherwise ``file``
        is a path (relative to the workspace, or absolute) that exactly one
        catalogued file locates. A dict lookup, then at most one path lookup.
        """

        text = str(file)
        if text in self._by_name:
            return text
        path = Path(text)
        resolved = (path if path.is_absolute() else self.workspace / path).expanduser().resolve()
        matches = self.entries_for_path(resolved)
        if len(matches) == 1:
            return matches[0].name
        known = ", ".join(entry.name for entry in self.file_entries) or "none"
        raise SourceSelectionError(
            f"{text!r} is neither a catalogued file name nor the path of one catalogued "
            f"file ({len(matches)} catalogued files locate it; catalogued files: {known})"
        )

    def coverage_bindings(self) -> dict[str, str]:
        """Each catalogued workspace file, relative to the workspace, to its source.

        The catalog is the one path-to-source mapping, so coverage reads it as its
        bindings (``external:<name>``, the identity file evidence is cited under).
        Entries outside the workspace or with a root alias are not workspace
        files and bind nothing.
        """

        bindings: dict[str, str] = {}
        for entry in self.file_entries:
            if entry.root_alias is not None or Path(entry.locator).is_absolute():
                continue
            path = self._resolved_path(entry)
            bindings[path.relative_to(self.workspace).as_posix()] = f"external:{entry.name}"
        return bindings

    @cached_property
    def display_paths(self) -> Mapping[str, str]:
        """Each catalogued file's name to its path, as text shows a file citation.

        A workspace file reads relative to the workspace, one outside it
        absolute. An entry with a root alias or an invalid locator maps to
        nothing, so its name is shown. Built once per catalog revision (this
        object is cached on the catalog files' stats), never per citation.
        """

        paths: dict[str, str] = {}
        for entry in self.file_entries:
            try:
                path = self._resolved_path(entry)
            except SourceSelectionError:
                continue
            paths[entry.name] = (
                path.relative_to(self.workspace).as_posix()
                if path.is_relative_to(self.workspace)
                else str(path)
            )
        return MappingProxyType(paths)

    def path_for_procedure(self, procedure_identity: str) -> Path:
        matches = tuple(
            entry
            for entry in self.procedure_projection_entries
            if entry.procedure_identity.qualified == procedure_identity
        )
        if len(matches) != 1:
            raise SourceSelectionError(
                f"Procedure {procedure_identity!r} maps to {len(matches)} local projections"
            )
        return self._resolved_path(matches[0])


def catalogued_path(workspace: Path, file: str) -> str:
    """A workspace file named by its path or by its catalog name, as a path to read.

    Every citation (``--evidence-file NAME#ANCHOR``, ``--section NAME#Heading``,
    a write's evidence or doc op, an attestation, ``link``) resolves through
    this one rule: an existing path wins; otherwise a registered source or catalog
    name maps to the file it locates (relative to the workspace when inside it);
    otherwise ``file`` comes back unchanged, for the caller to refuse as a path.
    """

    path = Path(file).expanduser()
    root = workspace.expanduser().resolve()
    if path.is_absolute() or (root / path).exists():
        return file
    try:
        from cruxible_client.authoring.source_file import load_local_workspace_sources

        local_sources = load_local_workspace_sources(root)
        if file in local_sources:
            shown, _located = local_sources[file]
            return shown
    except (ValueError, OSError, CoreError):
        pass
    if not any(
        item.is_file() for item in (workspace_path(root, "files.yaml"), root / "files.yaml")
    ):
        return file
    try:
        files = workspace_files(root)
        if file not in files._by_name:
            return file
        located = files.path_for_file(file)
    except (ValueError, OSError, CoreError):
        return file
    return located.relative_to(root).as_posix() if located.is_relative_to(root) else str(located)


def catalog_file_paths(workspace: Path | None) -> Mapping[str, str]:
    """The workspace catalog's file names to their current paths, for text.

    A file citation is stored under the catalog name (its identity survives a
    move); a person reads the path the catalog maps that name to now. Empty
    when there is no workspace, no catalog, or a catalog that cannot be read:
    text then shows each name as stored. Never raises.
    """

    if workspace is None:
        return MappingProxyType({})
    root = workspace.expanduser().resolve()
    paths: dict[str, str] = {}
    try:
        from cruxible_client.authoring.source_file import load_local_workspace_sources

        for sid, (shown, _located) in load_local_workspace_sources(root).items():
            paths[sid] = shown
    except (OSError, ValueError, CoreError):
        pass
    try:
        for sid, shown in workspace_files(root).display_paths.items():
            paths.setdefault(sid, shown)
    except (OSError, ValueError, CoreError):
        pass
    return MappingProxyType(paths)


__all__ = [
    "EvidenceSelection",
    "FileSelector",
    "WorkspaceFiles",
    "catalog_file_paths",
    "catalogued_path",
]
