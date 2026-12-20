"""Durable operational wakeups, mutation boundaries and idle connections."""

from __future__ import annotations

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import pytest

from cruxible_client.contracts.attestations import ApprovalStatement
from cruxible_client.contracts.principals import (
    EFFECTIVE_PERMISSION_MODE_HEADER,
    PRINCIPAL_ID_HEADER,
)
from cruxible_core.consumers.next import facts
from cruxible_core.exhaust.events import InstanceEventRing
from cruxible_core.ledger.signing import LocalEd25519ApprovalSigner
from cruxible_core.runtime.events_hub import EVENT_HUB, InstanceEventHub
from cruxible_core.runtime.playbill_manager import get_playbill_manager
from tests.test_exhaust.test_line_inbox_store import _posting, _world
from tests.test_server.test_tx_and_plain_reads import Mitigation, _make_sdk


def test_ring_retention_resume_and_rebuild(tmp_path: Path):
    ring = InstanceEventRing(tmp_path, "i", max_events=3)
    start = ring.read_after(None).cursor
    ring.append("proposal_approved")
    first = ring.read_after(start)
    for kind in ("next_changed", "proposal_submitted", "proposal_approved"):
        ring.append(kind)
    reopened = InstanceEventRing(tmp_path, "i", max_events=3)
    stale = reopened.read_after(start)
    assert (
        stale.resync_required
        and not stale.events
        and stale.cursor == reopened.read_after(None).cursor
    )
    page = reopened.read_after(first.cursor, limit=2)
    assert page.has_more and [e.seq for e in page.events] == [2, 3]
    assert reopened.read_after(page.cursor).events[0].seq == 4
    assert (
        reopened.read_after(first.cursor, types=frozenset({"inbox_added"})).cursor == stale.cursor
    )
    ring.path.unlink()
    reset = reopened.read_after(stale.cursor)
    assert reset.resync_required and reset.cursor != stale.cursor and not reset.events


def test_hub_does_not_lose_writes_or_cancel_siblings():
    async def check():
        hub = InstanceEventHub()
        version = hub.version("i")
        hub.notify("i")
        assert await hub.wait_for("i", version=version, timeout=0)
        version = hub.version("i")
        a, b = [
            asyncio.create_task(hub.wait_for("i", version=version, timeout=2)) for _ in range(2)
        ]
        await asyncio.sleep(0)
        a.cancel()
        with pytest.raises(asyncio.CancelledError):
            await a
        await asyncio.to_thread(hub.notify, "i")
        assert await b
        assert not await hub.wait_for("i", version=hub.version("i"), timeout=0)
        assert not hub._waiters and not hub._counts

    asyncio.run(check())


def test_inbox_and_persisted_next_revision(tmp_path):
    instance, store, write = _world(tmp_path)
    ring = InstanceEventRing.for_instance(instance)
    start = ring.read_after(None).cursor
    posting = _posting({"msg": "one"})
    for _ in range(2):
        (key,) = store.post([posting], **write)
        facts.catch_up(instance, now=datetime.now(UTC))
    events = ring.read_after(start).events
    assert [e.event_type for e in events] == ["inbox_added", "next_changed"]
    assert events[0].detail == {"item_id": store.resolve(key), "count": 1}


