"""A claims terminal's journal records cite their per-item parts as run-free bodies."""

from __future__ import annotations

import hashlib
import json
import zlib
from typing import Any

import pytest

from cruxible_client.contracts.canonical import canonical_bytes
from cruxible_client.contracts.cas_contracts import BodyAccessContext
from cruxible_client.contracts.errors import CasError
from cruxible_core.exhaust.payloads import UnavailablePayload
from cruxible_core.procedures.terminal_payloads import (
    TERMINAL_CAPTURE_TABLE_V2,
    TERMINAL_CHILDREN_V1,
    TERMINAL_CHILDREN_V3,
    TERMINAL_EVIDENCE_V1,
    TERMINAL_EVIDENCE_V3,
    TERMINAL_PREPARED_ITEMS_V1,
    TERMINAL_PREPARED_ITEMS_V3,
    TERMINAL_RECEIPT_CHILDREN_V1,
    TERMINAL_RECEIPT_CHILDREN_V3,
    TERMINAL_REQUEST_ITEMS_V1,
    TERMINAL_REQUEST_ITEMS_V2,
    TERMINAL_REQUEST_ITEMS_V4,
    TerminalPayloadError,
    _decode_compact_body,
    join_terminal_egress_payload,
    join_terminal_egress_read,
    split_terminal_egress_payload,
)


def _digest(label: str) -> str:
    return "sha256:" + hashlib.sha256(label.encode()).hexdigest()


class _Store:
    def __init__(self) -> None:
        self.held: dict[str, bytes] = {}
        self.writes = 0

    def store(self, content: bytes) -> str:
        self.writes += 1
        digest = "sha256:" + hashlib.sha256(content).hexdigest()
        self.held[digest] = content
        return digest

    def read(self, digest: str, access: object = None) -> bytes:
        if digest not in self.held:
            raise CasError("missing")
        return self.held[digest]


def _children(count: int) -> list[dict[str, Any]]:
    return [
        {
            "tag": "playbill-terminal-child-receipt-v2",
            "child_index": index,
            "item_key": f"{index:08d}.{'a' * 32}",
            "manifest_digest": _digest(f"manifest-{index}"),
        }
        for index in range(count)
    ]


def _prepared(count: int, *, run_id: str = "run-1") -> dict[str, Any]:
    children = _children(count)
    receipts = {
        child["item_key"]: {"value": {"capture_digest": _digest(f"capture-{index}")}}
        for index, child in enumerate(children)
    }
    # The last item is a Subject item: no receipt, its Capture proven elsewhere.
    subject_key = children[-1]["item_key"]
    receipts.pop(subject_key)
    evidence = {
        child["item_key"]: _digest(f"capture-{index}") for index, child in enumerate(children)
    }
    return {
        "node_id": "claims",
        "kind": "claims",
        "required_rung": 2,
        "items_record_digest": _digest(f"items-{run_id}"),
        "children": children,
        "verdict": "prepared",
        "operation_key": f"op-{run_id}",
        "request": {
            "run_id": run_id,
            "prepared_at": "2026-11-16T00:00:00Z",
            "items": [
                {"child_index": c["child_index"], "item_key": c["item_key"], "value": {}}
                for c in children
            ],
            "claims_changes": {c["item_key"]: {"kind": "claim"} for c in children},
            "claims_evidence": receipts,
        },
        "prepared": {
            "target_paths": ["claims/a"],
            "lowering_digest": _digest("lowering"),
            "item_paths": [[c["item_key"], f"claims/{c['child_index']}"] for c in children],
        },
        "evidence": evidence,
    }


