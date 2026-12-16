"""Exclusive, expiring work leases through authenticated next APIs."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier

import pytest
from fastapi.testclient import TestClient

from cruxible_client import contracts
from cruxible_client.contracts.canonical import canonical_bytes
from cruxible_client.contracts.principals import PRINCIPAL_ID_HEADER
from cruxible_core.exhaust import work_leases
from cruxible_core.mcp import handlers
from cruxible_core.mcp.compact_text import _compact_next_result
from cruxible_core.runtime.permissions import reset_permissions
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from cruxible_core.service.discovery.work_leases import WorkLeaseConflict, service_work_lease
from tests.test_server.test_tx_and_plain_reads import Mitigation, _make_sdk


def test_next_lease_delta_and_authority(
    playbill_http: tuple[TestClient, str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    http, iid, _ = playbill_http
    instance = get_playbill_manager().get(iid)
    before = (instance.root / "instance.json").read_bytes()
    assert b"work_lease_policy" not in before
    assert before == canonical_bytes(instance.descriptor.model_dump(mode="json")) + b"\n"
    cx = _make_sdk(http, iid, tmp_path / "work")
    http.headers[PRINCIPAL_ID_HEADER] = "reviewer"
    with cx.tx(because="Leave work on the queue.", accept="never") as tx:
        tx.schema(Mitigation)
    del http.headers[PRINCIPAL_ID_HEADER]
    api = cx._client
    monkeypatch.setattr(handlers, "_get_client", lambda: api)
    instant = datetime(2026, 12, 16, tzinfo=UTC)
    monkeypatch.setattr(work_leases, "now", lambda: instant)
    url = f"/api/v1/{iid}/next"
    assert api.get_work_lease_policy(iid) == contracts.WorkLeasePolicy()
    custom = contracts.WorkLeasePolicy(default_ttl_seconds=4, max_ttl_seconds=7)
    head = instance.accepted_coordinate()
    assert api.set_work_lease_policy(iid, custom) == custom
    assert instance._persisted_descriptor().work_lease_policy == custom
    assert api.get_work_lease_policy(iid) == custom

    def read(since: str | None = None, *, include: bool = False) -> contracts.NextResult:
        return api.next(
            iid,
            evaluation_time="2026-12-16T00:00:00Z",
            access_profile={"profile_id": "fleet"},
            include_claimed=include,
            since_result_digest=since,
        )

    initial = read()
    assert initial.items
    item = initial.items[0].item_id
    data = {"item_id": item}
    other = {PRINCIPAL_ID_HEADER: "reviewer"}
    for ttl in (0, -1, 8):
        rejected = http.post(url + "/claim", json={**data, "ttl_seconds": ttl})
        assert (
            rejected.status_code == 400
            and rejected.json()["error_code"] == "cruxible.next.lease_ttl_invalid"
        ), rejected.text
    got = handlers.handle_playbill_next_claim(iid, item)
    assert got.lease and got.lease.principal_id == "operator"
    assert got.lease.expires_at == work_leases.stamp(instant + timedelta(seconds=4))
    assert got == api.next_claim(iid, item)
    assert got.lease_token
    hidden = read(initial.result_digest)
    assert hidden.leased_count == 1 and item in hidden.removed_item_ids
    shown = read(include=True)
    assert shown.leased_count == 1 and shown.items[0].lease == got.lease
    compact = _compact_next_result(shown.model_dump(mode="json"))
    assert compact["leased_count"] == 1 and compact["items"][0]["item_id"] == item
    assert compact["items"][0]["lease"]["principal_id"] == "operator"
    assert got.lease_token not in shown.model_dump_json()
    for op in ("claim", "renew", "release"):
        denied = http.post(f"{url}/{op}", json=data, headers=other)
        assert denied.status_code == 409, denied.text
        assert denied.json()["context"]["expires_at"] == got.lease.expires_at
        assert "operator" in denied.text and got.lease_token not in denied.text
    monkeypatch.setenv("CRUXIBLE_MODE", "governed_write")
    reset_permissions()
    force = {**data, "force": True}
    assert http.post(url + "/release", json=force, headers=other).status_code == 403
    assert http.get(url + "/lease-policy").status_code == 403
    assert http.post(url + "/lease-policy", json={}).status_code == 403
    monkeypatch.delenv("CRUXIBLE_MODE")
    reset_permissions()
    renewed = handlers.handle_playbill_next_renew(
        iid, item, ttl_seconds=7, lease_token=got.lease_token
    )
    assert renewed.lease and renewed.lease.acquired_at == got.lease.acquired_at
    assert read(shown.result_digest, include=True).items[0].lease == renewed.lease
    instant += timedelta(seconds=7)
    assert http.post(url + "/renew", json=data).status_code == 409
    returned = read(hidden.result_digest)
    assert returned.leased_count == 0 and returned.items[0].item_id == item
    assert api.next_claim(iid, item).lease_token != got.lease_token
    assert (
        http.post(url + "/release", json={**data, "lease_token": got.lease_token}).status_code
        == 409
    )
    assert http.post(url + "/release", json=force, headers=other).status_code == 200
    monkeypatch.setenv("CRUXIBLE_MODE", "governed_write")
    reset_permissions()
    assert api.next_claim(iid, item).lease
    assert handlers.handle_playbill_next_release(iid, item).lease is None
    assert api.next_claim(iid, item).lease
    assert instance.accepted_coordinate() == head
    monkeypatch.delenv("CRUXIBLE_MODE")
    reset_permissions()
    proposal = api.list_proposals(iid, status="open").entries[0]
    http.headers[PRINCIPAL_ID_HEADER] = "reviewer"
    api.withdraw_proposal(iid, proposal.proposal_id, reason="Resolved the work.")
    del http.headers[PRINCIPAL_ID_HEADER]
    resolved = read(include=True)
    assert resolved.leased_count == 0 and item not in {row.item_id for row in resolved.items}


def test_two_principals_race_for_one_item(playbill_http: tuple[TestClient, str, Path]) -> None:
    _, iid, _ = playbill_http
    instance = get_playbill_manager().get(iid)
    start = Barrier(2)

    def claim(actor: str) -> str:
        start.wait()
        try:
            result = service_work_lease(
                instance, operation="claim", principal_id=actor, item_id="sha256:" + "a" * 64
            )
        except WorkLeaseConflict:
            return "conflict"
        assert result.lease and result.lease.principal_id == actor
        return "won"

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(claim, ["operator", "reviewer"])) == ["conflict", "won"]