def test_real_mutations_and_filters(playbill_http, tmp_path):
    http, iid, private_key = playbill_http
    url = f"/api/v1/{iid}/events"
    seed = http.get(url, headers={EFFECTIVE_PERMISSION_MODE_HEADER: "read_only"})
    assert seed.status_code == 200 and not seed.json()["events"]
    start = seed.json()["cursor"]
    for params in ({"types": "bad"}, {"after": "bad"}, {"after": "bad", "stream": True}):
        assert http.get(url, params=params).status_code == 400
    cx = _make_sdk(http, iid, tmp_path / "work")
    with cx.tx(because="Install schema") as seed_tx:
        seed_tx.schema(Mitigation)
    cx.refresh()

    def draft(name):
        with cx.tx(because="Review this mitigation", accept="never") as tx:
            tx.put(Mitigation(id=name, owner="sales", active=True))
        return tx.receipt.proposal_id

    rejected = draft("m1")
    response = http.post(
        f"/api/v1/{iid}/proposals/{rejected}/reject",
        json={"reason": "Needs review"},
        headers={PRINCIPAL_ID_HEADER: "reviewer"},
    )
    assert response.status_code == 200, response.text
    pid = draft("m2")
    base = f"/api/v1/{iid}/proposals/{pid}"
    challenge = http.post(base + "/approval-challenge", json={"signer_id": "reviewer"}).json()
    signer = LocalEd25519ApprovalSigner.open(
        signer_id="reviewer",
        private_key_path=private_key,
        expected_public_key=challenge["signer_principal"]["public_key"],
        forbidden_roots=(),
    )
    attestation = signer.sign(ApprovalStatement.model_validate(challenge["statement"]))
    approved = http.post(
        base + "/approvals", json={"attestation": attestation.model_dump(mode="json"), "hold": True}
    )
    assert approved.status_code == 200, approved.text
    activated = http.post(base + "/activate")
    assert activated.status_code == 200, activated.text
    page = http.get(
        url,
        params={
            "after": start,
            "types": [
                "proposal_approved,proposal_rejected",
                "proposal_activated",
                "generation_accepted,proposal_submitted",
            ],
        },
    ).json()
    events = page["events"]
    assert any(e["event_type"] == "generation_accepted" and e["proposal_id"] != pid for e in events)
    assert [e["event_type"] for e in events if e["proposal_id"] == rejected] == [
        "proposal_submitted",
        "proposal_rejected",
    ]
    selected = [e for e in events if e["proposal_id"] == pid]
    assert [e["event_type"] for e in selected] == [
        "proposal_submitted",
        "proposal_approved",
        "generation_accepted",
        "proposal_activated",
    ]
    assert selected[1]["actor_principal_id"] == "reviewer"
    assert pid not in selected[1]["summary"]
    assert selected[2]["generation_git_oid"][:12] in selected[2]["summary"]
    assert selected[2]["generation_git_oid"] == selected[3]["generation_git_oid"]


def test_ring_failure_does_not_fail_write(playbill_http, tmp_path, monkeypatch):
    http, iid, _ = playbill_http

    def broken(*args, **kwargs):
        raise OSError("read-only")

    monkeypatch.setattr(InstanceEventRing, "append", broken)
    cx = _make_sdk(http, iid, tmp_path / "work")
    with cx.tx(because="Install schema") as tx:
        tx.schema(Mitigation)
    assert tx.receipt.status == "accepted"


def test_long_poll_wakes_on_matching_write(playbill_http, monkeypatch):
    http, iid, _ = playbill_http
    url = f"/api/v1/{iid}/events"
    ring = InstanceEventRing.for_instance(get_playbill_manager().get(iid))
    cursor = ring.read_after(None).cursor
    entered = threading.Event()
    wait = EVENT_HUB.wait_for

    async def waiting(*args, **kwargs):
        entered.set()
        return await wait(*args, **kwargs)

    monkeypatch.setattr(EVENT_HUB, "wait_for", waiting)
    with ThreadPoolExecutor(1) as pool:
        response = pool.submit(
            http.get, url, params={"after": cursor, "wait": 10, "types": "proposal_approved"}
        )
        assert entered.wait(3)
        ring.append("proposal_submitted")
        ring.append("proposal_approved")
        assert [e["event_type"] for e in response.result(timeout=3).json()["events"]] == [
            "proposal_approved"
        ]


def test_sse_resume_keepalive_disconnect(playbill_http, monkeypatch):
    http, iid, _ = playbill_http
    ring = InstanceEventRing.for_instance(get_playbill_manager().get(iid))
    ring.append("proposal_submitted")
    cursor = ring.read_after(None).cursor
    ring.append("proposal_approved")
    monkeypatch.setattr("cruxible_core.server.routes.events.KEEPALIVE_S", 0.03)

    async def consume():
        path = f"/api/v1/{iid}/events"
        disconnect = asyncio.Event()
        messages = []

        async def receive():
            await disconnect.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            messages.append(message)
            if b": keepalive" in message.get("body", b""):
                disconnect.set()

        await http.app(
            {
                "type": "http",
                "asgi": {"version": "3.0", "spec_version": "2.3"},
                "http_version": "1.1",
                "method": "GET",
                "scheme": "http",
                "path": path,
                "raw_path": path.encode(),
                "query_string": b"types=proposal_approved",
                "headers": [(b"accept", b"text/event-stream"), (b"last-event-id", cursor.encode())],
                "client": ("testclient", 5000),
                "server": ("testserver", 80),
                "root_path": "",
            },
            receive,
            send,
        )
        assert dict(messages[0]["headers"])[b"content-type"].startswith(b"text/event-stream")
        body = b"".join(m.get("body", b"") for m in messages)
        assert b": ready" in body and b": keepalive" in body
        assert (
            b"event: proposal_approved\ndata: {" in body
            and b"event: proposal_submitted" not in body
        )
        assert iid not in EVENT_HUB._waiters

    async def run():
        await asyncio.wait_for(consume(), 3)

    asyncio.run(run())


