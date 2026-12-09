"""The surviving coverage-v3 resolver retains the frozen coverage laws."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from cruxible_client.contracts.canonical import canonical_bytes
from cruxible_client.contracts.errors import ReadRefusalError
from cruxible_core.coverage.contracts import (
    COVERAGE_HEALTH_ABSENCE_IS_FACTUAL,
    COVERAGE_HEALTH_PROVES_FRESHNESS,
    COVERAGE_HEALTH_RANK,
    COVERAGE_HEALTH_STATES,
    COVERAGE_MATCH_STATES,
    MATCH_STATE_PRECEDENCE,
    CoverageCardBudget,
    CoverageCardV2,
    CoverageSelection,
    CoverageSpanRequestV1,
    CoverageSpanResultV3,
    LogicalSourceIdentity,
    coverage_span_match_state,
)
from cruxible_core.coverage.resolver import resolve_coverage_v3
from tests.core_support._coverage_support import (
    CITED,
    EPILOGUE,
    HANDBOOK,
    PREAMBLE,
    capture,
    index_v2,
    manifest_v2,
    overlay,
    profile,
    request,
    working,
)

GOLDEN = Path(__file__).parents[1] / "goldens" / "playbill" / "coverage-grammar-v3.json"
HANDBOOK_BODY = PREAMBLE + CITED + EPILOGUE


def _resolve(
    *,
    access=None,
    published: bool = True,
    watcher_health: str = "absent",
):
    citations = index_v2(capture(HANDBOOK, CITED))
    snapshot = overlay(working(HANDBOOK, HANDBOOK_BODY), citations=citations)
    body = manifest_v2(citations, snapshot, watcher_health=watcher_health) if published else None
    return resolve_coverage_v3(
        request(HANDBOOK),
        index=citations,
        overlay=snapshot,
        access=access or profile(),
        manifest=body,
    )


def test_unprovable_freshness_never_emits_exact() -> None:
    unpublished = _resolve(published=False)
    degraded = _resolve(watcher_health="degraded")

    for result, health in ((unpublished, "unavailable"), (degraded, "stale")):
        span = result.spans[0]
        assert span.health == health
        assert COVERAGE_HEALTH_PROVES_FRESHNESS[span.health] is False
        assert span.match_state == "candidate"
        assert all("freshness_unprovable" in card.reason_codes for card in span.cards)
        assert span.absence_is_factual is False


def test_restricted_coverage_is_gated_without_a_false_none_or_disclosure() -> None:
    citations = index_v2(capture(HANDBOOK, CITED, access_class="restricted"))
    snapshot = overlay(working(HANDBOOK, HANDBOOK_BODY), citations=citations)
    body = manifest_v2(citations, snapshot)

    disclosed = resolve_coverage_v3(
        request(HANDBOOK),
        index=citations,
        overlay=snapshot,
        access=profile(),
        manifest=body,
    ).spans[0]
    hidden = resolve_coverage_v3(
        request(HANDBOOK),
        index=citations,
        overlay=snapshot,
        access=profile(disclose=False),
        manifest=body,
    ).spans[0]
    permitted = resolve_coverage_v3(
        request(HANDBOOK),
        index=citations,
        overlay=snapshot,
        access=profile(permitted=("instance", "public", "restricted")),
        manifest=body,
    ).spans[0]

    assert (disclosed.match_state, disclosed.health, disclosed.absence_is_factual) == (
        "none",
        "denied",
        False,
    )
    assert "restricted_access_class" in disclosed.coverage.reason_codes
    assert disclosed.coverage.omitted_for_access == ("coverage",)
    assert (hidden.match_state, hidden.health, hidden.absence_is_factual) == (
        "none",
        "partial",
        False,
    )
    assert "boundary_incomplete" in hidden.coverage.reason_codes
    assert "restricted_access_class" not in hidden.coverage.reason_codes
    assert hidden.coverage.omitted_for_access == ()
    assert (permitted.match_state, permitted.health) == ("exact", "complete")


def test_selection_windowing_excludes_an_out_of_window_citation() -> None:
    citations = index_v2(capture(HANDBOOK, CITED))
    snapshot = overlay(working(HANDBOOK, HANDBOOK_BODY), citations=citations)
    body = manifest_v2(citations, snapshot)
    windowed = request(HANDBOOK).model_copy(
        update={
            "spans": (
                CoverageSpanRequestV1(
                    source=HANDBOOK,
                    selection=CoverageSelection(start_byte=0, end_byte=4),
                ),
            )
        }
    )

    span = resolve_coverage_v3(
        windowed,
        index=citations,
        overlay=snapshot,
        access=profile(),
        manifest=body,
    ).spans[0]

    assert span.match_state == "none"
    assert span.health == "complete"
    assert span.absence_is_factual is True


@pytest.mark.parametrize("candidate_budget", [0, 1, 4])
def test_duplicate_cited_window_beside_an_exact_window_refuses_with_occurrence_repair(
    candidate_budget: int,
) -> None:
    source = LogicalSourceIdentity(plane="external", identity="reports.md")
    short, long = b"Count large 2", b"Count large 22"
    content = short + b"\n" + long + b"\n"
    citations = index_v2(
        capture(source, short, name="short"),
        capture(source, long, name="long"),
    )
    snapshot = overlay(working(source, content), citations=citations)
    arguments = dict(
        index=citations,
        overlay=snapshot,
        access=profile(),
        manifest=manifest_v2(citations, snapshot),
    )
    asked = request(source).model_copy(
        update={"budget": CoverageCardBudget(max_candidate_cards_per_span=candidate_budget)}
    )
    if candidate_budget == 0:
        # Clipped ambiguity remains a partial boundary, with no claim to have
        # returned an ambiguous occurrence that was omitted from the answer.
        span = resolve_coverage_v3(asked, **arguments).spans[0]
        assert span.health == "partial"
        assert span.omitted_card_count == 2
        assert span.ambiguous_occurrence_count == 0
        return

    with pytest.raises(ReadRefusalError) as caught:
        resolve_coverage_v3(asked, **arguments)

    refusal = caught.value
    assert refusal.error_code == "cruxible.coverage.occurrence_ambiguous"
    assert refusal.http_status == 409
    assert refusal.repair.operation == "cruxible.coverage.resolve"
    assert set(refusal.candidates) <= {
        "external:reports.md bytes 0:13",
        "external:reports.md bytes 14:27",
    }
    assert len(refusal.candidates) == min(candidate_budget, 2)
    if candidate_budget == 4:
        assert refusal.candidates == (
            "external:reports.md bytes 0:13",
            "external:reports.md bytes 14:27",
        )
    assert all(location in refusal.repair_line for location in refusal.candidates)
    # Exercise the same error envelope and SDK reconstruction as the HTTP
    # boundary, so this refusal cannot regress to an internal server error.
    from cruxible_client.errors import response_to_error
    from cruxible_core.server.errors import error_to_response

    status, body = error_to_response(refusal)
    restored = response_to_error(status, body)
    assert status == 409
    assert isinstance(restored, ReadRefusalError)
    assert restored.candidates == refusal.candidates
    assert restored.repair == refusal.repair


def test_card_and_span_laws_refuse_authority_equivalence_and_false_freshness() -> None:
    span = _resolve().spans[0]
    card = span.cards[0]

    with pytest.raises(ValidationError, match="equivalence-resolving match basis"):
        CoverageCardV2.model_validate(
            card.model_dump(mode="json")
            | {"match_basis": "exact_alias", "match_state": "candidate"}
        )
    with pytest.raises(ValidationError):
        CoverageCardV2.model_validate(
            card.model_dump(mode="json")
            | {"grants_mutation_authority": True, "match_state": "candidate"}
        )
    with pytest.raises(ValidationError, match="proves freshness"):
        CoverageSpanResultV3.model_validate(span.model_dump(mode="json") | {"health": "stale"})
    with pytest.raises(ValidationError, match="factual exactly when"):
        CoverageSpanResultV3(
            request=CoverageSpanRequestV1(source=HANDBOOK),
            match_state="none",
            health="denied",
            absence_is_factual=True,
            coverage=span.coverage,
        )


def test_same_v3_inputs_resolve_byte_identically() -> None:
    first = _resolve()
    second = _resolve()

    assert canonical_bytes(first.model_dump(mode="json")) == canonical_bytes(
        second.model_dump(mode="json")
    )


def test_span_rollup_never_masks_drift_behind_an_exact_card() -> None:
    exact = _resolve().spans[0].cards[0]
    drifted = exact.model_copy(
        update={
            "match_state": "drifted",
            "occurrence_identity_digest": None,
            "expected_commitment_digest": exact.observed_commitment_digest,
            "observed_commitment_digest": "sha256:" + "f" * 64,
            "reason_codes": ("commitment_superseded",),
        }
    )

    assert coverage_span_match_state((exact.match_state, drifted.match_state)) == "drifted"
    with pytest.raises(ValidationError, match="never hides drift"):
        CoverageSpanResultV3(
            request=CoverageSpanRequestV1(source=HANDBOOK),
            match_state="exact",
            health="complete",
            absence_is_factual=False,
            cards=tuple(sorted((exact, drifted), key=lambda card: card.sort_key)),
            coverage=_resolve().spans[0].coverage,
        )


def test_resolver_summary_counts_a_mixed_exact_and_drifted_source_as_drifted() -> None:
    second = b"The deployment window is Friday.\n"
    citations = index_v2(
        capture(HANDBOOK, CITED, name="still-exact"),
        capture(HANDBOOK, second, name="now-drifted"),
    )
    snapshot = overlay(
        working(HANDBOOK, PREAMBLE + CITED + b"The deployment window is Monday.\n"),
        citations=citations,
    )

    result = resolve_coverage_v3(
        request(HANDBOOK),
        index=citations,
        overlay=snapshot,
        access=profile(),
        manifest=manifest_v2(citations, snapshot),
    )

    assert {card.match_state for card in result.spans[0].cards} == {"exact", "drifted"}
    assert result.spans[0].match_state == "drifted"
    assert (result.summary.exact, result.summary.drifted) == (0, 1)


def test_the_frozen_coverage_v3_grammar_matches_its_golden() -> None:
    fixture = json.loads(GOLDEN.read_bytes())

    assert fixture == {
        "health_absence_is_factual": dict(COVERAGE_HEALTH_ABSENCE_IS_FACTUAL),
        "health_proves_freshness": dict(COVERAGE_HEALTH_PROVES_FRESHNESS),
        "health_rank": dict(COVERAGE_HEALTH_RANK),
        "health_states": list(COVERAGE_HEALTH_STATES),
        "match_state_precedence": dict(MATCH_STATE_PRECEDENCE),
        "match_states": list(COVERAGE_MATCH_STATES),
    }


def test_private_lookup_indexes_preserve_serialization_equality_and_digests() -> None:
    from cruxible_core.coverage.indexes import (
        evidence_citation_index_digest,
        working_occurrence_overlay_digest,
    )
    from cruxible_core.coverage.manifest import coverage_manifest_digest_v2

    other = LogicalSourceIdentity(plane="external", identity="other-doc")
    missing = LogicalSourceIdentity(plane="external", identity="missing-doc")
    citations = index_v2(
        capture(HANDBOOK, CITED, name="handbook-cited"),
        capture(other, PREAMBLE, name="other-preamble"),
    )
    snapshot = overlay(
        working(HANDBOOK, HANDBOOK_BODY),
        working(other, PREAMBLE + EPILOGUE),
        citations=citations,
    )
    manifest = manifest_v2(citations, snapshot)

    before_index_json = canonical_bytes(citations.model_dump(mode="json"))
    before_overlay_json = canonical_bytes(snapshot.model_dump(mode="json"))
    before_manifest_json = canonical_bytes(manifest.model_dump(mode="json"))
    before_source_json = canonical_bytes(HANDBOOK.model_dump(mode="json"))
    before_digests = (
        evidence_citation_index_digest(citations),
        working_occurrence_overlay_digest(snapshot),
        coverage_manifest_digest_v2(manifest).tagged,
    )
    before_schemas = (
        citations.model_json_schema(),
        snapshot.model_json_schema(),
        manifest.model_json_schema(),
        HANDBOOK.model_json_schema(),
    )

    fresh_citations = index_v2(
        capture(HANDBOOK, CITED, name="handbook-cited"),
        capture(other, PREAMBLE, name="other-preamble"),
    )
    fresh_snapshot = overlay(
        working(HANDBOOK, HANDBOOK_BODY),
        working(other, PREAMBLE + EPILOGUE),
        citations=fresh_citations,
    )
    fresh_manifest = manifest_v2(fresh_citations, fresh_snapshot)
    fresh_handbook = LogicalSourceIdentity(plane=HANDBOOK.plane, identity=HANDBOOK.identity)

    # Populate every PrivateAttr cache across contracts, indexes, and manifest.
    assert HANDBOOK.sort_key == b"ledger\x00documents/handbook.md"
    # Warmed instances remain equal and hash-identical to fresh uncached instances.
    assert HANDBOOK == fresh_handbook
    assert hash(HANDBOOK) == hash(fresh_handbook)
    assert len(citations.by_logical_source(HANDBOOK)) == 1
    assert citations.by_logical_source(missing) == ()
    first_digest = citations.citations[0].commitment_digest
    assert len(citations.by_commitment(first_digest)) == 1
    assert citations.by_commitment("sha256:" + "0" * 64) == ()
    assert citations == fresh_citations
    assert hash(citations) == hash(fresh_citations)
    assert snapshot.commitment_for(HANDBOOK) is not None
    assert snapshot.commitment_for(missing) is None
    assert len(snapshot.occurrences_for(HANDBOOK)) >= 1
    assert snapshot.occurrences_for(missing) == ()
    handbook_proofs = snapshot.proofs_for(HANDBOOK)
    assert handbook_proofs
    assert all(p.source == HANDBOOK for p in handbook_proofs)
    assert snapshot.proofs_for(missing) == ()
    assert snapshot.scanned_for(missing) == frozenset()
    sample = handbook_proofs[0]
    assert snapshot.scanned(HANDBOOK, sample.commitment_digest, sample.byte_length) is True
    assert snapshot.scanned(missing, sample.commitment_digest, sample.byte_length) is False
    assert snapshot == fresh_snapshot
    assert hash(snapshot) == hash(fresh_snapshot)
    assert manifest.scope.covers(HANDBOOK) is True
    assert manifest.scope.covers(missing) is False
    assert manifest.scope == fresh_manifest.scope
    assert hash(manifest.scope) == hash(fresh_manifest.scope)
    assert manifest.commitment_for(HANDBOOK) is not None
    assert manifest.commitment_for(missing) is None
    assert manifest == fresh_manifest
    assert hash(manifest) == hash(fresh_manifest)

    assert canonical_bytes(citations.model_dump(mode="json")) == before_index_json
    assert canonical_bytes(snapshot.model_dump(mode="json")) == before_overlay_json
    assert canonical_bytes(manifest.model_dump(mode="json")) == before_manifest_json
    assert canonical_bytes(HANDBOOK.model_dump(mode="json")) == before_source_json
    assert (
        evidence_citation_index_digest(citations),
        working_occurrence_overlay_digest(snapshot),
        coverage_manifest_digest_v2(manifest).tagged,
    ) == before_digests
    assert (
        citations.model_json_schema(),
        snapshot.model_json_schema(),
        manifest.model_json_schema(),
        HANDBOOK.model_json_schema(),
    ) == before_schemas


def test_precomputed_digests_avoid_double_hashing_and_preserve_canonical_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cruxible_core.coverage import manifest as manifest_module
    from cruxible_core.coverage import resolver as resolver_module
    from cruxible_core.coverage.contracts import CitationWindowObservation
    from cruxible_core.coverage.indexes import (
        evidence_citation_index_digest,
        working_occurrence_overlay_digest,
    )

    other = LogicalSourceIdentity(plane="external", identity="other-doc")
    citations = index_v2(
        capture(HANDBOOK, CITED, name="handbook-cited"),
        capture(other, PREAMBLE, name="other-preamble"),
    )
    snapshot = overlay(
        working(HANDBOOK, HANDBOOK_BODY),
        working(other, PREAMBLE + EPILOGUE),
        citations=citations,
    )
    handbook_citation = citations.by_logical_source(HANDBOOK)[0]
    cid = "sha256:" + "1" * 64
    extra_ids = frozenset({cid})
    windows = (
        CitationWindowObservation(
            source=HANDBOOK,
            citation_id=cid,
            commitment_digest=handbook_citation.commitment_digest,
            original_start=len(PREAMBLE),
            original_end=len(PREAMBLE) + len(CITED),
            addressable=True,
            observed_window_digest=handbook_citation.commitment_digest,
        ),
    )

    req = request(HANDBOOK, other)
    baseline_manifest = manifest_module.coverage_manifest_body_v2(
        instance_id=req.instance_id,
        index=citations,
        overlay=snapshot,
        access_profile=profile(),
        epoch=0,
    )
    baseline = resolve_coverage_v3(
        req,
        index=citations,
        overlay=snapshot,
        access=profile(),
        manifest=baseline_manifest,
        window_observations=windows,
        additional_window_citation_ids=extra_ids,
    )

    calls = {"index": 0, "overlay": 0}

    def counted_index(idx: object) -> str:
        calls["index"] += 1
        return evidence_citation_index_digest(idx)  # type: ignore[arg-type]

    def counted_overlay(ovl: object) -> str:
        calls["overlay"] += 1
        return working_occurrence_overlay_digest(ovl)  # type: ignore[arg-type]

    monkeypatch.setattr(manifest_module, "evidence_citation_index_digest", counted_index)
    monkeypatch.setattr(manifest_module, "working_occurrence_overlay_digest", counted_overlay)
    monkeypatch.setattr(resolver_module, "evidence_citation_index_digest", counted_index)
    monkeypatch.setattr(resolver_module, "working_occurrence_overlay_digest", counted_overlay)

    idx_digest = counted_index(citations)
    ovl_digest = counted_overlay(snapshot)
    reused_manifest = manifest_module._coverage_manifest_body_v2_with_digests(
        instance_id=req.instance_id,
        index=citations,
        overlay=snapshot,
        access_profile=profile(),
        epoch=0,
        index_digest=idx_digest,
        overlay_digest=ovl_digest,
    )
    reused = resolver_module._resolve_coverage_v3_with_digests(
        req,
        index=citations,
        overlay=snapshot,
        access=profile(),
        manifest=reused_manifest,
        window_observations=windows,
        additional_window_citation_ids=extra_ids,
        index_digest=idx_digest,
        overlay_digest=ovl_digest,
    )

    assert calls == {"index": 1, "overlay": 1}
    assert canonical_bytes(reused.model_dump(mode="json")) == canonical_bytes(
        baseline.model_dump(mode="json")
    )
    assert reused.spans[0].citation_window_observations == windows
    assert reused.spans[1].citation_window_observations == ()


def test_exported_coverage_apis_always_derive_digests_and_verify_manifest() -> None:
    """Public resolver and manifest builders must never accept caller-forged digests."""

    import inspect

    from cruxible_core.coverage import manifest as manifest_module
    from cruxible_core.coverage import resolver as resolver_module

    for fn in (
        resolver_module.resolve_coverage_v3,
        manifest_module.coverage_manifest_body,
        manifest_module.coverage_manifest_body_v2,
    ):
        params = inspect.signature(fn).parameters
        assert "index_digest" not in params, (fn.__name__, params)
        assert "overlay_digest" not in params, (fn.__name__, params)

    other = LogicalSourceIdentity(plane="external", identity="other-doc")
    original_index = index_v2(capture(HANDBOOK, CITED, name="handbook-cited"))
    changed_index = index_v2(
        capture(HANDBOOK, CITED, name="handbook-cited"),
        capture(other, PREAMBLE, name="other-preamble"),
    )
    snapshot = overlay(working(HANDBOOK, HANDBOOK_BODY), citations=original_index)
    prior_manifest = manifest_v2(original_index, snapshot)

    resolved = resolve_coverage_v3(
        request(HANDBOOK),
        index=changed_index,
        overlay=snapshot,
        access=profile(),
        manifest=prior_manifest,
    )
    assert resolved.spans[0].health == "stale"
    assert resolved.spans[0].match_state == "candidate"
    assert "manifest_index_mismatch" in resolved.coverage.reason_codes


def test_warmed_coverage_model_copies_invalidate_derived_caches() -> None:
    """Copying a warmed coverage model with updated fields never leaks stale PrivateAttr caches."""

    import copy
    import pickle

    from cruxible_core.coverage.indexes import WorkingOccurrenceOverlayV2

    other = LogicalSourceIdentity(plane="external", identity="other-doc")
    citations = index_v2(
        capture(HANDBOOK, CITED, name="handbook-cited"),
        capture(other, PREAMBLE, name="other-preamble"),
    )
    snapshot = overlay(
        working(HANDBOOK, HANDBOOK_BODY),
        working(other, PREAMBLE + EPILOGUE),
        citations=citations,
    )
    manifest = manifest_v2(citations, snapshot)

    # 1. Warm all derived PrivateAttr caches on all five models.
    assert HANDBOOK.sort_key == b"ledger\x00documents/handbook.md"
    first_digest = citations.citations[0].commitment_digest
    assert len(citations.by_commitment(first_digest)) == 1
    assert len(citations.by_logical_source(HANDBOOK)) == 1
    assert snapshot.commitment_for(HANDBOOK) is not None
    assert len(snapshot.occurrences_for(HANDBOOK)) >= 1
    proof = snapshot.proofs_for(HANDBOOK)[0]
    assert snapshot.scanned(HANDBOOK, proof.commitment_digest, proof.byte_length) is True
    assert manifest.scope.covers(HANDBOOK) is True
    assert manifest.commitment_for(HANDBOOK) is not None

    # 2. LogicalSourceIdentity shallow/deep model_copy, copy, deepcopy, pickle.
    for deep in (False, True):
        copied_id = HANDBOOK.model_copy(update={"identity": "documents/other.md"}, deep=deep)
        assert copied_id.sort_key == b"ledger\x00documents/other.md"
        assert copied_id != HANDBOOK
    assert copy.copy(HANDBOOK).sort_key == HANDBOOK.sort_key
    assert copy.deepcopy(HANDBOOK).sort_key == HANDBOOK.sort_key
    assert pickle.loads(pickle.dumps(HANDBOOK)).sort_key == HANDBOOK.sort_key
    assert HANDBOOK.sort_key == b"ledger\x00documents/handbook.md"

    # 3. EvidenceCitationIndexV2 copy invalidates both lookup dicts.
    for deep in (False, True):
        empty_index = citations.model_copy(update={"citations": ()}, deep=deep)
        assert empty_index.by_commitment(first_digest) == ()
        assert empty_index.by_logical_source(HANDBOOK) == ()
        assert hash(empty_index) == hash(
            type(citations).model_validate_json(empty_index.model_dump_json())
        )
    assert len(citations.by_logical_source(HANDBOOK)) == 1

    # 4. WorkingOccurrenceOverlayV2 warmed copy matches fresh JSON reconstruction in resolver.
    for deep in (False, True):
        stripped_overlay = snapshot.model_copy(update={"source_scan_proofs": ()}, deep=deep)
        reconstructed = WorkingOccurrenceOverlayV2.model_validate_json(
            stripped_overlay.model_dump_json()
        )
        assert stripped_overlay == reconstructed
        assert hash(stripped_overlay) == hash(reconstructed)
        assert stripped_overlay.proofs_for(HANDBOOK) == ()
        assert stripped_overlay.scanned_for(HANDBOOK) == frozenset()
        assert (
            stripped_overlay.scanned(HANDBOOK, proof.commitment_digest, proof.byte_length) is False
        )

        stripped_manifest = manifest_v2(citations, stripped_overlay)
        from_copy = resolve_coverage_v3(
            request(HANDBOOK),
            index=citations,
            overlay=stripped_overlay,
            access=profile(),
            manifest=stripped_manifest,
        )
        from_fresh = resolve_coverage_v3(
            request(HANDBOOK),
            index=citations,
            overlay=reconstructed,
            access=profile(),
            manifest=stripped_manifest,
        )
        assert from_copy.spans[0].health == "partial"
        assert from_copy.spans[0].match_state == "candidate"
        assert from_copy.spans[0].commitment_scan_proofs == ()
        assert canonical_bytes(from_copy.model_dump(mode="json")) == canonical_bytes(
            from_fresh.model_dump(mode="json")
        )

        emptied_overlay = snapshot.model_copy(
            update={"sources": (), "occurrences": (), "source_scan_proofs": ()},
            deep=deep,
        )
        assert emptied_overlay.commitment_for(HANDBOOK) is None
        assert emptied_overlay.occurrences_for(HANDBOOK) == ()

    # 5. CoverageWorkingSetScopeV1 and CoverageManifestBodyV2 copies invalidate caches.
    for deep in (False, True):
        empty_scope = manifest.scope.model_copy(update={"sources": ()}, deep=deep)
        assert empty_scope.covers(HANDBOOK) is False
        empty_manifest = manifest.model_copy(
            update={"scope": empty_scope, "sources": ()}, deep=deep
        )
        assert empty_manifest.commitment_for(HANDBOOK) is None
    assert manifest.scope.covers(HANDBOOK) is True
    assert manifest.commitment_for(HANDBOOK) is not None


def test_warmed_coverage_model_deprecated_copy_and_replace_invalidate_caches() -> None:
    """Deprecated `BaseModel.copy(update=...)` and `copy.replace` also match fresh JSON models."""

    import copy
    import warnings

    from cruxible_core.coverage.indexes import WorkingOccurrenceOverlayV2

    other = LogicalSourceIdentity(plane="external", identity="other-doc")
    citations = index_v2(
        capture(HANDBOOK, CITED, name="handbook-cited"),
        capture(other, PREAMBLE, name="other-preamble"),
    )
    snapshot = overlay(
        working(HANDBOOK, HANDBOOK_BODY),
        working(other, PREAMBLE + EPILOGUE),
        citations=citations,
    )
    manifest = manifest_v2(citations, snapshot)

    # Warm all five models before copying.
    assert HANDBOOK.sort_key == b"ledger\x00documents/handbook.md"
    first_digest = citations.citations[0].commitment_digest
    assert len(citations.by_commitment(first_digest)) == 1
    assert len(citations.by_logical_source(HANDBOOK)) == 1
    assert snapshot.commitment_for(HANDBOOK) is not None
    assert len(snapshot.occurrences_for(HANDBOOK)) >= 1
    proof = snapshot.proofs_for(HANDBOOK)[0]
    assert snapshot.scanned(HANDBOOK, proof.commitment_digest, proof.byte_length) is True
    assert manifest.scope.covers(HANDBOOK) is True
    assert manifest.commitment_for(HANDBOOK) is not None

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")

        # 1. LogicalSourceIdentity via deprecated copy() (shallow & deep) and copy.replace().
        for deep in (False, True):
            copied_id = HANDBOOK.copy(update={"identity": "documents/other.md"}, deep=deep)
            assert copied_id.sort_key == b"ledger\x00documents/other.md"
        if hasattr(copy, "replace"):
            replaced_id = copy.replace(HANDBOOK, identity="documents/other.md")
            assert replaced_id.sort_key == b"ledger\x00documents/other.md"

        # 2. EvidenceCitationIndexV2 via deprecated copy() and copy.replace().
        for deep in (False, True):
            empty_index = citations.copy(update={"citations": ()}, deep=deep)
            assert empty_index.by_commitment(first_digest) == ()
            assert empty_index.by_logical_source(HANDBOOK) == ()
        if hasattr(copy, "replace"):
            replaced_index = copy.replace(citations, citations=())
            assert replaced_index.by_commitment(first_digest) == ()
            assert replaced_index.by_logical_source(HANDBOOK) == ()

        # 3. WorkingOccurrenceOverlayV2 via deprecated copy() and copy.replace() — resolver parity.
        variants = [
            snapshot.copy(update={"source_scan_proofs": ()}, deep=False),
            snapshot.copy(update={"source_scan_proofs": ()}, deep=True),
        ]
        if hasattr(copy, "replace"):
            variants.append(copy.replace(snapshot, source_scan_proofs=()))
        for stripped_overlay in variants:
            reconstructed = WorkingOccurrenceOverlayV2.model_validate_json(
                stripped_overlay.model_dump_json()
            )
            assert stripped_overlay == reconstructed
            assert stripped_overlay.proofs_for(HANDBOOK) == ()
            assert stripped_overlay.scanned_for(HANDBOOK) == frozenset()
            assert (
                stripped_overlay.scanned(HANDBOOK, proof.commitment_digest, proof.byte_length)
                is False
            )
            stripped_manifest = manifest_v2(citations, stripped_overlay)
            from_copy = resolve_coverage_v3(
                request(HANDBOOK),
                index=citations,
                overlay=stripped_overlay,
                access=profile(),
                manifest=stripped_manifest,
            )
            from_fresh = resolve_coverage_v3(
                request(HANDBOOK),
                index=citations,
                overlay=reconstructed,
                access=profile(),
                manifest=stripped_manifest,
            )
            assert from_copy.spans[0].health == "partial"
            assert from_copy.spans[0].match_state == "candidate"
            assert from_copy.spans[0].commitment_scan_proofs == ()
            assert canonical_bytes(from_copy.model_dump(mode="json")) == canonical_bytes(
                from_fresh.model_dump(mode="json")
            )

        for deep in (False, True):
            emptied_overlay = snapshot.copy(
                update={"sources": (), "occurrences": (), "source_scan_proofs": ()},
                deep=deep,
            )
            assert emptied_overlay.commitment_for(HANDBOOK) is None
            assert emptied_overlay.occurrences_for(HANDBOOK) == ()

        # 4. CoverageWorkingSetScopeV1 and CoverageManifestBodyV2 via copy() and copy.replace().
        for deep in (False, True):
            empty_scope = manifest.scope.copy(update={"sources": ()}, deep=deep)
            assert empty_scope.covers(HANDBOOK) is False
            empty_manifest = manifest.copy(update={"scope": empty_scope, "sources": ()}, deep=deep)
            assert empty_manifest.commitment_for(HANDBOOK) is None
        if hasattr(copy, "replace"):
            replaced_scope = copy.replace(manifest.scope, sources=())
            assert replaced_scope.covers(HANDBOOK) is False
            replaced_manifest = copy.replace(manifest, scope=replaced_scope, sources=())
            assert replaced_manifest.commitment_for(HANDBOOK) is None
