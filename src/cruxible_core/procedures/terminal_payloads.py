"""A claims terminal's journal records, with their per-item parts in run-free bodies.

A claims terminal journals a ``prepared`` record before its sink and a
resolving record after. Inline, both restated every item: the child receipts
in each record, and in the prepared one the request's items, changes and
extraction receipts, the preparation's per-item paths and unchanged children,
and an item-to-Capture map; the delivered record repeated the receipt's
children. None of those parts names the run, so each is stored as one
content-addressed body cited by digest, and two records citing the same list
share one object. The record keeps what is specific to this run inline (its
verdict, rung, operation key, the request's run header).

:func:`split_terminal_egress_payload` is the writer's step;
:func:`join_terminal_egress_payload` restores the exact inline payload, so a
reader sees one shape whichever was journaled (records written before the
split are inline and pass through unchanged).

The item-to-Capture map (``evidence``) is mostly a restatement: an item whose
cited Capture is its extraction receipt's ``value.capture_digest`` needs no
entry. Only the items whose Capture is not their receipt's (a Subject item,
which carries no receipt) are kept as overrides, beside the list of the items
the map held; the join restores the whole map. Both are run-free, so they are
one body (``evidence_digest``): an unchanged terminal cites the body stored
before rather than restating a per-item list each run. Records journaled
before held them inline (``evidence_overrides`` and ``evidence_items``) and
keep that reader.
"""

from __future__ import annotations

import json
import zlib
from collections.abc import Callable, Mapping
from typing import Any, cast

from cruxible_client.contracts.canonical import CanonicalValue, canonical_bytes
from cruxible_client.contracts.cas_contracts import BodyAccessContext
from cruxible_client.contracts.errors import CanonicalEncodingError, CasError
from cruxible_core.exhaust.payloads import UnavailablePayload

TERMINAL_CHILDREN_V1 = "playbill-terminal-children-v1"
#: Children list with per-run ``reobserving_capture_digest`` and ``reobserved_at``
#: factored into the record header's capture/timestamp slot tables.
TERMINAL_CHILDREN_V2 = "playbill-terminal-children-v2"
TERMINAL_REQUEST_ITEMS_V1 = "playbill-terminal-request-items-v1"
#: The same parts with each distinct extraction receipt held once (items name
#: it by index) and an absence witness's run id left to the record's request
#: header, which delivery requires it to equal: an unchanged terminal's items
#: (an absence reconfirmed every complete run) are then the body stored before.
TERMINAL_REQUEST_ITEMS_V2 = "playbill-terminal-request-items-v2"
#: Request items with per-run ``capture_digest`` values (extraction/capture/
#: measured/derived receipts and absence witnesses) factored into the record
#: header's indexed capture table so identical reducer output under a fresh
#: Capture reuses the exact existing CAS body (0 new per-item CAS blobs).
TERMINAL_REQUEST_ITEMS_V3 = "playbill-terminal-request-items-v3"
TERMINAL_PREPARED_ITEMS_V1 = "playbill-terminal-prepared-items-v1"
#: Prepared items with ``unchanged`` child ``reobserving_capture_digest`` and
#: ``reobserved_at`` factored into the record header's slot tables.
TERMINAL_PREPARED_ITEMS_V2 = "playbill-terminal-prepared-items-v2"
TERMINAL_RECEIPT_CHILDREN_V1 = "playbill-terminal-receipt-children-v1"
#: Delivered receipt children with ``reobserving_capture_digest`` and
#: ``reobserved_at`` factored into the record header's slot tables.
TERMINAL_RECEIPT_CHILDREN_V2 = "playbill-terminal-receipt-children-v2"
#: The items an item-to-Capture map held and the entries its receipts do not
#: restore: run-free, so an unchanged terminal's is the body stored before.
TERMINAL_EVIDENCE_V1 = "playbill-terminal-evidence-v1"
#: Evidence override map whose Capture digests reference the record header's
#: indexed capture table (so Subject-only overrides also deduplicate across
#: fresh Captures).
TERMINAL_EVIDENCE_V2 = "playbill-terminal-evidence-v2"
#: Overflow table when a terminal cites more than ``_INLINE_CAPTURE_TABLE_MAX``
#: distinct Captures, keeping the journal record header O(1) while unchanged
#: multi-capture runs deduplicate the table body too.
TERMINAL_CAPTURE_TABLE_V1 = "playbill-terminal-capture-table-v1"

#: These additive versions permit plain or compact canonical JSON. The header
#: still cites the digest of the exact stored bytes in either case.
TERMINAL_REQUEST_ITEMS_V4 = "playbill-terminal-request-items-v4"
TERMINAL_PREPARED_ITEMS_V3 = "playbill-terminal-prepared-items-v3"
TERMINAL_CHILDREN_V3 = "playbill-terminal-children-v3"
TERMINAL_RECEIPT_CHILDREN_V3 = "playbill-terminal-receipt-children-v3"
TERMINAL_EVIDENCE_V3 = "playbill-terminal-evidence-v3"
TERMINAL_CAPTURE_TABLE_V2 = "playbill-terminal-capture-table-v2"

#: Distinct Capture digests kept inline in the record header before overflowing
#: into a ``TERMINAL_CAPTURE_TABLE_V2`` body.
_INLINE_CAPTURE_TABLE_MAX = 32

#: The request fields that grow with the terminal's items.
_REQUEST_ITEM_FIELDS = ("items", "claims_changes", "claims_evidence")
#: The preparation fields that grow with the terminal's items.
_PREPARED_ITEM_FIELDS = ("item_paths", "unchanged")


class TerminalPayloadError(ValueError):
    """A split terminal record cites a body that does not restore it."""


class _SlotTable:
    """Deterministic insertion-ordered interning table for per-run header slots."""

    def __init__(self) -> None:
        self.values: list[str] = []
        self._index: dict[str, int] = {}

    def intern(self, value: str) -> int:
        existing = self._index.get(value)
        if existing is not None:
            return existing
        slot = len(self.values)
        self._index[value] = slot
        self.values.append(value)
        return slot


