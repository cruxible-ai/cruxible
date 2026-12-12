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
_EntryPointSource = tuple[str, str, str, str | None, str | None]
_REGISTERED_SECRET_RESOLVERS: dict[str, ProviderSecretResolverProtocol] = {}
_DISCOVERED_SECRET_RESOLVER_SOURCES: dict[
    str, tuple[_EntryPointSource, ProviderSecretResolverProtocol]
] = {}
_REGISTRY_GENERATION = 0


def _validate_resolver_kind(kind: object) -> str:
    if not isinstance(kind, str) or _RESOLVER_KIND_RE.fullmatch(kind) is None:
        raise ValueError("provider secret resolver_kind must be a canonical lowercase identifier")
    if kind in BUILTIN_SECRET_RESOLVER_KINDS:
        raise ValueError(f"provider secret resolver_kind {kind!r} is reserved for built-in custody")
    return kind


def _validate_trusted_resolver(
    resolver: object,
    *,
    raw_kind: object = None,
    raw_resolve: object = None,
    raw_active_epoch: object = None,
    pre_extracted: bool = False,
) -> tuple[str, ProviderSecretResolverProtocol]:
    kind_val = raw_kind if pre_extracted else getattr(resolver, "resolver_kind", None)
    resolve_val = raw_resolve if pre_extracted else getattr(resolver, "resolve", None)
    active_epoch_val = (
        raw_active_epoch if pre_extracted else getattr(resolver, "active_epoch", None)
    )
    kind = _validate_resolver_kind(kind_val)
    if not callable(resolve_val):
        raise TypeError(f"{type(resolver).__name__} does not implement callable resolve(reference)")
    if not callable(active_epoch_val):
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


def provider_secret_resolver_snapshot() -> tuple[Mapping[str, ProviderSecretResolverProtocol], int]:
    """Atomically return registered secret resolvers and their registry generation."""

    with _LOCK:
        return dict(_REGISTERED_SECRET_RESOLVERS), _REGISTRY_GENERATION


def _looks_like_resolver_instance(obj: object) -> bool:
    return (
        not isinstance(obj, type)
        and isinstance(getattr(obj, "resolver_kind", None), str)
        and callable(getattr(obj, "resolve", None))
    )


def _entry_point_source(entry_point: EntryPoint, *, group: str) -> _EntryPointSource:
    distribution = entry_point.dist
    dist_name = None if distribution is None else getattr(distribution, "name", None)
    dist_version = None if distribution is None else getattr(distribution, "version", None)
    return (
        group,
        entry_point.name,
        entry_point.value,
        dist_name if isinstance(dist_name, str) else None,
        dist_version if isinstance(dist_version, str) else None,
    )


def _discovery_refusal(
    entry_point: EntryPoint,
    *,
    group: str,
    detail: str,
) -> ProviderSecretResolverDiscoveryError:
    distribution = entry_point.dist
    dist_name = None if distribution is None else getattr(distribution, "name", None)
    return ProviderSecretResolverDiscoveryError(
        name=entry_point.name,
        entry_point=entry_point.value,
        distribution=dist_name if isinstance(dist_name, str) else None,
        group=group,
        detail=detail,
    )


def _reusable_discovered_locked(
    source: _EntryPointSource,
) -> tuple[str, ProviderSecretResolverProtocol] | None:
    """Return an active resolver previously registered by this exact entry point."""

    for kind, (recorded_source, recorded_resolver) in _DISCOVERED_SECRET_RESOLVER_SOURCES.items():
        if (
            recorded_source == source
            and _REGISTERED_SECRET_RESOLVERS.get(kind) is recorded_resolver
        ):
            return kind, recorded_resolver
    return None


def _refuse_discovery_collision_locked(
    kind: str,
    resolver: ProviderSecretResolverProtocol,
    *,
    source: _EntryPointSource,
    staged: Mapping[str, ProviderSecretResolverProtocol],
) -> None:
    """Enforce fail-closed discovery collision rules under ``_LOCK``.

    Duplicate kinds within one discovery pass are always refused regardless of
    object identity. Against already-registered resolvers, repeat discovery is
    permitted only when the recorded entry-point source matches (or when a
    manually registered in-process singleton is identical).
    """

    if kind in staged:
        raise ValueError(f"provider secret resolver {kind!r} is already registered")
    existing = _REGISTERED_SECRET_RESOLVERS.get(kind)
    if existing is None:
        return
    recorded = _DISCOVERED_SECRET_RESOLVER_SOURCES.get(kind)
    if recorded == (source, existing):
        return
    if recorded is None and existing is resolver:
        return
    raise ValueError(f"provider secret resolver {kind!r} is already registered")


