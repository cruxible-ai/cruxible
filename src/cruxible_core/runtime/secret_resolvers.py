"""Trusted runtime registration and discovery for pluggable provider secret resolvers.

Mirrors ``runtime/execution_policy.py``: being installed into the daemon's Python
environment is the trust boundary. Out-of-tree distributions advertise a resolver
factory, class, or instance under the ``cruxible.provider_secret_resolvers`` entry-point
group; ``create_app()`` discovers that group once at daemon start, all-or-nothing and
fail-closed. Embedded hosts and tests may also call
:func:`register_provider_secret_resolver` directly.

Built-in resolver kinds (``"file"`` and ``"environment"``) are reserved and cannot be
replaced or shadowed by a pluggable registration. Discovery and registration errors
never include secret values or foreign exception messages that could carry credentials.
"""

from __future__ import annotations

import re
import threading
from collections.abc import Mapping
from importlib.metadata import EntryPoint, entry_points
from typing import cast

from cruxible_core.errors import ProviderSecretResolverDiscoveryError
from cruxible_core.providers.provider_local_runtime import ProviderSecretResolverProtocol

PROVIDER_SECRET_RESOLVER_ENTRY_POINT_GROUP = "cruxible.provider_secret_resolvers"
BUILTIN_SECRET_RESOLVER_KINDS = frozenset({"file", "environment"})
_RESOLVER_KIND_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")

_LOCK = threading.RLock()
_REGISTERED_SECRET_RESOLVERS: dict[str, ProviderSecretResolverProtocol] = {}
_REGISTRY_GENERATION = 0


def _validate_resolver_kind(kind: object) -> str:
    if not isinstance(kind, str) or _RESOLVER_KIND_RE.fullmatch(kind) is None:
        raise ValueError(
            f"provider secret resolver_kind {kind!r} must be a canonical lowercase identifier"
        )
    if kind in BUILTIN_SECRET_RESOLVER_KINDS:
        raise ValueError(f"provider secret resolver_kind {kind!r} is reserved for built-in custody")
    return kind


def _validate_trusted_resolver(resolver: object) -> tuple[str, ProviderSecretResolverProtocol]:
    kind = _validate_resolver_kind(getattr(resolver, "resolver_kind", None))
    if not callable(getattr(resolver, "resolve", None)):
        raise TypeError(f"{type(resolver).__name__} does not implement callable resolve(reference)")
    if not callable(getattr(resolver, "active_epoch", None)):
        raise TypeError(
            f"{type(resolver).__name__} does not implement callable active_epoch(realm, name)"
        )
    return kind, cast(ProviderSecretResolverProtocol, resolver)


def _refuse_resolver_collision(
    kind: str,
    resolver: ProviderSecretResolverProtocol,
    *,
    against: Mapping[str, ProviderSecretResolverProtocol],
) -> None:
    existing = against.get(kind)
    if existing is not None and existing is not resolver:
        raise ValueError(f"provider secret resolver {kind!r} is already registered")


def register_provider_secret_resolver(resolver: ProviderSecretResolverProtocol) -> str:
    """Register one trusted provider secret resolver in this process.

    Built-in kinds (``"file"``, ``"environment"``) and colliding registrations for an
    already-registered kind are refused fail-closed.
    """

    kind, validated = _validate_trusted_resolver(resolver)
    global _REGISTRY_GENERATION
    with _LOCK:
        _refuse_resolver_collision(kind, validated, against=_REGISTERED_SECRET_RESOLVERS)
        if _REGISTERED_SECRET_RESOLVERS.get(kind) is not validated:
            _REGISTERED_SECRET_RESOLVERS[kind] = validated
            _REGISTRY_GENERATION += 1
    return kind


def registered_provider_secret_resolvers() -> Mapping[str, ProviderSecretResolverProtocol]:
    """Return every trusted provider secret resolver registered in this process."""

    with _LOCK:
        return dict(_REGISTERED_SECRET_RESOLVERS)


def provider_secret_resolver_registry_generation() -> int:
    """Return a monotonic counter incremented on process-wide resolver registration."""

    with _LOCK:
        return _REGISTRY_GENERATION


def _looks_like_resolver_instance(obj: object) -> bool:
    return (
        not isinstance(obj, type)
        and isinstance(getattr(obj, "resolver_kind", None), str)
        and callable(getattr(obj, "resolve", None))
    )


def _stage_entry_point(
    entry_point: EntryPoint,
    *,
    group: str,
    staged: Mapping[str, ProviderSecretResolverProtocol],
) -> tuple[str, ProviderSecretResolverProtocol]:
    def _refusal(detail: str) -> ProviderSecretResolverDiscoveryError:
        distribution = entry_point.dist
        return ProviderSecretResolverDiscoveryError(
            name=entry_point.name,
            entry_point=entry_point.value,
            distribution=None if distribution is None else distribution.name,
            group=group,
            detail=detail,
        )

    try:
        loaded = entry_point.load()
        if isinstance(loaded, type) or (
            callable(loaded) and not _looks_like_resolver_instance(loaded)
        ):
            candidate = loaded()
        else:
            candidate = loaded
    except Exception as exc:  # noqa: BLE001 - fail closed without leaking credentials
        raise _refusal(f"{type(exc).__name__} while loading provider secret resolver") from exc

    try:
        kind, validated = _validate_trusted_resolver(candidate)
        with _LOCK:
            _refuse_resolver_collision(
                kind,
                validated,
                against={**_REGISTERED_SECRET_RESOLVERS, **staged},
            )
    except (TypeError, ValueError) as exc:
        raise _refusal(str(exc)) from exc
    return kind, validated


def discover_provider_secret_resolvers(
    *,
    group: str = PROVIDER_SECRET_RESOLVER_ENTRY_POINT_GROUP,
) -> tuple[str, ...]:
    """Discover and register every advertised provider secret resolver, all-or-nothing.

    Called once at daemon start before serving requests. Any load, construction,
    validation, or collision error raises :class:`ProviderSecretResolverDiscoveryError`
    and commits nothing from this group.
    """

    staged: dict[str, ProviderSecretResolverProtocol] = {}
    ordered: list[str] = []
    for entry_point in sorted(
        entry_points(group=group),
        key=lambda item: item.name.encode("utf-8"),
    ):
        kind, resolver = _stage_entry_point(entry_point, group=group, staged=staged)
        staged[kind] = resolver
        ordered.append(kind)
    if staged:
        global _REGISTRY_GENERATION
        with _LOCK:
            for kind, resolver in staged.items():
                _refuse_resolver_collision(kind, resolver, against=_REGISTERED_SECRET_RESOLVERS)
            _REGISTERED_SECRET_RESOLVERS.update(staged)
            _REGISTRY_GENERATION += 1
    return tuple(ordered)


__all__ = [
    "BUILTIN_SECRET_RESOLVER_KINDS",
    "PROVIDER_SECRET_RESOLVER_ENTRY_POINT_GROUP",
    "discover_provider_secret_resolvers",
    "provider_secret_resolver_registry_generation",
    "register_provider_secret_resolver",
    "registered_provider_secret_resolvers",
]