def test_split_then_join_restores_the_exact_record_and_shares_unchanged_bodies() -> None:
    store = _Store()
    original = _prepared(5)
    split = split_terminal_egress_payload(original, store=store.store)
    for key in ("children", "evidence"):
        assert key not in split
    assert "items" not in split["request"] and "item_paths" not in split["prepared"]
    # Only the Subject item's Capture is kept: the rest are its receipt's. The
    # item list and that override are one run-free body, not inline.
    assert "evidence_items" not in split and "evidence_overrides" not in split
    evidence = json.loads(_decode_compact_body(store.held[split["evidence_digest"]]))
    assert evidence["tag"] == TERMINAL_EVIDENCE_V3
    assert list(evidence["overrides"]) == [original["children"][-1]["item_key"]]
    assert evidence["items"] == sorted(original["evidence"])
    assert join_terminal_egress_payload(split, store.read) == original
    # A second run over the same items stores the same bodies: nothing new.
    held = dict(store.held)
    again = split_terminal_egress_payload(_prepared(5, run_id="run-2"), store=store.store)
    assert store.held == held
    assert again["children_digest"] == split["children_digest"]
    assert again["evidence_digest"] == split["evidence_digest"]
    # The run header stays inline, run-specific.
    assert again["request"]["run_id"] == "run-2"
    for stored in store.held.values():
        body = _decode_compact_body(stored)
        assert b"run-1" not in body and b"run-2" not in body
    # A delivered record's receipt children are a body too; its child list is
    # the same body as the prepared record's.
    delivered = {
        key: value
        for key, value in original.items()
        if key not in {"request", "prepared", "evidence"}
    }
    delivered |= {
        "verdict": "delivered",
        "receipt": {"tag": "playbill-terminal-egress-receipt-v2", "children": _children(5)},
    }
    split_delivered = split_terminal_egress_payload(delivered, store=store.store)
    assert split_delivered["children_digest"] == split["children_digest"]
    assert "children" not in split_delivered["receipt"]
    assert join_terminal_egress_payload(split_delivered, store.read) == delivered


def test_absence_receipts_are_held_once_without_the_run_id_and_restore_exactly() -> None:
    """Round 9 (K): every reconfirmed absence of a template carries the same
    receipt, whose witness names the run. The request items body holds each
    distinct receipt once and leaves the witness's run id to the record's run
    header, so an unchanged terminal's items are the body stored before."""

    def absence_record(run_id: str, *, capture_label: str = "root") -> dict[str, Any]:
        record = _prepared(4, run_id=run_id)
        capture = _digest(capture_label)
        witness = {"run_id": run_id, "capture": capture, "node_id": "claims"}
        record["request"]["claims_evidence"] = {
            child["item_key"]: {
                "absence": witness,
                "value": {"basis": "capture", "capture_digest": capture},
            }
            for child in record["children"]
        }
        record["evidence"] = {child["item_key"]: capture for child in record["children"]}
        return record

    store = _Store()
    first = absence_record("run-1", capture_label="root-1")
    split = split_terminal_egress_payload(first, store=store.store)
    assert join_terminal_egress_payload(split, store.read) == first
    body = json.loads(_decode_compact_body(store.held[split["request"]["items_digest"]]))
    assert body["tag"] == TERMINAL_REQUEST_ITEMS_V4
    assert len(body["receipts"]) == 1 and "run_id" not in body["receipts"][0]["absence"]
    assert body["receipts"][0]["absence"]["capture_slot"] == 0
    assert body["receipts"][0]["value"]["capture_slot"] == 0
    assert split["capture_digests"] == [_digest("root-1")]
    held = dict(store.held)
    # Even with a brand-new Capture digest, identical items store 0 new CAS bodies.
    second = absence_record("run-2", capture_label="root-2")
    again = split_terminal_egress_payload(second, store=store.store)
    assert store.held == held
    assert again["capture_digests"] == [_digest("root-2")]
    assert join_terminal_egress_payload(again, store.read) == second
    # A receipt naming another run keeps its run id in the body.
    other = absence_record("run-3", capture_label="root-3")
    key = next(iter(other["request"]["claims_evidence"]))
    other["request"]["claims_evidence"][key] = {
        **other["request"]["claims_evidence"][key],
        "absence": {"run_id": "run-0", "capture": _digest("root-3"), "node_id": "claims"},
    }
    assert (
        join_terminal_egress_payload(
            split_terminal_egress_payload(other, store=store.store), store.read
        )
        == other
    )


