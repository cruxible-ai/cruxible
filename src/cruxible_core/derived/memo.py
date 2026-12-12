"""Bounded in-process memos that tolerate a concurrent invalidation.

Routes are sync handlers, so Starlette runs reads and activation alike in
the anyio worker threadpool, concurrently with one another; the event loop only
dispatches. ``activate_proposal`` calls ``PlaybillInstance.refresh()``, which
clears the instance memos outright, and two reads can promote and trim the same
memo at once. A read that finds an entry and then promotes it in a second
statement can be preempted between the two and raise ``KeyError`` on an
otherwise valid read; an insert that trims to capacity can find the memo emptied
under it and ``popitem`` an empty dict. Neither corrupts anything, but both
surface as a server error where a cold read was the correct answer.

The helpers here make each memo access one critical section, so a lost race
reads as a miss and the caller simply does the work again. One process-wide lock
serves every memo: the operations under it are O(1) dictionary moves, and the
memos they guard are read a few dozen times per request.
"""

from __future__ import annotations

import threading
from collections import OrderedDict
from collections.abc import Callable
from typing import TypeVar

_MEMO_LOCK = threading.Lock()

KeyT = TypeVar("KeyT")
ValueT = TypeVar("ValueT")


def memo_get(memo: "OrderedDict[KeyT, ValueT]", key: KeyT) -> ValueT | None:
    """Read one entry and promote it, reporting a miss if it went away."""

    with _MEMO_LOCK:
        try:
            value = memo[key]
            memo.move_to_end(key)
        except KeyError:
            return None
        return value


def memo_put(
    memo: "OrderedDict[KeyT, ValueT]",
    key: KeyT,
    value: ValueT,
    *,
    capacity: int,
) -> None:
    """Insert one entry and evict the coldest, tolerating a concurrent clear."""

    with _MEMO_LOCK:
        memo[key] = value
        memo.move_to_end(key)
        while len(memo) > capacity:
            try:
                memo.popitem(last=False)
            except KeyError:
                # Emptied under the trim by a concurrent clear; nothing to evict.
                return


def memo_discard(memo: "OrderedDict[KeyT, ValueT]", key: KeyT) -> None:
    """Forget one entry if it is still there."""

    with _MEMO_LOCK:
        memo.pop(key, None)


def memo_delete_where(
    memo: "OrderedDict[KeyT, ValueT]",
    predicate: Callable[[KeyT], bool],
) -> int:
    """Remove every entry whose key matches ``predicate`` and return how many were removed."""

    with _MEMO_LOCK:
        victims = [key for key in memo if predicate(key)]
        for key in victims:
            memo.pop(key, None)
        return len(victims)


def memo_clear(memo: "OrderedDict[KeyT, ValueT]") -> None:
    """Forget every entry."""

    with _MEMO_LOCK:
        memo.clear()


__all__ = ["memo_clear", "memo_delete_where", "memo_discard", "memo_get", "memo_put"]