def test_filtered_read_advances_cursor_to_head_and_avoids_false_resync(tmp_path):
    ring = InstanceEventRing(tmp_path, "inst_filter_head", max_events=5)
    seed = ring.read_after(None).cursor
    ring.append("proposal_approved")
    for _ in range(4):
        ring.append("next_changed")
    page = ring.read_after(seed, types=frozenset({"proposal_approved"}))
    assert not page.has_more
    assert [e.seq for e in page.events] == [1]
    assert page.cursor == ring.read_after(None).cursor
    # Two more non-matching events prune seq=1..2; next poll must NOT trigger resync_required.
    ring.append("next_changed")
    ring.append("next_changed")
    follow = ring.read_after(page.cursor, types=frozenset({"proposal_approved"}))
    assert not follow.resync_required
    assert follow.events == ()


def test_sse_last_event_id_overrides_after_and_keepalive_skips_redundant_read(
    playbill_http, monkeypatch
):
    from cruxible_core.server.routes import events as events_route

    http, iid, _ = playbill_http
    ring = InstanceEventRing.for_instance(get_playbill_manager().get(iid))
    c0 = ring.read_after(None).cursor
    ring.append("proposal_submitted")
    c1 = ring.read_after(None).cursor
    ring.append("proposal_approved")
    monkeypatch.setattr("cruxible_core.server.routes.events.KEEPALIVE_S", 0.03)

    read_calls = 0
    original_read = events_route._Subscription.read

    def counted_read(self):
        nonlocal read_calls
        read_calls += 1
        return original_read(self)

    monkeypatch.setattr(events_route._Subscription, "read", counted_read)

    async def consume():
        path = f"/api/v1/{iid}/events"
        disconnect = asyncio.Event()
        messages = []
        keepalives = 0
        v_start = EVENT_HUB.version(iid)

        async def receive():
            await disconnect.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            nonlocal keepalives
            messages.append(message)
            if b": keepalive" in message.get("body", b""):
                keepalives += 1
                if keepalives >= 4:
                    disconnect.set()

        await http.app(
            {
                "type": "http",
                "asgi": {"version": "3.0", "spec_version": "2.3"},
                "http_version": "1.1",
                "method": "GET",
                "scheme": "http",
                "path": path,
                "raw_path": path.encode(),
                "query_string": f"stream=1&after={c0}".encode(),
                "headers": [(b"accept", b"text/event-stream"), (b"last-event-id", c1.encode())],
                "client": ("testclient", 5000),
                "server": ("testserver", 80),
                "root_path": "",
            },
            receive,
            send,
        )
        v_end = EVENT_HUB.version(iid)
        body = b"".join(m.get("body", b"") for m in messages)
        assert b"event: proposal_approved" in body
        assert b"event: proposal_submitted" not in body
        assert keepalives == 4
        # Zero keepalive timeouts may trigger sub.read(); only initial read + real hub wakes count.
        assert read_calls <= 1 + (v_end - v_start)

    asyncio.run(asyncio.wait_for(consume(), 3))


def test_sse_shutdown_during_frame_yield_returns_immediately(playbill_http, monkeypatch):
    http, iid, _ = playbill_http
    ring = InstanceEventRing.for_instance(get_playbill_manager().get(iid))
    c0 = ring.read_after(None).cursor
    ring.append("proposal_approved")
    monkeypatch.setattr("cruxible_core.server.routes.events.KEEPALIVE_S", 15.0)
    http.app.state.stopping = False

    async def consume():
        path = f"/api/v1/{iid}/events"

        async def receive():
            await asyncio.sleep(10)
            return {"type": "http.disconnect"}

        async def send(message):
            if b"event: proposal_approved" in message.get("body", b""):
                http.app.state.stopping = True
                EVENT_HUB.wake_all()

        try:
            await http.app(
                {
                    "type": "http",
                    "asgi": {"version": "3.0", "spec_version": "2.3"},
                    "http_version": "1.1",
                    "method": "GET",
                    "scheme": "http",
                    "path": path,
                    "raw_path": path.encode(),
                    "query_string": f"stream=1&after={c0}".encode(),
                    "headers": [(b"accept", b"text/event-stream")],
                    "client": ("testclient", 5000),
                    "server": ("testserver", 80),
                    "root_path": "",
                },
                receive,
                send,
            )
        finally:
            http.app.state.stopping = False

    asyncio.run(asyncio.wait_for(consume(), 2.0))


