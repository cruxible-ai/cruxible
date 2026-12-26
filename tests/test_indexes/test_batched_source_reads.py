"""Selected source reads scale with their inputs, not inputs times shared history."""

from collections import Counter
from dataclasses import replace
from types import SimpleNamespace

import pytest

from cruxible_client.contracts.errors import ProjectionIntegrityError, SettlementIntegrityError
from cruxible_core.indexes.sqlite import ProjectionHandle
from cruxible_core.proposals import settlement
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.service.discovery.query import build_accepted_query_facts
from cruxible_core.service.floor.floor import service_export_playbill_floor
from tests.core_support._adoption_fixture import AdoptionFixtureProfile, build_fixture


@pytest.fixture(scope="module")
def instance(tmp_path_factory):
    fixture = build_fixture(
        tmp_path_factory.mktemp("batched-sources"),
        AdoptionFixtureProfile(
            name="batched",
            subjects=8,
            claim_types=2,
            documents=1,
            query_definitions=1,
            seed_claims=8,
            generations=1,
            claims_per_generation=1,
        ),
    )
    instance = PlaybillInstance.open(fixture.managed_root, trust_root=fixture.instance.trust_root)
    with instance.bind_accepted_projection(instance.accepted_coordinate()):
        pass
    with instance.accepted_history_reader():
        pass
    return instance


def test_bulk_claims_share_sources_and_records_preserving_selected_order(instance, monkeypatch):
    coordinate = instance.accepted_coordinate()
    with instance.bind_accepted_projection(coordinate) as projection:
        rows = projection.typed.envelopes(kind="claim")
        identities = tuple(row.identity for row in rows)
        expected = tuple(projection.claim(identity) for identity in reversed(identities))
    batches = []
    original = instance._ledger.read_blobs

    def read(oids):
        batches.append(tuple(oids))
        return original(oids)

    monkeypatch.setattr(instance._ledger, "read_blobs", read)
    instance.verified_change_set_records.clear()
    instance.verified_record_facts.clear()
    instance._blob_bytes_memo.clear()
    # Compiled facts are kept per version; clear them to measure a cold read.
    instance._owner_facts.clear()
    with instance.bind_accepted_projection(coordinate) as projection:
        claim_oids = {
            row[0]
            for row in projection.typed.connection.execute(
                "SELECT m.git_blob_oid FROM members m JOIN claims c ON c.path=m.path"
            )
        }
        actual = projection.claims(tuple(reversed(identities)))
    assert actual == expected
    assert sum(bool(set(batch) & claim_oids) for batch in batches) == 1
    # One source batch and the two generation records, irrespective of Claim count.
    assert len(batches) == 3
    # The instance retains verified records: a later request reads sources only.
    batches.clear()
    with instance.bind_accepted_projection(coordinate) as projection:
        assert projection.claims(tuple(reversed(identities))) == expected
    # Facts for these versions are already compiled, so no source is read again.
    assert not any(set(batch) & claim_oids for batch in batches)


def test_query_facts_match_source_replay_and_read_each_record_once(instance, monkeypatch):
    coordinate = instance.accepted_coordinate()
    source = SimpleNamespace(
        accepted_history=instance.accepted_history,
        tree_at=instance.tree_at,
        body_store=instance.body_store,
    )
    expected = build_accepted_query_facts(source, coordinate=coordinate)
    reads = Counter()
    original = instance.blob_at

    def read(oid, path):
        if path.startswith("changesets/"):
            reads[path] += 1
        return original(oid, path)

    monkeypatch.setattr(instance, "blob_at", read)
    instance.verified_change_set_records.clear()
    instance.verified_record_facts.clear()
    instance._blob_bytes_memo.clear()
    assert build_accepted_query_facts(instance, coordinate=coordinate) == expected
    assert len(reads) == 2
    assert set(reads.values()) == {1}
    # Retained on the instance: a later request re-reads no change-set record.
    reads.clear()
    assert build_accepted_query_facts(instance, coordinate=coordinate) == expected
    assert not reads


def test_floor_reuses_query_claims_instead_of_materializing_another_list(instance, monkeypatch):
    instance.floor_structure_memo.clear()

    def forbidden(*args, **kwargs):
        raise AssertionError("floor already parsed these Claims for its query facts")

    monkeypatch.setattr(ProjectionHandle, "list_claims", forbidden)
    files = service_export_playbill_floor(instance, include=("discovery",))
    assert "manifest.json" in files
    assert any(path.endswith(".profile.json") for path in files)


def test_record_reuse_keeps_fresh_source_checks_and_detached_models(instance, monkeypatch):
    instance._accepted_history_index._canonical_records.clear()
    # Change-set records parse once per exact content, process-wide (content_memo):
    # clear that memo too so this test's first read is a guaranteed, countable parse.
    settlement._CHANGE_SET_PARSES.clear()
    rendered = []
    original = settlement.render_change_set

    def render(record):
        rendered.append(record.sequence)
        return original(record)

    monkeypatch.setattr(settlement, "render_change_set", render)
    reads = []

    def load(oid, path):
        reads.append(path)
        return instance.blob_at(oid, path)

    with instance.accepted_history_reader() as history:
        location = history.claim_law_locations()[0]
        record = history.read_member_record(location, load)
        expected = record.model_copy(deep=True)
        assert history.read_member_record(location, load) == expected
        assert len(reads) == len(rendered) == 1
        # Reusing the generation must still check each member's locator.
        with pytest.raises(ProjectionIntegrityError):
            history.read_member_record(replace(location, artifact_digest="wrong"), load)
        # The resident record is the one sealed, shared record: mutating it in
        # place is refused outright, so a later read cannot see a corrupted one.
        with pytest.raises(TypeError, match="sealed artifact"):
            record.law_evidence[0].result.clear()
    with instance.accepted_history_reader() as history:
        assert history.read_member_record(location, load) == expected
    assert len(reads) == 2
    assert len(rendered) == 1
    with instance.accepted_history_reader() as history:
        with pytest.raises(ProjectionIntegrityError, match="unavailable"):
            history.read_member_record(location, lambda oid, path: None)
        with pytest.raises(SettlementIntegrityError, match="not canonical"):
            history.read_member_record(location, lambda oid, path: load(oid, path) + b" ")


