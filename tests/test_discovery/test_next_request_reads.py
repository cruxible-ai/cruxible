"""One next request shares accepted inputs without caching mutable observations."""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from cruxible_client.contracts.canonical import canonical_bytes
from cruxible_client.contracts.claims import claim_citation_references
from cruxible_client.contracts.errors import ProjectionIntegrityError
from cruxible_core.service.claims.claims import _claim_from_view, service_list_playbill_claims
from cruxible_core.service.discovery import next as playbill_next
from cruxible_core.service.discovery import query as playbill_query
from cruxible_core.service.discovery.next import NextDriftObservation
from tests.test_indexes.test_projection_next import (
    _claim_backing,
    _query_backing,
    _request,
)
from tests.test_query.test_query_execution_service import _instance_with_query


def _eager_law_evidence(instance: Any, *, at: Any) -> dict[str, Any]:
    """The reference fold's law evidence: the whole map, materialized up front.

    This is the eager index the read cut removed from the Claim services; the
    reference fold keeps it here so next's lazy map is still compared with it.
    """
    from cruxible_core.service.evidence.evidence import _claim_read_history_index

    return dict(_claim_read_history_index(instance, coordinate=at).law_evidence)


def _uncached_folds(monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise the previous eager folds without their request-local inputs."""
    monkeypatch.setattr(playbill_next, "_claim_threshold_evidence", _eager_law_evidence)
    for name in (
        "_claim_items",
        "_citation_commitments",
        "_projection_items",
        "_claim_dependency_items",
    ):
        original = getattr(playbill_next, name)

        def uncached(*args: Any, _original: Any = original, **kwargs: Any) -> Any:
            kwargs.pop("claims", None)
            kwargs.pop("facts_reader", None)
            return _original(*args, **kwargs)

        monkeypatch.setattr(playbill_next, name, uncached)


def _rich_request(instance: Any) -> Any:
    return _request(
        instance,
        backing=(_claim_backing(instance, stale=True), _query_backing(instance, stale=True)),
        dirty=True,
    )


def test_next_shares_population_and_facts_without_changing_complete_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    instance, _owner = _instance_with_query(tmp_path)
    request = _rich_request(instance)
    # One fact row per live Claim: the world's two, and its Subjects' key Claims.
    claims = len(playbill_next.service_list_playbill_claims(instance).claims)
    counts: Counter[str] = Counter()
    original_list = playbill_next.service_list_playbill_claims
    original_row = playbill_query._fact_row
    monkeypatch.setattr(
        instance, "tree_at", lambda _oid: pytest.fail("next selected reads must not load the world")
    )

    def listed(*args: Any, **kwargs: Any) -> Any:
        counts["population"] += 1
        return original_list(*args, **kwargs)

    def row(*args: Any, **kwargs: Any) -> Any:
        counts["fact_row"] += 1
        return original_row(*args, **kwargs)

    monkeypatch.setattr(playbill_next, "service_list_playbill_claims", listed)
    monkeypatch.setattr(playbill_query, "_fact_row", row)
    optimized = playbill_next.service_playbill_next(instance, request=request)
    assert counts == {"population": 1, "fact_row": claims}
    # A block's findings share one row; the reasons are all still reported.
    assert {
        reason
        for item in optimized.items
        for reason in (item.reason, *(finding.reason for finding in item.findings))
    }.issuperset({"projection_dirty", "projection_backing_stale"})

    counts.clear()
    _uncached_folds(monkeypatch)
    uncached = playbill_next.service_playbill_next(instance, request=request)
    assert counts["population"] == 3
    # Two whole-population folds, and one scoped to the query's predicate (the two
    # stated Claims).
    assert counts["fact_row"] == 2 * claims + 2
    assert canonical_bytes(optimized.model_dump(mode="json")) == canonical_bytes(
        uncached.model_dump(mode="json")
    )


def test_retired_population_preserves_complete_next_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.core_support._published_world import published_world, retire_claim

    instance, owner, claim_id = published_world(tmp_path)
    backing = _claim_backing(instance)
    retire_claim(instance, owner, claim_id)
    request = _request(instance, backing=(backing,))
    optimized = playbill_next.service_playbill_next(instance, request=request)
    retired_row = next(
        item for item in optimized.items if item.reason == "projection_backing_stale"
    )
    from cruxible_client.contracts.claim_handles import short_claim_id

    assert retired_row.detail["retired_backings"] == [short_claim_id(backing.identity.qualified)]
    _uncached_folds(monkeypatch)
    assert playbill_next.service_playbill_next(instance, request=request) == optimized


def test_each_next_request_rereads_current_cas_availability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    instance, _owner = _instance_with_query(tmp_path)
    request = _rich_request(instance)
    original = playbill_query._fact_row
    observed: list[bool] = []
    source_digest = instance.body_store().digest_bytes(b"status: ready").tagged

    def row(*args: Any, **kwargs: Any) -> Any:
        result = original(*args, **kwargs)
        if result.accepted.claim.statement.object.value == "ready":
            observed.extend(capture.current_replay_available for capture in result.captures)
        return result

    monkeypatch.setattr(playbill_query, "_fact_row", row)
    first = playbill_next.service_playbill_next(instance, request=request)
    assert observed and all(observed)
    observed.clear()
    assert instance.body_store().erase(source_digest)
    try:
        playbill_next.service_playbill_next(instance, request=request)
        assert observed and not any(observed)
    finally:
        assert instance.body_store().store(b"status: ready").digest == source_digest
    observed.clear()
    assert playbill_next.service_playbill_next(instance, request=request) == first
    assert observed and all(observed)


def test_next_reuses_no_source_or_marker_observation_across_requests(tmp_path: Path) -> None:
    instance, _owner = _instance_with_query(tmp_path)
    claim = _claim_from_view(service_list_playbill_claims(instance).claims[0])
    citation = claim_citation_references(claim)[0]
    from cruxible_client.contracts.captures import parse_capture_envelope
    from cruxible_core.storage.cas import BodyAccessContext

    envelope = parse_capture_envelope(
        instance.body_store().read(
            citation.capture_digest,
            access=BodyAccessContext(principal_id="fixture", can_read_body=True),
        )
    )
    clean = _request(instance, backing=(_claim_backing(instance),))
    assert clean.workspace_observation is not None
    clean = clean.model_copy(
        update={
            "workspace_observation": clean.workspace_observation.model_copy(
                update={
                    "drift_observations": (
                        NextDriftObservation(
                            citation_id=citation.citation_id,
                            expected_commitment_digest=envelope.commitment.digest,
                            observed_commitment_digest=envelope.commitment.digest,
                        ),
                    )
                }
            )
        }
    )
    changed = _request(instance, backing=(_claim_backing(instance),), dirty=True)
    assert changed.workspace_observation is not None
    changed = changed.model_copy(
        update={
            "workspace_observation": changed.workspace_observation.model_copy(
                update={
                    "drift_observations": (
                        NextDriftObservation(
                            citation_id=citation.citation_id,
                            expected_commitment_digest=envelope.commitment.digest,
                            observed_commitment_digest="sha256:" + "f" * 64,
                        ),
                    )
                }
            )
        }
    )
    first = playbill_next.service_playbill_next(instance, request=clean)
    dirty = playbill_next.service_playbill_next(instance, request=changed)
    assert {item.reason for item in dirty.items}.issuperset(
        {"projection_dirty", "citation_drifted"}
    )
    assert "projection_dirty" not in {item.reason for item in first.items}
    assert "citation_drifted" not in {item.reason for item in first.items}
    assert dirty.result_digest != first.result_digest
    assert playbill_next.service_playbill_next(instance, request=clean) == first


def test_failed_initial_population_load_preserves_per_fold_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    instance, _owner = _instance_with_query(tmp_path)
    request = _rich_request(instance)
    expected = playbill_next.service_playbill_next(instance, request=request)
    original = playbill_next.service_list_playbill_claims
    calls = 0

    def fail_once(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ProjectionIntegrityError("synthetic unavailable population projection")
        return original(*args, **kwargs)

    monkeypatch.setattr(playbill_next, "service_list_playbill_claims", fail_once)
    assert playbill_next.service_playbill_next(instance, request=request) == expected
    assert calls == 3


def test_persistent_population_failure_retains_the_standalone_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    instance, _owner = _instance_with_query(tmp_path)
    request = _rich_request(instance)

    def unavailable(*args: Any, **kwargs: Any) -> Any:
        raise ProjectionIntegrityError("synthetic malformed population projection")

    monkeypatch.setattr(playbill_next, "service_list_playbill_claims", unavailable)
    with pytest.raises(ProjectionIntegrityError) as optimized:
        playbill_next.service_playbill_next(instance, request=request)
    _uncached_folds(monkeypatch)
    with pytest.raises(ProjectionIntegrityError) as uncached:
        playbill_next.service_playbill_next(instance, request=request)
    assert str(optimized.value) == str(uncached.value)


def test_summary_matches_next_with_mutable_observations_and_retirement(tmp_path: Path) -> None:
    instance, _owner = _instance_with_query(tmp_path)
    for request in (
        _rich_request(instance),
        _request(instance, backing=(_claim_backing(instance),)),
    ):
        request = playbill_next.NextRequest(**request.model_dump(exclude={"tag"}))
        for missing in (False, True, False):
            source = b"status: ready"
            if missing:
                assert instance.body_store().erase(
                    instance.body_store().digest_bytes(source).tagged
                )
            else:
                instance.body_store().store(source)
            full = playbill_next.service_playbill_next(instance, request=request)
            summary = playbill_next.summarize_playbill_next(instance, request=request)
            assert summary.items == full.items[:3]
            assert summary.total_items == full.total_items

    from tests.core_support._published_world import published_world, retire_claim

    (tmp_path / "retired").mkdir()
    retired_instance, owner, claim_id = published_world(tmp_path / "retired")
    retire_claim(retired_instance, owner, claim_id)
    request = request.model_copy(
        update={
            "at": playbill_next.AcceptedCoordinate.from_internal(
                retired_instance.accepted_coordinate()
            ),
            "workspace_observation": None,
        }
    )
    full = playbill_next.service_playbill_next(retired_instance, request=request)
    summary = playbill_next.summarize_playbill_next(retired_instance, request=request)
    assert summary.items == full.items[:3]
    assert summary.total_items == full.total_items


def test_summary_bounds_rows_to_the_first_three_problems(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    instance, _owner = _instance_with_query(tmp_path)
    request = playbill_next.NextRequest(**_rich_request(instance).model_dump(exclude={"tag"}))
    queue = playbill_next._next_queue(
        instance, request=request, caller_principal_id=None, caller_rung=None
    )
    template = queue.items[0]
    items = tuple(
        template.model_copy(update={"subject_identity": str(i)})
        for i in range(playbill_next.NEXT_MAX_LIMIT + 1)
    )
    monkeypatch.setattr(playbill_next, "_next_queue", lambda *a, **kw: replace(queue, items=items))
    summary = playbill_next.summarize_playbill_next(instance, request=request)
    assert [item.subject_identity for item in summary.items] == ["0", "1", "2"]
    assert summary.total_items == len(items)


def test_summary_avoids_cards_health_and_unneeded_dependency_facts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    instance, _owner = _instance_with_query(tmp_path)
    original = _request(instance, backing=(_claim_backing(instance),))
    request = playbill_next.NextRequest(
        **{**original.model_dump(exclude={"tag"}), "workspace_observation": None}
    )
    full = playbill_next.service_playbill_next(instance, request=request)

    def unwanted(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("summary constructed an unused card, fact, health facet or law account")

    monkeypatch.setattr(playbill_next, "service_list_playbill_claims", unwanted)
    monkeypatch.setattr(playbill_next, "_compiler_health", unwanted)
    monkeypatch.setattr(playbill_next._AcceptedQueryFactsRead, "build", unwanted)
    from cruxible_core.service.evidence.evidence import _IndexedClaimLawEvidence

    monkeypatch.setattr(_IndexedClaimLawEvidence, "__getitem__", unwanted)
    summary = playbill_next.summarize_playbill_next(instance, request=request)
    assert summary.items == full.items[:3]
    assert summary.total_items == full.total_items


@pytest.mark.parametrize("shape", ["one_capture", "revision_71_pair"])
def test_located_own_words_commit_their_section_to_drift(tmp_path: Path, shape: str) -> None:
    """Editing a section a Claim's own words stand in drifts that Claim, in both shapes.

    The own words are a copy no rule here admits (a ``self`` type), so only
    their location commits them: one located own-words Capture, or an older
    pair's located copy. The commitment is the section's bytes in its file,
    under its heading path, which the client compares with the file as it is.
    """

    from tests.test_claims.test_claim_located_own_words import LocatedWorld, located
    from tests.test_claims.test_claim_type_v7_revisions import WHEN, v7_type
    from tests.test_claims.test_identity_evidence_rules import SOURCE

    world = LocatedWorld(tmp_path)
    world.seed(v7_type())
    observation = located(b"status: ready\n")
    if shape == "one_capture":
        tree, path = world.author_located(observation)
        world.accept(tree, name="located")
        from cruxible_client.contracts.claims import parse_claim

        claim_id = parse_claim(tree[path], path=path).identity.name
    else:
        claim_id = world.legacy(observation).claim_id
    claim = world.claim(claim_id)
    from cruxible_client.contracts.projection import AcceptedCoordinate

    inventory = playbill_next._citation_commitments(
        world.instance,
        coordinate=AcceptedCoordinate.from_internal(world.instance.accepted_coordinate()),
        evaluation_time=WHEN,
    )
    committed = [
        inventory.by_id[item.citation_id]
        for item in claim.backing.citations  # type: ignore[union-attr]
        if item.citation_id in inventory.by_id
    ]
    (commitment,) = committed
    assert commitment.source_id == SOURCE
    assert commitment.section == ("Status",)
    assert commitment.commitment_digest == observation.selected_bytes_digest
