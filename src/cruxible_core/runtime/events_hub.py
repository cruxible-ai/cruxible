"""Cross-thread wakeups. The ring owns replay, this hub only signals a re-read."""

from __future__ import annotations

import asyncio
import threading


class InstanceEventHub:
    def __init__(self) -> None:
        self._lock: threading.Lock = threading.Lock()
        self._versions: dict[str, int] = {}
        self._waiters: dict[str, dict[asyncio.AbstractEventLoop, asyncio.Future[None]]] = {}
        self._counts: dict[asyncio.Future[None], int] = {}

    def version(self, key: str) -> int:
        # Sample BEFORE the SQLite snapshot to close the read-to-wait race.
        with self._lock:
            return self._versions.get(key, 0)

    def notify(self, key: str) -> None:
        with self._lock:
            self._versions[key] = self._versions.get(key, 0) + 1
            pending = self._waiters.pop(key, None)
        # One handoff per serving loop (one in the daemon), regardless of subscriber count.
        if pending:
            for loop, future in pending.items():
                try:
                    loop.call_soon_threadsafe(_wake, future)
                except RuntimeError:
                    pass  # loop closed

    def wake_all(self) -> None:
        with self._lock:
            keys = tuple(self._waiters)
        for key in keys:
            self.notify(key)

    async def wait_for(self, key: str, *, version: int, timeout: float) -> bool:
        loop = asyncio.get_running_loop()
        with self._lock:
            if version != self._versions.get(key, 0):
                return True
            waiting = self._waiters.setdefault(key, {})
            future = waiting.get(loop)
            if future is None:
                future = waiting[loop] = loop.create_future()
            self._counts[future] = self._counts.get(future, 0) + 1
        try:
            # asyncio.wait leaves the shared future intact on timeout and cancellation.
            done, _ = await asyncio.wait({future}, timeout=timeout)
            return future in done
        finally:
            with self._lock:
                self._counts[future] -= 1
                if not self._counts[future]:
                    del self._counts[future]
                    if self._waiters.get(key) is waiting:
                        del waiting[loop]
                        if not waiting:
                            del self._waiters[key]


def _wake(future: asyncio.Future[None]) -> None:
    if not future.done():
        future.set_result(None)


EVENT_HUB = InstanceEventHub()
