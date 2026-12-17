"""Deterministic local source selectors for Flow A and Flow B."""

from __future__ import annotations

import base64
import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cached_property, lru_cache
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:  # pragma: no cover - typing only
    from cruxible_client.contracts.write import FileEvidence, SectionEvidence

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
    start_line: int | None = None
    end_line: int | None = None
    content_digest: str | None = None
    track_file_drift: bool = False
    selection_kind: Literal["anchor", "lines", "section", "bytes"] = "anchor"
    workspace: Path | None = None
    citation_validated: bool = True

    @property
    def file_digest(self) -> str:
        """Exact SHA-256 digest of the file bytes recorded at selection time."""
        return self.content_digest or _digest(self.content)

    @property
    def selected_bytes(self) -> bytes:
        """Exact selected byte slice recorded at selection time."""
        return self.content[self.start_byte : self.end_byte]

    def verify_fresh(self) -> None:
        """Refuse if the underlying file changed or disappeared since selection time."""
        if not self.track_file_drift:
            return
        expected = self.file_digest
        shown = self._display_path()
        try:
            current = read_regular_file(self.path)
        except OSError as exc:
            raise StaleFileSelectionError(
                path=shown,
                expected_digest=expected,
                current_digest=None,
                reason=f"could not be read ({exc})",
            ) from exc
        actual = _digest(current)
        if actual != expected:
            raise StaleFileSelectionError(
                path=shown,
                expected_digest=expected,
                current_digest=actual,
            )

    def _display_path(self) -> str:
        if self.workspace is not None:
            ws = self.workspace.expanduser().resolve()
            if self.path.is_relative_to(ws):
                return self.path.relative_to(ws).as_posix()
        return str(self.path)

    def coverage_window(self) -> tuple[int, int]:
        """Verify freshness and return the exact ``(start_byte, end_byte)`` coverage window."""
        self.verify_fresh()
        return self.start_byte, self.end_byte

    def validate_for_citation(self) -> tuple[str, int, int]:
        """Verify freshness and run deferred citation-only checks (nonblank, size, uniqueness)."""
        from cruxible_client.contracts.write import (
            FILE_EVIDENCE_MAX_BYTES,
            FILE_EVIDENCE_MAX_LINES,
        )

        self.verify_fresh()
        if self.citation_validated:
            return self.anchor_text, self.start_byte, self.end_byte

        span = self.content[self.start_byte : self.end_byte]
        if self.selection_kind == "lines":
            assert self.start_line is not None and self.end_line is not None
            start, end = self.start_line, self.end_line
            if end - start + 1 > FILE_EVIDENCE_MAX_LINES:
                raise SourceSelectionError(
                    f"lines {start}-{end}: a line citation takes at most "
                    f"{FILE_EVIDENCE_MAX_LINES} lines; cite its section, or propose the file "
                    "as a governed Document"
                )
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
            encoded = anchor.encode("utf-8")
            size = len(encoded)
            if size > FILE_EVIDENCE_MAX_BYTES:
                raise SourceSelectionError(
                    f"lines {start}-{end} hold {size} bytes; a line citation takes at most "
                    f"{FILE_EVIDENCE_MAX_BYTES}: cite the section, or propose the file as a "
                    "governed Document"
                )
            found = _offsets(self.content, encoded)
            if len(found) > 1:
                total = _line_count(self.content)
                wider = f"{max(1, start - 1)}-{min(total, end + 1)}"
                raise SourceAnchorNotUnique(
                    f"lines {start}-{end} occur {len(found)} times in the file; repair: widen "
                    f"the range (for example {wider}) until the lines occur once"
                )
            offset = found[0]
            return anchor, offset, offset + size

        # selection_kind == "bytes"
        try:
            text = span.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise SourceSelectionError(
                f"bytes {self.start_byte}-{self.end_byte} are not UTF-8 text; "
                "repair: cite a text passage"
            ) from exc
        if not text.strip():
            raise SourceSelectionError(
                f"bytes {self.start_byte}-{self.end_byte} are blank; "
                "repair: cite bytes that hold text"
            )
        anchor = working_anchor(text)
        encoded = anchor.encode("utf-8")
        size = len(encoded)
        if size > FILE_EVIDENCE_MAX_BYTES:
            raise SourceSelectionError(
                f"bytes {self.start_byte}-{self.end_byte} hold {size} bytes; a file citation "
                f"takes at most {FILE_EVIDENCE_MAX_BYTES}: cite the section, or propose the file "
                "as a governed Document"
            )
        found = _offsets(self.content, encoded)
        if len(found) > 1:
            raise SourceAnchorNotUnique(
                f"bytes {self.start_byte}-{self.end_byte} occur {len(found)} times in the file; "
                "repair: widen the selection until the passage occurs once"
            )
        offset = found[0]
        return anchor, offset, offset + size

    def observation(self) -> WorkingSelectionObservation:
        anchor_text, start_byte, end_byte = self.validate_for_citation()
        selected = self.content[start_byte:end_byte]
        selector = WorkingAnchorWindow(
            anchor=anchor_text,
            start_byte=start_byte,
            end_byte=end_byte,
            observed_occurrence_count=1,
        )
        if self.section_path is not None:
            from cruxible_client.contracts.authoring.models import SectionSelector

            offsets = _offsets(self.content, anchor_text.encode("utf-8"))
            chosen = next(
                (i + 1 for i, offset in enumerate(offsets) if start_byte <= offset < end_byte),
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
                source_content_digest=self.file_digest,
                source_byte_length=len(self.content),
            ),
            source_content_base64=source_content_for_observation(self.content),
            selected_content_base64=base64.b64encode(selected).decode("ascii"),
            selected_bytes_digest=_digest(selected),
            selector=selector,
        )

    def to_evidence(self, *, workspace: Path | None = None) -> FileEvidence | SectionEvidence:
        """Convert this validated selection into wire ``FileEvidence`` or ``SectionEvidence``."""
        from cruxible_client.contracts.write import FileEvidence, SectionEvidence

        anchor_text, _start_byte, _end_byte = self.validate_for_citation()
        obs = self.observation()
        ws = workspace or self.workspace
        if ws is not None:
            ws_resolved = ws.expanduser().resolve()
            file_label = (
                self.path.relative_to(ws_resolved).as_posix()
                if self.path.is_relative_to(ws_resolved)
                else str(self.path)
            )
        else:
            file_label = str(self.path)

        if self.section_path is not None:
            return SectionEvidence(
                file=file_label,
                section=self.section_path,
                observation=obs,
            )
        if (
            self.selection_kind == "lines"
            and self.start_line is not None
            and self.end_line is not None
        ):
            return FileEvidence(
                file=file_label,
                lines=(self.start_line, self.end_line),
                observation=obs,
            )
        if self.selection_kind == "bytes" and "\n" in anchor_text:
            line_bounds = _byte_range_to_line_range(self.content, self.start_byte, self.end_byte)
            if line_bounds is not None:
                s_line, e_line = line_bounds
                try:
                    probe = FileSelector(self.path, self.source_id, self.content).lines(
                        s_line, e_line
                    )
                except SourceSelectionError:
                    probe = None
                if probe is not None and probe.anchor_text == anchor_text:
                    return FileEvidence(
                        file=file_label,
                        lines=(s_line, e_line),
                        observation=obs,
                    )
            raise SourceSelectionError(
                f"bytes {self.start_byte}-{self.end_byte} span multiple lines mid-line; "
                "repair: cite whole lines with .lines(start, end) or a section with .section(...)"
            )
        return FileEvidence(
            file=file_label,
            anchor=anchor_text,
            observation=obs,
        )


