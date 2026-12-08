"""One request, one bind per accepted coordinate (see ``PlaybillInstance.projection_scope``)."""

from __future__ import annotations

import functools
from collections.abc import Callable
from typing import ParamSpec, TypeVar

_P = ParamSpec("_P")
_R = TypeVar("_R")


def projection_request(
    service: Callable[_P, _R],
) -> Callable[_P, _R]:
    """Run a service call inside its instance's projection scope.

    Every lookup the call makes at one accepted coordinate then reuses one bound
    projection on this thread instead of re-binding and re-verifying it. A
    stand-in instance without a scope runs the service unchanged.
    """

    @functools.wraps(service)
    def scoped(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        instance = args[0] if args else kwargs.get("instance")
        scope = getattr(instance, "projection_scope", None)
        if scope is None:
            return service(*args, **kwargs)
        with scope():
            return service(*args, **kwargs)

    return scoped


__all__ = ["projection_request"]
