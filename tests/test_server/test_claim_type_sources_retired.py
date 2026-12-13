"""A retired source list refuses typed on ClaimTypeInputRecord (ruling 2026-11-16)."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from cruxible_client.contracts.claim_type_inputs import (
    ClaimTypeInputRecord,
    ClaimTypeSourcesRetired,
    lower_claim_type_input,
)
from tests.core_support._claim_type_support import claim_type_input_example

CODE = "cruxible.claim_type.sources_retired"


def test_retired_claim_type_propose_route_is_gone(
    playbill_http: tuple[TestClient, str, Path],
) -> None:
    client, instance_id, _private_key = playbill_http
    response = client.post(
        f"/api/v1/{instance_id}/claim-types/proposals",
        json={
            "tag": "playbill-claim-type-input-propose-request-v1",
            "input": {
                **claim_type_input_example().model_dump(mode="json"),
                "anticipated_source_ids": ["corpus.runbook"],
            },
            "proposal_name": "retired-sources",
        },
    )
    assert response.status_code in {404, 405}, response.text


def test_lowering_anticipated_source_ids_refuses_with_the_typed_error() -> None:
    record = ClaimTypeInputRecord.model_validate(
        {
            **claim_type_input_example().model_dump(mode="json"),
            "anticipated_source_ids": ["corpus.runbook"],
        }
    )
    with pytest.raises(ClaimTypeSourcesRetired) as caught:
        lower_claim_type_input(record, tree={})
    assert caught.value.error_code == CODE
    assert "evidence: [<contract name>, ...]" in str(caught.value)
    assert "evidence: [<contract name>, ...]" in str(caught.value.repair)
