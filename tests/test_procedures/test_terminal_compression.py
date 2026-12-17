"""The encoding of terminal CAS bodies changes storage, never replay semantics."""

from __future__ import annotations

import hashlib
import json
import random
import zlib
from pathlib import Path
from typing import Any

import pytest

from cruxible_client.contracts.canonical import canonical_bytes
from cruxible_core.procedures import execution
from cruxible_core.procedures import terminal_payloads as payloads
from cruxible_core.procedures.egress import compute_effective_rung
from cruxible_core.procedures.terminal_dependencies import (
    TerminalDependencyDigestsV1,
    TerminalItemsBuildV1,
    build_terminal_items,
    resolve_terminal_items,
    shared_terminal_dependencies,
    terminal_item_manifest_digest,
)
from cruxible_core.procedures.terminal_payloads import (
    TerminalPayloadError,
    join_source_capture_associations,
    join_terminal_egress_payload,
    split_source_capture_associations,
    split_terminal_egress_payload,
)
from cruxible_core.storage.cas import BodyAccessContext
from tests.test_procedures.test_procedure_execution import (
    _Authority,
    _Contracts,
    _fixture,
    _line_bound_prepared,
    _prepare,
    _StateReader,
)
from tests.test_procedures.test_query_row_subjects import _Clock
from tests.test_procedures.test_terminal_dependencies import _cas_digest, _closures
from tests.test_procedures.test_terminal_egress import (
    ITEM,
    _InboxSink,
    _payload,
    _terminal_procedure,
)
from tests.test_procedures.test_terminal_payloads import _digest, _prepared, _Store

_MAGIC = b"cruxible-z1\n"


def _compact(raw: bytes) -> bytes:
    return _MAGIC + zlib.compress(raw)


def _verified_json(raw: bytes) -> dict[str, Any]:
    compressed = raw.startswith(_MAGIC)
    content = zlib.decompress(raw[len(_MAGIC) :]) if compressed else raw
    value = json.loads(content)
    assert canonical_bytes(value) == content
    if len(content) > 4096:
        assert compressed and len(raw) < len(content)
    else:
        assert raw == content
    return value


def test_terminal_encoding_boundary_and_incompressible_bytes() -> None:
    for size in (4095, 4096, 4097):
        body = {"tag": "playbill-terminal-children-v3", "children": [""]}
        body["children"] = ["x" * (size - len(canonical_bytes(body)))]
        assert _verified_json(payloads.encode_terminal_body(body)) == body
    noise = random.Random(42).randbytes(8192)
    assert payloads._encode_compact_body(noise) == noise


def test_frozen_egress_and_associations_reject_wrapped_legacy_bytes() -> None:
    store = _Store()

    def land(tag: str, **fields: Any) -> str:
        return store.store(canonical_bytes({"tag": "playbill-terminal-" + tag, **fields}))

    child = {"reobserving_capture_slot": 0, "reobserved_at_slot": 0}
    restored = {"reobserving_capture_digest": "cap", "reobserved_at": "at"}
    record = {
        "capture_digests_digest": land("capture-table-v1", capture_digests=["cap"]),
        "reobserved_ats": ["at"],
        "request": {
            "items_digest": land(
                "request-items-v3",
                items=["k"],
                claims_changes={},
                receipts=[{"value": {"capture_slot": 0}}],
                claims_evidence={"k": 0},
            )
        },
        "prepared": {"items_digest": land("prepared-items-v2", item_paths=[], unchanged=[child])},
        "children_digest": land("children-v2", children=[child]),
        "receipt": {"children_digest": land("receipt-children-v2", children=[child])},
        "evidence_digest": land("evidence-v2", items=["k"], overrides={"k": 0}),
    }
    assert join_terminal_egress_payload(record, store.read) == {
        "request": {
            "items": ["k"],
            "claims_changes": {},
            "claims_evidence": {"k": {"value": {"capture_digest": "cap"}}},
        },
        "prepared": {"item_paths": [], "unchanged": [restored]},
        "children": [restored],
        "receipt": {"children": [restored]},
        "evidence": {"k": "cap"},
    }
    for digest in store.held:
        with pytest.raises(TerminalPayloadError):
            join_terminal_egress_payload(
                record, lambda key: _compact(store.read(key)) if key == digest else store.read(key)
            )

    members = canonical_bytes(
        {"tag": "playbill-source-capture-association-members-v1", "members": [["field", "cap"]]}
    )
    binding = {"occurrence_path": "source", "invocation_receipt_digest": "receipt"}
    final = {
        "source_capture_association_groups": [
            {**binding, "count": 1, "members_digest": _cas_digest(members)}
        ]
    }
    assert join_source_capture_associations(final, lambda _: members) == [
        {
            **binding,
            "tag": "playbill-procedure-source-capture-association-v1",
            "field": "field",
            "capture_digest": "cap",
        }
    ]
    with pytest.raises(TerminalPayloadError):
        join_source_capture_associations(final, lambda _: _compact(members))


