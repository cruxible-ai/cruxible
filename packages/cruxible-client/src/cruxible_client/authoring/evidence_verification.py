"""Local comparisons against the selector and bytes of a permitted Capture read."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping

from cruxible_client.authoring.cite import _normalize_lines
from cruxible_client.authoring.sdk_types import CaptureView, EvidenceVerificationResult
from cruxible_client.authoring.selectors import _line_count, _line_starts, working_anchor


def _digest(content: bytes) -> str:
    return "sha256:" + hashlib.sha256(content).hexdigest()


def _line_window(content: bytes, lines: tuple[int, int]) -> tuple[int, int] | None:
    first, last = lines
    if last > _line_count(content):
        return None
    starts = _line_starts(content, up_to_line=last)
    start = starts[first - 1]
    stop = starts[last] if last < len(starts) else len(content)
    # Both snapshot and workspace citations retain an anchor without the
    # final newline/trailing spaces. Keep leading indentation and exact CRLFs.
    span = content[start:stop]
    try:
        text = span.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if not text.strip():
        return None
    anchor = working_anchor(text).encode("utf-8")
    offset = start + span.index(anchor)
    return offset, offset + len(anchor)


def compare_capture(
    view: CaptureView,
    source: bytes,
    *,
    lines: int | tuple[int, int] | None,
    byte_range: tuple[int, int] | None,
) -> EvidenceVerificationResult:
    """Do not infer a whole-file match merely from a matching selected body."""
    result = view.result
    envelope = result.envelope

    def unavailable(reason: str) -> EvidenceVerificationResult:
        return EvidenceVerificationResult(
            "unavailable", result.coordinate, result.capture_digest, reason
        )

    if envelope is None or envelope.commitment.digest_kind != "exact_bytes":
        return unavailable("no_exact_bytes")
    try:
        retained = view.content
    except ValueError:
        return unavailable("body_unavailable")
    selected_digest = envelope.commitment.digest
    if _digest(retained) != selected_digest:
        return unavailable("body_digest_mismatch")
    ref = envelope.source
    if ref.kind != "external" or not isinstance(ref.selector, Mapping):
        return unavailable("unsupported_selector")
    selector = ref.selector.get(
        "working_selection", ref.selector.get("snapshot_selection", ref.selector)
    )
    if not isinstance(selector, Mapping):
        return unavailable("unsupported_selector")
    whole = selector.get("whole") is True or selector.get("mode") == "whole"
    source_digest = (
        ref.coordinate.get("source_content_digest") if isinstance(ref.coordinate, Mapping) else None
    )
    if whole:
        source_digest = source_digest or selected_digest
        recorded = (0, len(retained))
    else:
        start, end = selector.get("start_byte"), selector.get("end_byte")
        if (
            type(start) is not int
            or type(end) is not int
            or start < 0
            or end <= start
            or end - start != len(retained)
        ):
            return unavailable("unsupported_selector")
        recorded = (start, end)

    requested_lines = _normalize_lines(lines)
    if requested_lines is not None:
        requested = _line_window(source, requested_lines)
    elif byte_range is not None:
        if (
            len(byte_range) != 2
            or any(type(i) is not int for i in byte_range)
            or not 0 <= byte_range[0] < byte_range[1]
        ):
            raise ValueError("byte_range= must be a zero-based (start, exclusive end) pair")
        requested = byte_range
    else:
        requested = recorded
    selection_matches = requested == recorded
    selected = source if whole else source[recorded[0] : recorded[1]]
    bytes_match = selected == retained
    verified = selection_matches and bytes_match
    return EvidenceVerificationResult(
        status="verified" if verified else "mismatch",
        coordinate=result.coordinate,
        capture_digest=result.capture_digest,
        reason=None
        if verified
        else "selector_mismatch"
        if not selection_matches
        else "selected_bytes_changed",
        source_content_digest=source_digest,
        selected_bytes_digest=selected_digest,
        byte_range=recorded,
        source_matches=_digest(source) == source_digest if source_digest is not None else None,
        selected_bytes_match=bytes_match,
        selection_matches=selection_matches,
    )
