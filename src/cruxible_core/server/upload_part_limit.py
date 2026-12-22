"""Bound upload parts and selected JSON requests before the framework buffers them.

FastAPI reads a route's whole body before the route runs, so a length check in
the handler comes after an unbounded allocation. This ASGI middleware sits
inside the auth middleware (a caller is authenticated before any byte is read)
and, on the part route alone, refuses a declared ``Content-Length`` above
``UPLOAD_PART_SIZE`` without reading the body, and otherwise reads the stream
itself, counting bytes, and refuses the moment the count passes the bound
(chunked bodies included). A body within the bound is replayed to the app
unchanged. JSON routes instead wrap the request's receive call after the
permission gate, without making a second copy. No refusal carries body bytes.
"""

from __future__ import annotations

import re
from typing import Literal

from fastapi import HTTPException, Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from cruxible_client.contracts.uploads import UPLOAD_PART_SIZE
from cruxible_core.server.errors import ErrorResponse

UPLOAD_PART_ROUTE = re.compile(r"^/api/v1/[^/]+/uploads/[0-9a-f]{32}/parts/[0-9]+$")
# The limiter bounds every path the part route could receive, valid or not: FastAPI
# buffers the body before it validates the upload id or coerces ``part`` (``+0``,
# ``-0`` and ``0.0`` all read as zero), so the narrow shape above, which the auth
# middleware's octet-stream exception keeps, must not decide what gets bounded.
UPLOAD_PART_LIMITED_ROUTE = re.compile(r"^/api/v1/[^/]+/uploads/[^/]*/parts/[^/]*/?$")
PART_TOO_LARGE_CODE = "cruxible.upload.part_too_large"


def _declared_too_large(scope: Scope, limit: int) -> bool:
    declared = dict(scope.get("headers") or ()).get(b"content-length")
    if declared is None:
        return False
    try:
        return not 0 <= int(declared) <= limit
    except ValueError:
        return True


def bounded_json_request(request: Request, budget: int | Literal["inline"]) -> Request:
    """Enforce the wire budget even when the request has no Content-Length."""

    if budget == "inline":
        # Canonical base64 plus room for the JSON key and ordinary whitespace.
        # The facade also enforces the exact decoded limit, including padding.
        limit = 4 * ((request.app.state.upload_max_bytes + 2) // 3) + 4096
    else:
        limit = budget

    def too_large() -> HTTPException:
        return HTTPException(
            status_code=413,
            detail=f"Reduce the JSON request body to at most {limit} bytes.",
            headers={"connection": "close"},
        )

    if _declared_too_large(request.scope, limit):
        raise too_large()
    total = 0

    async def receive() -> Message:
        nonlocal total
        message = await request.receive()
        total += len(message.get("body", b""))
        if total > limit:
            raise too_large()
        return message

    return Request(request.scope, receive, request._send)


def _too_large() -> JSONResponse:
    return JSONResponse(
        status_code=413,
        content=ErrorResponse(
            error_type="CaptureUploadRefused",
            message=f"An upload part carries at most {UPLOAD_PART_SIZE} bytes.",
            error_code=PART_TOO_LARGE_CODE,
        ).model_dump(mode="json"),
        headers={"connection": "close"},
    )


class UploadPartBodyLimit:
    """Refuse an upload part body above ``UPLOAD_PART_SIZE`` before it is buffered."""

    def __init__(self, app: ASGIApp, *, limit: int = UPLOAD_PART_SIZE) -> None:
        self.app = app
        self.limit = limit

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] != "http"
            or scope.get("method") != "POST"
            or UPLOAD_PART_LIMITED_ROUTE.fullmatch(scope.get("path", "")) is None
        ):
            await self.app(scope, receive, send)
            return
        if _declared_too_large(scope, self.limit):
            await _too_large()(scope, receive, send)
            return
        chunks: list[bytes] = []
        total = 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            body = message.get("body", b"")
            total += len(body)
            if total > self.limit:
                await _too_large()(scope, receive, send)
                return
            chunks.append(body)
            if not message.get("more_body", False):
                break
        replayed = False

        async def replay() -> Message:
            nonlocal replayed
            if replayed:
                return await receive()
            replayed = True
            return {"type": "http.request", "body": b"".join(chunks), "more_body": False}

        await self.app(scope, replay, send)


__all__ = [
    "PART_TOO_LARGE_CODE",
    "UPLOAD_PART_LIMITED_ROUTE",
    "UPLOAD_PART_ROUTE",
    "UploadPartBodyLimit",
    "bounded_json_request",
]
