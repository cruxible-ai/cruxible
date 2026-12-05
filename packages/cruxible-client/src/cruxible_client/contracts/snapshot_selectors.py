"""Pure UTF-8 and binary selector evaluation for CAS-backed snapshot sources.

Shared by client-side ``SnapshotEvidence`` observation, daemon-side resolution
of already-registered snapshot sources (for pure MCP/HTTP callers), and
``consumers/next`` incremental drift checks when a named snapshot is updated
with ``--replace``. Zero filesystem or daemon dependencies.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from typing import Literal

from cruxible_client.contracts.authoring.models import (
    SectionSelector,
    SnapshotSelectionObservation,
    SnapshotSelectionSelector,
)
from cruxible_client.contracts.doc_sections import DocSectionError, parse_sections
from cruxible_client.contracts.sources import SNAPSHOT_SOURCE_MAX_BYTES

SnapshotDriftState = Literal["intact", "changed", "gone", "ambiguous"]

_MAX_LINE_SELECTION_LINES = 200
_MAX_LINE_SELECTION_BYTES = 16384


class SnapshotSelectionError(ValueError):
    """Typed, repairable refusal when selecting a passage from a snapshot."""

    def __init__(self, code: str, message: str, *, repair_line: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.repair_line = repair_line or ""


def _sha256(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _offsets(content: bytes, needle: bytes) -> tuple[int, ...]:
    found: list[int] = []
    start = 0
    while True:
        pos = content.find(needle, start)
        if pos < 0:
            break
        found.append(pos)
        start = pos + 1
    return tuple(found)


def is_utf8_text(content: bytes) -> bool:
    """Whether ``content`` is UTF-8 text without NUL bytes."""

    if b"\x00" in content:
        return False
    try:
        content.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def _normalize_anchor(text: str) -> str:
    anchor = text.rstrip().lstrip("\r\n")
    if not anchor.strip():
        raise SnapshotSelectionError(
            "cruxible.snapshot.anchor_blank",
            "Snapshot anchor text must not be blank.",
            repair_line="Quote nonblank text from the snapshot after '#', or cite the whole file.",
        )
    return anchor


def select_snapshot_observation(
    content: bytes,
    *,
    source_id: str,
    anchor: str | None = None,
    lines: tuple[int, int] | None = None,
    section: tuple[str, ...] | None = None,
    whole: bool = False,
    max_bytes: int = SNAPSHOT_SOURCE_MAX_BYTES,
) -> SnapshotSelectionObservation:
    """Resolve one snapshot citation (whole, #anchor, :lines, or #Section) over ``content``."""

    if not content:
        raise SnapshotSelectionError(
            "cruxible.snapshot.empty",
            "Snapshot content must hold at least one byte.",
            repair_line="Snapshot a nonempty file.",
        )
    if len(content) > max_bytes:
        raise SnapshotSelectionError(
            "cruxible.snapshot.too_large",
            f"Snapshot holds {len(content)} bytes, exceeding the {max_bytes}-byte limit.",
            repair_line=(
                f"Keep snapshots at or under {max_bytes} bytes, or adjust upload_max_bytes."
            ),
        )
    body_digest = _sha256(content)
    modes = sum(item is not None for item in (anchor, lines, section))
    if whole and modes:
        raise SnapshotSelectionError(
            "cruxible.snapshot.selector_conflict",
            "Pass either whole=True or one passage selector (anchor, lines, or section), not both.",
            repair_line="Drop whole=True to cite a passage, or omit the selector for whole-file.",
        )
    if modes > 1:
        raise SnapshotSelectionError(
            "cruxible.snapshot.selector_conflict",
            "Snapshot evidence takes at most one of anchor, lines, or section.",
            repair_line="Choose one selector: #anchor, :start-end lines, or a Markdown section.",
        )
    if whole or modes == 0:
        return SnapshotSelectionObservation(
            source_id=source_id,
            source_content_digest=body_digest,
            source_byte_length=len(content),
            selected_bytes_digest=body_digest,
            selector=SnapshotSelectionSelector(mode="whole"),
        )

    if not is_utf8_text(content):
        raise SnapshotSelectionError(
            "cruxible.snapshot.binary_selector_unsupported",
            "Binary snapshots support whole-snapshot citation only "
            "(no #anchor, :lines, or section).",
            repair_line=(
                "Cite the binary snapshot as a whole file (omit #anchor/:lines or pass whole=True)."
            ),
        )

    if section is not None:
        try:
            doc = parse_sections(content, file=f"{source_id}.md")
            found_section = doc.section(section)
            body = doc.own_body(section)
        except DocSectionError as exc:
            raise SnapshotSelectionError(
                exc.code,
                str(exc),
                repair_line=exc.repair or "Name an existing Markdown section heading path.",
            ) from exc
        if not body:
            raise SnapshotSelectionError(
                "cruxible.snapshot.section_empty",
                "The selected snapshot preamble/section is empty.",
                repair_line="Cite a nonempty section or the whole snapshot.",
            )
        first_line = body.splitlines()[0].decode("utf-8").strip()
        anchor_text = first_line or body.decode("utf-8").strip()
        offsets = _offsets(content, anchor_text.encode("utf-8"))
        chosen = next(
            (
                idx + 1
                for idx, offset in enumerate(offsets)
                if found_section.start <= offset < found_section.own_end
            ),
            None,
        )
        selected = body.rstrip(b"\r\n")
        if not selected:
            raise SnapshotSelectionError(
                "cruxible.snapshot.section_empty",
                "The selected snapshot preamble/section is empty.",
                repair_line="Cite a nonempty section or the whole snapshot.",
            )
        end_byte = found_section.start + len(selected)
        return SnapshotSelectionObservation(
            source_id=source_id,
            source_content_digest=body_digest,
            source_byte_length=len(content),
            selected_bytes_digest=_sha256(selected),
            selector=SnapshotSelectionSelector(
                mode="span",
                anchor=anchor_text,
                section=SectionSelector(path=section),
                start_byte=found_section.start,
                end_byte=end_byte,
                observed_occurrence_count=max(1, len(offsets)),
                selected_occurrence=chosen if len(offsets) > 1 else None,
            ),
        )

    if lines is not None:
        start_line, end_line = lines
        if (
            start_line < 1
            or end_line < start_line
            or end_line - start_line + 1 > _MAX_LINE_SELECTION_LINES
        ):
            raise SnapshotSelectionError(
                "cruxible.snapshot.lines_invalid",
                f"lines {start_line}-{end_line}: lines count from 1, END >= START, at most "
                f"{_MAX_LINE_SELECTION_LINES} lines.",
                repair_line=(
                    "Specify a valid 1-indexed line range, or cite a section / whole snapshot."
                ),
            )
        starts = [0]
        cursor = content.find(b"\n")
        while cursor >= 0 and len(starts) <= end_line:
            starts.append(cursor + 1)
            cursor = content.find(b"\n", cursor + 1)
        total = content.count(b"\n") + (0 if content.endswith(b"\n") else 1)
        if end_line > total:
            raise SnapshotSelectionError(
                "cruxible.snapshot.lines_out_of_range",
                f"lines {start_line}-{end_line}: snapshot has {total} lines.",
                repair_line=f"Cite lines within 1-{total}.",
            )
        stop = starts[end_line] if end_line < len(starts) else len(content)
        span_text = content[starts[start_line - 1] : stop].decode("utf-8")
        if not span_text.strip():
            raise SnapshotSelectionError(
                "cruxible.snapshot.lines_blank",
                f"lines {start_line}-{end_line} are blank.",
                repair_line="Cite lines that contain text.",
            )
        anchor_text = _normalize_anchor(span_text)
        encoded = anchor_text.encode("utf-8")
        if len(encoded) > _MAX_LINE_SELECTION_BYTES:
            raise SnapshotSelectionError(
                "cruxible.snapshot.selection_too_large",
                f"lines {start_line}-{end_line} hold {len(encoded)} bytes, exceeding "
                f"{_MAX_LINE_SELECTION_BYTES} bytes.",
                repair_line="Cite a shorter passage, a Markdown section, or the whole snapshot.",
            )
        found = _offsets(content, encoded)
        if len(found) > 1:
            wider = f"{max(1, start_line - 1)}-{min(total, end_line + 1)}"
            raise SnapshotSelectionError(
                "cruxible.snapshot.anchor_ambiguous",
                f"lines {start_line}-{end_line} occur {len(found)} times in the snapshot.",
                repair_line=f"Widen the range (e.g. {wider}) until the text occurs once.",
            )
        start_byte = found[0]
        end_byte = start_byte + len(encoded)
        return SnapshotSelectionObservation(
            source_id=source_id,
            source_content_digest=body_digest,
            source_byte_length=len(content),
            selected_bytes_digest=_sha256(encoded),
            selector=SnapshotSelectionSelector(
                mode="span",
                anchor=anchor_text,
                start_byte=start_byte,
                end_byte=end_byte,
                observed_occurrence_count=1,
            ),
        )

    assert anchor is not None
    anchor_text = _normalize_anchor(anchor)
    encoded = anchor_text.encode("utf-8")
    if len(encoded) > _MAX_LINE_SELECTION_BYTES:
        raise SnapshotSelectionError(
            "cruxible.snapshot.selection_too_large",
            f"Anchor holds {len(encoded)} bytes, exceeding {_MAX_LINE_SELECTION_BYTES} bytes.",
            repair_line="Quote a shorter unique passage, or cite the whole snapshot.",
        )
    found = _offsets(content, encoded)
    if not found:
        raise SnapshotSelectionError(
            "cruxible.snapshot.anchor_not_found",
            f"Anchor {anchor_text!r} does not occur in the snapshot.",
            repair_line="Copy an exact line or phrase from the snapshot after '#'.",
        )
    if len(found) > 1:
        raise SnapshotSelectionError(
            "cruxible.snapshot.anchor_ambiguous",
            f"Anchor {anchor_text!r} occurs {len(found)} times in the snapshot.",
            repair_line="Quote more surrounding text so the anchor occurs once.",
        )
    start_byte = found[0]
    end_byte = start_byte + len(encoded)
    return SnapshotSelectionObservation(
        source_id=source_id,
        source_content_digest=body_digest,
        source_byte_length=len(content),
        selected_bytes_digest=_sha256(encoded),
        selector=SnapshotSelectionSelector(
            mode="span",
            anchor=anchor_text,
            start_byte=start_byte,
            end_byte=end_byte,
            observed_occurrence_count=1,
        ),
    )


def section_path_sha256(path: Sequence[str]) -> str:
    """Deterministic SHA-256 commitment to a Markdown heading path without retaining plaintext."""

    return _sha256("\x00".join(str(part) for part in path).encode("utf-8"))


def retained_snapshot_selector(
    selector: Mapping[str, object],
    *,
    selected_bytes_digest: str,
) -> dict[str, object]:
    """Strip plaintext anchor/section strings before persisting a Capture envelope.

    The retained Capture envelope keeps only byte offsets, occurrence counts,
    and cryptographic commitments (``anchor_sha256`` / ``section_path_sha256``)
    so erasing the snapshot and passage CAS bodies leaves zero passage plaintext
    in the envelope or in derived indexes.
    """

    mode = selector.get("mode")
    if mode == "whole":
        return {"mode": "whole"}
    start = selector.get("start_byte")
    end = selector.get("end_byte")
    section = selector.get("section")
    if isinstance(section, Mapping) and isinstance(section.get("path"), (list, tuple)):
        path = tuple(str(part) for part in section["path"])
        return {
            "mode": "span",
            "selector_kind": "section",
            "section_path_sha256": section_path_sha256(path),
            "start_byte": start,
            "end_byte": end,
        }
    out: dict[str, object] = {
        "mode": "span",
        "selector_kind": "anchor",
        "anchor_sha256": selected_bytes_digest,
        "start_byte": start,
        "end_byte": end,
    }
    occ_count = selector.get("observed_occurrence_count")
    if isinstance(occ_count, int) and not isinstance(occ_count, bool):
        out["observed_occurrence_count"] = occ_count
    selected_occ = selector.get("selected_occurrence")
    if isinstance(selected_occ, int) and not isinstance(selected_occ, bool):
        out["selected_occurrence"] = selected_occ
    return out


def verify_snapshot_selector_against_bytes(
    source_bytes: bytes,
    *,
    selector: Mapping[str, object],
    selected_bytes_digest: str,
) -> bytes:
    """Re-verify a submitted snapshot selector directly against the authoritative CAS bytes.

    Returns the exact selected bytes (or whole ``source_bytes`` for ``mode="whole"``).
    Raises ``SnapshotSelectionError`` when binary snapshots carry a span selector or
    when the submitted anchor/section/occurrence does not reproduce from ``source_bytes``.
    """

    mode = selector.get("mode")
    if mode == "whole":
        actual = _sha256(source_bytes)
        if actual != selected_bytes_digest:
            raise SnapshotSelectionError(
                "cruxible.snapshot.digest_mismatch",
                "Whole snapshot selection digest differs from CAS body.",
            )
        return source_bytes
    if mode != "span":
        raise SnapshotSelectionError(
            "cruxible.snapshot.selector_invalid",
            f"Unsupported snapshot selection mode {mode!r}.",
        )
    if not is_utf8_text(source_bytes):
        raise SnapshotSelectionError(
            "cruxible.snapshot.binary_selector_unsupported",
            "Binary snapshots support whole-file citations only; text selectors are not allowed.",
            repair_line="Omit anchor/lines/section to cite the whole binary snapshot.",
        )
    start = selector.get("start_byte")
    end = selector.get("end_byte")
    if (
        not isinstance(start, int)
        or not isinstance(end, int)
        or isinstance(start, bool)
        or isinstance(end, bool)
        or start < 0
        or end <= start
        or end > len(source_bytes)
    ):
        raise SnapshotSelectionError(
            "cruxible.snapshot.span_out_of_bounds",
            "Snapshot span window is out of bounds for the CAS body.",
        )
    selected = source_bytes[start:end]
    actual_digest = _sha256(selected)
    if actual_digest != selected_bytes_digest:
        raise SnapshotSelectionError(
            "cruxible.snapshot.digest_mismatch",
            "Snapshot span bytes digest does not reproduce from CAS body.",
        )
    section = selector.get("section")
    if isinstance(section, Mapping) and isinstance(section.get("path"), (list, tuple)):
        path = tuple(str(part) for part in section["path"])
        try:
            doc = parse_sections(source_bytes, file="snapshot.md")
            found = doc.section(path)
        except DocSectionError as exc:
            raise SnapshotSelectionError(
                exc.code,
                f"Submitted snapshot section {list(path)!r} does not reproduce: {exc}",
                repair_line=exc.repair,
            ) from exc
        section_body = source_bytes[found.start : found.own_end]
        stripped_end = found.start + len(section_body.rstrip(b"\r\n"))
        if (start, end) not in {(found.start, found.own_end), (found.start, stripped_end)}:
            raise SnapshotSelectionError(
                "cruxible.snapshot.section_span_mismatch",
                f"Submitted span [{start}:{end}] does not match section {list(path)!r} "
                f"[{found.start}:{stripped_end}].",
            )
        return selected
    anchor = selector.get("anchor")
    if not isinstance(anchor, str) or not anchor:
        raise SnapshotSelectionError(
            "cruxible.snapshot.selector_invalid",
            "Span snapshot selector requires an anchor or section.",
        )
    try:
        normalized_anchor = _normalize_anchor(anchor)
    except SnapshotSelectionError:
        raise
    encoded_anchor = normalized_anchor.encode("utf-8")
    if selected != encoded_anchor:
        raise SnapshotSelectionError(
            "cruxible.snapshot.anchor_span_mismatch",
            "Submitted snapshot anchor text does not match the selected byte window.",
        )
    occurrences = _offsets(source_bytes, encoded_anchor)
    if not occurrences or start not in occurrences:
        raise SnapshotSelectionError(
            "cruxible.snapshot.anchor_not_found",
            "Submitted snapshot anchor does not occur at the submitted byte offset.",
        )
    occ_count = selector.get("observed_occurrence_count")
    if occ_count is not None and occ_count != len(occurrences):
        raise SnapshotSelectionError(
            "cruxible.snapshot.occurrence_count_mismatch",
            f"Submitted occurrence count {occ_count} differs from actual {len(occurrences)}.",
        )
    selected_occ = selector.get("selected_occurrence")
    if len(occurrences) > 1:
        if (
            not isinstance(selected_occ, int)
            or isinstance(selected_occ, bool)
            or selected_occ < 1
            or selected_occ > len(occurrences)
            or occurrences[selected_occ - 1] != start
        ):
            raise SnapshotSelectionError(
                "cruxible.snapshot.anchor_ambiguous",
                f"Anchor occurs {len(occurrences)} times without a valid selected_occurrence.",
            )
    elif selected_occ is not None and selected_occ != 1:
        raise SnapshotSelectionError(
            "cruxible.snapshot.occurrence_invalid",
            f"selected_occurrence {selected_occ} is out of range for a unique anchor.",
        )
    return selected


def evaluate_snapshot_selector_drift(
    new_content: bytes,
    *,
    selector: Mapping[str, object],
    committed_digest: str,
    old_selected_bytes: bytes | None = None,
) -> SnapshotDriftState:
    """Judge whether a previously cited snapshot passage still holds in ``new_content``.

    - Whole-snapshot citations (UTF-8 or binary): ``intact`` iff the full body digest
      is unchanged, else ``changed``.
    - UTF-8 section citations (by plaintext ``section.path`` or hashed
      ``section_path_sha256``): re-parse headings; check missing/ambiguous/exact body digest.
    - UTF-8 anchor/line citations (by ``old_selected_bytes`` from CAS or plaintext
      ``anchor``): unique exact occurrence -> ``intact``; zero -> ``gone``; >1 -> ``ambiguous``.
    """

    mode = selector.get("mode")
    if mode == "whole":
        return "intact" if _sha256(new_content) == committed_digest else "changed"
    if mode != "span":
        return "changed"
    if not is_utf8_text(new_content):
        return "gone"
    section_hash = selector.get("section_path_sha256")
    if isinstance(section_hash, str) and section_hash:
        try:
            doc = parse_sections(new_content, file="snapshot.md")
        except DocSectionError:
            return "gone"
        matched_paths = [
            item.path for item in doc.sections if section_path_sha256(item.path) == section_hash
        ]
        if not matched_paths:
            return "gone"
        if len(matched_paths) > 1:
            return "ambiguous"
        try:
            body = doc.own_body(matched_paths[0])
        except DocSectionError as exc:
            if exc.code.endswith("section_ambiguous"):
                return "ambiguous"
            return "gone"
        return (
            "intact"
            if _sha256(body) == committed_digest
            or _sha256(body.rstrip(b"\r\n")) == committed_digest
            else "changed"
        )
    section = selector.get("section")
    if isinstance(section, Mapping) and isinstance(section.get("path"), (list, tuple)):
        path = tuple(str(part) for part in section["path"])
        try:
            doc = parse_sections(new_content, file="snapshot.md")
            body = doc.own_body(path)
        except DocSectionError as exc:
            if exc.code.endswith("section_ambiguous"):
                return "ambiguous"
            return "gone"
        return (
            "intact"
            if _sha256(body) == committed_digest
            or _sha256(body.rstrip(b"\r\n")) == committed_digest
            else "changed"
        )
    encoded: bytes | None = None
    if old_selected_bytes is not None:
        encoded = old_selected_bytes
    else:
        anchor = selector.get("anchor")
        if isinstance(anchor, str) and anchor:
            encoded = anchor.encode("utf-8")
    if not encoded:
        return "changed"
    matches = _offsets(new_content, encoded)
    if not matches:
        return "gone"
    if len(matches) > 1:
        return "ambiguous"
    return "intact" if _sha256(encoded) == committed_digest else "changed"


__all__ = [
    "SnapshotDriftState",
    "SnapshotSelectionError",
    "evaluate_snapshot_selector_drift",
    "is_utf8_text",
    "retained_snapshot_selector",
    "section_path_sha256",
    "select_snapshot_observation",
    "verify_snapshot_selector_against_bytes",
]
