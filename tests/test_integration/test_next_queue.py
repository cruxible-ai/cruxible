"""PC-G5 deterministic Cruxible next queue laws."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any, get_args

import pytest

from cruxible_client import contracts
from cruxible_client.contracts._legacy.captures import CaptureEnvelopeV1
from cruxible_client.contracts.canonical import Sha256Value, typed_digest
from cruxible_client.contracts.captures import (
    FOREIGN_SOURCE_COORDINATE_TYPE,
    FOREIGN_SOURCE_SELECTOR_TYPE,
    parse_capture_envelope,
)
from cruxible_client.contracts.claims import (
    claim_artifact_digest,
    claim_citation_references,
    claim_path,
    claim_statement_digest,
)
from cruxible_client.contracts.documents import (
    DocumentAuthority,
    DocumentLifecycle,
    DocumentShell,
    render_document,
)
from cruxible_client.contracts.source_references import ExternalSourceReference
from cruxible_core.coverage.contracts import (
    CitationWindowObservation,
    CoverageAccessProfile,
    CoverageCommitmentScanProof,
    LogicalSourceIdentity,
)
from cruxible_core.indexes.projection import AcceptedCoordinate
from cruxible_core.service.claims.claims import (
    _claim_from_view,
    _claim_law_evidence,
    service_list_playbill_claims,
)
from cruxible_core.service.discovery.next import (
    NextAccessProfileInvalid,
    NextDriftObservation,
    NextReason,
    NextRequest,
    NextSourceObservation,
    NextWorkspaceObservation,
    NextWorkspaceObservationInvalid,
    _citation_commitments,
    _qualifier_discriminator,
    service_playbill_next,
    validate_playbill_next_request,
)
from cruxible_core.service.discovery.query import build_accepted_query_facts
from cruxible_core.storage.cas import BodyAccessContext
from tests.core_support._adoption_fixture import _Builder
from tests.core_support._claim_authoring_support import (
    ExistingStatementHandoffV1,
    service_propose_playbill_claim,
)
from tests.core_support._knowledge_loop_support import (
    activate as activate_work_item_claim,
)
from tests.core_support._knowledge_loop_support import (
    authoring as work_item_authoring,
)
from tests.core_support._knowledge_loop_support import (
    seed_claims,
)
from tests.core_support._support import initialize_local
from tests.test_claims.test_claim_query_engine import status_claim
from tests.test_integration.test_next_status import _attention

EVALUATION_TIME = datetime(2026, 8, 24, 18, tzinfo=UTC)


def _access() -> CoverageAccessProfile:
    return CoverageAccessProfile(
        profile_id="next-test",
        permitted_access_classes=("instance", "public"),
    )


def test_next_is_deterministic_and_excludes_the_removed_brief_reason(tmp_path: Path) -> None:
    instance, _owner = seed_claims(tmp_path)
    request = NextRequest(
        evaluation_time=EVALUATION_TIME,
        access_profile=_access(),
    )

    first = service_playbill_next(instance, request=request)
    retry = service_playbill_next(instance, request=request)

    assert retry == first
    assert first.observed_domains == ("accepted_state",)
    assert first.unobserved_domains == (
        "workspace_floor",
        "workspace_sources",
        "workspace_projections",
    )
    assert "brief_unhealthy" not in get_args(NextReason)
    assert all(item.reason != "brief_unhealthy" for item in first.items)
    assert first.result_digest.startswith("sha256:")


def test_next_reason_uses_the_exact_public_closed_vocabulary() -> None:
    assert set(get_args(NextReason)) == set(get_args(contracts.NextReason))


def test_provider_lane_degradation_is_typed_status_with_hand_edit_repair(
    tmp_path: Path,
) -> None:
    instance, _owner = seed_claims(tmp_path)
    result = service_playbill_next(
        instance,
        request=NextRequest(
            evaluation_time=EVALUATION_TIME,
            access_profile=_access(),
        ),
        provider_lane=contracts.ProviderLaneStatus(
            state="unavailable",
            code="provider_process_lease_invalid",
            detail="control socket path is too long",
        ),
    )

    lane = result.status.provider_lane
    assert lane.state == "unavailable"
    assert lane.detail == {
        "code": "provider_process_lease_invalid",
        "detail": "control socket path is too long",
    }
    assert lane.repair is not None
    assert lane.repair.operation == "hand_edit"
    assert lane.repair.target == "daemon/provider-runtime.json"
    assert lane.repair.command is None
    assert _attention(result.status) == (("provider_lane", lane),)


def test_workspace_drift_is_verified_against_the_accepted_citation(
    tmp_path: Path,
) -> None:
    instance, _owner = seed_claims(tmp_path)
    listed = service_list_playbill_claims(instance)
    claim = _claim_from_view(listed.claims[0])
    citation = claim_citation_references(claim)[0]
    envelope = parse_capture_envelope(
        instance.body_store().read(
            citation.capture_digest,
            access=BodyAccessContext(principal_id="next-test", can_read_body=True),
        )
    )
    observed = typed_digest(
        Sha256Value,
        "playbill-next-test-observed-v1",
        {"citation_id": citation.citation_id},
    ).tagged
    request = NextRequest(
        at=AcceptedCoordinate.from_internal(instance.accepted_coordinate()),
        evaluation_time=EVALUATION_TIME,
        access_profile=_access(),
        workspace_observation=NextWorkspaceObservation(
            floor_status="missing",
            drift_observations=(
                NextDriftObservation(
                    citation_id=citation.citation_id,
                    expected_commitment_digest=envelope.commitment.digest,
                    observed_commitment_digest=observed,
                ),
            ),
        ),
    )

    result = service_playbill_next(instance, request=request)

    assert result.observed_domains == (
        "accepted_state",
        "workspace_floor",
        "workspace_sources",
    )
    assert result.unobserved_domains == ("workspace_projections",)
    assert "citation_drifted" in {item.reason for item in result.items}
    # An unconfigured floor is environment status, never a work row.
    assert result.status.floor.state in {"missing", "not_configured"}
    drifted = [
        item
        for item in result.items
        if item.reason == "citation_drifted"
        and item.related_identities[:1] == (citation.citation_id,)
    ]
    # The citation, then the Subject the Claim is about (its field in detail).
    # Which seeded Claim lists first varies with its id, so name its own Subject.
    (drift,) = drifted
    assert drift.related_identities == (citation.citation_id, claim.statement.subject.artifact_path)
    assert drift.detail["predicate"]  # type: ignore[index]
    # The drift repair re-binds the Claim to its text now (the value stays).
    assert drift.repair.operation == "cruxible.rebind"

    workspace = request.workspace_observation
    assert workspace is not None
    drifts = workspace.drift_observations
    assert drifts is not None
    substituted = request.model_copy(
        update={
            "workspace_observation": workspace.model_copy(
                update={
                    "drift_observations": (
                        drifts[0].model_copy(
                            update={
                                "expected_commitment_digest": typed_digest(
                                    Sha256Value,
                                    "playbill-next-test-substitution-v1",
                                    {},
                                ).tagged
                            }
                        ),
                    )
                }
            )
        }
    )
    with pytest.raises(NextWorkspaceObservationInvalid):
        service_playbill_next(instance, request=substituted)


@pytest.mark.parametrize("damage", ("deleted", "corrupt"))
def test_citation_with_an_unreadable_envelope_rows_unavailable_and_answers_the_rest(
    tmp_path: Path, damage: str
) -> None:
    """A workspace observation's citation inventory never fails whole on one cited
    Capture's unreadable envelope (missing or corrupt): it names that citation's
    evidence unavailable, reusing the sweep's row, and answers the rest of the call. A
    direct byte read of the same envelope still refuses (maintainer ruling 2026-10-13,
    extending dev.decision/corrupt-body-unavailable-1013)."""

    from cruxible_client.contracts.errors import CruxibleError
    from cruxible_core.storage.read_positions import read_body
    from tests.test_evidence.test_slot_verdict_reuse import _rewrite_in_place

    instance, _owner = seed_claims(tmp_path)
    listed = service_list_playbill_claims(instance)
    claim = _claim_from_view(listed.claims[0])
    citation = claim_citation_references(claim)[0]
    store = instance.body_store()
    access = BodyAccessContext(principal_id="next-test", can_read_body=True)
    envelope = parse_capture_envelope(store.read(citation.capture_digest, access=access))
    path = store._path(citation.capture_digest)
    if damage == "deleted":
        path.unlink()
    else:
        _rewrite_in_place(path, keep_mtime=True)

    request = NextRequest(
        at=AcceptedCoordinate.from_internal(instance.accepted_coordinate()),
        evaluation_time=EVALUATION_TIME,
        access_profile=_access(),
        workspace_observation=NextWorkspaceObservation(
            drift_observations=(
                NextDriftObservation(
                    citation_id=citation.citation_id,
                    expected_commitment_digest=envelope.commitment.digest,
                    observed_commitment_digest=envelope.commitment.digest,
                ),
            ),
        ),
    )

    # Never raises: the rest of the call answers normally.
    result = service_playbill_next(instance, request=request)

    unavailable = [item for item in result.items if item.reason == "evidence_unavailable"]
    assert len(unavailable) == 1
    row = unavailable[0]
    assert row.subject_identity == f"Capture:{citation.capture_digest}"
    expected_slot = (
        f"{claim.statement.subject.artifact_path.removeprefix('subjects/').removesuffix('.json')}"
        f"#{claim.statement.predicate.rsplit('.', 1)[-1]}"
    )
    assert row.related_identities == (expected_slot,)
    assert row.detail["citation_id"] == citation.citation_id  # type: ignore[index]
    assert row.detail["capture_digest"] == citation.capture_digest  # type: ignore[index]
    assert "citation_drifted" not in {item.reason for item in result.items}
    assert "workspace_sources" in result.observed_domains

    # A direct byte read of the same envelope still refuses.
    with pytest.raises(CruxibleError):
        read_body(store, citation.capture_digest, access=access)


def test_healthy_citations_never_carry_an_unavailable_row(tmp_path: Path) -> None:
    """The ordinary drift check (its own test above) never emits
    ``evidence_unavailable``: it is only named when the cited envelope cannot be read."""

    instance, _owner = seed_claims(tmp_path)
    listed = service_list_playbill_claims(instance)
    claim = _claim_from_view(listed.claims[0])
    citation = claim_citation_references(claim)[0]
    envelope = parse_capture_envelope(
        instance.body_store().read(
            citation.capture_digest,
            access=BodyAccessContext(principal_id="next-test", can_read_body=True),
        )
    )

    result = service_playbill_next(
        instance,
        request=NextRequest(
            at=AcceptedCoordinate.from_internal(instance.accepted_coordinate()),
            evaluation_time=EVALUATION_TIME,
            access_profile=_access(),
            workspace_observation=NextWorkspaceObservation(
                drift_observations=(
                    NextDriftObservation(
                        citation_id=citation.citation_id,
                        expected_commitment_digest=envelope.commitment.digest,
                        observed_commitment_digest=envelope.commitment.digest,
                    ),
                ),
            ),
        ),
    )

    assert not [item for item in result.items if item.reason == "evidence_unavailable"]


def _accept_claim_successor(instance, owner, *, value: str, sequence: int):  # type: ignore[no-untyped-def]
    current = next(
        claim
        for claim in (
            _claim_from_view(view) for view in service_list_playbill_claims(instance).claims
        )
        if claim.statement.subject.artifact_path.endswith("/wi-42.json")
        and not claim.statement.predicate.endswith(".slug")
    )
    proposed = service_propose_playbill_claim(
        instance,
        authoring=work_item_authoring("wi-42", value, with_claim_type=False).model_copy(
            update={
                "claim_id": current.identity.name,
                "predecessor_artifact_digest": claim_artifact_digest(current).tagged,
            }
        ),
        actor_id="owner",
        proposal_name=f"next-successor-{sequence}",
        timestamp=f"2026-08-24T17:00:{sequence:02d}.000000Z",
    )
    activate_work_item_claim(instance, owner, proposed)
    return current


def test_unresolved_citation_predecessor_degrades_to_a_row_with_a_typed_note(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    instance, owner = seed_claims(tmp_path)
    predecessor = _accept_claim_successor(instance, owner, value="blocked", sequence=3)
    old_citation = claim_citation_references(predecessor)[0]
    envelope = parse_capture_envelope(
        instance.body_store().read(
            old_citation.capture_digest,
            access=BodyAccessContext(principal_id="next-test", can_read_body=True),
        )
    )
    observed = typed_digest(
        Sha256Value,
        "playbill-next-cap-degraded-observation-v1",
        {},
    ).tagged
    internal_coordinate = instance.accepted_coordinate()
    query_facts = build_accepted_query_facts(
        instance,
        coordinate=internal_coordinate,
    )
    law_evidence = {
        claim_path(claim.identity.name): _claim_law_evidence(
            instance,
            path=claim_path(claim.identity.name),
            at=internal_coordinate,
        )
        for claim in (
            _claim_from_view(view) for view in service_list_playbill_claims(instance).claims
        )
    }
    monkeypatch.setattr(
        "cruxible_core.service.discovery.next._historical_claim_artifact",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        "cruxible_core.service.discovery.next._claim_law_evidence",
        lambda _instance, *, path, at: law_evidence[path],
    )
    monkeypatch.setattr(
        "cruxible_core.service.discovery.next.build_accepted_query_facts",
        lambda _instance, *, coordinate, **_kwargs: query_facts,
    )
    monkeypatch.setattr("cruxible_core.service.discovery.next._claim_items", lambda *a, **k: ())

    result = service_playbill_next(
        instance,
        request=NextRequest(
            evaluation_time=EVALUATION_TIME,
            access_profile=CoverageAccessProfile(
                profile_id="public-next-test",
                permitted_access_classes=("instance", "public"),
            ),
            workspace_observation=NextWorkspaceObservation(
                drift_observations=(
                    NextDriftObservation(
                        citation_id=old_citation.citation_id,
                        expected_commitment_digest=envelope.commitment.digest,
                        observed_commitment_digest=observed,
                    ),
                )
            ),
        ),
    )

    row = next(item for item in result.items if item.reason == "citation_drifted")
    assert row.detail["lineage_note"] == "predecessor_unresolved"  # type: ignore[index]


def test_resolvable_citation_predecessor_still_subtracts_dead_spans(tmp_path: Path) -> None:
    instance, owner = seed_claims(tmp_path)
    predecessor = _accept_claim_successor(instance, owner, value="blocked", sequence=3)
    old_citation = claim_citation_references(predecessor)[0]

    inventory = _citation_commitments(
        instance,
        coordinate=AcceptedCoordinate.from_internal(instance.accepted_coordinate()),
        evaluation_time=EVALUATION_TIME,
    )

    assert old_citation.citation_id not in inventory.by_id


def test_backing_only_successor_keeps_edited_predecessor_span_in_drift_queue(
    tmp_path: Path,
) -> None:
    instance, owner = seed_claims(tmp_path)
    predecessor = _accept_claim_successor(instance, owner, value="ready", sequence=3)
    old_citation = claim_citation_references(predecessor)[0]
    envelope = parse_capture_envelope(
        instance.body_store().read(
            old_citation.capture_digest,
            access=BodyAccessContext(principal_id="next-test", can_read_body=True),
        )
    )
    observed = typed_digest(
        Sha256Value,
        "playbill-next-backing-only-edited-span-v1",
        {},
    ).tagged

    result = service_playbill_next(
        instance,
        request=NextRequest(
            evaluation_time=EVALUATION_TIME,
            access_profile=_access(),
            workspace_observation=NextWorkspaceObservation(
                drift_observations=(
                    NextDriftObservation(
                        citation_id=old_citation.citation_id,
                        expected_commitment_digest=envelope.commitment.digest,
                        observed_commitment_digest=observed,
                    ),
                )
            ),
        ),
    )

    row = next(item for item in result.items if item.reason == "citation_drifted")
    assert row.related_identities == (
        old_citation.citation_id,
        "subjects/project.work_item/wi-42.json",
    )
    assert row.detail["expected_commitment_digest"] == envelope.commitment.digest  # type: ignore[index]
    assert row.detail["observed_window_digest"] == observed  # type: ignore[index]
    assert row.detail["drift_state"] == "changed"  # type: ignore[index]
    assert "lineage_note" not in row.detail  # type: ignore[operator]


def test_unknown_access_profile_value_has_the_frozen_refusal() -> None:
    with pytest.raises(NextAccessProfileInvalid) as raised:
        validate_playbill_next_request(
            {
                "evaluation_time": EVALUATION_TIME,
                "access_profile": {
                    "tag": "playbill-coverage-access-profile-v1",
                    "profile_id": "next-test",
                    "permitted_access_classes": ["secret"],
                    "disclose_restricted_existence": False,
                },
            }
        )

    assert raised.value.code == "cruxible.next.access_profile_invalid"


def test_document_modified_names_a_reproposal_that_clears_the_row(tmp_path: Path) -> None:
    instance, owner = initialize_local(tmp_path)
    body = instance.store_document_body(b"accepted body\n")
    document = DocumentShell(
        identity="document:runbook",
        document_kind="runbook",
        title="Runbook",
        media_type="text/markdown",
        body_digest=body.digest,
        authority=DocumentAuthority(required_tier="governed_write"),
        governance_scope=("project:playbill",),
        lifecycle=DocumentLifecycle(revision=1),
    )
    builder = _Builder(instance, owner)
    builder.accept(
        {"documents/runbook.json": render_document(document)},
        phase="document-next",
    )
    current = instance.__class__.open(instance.root, trust_root=instance.trust_root)
    changed = typed_digest(Sha256Value, "playbill-next-modified-document-v1", {}).tagged

    def queued(  # type: ignore[no-untyped-def]
        observed_digest: str,
        access_profile: CoverageAccessProfile = _access(),
    ):
        return service_playbill_next(
            current,
            request=NextRequest(
                evaluation_time=EVALUATION_TIME,
                access_profile=access_profile,
                workspace_observation=NextWorkspaceObservation(
                    source_observations=(
                        NextSourceObservation(
                            source_id="corpus.runbook",
                            document_id="runbook",
                            observed_source_digest=observed_digest,
                            byte_length=0,
                            marker_summaries=(),
                            occurrences=(),
                            commitment_scan_proofs=(),
                            citation_window_observations=(),
                            scan_notes=(),
                            marker_notes=(),
                        ),
                    )
                ),
            ),
        )

    row = next(item for item in queued(changed).items if item.reason == "document_modified")
    assert row.severity == "warning"
    assert row.repair.operation == "cruxible.files.propose"
    assert row.repair.required_change == "repropose_modified_document"
    assert row.repair.arguments["source_id"] == "corpus.runbook"
    assert all(item.reason != "document_modified" for item in queued(body.digest).items)
    public_only = CoverageAccessProfile(
        profile_id="public-only",
        permitted_access_classes=("public",),
    )
    assert all(item.reason != "document_modified" for item in queued(changed, public_only).items)


@pytest.mark.parametrize(
    "malformed_coordinate",
    [
        {},
        {"source_content_digest": 12},
        {"source_content_digest": "not-a-digest"},
    ],
)
def test_malformed_capture_snapshot_never_hides_another_citations_repair(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    malformed_coordinate: dict[str, object],
) -> None:
    instance, _owner = seed_claims(tmp_path)
    captured_digest = typed_digest(Sha256Value, "playbill-next-captured-source-v1", {}).tagged
    observed_digest = typed_digest(Sha256Value, "playbill-next-observed-source-v1", {}).tagged
    calls = 0

    from cruxible_core.storage.capture_metadata import capture_envelope as real_capture_envelope

    def synthetic_capture(store: Any, digest: str, *, access: Any) -> CaptureEnvelopeV1:
        nonlocal calls
        envelope = real_capture_envelope(store, digest, access=access)
        calls += 1
        source = ExternalSourceReference(
            source_identity="corpus.malformed" if calls == 1 else "corpus.healthy",
            producer_binding_digest=envelope.commitment.digest,
            coordinate_type=FOREIGN_SOURCE_COORDINATE_TYPE,
            coordinate=(
                malformed_coordinate if calls == 1 else {"source_content_digest": captured_digest}
            ),
            selector_type=FOREIGN_SOURCE_SELECTOR_TYPE,
            # The healthy citation names its original window, so a complete scan
            # that no longer finds its bytes there reads as drift.
            selector=(
                {}
                if calls == 1
                else {"start_byte": 0, "end_byte": envelope.commitment.byte_length or 0}
            ),
            replayability="attested_only",
        )
        return envelope.model_copy(update={"source": source})

    monkeypatch.setattr("cruxible_core.service.discovery.next.capture_envelope", synthetic_capture)
    inventory = _citation_commitments(
        instance,
        coordinate=AcceptedCoordinate.from_internal(instance.accepted_coordinate()),
        evaluation_time=EVALUATION_TIME,
    )
    healthy = next(item for item in inventory.by_id.values() if item.source_id == "corpus.healthy")
    healthy_source = LogicalSourceIdentity(plane="external", identity="corpus.healthy")
    calls = 0

    result = service_playbill_next(
        instance,
        request=NextRequest(
            evaluation_time=EVALUATION_TIME,
            access_profile=_access(),
            workspace_observation=NextWorkspaceObservation(
                source_observations=(
                    NextSourceObservation(
                        source_id="corpus.healthy",
                        observed_source_digest=observed_digest,
                        byte_length=healthy.byte_length,
                        marker_summaries=(),
                        occurrences=(),
                        commitment_scan_proofs=(
                            CoverageCommitmentScanProof(
                                source=healthy_source,
                                commitment_digest=healthy.commitment_digest,
                                byte_length=healthy.byte_length,
                            ),
                        ),
                        citation_window_observations=(
                            CitationWindowObservation(
                                source=healthy_source,
                                citation_id=healthy.citation_id,
                                commitment_digest=healthy.commitment_digest,
                                original_start=0,
                                original_end=healthy.byte_length,
                                addressable=True,
                                observed_window_digest=observed_digest,
                            ),
                        ),
                        scan_notes=(),
                        marker_notes=(),
                    ),
                )
            ),
        ),
    )

    assert "workspace_sources" in result.observed_domains
    drift = next(item for item in result.items if item.reason == "citation_drifted")
    assert drift.detail["logical_source"]["identity"] == "corpus.healthy"  # type: ignore[index]


def test_conflict_repair_names_qualifier_separation_not_dispositions(tmp_path: Path) -> None:
    instance, owner = seed_claims(tmp_path)
    listed = service_list_playbill_claims(instance)
    current = next(
        claim
        for claim in (_claim_from_view(view) for view in listed.claims)
        if claim.statement.subject.artifact_path.endswith("/wi-42.json")
        and not claim.statement.predicate.endswith(".slug")
    )
    second = service_propose_playbill_claim(
        instance,
        authoring=work_item_authoring("wi-42", "blocked", with_claim_type=False).model_copy(
            update={
                "existing_statement_handoffs": (
                    ExistingStatementHandoffV1(
                        statement_digest=claim_statement_digest(current.statement).tagged,
                        disposition="contradict",
                    ),
                )
            }
        ),
        actor_id="owner",
        proposal_name="conflicting-work-item",
        timestamp="2026-08-24T17:00:03.000000Z",
    )
    activate_work_item_claim(instance, owner, second)

    result = service_playbill_next(
        instance,
        request=NextRequest(
            evaluation_time=EVALUATION_TIME,
            access_profile=_access(),
        ),
    )

    conflict = next(item for item in result.items if item.reason == "claim_conflicted")
    # One keep option per contender, retiring the others; none is picked. The
    # qualifier split is offered last, only where a field tells them apart.
    assert conflict.repair.required_change == "choose_contender"
    options = [
        item
        for item in (conflict.repair, *conflict.repair.alternatives)
        if item.required_change == "choose_contender"
    ]
    assert {option.target for option in options} == set(conflict.related_identities)
    split = [
        item
        for item in conflict.repair.alternatives
        if item.required_change == "revise_claims_into_distinct_qualifiers"
    ]
    assert len(split) == int("suggested_qualifier_field" in conflict.detail)
    assert all("dispositions" not in str(item.arguments) for item in split)


def test_two_values_of_a_many_valued_predicate_are_not_a_conflict(tmp_path: Path) -> None:
    from tests.test_claims.test_claims import _claim_type

    many = _claim_type().model_copy(
        update={
            "cardinality": "many",
            "resolution_policy": _claim_type().resolution_policy.model_copy(
                update={"cardinality": "many", "selector": "all"}
            ),
        }
    )
    instance, owner = seed_claims(tmp_path, claim_type_override=many)
    second = service_propose_playbill_claim(
        instance,
        authoring=work_item_authoring("wi-42", "blocked", with_claim_type=False),
        actor_id="owner",
        proposal_name="second-work-item-value",
        timestamp="2026-08-24T17:00:03.000000Z",
    )
    activate_work_item_claim(instance, owner, second)
    values = {
        claim.statement.object.model_dump(mode="json")["value"]
        for claim in (
            _claim_from_view(view) for view in service_list_playbill_claims(instance).claims
        )
        if claim.statement.subject.artifact_path.endswith("/wi-42.json")
        and not claim.statement.predicate.endswith(".slug")
    }
    assert values == {"ready", "blocked"}

    result = service_playbill_next(
        instance,
        request=NextRequest(evaluation_time=EVALUATION_TIME, access_profile=_access()),
    )

    assert not [item for item in result.items if item.reason == "claim_conflicted"]


def test_a_claim_not_yet_in_effect_is_not_reported_uncovered(tmp_path: Path) -> None:
    from datetime import timedelta

    instance, owner = seed_claims(tmp_path)
    future = work_item_authoring("wi-44", "ready", with_claim_type=False)
    future = future.model_copy(
        update={
            "statement": future.statement.model_copy(
                update={"effective_from": EVALUATION_TIME + timedelta(days=1)}
            )
        }
    )
    proposal = service_propose_playbill_claim(
        instance,
        authoring=future,
        actor_id="owner",
        proposal_name="future-work-item",
        timestamp="2026-08-24T17:00:03.000000Z",
    )
    activate_work_item_claim(instance, owner, proposal)

    result = service_playbill_next(
        instance,
        request=NextRequest(evaluation_time=EVALUATION_TIME, access_profile=_access()),
    )

    assert not [
        item
        for item in result.items
        if item.reason == "claim_uncovered"
        and any(path.endswith("/wi-44.json") for path in item.related_identities)
    ]


def test_a_caller_without_instance_access_is_told_nothing_about_claims(tmp_path: Path) -> None:
    instance, owner = seed_claims(tmp_path)
    second = service_propose_playbill_claim(
        instance,
        authoring=work_item_authoring("wi-42", "blocked", with_claim_type=False),
        actor_id="owner",
        proposal_name="conflicting-work-item",
        timestamp="2026-08-24T17:00:03.000000Z",
    )
    activate_work_item_claim(instance, owner, second)
    claim_reasons = {
        "claim_conflicted",
        "claim_stale_evidence",
        "evidence_expiring",
        "claim_uncovered",
        "claim_attestation_threshold_met",
        "claim_contradicting_evidence_available",
        "claim_new_evidence_supporting",
        "claim_new_evidence_unreviewed",
    }

    def reasons(profile: CoverageAccessProfile) -> set[str]:
        result = service_playbill_next(
            instance,
            request=NextRequest(evaluation_time=EVALUATION_TIME, access_profile=profile),
        )
        return {item.reason for item in result.items} & claim_reasons

    assert "claim_conflicted" in reasons(_access())
    public = CoverageAccessProfile(profile_id="public-only", permitted_access_classes=("public",))
    assert reasons(public) == set()


def test_conflict_repair_names_the_first_byte_ordered_disjoint_value_discriminator() -> None:
    claims = [
        status_claim(1, "wi-1", {"topic": "paging", "rule": "page"}).accepted.claim,
        status_claim(2, "wi-1", {"topic": "change_lanes", "rule": "approve"}).accepted.claim,
    ]

    assert _qualifier_discriminator(claims) == "rule"
