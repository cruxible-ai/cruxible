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
from collections.abc import Callable, Mapping
from typing import Any, cast

from cruxible_client.contracts.canonical import CanonicalValue, canonical_bytes
from cruxible_client.contracts.cas_contracts import BodyAccessContext
from cruxible_client.contracts.errors import CasError
from cruxible_core.exhaust.payloads import UnavailablePayload

TERMINAL_CHILDREN_V1 = "playbill-terminal-children-v1"
TERMINAL_REQUEST_ITEMS_V1 = "playbill-terminal-request-items-v1"
#: The same parts with each distinct extraction receipt held once (items name
#: it by index) and an absence witness's run id left to the record's request
#: header, which delivery requires it to equal: an unchanged terminal's items
#: (an absence reconfirmed every complete run) are then the body stored before.
TERMINAL_REQUEST_ITEMS_V2 = "playbill-terminal-request-items-v2"
TERMINAL_PREPARED_ITEMS_V1 = "playbill-terminal-prepared-items-v1"
TERMINAL_RECEIPT_CHILDREN_V1 = "playbill-terminal-receipt-children-v1"
#: The items an item-to-Capture map held and the entries its receipts do not
#: restore: run-free, so an unchanged terminal's is the body stored before.
TERMINAL_EVIDENCE_V1 = "playbill-terminal-evidence-v1"

#: The request fields that grow with the terminal's items.
_REQUEST_ITEM_FIELDS = ("items", "claims_changes", "claims_evidence")
#: The preparation fields that grow with the terminal's items.
_PREPARED_ITEM_FIELDS = ("item_paths", "unchanged")


class TerminalPayloadError(ValueError):
    """A split terminal record cites a body that does not restore it."""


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

    ``store`` lands canonical bytes and returns their digest. A payload that is
    not a claims terminal's, or is already split, is returned as it is.
    """

    if not splits_terminal_egress(payload) or "children_digest" in payload:
        return dict(payload)
    split = dict(payload)
    children = split.pop("children", None)
    if isinstance(children, list):
        split["children_digest"] = store(
            canonical_bytes({"tag": TERMINAL_CHILDREN_V1, "children": children})
        )
    request = split.get("request")
    if isinstance(request, Mapping) and all(field in request for field in _REQUEST_ITEM_FIELDS):
        moved = _REQUEST_ITEM_FIELDS
        header = {key: value for key, value in request.items() if key not in moved}
        header["items_digest"] = store(
            canonical_bytes(
                {
                    "tag": TERMINAL_REQUEST_ITEMS_V2,
                    "items": request["items"],
                    "claims_changes": request["claims_changes"],
                    **_run_free_receipts(request["claims_evidence"], request.get("run_id")),
                }
            )
        )
        split["request"] = header
    prepared = split.get("prepared")
    if isinstance(prepared, Mapping) and "item_paths" in prepared:
        header = {key: value for key, value in prepared.items() if key not in _PREPARED_ITEM_FIELDS}
        header["items_digest"] = store(
            canonical_bytes(
                {
                    "tag": TERMINAL_PREPARED_ITEMS_V1,
                    **{
                        field: prepared[field]
                        for field in _PREPARED_ITEM_FIELDS
                        if field in prepared
                    },
                }
            )
        )
        split["prepared"] = header
    evidence = split.pop("evidence", None)
    if isinstance(evidence, Mapping):
        receipts = request.get("claims_evidence") if isinstance(request, Mapping) else None
        receipts = receipts if isinstance(receipts, Mapping) else {}
        split["evidence_digest"] = store(
            canonical_bytes(
                {
                    "tag": TERMINAL_EVIDENCE_V1,
                    # The join restores an entry for exactly the items the map held.
                    "items": sorted(evidence, key=lambda key: str(key).encode("utf-8")),
                    "overrides": {
                        key: value
                        for key, value in evidence.items()
                        if _cited_capture(receipts.get(key)) != value
                    },
                }
            )
        )
    receipt = split.get("receipt")
    if isinstance(receipt, Mapping) and isinstance(receipt.get("children"), list):
        header = {key: value for key, value in receipt.items() if key != "children"}
        header["children_digest"] = store(
            canonical_bytes({"tag": TERMINAL_RECEIPT_CHILDREN_V1, "children": receipt["children"]})
        )
        split["receipt"] = header
    return split


def _run_free_receipts(evidence: object, run_id: object) -> dict[str, Any]:
    """Each distinct receipt once, its absence witness's run id left out when it
    is the request's own; items name their receipt by index."""

    receipts: list[Any] = []
    index: dict[bytes, int] = {}
    named: dict[str, int] = {}
    for key, receipt in (evidence if isinstance(evidence, Mapping) else {}).items():
        held = receipt
        absence = receipt.get("absence") if isinstance(receipt, Mapping) else None
        if isinstance(absence, Mapping) and absence.get("run_id") == run_id:
            held = {**receipt, "absence": {k: v for k, v in absence.items() if k != "run_id"}}
        encoded = canonical_bytes(held)
        if encoded not in index:
            index[encoded] = len(receipts)
            receipts.append(held)
        named[str(key)] = index[encoded]
    return {"receipts": receipts, "claims_evidence": named}