def test_compact_body_requires_one_complete_canonical_stream(monkeypatch) -> None:
    raw = canonical_bytes({"tag": "playbill-terminal-children-v3", "children": ["x" * 5000]})
    encoded = _compact(raw)
    for invalid in (
        _MAGIC,
        encoded[:-1],
        encoded[:-1] + bytes([encoded[-1] ^ 1]),
        encoded + b"x",
        encoded + encoded,
        _compact(raw + b" "),
        _compact(b"{"),
        _compact(b'{"children":[1.2],"tag":"playbill-terminal-children-v3"}'),
        _compact(raw.replace(b"children-v3", b"evidence-v3")),
    ):
        with pytest.raises(TerminalPayloadError):
            join_terminal_egress_payload(
                {"children_digest": _cas_digest(invalid)}, lambda _: invalid
            )
    # Exact inclusive expansion boundary compresses and decodes cleanly.
    payload_obj = {"tag": "playbill-terminal-children-v3", "children": ["x" * 5000]}
    monkeypatch.setattr(payloads, "_MAX_TERMINAL_EXPANSION", len(raw))
    exact_encoded = payloads.encode_terminal_body(payload_obj)
    assert exact_encoded.startswith(_MAGIC)
    assert join_terminal_egress_payload(
        {"children_digest": _cas_digest(exact_encoded)}, lambda _: exact_encoded
    ) == {"children": ["x" * 5000]}
    # One byte over the ceiling stays plain canonical JSON and still decodes cleanly,
    # whereas an already-compressed blob exceeding the ceiling is rejected.
    monkeypatch.setattr(payloads, "_MAX_TERMINAL_EXPANSION", len(raw) - 1)
    plain_over_limit = payloads.encode_terminal_body(payload_obj)
    assert plain_over_limit == raw
    assert join_terminal_egress_payload(
        {"children_digest": _cas_digest(plain_over_limit)}, lambda _: plain_over_limit
    ) == {"children": ["x" * 5000]}
    with pytest.raises(TerminalPayloadError, match="oversized"):
        join_terminal_egress_payload({"children_digest": _cas_digest(encoded)}, lambda _: encoded)


def test_large_claims_terminal_and_associations_shrink_and_join_exactly() -> None:
    store = _Store()
    count = 8192
    record = _prepared(count)
    associations = []
    for index, item in enumerate(record["request"]["items"]):
        path = f"starlette/routing.py:Route.handle.{index:05d}"
        item["value"] = {
            "kind": "python.function",
            "qualified_name": path,
            "module": "starlette.routing",
        }
        associations.append(
            {
                "tag": "playbill-procedure-source-capture-association-v1",
                "occurrence_path": "source/starlette",
                "invocation_receipt_digest": _digest("source"),
                "field": path,
                "capture_digest": _digest(f"capture-{index}"),
            }
        )
    record["receipt"] = {"children": record["children"]}
    split = split_terminal_egress_payload(record, store=store.store)
    groups = split_source_capture_associations(associations, store=store.store)
    assert canonical_bytes(join_terminal_egress_payload(split, store.read)) == canonical_bytes(
        record
    )
    assert (
        join_source_capture_associations({"source_capture_association_groups": groups}, store.read)
        == associations
    )
    expected = {
        split["request"]["items_digest"]: "playbill-terminal-request-items-v4",
        split["prepared"]["items_digest"]: "playbill-terminal-prepared-items-v3",
        split["evidence_digest"]: "playbill-terminal-evidence-v3",
        split["children_digest"]: "playbill-terminal-children-v3",
        split["receipt"]["children_digest"]: "playbill-terminal-receipt-children-v3",
        split["capture_digests_digest"]: "playbill-terminal-capture-table-v2",
        groups[0]["members_digest"]: "playbill-source-capture-association-members-v2",
    }
    assert store.held.keys() == expected.keys()
    plain = stored = 0
    for digest, content in store.held.items():
        assert digest == "sha256:" + hashlib.sha256(content).hexdigest()
        assert content.startswith(_MAGIC)
        value = _verified_json(content)
        assert value["tag"] == expected[digest]
        plain += len(canonical_bytes(value))
        stored += len(content)
    assert stored < plain // 3
    print(f"terminal CAS bytes {plain} -> {stored}")


