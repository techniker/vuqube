"""Waking waiters, and bounded logs that can be followed."""
import asyncio
import time
from collections import deque


class Signal:
    """Wakes every task that is waiting at the moment it is fired."""

    def __init__(self):
        self._waiters = set()

    def fire(self):
        if not self._waiters:
            return
        waiters, self._waiters = self._waiters, set()
        for waiter in waiters:
            if not waiter.done():
                waiter.set_result(None)

    async def wait(self):
        waiter = asyncio.get_running_loop().create_future()
        self._waiters.add(waiter)
        try:
            await waiter
        finally:
            self._waiters.discard(waiter)


class Log:
    """The last entries, each {"seq", "ts", "kind", "text"}."""

    def __init__(self, size):
        self._entries = deque(maxlen=size)
        self._next = 0
        self._signal = Signal()
        self._closed = False

    def add(self, kind, text):
        self._entries.append({"seq": self._next, "ts": time.time(), "kind": kind,
                              "text": text})
        self._next += 1
        self._signal.fire()

    def recent(self):
        return list(self._entries)

    async def follow(self, start=None):
        """Entries as they come, from the one with `seq` == `start` on, by default from the
        first use on. A slow reader misses those that have been dropped.

        To continue a list from recent() without a gap, start at its last `seq` plus 1.
        """
        following = self._next if start is None else start
        while not self._closed:
            if following >= self._next:
                await self._signal.wait()
                continue
            following = max(following, self._entries[0]["seq"])
            entry = self._entries[following - self._entries[0]["seq"]]
            following += 1
            yield entry

    def close(self):
        self._closed = True
        self._signal.fire()