def _restored_receipts(body: dict[str, Any], run_id: object) -> dict[str, Any]:
    receipts = body.pop("receipts")
    named = body.pop("claims_evidence")
    if not isinstance(receipts, list) or not isinstance(named, Mapping):
        raise TerminalPayloadError("a split terminal record's receipts are malformed")
    evidence: dict[str, Any] = {}
    for key, position in named.items():
        if not isinstance(position, int) or not 0 <= position < len(receipts):
            raise TerminalPayloadError("a split terminal record names no such receipt")
        receipt = receipts[position]
        absence = receipt.get("absence") if isinstance(receipt, Mapping) else None
        if isinstance(absence, Mapping) and "run_id" not in absence:
            receipt = {**receipt, "absence": {**absence, "run_id": run_id}}
        evidence[key] = receipt
    return {**body, "claims_evidence": evidence}


def _body(read_body: Callable[[str], bytes], digest: object, *, tag: str) -> dict[str, Any]:
    if not isinstance(digest, str):
        raise TerminalPayloadError(f"a split terminal record names no {tag} body")
    content = read_body(digest)
    value = json.loads(content)
    if not isinstance(value, dict) or value.get("tag") != tag or canonical_bytes(value) != content:
        raise TerminalPayloadError(f"a split terminal record's {tag} body is not canonical")
    value.pop("tag")
    return value


def join_terminal_egress_payload(
    payload: object,
    read_body: Callable[[str], bytes],
) -> object:
    """The exact inline payload of a ``terminal_egress`` record, either shape.

    ``read_body`` returns the verified CAS bytes of a digest. An inline record
    (any terminal kind, or one written before the split) is returned as is.
    """

    if not isinstance(payload, Mapping) or not _is_split(payload):
        return payload
    joined = dict(payload)
    if "children_digest" in joined:
        joined["children"] = _body(
            read_body, joined.pop("children_digest"), tag=TERMINAL_CHILDREN_V1
        )["children"]
    request = joined.get("request")
    if isinstance(request, Mapping) and "items_digest" in request:
        restored = {key: value for key, value in request.items() if key != "items_digest"}
        content = read_body(str(request["items_digest"]))
        tagged = json.loads(content).get("tag") if content[:1] == b"{" else None
        if tagged == TERMINAL_REQUEST_ITEMS_V2:
            body = _body(lambda _digest: content, request["items_digest"], tag=tagged)
            restored.update(_restored_receipts(body, restored.get("run_id")))
        else:
            restored.update(
                _body(
                    lambda _digest: content, request["items_digest"], tag=TERMINAL_REQUEST_ITEMS_V1
                )
            )
        joined["request"] = restored
    prepared = joined.get("prepared")
    if isinstance(prepared, Mapping) and "items_digest" in prepared:
        restored = {key: value for key, value in prepared.items() if key != "items_digest"}
        restored.update(_body(read_body, prepared["items_digest"], tag=TERMINAL_PREPARED_ITEMS_V1))
        joined["prepared"] = restored
    if "evidence_digest" in joined or "evidence_overrides" in joined:
        if "evidence_digest" in joined:
            body = _body(read_body, joined.pop("evidence_digest"), tag=TERMINAL_EVIDENCE_V1)
            overrides, listed = body.get("overrides"), body.get("items")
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
        restored["children"] = _body(
            read_body, receipt["children_digest"], tag=TERMINAL_RECEIPT_CHILDREN_V1
        )["children"]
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
    split["request_body_digest"] = store(
        canonical_bytes({"tag": DERIVED_SOURCE_REQUEST_BODY_V1, "request": payload["request"]})
    )
    return split


def join_derived_source_request(payload: object, read_body: Callable[[str], bytes]) -> object:
    """The exact inline ``source_request_derived`` payload, either shape."""

    if not isinstance(payload, Mapping) or "request_body_digest" not in payload:
        return payload
    joined = {key: value for key, value in payload.items() if key != "request_body_digest"}
    joined["request"] = _body(
        read_body, payload["request_body_digest"], tag=DERIVED_SOURCE_REQUEST_BODY_V1
    )["request"]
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
                canonical_bytes({"tag": ASSOCIATION_MEMBERS_BODY_V1, "members": members})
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
        body = _body(read_body, group["members_digest"], tag=ASSOCIATION_MEMBERS_BODY_V1)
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


