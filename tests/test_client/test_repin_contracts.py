"""Unit tests for repin wire contracts and InheritedBackingSource validation."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from cruxible_client.contracts.authoring.models import (
    AuthoringClaimStatement,
    ClaimAuthoringPayload,
    ClaimDependencyDrafts,
    ExistingCaptureCitationSource,
    InheritedBackingPin,
    InheritedBackingSource,
    SubjectCreationAuthoringPayload,
)
from cruxible_client.contracts.claims import LiteralClaimObject, new_claim_id
from cruxible_client.contracts.get_reads import GetCoordinate
from cruxible_client.contracts.repin import (
    MAX_REPIN_CHANGES,
    RepinBlockedClaim,
    RepinClaimOutcome,
    RepinEdgeReport,
    RepinOutcome,
    RepinRequest,
    RepinSummary,
)
from cruxible_client.contracts.semantic import SemanticAddress
from cruxible_client.contracts.write import WriteRefusal


def test_repin_request_accepts_valid_inputs_and_validates_rationale() -> None:
    req = RepinRequest(
        targets=("CLM-" + "a" * 32, "acme.item/one#status", "acme.item/two"),
        because="Confirm meaning-preserving upstream revisions.",
    )
    assert req.tag == "cruxible-repin-request-v1"
    assert len(req.targets) == 3
    assert MAX_REPIN_CHANGES == 500

    with pytest.raises(ValidationError):
        RepinRequest(targets=("  ",), because="Non-empty reason.")

    with pytest.raises(ValidationError):
        RepinRequest(all_stale=True, because="line one\nline two")

    with pytest.raises(ValidationError):
        RepinRequest(all_stale=True, because="Valid reason.", at="not-a-hex-oid")


def test_repin_outcome_human_rendering_and_refused_property() -> None:
    coord = GetCoordinate(git_oid="a" * 12, generation=3)
    accepted = RepinOutcome(
        status="accepted",
        coordinate=coord,
        repinned=(
            RepinClaimOutcome(
                claim="CLM-0123456789ab",
                subject="acme.item/child",
                field="status",
                predicate="acme.status",
                before_digest="sha256:" + "1" * 64,
                after_digest="sha256:" + "2" * 64,
                verdict="supported",
                based_on=("CLM-fedcba987654",),
                repinned_edges=(
                    RepinEdgeReport(
                        upstream_claim="CLM-fedcba987654",
                        used_artifact_digest="sha256:" + "3" * 64,
                        current_artifact_digest="sha256:" + "4" * 64,
                        classification="value_unchanged",
                    ),
                ),
            ),
        ),
        blocked=(
            RepinBlockedClaim(
                claim="CLM-111122223333",
                subject="acme.item/other",
                field="status",
                predicate="acme.status",
                reason="value_changed",
                classification="value_changed",
                message="Upstream value changed.",
                repair="Review and repin explicitly with --allow-value-changed.",
            ),
        ),
        closure=("CLM-0123456789ab",),
        summary=RepinSummary(repinned=1, blocked=1, value_unchanged=1, value_changed=1),
    )
    assert not accepted.refused
    rendered = str(accepted)
    assert "accepted at aaaaaaaaaaaa" in rendered
    assert "repin acme.item/child#status" in rendered
    assert "blocked acme.item/other#status" in rendered

    refused = RepinOutcome(
        status="refused",
        coordinate=coord,
        refusal=WriteRefusal(
            code="cruxible.repin.value_changed",
            message="Upstream changed.",
            repair="Pass allow_value_changed=True.",
        ),
    )
    assert refused.refused
    assert "cruxible.repin.value_changed" in str(refused)


def test_inherited_backing_source_validators() -> None:
    cid = new_claim_id()
    upstream = new_claim_id()
    valid_source = InheritedBackingSource(
        expected_predecessor_digest="sha256:" + "1" * 64,
        expected_upstream_pins=(
            InheritedBackingPin(claim_id=upstream, artifact_digest="sha256:" + "2" * 64),
        ),
    )
    stmt = AuthoringClaimStatement(
        subject=SemanticAddress.whole_artifact("subjects/acme.item/one.json"),
        predicate="acme.status",
        object=LiteralClaimObject(value="ok"),
        role="normative",
    )
    payload = ClaimAuthoringPayload(
        statement=stmt,
        rationale="Repin based-on edge.",
        source=valid_source,
        revises=cid,
        based_on=(upstream,),
    )
    assert isinstance(payload.source, InheritedBackingSource)
    assert payload.source.expected_predecessor_digest == "sha256:" + "1" * 64
    assert len(payload.source.expected_upstream_pins) == 1
    assert payload.source.expected_upstream_pins[0].classification == "value_unchanged"

    # Missing expected_predecessor_digest or empty expected_upstream_pins must refuse.
    with pytest.raises(ValidationError):
        InheritedBackingSource.model_validate({})

    with pytest.raises(ValidationError):
        InheritedBackingSource.model_validate(
            {
                "expected_predecessor_digest": "sha256:" + "1" * 64,
                "expected_upstream_pins": [],
            }
        )

    second_upstream = new_claim_id()
    unsorted = sorted((upstream, second_upstream), reverse=True)
    with pytest.raises(ValidationError, match="sorted and unique"):
        InheritedBackingSource(
            expected_predecessor_digest="sha256:" + "1" * 64,
            expected_upstream_pins=tuple(
                InheritedBackingPin(claim_id=item, artifact_digest="sha256:" + "3" * 64)
                for item in unsorted
            ),
        )

    with pytest.raises(ValidationError, match="requires revises"):
        ClaimAuthoringPayload(
            statement=stmt,
            rationale="Missing revises.",
            source=valid_source,
            based_on=(upstream,),
        )

    with pytest.raises(ValidationError, match="requires non-empty explicit based_on"):
        ClaimAuthoringPayload(
            statement=stmt,
            rationale="Missing based_on.",
            source=valid_source,
            revises=cid,
        )

    with pytest.raises(ValidationError, match="requires non-empty explicit based_on"):
        ClaimAuthoringPayload(
            statement=stmt,
            rationale="Empty based_on attempting to strip pins.",
            source=valid_source,
            revises=cid,
            based_on=(),
        )

    with pytest.raises(ValidationError, match="expected_upstream_pins must bind every based_on"):
        ClaimAuthoringPayload(
            statement=stmt,
            rationale="Mismatched upstream pin binding.",
            source=valid_source,
            revises=cid,
            based_on=(second_upstream,),
        )

    with pytest.raises(ValidationError, match="carries no citation_role"):
        ClaimAuthoringPayload(
            statement=stmt,
            rationale="Unexpected citation_role.",
            source=valid_source,
            citation_role="evidence",
            revises=cid,
            based_on=(upstream,),
        )

    with pytest.raises(ValidationError, match="cannot carry additional_sources"):
        ClaimAuthoringPayload(
            statement=stmt,
            rationale="Unexpected additional_sources.",
            source=valid_source,
            additional_sources=(
                ExistingCaptureCitationSource(capture_digest="sha256:" + "4" * 64),
            ),
            revises=cid,
            based_on=(upstream,),
        )

    with pytest.raises(ValidationError, match="cannot inherit backing"):
        SubjectCreationAuthoringPayload(
            subject_kind="acme.item",
            key_value="one",
            rationale="Cannot inherit on create.",
            source=valid_source,
        )
    assert ClaimDependencyDrafts().empty
