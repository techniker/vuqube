"""Exclusive control of the dish, for scans."""
import math

from .errors import LeaseEnded

# s between readings of azimuth and RF while elevation moves: traffic falsifies the
# elevation the dish steers by.
DISTURBING_PERIOD = 0.5


class Lease:
    """Exclusive control of the dish. Any call after its end raises LeaseEnded."""

    def __init__(self, controller, owner):
        self.owner = owner
        self._controller = controller
        self._ended = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.release()

    def check(self):
        if self._ended:
            reason, text = self._ended
            raise LeaseEnded(f"control of the dish has ended: {text}", reason)

    def end(self, reason, text):
        if not self._ended:
            self._ended = reason, text
            self._controller._lease_ended(text)

    def release(self):
        """Give the dish back. A move under way continues."""
        self.end("released", "released")

    async def goto(self, az=None, el=None):
        self.check()
        return await self._controller._goto(az, el, self)

    async def move_az(self, deg):
        return (await self.goto(az=deg))["az"]

    async def move_el(self, deg):
        return (await self.goto(el=deg))["el"]

    async def wait_idle(self):
        self.check()
        await self._controller.wait_idle()

    async def read_az(self):
        return await self._read("az")

    async def read_rf(self):
        return await self._read("rf")

    async def read_el(self):
        """Takes 0.6 s at rest, see Dish.read_el."""
        return await self._read("el")

    async def _read(self, name):
        self.check()
        controller = self._controller
        if name != "el" and controller._axes["el"].moving:
            now = controller._transport.now()
            wait = controller._tried.get(name, -math.inf) + DISTURBING_PERIOD - now
            if wait > 0:
                await controller._transport.sleep(wait)
                self.check()
        return await controller._sample(name)