def _slot_value(table: list[str] | None, slot: object, *, label: str) -> str:
    if (
        table is None
        or isinstance(slot, bool)
        or not isinstance(slot, int)
        or not 0 <= slot < len(table)
    ):
        raise TerminalPayloadError(f"a split terminal record names no such {label} slot")
    return table[slot]


def _factor_absence(
    absence: Mapping[str, Any],
    *,
    run_id: object,
    captures: _SlotTable,
) -> dict[str, Any]:
    factored: dict[str, Any] = {}
    for key, value in absence.items():
        if key == "run_id" and value == run_id:
            continue
        if key == "capture" and isinstance(value, str):
            factored["capture_slot"] = captures.intern(value)
        elif (
            key == "members" and isinstance(value, list) and all(isinstance(v, str) for v in value)
        ):
            factored["member_slots"] = [captures.intern(v) for v in value]
        else:
            factored[key] = value
    return factored


def _restore_absence(
    absence: Mapping[str, Any],
    *,
    run_id: object,
    captures: list[str] | None,
) -> dict[str, Any]:
    restored: dict[str, Any] = {}
    for key, value in absence.items():
        if key == "capture_slot":
            restored["capture"] = _slot_value(captures, value, label="capture")
        elif key == "member_slots":
            if not isinstance(value, list):
                raise TerminalPayloadError("a split terminal record's member_slots is malformed")
            restored["members"] = [_slot_value(captures, item, label="capture") for item in value]
        else:
            restored[key] = value
    if "run_id" not in restored:
        restored["run_id"] = run_id
    return restored


def _factor_receipt_value(value: object, *, captures: _SlotTable) -> object:
    if not isinstance(value, Mapping):
        return value
    factored = dict(value)
    if isinstance(factored.get("capture_digest"), str):
        factored["capture_slot"] = captures.intern(factored.pop("capture_digest"))
    extractions = factored.get("extractions")
    if isinstance(extractions, list):
        factored["extractions"] = [
            _factor_receipt_value(item, captures=captures) for item in extractions
        ]
    return factored


def _restore_receipt_value(value: object, *, captures: list[str] | None) -> object:
    if not isinstance(value, Mapping):
        return value
    restored = dict(value)
    if "capture_slot" in restored:
        restored["capture_digest"] = _slot_value(
            captures, restored.pop("capture_slot"), label="capture"
        )
    extractions = restored.get("extractions")
    if isinstance(extractions, list):
        restored["extractions"] = [
            _restore_receipt_value(item, captures=captures) for item in extractions
        ]
    return restored


def _factor_claims_changes(
    changes: object,
    *,
    run_id: object,
    captures: _SlotTable,
) -> object:
    if not isinstance(changes, Mapping):
        return changes
    factored: dict[str, Any] = {}
    for key in sorted(changes, key=lambda item: str(item).encode("utf-8")):
        change = changes[key]
        if isinstance(change, Mapping) and isinstance(change.get("witness"), Mapping):
            factored[str(key)] = {
                **change,
                "witness": _factor_absence(change["witness"], run_id=run_id, captures=captures),
            }
        else:
            factored[str(key)] = change
    return factored


def _restore_claims_changes(
    changes: object,
    *,
    run_id: object,
    captures: list[str] | None,
) -> object:
    if not isinstance(changes, Mapping):
        return changes
    restored: dict[str, Any] = {}
    for key, change in changes.items():
        if isinstance(change, Mapping) and isinstance(change.get("witness"), Mapping):
            witness = change["witness"]
            if "capture_slot" in witness or "member_slots" in witness or "run_id" not in witness:
                restored[key] = {
                    **change,
                    "witness": _restore_absence(witness, run_id=run_id, captures=captures),
                }
                continue
        restored[key] = change
    return restored


def _factor_child_list(
    children: list[Any],
    *,
    captures: _SlotTable,
    reobserved_ats: _SlotTable,
) -> list[Any]:
    factored: list[Any] = []
    for child in children:
        if not isinstance(child, Mapping):
            factored.append(child)
            continue
        has_cap = isinstance(child.get("reobserving_capture_digest"), str)
        has_at = isinstance(child.get("reobserved_at"), str)
        if not has_cap and not has_at:
            factored.append(dict(child))
            continue
        entry = dict(child)
        if has_cap:
            entry["reobserving_capture_slot"] = captures.intern(
                entry.pop("reobserving_capture_digest")
            )
        if has_at:
            entry["reobserved_at_slot"] = reobserved_ats.intern(entry.pop("reobserved_at"))
        factored.append(entry)
    return factored


def _restore_child_list(
    children: object,
    *,
    captures: list[str] | None,
    reobserved_ats: list[str] | None,
) -> list[Any]:
    if not isinstance(children, list):
        raise TerminalPayloadError("a split terminal record's children are malformed")
    restored: list[Any] = []
    for child in children:
        if not isinstance(child, Mapping):
            restored.append(child)
            continue
        entry = dict(child)
        if "reobserving_capture_slot" in entry:
            entry["reobserving_capture_digest"] = _slot_value(
                captures, entry.pop("reobserving_capture_slot"), label="capture"
            )
        if "reobserved_at_slot" in entry:
            entry["reobserved_at"] = _slot_value(
                reobserved_ats, entry.pop("reobserved_at_slot"), label="reobserved_at"
            )
        restored.append(entry)
    return restored


def splits_terminal_egress(payload: object) -> bool:
    """Whether a ``terminal_egress`` payload is journaled split: a claims terminal's."""

    return isinstance(payload, Mapping) and payload.get("kind") == "claims"


def _cited_capture(receipt: object) -> object:
    value = receipt.get("value") if isinstance(receipt, Mapping) else None
    return value.get("capture_digest") if isinstance(value, Mapping) else None


