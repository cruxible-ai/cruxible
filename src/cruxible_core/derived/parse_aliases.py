"""Bounded shortcuts from verified locations to sealed parses owned by ParseMemo."""

from __future__ import annotations

import weakref
from typing import Generic, TypeVar

from cruxible_client.contracts.content_memo import is_sealed
from cruxible_core.derived.derived_runtime import BoundedCache

_V = TypeVar("_V")


class ParseAliases(Generic[_V]):
    """A location hit saves the source read. Eviction never pins a second tree.

    The caller checks access, presence and the location's binding as usual.
    Only the small key and weak reference count here. The exact-byte memo
    accounts for the tree and its input, and a request can keep using either
    after eviction. Dead references are ordinary misses, bounded like live ones.
    """

    def __init__(self, entries: BoundedCache[weakref.ReferenceType[_V]]) -> None:
        self._entries = entries

    def get(self, key: tuple[str, str]) -> _V | None:
        ref = self._entries.get(key)
        return None if ref is None else ref()

    def put(self, key: tuple[str, str], value: _V) -> None:
        if is_sealed(value):
            # Tuple, two string headers, weakref and LRU bookkeeping.
            self._entries.put(key, weakref.ref(value), weight=384 + len(key[0]) + len(key[1]))

    def clear(self) -> None:
        self._entries.clear()
