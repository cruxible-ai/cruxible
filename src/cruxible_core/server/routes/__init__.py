"""FastAPI route modules for Cruxible server."""

from __future__ import annotations

from collections.abc import Callable, Coroutine
from typing import Any, Literal, TypeVar

from fastapi import Request
from fastapi.routing import APIRoute
from starlette.responses import Response

from cruxible_core.errors import InstanceNotFoundError, InstanceScopeError
from cruxible_core.runtime.permissions import (
    PermissionMode,
    check_permission,
    get_capability_ceiling,
    require_unscoped_operator,
)
from cruxible_core.server.auth import get_current_auth_context
from cruxible_core.server.registry import GOVERNED_DAEMON_BACKEND, get_registry
from cruxible_core.server.upload_part_limit import bounded_json_request

_Endpoint = TypeVar("_Endpoint", bound=Callable[..., Any])
_RUNS = {
    "cruxible_line_dispatch",
    "cruxible_procedure_run",
    "cruxible_line_run",
    "cruxible_runbook_run",
}


def before_body(
    tool: str, *, json_limit: int | Literal["inline"] | None = None
) -> Callable[[_Endpoint], _Endpoint]:
    """Name the minimum tool gate and optional wire limit before parsing the request."""

    def mark(endpoint: _Endpoint) -> _Endpoint:
        endpoint.__cruxible_permission__ = tool  # type: ignore[attr-defined]
        endpoint.__cruxible_json_limit__ = json_limit  # type: ignore[attr-defined]
        return endpoint

    return mark


class PermissionRoute(APIRoute):
    """Check scope and the static minimum before FastAPI reads or validates JSON.

    The facade still checks the full operation, including body-dependent
    authority and dynamic target tiers, and records the single success audit.
    """

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handle = super().get_route_handler()
        tool = getattr(self.endpoint, "__cruxible_permission__", "cruxible_read")
        json_limit = getattr(self.endpoint, "__cruxible_json_limit__", None)

        async def guarded(request: Request) -> Response:
            if tool == "cruxible_host_create":
                require_unscoped_operator(tool)
            # Even observe-only runs retain a journal, so a read-only daemon
            # cannot run them. A read-only caller on a wider daemon still can.
            requires_write = (
                tool in _RUNS and get_capability_ceiling() < PermissionMode.GOVERNED_WRITE
            )
            check_permission(
                tool,
                instance_id=request.path_params.get("instance_id"),
                required_override=PermissionMode.GOVERNED_WRITE if requires_write else None,
                audit_success=False,
            )
            if json_limit is not None:
                request = bounded_json_request(request, json_limit)
            return await handle(request)

        return guarded


def resolve_server_instance_id(instance_id: str) -> str:
    """Validate and return an opaque governed instance ID."""
    record = get_registry().get(instance_id)
    if record is None or record.backend != GOVERNED_DAEMON_BACKEND:
        raise InstanceNotFoundError(instance_id)
    auth_context = get_current_auth_context()
    if (
        auth_context is not None
        and auth_context.instance_scope is not None
        and auth_context.instance_scope != instance_id
    ):
        raise InstanceScopeError(instance_id, auth_context.instance_scope)
    return instance_id


__all__ = ["PermissionRoute", "before_body", "resolve_server_instance_id"]
