"""Regression tests for read/write/admission/next latency memos and invariance."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from cruxible_client.contracts.content_memo import artifact_request
from cruxible_core.evidence.claim_reobservations import (
    content_keys_on,
    prefetch_content_keys_on,
)
from cruxible_core.service.discovery.query import (
    SharedQueryReadCache,
    build_accepted_query_facts,
)
from cruxible_core.service.evidence import evidence as evidence_mod
from cruxible_core.service.evidence.evidence import (
    ClaimVerdictReadContext,
    _claim_read_history_index,
    _current_replay_available,
)
from cruxible_core.storage.read_positions import ReadPositions, read_positions, reading_at
from tests.core_support._knowledge_loop_support import seed_claims


def test_capture_metadata_borrows_exact_parse_and_checks_presence_on_hits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import gc
    import weakref

    from cruxible_client.contracts import captures
    from cruxible_client.contracts.cas_contracts import BodyAccessContext
    from cruxible_client.contracts.content_memo import ParseMemo
    from cruxible_client.contracts.errors import CasError
    from cruxible_core.storage.capture_metadata import capture_envelope

    instance, _owner = seed_claims(tmp_path)
    store = instance.body_store()
    access = BodyAccessContext(principal_id="test", can_read_body=True)
    with instance.bind_accepted_projection(instance.accepted_coordinate()) as projection:
        digest = projection.typed.connection.execute(
            "SELECT capture_digest FROM captures LIMIT 1"
        ).fetchone()[0]
    memo = ParseMemo(capacity=1, max_bytes=1 << 20)
    monkeypatch.setattr(captures, "_CAPTURE_ENVELOPE_PARSES", memo)
    raw = store.read(digest, access=access)
    envelope = captures.parse_capture_envelope(raw)
    assert capture_envelope(store, digest, access=access) is envelope
    ref = weakref.ref(envelope)
    del envelope
    memo.clear()
    gc.collect()
    assert ref() is None

    held = capture_envelope(store, digest, access=access)
    assert held is captures.parse_capture_envelope(raw)
    assert store.erase(digest)
    with pytest.raises(CasError, match="missing"):
        capture_envelope(store, digest, access=access)


def test_selected_tree_does_not_pin_the_request_and_its_parses(tmp_path: Path) -> None:
    import gc
    import weakref

    instance, _owner = seed_claims(tmp_path)
    coord = instance.accepted_coordinate()
    context = ClaimVerdictReadContext(instance, coord)
    with instance.bind_accepted_projection(coord) as projection:
        row = next(iter(projection.typed.envelopes(kind="claim")))
    context.claim(row.identity)
    tree = context.tree
    ref = weakref.ref(context)
    del context
    gc.collect()
    assert ref() is None
    assert tree[row.path] == instance.blob_at(coord.git_oid, row.path)


def test_availability_memo_survives_append_landings_and_invalidates_on_erase(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    instance, _owner = seed_claims(tmp_path)
    coord = instance.accepted_coordinate()
    store = instance.body_store()
    with instance.bind_accepted_projection(coord) as projection:
        row = projection.typed.connection.execute(
            "SELECT capture_digest FROM captures LIMIT 1"
        ).fetchone()
        assert row is not None
        capture_digest = str(row[0])

    evidence_mod._AVAILABILITY_MEMO.clear()
    calls = 0
    original = evidence_mod._replay_available

    def counted(*args: Any, **kwargs: Any) -> bool:
        nonlocal calls
        calls += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(evidence_mod, "_replay_available", counted)

    # First read populates positive availability memo.
    assert _current_replay_available(instance, capture_digest, readers={}, store=store) is True
    assert calls == 1

    # Pure-append landings bump landing sequence without damaging anything:
    # positive availability must remain cached with zero _replay_available calls.
    store.store(b"unrelated-new-body-1")
    store.store(b"unrelated-new-body-2")
    assert _current_replay_available(instance, capture_digest, readers={}, store=store) is True
    assert calls == 1

    # A historical positioned read BEFORE the capture landed must not reuse the
    # later positive cache entry.
    pos_now = read_positions(instance)
    with reading_at(ReadPositions(pos_now.landing_log, 0, pos_now.reobs)):
        assert _current_replay_available(instance, capture_digest, readers={}, store=store) is False
    assert calls == 2

    # Erasing the capture bumps non_stored_epoch and immediately invalidates.
    assert store.erase(capture_digest) is True
    assert _current_replay_available(instance, capture_digest, readers={}, store=store) is False
    assert calls == 3


def test_instance_coordinate_and_blobs_at_memos_reuse_and_clear(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    instance, _owner = seed_claims(tmp_path)
    coord = instance.accepted_coordinate()
    with instance.bind_accepted_projection(coord) as projection:
        claim_paths = tuple(
            str(r[0]) for r in projection.typed.connection.execute("SELECT path FROM claims")
        )
    assert claim_paths

    instance.derived.clear()
    blob_batches: list[tuple[str, ...]] = []
    original_read_blobs = instance._ledger.read_blobs

    def counting_read_blobs(oids: Any) -> dict[str, bytes]:
        blob_batches.append(tuple(oids))
        return original_read_blobs(oids)

    monkeypatch.setattr(instance._ledger, "read_blobs", counting_read_blobs)

    first = instance.blobs_at(coord.git_oid, claim_paths)
    assert len(blob_batches) == 1
    assert instance.coordinate_for_oid(coord.git_oid) == coord

    second = instance.blobs_at(coord.git_oid, claim_paths)
    assert second == first
    assert len(blob_batches) == 1

    instance.derived.clear()
    third = instance.blobs_at(coord.git_oid, claim_paths)
    assert third == first
    assert len(blob_batches) == 2


def test_shared_query_read_cache_matches_uncached_facts_and_batches_capture_keys(
    tmp_path: Path,
) -> None:
    instance, _owner = seed_claims(tmp_path)
    coord = instance.accepted_coordinate()

    with instance.bind_accepted_projection(coord) as projection:
        digests = tuple(
            str(r[0])
            for r in projection.typed.connection.execute("SELECT capture_digest FROM captures")
        )
        uncached_keys = content_keys_on(projection.typed.connection, digests)
        cache: dict[str, tuple[str, str] | None] = {}
        prefetch_content_keys_on(projection.typed.connection, digests, cache)
        cached_keys = content_keys_on(projection.typed.connection, digests, cache=cache)
        assert cached_keys == uncached_keys

    expected = build_accepted_query_facts(instance, coordinate=coord)
    shared = SharedQueryReadCache(
        context=ClaimVerdictReadContext(instance, coord),
        history=_claim_read_history_index(instance, coordinate=coord),
    )
    with artifact_request():
        first = build_accepted_query_facts(instance, coordinate=coord, shared_cache=shared)
        second = build_accepted_query_facts(instance, coordinate=coord, shared_cache=shared)
    assert first == expected
    assert second == expected


def test_state_tap_view_with_prevalidated_result_matches_dict_roundtrip(
    tmp_path: Path,
) -> None:
    from cruxible_client.contracts.procedures.nodes import ReadNode
    from cruxible_core.procedures.execution import state_tap_view
    from cruxible_core.query.engine import query_execution_receipt
    from cruxible_core.service.discovery.query import service_run_playbill_query
    from cruxible_core.service.procedures.procedures import state_tap_value
    from tests.core_support._adoption_fixture import AdoptionFixtureProfile, build_fixture

    fixture = build_fixture(
        tmp_path / "tap-view",
        AdoptionFixtureProfile(
            name="tapview",
            subjects=2,
            claim_types=1,
            documents=1,
            query_definitions=1,
            seed_claims=2,
            generations=1,
            claims_per_generation=1,
        ),
    )
    from cruxible_core.runtime.instance import PlaybillInstance

    instance = PlaybillInstance.open(fixture.managed_root, trust_root=fixture.instance.trust_root)
    coord = instance.accepted_coordinate()
    qpaths = [p for p in instance.paths_at(coord.git_oid) if p.startswith("query-definitions/")]
    assert qpaths
    qname = Path(qpaths[0]).stem
    run = service_run_playbill_query(
        instance,
        name=qname,
        evaluation_time=datetime(2026, 8, 21, 14, tzinfo=UTC),
    )
    node = ReadNode.model_construct(
        node_id="r1",
        operation="read",
        as_="out",
        query=qname,
        claim_type=None,
    )
    raw = state_tap_value(run.result)
    from_dict = state_tap_view(node, raw)
    from_pre = state_tap_view(
        node,
        raw,
        query_result=run.result,
        query_receipt=query_execution_receipt(run.result),
    )
    assert from_pre == from_dict
