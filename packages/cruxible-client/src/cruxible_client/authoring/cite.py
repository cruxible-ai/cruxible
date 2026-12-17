"""Unified ``cite(...)`` evidence constructor.

Auto-detects workspace files (line spans, unique text anchors, Markdown heading
sections), external local snapshots stored in CAS, and existing ``CAP-`` /
``sha256:`` Captures with zero manual ``CaptureContract`` ceremony.
"""

from __future__ import annotations

import errno
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TypeAlias

from cruxible_client._safe_files import read_regular_file
from cruxible_client.authoring.sdk_types import CaptureRef
from cruxible_client.authoring.selectors import EvidenceSelection
from cruxible_client.contracts.sources import SOURCE_ID_RE
from cruxible_client.contracts.write import (
    CAPTURE_REF_PATTERN,
    FILE_EVIDENCE_MAX_LINES,
    CaptureEvidence,
    ContractEvidence,
    Evidence,
    FileEvidence,
    SectionEvidence,
    SelfEvidence,
    SnapshotEvidence,
)

_CAPTURE_RE = re.compile(CAPTURE_REF_PATTERN)
_LINE_SHORTHAND_RE = re.compile(r"^(?P<path>.+?):(?P<start>[1-9][0-9]*)(?:-(?P<end>[1-9][0-9]*))?$")
_SOURCE_ID_RE = SOURCE_ID_RE

LinesArg: TypeAlias = int | tuple[int, int] | list[int] | str
SectionArg: TypeAlias = str | Sequence[str]


def _normalize_lines(lines: LinesArg | None) -> tuple[int, int] | None:
    if lines is None:
        return None
    if isinstance(lines, bool):
        raise ValueError("lines must be a 1-indexed line number or (start, end) pair, not bool")
    if isinstance(lines, int):
        if lines < 1:
            raise ValueError(f"lines ({lines}): lines count from 1")
        return (lines, lines)
    if isinstance(lines, str):
        stripped = lines.strip()
        if "-" in stripped:
            left, _, right = stripped.partition("-")
            if not (left.isdigit() and right.isdigit()):
                raise ValueError(
                    f"invalid lines specification {lines!r}; expected 'N' or 'START-END'"
                )
            start, end = int(left), int(right)
        elif stripped.isdigit():
            start = end = int(stripped)
        else:
            raise ValueError(f"invalid lines specification {lines!r}; expected 'N' or 'START-END'")
        if start < 1 or end < start:
            raise ValueError(f"lines ({start}, {end}): lines count from 1 and end >= start")
        return (start, end)
    if isinstance(lines, (tuple, list)):
        if len(lines) != 2 or any(isinstance(x, bool) or not isinstance(x, int) for x in lines):
            raise ValueError(f"lines must be an int or (start, end) pair, got {lines!r}")
        start, end = int(lines[0]), int(lines[1])
        if start < 1 or end < start:
            raise ValueError(f"lines ({start}, {end}): lines count from 1 and end >= start")
        return (start, end)
    raise ValueError(f"unsupported lines value {lines!r}")


def _normalize_section(section: SectionArg | None) -> tuple[str, ...] | None:
    if section is None:
        return None
    if isinstance(section, str):
        if not section.strip():
            return ()
        return tuple(part.strip() for part in section.split("/") if part.strip())
    return tuple(str(part) for part in section)


MatchArg: TypeAlias = str | Mapping[str, object]


def _json_object_spans(text: str, fields: Mapping[str, object]) -> list[tuple[int, int]]:
    """Pair the decoder's object completion order with closing braces outside strings."""
    matches: list[bool] = []

    def completed(pairs: list[tuple[str, object]]) -> dict[str, object]:
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("ambiguous JSON object with duplicate keys")
        matches.append(
            all(
                key in obj and type(obj[key]) is type(value) and obj[key] == value
                for key, value in fields.items()
            )
        )
        return obj

    json.loads(text, object_pairs_hook=completed)
    # JSON has already been validated. Skip escaped strings as a unit, so
    # braces inside values cannot open or close the selected object.
    decisions = iter(matches)
    stack: list[int] = []
    spans: list[tuple[int, int]] = []
    line = 1
    for token in re.finditer(r'"(?:[^"\\]|\\.)*"|[{}\n]', text):
        if token[0] == "\n":
            line += 1
        elif token[0] == "{":
            stack.append(line)
        elif token[0] == "}":
            first = stack.pop()
            if next(decisions):
                spans.append((first, line))
    return spans


