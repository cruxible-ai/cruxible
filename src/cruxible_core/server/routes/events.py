"""JSON long polling and SSE over the same resumable instance event pages."""

from __future__ import annotations

from collections.abc import AsyncIterator
from threading import BoundedSemaphore
from time import monotonic

from fastapi import APIRouter, Query, Request
from starlette.concurrency import run_in_threadpool
from starlette.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

from cruxible_client import contracts
from cruxible_client.contracts.errors import ReadRefusalError
from cruxible_core.runtime import playbill_api
from cruxible_core.runtime.events_hub import EVENT_HUB
from cruxible_core.server.auth import event_reader_active, get_current_auth_context
from cruxible_core.server.routes import resolve_server_instance_id

router = APIRouter(prefix="/api/v1", tags=["state"])
KEEPALIVE_S = 15.0
# All streams can wake together. Leave workers for unrelated requests.
_STREAM_SLOTS = BoundedSemaphore(8)


class _EventStream(StreamingResponse):
    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            # Also release on a disconnect before the first frame is sent.
            _STREAM_SLOTS.release()


class _Subscription:
    """All resolution, clock accounting, reads and frame encoding run on workers."""

    def __init__(
        self,
        request: Request,
        instance_id: str,
        after: str | None,
        wait: float,
        limit: int,
        types: list[str] | None,
        stream: bool,
    ):
        self.deadline = monotonic() + wait
        self.state = request.app.state
        self.instance_id = resolve_server_instance_id(instance_id)
        self.limit = limit
        self.types = (
            frozenset(name.strip() for group in types for name in group.split(","))
            if types
            else None
        )
        self.streaming = stream
        self.context = get_current_auth_context()
        if self.streaming:
            last_event_id = request.headers.get("last-event-id")
            if last_event_id:
                after = last_event_id
        self.after = after
        self.read()

    def read(self) -> None:
        self.version = EVENT_HUB.version(self.instance_id)
        self.page = playbill_api.playbill_read_events(
            self.instance_id, after=self.after, types=self.types, limit=self.limit
        )
        self.after = self.page.cursor
        self.remaining = self.deadline - monotonic()
        if self.streaming:
            self.frames = tuple(
                f"id: {event.cursor}\nevent: {event.event_type}\n"
                f"data: {event.model_dump_json()}\n\n"
                for event in self.page.events
            )
            if self.page.resync_required:
                self.frames = (
                    f"id: {self.after}\nevent: resync_required\n"
                    f"data: {self.page.model_dump_json()}\n\n",
                )

    def refresh(self, *, read: bool) -> bool:
        if not event_reader_active(self.context, self.instance_id):
            return False
        if read:
            self.read()
        return True

    def poll(self) -> None:
        if not self.refresh(read=True):
            raise ReadRefusalError(
                "cruxible.events.authorization_lost",
                "The event reader no longer has access.",
                http_status=401,
                repair_line="Reconnect using an active credential and principal.",
            )

    def response(self) -> StreamingResponse:
        return _EventStream(
            _stream(self),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )


async def _stream(sub: _Subscription) -> AsyncIterator[str]:
    yield ": ready\n\n"
    while not sub.state.stopping:
        for frame in sub.frames:
            yield frame
        sub.frames = ()
        changed = True
        if not sub.page.has_more:
            if sub.state.stopping:
                return
            changed = await EVENT_HUB.wait_for(
                sub.instance_id, version=sub.version, timeout=KEEPALIVE_S
            )
            if sub.state.stopping:
                return
        if not await run_in_threadpool(sub.refresh, read=changed):
            return
        if not changed:
            yield ": keepalive\n\n"


def _subscribe(
    request: Request,
    instance_id: str,
    after: str | None,
    wait: float,
    limit: int,
    types: list[str] | None,
    stream: bool,
) -> tuple[_Subscription, StreamingResponse | None]:
    """Reserve before the first read and hand the slot to the stream on success."""
    streaming = stream or "text/event-stream" in request.headers.get("accept", "").lower()
    if streaming and not _STREAM_SLOTS.acquire(blocking=False):
        raise ReadRefusalError(
            "cruxible.events.busy",
            "Concurrent event stream limit reached.",
            http_status=429,
            repair_line="Close an unused stream or resume with a JSON events request.",
        )
    try:
        sub = _Subscription(request, instance_id, after, wait, limit, types, streaming)
        return sub, sub.response() if streaming else None
    except BaseException:
        if streaming:
            _STREAM_SLOTS.release()
        raise


@router.get(
    "/{instance_id}/events",
    response_model=contracts.InstanceEventsResponseV1,
    responses={200: {"content": {"text/event-stream": {}}}},
)
async def read_events(
    request: Request,
    instance_id: str,
    after: str | None = None,
    wait: float = Query(0.0, ge=0.0, le=30.0),
    limit: int = Query(100, ge=1, le=200),
    types: list[str] | None = Query(None),
    stream: bool = Query(False),
) -> contracts.InstanceEventsResponseV1 | StreamingResponse:
    """Seed at the current head, or resume after an opaque cursor."""
    sub, response = await run_in_threadpool(
        _subscribe, request, instance_id, after, wait, limit, types, stream
    )
    if response is not None:
        return response
    while (
        not sub.page.events
        and not sub.page.resync_required
        and sub.remaining > 0
        and not sub.state.stopping
    ):
        await EVENT_HUB.wait_for(sub.instance_id, version=sub.version, timeout=sub.remaining)
        if sub.state.stopping:
            break
        await run_in_threadpool(sub.poll)
    return sub.page
