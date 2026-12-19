"""Tests for @projection_request scoping on discovery reads and QueryVocabulary caching."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from cruxible_client.contracts.artifacts import ArtifactIdentity
from cruxible_client.contracts.claim_types import ClaimType, claim_type_path, render_claim_type
from cruxible_client.contracts.compact_query import QueryRequest
from cruxible_client.contracts.get_reads import GetRequest
from cruxible_core.ledger.git import GitLedger
from cruxible_core.runtime.instance import PlaybillInstance
from cruxible_core.service.discovery.compact_query import service_playbill_query
from cruxible_core.service.discovery.get import service_playbill_get
from cruxible_core.service.discovery.orient import service_playbill_orient
from cruxible_core.service.discovery.query_vocabulary import (
    QueryVocabulary,
    load_query_vocabulary,
)
from cruxible_core.storage.cas import BodyAccessContext
from tests.core_support._knowledge_loop_support import seed_claims

EVALUATION_TIME = datetime(2026, 8, 21, 14, tzinfo=UTC)
ACCESS = BodyAccessContext(principal_id="read-test", can_read_body=True)


def _count_physical_binds(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    original = PlaybillInstance._bind_accepted_projection

    def counting(self: PlaybillInstance, coordinate: Any, **kwargs: Any) -> Any:
        calls.append(coordinate.git_oid)
        return original(self, coordinate, **kwargs)

    monkeypatch.setattr(PlaybillInstance, "_bind_accepted_projection", counting)
    return calls


def test_discovery_reads_bind_accepted_projection_once_per_request(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    instance, _owner = seed_claims(tmp_path)
    coordinate = instance.accepted_coordinate()
    with instance.bind_accepted_projection(coordinate) as projection:
        subject_row = projection.typed.connection.execute(
            "SELECT subject_kind, subject_id FROM subjects LIMIT 1"
        ).fetchone()
        assert subject_row is not None
        subject_kind, subject_id = str(subject_row[0]), str(subject_row[1])

    # Warm QueryVocabulary cache so we test query/orient/get projection reuse directly.
    load_query_vocabulary(instance, coordinate)

    binds = _count_physical_binds(monkeypatch)
    service_playbill_query(
        instance,
        request=QueryRequest(kind=subject_kind, limit=10, evaluation_time=EVALUATION_TIME),
    )
    assert len(binds) == 1

    binds.clear()
    service_playbill_orient(instance, evaluation_time=EVALUATION_TIME)
    assert len(binds) == 1

    binds.clear()
    service_playbill_get(
        instance,
        request=GetRequest(
            ref=f"{subject_kind}/{subject_id}",
            evaluation_time=EVALUATION_TIME,
        ),
        access=ACCESS,
    )
    assert len(binds) == 1


def test_query_vocabulary_cold_build_batches_prefetch_and_warm_read_hits_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    instance, _owner = seed_claims(tmp_path)
    coordinate = instance.accepted_coordinate()
    instance.derived.clear()

    blob_batches: list[tuple[str, ...]] = []
    original_read_blobs = GitLedger.read_blobs

    def counting_read_blobs(self: GitLedger, oids: tuple[str, ...]) -> dict[str, bytes]:
        blob_batches.append(tuple(oids))
        return original_read_blobs(self, oids)

    monkeypatch.setattr(GitLedger, "read_blobs", counting_read_blobs)
    binds = _count_physical_binds(monkeypatch)

    first = load_query_vocabulary(instance, coordinate)
    assert isinstance(first, QueryVocabulary)
    assert len(binds) == 1
    assert len(blob_batches) == 1
    assert len(blob_batches[0]) >= len(first.predicates)

    # Cached vocabulary is immutable so callers cannot poison shared state.
    with pytest.raises(TypeError):
        first.predicates["mutated.field"] = next(iter(first.predicates.values()))  # type: ignore[index]

    binds.clear()
    blob_batches.clear()
    second = load_query_vocabulary(instance, coordinate)
    assert second is first
    assert binds == []
    assert blob_batches == []

    # Clearing derived state drops the vocabulary memo cleanly.
    instance.derived.clear()
    third = load_query_vocabulary(instance, coordinate)
    assert third == first
    assert len(binds) == 1


def test_query_vocabulary_cache_is_isolated_across_instances_and_tracks_new_generations(
    tmp_path: Path,
) -> None:
    first_dir = tmp_path / "first"
    second_dir = tmp_path / "second"
    first_dir.mkdir()
    second_dir.mkdir()
    first_instance, owner = seed_claims(first_dir)
    second_instance, _other_owner = seed_claims(second_dir)

    coord_first = first_instance.accepted_coordinate()
    coord_second = second_instance.accepted_coordinate()
    vocab_first = load_query_vocabulary(first_instance, coord_first)
    vocab_second = load_query_vocabulary(second_instance, coord_second)
    assert vocab_first is not vocab_second

    # Accept a new ClaimType on first_instance; the new coordinate must reflect it.
    sample = next(iter(vocab_first.predicates.values())).claim_type
    new_predicate = f"{sample.allowed_subject_kinds[0]}.extra_cached_probe"
    new_claim_type: ClaimType = sample.model_copy(
        update={
            "identity": ArtifactIdentity(kind="ClaimType", name=new_predicate),
            "predicate": new_predicate,
        }
    )
    from tests.core_support._candidate_support import submit_member_candidate
    from tests.core_support._retirement_support import activate_proposal

    inspection = submit_member_candidate(
        first_instance,
        members={claim_type_path(new_predicate): render_claim_type(new_claim_type)},
        actor_id=owner.principal.principal_id,
        proposal_name="extra-cached-probe",
        proposal_family="definitions",
        timestamp="2026-08-21T14:00:00.000000Z",
    )
    assert inspection.proposal.candidate is not None
    activate_proposal(
        first_instance,
        owner,
        inspection.proposal.admission.proposal_id,
        candidate_digest=inspection.proposal.candidate.candidate_digest,
    )

    updated_coord = first_instance.accepted_coordinate()
    assert updated_coord != coord_first
    updated_vocab = load_query_vocabulary(first_instance, updated_coord)
    assert new_predicate in updated_vocab.predicates
    assert new_predicate not in load_query_vocabulary(first_instance, coord_first).predicates
    assert new_predicate not in load_query_vocabulary(second_instance, coord_second).predicates


def test_query_vocabulary_cache_is_bounded_lru(tmp_path: Path) -> None:
    instance, _owner = seed_claims(tmp_path)
    memo = instance.query_vocabulary_memo
    assert memo.status()["max_entries"] == 16
    sample = load_query_vocabulary(instance, instance.accepted_coordinate())
    for idx in range(20):
        memo.put(("oid", str(idx), "sem", "gen"), sample, weight=1)
    assert len(memo) == 16
    assert memo.get(("oid", "0", "sem", "gen")) is None
    assert memo.get(("oid", "19", "sem", "gen")) is sample


def test_projection_request_preserves_keyword_instance_calls(tmp_path: Path) -> None:
    instance, _owner = seed_claims(tmp_path)
    orient_result = service_playbill_orient(instance=instance)
    assert orient_result.coordinate.git_oid == instance.accepted_coordinate().git_oid
    kind = orient_result.kinds[0].kind
    query_result = service_playbill_query(instance=instance, request=QueryRequest(kind=kind))
    assert query_result.kind == kind
    first_subject = str(query_result.rows[0]["subject"])
    get_result = service_playbill_get(
        instance=instance, request=GetRequest(ref=first_subject), access=ACCESS
    )
    assert instance.accepted_coordinate().git_oid.startswith(get_result.coordinate.git_oid)