def split_terminal_egress_payload(
    payload: Mapping[str, Any],
    *,
    store: Callable[[bytes], str],
) -> dict[str, Any]:
    """Move a claims terminal record's per-item parts into bodies; return the record.

    ``store`` lands the encoded bytes and returns their digest. Per-run Capture
    digests and ``reobserved_at`` timestamps are factored into indexed slot
    tables on the record header so repeated runs with identical reducer output
    bytes reuse the exact existing per-item CAS bodies. A payload that is not a
    claims terminal's, or is already split, is returned as it is.
    """

    if not splits_terminal_egress(payload) or "children_digest" in payload:
        return dict(payload)
    split = dict(payload)
    captures = _SlotTable()
    reobserved_ats = _SlotTable()

    original_request = split.get("request")
    if isinstance(original_request, Mapping) and all(
        field in original_request for field in _REQUEST_ITEM_FIELDS
    ):
        moved = _REQUEST_ITEM_FIELDS
        header = {key: value for key, value in original_request.items() if key not in moved}
        run_id = original_request.get("run_id")
        factored_receipts = _run_free_receipts_v3(
            original_request["claims_evidence"], run_id, captures=captures
        )
        factored_changes = _factor_claims_changes(
            original_request["claims_changes"], run_id=run_id, captures=captures
        )
        header["items_digest"] = store(
            encode_terminal_body(
                {
                    "tag": TERMINAL_REQUEST_ITEMS_V4,
                    "items": original_request["items"],
                    "claims_changes": factored_changes,
                    **factored_receipts,
                }
            )
        )
        split["request"] = header

    prepared = split.get("prepared")
    if isinstance(prepared, Mapping) and "item_paths" in prepared:
        header = {key: value for key, value in prepared.items() if key not in _PREPARED_ITEM_FIELDS}
        prepared_body: dict[str, Any] = {
            "tag": TERMINAL_PREPARED_ITEMS_V3,
            "item_paths": prepared["item_paths"],
        }
        if "unchanged" in prepared:
            unchanged = prepared["unchanged"]
            if isinstance(unchanged, list):
                factored_unchanged = _factor_child_list(
                    unchanged, captures=captures, reobserved_ats=reobserved_ats
                )
                prepared_body["unchanged"] = factored_unchanged
            else:
                prepared_body["unchanged"] = unchanged
        header["items_digest"] = store(encode_terminal_body(prepared_body))
        split["prepared"] = header

    evidence = split.pop("evidence", None)
    if isinstance(evidence, Mapping):
        receipts = (
            original_request.get("claims_evidence")
            if isinstance(original_request, Mapping)
            else None
        )
        receipts = receipts if isinstance(receipts, Mapping) else {}
        listed_items = sorted(evidence, key=lambda key: str(key).encode("utf-8"))
        raw_overrides = {
            key: evidence[key]
            for key in listed_items
            if _cited_capture(receipts.get(key)) != evidence[key]
        }
        if not all(isinstance(value, str) for value in raw_overrides.values()):
            raise TerminalPayloadError("a terminal evidence override must name a Capture")
        split["evidence_digest"] = store(
            encode_terminal_body(
                {
                    "tag": TERMINAL_EVIDENCE_V3,
                    "items": listed_items,
                    "overrides": {
                        key: captures.intern(value) for key, value in raw_overrides.items()
                    },
                }
            )
        )

    receipt = split.get("receipt")
    if isinstance(receipt, Mapping) and isinstance(receipt.get("children"), list):
        header = {key: value for key, value in receipt.items() if key != "children"}
        factored_receipt_children = _factor_child_list(
            receipt["children"], captures=captures, reobserved_ats=reobserved_ats
        )
        header["children_digest"] = store(
            encode_terminal_body(
                {
                    "tag": TERMINAL_RECEIPT_CHILDREN_V3,
                    "children": factored_receipt_children,
                }
            )
        )
        split["receipt"] = header

    children = split.pop("children", None)
    if isinstance(children, list):
        factored_children = _factor_child_list(
            children, captures=captures, reobserved_ats=reobserved_ats
        )
        split["children_digest"] = store(
            encode_terminal_body({"tag": TERMINAL_CHILDREN_V3, "children": factored_children})
        )

    if captures.values:
        if len(captures.values) <= _INLINE_CAPTURE_TABLE_MAX:
            split["capture_digests"] = captures.values
        else:
            split["capture_digests_digest"] = store(
                encode_terminal_body(
                    {
                        "tag": TERMINAL_CAPTURE_TABLE_V2,
                        "capture_digests": captures.values,
                    }
                )
            )
    if reobserved_ats.values:
        split["reobserved_ats"] = reobserved_ats.values
    return split


def _run_free_receipts_v3(
    evidence: object,
    run_id: object,
    *,
    captures: _SlotTable,
) -> dict[str, Any]:
    """Each distinct receipt once, with capture digests indexed into ``captures`` and
    same-run absence witness ``run_id`` omitted; items name their receipt by index."""

    receipts: list[Any] = []
    index: dict[bytes, int] = {}
    named: dict[str, int] = {}
    items = evidence if isinstance(evidence, Mapping) else {}
    for key in sorted(items, key=lambda item: str(item).encode("utf-8")):
        receipt = items[key]
        held: Any = receipt
        if isinstance(receipt, Mapping):
            transformed = dict(receipt)
            if "value" in transformed:
                transformed["value"] = _factor_receipt_value(
                    transformed["value"], captures=captures
                )
            absence = transformed.get("absence")
            if isinstance(absence, Mapping):
                transformed["absence"] = _factor_absence(absence, run_id=run_id, captures=captures)
            held = transformed
        encoded = canonical_bytes(held)
        if encoded not in index:
            index[encoded] = len(receipts)
            receipts.append(held)
        named[str(key)] = index[encoded]
    return {"receipts": receipts, "claims_evidence": named}


def _restored_receipts(body: dict[str, Any], run_id: object) -> dict[str, Any]:
    """Frozen v2 receipt table reader."""

    receipts = body.pop("receipts")
    named = body.pop("claims_evidence")
    if not isinstance(receipts, list) or not isinstance(named, Mapping):
        raise TerminalPayloadError("a split terminal record's receipts are malformed")
    evidence: dict[str, Any] = {}
    for key, position in named.items():
        if (
            isinstance(position, bool)
            or not isinstance(position, int)
            or not 0 <= position < len(receipts)
        ):
            raise TerminalPayloadError("a split terminal record names no such receipt")
        receipt = receipts[position]
        absence = receipt.get("absence") if isinstance(receipt, Mapping) else None
        if isinstance(absence, Mapping) and "run_id" not in absence:
            receipt = {**receipt, "absence": {**absence, "run_id": run_id}}
        evidence[key] = receipt
    return {**body, "claims_evidence": evidence}


