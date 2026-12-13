"""Historical curation operational payload verification and replay."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from cruxible_client.contracts.artifacts import ArtifactIdentity
from cruxible_client.contracts.canonical import Sha256Value, typed_digest
from cruxible_client.contracts.projection import AcceptedCoordinate
from cruxible_core.exhaust.curation_replay import (
    CURATION_DETECTOR_LAW_DIGEST_DOMAIN,
    CURATION_PATTERN_ID_DOMAIN,
    CurationAcceptedFixedV1,
    CurationAffectedMemberV1,
    CurationDetectorCoverageV1,
    CurationEvidenceRefV1,
    CurationOverruledV1,
    CurationPatternKind,
    CurationSuppressedV1,
    CurationSuppressedV2,
    CurationUnsuppressedV1,
    _lifecycle_event_id,
    curation_detection_evidence_digest,
    curation_item_id,
    curation_observation_id,
    parse_curation_payload,
    replay_curation_items,
)
from cruxible_core.governance.actor_context import GovernedActorContext
from tests.core_support._support import initialize_local

NOW = datetime(2026, 8, 26, 16, 0, tzinfo=UTC)


def _actor() -> GovernedActorContext:
    return GovernedActorContext(
        actor_type="human_user",
        actor_id="curator",
        org_id="org-test",
        operation_id="op-curation-replay",
        timestamp=NOW,
    )


def _historical_observation(
    *,
    pattern_kind: CurationPatternKind,
    subject: ArtifactIdentity,
    detail: dict[str, object],
    law: dict[str, object],
    predecessor_item_id: str | None = None,
    accepted_generation: int = 0,
) -> dict[str, object]:
    coverage = CurationDetectorCoverageV1(
        pattern_kind=pattern_kind,
        status="complete",
        evaluated_fact_count=2,
    )
    refs = (
        CurationEvidenceRefV1(
            kind="accepted_artifact",
            identity=subject.qualified,
            generation=accepted_generation,
        ),
    )
    pattern_id = typed_digest(
        Sha256Value,
        CURATION_PATTERN_ID_DOMAIN,
        {
            "pattern_kind": pattern_kind,
            "subject": subject.model_dump(mode="json"),
            "detail": detail,
        },
    ).tagged
    law_digest = typed_digest(
        Sha256Value,
        CURATION_DETECTOR_LAW_DIGEST_DOMAIN,
        {"pattern_kind": pattern_kind, "law": law},
    ).tagged
    evidence_digest = curation_detection_evidence_digest(
        pattern_id=pattern_id,
        detector_law_digest_value=law_digest,
        coverage=coverage,
        evidence_refs=refs,
    )
    item_id = curation_item_id(
        pattern_id=pattern_id,
        predecessor_item_id=predecessor_item_id,
    )
    observation_id = curation_observation_id(
        item_id=item_id,
        accepted_generation=accepted_generation,
        detection_evidence_digest=evidence_digest,
    )
    return {
        "tag": "playbill-curation-pattern-observed-v1",
        "event_id": observation_id,
        "observation_id": observation_id,
        "item_id": item_id,
        "predecessor_item_id": predecessor_item_id,
        "pattern_id": pattern_id,
        "pattern_kind": pattern_kind,
        "subject": subject.model_dump(mode="json"),
        "detail": detail,
        "detector_law_digest": law_digest,
        "detection_evidence_digest": evidence_digest,
        "evidence_refs": [item.model_dump(mode="json") for item in refs],
        "coverage": coverage.model_dump(mode="json"),
        "accepted_generation": accepted_generation,
    }


def _accepted_fixed(
    *,
    item_id: str,
    expected_latest_event_digest: str,
) -> CurationAcceptedFixedV1:
    fields: dict[str, object] = {
        "item_id": item_id,
        "expected_latest_event_digest": expected_latest_event_digest,
        "actor_principal_id": "curator",
        "reason": "the historical detector condition was fixed",
        "accepted_proposal_id": "sha256:" + "2" * 64,
        "accepted_changeset_digest": "sha256:" + "3" * 64,
        "resolved_generation": 1,
        "affected_members": (
            CurationAffectedMemberV1(
                path="claim-types/project.work_item.owner.json",
                disposition="replace",
                predecessor_artifact_digest="sha256:" + "4" * 64,
                candidate_artifact_digest="sha256:" + "5" * 64,
            ),
        ),
        "attribution_refs": (),
    }
    draft = CurationAcceptedFixedV1.model_construct(
        tag="playbill-curation-accepted-fixed-v1",
        event_id="sha256:" + "0" * 64,
        **fields,  # type: ignore[arg-type]
    )
    return CurationAcceptedFixedV1(
        event_id=_lifecycle_event_id(draft.tag, draft),
        **fields,  # type: ignore[arg-type]
    )


def _overruled(*, item_id: str, expected_latest_event_digest: str) -> CurationOverruledV1:
    fields: dict[str, object] = {
        "item_id": item_id,
        "expected_latest_event_digest": expected_latest_event_digest,
        "actor_principal_id": "curator",
        "reason": "old detector law is no longer applicable",
        "attribution_refs": (),
    }
    draft = CurationOverruledV1.model_construct(
        tag="playbill-curation-overruled-v1",
        event_id="sha256:" + "0" * 64,
        **fields,  # type: ignore[arg-type]
    )
    return CurationOverruledV1(
        event_id=_lifecycle_event_id(draft.tag, draft),
        **fields,  # type: ignore[arg-type]
    )


def _suppressed_v1(
    *,
    item_id: str,
    expected_latest_event_digest: str,
    scope: str,
    until_generation: int | None = None,
) -> CurationSuppressedV1:
    fields: dict[str, object] = {
        "item_id": item_id,
        "expected_latest_event_digest": expected_latest_event_digest,
        "actor_principal_id": "curator",
        "reason": "legacy v1 suppression",
        "scope": scope,
        "until_generation": until_generation,
        "attribution_refs": (),
    }
    draft = CurationSuppressedV1.model_construct(
        tag="playbill-curation-suppressed-v1",
        event_id="sha256:" + "0" * 64,
        **fields,  # type: ignore[arg-type]
    )
    return CurationSuppressedV1(
        event_id=_lifecycle_event_id(draft.tag, draft),
        **fields,  # type: ignore[arg-type]
    )


def _suppressed_v2(
    *,
    item_id: str,
    expected_latest_event_digest: str,
    scope: str,
    until_generation: int | None = None,
) -> CurationSuppressedV2:
    fields: dict[str, object] = {
        "item_id": item_id,
        "expected_latest_event_digest": expected_latest_event_digest,
        "actor_principal_id": "curator",
        "reason": "v2 suppression",
        "scope": scope,
        "until_generation": until_generation,
        "attribution_refs": (),
    }
    draft = CurationSuppressedV2.model_construct(
        tag="playbill-curation-suppressed-v2",
        event_id="sha256:" + "0" * 64,
        **fields,  # type: ignore[arg-type]
    )
    return CurationSuppressedV2(
        event_id=_lifecycle_event_id(draft.tag, draft),
        **fields,  # type: ignore[arg-type]
    )


def _unsuppressed(
    *,
    item_id: str,
    expected_latest_event_digest: str,
    suppression_event_id: str,
) -> CurationUnsuppressedV1:
    fields: dict[str, object] = {
        "item_id": item_id,
        "expected_latest_event_digest": expected_latest_event_digest,
        "actor_principal_id": "curator",
        "reason": "lift suppression",
        "suppression_event_id": suppression_event_id,
        "attribution_refs": (),
    }
    draft = CurationUnsuppressedV1.model_construct(
        tag="playbill-curation-unsuppressed-v1",
        event_id="sha256:" + "0" * 64,
        **fields,  # type: ignore[arg-type]
    )
    return CurationUnsuppressedV1(
        event_id=_lifecycle_event_id(draft.tag, draft),
        **fields,  # type: ignore[arg-type]
    )


def test_historical_accept_fixed_on_newly_quarantined_law_replays_as_recorded(
    tmp_path: Path,
) -> None:
    instance, _owner = initialize_local(tmp_path)
    coordinate = AcceptedCoordinate.from_internal(instance.accepted_coordinate())
    raw = _historical_observation(
        pattern_kind="playbill.curation.provenance_concentration.v1",
        subject=ArtifactIdentity(kind="ClaimType", name="project.work_item.owner"),
        detail={"basis": "effective_supporting_control_components"},
        law={
            "minimum_live_supported_claims": 2,
            "effective_supporting_control_components": 1,
        },
    )
    observed_event = instance.review_operational_store().append(
        family="curation",
        partition_id=str(raw["item_id"]),
        event_id=str(raw["event_id"]),
        payload=raw,
        coordinate=coordinate,
        generation=0,
        actor_context=_actor(),
        recorded_at=NOW,
        expected_latest_event_digest=None,
    )
    accepted = _accepted_fixed(
        item_id=str(raw["item_id"]),
        expected_latest_event_digest=observed_event.event_digest,
    )
    instance.review_operational_store().append(
        family="curation",
        partition_id=str(raw["item_id"]),
        event_id=accepted.event_id,
        payload=accepted,
        coordinate=coordinate,
        generation=0,
        actor_context=_actor(),
        recorded_at=NOW,
        expected_latest_event_digest=observed_event.event_digest,
    )

    projected = replay_curation_items(instance.review_operational_store().events(family="curation"))

    assert len(projected) == 1
    assert projected[0].status == "accepted_fixed"
    assert projected[0].quarantine_reason == "detector_law_unreproducible"
    assert projected[0].accepted_proposal_id == accepted.accepted_proposal_id
    assert projected[0].accepted_changeset_digest == accepted.accepted_changeset_digest
    assert projected[0].resolved_at_generation == 1


def test_historical_quarantined_observations_and_suppressions_replay_without_live_detectors(
    tmp_path: Path,
) -> None:
    instance, _owner = initialize_local(tmp_path)
    coordinate = AcceptedCoordinate.from_internal(instance.accepted_coordinate())
    store = instance.review_operational_store()

    first_raw = _historical_observation(
        pattern_kind="playbill.curation.admission_failure_cluster.v1",
        subject=ArtifactIdentity(kind="ClaimType", name="project.work_item.priority"),
        detail={"diagnostic_code": "cruxible.claim.value_invalid"},
        law={"minimum_distinct_durable_attempts": 2, "discriminator": "diagnostic_code"},
    )
    first_event = store.append(
        family="curation",
        partition_id=str(first_raw["item_id"]),
        event_id=str(first_raw["event_id"]),
        payload=first_raw,
        coordinate=coordinate,
        generation=0,
        actor_context=_actor(),
        recorded_at=NOW,
        expected_latest_event_digest=None,
    )
    suppressed_v1 = _suppressed_v1(
        item_id=str(first_raw["item_id"]),
        expected_latest_event_digest=first_event.event_digest,
        scope="pattern",
        until_generation=5,
    )
    suppressed_event = store.append(
        family="curation",
        partition_id=str(first_raw["item_id"]),
        event_id=suppressed_v1.event_id,
        payload=suppressed_v1,
        coordinate=coordinate,
        generation=0,
        actor_context=_actor(),
        recorded_at=NOW,
        expected_latest_event_digest=first_event.event_digest,
    )
    suppressed_v2 = _suppressed_v2(
        item_id=str(first_raw["item_id"]),
        expected_latest_event_digest=suppressed_event.event_digest,
        scope="item",
    )
    suppressed_v2_event = store.append(
        family="curation",
        partition_id=str(first_raw["item_id"]),
        event_id=suppressed_v2.event_id,
        payload=suppressed_v2,
        coordinate=coordinate,
        generation=0,
        actor_context=_actor(),
        recorded_at=NOW,
        expected_latest_event_digest=suppressed_event.event_digest,
    )
    unsuppressed = _unsuppressed(
        item_id=str(first_raw["item_id"]),
        expected_latest_event_digest=suppressed_v2_event.event_digest,
        suppression_event_id=suppressed_v2.event_id,
    )
    store.append(
        family="curation",
        partition_id=str(first_raw["item_id"]),
        event_id=unsuppressed.event_id,
        payload=unsuppressed,
        coordinate=coordinate,
        generation=0,
        actor_context=_actor(),
        recorded_at=NOW,
        expected_latest_event_digest=suppressed_v2_event.event_digest,
    )

    successor_raw = _historical_observation(
        pattern_kind="playbill.curation.admission_failure_cluster.v1",
        subject=ArtifactIdentity(kind="ClaimType", name="project.work_item.priority"),
        detail={"diagnostic_code": "cruxible.claim.value_invalid"},
        law={"minimum_distinct_durable_attempts": 2, "discriminator": "diagnostic_code"},
        predecessor_item_id=str(first_raw["item_id"]),
        accepted_generation=2,
    )
    successor_event = store.append(
        family="curation",
        partition_id=str(successor_raw["item_id"]),
        event_id=str(successor_raw["event_id"]),
        payload=successor_raw,
        coordinate=coordinate,
        generation=2,
        actor_context=_actor(),
        recorded_at=NOW,
        expected_latest_event_digest=None,
    )
    overruled = _overruled(
        item_id=str(successor_raw["item_id"]),
        expected_latest_event_digest=successor_event.event_digest,
    )
    store.append(
        family="curation",
        partition_id=str(successor_raw["item_id"]),
        event_id=overruled.event_id,
        payload=overruled,
        coordinate=coordinate,
        generation=2,
        actor_context=_actor(),
        recorded_at=NOW,
        expected_latest_event_digest=successor_event.event_digest,
    )

    projected = replay_curation_items(store.events(family="curation"))
    by_id = {item.item_id: item for item in projected}
    predecessor = by_id[str(first_raw["item_id"])]
    successor = by_id[str(successor_raw["item_id"])]

    assert predecessor.status == "quarantined"
    assert predecessor.quarantine_reason == "detector_law_unreproducible"
    assert predecessor.current_detector_law_digest is None
    assert len(predecessor.suppressions) == 1
    assert predecessor.suppressions[0].scope == "lineage"
    assert successor.suppressed_at(5, all_items=projected) is True
    assert successor.suppressed_at(6, all_items=projected) is False
    assert successor.status == "overruled"
    assert successor.predecessor_item_id == predecessor.item_id
    assert successor.resolved_at_generation == 2


def test_historical_curation_payload_verifier_rejects_tampered_digests() -> None:
    raw = _historical_observation(
        pattern_kind="playbill.curation.provenance_concentration.v1",
        subject=ArtifactIdentity(kind="ClaimType", name="project.work_item.owner"),
        detail={"basis": "effective_supporting_control_components"},
        law={"minimum_live_supported_claims": 2},
    )
    assert parse_curation_payload(raw).item_id == raw["item_id"]

    tampered = dict(raw)
    tampered["pattern_id"] = "sha256:" + "f" * 64
    with pytest.raises(ValueError, match="pattern ID does not reproduce"):
        parse_curation_payload(tampered)

    tampered_obs = dict(raw)
    tampered_obs["observation_id"] = "sha256:" + "e" * 64
    with pytest.raises(ValueError, match="observation ID does not reproduce"):
        parse_curation_payload(tampered_obs)
