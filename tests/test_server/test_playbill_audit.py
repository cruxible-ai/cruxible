"""HTTP delivery for the read-only G9 audit patrol."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from cruxible_client.contracts.errors import CasError
from cruxible_core.coverage.adapter import observe_working_source
from cruxible_core.coverage.contracts import LogicalSourceIdentity
from cruxible_core.governance.keys import GeneratedKeyMaterial
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from cruxible_core.storage.cas import BodyAccessContext
from tests.core_support._knowledge_loop_support import seed_claims_into
from tests.test_server.test_playbill_procedure_measurements import owned_playbill_http  # noqa: F401


def _payload() -> dict[str, object]:
    return {
        "tag": "playbill-audit-request-v1",
        "evaluation_time": "2026-08-26T18:00:00+00:00",
        "access_profile": {
            "tag": "playbill-coverage-access-profile-v1",
            "profile_id": "http-audit",
            "permitted_access_classes": ["instance", "public"],
            "disclose_restricted_existence": True,
        },
        "scope": {
            "tag": "playbill-audit-scope-v1",
            "claim_type_identities": [],
            "subject_kinds": [],
        },
        "budget": {
            "tag": "playbill-audit-budget-v1",
            "max_rows": 10,
            "max_bytes": 4096,
        },
    }


def test_http_audit_is_read_tier_and_returns_completed_coverage(
    playbill_http: tuple[TestClient, str, Path],
) -> None:
    client, instance_id, _private_key = playbill_http
    response = client.post(f"/api/v1/{instance_id}/audit", json=_payload())

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["tag"] == "playbill-audit-result-v1"
    assert payload["rows"] == []
    assert payload["coverage"]["access_permitted"]
    # Genesis, then creation's base kit: generation 1 is the head.
    assert payload["audited_through_generation"] == 1
    assert payload["operational_input_head_digest"].startswith("sha256:")


def test_http_audit_maps_invalid_profile_and_budget_to_typed_refusals(
    playbill_http: tuple[TestClient, str, Path],
) -> None:
    client, instance_id, _private_key = playbill_http
    invalid_profile = _payload()
    invalid_profile["access_profile"] = {
        "tag": "playbill-coverage-access-profile-v1",
        "profile_id": "not valid",
        "permitted_access_classes": ["instance"],
        "disclose_restricted_existence": True,
    }
    profile_response = client.post(f"/api/v1/{instance_id}/audit", json=invalid_profile)
    invalid_budget = _payload()
    invalid_budget["budget"] = {
        "tag": "playbill-audit-budget-v1",
        "max_rows": 0,
        "max_bytes": 4096,
    }
    budget_response = client.post(f"/api/v1/{instance_id}/audit", json=invalid_budget)

    assert profile_response.status_code == 400, profile_response.text
    assert profile_response.json()["error_code"] == "cruxible.audit.access_profile_invalid"
    assert budget_response.status_code == 400, budget_response.text
    assert budget_response.json()["error_code"] == "cruxible.audit.budget_invalid"


@pytest.mark.parametrize("damage", ("missing", "corrupt"))
@pytest.mark.parametrize("route", ("coverage/resolve", "audit"))
def test_discovery_records_cas_damage_before_the_sweep_and_keeps_serving(
    owned_playbill_http: tuple[TestClient, str, Path],  # noqa: F811
    route: str,
    damage: str,
) -> None:
    client, instance_id, key = owned_playbill_http
    instance = get_playbill_manager().get(instance_id)
    reviewer = instance._recovered.head.principals.require_active("reviewer")
    seed_claims_into(
        instance,
        GeneratedKeyMaterial(
            principal=reviewer, private_key_path=key, public_key_path=key.with_suffix(".pub")
        ),
    )
    store = instance.body_store()
    observation = observe_working_source(
        LogicalSourceIdentity(plane="external", identity="fixture.work-items"), b"status: ready"
    )
    request: dict[str, object] = {"observations": [observation.model_dump(mode="json")]}
    url = f"/api/v1/{instance_id}/{route}"
    if route == "audit":
        request = _payload()
        request["budget"] = {"max_rows": 10, "max_bytes": 65536}
    before = client.post(url, json=request)
    assert before.status_code == 200, before.text
    if route == "audit":
        digest = next(
            ref["identity"]
            for row in before.json()["rows"]
            for ref in row["evidence_refs"]
            if ref["kind"] == "supporting_capture" and ref["facts"]["logical_source_key"]
        )
    else:
        digest = observation.content_digest
        assert before.json()["result"]["spans"][0]["cards"]

    body = store._path(digest)
    original = body.read_bytes()
    start = store.landings.head()
    if damage == "missing":
        body.unlink()
    else:
        body.write_bytes(bytes([original[0] ^ 1]) + original[1:])
    result = client.post(url, json=request)
    assert result.status_code == 200, result.text
    assert [row.kind for row in store.landings.after(start.sequence) if row.digest == digest] == [
        damage
    ]
    if route == "audit":
        assert result.json()["rows"]
        assert [
            ref["facts"]["logical_source_key"]
            for row in result.json()["rows"]
            for ref in row["evidence_refs"]
            if ref["identity"] == digest
        ] == [None]
    else:
        # Exact matches come from the working bytes and their digest, never a damaged needle.
        assert (
            result.json()["result"]["spans"][0]["cards"]
            == before.json()["result"]["spans"][0]["cards"]
        )
        limited = client.post(url, json={**request, "scan_budget": {"max_scanned_bytes": 0}})
        assert limited.status_code == 200
        partial = limited.json()["result"]
        assert not partial["global_scan_complete"]
        assert "scan_budget_exceeded" in partial["truncation_reason_codes"]
        proofs = partial["spans"][0]["commitment_scan_proofs"]
        assert digest not in {proof["commitment_digest"] for proof in proofs}
    assert client.post(url, json=request).status_code == 200
    with pytest.raises(CasError):
        store.read(digest, access=BodyAccessContext(principal_id="test", can_read_body=True))
    body.write_bytes(original)
    assert store.availability(digest) == "present"
    assert client.post(url, json=request).status_code == 200