def _restored_receipts_v3(
    body: dict[str, Any],
    run_id: object,
    *,
    captures: list[str] | None,
) -> dict[str, Any]:
    """v3 receipt and change-witness table reader restoring capture slots."""

    receipts = body.pop("receipts")
    named = body.pop("claims_evidence")
    if not isinstance(receipts, list) or not isinstance(named, Mapping):
        raise TerminalPayloadError("a split terminal record's receipts are malformed")
    restored_table: list[Any] = []
    for receipt in receipts:
        if isinstance(receipt, Mapping):
            entry = dict(receipt)
            if "value" in entry:
                entry["value"] = _restore_receipt_value(entry["value"], captures=captures)
            absence = entry.get("absence")
            if isinstance(absence, Mapping):
                entry["absence"] = _restore_absence(absence, run_id=run_id, captures=captures)
            restored_table.append(entry)
        else:
            restored_table.append(receipt)
    evidence: dict[str, Any] = {}
    for key, position in named.items():
        if (
            isinstance(position, bool)
            or not isinstance(position, int)
            or not 0 <= position < len(restored_table)
        ):
            raise TerminalPayloadError("a split terminal record names no such receipt")
        evidence[key] = restored_table[position]
    if "claims_changes" in body:
        body["claims_changes"] = _restore_claims_changes(
            body["claims_changes"], run_id=run_id, captures=captures
        )
    return {**body, "claims_evidence": evidence}


#: Prefix for zlib-compressed canonical JSON split bodies.
_COMPRESSED_BODY_MAGIC = b"cruxible-z1\n"
_COMPRESS_THRESHOLD_BYTES = 4096


def _encode_compact_body(raw: bytes) -> bytes:
    """Compress canonical split bodies over 4 KB when smaller; leave small bodies plain JSON."""

    if len(raw) <= _COMPRESS_THRESHOLD_BYTES:
        return raw
    compressed = _COMPRESSED_BODY_MAGIC + zlib.compress(raw, level=6)
    return compressed if len(compressed) < len(raw) else raw


def _decode_compact_body(content: bytes) -> bytes:
    if content.startswith(_COMPRESSED_BODY_MAGIC):
        try:
            return zlib.decompress(content[len(_COMPRESSED_BODY_MAGIC) :])
        except zlib.error as exc:
            raise TerminalPayloadError("compressed split body is corrupt") from exc
    return content


def _body(
    read_body: Callable[[str], bytes],
    digest: object,
    *,
    tag: str,
    allow_compressed: bool = False,
) -> dict[str, Any]:
    if not isinstance(digest, str):
        raise TerminalPayloadError(f"a split terminal record names no {tag} body")
    raw = read_body(digest)
    content = _decode_compact_body(raw) if allow_compressed else raw
    value = json.loads(content)
    if not isinstance(value, dict) or value.get("tag") != tag or canonical_bytes(value) != content:
        raise TerminalPayloadError(f"a split terminal record's {tag} body is not canonical")
    value.pop("tag")
    return value


# Bound expansion for new terminal formats only. Larger values remain readable
# as plain JSON, including records written before compact storage.
_MAX_TERMINAL_EXPANSION = 128 * 1024 * 1024


def encode_terminal_body(value: Mapping[str, Any]) -> bytes:
    """Encode a compact-capable split body before the CAS computes its digest."""

    return _encode_terminal_bytes(canonical_bytes(value))


def terminal_record_overflow(value: Mapping[str, Any]) -> bytes | None:
    """Keep small records in the journal and encode larger ones for the CAS."""

    raw = canonical_bytes(value)
    return _encode_terminal_bytes(raw) if len(raw) > _COMPRESS_THRESHOLD_BYTES else None


def _encode_terminal_bytes(raw: bytes) -> bytes:
    return _encode_compact_body(raw) if len(raw) <= _MAX_TERMINAL_EXPANSION else raw


def read_terminal_body(
    read_body: Callable[[str], bytes],
    digest: object,
    *,
    tag: str,
    frozen: tuple[str, ...] = (),
) -> tuple[str, dict[str, Any]]:
    """Verify one body once. Only the current tag permits a single zlib stream."""

    if not isinstance(digest, str):
        raise TerminalPayloadError(f"a split terminal record names no {tag} body")
    content = read_body(digest)
    compressed = content.startswith(_COMPRESSED_BODY_MAGIC)
    if compressed:
        stream = zlib.decompressobj()
        try:
            content = stream.decompress(
                content[len(_COMPRESSED_BODY_MAGIC) :], _MAX_TERMINAL_EXPANSION + 1
            )
        except zlib.error as exc:
            raise TerminalPayloadError("compressed terminal body is corrupt") from exc
        if len(content) > _MAX_TERMINAL_EXPANSION or not stream.eof or stream.unused_data:
            raise TerminalPayloadError("compressed terminal body is oversized or corrupt")
    try:
        value = json.loads(content)
        canonical = canonical_bytes(value)
    except (CanonicalEncodingError, RecursionError, ValueError) as exc:
        raise TerminalPayloadError(f"a split terminal record's {tag} body is malformed") from exc
    actual = value.get("tag") if isinstance(value, dict) else None
    if not isinstance(actual, str) or (actual != tag and (compressed or actual not in frozen)):
        raise TerminalPayloadError(f"a split terminal record expected a {tag} body")
    if canonical != content:
        raise TerminalPayloadError(f"a split terminal record's {tag} body is not canonical")
    value.pop("tag")
    return actual, value


