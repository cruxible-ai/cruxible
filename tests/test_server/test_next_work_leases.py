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
                instance, action="claim", principal_id=actor, item_id="sha256:" + "a" * 64
            )
        except WorkLeaseConflict:
            return "conflict"
        assert result.lease and result.lease.principal_id == actor
        return "won"

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(claim, ["operator", "reviewer"])) == ["conflict", "won"]


def test_work_lease_canonical_item_id_across_surfaces_tiers_full_ids_and_reviewers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One finding has one canonical item_id across surfaces, full_ids, tiers and reviewers."""
    from cruxible_client import Subject
    from cruxible_core.governance.keys import generate_client_principal_key
    from cruxible_core.server.app import create_app
    from cruxible_core.server.credentials import reset_runtime_credential_store
    from cruxible_core.server.registry import get_registry, reset_registry
    from cruxible_core.service.discovery.next import PlaybillNextResultV2

    class ServiceItem(Subject):
        kind = "lease.service"
        status: str | None = None

    state = tmp_path / "server-state"
    monkeypatch.setenv("CRUXIBLE_STATE_ROOT", str(state))
    monkeypatch.delenv("CRUXIBLE_SERVER_AUTH", raising=False)
    monkeypatch.delenv("CRUXIBLE_SERVER_TOKEN", raising=False)
    reset_permissions()
    reset_registry()
    reset_runtime_credential_store()
    get_playbill_manager().clear()
    try:
        registered = get_registry().create_governed_instance_with_id("inst_lease_canon")
        iid = registered.record.instance_id
        managed = Path(registered.record.location)
        author = generate_client_principal_key(
            tmp_path / "author-custody",
            principal_id="author",
            kind="ordinary",
            forbidden_roots=(managed,),
        )
        reviewer_a = generate_client_principal_key(
            tmp_path / "reviewer-a-custody",
            principal_id="reviewer-a",
            kind="ordinary",
            forbidden_roots=(managed,),
        )
        reviewer_b = generate_client_principal_key(
            tmp_path / "reviewer-b-custody",
            principal_id="reviewer-b",
            kind="ordinary",
            forbidden_roots=(managed,),
        )
        with TestClient(create_app()) as http:
            initialized = http.post(
                f"/api/v1/{iid}/init",
                json={
                    "require_independent_approval": False,
                    "principals": [
                        author.principal.model_dump(mode="json"),
                        reviewer_a.principal.model_dump(mode="json"),
                        reviewer_b.principal.model_dump(mode="json"),
                    ],
                },
                headers={PRINCIPAL_ID_HEADER: "author"},
            )
            assert initialized.status_code == 200, initialized.text

            cx = _make_sdk(http, iid, tmp_path / "work")
            http.headers[PRINCIPAL_ID_HEADER] = "author"
            with cx.tx(because="Seed uncovered claim for canonical item_id checks.") as tx:
                tx.schema(ServiceItem)
                tx.put(ServiceItem(id="api"))
            cx.set("lease.service/api", "status", "degraded", because="Leave an uncovered claim.")
            with cx.tx(because="Leave an open proposal for two reviewers.", accept="never") as tx:
                tx.put(ServiceItem(id="worker"))
            del http.headers[PRINCIPAL_ID_HEADER]

            api = cx._client

            def read_as(
                principal: str,
                *,
                surface: str,
                full_ids: bool = False,
                include_claimed: bool = False,
                caller_tools: list[str] | None = None,
            ) -> contracts.NextResult:
                http.headers[PRINCIPAL_ID_HEADER] = principal
                try:
                    return api.next(
                        iid,
                        evaluation_time="2026-12-16T00:00:00Z",
                        access_profile={"profile_id": "fleet"},
                        caller_surface=surface,
                        full_ids=full_ids,
                        include_claimed=include_claimed,
                        caller_tools=caller_tools,
                    )
                finally:
                    del http.headers[PRINCIPAL_ID_HEADER]

            # 1. Humanized claim_uncovered matches across MCP, SDK, CLI, full_ids, and READ_ONLY.
            mcp_a = read_as("reviewer-a", surface="mcp", full_ids=False)
            sdk_b = read_as("reviewer-b", surface="sdk", full_ids=False)
            cli_full = read_as("reviewer-b", surface="cli", full_ids=True)
            cli_human = read_as("reviewer-b", surface="cli", full_ids=False)
            # Round-trip humanized result through internal model validator (canonical item_id).
            PlaybillNextResultV2.model_validate_json(cli_human.model_dump_json())

            monkeypatch.setenv("CRUXIBLE_MODE", "read_only")
            reset_permissions()
            ro_b = read_as(
                "reviewer-b", surface="mcp", full_ids=False, caller_tools=["cruxible_next"]
            )
            monkeypatch.delenv("CRUXIBLE_MODE")
            reset_permissions()

            def by_reason(
                result: contracts.NextResult, reason: str, *, predicate: str | None = None
            ) -> contracts.NextItem:
                matches = [
                    row
                    for row in result.items
                    if row.reason == reason
                    and (predicate is None or row.detail.get("predicate") == predicate)
                ]
                assert len(matches) == 1, (reason, [r.reason for r in result.items])
                return matches[0]

            claim_mcp = by_reason(mcp_a, "claim_uncovered", predicate="lease.service.status")
            claim_sdk = by_reason(sdk_b, "claim_uncovered", predicate="lease.service.status")
            claim_cli_full = by_reason(
                cli_full, "claim_uncovered", predicate="lease.service.status"
            )
            claim_cli_human = by_reason(
                cli_human, "claim_uncovered", predicate="lease.service.status"
            )
            claim_ro = by_reason(ro_b, "claim_uncovered", predicate="lease.service.status")
            # Humanization and surface/tier rendering differ while item_id stays identical.
            assert claim_mcp.subject_identity == "lease.service/api#status"
            assert claim_cli_full.subject_identity.startswith("Claim:CLM-")
            assert claim_ro.repair is None and claim_ro.repair_requires is not None
            assert (
                claim_mcp.item_id
                == claim_sdk.item_id
                == claim_cli_full.item_id
                == claim_cli_human.item_id
                == claim_ro.item_id
            )

            # Claiming via reviewer-a on MCP hides the finding on SDK/CLI/READ_ONLY and allows
            # admin force-release using the CLI-observed item_id.
            http.headers[PRINCIPAL_ID_HEADER] = "reviewer-a"
            claimed = api.next_claim(iid, claim_mcp.item_id, ttl_seconds=60)
            del http.headers[PRINCIPAL_ID_HEADER]
            assert claimed.lease is not None and claimed.lease.principal_id == "reviewer-a"

            sdk_hidden = read_as("reviewer-b", surface="sdk", full_ids=False)
            assert sdk_hidden.leased_count == 1
            assert claim_mcp.item_id not in {row.item_id for row in sdk_hidden.items}

            cli_shown = read_as("reviewer-b", surface="cli", full_ids=True, include_claimed=True)
            leased_row = by_reason(cli_shown, "claim_uncovered", predicate="lease.service.status")
            assert leased_row.lease == claimed.lease

            http.headers[PRINCIPAL_ID_HEADER] = "reviewer-b"
            released = api.next_release(iid, leased_row.item_id, force=True)
            del http.headers[PRINCIPAL_ID_HEADER]
            assert released.lease is None
            assert read_as("reviewer-a", surface="mcp", full_ids=False).leased_count == 0

            # 2. Shared proposal_awaiting_approval has different detail["signer_id"] per reviewer,
            # yet the exact same canonical item_id so two reviewers cannot double-claim it.
            prop_a = by_reason(mcp_a, "proposal_awaiting_approval")
            prop_b = by_reason(sdk_b, "proposal_awaiting_approval")
            assert prop_a.detail["signer_id"] == "reviewer-a"
            assert prop_b.detail["signer_id"] == "reviewer-b"
            assert prop_a.item_id == prop_b.item_id

            http.headers[PRINCIPAL_ID_HEADER] = "reviewer-a"
            prop_claim = api.next_claim(iid, prop_a.item_id, ttl_seconds=60)
            del http.headers[PRINCIPAL_ID_HEADER]
            assert prop_claim.lease is not None

            sdk_b_after = read_as("reviewer-b", surface="sdk", full_ids=False)
            assert sdk_b_after.leased_count == 1
            assert prop_b.item_id not in {row.item_id for row in sdk_b_after.items}

            conflict = http.post(
                f"/api/v1/{iid}/next/claim",
                json={"item_id": prop_b.item_id},
                headers={PRINCIPAL_ID_HEADER: "reviewer-b"},
            )
            assert conflict.status_code == 409, conflict.text
    finally:
        get_playbill_manager().clear()
        reset_runtime_credential_store()
        reset_registry()
        reset_permissions()


def test_next_facts_format_bump_rebuilds_stale_item_ids_and_ignores_obligation_repair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Upgraded next/facts states rebuild stale item_ids, and obligation repair is excluded."""
    import json
    import sqlite3

    from cruxible_client import Subject
    from cruxible_core.consumers.next import facts
    from cruxible_core.coverage.contracts import CoverageAccessProfile
    from cruxible_core.governance.keys import generate_client_principal_key
    from cruxible_core.server.app import create_app
    from cruxible_core.server.credentials import reset_runtime_credential_store
    from cruxible_core.server.registry import get_registry, reset_registry
    from cruxible_core.service.discovery.next import (
        NextRequest,
        PlaybillNextItemV1,
        PlaybillNextRepairV1,
        playbill_next_item_id,
        service_playbill_next,
    )

    class ServiceItem(Subject):
        kind = "lease.service"
        status: str | None = None
        plan: str | None = None

    assert facts.FORMAT == 37

    state = tmp_path / "server-state"
    monkeypatch.setenv("CRUXIBLE_STATE_ROOT", str(state))
    monkeypatch.delenv("CRUXIBLE_SERVER_AUTH", raising=False)
    monkeypatch.delenv("CRUXIBLE_SERVER_TOKEN", raising=False)
    reset_permissions()
    reset_registry()
    reset_runtime_credential_store()
    get_playbill_manager().clear()
    try:
        registered = get_registry().create_governed_instance_with_id("inst_facts_upgrade")
        iid = registered.record.instance_id
        managed = Path(registered.record.location)
        owner = generate_client_principal_key(
            tmp_path / "owner-custody",
            principal_id="operator",
            kind="ordinary",
            forbidden_roots=(managed,),
        )
        # Seed inside TestClient, then shut down the server cleanly so no background
        # next consumer thread races while we simulate an offline DB upgrade.
        with TestClient(create_app()) as http:
            initialized = http.post(
                f"/api/v1/{iid}/init",
                json={
                    "require_independent_approval": False,
                    "principals": [owner.principal.model_dump(mode="json")],
                },
                headers={PRINCIPAL_ID_HEADER: "operator"},
            )
            assert initialized.status_code == 200, initialized.text
            cx = _make_sdk(http, iid, tmp_path / "work")
            http.headers[PRINCIPAL_ID_HEADER] = "operator"
            with cx.tx(because="Seed schema and subject for next/facts upgrade check.") as tx:
                tx.schema(ServiceItem)
                tx.put(ServiceItem(id="api"))
            cx.set("lease.service/api", "status", "ok", because="Initial status.")
            cx.set(
                "lease.service/api",
                "plan",
                "steady",
                based_on=["lease.service/api#status"],
                because="Plan depends on status.",
            )
            cx.set(
                "lease.service/api",
                "status",
                "degraded",
                because="Trigger stale dependency so next/facts stores a claim_rows entry.",
            )
            del http.headers[PRINCIPAL_ID_HEADER]

        instance = get_playbill_manager().get(iid)
        eval_now = datetime.now(UTC)
        facts.catch_up(instance, now=eval_now)
        db_path = instance.root / "exhaust" / "next" / "facts" / "state.sqlite3"
        assert db_path.exists()

        # Downgrade format table to 36 and rewrite stored claim_rows item_id (pre-0.8 DB).
        stale_id = "sha256:" + "0" * 64
        conn = sqlite3.connect(db_path)
        try:
            conn.execute("DROP TABLE format")
            conn.execute("CREATE TABLE format (v INTEGER NOT NULL CHECK(v=36)) STRICT")
            conn.execute("INSERT INTO format VALUES (36)")
            rows = conn.execute("SELECT family, key, ordinal, row_json FROM claim_rows").fetchall()
            assert rows
            for family, key, ordinal, row_json in rows:
                parsed = json.loads(row_json)
                parsed["item_id"] = stale_id
                conn.execute(
                    "UPDATE claim_rows SET row_json = ? "
                    "WHERE family = ? AND key = ? AND ordinal = ?",
                    (json.dumps(parsed), family, key, ordinal),
                )
            conn.commit()
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            conn.close()
        # Clear in-process schema verification cache to simulate a daemon restart on upgrade.
        facts._STATE._verified.pop(db_path.resolve(), None)  # noqa: SLF001

        # Both a cold read (before catch_up) and a served read (after catch_up rebuilds to 37)
        # agree on canonical item_ids across CLI ADMIN and SDK.
        profile = CoverageAccessProfile(profile_id="fleet")
        for _phase in ("before_catch_up", "after_catch_up"):
            cli_res = service_playbill_next(
                instance,
                request=NextRequest(
                    evaluation_time=eval_now,
                    access_profile=profile,
                    caller_surface="cli",
                ),
            )
            sdk_res = service_playbill_next(
                instance,
                request=NextRequest(
                    evaluation_time=eval_now,
                    access_profile=profile,
                    caller_surface="sdk",
                ),
            )
            cli_ids = {
                item.item_id for item in cli_res.items if item.reason == "claim_dependency_stale"
            }
            sdk_ids = {
                item.item_id for item in sdk_res.items if item.reason == "claim_dependency_stale"
            }
            assert cli_ids and cli_ids == sdk_ids
            assert stale_id not in cli_ids
            facts.catch_up(instance, now=eval_now)

        with sqlite3.connect(db_path) as check_conn:
            assert check_conn.execute("SELECT v FROM format").fetchone() == (37,)
            rebuilt_rows = check_conn.execute("SELECT row_json FROM claim_rows").fetchall()
            assert rebuilt_rows
            assert all(json.loads(raw)["item_id"] != stale_id for (raw,) in rebuilt_rows)

        # line_work_pending item_id ignores caller-redacted oldest_obligations[*]["repair"].
        base_obligation = {
            "occurrence_id": "occ-1",
            "eligible_at": "2026-12-16T00:00:00+00:00",
            "obligation_state": "review_required",
            "run_id": "RUN-0001",
        }
        repair = PlaybillNextRepairV1(
            operation="cruxible.line.dispatch",
            target="Line:demo",
            required_change="dispatch_due_line",
            arguments={"line": "demo"},
        )
        unredacted = PlaybillNextItemV1.model_construct(
            item_id=stale_id,
            severity="repair",
            reason="line_work_pending",
            subject_identity="Line:demo",
            related_identities=(),
            detail={
                "due": True,
                "oldest_obligations": [{**base_obligation, "repair": "cruxible line run demo"}],
            },
            repair=repair,
        )
        redacted = PlaybillNextItemV1.model_construct(
            item_id=stale_id,
            severity="repair",
            reason="line_work_pending",
            subject_identity="Line:demo",
            related_identities=(),
            detail={
                "due": True,
                "oldest_obligations": [
                    {**base_obligation, "repair": "details withheld (body_restricted)"}
                ],
            },
            repair=repair,
        )
        assert playbill_next_item_id(unredacted) == playbill_next_item_id(redacted)
    finally:
        get_playbill_manager().clear()
        reset_runtime_credential_store()
        reset_registry()
        reset_permissions()