#: Frozen v10 admission_bound tag (inline static commitments) and additive v11 tag (CAS-ref).
ADMISSION_BOUND_PAYLOAD_V10_TAG = "playbill-procedure-admission-bound-payload-v10"
ADMISSION_BOUND_PAYLOAD_V11_TAG = "playbill-procedure-admission-bound-payload-v11"
ADMISSION_STATIC_COMMITMENTS_V1_TAG = "playbill-procedure-admission-static-commitments-v1"

#: Large static admission fields factored into the run-free CAS body in v11.
_ADMISSION_STATIC_FIELDS = (
    "full_pins",
    "node_pin_sets",
    "accepted_state_inputs",
    "landed_capture_inputs",
    "exhaust_inputs",
    "budget",
    "hard_caps",
    "resolved_provider_bindings",
    "selection_decision",
)
#: Per-occurrence fields that stay on the admission record and are re-attached
#: onto the static acquisition plan when reconstructing v10 from v11.
_ACQUISITION_PLAN_OCCURRENCE_FIELDS = ("occurrence_id", "occurrence_evaluation_time")


def split_admission_bound_payload(
    payload: Mapping[str, Any], *, store: Callable[[bytes], str]
) -> dict[str, Any]:
    """Store static admission commitments and acquisition plan in a run-free CAS body (v11).

    Nothing in the stored ``playbill-procedure-admission-static-commitments-v1``
    body carries ``run_id``, ``admitted_at``, ``occurrence_id``, or
    ``occurrence_evaluation_time``, so repeated runs of the same Line at the
    same coordinate reproduce the exact same CAS digest.
    """

    if payload.get("tag") != ADMISSION_BOUND_PAYLOAD_V10_TAG:
        return dict(payload)
    admission = payload.get("admission")
    if not isinstance(admission, Mapping):
        return dict(payload)
    admission_static = {key: admission[key] for key in _ADMISSION_STATIC_FIELDS if key in admission}
    admission_inline = {
        key: value for key, value in admission.items() if key not in _ADMISSION_STATIC_FIELDS
    }
    plan = payload.get("acquisition_plan")
    plan_static: dict[str, Any] | None = None
    if isinstance(plan, Mapping):
        plan_static = {
            key: value
            for key, value in plan.items()
            if key not in _ACQUISITION_PLAN_OCCURRENCE_FIELDS
        }
    static_body: dict[str, Any] = {
        "tag": ADMISSION_STATIC_COMMITMENTS_V1_TAG,
        "admission_static": admission_static,
        "admission_material_manifest": payload["admission_material_manifest"],
        "acquisition_plan_static": plan_static,
    }
    static_digest = store(canonical_bytes(static_body))
    return {
        "tag": ADMISSION_BOUND_PAYLOAD_V11_TAG,
        "admission": admission_inline,
        "admission_material_manifest_digest": payload["admission_material_manifest_digest"],
        "acquisition_plan_digest": payload.get("acquisition_plan_digest"),
        "required_reservation_ids": payload.get("required_reservation_ids", []),
        "static_commitments_digest": static_digest,
    }


def join_admission_bound_payload(payload: object, read_body: Callable[[str], bytes]) -> object:
    """Reconstruct a v10-shaped admission_bound payload from v11; leave v10 untouched."""

    if not isinstance(payload, Mapping) or payload.get("tag") != ADMISSION_BOUND_PAYLOAD_V11_TAG:
        return payload
    static_digest = payload.get("static_commitments_digest")
    if not isinstance(static_digest, str):
        raise TerminalPayloadError("v11 admission_bound payload lacks static_commitments_digest")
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
    "ADMISSION_STATIC_COMMITMENTS_V1_TAG",
    "ASSOCIATION_MEMBERS_BODY_V1",
    "join_admission_bound_payload",
    "join_admission_bound_read",
    "split_admission_bound_payload",
    "join_source_capture_associations",
    "split_source_capture_associations",
    "DERIVED_SOURCE_REQUEST_BODY_V1",
    "join_derived_source_request",
    "join_derived_source_request_read",
    "split_derived_source_request",
    "TERMINAL_CHILDREN_V1",
    "TERMINAL_PREPARED_ITEMS_V1",
    "TERMINAL_RECEIPT_CHILDREN_V1",
    "TERMINAL_REQUEST_ITEMS_V1",
    "TerminalPayloadError",
    "join_terminal_egress_payload",
    "join_terminal_egress_read",
    "split_terminal_egress_payload",
    "splits_terminal_egress",
]
