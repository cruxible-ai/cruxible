"""Explicit, attributed G9 block-observation ingestion."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import get_args

from cruxible_client.contracts.artifacts import ArtifactIdentity
from cruxible_client.contracts.declared_blocks import (
    DeclaredBlockPageObservation,
    ProjectionBlockStampV1,
    ProjectionClaimBacking,
    ProjectionMarkerSummary,
)
from cruxible_client.contracts.documents import (
    DocumentAuthority,
    DocumentLifecycle,
    DocumentShell,
)
from cruxible_client.contracts.projection import AcceptedCoordinate
from cruxible_core.governance.actor_context import GovernedActorContext
from cruxible_core.service.authoring.documents import service_propose_playbill_document
from cruxible_core.service.discovery.block_observations import (
    BlockObservationV1,
    PlaybillBlockObserveRequestV1,
    PlaybillCurationObservationOmissionReason,
    service_observe_playbill_blocks,
)
from tests.core_support._knowledge_loop_support import accept_proposal
from tests.core_support._support import initialize_local

NOW = datetime(2026, 8, 26, 15, 0, tzinfo=timezone.utc)


def test_observation_omission_reasons_exhaust_the_closed_wire_vocabulary() -> None:
    assert set(get_args(PlaybillCurationObservationOmissionReason)) == {
        "block_subject_unresolved",
        "marker_coordinate_unaccepted",
        "projection_block_unstamped",
        "projection_marker_invalid",
    }


def _actor() -> GovernedActorContext:
    return GovernedActorContext(
        actor_type="service_account",
        actor_id="curator",
        org_id="org-test",
        operation_id="op-block-observe",
        timestamp=NOW,
    )


def _instance_with_document(tmp_path: Path):  # type: ignore[no-untyped-def]
    instance, owner = initialize_local(tmp_path)
    body = instance.store_document_body(b"# Runbook\n")
    proposed = service_propose_playbill_document(
        instance,
        shell=DocumentShell(
            identity="document:runbook",
            document_kind="runbook",
            title="Runbook",
            media_type="text/markdown",
            body_digest=body.digest,
            authority=DocumentAuthority(
                required_tier="graph_write",
            ),
            governance_scope=("project:test",),
            lifecycle=DocumentLifecycle(revision=1),
        ),
        actor_id="owner",
        proposal_name="runbook",
        timestamp="2026-08-26T15:00:00.000000Z",
    )
    accept_proposal(instance, owner, proposed)
    return instance


def _marker(coordinate: AcceptedCoordinate) -> ProjectionMarkerSummary:
    return ProjectionMarkerSummary(
        stamp=ProjectionBlockStampV1(
            source_id="docs.runbook",
            block_id="status",
            declared_generation=1,
            declared_coordinate=coordinate,
            backing=(
                ProjectionClaimBacking(
                    identity=ArtifactIdentity(kind="Claim", name="CLM-" + "a" * 32),
                    statement_digest="sha256:" + "b" * 64,
                ),
            ),
            body_digest="sha256:" + "c" * 64,
        ),
        observed_body_digest="sha256:" + "d" * 64,
        start_byte=0,
        end_byte=100,
    )


def _page(
    coordinate: AcceptedCoordinate,
    *,
    document_id: str | None = "runbook",
) -> DeclaredBlockPageObservation:
    return DeclaredBlockPageObservation(
        source_id="docs.runbook",
        document_id=document_id,
        observed_source_digest="sha256:" + "e" * 64,
        byte_length=200,
        marker_summaries=(_marker(coordinate),),
    )


def test_a_stamped_page_observation_persists_once_and_remains_client_observed(
    tmp_path: Path,
) -> None:
    instance = _instance_with_document(tmp_path)
    coordinate = AcceptedCoordinate.from_internal(instance.accepted_coordinate())
    request = PlaybillBlockObserveRequestV1(pages=(_page(coordinate),))

    first = service_observe_playbill_blocks(instance, request=request, actor_context=_actor())
    first_head = instance.review_operational_store().head().head_digest
    retry = service_observe_playbill_blocks(instance, request=request, actor_context=_actor())
    retry_head = instance.review_operational_store().head().head_digest
    events = instance.review_operational_store().events(family="block_observation")

    assert first.observation_coverage.observed_block_count == 1
    assert retry.observation_coverage == first.observation_coverage
    assert retry_head == first_head
    assert len(events) == 1
    block = BlockObservationV1.model_validate(events[0][1])
    assert block.observation_basis == "client_observed"
    assert block.actor_principal_id == "curator"
    assert block.document_identity.qualified == "document:runbook"


def test_unresolved_document_sources_are_coverage_omissions(
    tmp_path: Path,
) -> None:
    instance = _instance_with_document(tmp_path)
    coordinate = AcceptedCoordinate.from_internal(instance.accepted_coordinate())
    observation = (
        _page(coordinate, document_id=None),
        _page(coordinate, document_id="missing").model_copy(
            update={"source_id": "docs.unresolved", "marker_summaries": ()}
        ),
    )

    result = service_observe_playbill_blocks(
        instance,
        request=PlaybillBlockObserveRequestV1(pages=observation),
        actor_context=_actor(),
    )

    assert result.observation_coverage.observed_block_count == 0
    assert {item.reason: item.count for item in result.observation_coverage.omissions} == {
        "block_subject_unresolved": 2,
    }
    assert instance.review_operational_store().events(family="block_observation") == ()


def test_bootstrap_and_malformed_markers_are_explicit_coverage_omissions(
    tmp_path: Path,
) -> None:
    instance = _instance_with_document(tmp_path)
    coordinate = AcceptedCoordinate.from_internal(instance.accepted_coordinate())
    source = _page(coordinate).model_copy(
        update={
            "marker_summaries": (),
            "marker_notes": (
                "projection_block_unstamped",
                "projection_marker_invalid",
            ),
        }
    )

    result = service_observe_playbill_blocks(
        instance,
        request=PlaybillBlockObserveRequestV1(pages=(source,)),
        actor_context=_actor(),
    )

    assert {item.reason: item.count for item in result.observation_coverage.omissions} == {
        "projection_block_unstamped": 1,
        "projection_marker_invalid": 1,
    }
    assert instance.review_operational_store().events(family="block_observation") == ()


def test_unaccepted_marker_coordinate_is_an_explicit_coverage_omission(
    tmp_path: Path,
) -> None:
    instance = _instance_with_document(tmp_path)
    coordinate = AcceptedCoordinate.from_internal(instance.accepted_coordinate())
    unaccepted = coordinate.model_copy(update={"git_oid": "f" * 64})

    result = service_observe_playbill_blocks(
        instance,
        request=PlaybillBlockObserveRequestV1(pages=(_page(unaccepted),)),
        actor_context=_actor(),
    )

    assert result.observation_coverage.observed_block_count == 0
    assert [item.model_dump(mode="json") for item in result.observation_coverage.omissions] == [
        {"reason": "marker_coordinate_unaccepted", "count": 1}
    ]
    assert instance.review_operational_store().events(family="block_observation") == ()