def join_terminal_egress_payload(
    payload: object,
    read_body: Callable[[str], bytes],
) -> object:
    """The exact inline payload of a ``terminal_egress`` record, either shape.

    ``read_body`` returns the verified CAS bytes of a digest. An inline record
    (any terminal kind, or one written before the split) is returned as is.
    Frozen bodies must be plain JSON. Only additive tags allow compression.
    """

    if not isinstance(payload, Mapping) or not _is_split(payload):
        return payload
    joined = dict(payload)

    captures: list[str] | None = None
    if "capture_digests" in joined:
        raw_captures = joined.pop("capture_digests")
        if not isinstance(raw_captures, list) or not all(
            isinstance(item, str) for item in raw_captures
        ):
            raise TerminalPayloadError("a split terminal record's capture_digests is malformed")
        captures = list(raw_captures)
    elif "capture_digests_digest" in joined:
        _, table_body = read_terminal_body(
            read_body,
            joined.pop("capture_digests_digest"),
            tag=TERMINAL_CAPTURE_TABLE_V2,
            frozen=(TERMINAL_CAPTURE_TABLE_V1,),
        )
        raw_captures = table_body.get("capture_digests")
        if not isinstance(raw_captures, list) or not all(
            isinstance(item, str) for item in raw_captures
        ):
            raise TerminalPayloadError("a split terminal record's capture table is malformed")
        captures = list(raw_captures)

    reobserved_ats: list[str] | None = None
    if "reobserved_ats" in joined:
        raw_ats = joined.pop("reobserved_ats")
        if not isinstance(raw_ats, list) or not all(isinstance(item, str) for item in raw_ats):
            raise TerminalPayloadError("a split terminal record's reobserved_ats is malformed")
        reobserved_ats = list(raw_ats)

    if "children_digest" in joined:
        tagged, body = read_terminal_body(
            read_body,
            joined.pop("children_digest"),
            tag=TERMINAL_CHILDREN_V3,
            frozen=(TERMINAL_CHILDREN_V1, TERMINAL_CHILDREN_V2),
        )
        joined["children"] = (
            body["children"]
            if tagged == TERMINAL_CHILDREN_V1
            else _restore_child_list(
                body.get("children"), captures=captures, reobserved_ats=reobserved_ats
            )
        )

    request = joined.get("request")
    if isinstance(request, Mapping) and "items_digest" in request:
        restored = {key: value for key, value in request.items() if key != "items_digest"}
        tagged, body = read_terminal_body(
            read_body,
            request["items_digest"],
            tag=TERMINAL_REQUEST_ITEMS_V4,
            frozen=(
                TERMINAL_REQUEST_ITEMS_V1,
                TERMINAL_REQUEST_ITEMS_V2,
                TERMINAL_REQUEST_ITEMS_V3,
            ),
        )
        if tagged == TERMINAL_REQUEST_ITEMS_V1:
            restored.update(body)
        elif tagged == TERMINAL_REQUEST_ITEMS_V2:
            restored.update(_restored_receipts(body, restored.get("run_id")))
        else:
            restored.update(_restored_receipts_v3(body, restored.get("run_id"), captures=captures))
        joined["request"] = restored

    prepared = joined.get("prepared")
    if isinstance(prepared, Mapping) and "items_digest" in prepared:
        restored = {key: value for key, value in prepared.items() if key != "items_digest"}
        tagged, body = read_terminal_body(
            read_body,
            prepared["items_digest"],
            tag=TERMINAL_PREPARED_ITEMS_V3,
            frozen=(TERMINAL_PREPARED_ITEMS_V1, TERMINAL_PREPARED_ITEMS_V2),
        )
        if tagged != TERMINAL_PREPARED_ITEMS_V1 and isinstance(body.get("unchanged"), list):
            body["unchanged"] = _restore_child_list(
                body["unchanged"], captures=captures, reobserved_ats=reobserved_ats
            )
        restored.update(body)
        joined["prepared"] = restored

    if "evidence_digest" in joined or "evidence_overrides" in joined:
        if "evidence_digest" in joined:
            tagged, body = read_terminal_body(
                read_body,
                joined.pop("evidence_digest"),
                tag=TERMINAL_EVIDENCE_V3,
                frozen=(TERMINAL_EVIDENCE_V1, TERMINAL_EVIDENCE_V2),
            )
            overrides, listed = body.get("overrides"), body.get("items")
            if tagged != TERMINAL_EVIDENCE_V1:
                if not isinstance(overrides, Mapping):
                    raise TerminalPayloadError("a split terminal record's evidence is malformed")
                overrides = {
                    key: _slot_value(captures, slot, label="capture")
                    for key, slot in overrides.items()
                }
        else:  # journaled before the evidence body: both inline
            overrides = joined.pop("evidence_overrides")
            listed = joined.pop("evidence_items", None)
        request = joined.get("request")
        receipts = request.get("claims_evidence") if isinstance(request, Mapping) else None
        if not isinstance(overrides, Mapping) or not isinstance(listed, list):
            raise TerminalPayloadError("a split terminal record's evidence is malformed")
        receipts = receipts if isinstance(receipts, Mapping) else {}
        evidence: dict[str, Any] = {}
        for key in listed:
            value = overrides[key] if key in overrides else _cited_capture(receipts.get(key))
            if not isinstance(value, str):
                raise TerminalPayloadError(
                    "a split terminal record's evidence names no Capture for an item"
                )
            evidence[key] = value
        joined["evidence"] = evidence

    receipt = joined.get("receipt")
    if isinstance(receipt, Mapping) and "children_digest" in receipt:
        restored = {key: value for key, value in receipt.items() if key != "children_digest"}
        tagged, body = read_terminal_body(
            read_body,
            receipt["children_digest"],
            tag=TERMINAL_RECEIPT_CHILDREN_V3,
            frozen=(TERMINAL_RECEIPT_CHILDREN_V1, TERMINAL_RECEIPT_CHILDREN_V2),
        )
        restored["children"] = (
            body["children"]
            if tagged == TERMINAL_RECEIPT_CHILDREN_V1
            else _restore_child_list(
                body.get("children"), captures=captures, reobserved_ats=reobserved_ats
            )
        )
        joined["receipt"] = restored
    return joined


def join_terminal_egress_read(
    payload: CanonicalValue | UnavailablePayload,
    bodies: Any,
    *,
    access: BodyAccessContext,
) -> CanonicalValue | UnavailablePayload:
    """Join a ``terminal_egress`` record's read payload; a lost body is unavailable.

    The bodies a split record cites are exhaust, like the record's own payload:
    one lost to a crash or damage makes the record's payload unavailable, the
    same typed answer ``read_payload`` gives for a lost payload.
    """

    return _join_read(join_terminal_egress_payload, payload, bodies, access=access)