@pytest.mark.parametrize(
    ("action", "wake", "stream"),
    [
        ("revoke", True, True),
        ("rotate", False, True),
        ("principal", True, True),
        ("revoke", True, False),
    ],
)
def test_event_wait_rechecks_authority_before_next_page_or_heartbeat(
    playbill_http, monkeypatch, action, wake, stream
):
    from cruxible_core.runtime.permissions import PermissionMode
    from cruxible_core.server.credentials import get_runtime_credential_store
    from cruxible_core.server.routes import events as events_route
    from cruxible_core.service import identity

    http, iid, _ = playbill_http
    ring = InstanceEventRing.for_instance(get_playbill_manager().get(iid))
    store = get_runtime_credential_store()
    created = store.create_credential(
        instance_id=iid,
        label="listener",
        permission_mode=PermissionMode.READ_ONLY,
        principal_id="reviewer",
    )
    monkeypatch.setenv("CRUXIBLE_SERVER_AUTH", "true")
    slots = threading.BoundedSemaphore(1)
    monkeypatch.setattr(events_route, "_STREAM_SLOTS", slots)
    wakes = 0

    async def change_access(*args, **kwargs):
        nonlocal wakes
        wakes += 1
        assert wakes == 1, "the server continued waiting after revocation"
        if action == "principal":
            # Change only the accepted standing. The credential row is still active.
            monkeypatch.setattr(identity, "principal_standing", lambda *_: "revoked")
        elif action == "rotate":
            store.rotate_credential(instance_id=iid, credential_id=created.record.credential_id)
        else:
            store.revoke_credential(instance_id=iid, credential_id=created.record.credential_id)
        if wake:
            ring.append("proposal_approved")
        return wake

    monkeypatch.setattr(EVENT_HUB, "wait_for", change_access)
    response = http.get(
        f"/api/v1/{iid}/events",
        params={"stream": stream, "wait": 10, "after": ring.read_after(None).cursor},
        headers={"Authorization": f"Bearer {created.token}"},
    )
    assert wakes == 1
    if stream:
        assert response.status_code == 200
        assert response.text == ": ready\n\n"
    else:
        assert response.status_code == 401
        assert response.json()["error_code"] == "cruxible.events.authorization_lost"
    assert store.get(created.record.credential_id).revoked_at is not None
    assert slots.acquire(blocking=False)


def test_event_stream_capacity_is_fail_fast_and_bad_cursor_releases_slot(
    playbill_http, monkeypatch
):
    from cruxible_core.server.routes import events as events_route

    http, iid, _ = playbill_http
    url = f"/api/v1/{iid}/events"
    slots = threading.BoundedSemaphore(1)
    monkeypatch.setattr(events_route, "_STREAM_SLOTS", slots)
    with slots:
        for response in (
            http.get(url, params={"stream": True}),
            http.get(url, headers={"Accept": "text/event-stream"}),
        ):
            assert response.status_code == 429
            assert response.json()["error_code"] == "cruxible.events.busy"
        assert http.get(url).status_code == 200
    assert http.get(url, params={"stream": True, "limit": 0}).status_code == 422
    assert http.get(url, params={"stream": True, "after": "invalid"}).status_code == 400
    assert slots.acquire(blocking=False)


@pytest.mark.parametrize("missing", [False, True])
def test_claimed_event_reader_stops_when_the_instance_is_unavailable(monkeypatch, missing):
    from cruxible_client.contracts.errors import BootstrapError
    from cruxible_core.errors import InstanceNotFoundError
    from cruxible_core.server import auth

    context = auth.ResolvedAuthContext(
        credential_id=None,
        credential_label=None,
        credential_type="principal_claim",
        instance_scope=None,
        role=None,
        effective_permission_mode=None,
        principal_id="reviewer",
    )

    def unavailable(instance_id):
        if missing:
            raise InstanceNotFoundError(instance_id)
        raise BootstrapError("instance could not reopen")

    monkeypatch.setattr(auth, "is_server_auth_enabled", lambda: False)
    monkeypatch.setattr(get_playbill_manager(), "get", unavailable)
    assert not auth.event_reader_active(context, "inst_events")