def test_fresh_capture_and_reobserved_at_reuse_all_per_item_terminal_cas_blobs() -> None:
    """Re-running a Procedure with identical reducer output under a fresh Capture
    digest and fresh reobserved_at writes 0 new per-item terminal CAS blobs."""

    def make_pair(
        run_id: str, capture_label: str, reobserved_at: str
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        capture = _digest(capture_label)
        children_v3 = [
            {
                "tag": "playbill-terminal-egress-child-receipt-v3",
                "child_index": idx,
                "item_key": f"{idx:08d}.{'b' * 32}",
                "egress_digest": _digest(f"claim-{idx}"),
                "path": f"claims/00/CLM-{idx:032d}.json",
                "disposition": "unchanged",
                "reobserving_capture_digest": capture,
                "reobserved_at": reobserved_at,
            }
            for idx in range(6)
        ]
        receipts = {
            child["item_key"]: {
                "law": "claim-evidence-v2",
                "node_id": "claims",
                "template": 0,
                "procedure_digest": _digest("proc"),
                "value": {
                    "basis": "extracted",
                    "capture_digest": capture,
                    "extract_spec_digest": _digest("spec"),
                    "extractor_version": "1",
                    "record_locator": f"row/{idx}",
                    "field_path": "status",
                },
            }
            for idx, child in enumerate(children_v3)
        }
        # Last item is a Subject item (no receipt -> evidence override).
        receipts.pop(children_v3[-1]["item_key"])
        evidence = {child["item_key"]: capture for child in children_v3}
        prepared_rec: dict[str, Any] = {
            "node_id": "claims",
            "kind": "claims",
            "required_rung": 2,
            "items_record_digest": _digest(f"items-{run_id}"),
            "children": children_v3,
            "verdict": "prepared",
            "operation_key": f"op-{run_id}",
            "request": {
                "run_id": run_id,
                "prepared_at": reobserved_at,
                "items": [
                    {
                        "child_index": c["child_index"],
                        "item_key": c["item_key"],
                        "value": {"k": c["child_index"]},
                    }
                    for c in children_v3
                ],
                "claims_changes": {
                    c["item_key"]: {
                        "kind": "reobservation",
                        "claim_id": f"CLM-{c['child_index']:032d}",
                        "artifact_digest": c["egress_digest"],
                        "value": "ok",
                        "rationale": "unchanged reducer output",
                    }
                    for c in children_v3
                },
                "claims_evidence": receipts,
            },
            "prepared": {
                "target_paths": [],
                "lowering_digest": _digest("empty"),
                "item_paths": [[c["item_key"], c["path"]] for c in children_v3],
                "unchanged": children_v3,
            },
            "evidence": evidence,
        }
        delivered_rec: dict[str, Any] = {
            "node_id": "claims",
            "kind": "claims",
            "required_rung": 2,
            "items_record_digest": _digest(f"items-{run_id}"),
            "children": children_v3,
            "verdict": "delivered",
            "operation_key": f"op-{run_id}",
            "receipt": {
                "tag": "playbill-terminal-egress-unchanged-receipt-v1",
                "children": children_v3,
            },
        }
        return prepared_rec, delivered_rec

    store = _Store()
    prep1, deliv1 = make_pair("run-1", "cap-run-1", "2026-12-10T10:00:00Z")
    split_prep1 = split_terminal_egress_payload(prep1, store=store.store)
    split_deliv1 = split_terminal_egress_payload(deliv1, store=store.store)
    assert join_terminal_egress_payload(split_prep1, store.read) == prep1
    assert join_terminal_egress_payload(split_deliv1, store.read) == deliv1

    # Inspect the compact-capable body tags.
    assert (
        json.loads(_decode_compact_body(store.held[split_prep1["request"]["items_digest"]]))["tag"]
        == TERMINAL_REQUEST_ITEMS_V4
    )
    assert (
        json.loads(_decode_compact_body(store.held[split_prep1["prepared"]["items_digest"]]))["tag"]
        == TERMINAL_PREPARED_ITEMS_V3
    )
    assert (
        json.loads(_decode_compact_body(store.held[split_prep1["children_digest"]]))["tag"]
        == TERMINAL_CHILDREN_V3
    )
    assert (
        json.loads(_decode_compact_body(store.held[split_deliv1["receipt"]["children_digest"]]))[
            "tag"
        ]
        == TERMINAL_RECEIPT_CHILDREN_V3
    )
    assert split_prep1["capture_digests"] == [_digest("cap-run-1")]
    assert split_prep1["reobserved_ats"] == ["2026-12-10T10:00:00Z"]
    for stored in store.held.values():
        blob = _decode_compact_body(stored)
        assert _digest("cap-run-1").encode() not in blob
        assert b"2026-12-10T10:00:00Z" not in blob

    # Second run with fresh Capture digest and fresh reobserved_at -> 0 new CAS blobs!
    held_after_run1 = dict(store.held)
    prep2, deliv2 = make_pair("run-2", "cap-run-2", "2026-12-10T11:00:00Z")
    split_prep2 = split_terminal_egress_payload(prep2, store=store.store)
    split_deliv2 = split_terminal_egress_payload(deliv2, store=store.store)
    assert store.held == held_after_run1
    assert split_prep2["request"]["items_digest"] == split_prep1["request"]["items_digest"]
    assert split_prep2["prepared"]["items_digest"] == split_prep1["prepared"]["items_digest"]
    assert split_prep2["children_digest"] == split_prep1["children_digest"]
    assert split_prep2["evidence_digest"] == split_prep1["evidence_digest"]
    assert split_deliv2["receipt"]["children_digest"] == split_deliv1["receipt"]["children_digest"]
    assert join_terminal_egress_payload(split_prep2, store.read) == prep2
    assert join_terminal_egress_payload(split_deliv2, store.read) == deliv2


def test_frozen_v1_and_v2_terminal_payload_bodies_remain_readable() -> None:
    """Historical v1/v2 per-item CAS bodies keep their frozen readers forever."""

    store = _Store()
    original = _prepared(3, run_id="run-legacy")
    children_digest = store.store(
        canonical_bytes({"tag": TERMINAL_CHILDREN_V1, "children": original["children"]})
    )
    req_v1_digest = store.store(
        canonical_bytes(
            {
                "tag": TERMINAL_REQUEST_ITEMS_V1,
                "items": original["request"]["items"],
                "claims_changes": original["request"]["claims_changes"],
                "claims_evidence": original["request"]["claims_evidence"],
            }
        )
    )
    prep_v1_digest = store.store(
        canonical_bytes(
            {
                "tag": TERMINAL_PREPARED_ITEMS_V1,
                "item_paths": original["prepared"]["item_paths"],
            }
        )
    )
    subject_key = original["children"][-1]["item_key"]
    ev_v1_digest = store.store(
        canonical_bytes(
            {
                "tag": TERMINAL_EVIDENCE_V1,
                "items": sorted(original["evidence"]),
                "overrides": {subject_key: original["evidence"][subject_key]},
            }
        )
    )
    rc_v1_digest = store.store(
        canonical_bytes({"tag": TERMINAL_RECEIPT_CHILDREN_V1, "children": original["children"]})
    )

    legacy_v1_record: dict[str, Any] = {
        "node_id": "claims",
        "kind": "claims",
        "required_rung": 2,
        "items_record_digest": original["items_record_digest"],
        "children_digest": children_digest,
        "verdict": "prepared",
        "operation_key": original["operation_key"],
        "request": {
            "run_id": "run-legacy",
            "prepared_at": original["request"]["prepared_at"],
            "items_digest": req_v1_digest,
        },
        "prepared": {
            "target_paths": original["prepared"]["target_paths"],
            "lowering_digest": original["prepared"]["lowering_digest"],
            "items_digest": prep_v1_digest,
        },
        "evidence_digest": ev_v1_digest,
    }
    assert join_terminal_egress_payload(legacy_v1_record, store.read) == original

    # Frozen v2 request items body with absence witness run_id factored out.
    witness = {"run_id": "run-v2", "capture": _digest("cap-v2"), "node_id": "claims"}
    req_v2_digest = store.store(
        canonical_bytes(
            {
                "tag": TERMINAL_REQUEST_ITEMS_V2,
                "items": original["request"]["items"],
                "claims_changes": original["request"]["claims_changes"],
                "receipts": [
                    {
                        "absence": {"capture": _digest("cap-v2"), "node_id": "claims"},
                        "value": {"basis": "capture", "capture_digest": _digest("cap-v2")},
                    }
                ],
                "claims_evidence": {c["item_key"]: 0 for c in original["children"]},
            }
        )
    )
    legacy_v2_record = {
        **legacy_v1_record,
        "request": {
            "run_id": "run-v2",
            "prepared_at": original["request"]["prepared_at"],
            "items_digest": req_v2_digest,
        },
        "evidence_digest": store.store(
            canonical_bytes(
                {
                    "tag": TERMINAL_EVIDENCE_V1,
                    "items": sorted(original["evidence"]),
                    "overrides": {},
                }
            )
        ),
        "receipt": {"tag": "playbill-terminal-egress-receipt-v2", "children_digest": rc_v1_digest},
    }
    joined_v2 = join_terminal_egress_payload(legacy_v2_record, store.read)
    assert isinstance(joined_v2, dict)
    for child in original["children"]:
        assert joined_v2["request"]["claims_evidence"][child["item_key"]]["absence"] == witness
        assert joined_v2["evidence"][child["item_key"]] == _digest("cap-v2")
    assert joined_v2["receipt"]["children"] == original["children"]

    for legacy in (legacy_v1_record, legacy_v2_record):
        read_digests: set[str] = set()

        def remember(key: str) -> bytes:
            read_digests.add(key)
            return store.read(key)

        join_terminal_egress_payload(legacy, remember)
        for key in read_digests:
            wrapped = b"cruxible-z1\n" + zlib.compress(store.read(key))
            with pytest.raises(TerminalPayloadError):
                join_terminal_egress_payload(legacy, {**store.held, key: wrapped}.__getitem__)


def test_out_of_range_capture_or_reobserved_slot_fails_closed() -> None:
    store = _Store()
    original = _prepared(3, run_id="run-bad")
    split = split_terminal_egress_payload(original, store=store.store)
    split["capture_digests"] = []
    with pytest.raises(TerminalPayloadError, match="capture slot"):
        join_terminal_egress_payload(split, store.read)


def test_an_unchanged_terminal_record_does_not_grow_with_its_items() -> None:
    """Ruling 1e: an unchanged claims terminal's record restates no per-item
    list each run; the lists are bodies an unchanged run stores once."""

    def shared_capture_prepared(count: int) -> dict[str, Any]:
        record = _prepared(count)
        shared = _digest("shared-reducer-capture")
        for key in list(record["request"]["claims_evidence"]):
            record["request"]["claims_evidence"][key] = {"value": {"capture_digest": shared}}
        record["evidence"] = {key: shared for key in record["evidence"]}
        return record

    store = _Store()
    small = split_terminal_egress_payload(shared_capture_prepared(5), store=store.store)
    large = split_terminal_egress_payload(shared_capture_prepared(500), store=store.store)
    assert len(canonical_bytes(large)) == len(canonical_bytes(small))

    # Even with 500 distinct Captures, the overflow table keeps the record O(1).
    many_captures = split_terminal_egress_payload(_prepared(500), store=store.store)
    assert "capture_digests_digest" in many_captures
    assert (
        json.loads(_decode_compact_body(store.held[many_captures["capture_digests_digest"]]))["tag"]
        == TERMINAL_CAPTURE_TABLE_V2
    )
    assert len(canonical_bytes(many_captures)) < 2048
    assert join_terminal_egress_payload(many_captures, store.read) == _prepared(500)


def test_a_record_journaled_with_its_evidence_inline_still_joins() -> None:
    """Records written before the evidence body keep the inline item list and
    overrides; their reader restores the same map."""

    store = _Store()
    original = _prepared(4)
    split = split_terminal_egress_payload(original, store=store.store)
    split.pop("evidence_digest")
    subject_key = original["children"][-1]["item_key"]
    split["evidence_overrides"] = {subject_key: original["evidence"][subject_key]}
    split["evidence_items"] = sorted(original["evidence"])
    assert join_terminal_egress_payload(split, store.read) == original
    # A record whose only split part is its inline evidence is still read as split.
    inline_rest = {key: value for key, value in original.items() if key != "evidence"} | {
        "evidence_overrides": {subject_key: original["evidence"][subject_key]},
        "evidence_items": sorted(original["evidence"]),
    }
    assert join_terminal_egress_payload(inline_rest, store.read) == original


def test_other_terminals_and_inline_history_pass_through() -> None:
    store = _Store()
    capture = {"node_id": "emit", "kind": "emit_capture", "children": _children(2)}
    assert split_terminal_egress_payload(capture, store=store.store) == capture
    assert store.writes == 0
    inline = _prepared(2)
    assert join_terminal_egress_payload(inline, store.read) == inline


def test_a_split_record_whose_body_is_lost_reads_unavailable() -> None:
    store = _Store()
    split = split_terminal_egress_payload(_prepared(3), store=store.store)
    lost = split["children_digest"]
    store.held.pop(lost)
    access = BodyAccessContext(principal_id="test", can_read_body=True)
    assert join_terminal_egress_read(split, store, access=access) == UnavailablePayload(lost)
    # A body whose bytes are not the canonical body it names is refused.
    store.held[lost] = b"{}"
    with pytest.raises(TerminalPayloadError):
        join_terminal_egress_payload(split, store.read)


def test_a_derived_source_request_cites_its_value_as_a_run_free_body() -> None:
    from cruxible_core.procedures.terminal_payloads import (
        join_derived_source_request,
        split_derived_source_request,
    )

    store = _Store()
    payload = {
        "tag": "playbill-procedure-derived-source-request-v1",
        "run_id": "run-1",
        "occurrence_path": "source/osv",
        "request": {"purls": [f"pkg:pypi/p{index}@1" for index in range(50)]},
        "request_digest": _digest("request-run-1"),
    }
    split = split_derived_source_request(payload, store=store.store)
    assert "request" not in split and split["occurrence_path"] == "source/osv"
    assert join_derived_source_request(split, store.read) == payload
    # Another run asking the same thing stores nothing new.
    held = dict(store.held)
    again = split_derived_source_request(
        {**payload, "run_id": "run-2", "request_digest": _digest("request-run-2")},
        store=store.store,
    )
    assert store.held == held and again["request_body_digest"] == split["request_body_digest"]
    # A record written inline before the split passes through.
    assert join_derived_source_request(payload, store.read) == payload