def _join_read(
    join: Callable[[object, Callable[[str], bytes]], object],
    payload: CanonicalValue | UnavailablePayload,
    bodies: Any,
    *,
    access: BodyAccessContext,
) -> CanonicalValue | UnavailablePayload:
    if isinstance(payload, UnavailablePayload):
        return payload
    missing: list[str] = []

    def read(digest: str) -> bytes:
        try:
            return bytes(bodies.read(digest, access=access))
        except (CasError, OSError):
            missing.append(digest)
            raise

    try:
        return cast(CanonicalValue, join(payload, read))
    except (CasError, OSError):
        return UnavailablePayload(missing[-1])


#: A derived Source request's value, run-free, cited by its journal record.
DERIVED_SOURCE_REQUEST_BODY_V1 = "playbill-derived-source-request-body-v1"
#: Additive v2 derived Source request body: identical JSON when <= 4 KB, or
#: ``cruxible-z1`` zlib-compressed canonical JSON when > 4 KB.
DERIVED_SOURCE_REQUEST_BODY_V2 = "playbill-derived-source-request-body-v2"


def split_derived_source_request(
    payload: Mapping[str, Any], *, store: Callable[[bytes], str]
) -> dict[str, Any]:
    """Move a ``source_request_derived`` record's request value into a run-free body.

    The request (a fetch's coordinates, a component list) grows with what the
    call asks for and is a function of the run's inputs; the record keeps its
    run binding and ``request_digest`` inline.
    """

    if "request" not in payload:
        return dict(payload)
    split = {key: value for key, value in payload.items() if key != "request"}
    raw = canonical_bytes({"tag": DERIVED_SOURCE_REQUEST_BODY_V2, "request": payload["request"]})
    split["request_body_digest"] = store(_encode_compact_body(raw))
    return split


def join_derived_source_request(payload: object, read_body: Callable[[str], bytes]) -> object:
    """The exact inline ``source_request_derived`` payload, either shape (v1 or v2)."""

    if not isinstance(payload, Mapping) or "request_body_digest" not in payload:
        return payload
    digest = payload["request_body_digest"]
    if not isinstance(digest, str):
        raise TerminalPayloadError(
            f"a split terminal record names no {DERIVED_SOURCE_REQUEST_BODY_V2} body"
        )
    raw = read_body(digest)
    compressed = raw.startswith(_COMPRESSED_BODY_MAGIC)
    content = _decode_compact_body(raw) if compressed else raw
    value = json.loads(content)
    if not isinstance(value, dict):
        raise TerminalPayloadError("derived source request body is not an object")
    tag = value.get("tag")
    expected_tags = (
        (DERIVED_SOURCE_REQUEST_BODY_V2,)
        if compressed
        else (DERIVED_SOURCE_REQUEST_BODY_V1, DERIVED_SOURCE_REQUEST_BODY_V2)
    )
    if tag not in expected_tags or canonical_bytes(value) != content:
        raise TerminalPayloadError("derived source request body is not canonical")
    joined = {key: value for key, value in payload.items() if key != "request_body_digest"}
    joined["request"] = value["request"]
    return joined


def join_derived_source_request_read(
    payload: CanonicalValue | UnavailablePayload,
    bodies: Any,
    *,
    access: BodyAccessContext,
) -> CanonicalValue | UnavailablePayload:
    """Join a ``source_request_derived`` read; a lost request body is unavailable."""

    return _join_read(join_derived_source_request, payload, bodies, access=access)


def _is_split(payload: Mapping[str, Any]) -> bool:
    request, prepared, receipt = (payload.get(key) for key in ("request", "prepared", "receipt"))
    return (
        "children_digest" in payload
        or "evidence_digest" in payload
        or "evidence_overrides" in payload
        or (isinstance(request, Mapping) and "items_digest" in request)
        or (isinstance(prepared, Mapping) and "items_digest" in prepared)
        or (isinstance(receipt, Mapping) and "children_digest" in receipt)
    )


#: One invocation's associated (field, Capture) pairs: run-free, cited by digest.
ASSOCIATION_MEMBERS_BODY_V1 = "playbill-source-capture-association-members-v1"
ASSOCIATION_MEMBERS_BODY_V2 = "playbill-source-capture-association-members-v2"


def split_source_capture_associations(
    associations: list[dict[str, Any]], *, store: Callable[[bytes], str]
) -> list[dict[str, Any]]:
    """A finalize record's associations, grouped per invocation with their pairs in a body.

    The occurrence path and invocation receipt are this run's binding and stay
    inline, one entry per invocation; the (field, Capture) pairs are a run-free
    body an unchanged run reproduces, so the record does not grow with the
    Captures a call fetched.
    """

    groups: dict[tuple[str, str], list[list[str]]] = {}
    for item in associations:
        key = (str(item["occurrence_path"]), str(item["invocation_receipt_digest"]))
        groups.setdefault(key, []).append([str(item["field"]), str(item["capture_digest"])])
    return [
        {
            "occurrence_path": path,
            "invocation_receipt_digest": receipt,
            "count": len(members),
            "members_digest": store(
                encode_terminal_body({"tag": ASSOCIATION_MEMBERS_BODY_V2, "members": members})
            ),
        }
        for (path, receipt), members in sorted(
            groups.items(), key=lambda item: (item[0][0].encode("utf-8"), item[0][1])
        )
    ]


def join_source_capture_associations(
    final: object, read_body: Callable[[str], bytes]
) -> list[dict[str, Any]]:
    """A finalize record's associations as flat entries, either shape, in path/field order."""

    if not isinstance(final, Mapping):
        return []
    groups = final.get("source_capture_association_groups")
    if not isinstance(groups, list):
        flat = final.get("source_capture_associations", [])
        return list(flat) if isinstance(flat, list) else []
    joined: list[dict[str, Any]] = []
    for group in groups:
        _, body = read_terminal_body(
            read_body,
            group["members_digest"],
            tag=ASSOCIATION_MEMBERS_BODY_V2,
            frozen=(ASSOCIATION_MEMBERS_BODY_V1,),
        )
        if len(body["members"]) != group["count"]:
            raise TerminalPayloadError("an association group's count differs from its body")
        joined.extend(
            {
                "tag": "playbill-procedure-source-capture-association-v1",
                "occurrence_path": group["occurrence_path"],
                "field": field,
                "invocation_receipt_digest": group["invocation_receipt_digest"],
                "capture_digest": capture,
            }
            for field, capture in body["members"]
        )
    return sorted(
        joined,
        key=lambda item: (item["occurrence_path"].encode("utf-8"), item["field"].encode("utf-8")),
    )


