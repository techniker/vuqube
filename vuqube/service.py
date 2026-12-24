"""The service console: raw commands, and the unlock for those that can do harm."""
import asyncio
import os
import re
import time

from .driver import blocks_console, moves_dish
from .errors import BackupFailed, Busy, Locked
from .protocol import ProtocolError, parse_nvram, requested_move
from .transport import LinkDown, check_text

# What the raw console may send without the unlock: reads, and bare commands that only
# print their usage. `ir` with an address is missing, since on some chips selecting a
# register already writes it.
_READS = re.compile(
    r"|help( \w+)?|ver|elev|azim|nvramread|adctest [0-3]|(elev|azim|rf)watch( \d{1,2})?"
    r"|scan( dump)?|lnbh23|dsqdebug|i2cmax( r (ndiv|fdiv|cpwidth|cplin))?|ir|tune|bs")


class Service:
    """The part of a Controller that handles raw commands, with its state and checks."""

    def __init__(self, controller, data_dir):
        self._controller = controller
        self._data_dir = data_dir
        self._unlocked = None  # (monotonic, wall clock) end of the unlock
        self._unlock_turn = 0

    async def raw(self, text):
        """Send a console line and return the reply.

        Moves to an angle and nudges are checked and followed like any other. Everything
        that is not known to be a harmless read needs the unlock.
        """
        check_text(text)
        words = text.lower().split()
        line = " ".join(words)
        if words[:1] in (["azangle"], ["elangle"]):
            if len(words) != 2 or not re.fullmatch("[0-9]+", words[1]):
                raise ValueError(f"{words[0]} takes exactly one whole number")
            await self._controller.goto(**{line[:2]: int(words[1])})
            return self._controller._gate.last_reply
        if words[:1] in (["aznudge"], ["elnudge"]):
            await self._controller.nudge(line[:2], line[8:])
            return self._controller._gate.last_reply
        if _READS.fullmatch(line):
            if not blocks_console(line):
                return await self._send_raw(line)
            return await self._send_blocking(line)
        if not self.is_unlocked():
            raise Locked("this command needs the service unlock")
        return await self._send_unlocked(text.strip())

    async def _send_unlocked(self, text):
        self._controller.events.add("warning", f"service command requested: {text}")
        if blocks_console(text):
            return await self._send_blocking(text)
        if not moves_dish(text):
            self._controller._need_link()
            self._controller._need_control()
            with self._controller._operation():
                return await self._send_raw(text)
        move = requested_move(text)
        if move:
            self._controller._check_limits(move.axis, move.target)
        permit = self._controller._permit_motion()
        if not move and (self._controller._moving() or self._controller._pending):
            raise Busy("the dish is moving")
        with self._controller._operation():
            self._controller._check(permit)
            return await self._send_raw(text)

    async def _send_blocking(self, text):
        """STOP cannot get through such a command, so nothing may move meanwhile."""
        controller = self._controller
        controller._need_link()
        controller._need_control()
        if controller._moving() or controller._pending:
            raise Busy("this command blocks the console, and the dish is moving")
        controller._blocking = text
        controller._blocking_turn += 1
        turn = controller._blocking_turn
        controller._publish()
        try:
            return await self._send_raw(text)
        finally:
            # If it is still running, its caller has gone and `_done` clears this.
            if turn == controller._blocking_turn and controller._gate.current != text:
                controller._blocking = None
                controller._publish()

    async def _send_raw(self, text):
        self._controller._need_link()
        try:
            reply = await self._controller._dish.raw(text)
        except LinkDown:
            self._controller._link_up()
            raise
        finally:
            if text.lower().startswith(("lnbh23 ", "tune ")):
                self._controller._tried.pop("lnb", None)
        if re.match("i2cmax r [nf]div", text.lower()):
            answers = "read failed" not in reply and "-Divider = " in reply
            self._controller._set("tuner", answers, available=answers)
            self._controller._publish()
        return reply

    # The unlock

    @property
    def unlocked_until(self):
        """The time of day at which the unlock ends, or None while locked."""
        return self._unlocked[1] if self.is_unlocked() else None

    def check_expiry(self):
        if self._unlocked and not self.is_unlocked():
            self.lock()

    def is_unlocked(self):
        return self._unlocked is not None and time.monotonic() < self._unlocked[0]

    async def unlock(self, seconds=None):
        """Allow service commands for a while, access.unlock_s at most, after saving
        NVRAM to the data directory."""
        longest = self._controller._config.get("access.unlock_s")
        seconds = longest if seconds is None else seconds
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) \
                or not seconds > 0:
            raise ValueError("the unlock takes a positive number of seconds")
        seconds = min(seconds, longest)
        self._unlock_turn += 1
        turn = self._unlock_turn
        try:
            reply = await self._send_raw("nvramread")
            parse_nvram(reply)
            path = await asyncio.to_thread(self._save_nvram, reply)
        except (OSError, ProtocolError) as error:
            raise BackupFailed(f"NVRAM could not be saved, nothing is unlocked: {error}") \
                from error
        if turn != self._unlock_turn:
            raise Locked("locked again while NVRAM was being saved")
        self._unlocked = time.monotonic() + seconds, time.time() + seconds
        self._controller.events.add("warning", f"service commands unlocked for "
                                    f"{seconds:g} s; NVRAM saved as {path}")
        self._controller._publish()

    def _save_nvram(self, reply):
        stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime()) + f"{time.time() % 1:.3f}"[1:]
        path = os.path.join(self._data_dir, f"nvram-{stamp}Z.txt")
        with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as file:
            file.writelines(f"{line}\n" for line in reply.splitlines() if "=" in line)
            file.flush()
            os.fsync(file.fileno())
        return path

    def lock(self):
        """End the unlock, or one that is being prepared."""
        self._unlock_turn += 1
        if self._unlocked:
            self._unlocked = None
            self._controller.events.add("info", "service commands locked")
            self._controller._publish()