def test_compact_dependency_graph_hashes_stored_bytes_through_record_overflow() -> None:
    manifests, facts = _closures(captures=0, items=3584)
    # Give the first item a large private closure and every item a common list.
    common = tuple(sorted(_digest(str(i)) for i in range(60)))
    for i, manifest in enumerate(manifests):
        extra = common if i == 0 else ()
        manifests[i] = manifest.model_copy(
            update={"receipt_digests": common, "exhaust_input_digests": extra}
        )
        facts[i] = facts[i].model_copy(
            update={"manifest_digest": terminal_item_manifest_digest(manifests[i])}
        )
    built = build_terminal_items(
        manifests,
        facts,
        terminal_node_id="egress",
        shared=shared_terminal_dependencies(manifests, facts),
        digest=_cas_digest,
    )
    store = {_cas_digest(body): body for body in built.bodies}
    assert built.payload["tag"] == "playbill-terminal-items-ref-v1"
    assert resolve_terminal_items(built.payload, store.__getitem__) == tuple(
        zip(manifests, facts, strict=True)
    )
    tags = {_verified_json(body)["tag"] for body in built.bodies if body.startswith(_MAGIC)}
    assert tags == {
        "playbill-terminal-items-v2",
        "playbill-terminal-item-chunk-v2",
        "playbill-terminal-shared-dependencies-v2",
        "playbill-procedure-item-dependencies-v4",
    }
    with pytest.raises(ValueError):
        resolve_terminal_items({**built.payload, "items_digest": "invalid"}, store.__getitem__)
    for key, body in store.items():
        if not body.startswith(_MAGIC):
            continue
        value = _verified_json(body)
        if value["tag"] not in tags:
            continue
        corrupt = _compact(canonical_bytes({**value, "tag": "wrong"}))
        with pytest.raises(TerminalPayloadError):
            resolve_terminal_items(built.payload, {**store, key: corrupt}.__getitem__)
        tags.remove(value["tag"])
        if not tags:
            break
    # Mixed-version rejection: v2/ref records refuse legacy child tags and nested refs.
    ref_target_digest = built.payload["items_digest"]
    ref_target = _verified_json(store[ref_target_digest])
    legacy_record = canonical_bytes({**ref_target, "tag": "playbill-terminal-items-v1"})
    with pytest.raises(TerminalPayloadError):
        resolve_terminal_items(
            built.payload, {**store, ref_target_digest: legacy_record}.__getitem__
        )
    nested_ref = canonical_bytes(built.payload)
    with pytest.raises(TerminalPayloadError):
        resolve_terminal_items(built.payload, {**store, ref_target_digest: nested_ref}.__getitem__)
    shared_digest = ref_target["shared_digest"]
    legacy_shared = canonical_bytes(
        {**_verified_json(store[shared_digest]), "tag": "playbill-terminal-shared-dependencies-v1"}
    )
    with pytest.raises(TerminalPayloadError):
        resolve_terminal_items(built.payload, {**store, shared_digest: legacy_shared}.__getitem__)
    chunk_digest = ref_target["chunks"][0]
    legacy_chunk = canonical_bytes(
        {**_verified_json(store[chunk_digest]), "tag": "playbill-terminal-item-chunk-v1"}
    )
    with pytest.raises(TerminalPayloadError):
        resolve_terminal_items(built.payload, {**store, chunk_digest: legacy_chunk}.__getitem__)
    body_digest = _verified_json(store[chunk_digest])["entries"][0][1]
    legacy_body = canonical_bytes(
        {**_verified_json(store[body_digest]), "tag": "playbill-procedure-item-dependencies-v3"}
    )
    with pytest.raises(TerminalPayloadError):
        resolve_terminal_items(built.payload, {**store, body_digest: legacy_body}.__getitem__)