#: Frozen v10 (inline) and v11 (single CAS-ref) admission_bound tags, plus
#: additive v12 (split coordinate-free Line commitments + per-coordinate inputs).
ADMISSION_BOUND_PAYLOAD_V10_TAG = "playbill-procedure-admission-bound-payload-v10"
ADMISSION_BOUND_PAYLOAD_V11_TAG = "playbill-procedure-admission-bound-payload-v11"
ADMISSION_BOUND_PAYLOAD_V12_TAG = "playbill-procedure-admission-bound-payload-v12"
ADMISSION_STATIC_COMMITMENTS_V1_TAG = "playbill-procedure-admission-static-commitments-v1"
ADMISSION_LINE_COMMITMENTS_V1_TAG = "playbill-procedure-admission-line-commitments-v1"
ADMISSION_COORD_COMMITMENTS_V1_TAG = "playbill-procedure-admission-coord-commitments-v1"

#: Coordinate-free Line+Procedure static fields shared across every generation
#: of the same Line version (factored into ``line_commitments_digest`` in v12).
_ADMISSION_LINE_STATIC_FIELDS = (
    "full_pins",
    "node_pin_sets",
    "budget",
    "hard_caps",
    "resolved_provider_bindings",
    "selection_decision",
)
#: Per-coordinate input lists (factored into ``static_commitments_digest`` in v12).
_ADMISSION_COORD_STATIC_FIELDS = (
    "accepted_state_inputs",
    "landed_capture_inputs",
    "exhaust_inputs",
)
#: Large static admission fields factored into the run-free CAS body in v11.
_ADMISSION_STATIC_FIELDS = (*_ADMISSION_LINE_STATIC_FIELDS, *_ADMISSION_COORD_STATIC_FIELDS)
#: Per-occurrence fields that stay on the admission record and are re-attached
#: onto the static acquisition plan when reconstructing v10 from v11.
_ACQUISITION_PLAN_OCCURRENCE_FIELDS = ("occurrence_id", "occurrence_evaluation_time")
#: Per-coordinate and per-occurrence fields excluded from v12's coordinate-free
#: acquisition plan body and restored from ``admission`` on join.
_ACQUISITION_PLAN_V12_HEADER_FIELDS = (
    "accepted_coordinate",
    "occurrence_id",
    "occurrence_evaluation_time",
)


def split_admission_bound_payload(
    payload: Mapping[str, Any], *, store: Callable[[bytes], str]
) -> dict[str, Any]:
    """Split an admission_bound payload into coordinate-free Line commitments and
    per-coordinate inputs (v12).

    ``line_commitments_digest`` carries no ``run_id``, ``admitted_at``,
    ``accepted_coordinate``, ``occurrence_id``, or ``occurrence_evaluation_time``,
    so every run of the same Line version across changing generations shares one
    CAS object. ``static_commitments_digest`` carries the per-coordinate state
    input list and material manifest so runs at the same coordinate also share it.
    """

    if payload.get("tag") != ADMISSION_BOUND_PAYLOAD_V10_TAG:
        return dict(payload)
    admission = payload.get("admission")
    if not isinstance(admission, Mapping):
        return dict(payload)
    admission_line = {
        key: admission[key] for key in _ADMISSION_LINE_STATIC_FIELDS if key in admission
    }
    admission_coord = {
        key: admission[key] for key in _ADMISSION_COORD_STATIC_FIELDS if key in admission
    }
    admission_inline = {
        key: value for key, value in admission.items() if key not in _ADMISSION_STATIC_FIELDS
    }
    plan = payload.get("acquisition_plan")
    plan_line: dict[str, Any] | None = None
    if isinstance(plan, Mapping):
        plan_line = {
            key: value
            for key, value in plan.items()
            if key not in _ACQUISITION_PLAN_V12_HEADER_FIELDS
        }
    line_body: dict[str, Any] = {
        "tag": ADMISSION_LINE_COMMITMENTS_V1_TAG,
        "admission_line": admission_line,
        "acquisition_plan_line": plan_line,
    }
    coord_body: dict[str, Any] = {
        "tag": ADMISSION_COORD_COMMITMENTS_V1_TAG,
        "admission_coord": admission_coord,
        "admission_material_manifest": payload["admission_material_manifest"],
    }
    line_digest = store(_encode_compact_body(canonical_bytes(line_body)))
    coord_digest = store(_encode_compact_body(canonical_bytes(coord_body)))
    return {
        "tag": ADMISSION_BOUND_PAYLOAD_V12_TAG,
        "admission": admission_inline,
        "admission_material_manifest_digest": payload["admission_material_manifest_digest"],
        "acquisition_plan_digest": payload.get("acquisition_plan_digest"),
        "required_reservation_ids": payload.get("required_reservation_ids", []),
        "line_commitments_digest": line_digest,
        "static_commitments_digest": coord_digest,
    }