def test_oversized_claim_scans_share_one_bounded_set_of_parses(instance, monkeypatch):
    import gc
    import weakref

    from cruxible_client.contracts import claims
    from cruxible_core.service.discovery.next import _historical_claim_artifact

    coordinate = instance.accepted_coordinate()
    with instance.bind_accepted_projection(coordinate) as projection:
        rows = tuple(projection.typed.envelopes(kind="claim"))
    bodies = instance.blobs_at(coordinate.git_oid, tuple(row.path for row in rows))
    capacity = 4
    assert len(rows) > capacity
    parses = claims._CLAIM_PARSES
    parses.clear()
    monkeypatch.setattr(parses, "_capacity", capacity)
    instance.derived.clear()
    seen = []
    parse = claims._parse_claim

    def counted(raw, *, path):
        value = parse(raw, path=path)
        seen.append(weakref.ref(value))
        return value

    monkeypatch.setattr(claims, "_parse_claim", counted)

    def scan(history):
        # Alternate exact-byte reads with the accepted-location shortcut.
        # The scan itself must never be a strong owner between passes.
        for row in rows:
            direct = claims.parse_claim(bodies[row.path], path=row.path)
            located = _historical_claim_artifact(
                instance,
                coordinate=coordinate,
                identity=row.identity,
                digest=row.artifact_digest,
                history_reader=history,
            )
            assert located is direct
            assert instance.parsed_claim_memo.get((row.path, row.artifact_digest)) is direct

    with instance.accepted_history_reader() as history:
        scan(history)
        assert len(seen) == len(rows)
        scan(history)
    gc.collect()
    assert len(seen) < 2 * len(rows)  # cyclic LRU thrashing would miss every time
    assert sum(ref() is not None for ref in seen) == capacity
    held = next(ref() for ref in seen if ref() is not None)
    key = (claims.claim_path(held.identity.name), claims.claim_artifact_digest(held).tagged)
    assert instance.parsed_claim_memo.get(key) is held
    instance.derived.clear()
    assert instance.parsed_claim_memo.get(key) is None
    assert claims.parse_claim(bodies[key[0]], path=key[0]) is held
    parses.clear()


def test_released_verified_and_exact_reads_share_only_one_retained_record(instance, monkeypatch):
    import gc
    import weakref

    from cruxible_client.contracts.content_memo import ParseMemo
    from cruxible_core.ledger import recovery

    memo = ParseMemo(capacity=1, max_bytes=16 << 20)
    monkeypatch.setattr(settlement, "_CHANGE_SET_PARSES", memo)
    recovery.reset_released_records()
    instance.verified_change_set_records.clear()
    with instance.accepted_history_reader() as history:
        generation = history.generation(history.sequence - 1)
    released = instance.accepted_history()[generation.sequence]
    assert released.retained_record is None
    raw = instance.blob_at(generation.git_oid, generation.source_record_path)
    record = settlement.parse_change_set_record(raw, path=generation.source_record_path)
    assert released.record is record
    with pytest.raises(SettlementIntegrityError):
        _ = replace(released, sequence=released.sequence + 1).record
    assert instance.retained_record_reader().read(generation) is record
    assert instance.verified_change_set_records.get(generation).record() is record
    path = record.members[0].path
    inherited = instance._projection_history((path,))
    change = next(c for c in inherited[path] if c.sequence == generation.sequence)
    assert change.record_path == generation.source_record_path
    assert change.changeset_digest == record.changeset_digest
    assert change.candidate_digest == record.candidate_digest
    ref = weakref.ref(record)
    del record
    # Evict the exact parse. Neither locator nor its path index owns another tree.
    settlement.parse_change_set_record(raw, path="other")
    gc.collect()
    assert ref() is None
    # Activating another change to this member only needs its verified history.
    # It must not reparse every sibling's proofs after the exact memo evicts it.
    with monkeypatch.context() as patch:

        def fail(*args, **kwargs):
            pytest.fail("prior member history reparsed an evicted receipt")

        patch.setattr(settlement, "_parse_change_set_record", fail)
        assert instance._projection_history((path,)) == inherited
        with instance.accepted_history_reader() as history:
            location = next(
                item
                for item in history.member_history(path)
                if item.sequence == generation.sequence
            )
            reader = instance.retained_record_reader()
            for forged in (
                replace(location, artifact_digest="wrong"),
                replace(location, member_ordinal=-1),
                replace(location, artifact_kind="wrong"),
                replace(location, member_path="wrong"),
            ):
                with pytest.raises(ProjectionIntegrityError, match="locator differs"):
                    reader.verify_member_location(generation, forged, None)
    with monkeypatch.context() as patch:
        patch.setattr(instance, "blob_at", lambda oid, path: None)
        with pytest.raises(ProjectionIntegrityError, match="source record is unavailable"):
            instance._projection_history((path,))
    assert released.record is instance.retained_record_reader().read(generation)
