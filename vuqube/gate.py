"""One command at a time to the transport, and a way past everything that waits.

The queue of the transport cannot be overtaken. The gate therefore hands it a command
only once the one before has finished, even if the caller of that one is gone.
"""
import asyncio

from .errors import Stopped
from .feeds import Signal
from .transport import LinkDown


class Gate:
    """Takes the place of the transport in a Dish.

    `on_send(text)` is called right before a command goes out; what it raises keeps the
    command from being sent. `on_done(text, reply)` is called when it has finished, before
    its caller continues. The reply is None if there is none or nobody waited for it.
    """

    def __init__(self, transport, on_send, on_done):
        self.transport = transport
        self.current = None     # the command under way
        self.last_reply = ""
        self.sent_at = 0.0      # the earliest the last command can have gone out
        self.epoch = 0          # goes up whenever everything waiting is dropped
        self._on_send, self._on_done = on_send, on_done
        self._abandoned = None  # keeps the task that waits for an abandoned command
        self._line = []         # who waits, in order
        self._urgent = None     # the only task that may send, if any
        self._changed = Signal()

    @property
    def connection(self):
        return self.transport.connection

    def now(self):
        return self.transport.now()

    async def command(self, text, timeout=5.0, quiet=0.0):
        urgent = self._urgent is not None and asyncio.current_task() is self._urgent
        if self.current is not None or (self._urgent or self._line) and not urgent:
            await self._wait_for_turn(urgent)
        self._on_send(text)
        self.current = text
        # The silence cannot have begun before the last command was sent. When that one had
        # ended is not certain: its reply may have been noticed late.
        self.sent_at = max(self.now(), self.sent_at + quiet)
        try:
            self.last_reply = reply = await self.transport.command(text, timeout, quiet)
        except asyncio.CancelledError:
            # The dish may still be running it, although its caller is gone.
            self._abandoned = asyncio.ensure_future(self._outlast())
            raise
        except BaseException:
            self._finished()
            raise
        self._finished(reply)
        return reply

    async def _outlast(self):
        try:
            await self.transport.finished()
        finally:
            self._finished()

    async def _wait_for_turn(self, urgent):
        epoch, connection, place = self.epoch, self.connection, object()
        if not urgent:
            self._line.append(place)
        try:
            while self.current is not None or not urgent and (
                    self._urgent or self._line[0] is not place):
                await self._changed.wait()
                if epoch != self.epoch and not urgent:
                    raise Stopped("dropped by a stop, a fault or a lost connection")
                if connection != self.connection:
                    raise LinkDown("the connection to the dish was lost")
        finally:
            if not urgent:
                self._line.remove(place)
                self._changed.fire()

    def _finished(self, reply=None):
        text, self.current = self.current, None
        self._on_done(text, reply)
        self._changed.fire()

    def drop(self):
        """Everything that waits raises Stopped."""
        self.epoch += 1
        self._changed.fire()

    def reserve(self, task):
        """Drop everything that waits, and let nobody but `task` send."""
        self._urgent = task
        self.drop()

    def release(self):
        self._urgent = None
        self._changed.fire()

    async def drain(self):
        while self.current is not None:
            await self._changed.wait()