def join_admission_bound_payload(payload: object, read_body: Callable[[str], bytes]) -> object:
    """Reconstruct a v10-shaped admission_bound payload from v11 or v12; leave v10 untouched."""

    if not isinstance(payload, Mapping):
        return payload
    tag = payload.get("tag")
    if tag == ADMISSION_BOUND_PAYLOAD_V11_TAG:
        static_digest = payload.get("static_commitments_digest")
        if not isinstance(static_digest, str):
            raise TerminalPayloadError(
                "v11 admission_bound payload lacks static_commitments_digest"
            )
        admission_inline = payload.get("admission")
        if not isinstance(admission_inline, Mapping):
            raise TerminalPayloadError("v11 admission_bound payload lacks admission")
        body = _body(read_body, static_digest, tag=ADMISSION_STATIC_COMMITMENTS_V1_TAG)
        admission_static = body.get("admission_static")
        if not isinstance(admission_static, Mapping):
            raise TerminalPayloadError("admission static commitments body lacks admission_static")
        overlap = set(admission_inline) & set(admission_static)
        if overlap:
            raise TerminalPayloadError("v11 admission_bound overlaps its static commitments body")
        admission = {**admission_inline, **admission_static}
        plan_static = body.get("acquisition_plan_static")
        plan: dict[str, Any] | None = None
        if plan_static is not None:
            if not isinstance(plan_static, Mapping):
                raise TerminalPayloadError("admission static commitments plan is malformed")
            plan = {
                **plan_static,
                "occurrence_id": admission.get("occurrence_id"),
                "occurrence_evaluation_time": admission.get("occurrence_evaluation_time"),
            }
        return {
            "tag": ADMISSION_BOUND_PAYLOAD_V10_TAG,
            "admission": admission,
            "admission_material_manifest": body.get("admission_material_manifest"),
            "admission_material_manifest_digest": payload.get("admission_material_manifest_digest"),
            "acquisition_plan": plan,
            "acquisition_plan_digest": payload.get("acquisition_plan_digest"),
            "required_reservation_ids": payload.get("required_reservation_ids", []),
        }
    if tag != ADMISSION_BOUND_PAYLOAD_V12_TAG:
        return payload
    line_digest = payload.get("line_commitments_digest")
    if not isinstance(line_digest, str):
        raise TerminalPayloadError("v12 admission_bound payload lacks line_commitments_digest")
    coord_digest = payload.get("static_commitments_digest")
    if not isinstance(coord_digest, str):
        raise TerminalPayloadError("v12 admission_bound payload lacks static_commitments_digest")
    admission_inline = payload.get("admission")
    if not isinstance(admission_inline, Mapping):
        raise TerminalPayloadError("v12 admission_bound payload lacks admission")
    line_body = _body(
        read_body, line_digest, tag=ADMISSION_LINE_COMMITMENTS_V1_TAG, allow_compressed=True
    )
    coord_body = _body(
        read_body, coord_digest, tag=ADMISSION_COORD_COMMITMENTS_V1_TAG, allow_compressed=True
    )
    admission_line = line_body.get("admission_line")
    admission_coord = coord_body.get("admission_coord")
    if not isinstance(admission_line, Mapping) or not isinstance(admission_coord, Mapping):
        raise TerminalPayloadError("v12 admission commitments bodies are malformed")
    if (
        (set(admission_inline) & set(admission_line))
        or (set(admission_inline) & set(admission_coord))
        or (set(admission_line) & set(admission_coord))
    ):
        raise TerminalPayloadError("v12 admission_bound overlaps its commitment bodies")
    admission = {**admission_inline, **admission_line, **admission_coord}
    plan_line = line_body.get("acquisition_plan_line")
    plan_v12: dict[str, Any] | None = None
    if plan_line is not None:
        if not isinstance(plan_line, Mapping):
            raise TerminalPayloadError("admission line commitments plan is malformed")
        plan_v12 = {
            **plan_line,
            "accepted_coordinate": admission.get("accepted_coordinate"),
            "occurrence_id": admission.get("occurrence_id"),
            "occurrence_evaluation_time": admission.get("occurrence_evaluation_time"),
        }
    return {
        "tag": ADMISSION_BOUND_PAYLOAD_V10_TAG,
        "admission": admission,
        "admission_material_manifest": coord_body.get("admission_material_manifest"),
        "admission_material_manifest_digest": payload.get("admission_material_manifest_digest"),
        "acquisition_plan": plan_v12,
        "acquisition_plan_digest": payload.get("acquisition_plan_digest"),
        "required_reservation_ids": payload.get("required_reservation_ids", []),
    }


def join_admission_bound_read(
    payload: CanonicalValue | UnavailablePayload,
    bodies: Any,
    *,
    access: BodyAccessContext,
) -> CanonicalValue | UnavailablePayload:
    """Join an ``admission_bound`` read; a lost static-commitments body is unavailable."""

    return _join_read(join_admission_bound_payload, payload, bodies, access=access)


__all__ = [
    "ADMISSION_BOUND_PAYLOAD_V10_TAG",
    "ADMISSION_BOUND_PAYLOAD_V11_TAG",
    "ADMISSION_BOUND_PAYLOAD_V12_TAG",
    "ADMISSION_COORD_COMMITMENTS_V1_TAG",
    "ADMISSION_LINE_COMMITMENTS_V1_TAG",
    "ADMISSION_STATIC_COMMITMENTS_V1_TAG",
    "ASSOCIATION_MEMBERS_BODY_V1",
    "ASSOCIATION_MEMBERS_BODY_V2",
    "join_admission_bound_payload",
    "join_admission_bound_read",
    "split_admission_bound_payload",
    "join_source_capture_associations",
    "split_source_capture_associations",
    "DERIVED_SOURCE_REQUEST_BODY_V1",
    "DERIVED_SOURCE_REQUEST_BODY_V2",
    "join_derived_source_request",
    "join_derived_source_request_read",
    "split_derived_source_request",
    "TERMINAL_CAPTURE_TABLE_V1",
    "TERMINAL_CAPTURE_TABLE_V2",
    "TERMINAL_CHILDREN_V1",
    "TERMINAL_CHILDREN_V2",
    "TERMINAL_CHILDREN_V3",
    "TERMINAL_EVIDENCE_V1",
    "TERMINAL_EVIDENCE_V2",
    "TERMINAL_EVIDENCE_V3",
    "TERMINAL_PREPARED_ITEMS_V1",
    "TERMINAL_PREPARED_ITEMS_V2",
    "TERMINAL_PREPARED_ITEMS_V3",
    "TERMINAL_RECEIPT_CHILDREN_V1",
    "TERMINAL_RECEIPT_CHILDREN_V2",
    "TERMINAL_RECEIPT_CHILDREN_V3",
    "TERMINAL_REQUEST_ITEMS_V1",
    "TERMINAL_REQUEST_ITEMS_V2",
    "TERMINAL_REQUEST_ITEMS_V3",
    "TERMINAL_REQUEST_ITEMS_V4",
    "TerminalPayloadError",
    "encode_terminal_body",
    "terminal_record_overflow",
    "read_terminal_body",
    "join_terminal_egress_payload",
    "join_terminal_egress_read",
    "split_terminal_egress_payload",
    "splits_terminal_egress",
]
