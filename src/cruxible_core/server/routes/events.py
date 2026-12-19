"""JSON long polling and SSE over the same resumable instance event pages."""

from __future__ import annotations

from collections.abc import AsyncIterator
from time import monotonic

from fastapi import APIRouter, Query, Request
from starlette.concurrency import run_in_threadpool
from starlette.responses import StreamingResponse

from cruxible_client import contracts
from cruxible_core.runtime import playbill_api
from cruxible_core.runtime.events_hub import EVENT_HUB
from cruxible_core.server.routes import resolve_server_instance_id

router = APIRouter(prefix="/api/v1", tags=["state"])
KEEPALIVE_S = 15.0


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
        self.streaming = stream or "text/event-stream" in request.headers.get("accept", "").lower()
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

    def response(self) -> StreamingResponse:
        return StreamingResponse(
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
        if not sub.page.has_more:
            if sub.state.stopping:
                return
            changed = await EVENT_HUB.wait_for(
                sub.instance_id, version=sub.version, timeout=KEEPALIVE_S
            )
            if sub.state.stopping:
                return
            if not changed:
                yield ": keepalive\n\n"
                continue
        await run_in_threadpool(sub.read)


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
    sub = await run_in_threadpool(
        _Subscription, request, instance_id, after, wait, limit, types, stream
    )
    if sub.streaming:
        return await run_in_threadpool(sub.response)
    while (
        not sub.page.events
        and not sub.page.resync_required
        and sub.remaining > 0
        and not sub.state.stopping
    ):
        await EVENT_HUB.wait_for(sub.instance_id, version=sub.version, timeout=sub.remaining)
        if sub.state.stopping:
            break
        await run_in_threadpool(sub.read)
    return sub.page