def _matching_lines(path: Path, match: MatchArg) -> tuple[int, int]:
    text = read_regular_file(path).decode("utf-8")
    if isinstance(match, str) and match.strip():
        # Match entire lines including indentation. LF and CRLF denote the
        # same line boundaries. Count overlapping blocks as separate matches.
        needle = match.replace("\r\n", "\n").removesuffix("\n")
        size = needle.count("\n") + 1
        spans = []
        # Strip one trailing newline so EOF after a normal line terminator does
        # not match an extra blank line past the end of the file.
        normalized = text.replace("\r\n", "\n").removesuffix("\n")
        for found in re.finditer(r"(?m)(?=^" + re.escape(needle) + r"$)", normalized):
            start = normalized.count("\n", 0, found.start()) + 1
            spans.append((start, start + size - 1))
            if len(spans) > 1:
                break
    elif isinstance(match, Mapping) and match:
        spans = _json_object_spans(text, match)
    else:
        raise ValueError("match= requires nonblank exact text or a nonempty JSON field mapping")
    if not spans:
        raise ValueError(f"no match in {path}: check the exact text or JSON fields")
    if len(spans) != 1:
        raise ValueError(f"ambiguous match in {path}: supply more text or JSON fields")
    first, last = spans[0]
    if last - first + 1 > FILE_EVIDENCE_MAX_LINES:
        raise ValueError(
            f"match in {path} exceeds {FILE_EVIDENCE_MAX_LINES} lines: select a smaller block"
        )
    return first, last


@dataclass(frozen=True)
class CitationSpec:
    """Typed evidence specification created by :func:`cite` and resolved at write time."""

    target: str
    lines: tuple[int, int] | None = None
    section: tuple[str, ...] | None = None
    anchor: str | None = None
    whole: bool = False
    snapshot: bool = False
    source_id: str | None = None
    media_type: str | None = None
    replace: bool = False
    own_words: bool = False
    is_capture: bool = False
    match: MatchArg | None = None

    def _has_selector(self) -> bool:
        return self.lines is not None or self.section is not None or self.anchor is not None

    def resolve(self, *, workspace: Path | None = None) -> Evidence:
        """Resolve into the concrete wire ``Evidence`` model against ``workspace``."""
        if self.is_capture:
            return CaptureEvidence(capture=self.target)

        ws_root = workspace.expanduser().resolve() if workspace is not None else None
        raw_path = Path(self.target).expanduser()
        has_selector = self._has_selector()
        explicit_snapshot = (
            self.snapshot
            or self.media_type is not None
            or self.replace
            or self.source_id is not None
        )

        name_too_long = False

        def _safe_resolve(path: Path) -> Path | None:
            nonlocal name_too_long
            try:
                return path.resolve()
            except OSError as exc:
                if exc.errno == errno.ENAMETOOLONG:
                    name_too_long = True
                return None

        def _safe_is_file(path: Path) -> bool:
            nonlocal name_too_long
            try:
                return path.is_file()
            except OSError as exc:
                if exc.errno == errno.ENAMETOOLONG:
                    name_too_long = True
                return False

        # Locate local file relative to workspace (first) or absolute/cwd.
        local_file: Path | None = None
        rel_workspace: str | None = None
        if raw_path.is_absolute():
            resolved_abs = _safe_resolve(raw_path)
            if resolved_abs is not None:
                if ws_root is not None and resolved_abs.is_relative_to(ws_root):
                    rel_workspace = resolved_abs.relative_to(ws_root).as_posix()
                    if _safe_is_file(resolved_abs):
                        local_file = resolved_abs
                elif _safe_is_file(resolved_abs):
                    local_file = resolved_abs
        else:
            if ws_root is not None:
                candidate = _safe_resolve(ws_root / raw_path)
                if (
                    candidate is not None
                    and candidate.is_relative_to(ws_root)
                    and _safe_is_file(candidate)
                ):
                    local_file = candidate
                    rel_workspace = candidate.relative_to(ws_root).as_posix()
            if local_file is None and _safe_is_file(raw_path):
                resolved_cwd = _safe_resolve(raw_path)
                if resolved_cwd is not None:
                    if ws_root is not None and resolved_cwd.is_relative_to(ws_root):
                        rel_workspace = resolved_cwd.relative_to(ws_root).as_posix()
                    local_file = resolved_cwd

        lines = self.lines
        if self.match is not None:
            if local_file is None:
                raise ValueError(f"match= requires a readable local file: {self.target!r}")
            lines = _matching_lines(local_file, self.match)
            if self.lines is not None and self.lines != lines:
                raise ValueError("match= moved since selection: rebuild the citation")
            has_selector = True

        if (
            explicit_snapshot
            or (local_file is not None and rel_workspace is None)
            or (raw_path.is_absolute() and rel_workspace is None)
            or (rel_workspace is None and (self.whole or not has_selector))
        ):
            use_whole = self.whole or not has_selector
            if (
                local_file is None
                and self.source_id is None
                and _SOURCE_ID_RE.fullmatch(self.target)
            ):
                # Existing registered snapshot source id (no local file of that name).
                if "/" not in self.target and (name_too_long or not Path(self.target).suffix):
                    return SnapshotEvidence(
                        source_id=self.target,
                        anchor=self.anchor,
                        lines=lines,
                        section=self.section,
                        whole=use_whole,
                        replace=self.replace,
                        media_type=self.media_type,
                    )
            snapshot_target = str(local_file) if local_file is not None else self.target
            return SnapshotEvidence(
                snapshot=snapshot_target,
                source_id=self.source_id,
                anchor=self.anchor,
                lines=lines,
                section=self.section,
                whole=use_whole,
                replace=self.replace,
                media_type=self.media_type,
            )

        file_label = rel_workspace if rel_workspace is not None else self.target
        if self.section is not None:
            return SectionEvidence(
                file=file_label,
                section=self.section,
                own_words=True if self.own_words else None,
            )
        if lines is not None:
            return FileEvidence(file=file_label, lines=lines)
        if self.anchor is not None:
            return FileEvidence.from_anchor(file_label, self.anchor)
        return FileEvidence(file=file_label, whole=True)