def _frozen_group(manifests, derived, *, terminal_node_id, shared, digest):
    """Construct a pre-compression group independently for the inbox fixture.

    All children of the one query read have the same closure and no source
    coverage. Their item bodies have empty own digests.
    """
    common = canonical_bytes(shared.model_dump(mode="json"))
    bodies = {digest(common): common}
    entries = []
    for manifest, facts in zip(manifests, derived, strict=True):
        assert not facts.source_coverage
        assert all(
            getattr(manifest, field) == getattr(shared.digests, field)
            for field in TerminalDependencyDigestsV1.model_fields
        )
        own = canonical_bytes(
            {
                "tag": "playbill-procedure-item-dependencies-v3",
                "own": TerminalDependencyDigestsV1().model_dump(mode="json"),
                "facts": facts.model_dump(
                    mode="json",
                    include={
                        "epistemic_grade",
                        "provenance_grade",
                        "selector_privacy",
                        "taint_labels",
                        "source_coverage",
                    },
                ),
            }
        )
        bodies[digest(own)] = own
        entries.append([manifest.item_key, digest(own), facts.manifest_digest])
    chunk = canonical_bytes({"tag": "playbill-terminal-item-chunk-v1", "entries": entries})
    bodies[digest(chunk)] = chunk
    return TerminalItemsBuildV1(
        bodies=tuple(bodies.values()),
        payload={
            "tag": "playbill-terminal-items-v1",
            "terminal_node_id": terminal_node_id,
            "count": len(entries),
            "shared_digest": digest(common),
            "chunks": [digest(chunk)],
        },
    )


def test_executor_replays_frozen_and_compact_groups_identically(
    tmp_path: Path, monkeypatch
) -> None:
    accepted = _terminal_procedure()
    outcomes = []
    for version in ("frozen", "compact"):
        root = tmp_path / version
        root.mkdir()
        fixture = _fixture(root)
        rows = {"items": [{"id": f"route-{i}"} for i in range(32)]}
        prepared = _line_bound_prepared(fixture, _prepare(accepted, fixture, _StateReader(rows)))
        admission = prepared.admission
        rung = compute_effective_rung(
            procedure_terminal_capability=1,
            requested_terminal_rung=1,
            selector_privacies={},
            taint_labels=(),
            procedure_definition_digest=admission.definition_digest,
            line_spec_digest=admission.line_spec_digest or "",
            sensitivity_policy_digest=admission.sensitivity_policy_digest or "",
            mandate_coordinate_digest=admission.mandate_coordinate_digest or "",
            calibration_coordinate_digest=admission.calibration_coordinate_digest or "",
        )
        sink = _InboxSink()

        def run():
            return execution.ProcedureExecutor(
                journal=fixture.journal,
                clock=_Clock(admission.admitted_at),
                bodies=fixture.bodies,
                run_index=fixture.run_index,
                fencing_token="writer",
                activation_authority=_Authority(accepted.artifact_digest),
                contract_validator=_Contracts(),
                contract_resolver=lambda _ref: ITEM,
                effective_rung=rung,
                egress_sink=sink,
            ).execute(prepared, accepted)

        with monkeypatch.context() as patch:
            if version == "frozen":
                patch.setattr(execution, "build_terminal_items", _frozen_group)
            result = run()
        assert result.status == "succeeded", result.refusal
        assert run() == result
        assert len(sink.requests) == 1
        records = fixture.journal.all_records(fixture.stream, admission.journal_partition_id)
        (group,) = [row for row in records if row.record.event_kind == "item_dependencies"]
        payload = _payload(fixture, group.record.payload_digest)
        assert isinstance(payload, dict)
        access = BodyAccessContext(principal_id="replay", can_read_body=True)
        observed = {}

        def read(key):
            raw = fixture.bodies.read(key, access=access)
            assert _cas_digest(raw) == key
            observed[key] = raw
            return raw

        restored = resolve_terminal_items(payload, read)
        assert len(restored) == len(rows["items"])
        assert observed[payload["chunks"][0]].startswith(_MAGIC) == (version == "compact")
        if version == "frozen":
            for key, raw in observed.items():
                with pytest.raises(ValueError):
                    resolve_terminal_items(payload, {**observed, key: _compact(raw)}.__getitem__)
        else:
            with pytest.raises(ValueError):
                resolve_terminal_items({**payload, "tag": "playbill-terminal-items-v1"}, read)
        for manifest, facts in restored:
            assert terminal_item_manifest_digest(manifest) == facts.manifest_digest
        # Physical journal receipts bind different stored bytes. Each replay
        # above reproduced its own chain. Compare every logical result field.
        outcomes.append(
            canonical_bytes(
                {
                    "result": result.model_dump(mode="json", exclude={"receipt"}),
                    "request": sink.requests[0].model_dump(mode="json"),
                    "items": [
                        [m.model_dump(mode="json"), f.model_dump(mode="json")] for m, f in restored
                    ],
                }
            )
        )
    assert outcomes[0] == outcomes[1]