def _stage_entry_point(
    entry_point: EntryPoint,
    *,
    group: str,
    source: _EntryPointSource,
    staged: Mapping[str, ProviderSecretResolverProtocol],
) -> tuple[str, ProviderSecretResolverProtocol]:
    try:
        loaded = entry_point.load()
        if isinstance(loaded, type) or (
            callable(loaded) and not _looks_like_resolver_instance(loaded)
        ):
            candidate = loaded()
        else:
            candidate = loaded
        raw_kind = getattr(candidate, "resolver_kind", None)
        raw_resolve = getattr(candidate, "resolve", None)
        raw_active_epoch = getattr(candidate, "active_epoch", None)
    except Exception as exc:  # noqa: BLE001 - fail closed without leaking credentials
        raise _discovery_refusal(
            entry_point,
            group=group,
            detail=f"{type(exc).__name__} while loading provider secret resolver",
        ) from None

    try:
        kind, validated = _validate_trusted_resolver(
            candidate,
            raw_kind=raw_kind,
            raw_resolve=raw_resolve,
            raw_active_epoch=raw_active_epoch,
            pre_extracted=True,
        )
        with _LOCK:
            _refuse_discovery_collision_locked(kind, validated, source=source, staged=staged)
    except (TypeError, ValueError) as exc:
        raise _discovery_refusal(entry_point, group=group, detail=str(exc)) from None
    return kind, validated


def discover_provider_secret_resolvers(
    *,
    group: str = PROVIDER_SECRET_RESOLVER_ENTRY_POINT_GROUP,
) -> tuple[str, ...]:
    """Discover and register every advertised provider secret resolver, all-or-nothing.

    Safe to call repeatedly in the same process (for example across multiple
    ``create_app()`` calls): an already-registered entry point with the same
    group, name, value, and distribution metadata reuses its active resolver
    instance without re-instantiating it, while any distinct entry point or
    manually registered resolver claiming the same ``resolver_kind`` still
    refuses fail-closed with :class:`ProviderSecretResolverDiscoveryError` and
    commits nothing from this group.
    """

    seen_kinds: dict[str, ProviderSecretResolverProtocol] = {}
    staged_new: dict[str, tuple[ProviderSecretResolverProtocol, _EntryPointSource, EntryPoint]] = {}
    ordered: list[str] = []
    for entry_point in sorted(
        entry_points(group=group),
        key=lambda item: (item.name.encode("utf-8"), item.value.encode("utf-8")),
    ):
        source = _entry_point_source(entry_point, group=group)
        with _LOCK:
            reused = _reusable_discovered_locked(source)
        if reused is not None:
            kind, resolver = reused
            if kind in seen_kinds:
                raise _discovery_refusal(
                    entry_point,
                    group=group,
                    detail=f"provider secret resolver {kind!r} is already registered",
                )
            seen_kinds[kind] = resolver
            ordered.append(kind)
            continue
        kind, resolver = _stage_entry_point(
            entry_point, group=group, source=source, staged=seen_kinds
        )
        seen_kinds[kind] = resolver
        staged_new[kind] = (resolver, source, entry_point)
        ordered.append(kind)
    if staged_new:
        global _REGISTRY_GENERATION
        with _LOCK:
            to_commit: dict[str, tuple[ProviderSecretResolverProtocol, _EntryPointSource]] = {}
            for kind, (resolver, source, entry_point) in staged_new.items():
                existing = _REGISTERED_SECRET_RESOLVERS.get(kind)
                if existing is not None:
                    recorded = _DISCOVERED_SECRET_RESOLVER_SOURCES.get(kind)
                    if recorded == (source, existing):
                        continue
                    if recorded is None and existing is resolver:
                        continue
                    raise _discovery_refusal(
                        entry_point,
                        group=group,
                        detail=f"provider secret resolver {kind!r} is already registered",
                    )
                to_commit[kind] = (resolver, source)
            if to_commit:
                for kind, (resolver, source) in to_commit.items():
                    _REGISTERED_SECRET_RESOLVERS[kind] = resolver
                    _DISCOVERED_SECRET_RESOLVER_SOURCES[kind] = (source, resolver)
                _REGISTRY_GENERATION += 1
    return tuple(ordered)


__all__ = [
    "BUILTIN_SECRET_RESOLVER_KINDS",
    "PROVIDER_SECRET_RESOLVER_ENTRY_POINT_GROUP",
    "discover_provider_secret_resolvers",
    "provider_secret_resolver_registry_generation",
    "provider_secret_resolver_snapshot",
    "register_provider_secret_resolver",
    "registered_provider_secret_resolvers",
]