def cite(
    target: str | Path | CaptureRef,
    *,
    lines: LinesArg | None = None,
    match: MatchArg | None = None,
    section: SectionArg | None = None,
    anchor: str | None = None,
    whole: bool = False,
    snapshot: bool = False,
    source_id: str | None = None,
    media_type: str | None = None,
    replace: bool = False,
    own_words: bool = False,
) -> CitationSpec:
    """Build a unified evidence citation for a file, section, snapshot, or Capture.

    Accepts ``str`` / ``Path`` (including ``path:line``, ``path:start-end``, and
    ``path#anchor`` shorthands) or a :class:`CaptureRef`. Workspace files (with a
    line, anchor, section selector, ``whole=True``, or bare workspace path)
    resolve to workspace citations preserving repo-relative paths and are
    auto-catalogued on write; external paths and snapshot options such as
    ``snapshot=True`` / ``source_id`` / ``media_type`` / ``replace=True``
    resolve to CAS-backed snapshots automatically.

    ``match="exact line"`` selects one complete line or multiline block.
    ``match={"id": "ADV-007"}`` selects the lines of one JSON object containing
    those fields. Missing, ambiguous or over-200-line matches refuse. Relative
    paths are matched when the workspace is known at resolution.
    """
    if isinstance(target, CaptureRef):
        raw_target = target.capture_digest
    elif isinstance(target, Path):
        raw_target = str(target)
    elif isinstance(target, str):
        raw_target = target
    else:
        raise TypeError(
            f"cite() target must be str, Path, or CaptureRef, got {type(target).__name__}"
        )

    if not raw_target:
        raise ValueError("cite() target must not be empty")

    norm_lines = _normalize_lines(lines)
    norm_section = _normalize_section(section)
    norm_anchor = anchor
    if norm_anchor is not None and not norm_anchor:
        raise ValueError(
            "anchor must be a non-empty string; pass whole=True for whole-file citation"
        )

    parsed_target = raw_target
    if "#" in raw_target:
        base, _, frag = raw_target.partition("#")
        if not base:
            raise ValueError(f"cite() target {raw_target!r} is missing a path before '#'")
        if norm_anchor is not None or norm_lines is not None or norm_section is not None or whole:
            raise ValueError(
                "cannot combine inline '#anchor' shorthand with "
                "anchor=, lines=, section=, or whole=True"
            )
        if not frag:
            norm_section = ()
        else:
            norm_anchor = frag
        parsed_target = base
    elif not _CAPTURE_RE.fullmatch(raw_target):
        matched = _LINE_SHORTHAND_RE.fullmatch(raw_target)
        if matched is not None:
            if (
                norm_lines is not None
                or norm_anchor is not None
                or norm_section is not None
                or whole
            ):
                raise ValueError(
                    "cannot combine inline ':start-end' shorthand with "
                    "lines=, anchor=, section=, or whole=True"
                )
            start = int(matched["start"])
            end = int(matched["end"] or start)
            if end < start:
                raise ValueError(f"lines ({start}, {end}): end must be >= start")
            norm_lines = (start, end)
            parsed_target = matched["path"]

    if match is not None:
        if (
            _CAPTURE_RE.fullmatch(parsed_target)
            or whole
            or any(s is not None for s in (norm_lines, norm_section, norm_anchor))
        ):
            raise ValueError("match= requires a file and cannot be combined with another selector")
        local = Path(parsed_target).expanduser()
        if local.is_absolute():
            norm_lines = _matching_lines(local, match)
        if isinstance(match, Mapping):
            match = dict(match)
    if _CAPTURE_RE.fullmatch(parsed_target):
        if (
            any(
                x is not None
                for x in (norm_lines, norm_section, norm_anchor, source_id, media_type)
            )
            or whole
            or snapshot
            or replace
        ):
            raise ValueError(
                f"Capture citation {parsed_target!r} does not accept passage or snapshot options"
            )
        return CitationSpec(target=parsed_target, is_capture=True)

    selector_count = sum(flag is not None for flag in (norm_lines, norm_section, norm_anchor))
    if selector_count > 1:
        raise ValueError("cite() accepts at most one of lines=, section=, or anchor=")
    if whole and selector_count > 0:
        raise ValueError("cite() cannot combine whole=True with lines=, section=, or anchor=")

    return CitationSpec(
        target=parsed_target,
        lines=norm_lines,
        match=match,
        section=norm_section,
        anchor=norm_anchor,
        whole=whole,
        snapshot=snapshot,
        source_id=source_id,
        media_type=media_type,
        replace=replace,
        own_words=own_words,
    )