class StaleFileSelectionError(SourceSelectionError):
    """A previously created file selection no longer matches the file's bytes on disk."""

    code = "cruxible.sdk.stale_file_selection"
    error_code = "cruxible.sdk.stale_file_selection"

    def __init__(
        self,
        *,
        path: str,
        expected_digest: str,
        current_digest: str | None,
        reason: str | None = None,
    ) -> None:
        self.path = path
        self.expected_digest = expected_digest
        self.current_digest = current_digest
        self.repair = (
            f"Reselect the current file with cx.file({path!r}) before running "
            "cx.coverage(...) or citing it."
        )
        detail = (
            reason
            if reason is not None
            else (
                f"changed on disk (selected {expected_digest[:19]}..., "
                f"current {(current_digest or 'missing')[:19]}...)"
            )
        )
        super().__init__(
            f"{self.code}: file selection for {path!r} is stale because the file {detail}. "
            f"Repair: {self.repair}"
        )


def _line_count(content: bytes) -> int:
    if not content:
        return 0
    return content.count(b"\n") + (0 if content.endswith(b"\n") else 1)


def _line_starts(content: bytes, *, up_to_line: int | None = None) -> list[int]:
    starts = [0]
    cursor = content.find(b"\n")
    while cursor >= 0 and (up_to_line is None or len(starts) <= up_to_line):
        starts.append(cursor + 1)
        cursor = content.find(b"\n", cursor + 1)
    return starts