@pytest.mark.parametrize("missing", [False, True])
def test_bound_runtime_credential_event_reader_stops_when_instance_unavailable(
    playbill_http, monkeypatch, missing
):
    from cruxible_client.contracts.errors import BootstrapError
    from cruxible_core.errors import InstanceNotFoundError
    from cruxible_core.runtime.permissions import PermissionMode
    from cruxible_core.server import auth
    from cruxible_core.server.credentials import get_runtime_credential_store

    _, iid, _ = playbill_http
    store = get_runtime_credential_store()
    created = store.create_credential(
        instance_id=iid,
        label="bound-listener",
        permission_mode=PermissionMode.READ_ONLY,
        principal_id="reviewer",
    )
    context = auth.ResolvedAuthContext(
        credential_id=created.record.credential_id,
        credential_label=created.record.label,
        credential_type="runtime_credential",
        instance_scope=iid,
        role=None,
        effective_permission_mode=PermissionMode.READ_ONLY,
        principal_id="reviewer",
    )

    def unavailable(instance_id):
        if missing:
            raise InstanceNotFoundError(instance_id)
        raise BootstrapError("instance could not reopen")

    monkeypatch.setenv("CRUXIBLE_SERVER_AUTH", "true")
    monkeypatch.setattr(get_playbill_manager(), "get", unavailable)
    assert not auth.event_reader_active(context, iid)


@pytest.mark.parametrize("phase", ["worker", "handoff", "sending"])
def test_cancelled_sse_request_releases_capacity_at_every_handoff(tmp_path, monkeypatch, phase):
    import fastapi.routing

    from cruxible_core.server.routes import events as events_route

    # Exercise the ASGI task running the route, without an outer middleware
    # task group that can shield the worker from direct task cancellation.
    app = fastapi.FastAPI()
    app.include_router(events_route.router)
    app.state.stopping = False
    iid = "inst_cancel"
    ring = InstanceEventRing(tmp_path, iid)
    monkeypatch.setattr(events_route, "resolve_server_instance_id", lambda name: name)
    monkeypatch.setattr(
        events_route.playbill_api, "playbill_read_events", lambda _, **kw: ring.read_after(**kw)
    )
    slots = threading.BoundedSemaphore(1)
    monkeypatch.setattr(events_route, "_STREAM_SLOTS", slots)

    async def cancel():
        loop = asyncio.get_running_loop()
        paused = asyncio.Event()
        resume = threading.Event()
        finished = threading.Event()
        read = events_route._Subscription.read
        run_endpoint = fastapi.routing.run_endpoint_function

        def pause_worker(sub):
            read(sub)
            loop.call_soon_threadsafe(paused.set)
            assert resume.wait(5)
            finished.set()

        async def pause_before_response(**kwargs):
            response = await run_endpoint(**kwargs)
            paused.set()
            await asyncio.Future()  # Suspend after the route returns and before ASGI calls it.
            return response

        if phase == "worker":
            monkeypatch.setattr(events_route._Subscription, "read", pause_worker)
        elif phase == "handoff":
            monkeypatch.setattr(fastapi.routing, "run_endpoint_function", pause_before_response)

        async def receive():
            await asyncio.Future()

        async def send(message):
            assert phase == "sending" and message["type"] == "http.response.start"
            paused.set()
            await asyncio.Future()

        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1",
            "method": "GET",
            "path": f"/api/v1/{iid}/events",
            "query_string": b"stream=true",
            "headers": [],
        }
        task = asyncio.create_task(app(scope, receive, send))
        try:
            await asyncio.wait_for(paused.wait(), 3)
            assert not slots.acquire(blocking=False)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert slots.acquire(blocking=False)
        finally:
            resume.set()
            task.cancel()
        if phase == "worker":
            assert await asyncio.to_thread(finished.wait, 3)
        assert not slots.acquire(blocking=False), "a late callback released the same slot twice"

    asyncio.run(asyncio.wait_for(cancel(), 8))