CiteInput: TypeAlias = CitationSpec | Evidence | EvidenceSelection | str | Path | CaptureRef
_EVIDENCE_TYPES = (
    SelfEvidence,
    CaptureEvidence,
    ContractEvidence,
    FileEvidence,
    SectionEvidence,
    SnapshotEvidence,
)


def resolve_evidence_arg(
    value: CiteInput | Sequence[CiteInput] | None,
    *,
    workspace: Path | None = None,
) -> Evidence | tuple[Evidence, ...] | None:
    """Resolve one or many ``cite(...)`` / ``Evidence`` / path arguments for a write."""
    if value is None:
        return None
    if isinstance(value, _EVIDENCE_TYPES):
        return value
    if isinstance(value, EvidenceSelection):
        return value.to_evidence(workspace=workspace)
    if isinstance(value, CitationSpec):
        return value.resolve(workspace=workspace)
    if isinstance(value, (str, Path, CaptureRef)):
        return cite(value).resolve(workspace=workspace)
    if isinstance(value, Sequence):
        resolved: list[Evidence] = []
        for item in value:
            one = resolve_evidence_arg(item, workspace=workspace)
            if one is None:
                continue
            if isinstance(one, tuple):
                resolved.extend(one)
            else:
                resolved.append(one)
        if not resolved:
            return None
        if len(resolved) == 1:
            return resolved[0]
        return tuple(resolved)
    raise TypeError(f"unsupported cite/evidence argument of type {type(value).__name__}")


__all__ = [
    "CitationSpec",
    "CiteInput",
    "LinesArg",
    "SectionArg",
    "cite",
    "resolve_evidence_arg",
]