def _byte_range_to_line_range(
    content: bytes, start_byte: int, end_byte: int
) -> tuple[int, int] | None:
    if not content or start_byte < 0 or end_byte <= start_byte or end_byte > len(content):
        return None
    start_line = content.count(b"\n", 0, start_byte) + 1
    end_line = content.count(b"\n", 0, end_byte - 1) + 1
    return start_line, end_line


@dataclass(frozen=True)
class FileSelector:
    path: Path
    source_id: str
    content: bytes
    _workspace: Path | None = None
    _defer_citation_checks: bool = False
    _track_file_drift: bool = False

    @property
    def content_digest(self) -> str:
        """Exact SHA-256 digest of the file bytes read when this selector was opened."""
        return _digest(self.content)

    def _display_path(self) -> str:
        if self._workspace is not None:
            ws = self._workspace.expanduser().resolve()
            if self.path.is_relative_to(ws):
                return self.path.relative_to(ws).as_posix()
        return str(self.path)

    def verify_fresh(self) -> None:
        """Refuse if the underlying file changed or disappeared since ``cx.file(...)`` opened it."""
        if not self._track_file_drift:
            return
        expected = self.content_digest
        shown = self._display_path()
        try:
            current = read_regular_file(self.path)
        except OSError as exc:
            raise StaleFileSelectionError(
                path=shown,
                expected_digest=expected,
                current_digest=None,
                reason=f"could not be read ({exc})",
            ) from exc
        actual = _digest(current)
        if actual != expected:
            raise StaleFileSelectionError(
                path=shown,
                expected_digest=expected,
                current_digest=actual,
            )

    def section(self, *path: str) -> EvidenceSelection:
        """Select a heading and its own body. Next: ``cite=`` or ``cx.coverage(...)``."""
        from cruxible_client.contracts.doc_sections import parse_sections

        self.verify_fresh()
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
            content_digest=self.content_digest,
            track_file_drift=self._track_file_drift,
            selection_kind="section",
            workspace=self._workspace,
            citation_validated=True,
        )

    def bytes(self, start: int, end: int) -> EvidenceSelection:
        """Select exact byte window ``[start, end)`` validated at selection time.

        Usable immediately with ``cx.coverage(...)`` for any valid range; citation-only
        checks (UTF-8, nonblank, size limit, uniqueness) are deferred to ``cite=``.
        """
        self.verify_fresh()
        if (
            isinstance(start, bool)
            or isinstance(end, bool)
            or not isinstance(start, int)
            or not isinstance(end, int)
        ):
            raise SourceSelectionError("byte range start and end must be integers")
        if start < 0 or end <= start or end > len(self.content):
            raise SourceSelectionError(
                f"bytes {start}-{end}: valid range requires 0 <= start < end <= {len(self.content)}"
            )
        return EvidenceSelection(
            path=self.path,
            source_id=self.source_id,
            content=self.content,
            anchor_text="",
            start_byte=start,
            end_byte=end,
            content_digest=self.content_digest,
            track_file_drift=self._track_file_drift,
            selection_kind="bytes",
            workspace=self._workspace,
            citation_validated=False,
        )

    def lines(self, start: int, end: int) -> EvidenceSelection:
        """Select lines START..END (1-indexed, inclusive) by their content.

        When opened through ``cx.file(...)``, validates file existence and line range
        immediately and records the file's exact byte digest so the same selection works
        directly with ``cx.coverage(passage)`` (including repeated or oversized ranges).
        Citation-only checks (nonblank, uniqueness, line/byte size limits) run when the
        selection is used as evidence (``cite=passage`` or ``.observation()``).
        """

        from cruxible_client.contracts.write import (
            FILE_EVIDENCE_MAX_BYTES,
            FILE_EVIDENCE_MAX_LINES,
        )

        self.verify_fresh()
        if (
            isinstance(start, bool)
            or isinstance(end, bool)
            or not isinstance(start, int)
            or not isinstance(end, int)
            or start < 1
            or end < start
        ):
            raise SourceSelectionError(
                f"lines {start}-{end}: lines count from 1 and END must be at least START"
            )
        if not self._defer_citation_checks and end - start + 1 > FILE_EVIDENCE_MAX_LINES:
            raise SourceSelectionError(
                f"lines {start}-{end}: lines count from 1, END is at least START, and a "
                f"line citation takes at most {FILE_EVIDENCE_MAX_LINES} lines"
            )
        starts = _line_starts(self.content, up_to_line=end)
        total = _line_count(self.content)
        if not self.content or end > total:
            raise SourceSelectionError(
                f"lines {start}-{end}: the file has {total} lines; repair: cite lines that exist"
            )
        start_byte = starts[start - 1]
        stop = starts[end] if end < len(starts) else len(self.content)
        if stop <= start_byte:
            raise SourceSelectionError(
                f"lines {start}-{end}: selection covers no bytes; repair: select existing lines"
            )
        if self._defer_citation_checks:
            return EvidenceSelection(
                path=self.path,
                source_id=self.source_id,
                content=self.content,
                anchor_text="",
                start_byte=start_byte,
                end_byte=stop,
                start_line=start,
                end_line=end,
                content_digest=self.content_digest,
                track_file_drift=self._track_file_drift,
                selection_kind="lines",
                workspace=self._workspace,
                citation_validated=False,
            )
        span = self.content[start_byte:stop]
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
            start_line=start,
            end_line=end,
            content_digest=self.content_digest,
            track_file_drift=self._track_file_drift,
            selection_kind="lines",
            workspace=self._workspace,
            citation_validated=True,
        )

    def anchor(self, text: str) -> EvidenceSelection:
        """Select the one occurrence of ``text``; leading indentation is matched as given."""

        self.verify_fresh()
        anchor = working_anchor(text)
        start, end = _unique_window(self.content, anchor)
        return EvidenceSelection(
            path=self.path,
            source_id=self.source_id,
            content=self.content,
            anchor_text=anchor,
            start_byte=start,
            end_byte=end,
            content_digest=self.content_digest,
            track_file_drift=self._track_file_drift,
            selection_kind="anchor",
            workspace=self._workspace,
            citation_validated=True,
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
            self.is_v1_sources_file = (
                isinstance(raw_portable, dict)
                and raw_portable.get("format") == "cruxible-sources-v1"
            )
            if self.is_v1_sources_file:
                from cruxible_client.authoring.source_file import source_file_to_file_catalog

                self.catalog = source_file_to_file_catalog(portable_paths[0], local=local)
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
            if any(
                part.casefold() in {".git", ".cruxible"}
                for part in resolved.relative_to(alias_root).parts
            ):
                raise SourceSelectionError(
                    f"catalog entry {label!r} resolves into a protected directory"
                )
            return resolved
        locator = Path(entry.locator)
        path = locator if locator.is_absolute() else self.workspace / locator
        resolved = path.expanduser().resolve()
        if not locator.is_absolute() and not resolved.is_relative_to(self.workspace):
            raise SourceSelectionError(f"catalog entry {label!r} escapes the workspace")
        if resolved.is_relative_to(self.workspace) and any(
            part.casefold() in {".git", ".cruxible"}
            for part in resolved.relative_to(self.workspace).parts
        ):
            raise SourceSelectionError(
                f"catalog entry {label!r} resolves into a protected directory"
            )
        return resolved

    def locate(self, requested: str | Path) -> Path:
        """A workspace file named by its path or by its catalog name, resolved.

        An existing path wins; otherwise a catalog name maps to its file;
        otherwise ``requested`` is read as a path (which the caller then finds
        missing or uncatalogued). The one rule every citation follows.
        """

        requested_text = str(requested)
        path = Path(requested).expanduser()
        candidate = path if path.is_absolute() else self.workspace / path
        try:
            resolved = candidate.resolve()
            exists = resolved.exists()
        except OSError:
            resolved = candidate
            exists = False
        if not exists and requested_text in self._by_name:
            return self._resolved_path(self._by_name[requested_text])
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
        try:
            resolved = (
                (path if path.is_absolute() else self.workspace / path).expanduser().resolve()
            )
        except OSError:
            known = ", ".join(entry.name for entry in self.file_entries) or "none"
            raise SourceSelectionError(
                f"{text!r} is neither a catalogued file name nor the path of one catalogued "
                f"file (0 catalogued files locate it; catalogued files: {known})"
            ) from None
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
    try:
        exists_in_workspace = (root / path).exists()
    except OSError:
        exists_in_workspace = False
    if path.is_absolute() or exists_in_workspace:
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


def verify_request_selection_observations(
    request: Any,
    *,
    workspace: Path,
    client: Any = None,
    instance_id: str | None = None,
) -> None:
    """Verify pre-attached selection observations still match disk bytes before write commit.

    Catches file drift occurring between staging ``tx.put(..., cite=passage)`` /
    ``tx.update(..., cite=passage)`` and ``tx.commit()`` without silently retargeting.
    """
    from cruxible_client.contracts.write import FileEvidence, SectionEvidence

    root = workspace.expanduser().resolve()
    resolved_sources: Mapping[str, tuple[str, Path]] | None = None

    def _locate(cited: str, source_id: str) -> Path:
        nonlocal resolved_sources
        mapped = catalogued_path(root, cited)
        candidate = Path(mapped).expanduser()
        located = candidate.resolve() if candidate.is_absolute() else (root / candidate).resolve()
        if located.is_file():
            return located
        if resolved_sources is None:
            from cruxible_client.authoring.source_file import resolve_workspace_sources

            resolved_sources = resolve_workspace_sources(
                root, client=client, instance_id=instance_id
            )
        if source_id in resolved_sources:
            return resolved_sources[source_id][1]
        return located

    for change in getattr(request, "changes", ()):
        ev_field = getattr(change, "evidence", None)
        if ev_field is None:
            continue
        items = ev_field if isinstance(ev_field, tuple) else (ev_field,)
        for ev in items:
            if not isinstance(ev, (FileEvidence, SectionEvidence)):
                continue
            obs = ev.observation
            if obs is None or not isinstance(obs.coordinate, WorkingDigestCoordinate):
                continue
            cited = ev.file if isinstance(ev, SectionEvidence) else ev.path
            expected_digest = obs.coordinate.source_content_digest
            located = _locate(cited, obs.source_id)
            shown = located.relative_to(root).as_posix() if located.is_relative_to(root) else cited
            try:
                current = read_regular_file(located)
            except OSError as exc:
                raise StaleFileSelectionError(
                    path=shown,
                    expected_digest=expected_digest,
                    current_digest=None,
                    reason=f"could not be read ({exc})",
                ) from exc
            actual_digest = _digest(current)
            if actual_digest != expected_digest:
                raise StaleFileSelectionError(
                    path=shown,
                    expected_digest=expected_digest,
                    current_digest=actual_digest,
                )


def verify_observed_locked_selections(
    original_request: Any,
    observed_request: Any,
    *,
    workspace: Path,
    client: Any = None,
    instance_id: str | None = None,
) -> None:
    """Verify final staged observations against both originally locked selections and live disk.

    Runs immediately before submission (and before any workspace-observation retry) so a
    file mutation between preflight and ``client.write(...)`` can never silently retarget
    a locked selection's source identity, digest, or excerpt bytes.
    """
    from cruxible_client.contracts.write import FileEvidence, SectionEvidence

    orig_changes = tuple(getattr(original_request, "changes", ()))
    obs_changes = tuple(getattr(observed_request, "changes", ()))
    has_locked = False

    for change_idx, orig_change in enumerate(orig_changes):
        orig_ev = getattr(orig_change, "evidence", None)
        if orig_ev is None:
            continue
        orig_items = orig_ev if isinstance(orig_ev, tuple) else (orig_ev,)
        obs_change = obs_changes[change_idx] if change_idx < len(obs_changes) else None
        obs_ev = getattr(obs_change, "evidence", None) if obs_change is not None else None
        obs_items = obs_ev if isinstance(obs_ev, tuple) else (() if obs_ev is None else (obs_ev,))
        for ev_idx, ev in enumerate(orig_items):
            if not isinstance(ev, (FileEvidence, SectionEvidence)):
                continue
            prior_obs = ev.observation
            if prior_obs is None or not isinstance(prior_obs.coordinate, WorkingDigestCoordinate):
                continue
            has_locked = True
            cited = ev.file if isinstance(ev, SectionEvidence) else ev.path
            expected_digest = prior_obs.coordinate.source_content_digest
            final_ev = obs_items[ev_idx] if ev_idx < len(obs_items) else None
            final_obs = getattr(final_ev, "observation", None) if final_ev is not None else None
            if (
                final_obs is None
                or final_obs.source_id != prior_obs.source_id
                or final_obs.coordinate != prior_obs.coordinate
                or final_obs.selected_bytes_digest != prior_obs.selected_bytes_digest
                or final_obs.selector != prior_obs.selector
                or final_obs.selected_content_base64 != prior_obs.selected_content_base64
            ):
                actual_digest = (
                    final_obs.coordinate.source_content_digest
                    if final_obs is not None
                    and isinstance(final_obs.coordinate, WorkingDigestCoordinate)
                    else None
                )
                raise StaleFileSelectionError(
                    path=cited,
                    expected_digest=expected_digest,
                    current_digest=actual_digest,
                    reason=(
                        "staged citation observation changed before submission; refusing silent "
                        "retargeting"
                    ),
                )

    if has_locked:
        verify_request_selection_observations(
            original_request,
            workspace=workspace,
            client=client,
            instance_id=instance_id,
        )


__all__ = [
    "EvidenceSelection",
    "FileSelector",
    "StaleFileSelectionError",
    "WorkspaceFiles",
    "catalog_file_paths",
    "catalogued_path",
    "verify_observed_locked_selections",
    "verify_request_selection_observations",
]
