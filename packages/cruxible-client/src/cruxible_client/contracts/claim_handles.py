"""Shared Claim handle shortening and human-readable ``kind/id#field`` slot parsing.

Every surface (CLI, MCP, SDK, HTTP) shares one rule:

- Storage (Git ledger ``playbill-claim-v1``), frozen verifiers, cryptographic
  signatures, and explicit ``--full-ids`` / ``proof`` provenance views keep
  full 32-hex ``CLM-<32 hex>`` IDs.
- Default return payloads surface human-readable ``kind/id#field`` references
  (when a slot holds a single live Claim) and/or 12-hex ``CLM-<12 hex>`` short
  handles.
- Every Claim verb accepts ``kind/id#field`` (with optional ``@`` or
  ``Subject:`` prefix), unique ``CLM-<4..31 hex>`` prefixes (with optional
  ``Claim:`` prefix), and full 32-hex ``CLM-<32 hex>`` IDs.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any

#: Number of lowercase hex characters shown in a short Claim handle.
CLAIM_HANDLE_HEX = 12

#: Pattern matching a full 32-hex Claim ID (bare).
CLAIM_FULL_PATTERN = r"^CLM-[0-9a-f]{32}$"

#: Pattern matching a 12-hex Claim handle or a full 32-hex Claim ID (bare).
CLAIM_HANDLE_OR_FULL_PATTERN = r"^CLM-[0-9a-f]{12}(?:[0-9a-f]{20})?$"

#: Pattern matching a full or unique-prefix Claim ID (4..32 hex), optional ``Claim:``.
CLAIM_ID_INPUT_PATTERN = r"^(?:Claim:)?CLM-[0-9a-f]{4,32}$"

#: Pattern for a Subject kind name (kept in sync with ``write.SUBJECT_KIND_PATTERN``).
_SUBJECT_KIND_PATTERN = r"[a-z][a-z0-9_]{0,63}(?:\.[a-z][a-z0-9_]{0,63})*"

#: Pattern for Subject reference text after ``kind/``.
_SUBJECT_REF_TEXT_PATTERN = r"[^\x00-\x1f\x7f]{1,1024}"

#: Pattern for ``kind/id`` (no ``#`` in the subject portion).
_SUBJECT_NO_HASH_RE = re.compile(rf"^{_SUBJECT_KIND_PATTERN}/[^\x00-\x1f\x7f#]{{1,1024}}$")

#: Pattern for a field selector after ``#`` in ``kind/id#field``.
FIELD_SELECTOR_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}(?:\.[a-z][a-z0-9_]{0,63})*$")

CLAIM_FULL_RE = re.compile(CLAIM_FULL_PATTERN)
CLAIM_PREFIX_RE = re.compile(r"^CLM-[0-9a-f]{4,31}$")
CLAIM_ANY_ID_RE = re.compile(CLAIM_ID_INPUT_PATTERN)

# Standalone ``CLM-<13..32 hex>`` outside ledger paths (``claims/ab/CLM-....json``).
_CLM_LONG_IN_TEXT_RE = re.compile(
    r"(?<![\w/-])CLM-(?P<hex>[0-9a-f]{" + str(CLAIM_HANDLE_HEX + 1) + r",32})(?![0-9a-f]|\.json)"
)


def short_claim_id(value: str) -> str:
    """Shorten a 32-hex ``CLM-...`` (or ``Claim:CLM-...``) to its 12-hex handle.

    Anything already 12-hex or non-Claim (such as ``kind/id#field``) is
    returned unchanged.
    """

    if value.startswith("Claim:"):
        bare = value[6:]
        if CLAIM_FULL_RE.fullmatch(bare):
            return f"Claim:CLM-{bare[4 : 4 + CLAIM_HANDLE_HEX]}"
        return value
    if CLAIM_FULL_RE.fullmatch(value):
        return f"CLM-{value[4 : 4 + CLAIM_HANDLE_HEX]}"
    return value


def distinguishing_claim_handles(claim_ids: Sequence[str]) -> tuple[str, ...]:
    """Shorten each Claim ID to 12 hex, keeping full 32 hex only on a 12-hex collision.

    Candidates are returned bare (without ``Claim:``) in input order.
    """

    bare_ids = [item.removeprefix("Claim:") for item in claim_ids]
    short_counts = Counter(short_claim_id(item) for item in bare_ids)
    return tuple(
        item if short_counts[short_claim_id(item)] > 1 else short_claim_id(item)
        for item in bare_ids
    )


def short_claim_handles_in_text(text: str) -> str:
    """Replace standalone long ``CLM-<13..32 hex>`` IDs in ``text`` with 12-hex handles.

    Ledger paths like ``claims/ab/CLM-<32 hex>.json`` are preserved untouched.
    """

    return _CLM_LONG_IN_TEXT_RE.sub(
        lambda match: f"CLM-{match.group('hex')[:CLAIM_HANDLE_HEX]}",
        text,
    )


def parse_claim_slot_ref(value: str) -> tuple[str, str] | None:
    """Parse ``kind/id#field`` (with optional ``@`` or ``Subject:``) as ``(subject, field)``.

    Returns ``None`` for anything else, including malformed refs with multiple
    ``#`` markers or invalid field names.
    """

    if "#" not in value:
        return None
    raw_subject, _, raw_field = value.partition("#")
    if not raw_field or len(raw_field) > 512 or FIELD_SELECTOR_RE.fullmatch(raw_field) is None:
        return None
    subject = raw_subject
    if subject.startswith("Subject:"):
        subject = subject[len("Subject:") :]
    elif subject.startswith("@"):
        subject = subject[1:]
    if _SUBJECT_NO_HASH_RE.fullmatch(subject) is None:
        return None
    return subject, raw_field


def is_claim_ref_input(value: str) -> bool:
    """Whether ``value`` is a valid Claim reference input (ID, prefix, or ``kind/id#field``)."""

    return bool(CLAIM_ANY_ID_RE.fullmatch(value)) or parse_claim_slot_ref(value) is not None


def format_slot_ref(subject: str, field_or_predicate: str) -> str:
    """Format a Subject and field/predicate as human-readable ``kind/id#field``."""

    normalized = subject.removeprefix("Subject:")
    if normalized.startswith("subjects/") and normalized.endswith(".json"):
        normalized = normalized[len("subjects/") : -len(".json")]
    kind = normalized.split("/", 1)[0] if "/" in normalized else ""
    prefix = f"{kind}." if kind else ""
    leaf = (
        field_or_predicate[len(prefix) :]
        if prefix and field_or_predicate.startswith(prefix)
        else field_or_predicate
    )
    return f"{normalized}#{leaf}"


def shorten_claim_ids_in_data(
    value: Any,
    *,
    preserve_keys: frozenset[str] = frozenset(),
) -> Any:
    """Recursively shorten 32-hex ``CLM-...`` IDs inside JSON-like structures.

    Keys listed in ``preserve_keys`` (such as ``proof`` or cryptographic
    envelopes) are returned untouched.
    """

    if isinstance(value, str):
        if value.startswith("Claim:CLM-") or value.startswith("CLM-"):
            return short_claim_id(value)
        if "CLM-" in value:
            return short_claim_handles_in_text(value)
        return value
    if isinstance(value, Mapping):
        is_fact = "schema_id" in value
        is_literal = value.get("kind") == "literal"
        return {
            key: (
                item
                if (
                    (is_literal and key == "value")
                    or (key in preserve_keys and not (is_fact and key == "value"))
                )
                else shorten_claim_ids_in_data(item, preserve_keys=preserve_keys)
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [shorten_claim_ids_in_data(item, preserve_keys=preserve_keys) for item in value]
    if isinstance(value, tuple):
        return tuple(shorten_claim_ids_in_data(item, preserve_keys=preserve_keys) for item in value)
    return value


__all__ = [
    "CLAIM_ANY_ID_RE",
    "CLAIM_FULL_PATTERN",
    "CLAIM_FULL_RE",
    "CLAIM_HANDLE_HEX",
    "CLAIM_HANDLE_OR_FULL_PATTERN",
    "CLAIM_ID_INPUT_PATTERN",
    "CLAIM_PREFIX_RE",
    "FIELD_SELECTOR_RE",
    "distinguishing_claim_handles",
    "format_slot_ref",
    "is_claim_ref_input",
    "parse_claim_slot_ref",
    "short_claim_handles_in_text",
    "short_claim_id",
    "shorten_claim_ids_in_data",
]
