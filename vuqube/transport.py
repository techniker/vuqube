"""The serial link to the dish console: echo-paced sending, timeouts, reconnection.

The dish keeps only the first byte of each USB packet, so every character is sent
alone and the next one waits for its echo. See docs/dish/protocol.md.
"""
import asyncio
import contextlib
import glob
import logging
import os
import re
import select
import termios
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Protocol

import serial

from .protocol import Move, block_seconds, moves_dish, moves_heard, requested_move

log = logging.getLogger(__name__)

BY_ID = "/dev/serial/by-id"
_USB_NAME = "usb-Microchip_Technology_Inc._CDC_RS-232_Emulation_Demo*"

ECHO_TIMEOUT = 0.3   # whole commands take 0.02-0.09 s; a stop waits behind a lost echo
RESYNC_TIMEOUT = 1.0
_SILENCE = 0.1       # a resynchronised console stays silent this long
_POLL = 0.1          # longest single wait of the worker thread
_MAX_LENGTH = 64     # twice the longest command; the size of the dish's buffer is unknown
_PROMPT = b"GO>"


class TransportError(Exception):
    """The dish could not be reached."""


class LinkDown(TransportError):
    """The port is closed or was lost. The command may have reached the dish."""


class CommandTimeout(TransportError):
    """No echo or no prompt in time. The command may have reached the dish.

    `reply` holds what the dish printed while the console was being brought back,
    such as its answer to a line that was cut short.
    """

    def __init__(self, message, reply=""):
        super().__init__(message)
        self.reply = reply


class Transport(Protocol):
    connected: bool
    connection: int  # goes up with every new connection
    # A move the dish has started although nobody asked for that target, because a line
    # was cut short or left half typed. The consumer sets it back to None. It is only
    # changed on the event loop thread.
    unrequested_move: Move | None
    # Called on the event loop with "tx" or "rx" and the text, or None.
    on_console: Callable[[str, str], None] | None

    async def open(self) -> None: ...

    async def close(self) -> None: ...

    async def command(self, text: str, timeout: float = 5.0, quiet: float = 0.0) -> str:
        """Send a line and return the reply up to and including the prompt.

        Commands run one at a time, in the order given. `timeout` is counted on
        top of the time the command is known to take. `quiet` guarantees that
        many seconds without serial traffic before the command.

        A move that was cut short is replaced by the full one at once, before any
        other command. If that fails too, CommandTimeout names the target the dish
        has, and `unrequested_move` holds it.
        """

    async def finished(self) -> None:
        """Wait until no command is running, not even one whose caller was cancelled."""

    def now(self) -> float:
        """The clock the dish moves by, in seconds."""

    async def sleep(self, seconds: float) -> None:
        """Let that much time pass on the same clock."""


def check_text(text):
    """Raise ValueError for anything but one line of printable ASCII."""
    if not text.isascii() or not text.isprintable():
        raise ValueError("only printable ASCII can be sent to the dish")
    if len(text) > _MAX_LENGTH:
        raise ValueError(f"commands are limited to {_MAX_LENGTH} characters")


def find_port(port):
    """The dish's stable name if exactly one is plugged in, else `port`.

    A ttyACM number can change on every reconnection and could then belong to
    another device.
    """
    if port.startswith("/dev/ttyACM"):
        links = glob.glob(os.path.join(glob.escape(BY_ID), _USB_NAME))
        if len(links) == 1:
            return links[0]
    return port


class SerialTransport:
    """See Transport. All port access happens in one worker thread, whose job
    queue keeps the commands in order and lets a started one finish."""

    def __init__(self, port, on_console=None, reconnect_s=2.0):
        self.connected = False
        self.connection = 0
        self.unrequested_move = None
        self._port = port
        self.on_console = on_console
        self._reconnect_s = reconnect_s
        self._executor = None
        self._supervisor = None
        self._loop = None
        self._closing = threading.Event()
        # Only the worker thread uses these.
        self._serial = None
        self._received = b""
        self._last_traffic = 0.0
        self._out_of_sync = True
        self._line_open = False   # characters were typed that no CR has ended for certain
        self._line_sent = False   # the current command was typed in full, with its CR
        self._rest_of_move = ""   # what must still be typed before a CR is safe
        self._asked = None        # the Move the last command asked for
        self._heard = ""          # unexpected output not yet searched for moves
        self._last_error = None

    def now(self):
        return time.monotonic()

    async def sleep(self, seconds):
        await asyncio.sleep(seconds)

    async def open(self):
        """Try to connect once, then keep trying in the background."""
        if self._executor:
            return
        self._loop = asyncio.get_running_loop()
        self._closing.clear()
        self._executor = ThreadPoolExecutor(1, thread_name_prefix="dish-serial")
        await self._in_worker(self._connect_or_check)
        self._supervisor = asyncio.create_task(self._supervise())

    async def close(self):
        """Finish a line being typed, abandon any wait for a reply, release the port."""
        executor, self._executor = self._executor, None
        if not executor:
            return
        self._closing.set()
        if self._supervisor:
            self._supervisor.cancel()
        await self._loop.run_in_executor(executor, self._finish)
        executor.shutdown(wait=False)

    async def command(self, text, timeout=5.0, quiet=0.0):
        check_text(text)
        if not self.connected or not self._executor:
            raise LinkDown("the dish is not connected")
        return await self._in_worker(self._run, text, timeout, quiet, self.connection)

    async def finished(self):
        if self._executor:
            await self._in_worker(bool)

    def _in_worker(self, function, *args):
        # Cancelling the result drops a waiting job, but never interrupts a running one.
        return self._loop.run_in_executor(self._executor, function, *args)

    async def _supervise(self):
        while True:
            await asyncio.sleep(self._reconnect_s)
            try:
                await self._in_worker(self._connect_or_check)
            except Exception:  # without this task the dish would stay unreachable
                log.exception("checking the connection to the dish failed")

    # Everything below runs in the worker thread.

    def _connect_or_check(self):
        if self._closing.is_set():
            return
        try:
            if self._serial is None:
                # The settings are pyserial's defaults apart from the timeouts, so
                # opening changes nothing on the port beyond what the system does.
                self._serial = serial.Serial(find_port(self._port), timeout=_POLL,
                                             write_timeout=1, exclusive=True)
                self._received = b""
                self._out_of_sync = True
                self._line_open = True   # by an earlier process, or before a USB loss
                self._rest_of_move = ""  # only CR may be sent on connecting
                self._asked, self._heard = None, ""
            if self.connected:
                self._check_port()
                return
            try:
                self._resync(RESYNC_TIMEOUT)
            finally:
                self._report_unrequested(self._last_move_heard())
            self.connection += 1
            self.connected = True
            self._last_error = None
            log.info("connected to the dish on %s", self._serial.port)
        except CommandTimeout:
            self._report("the port is open, but the dish does not answer")
        except (OSError, termios.error) as error:
            self._drop()
            self._report(error)
        except LinkDown:
            pass  # closing

    def _report(self, error):
        if str(error) != self._last_error:
            self._last_error = str(error)
            log.warning("not connected to the dish: %s", error)

    def _check_port(self):
        """Raise OSError if the port has gone, which nothing else shows when idle."""
        if select.select([self._serial.fileno()], [], [], 0)[0] \
                and not self._serial.in_waiting:
            raise OSError("the port was closed")

    def _finish(self):
        if self._serial and self._line_open:
            with contextlib.suppress(CommandTimeout, OSError, termios.error):
                self._resync(RESYNC_TIMEOUT)
            self._report_unrequested(self._last_move_heard())
        self._drop()

    def _drop(self):
        self.connected = False
        port, self._serial = self._serial, None
        if port:
            with contextlib.suppress(OSError, termios.error):
                port.close()

    def _run(self, text, timeout, quiet, connection):
        # A command given before the link was lost must not run on a later one.
        if not self._serial or self._closing.is_set() or connection != self.connection:
            raise LinkDown("the connection to the dish was lost")
        try:
            if self._out_of_sync:
                # Whoever typed a line that is still open has been told that it failed.
                asked = None if self._line_open else self._asked
                try:
                    self._resync(timeout)
                finally:
                    self._report_unrequested(self._last_move_heard(), asked)
            self._wait_for_silence(quiet, timeout)
            return self._deliver(text, timeout + block_seconds(text))
        except (OSError, termios.error) as error:
            self._report_unrequested(self._last_move_heard(), self._asked)
            self._drop()
            raise LinkDown(f"the connection to the dish was lost: {error}") from error

    def _deliver(self, text, timeout):
        """Run a command. If the dish starts another move than the one asked for, send
        the line once more, within the same job and so ahead of every later command."""
        self._asked = asked = requested_move(text)
        actual = None
        for _ in range(2):
            failure = None
            try:
                reply = self._exchange_or_resync(text, timeout)
            except CommandTimeout as error:
                failure, reply = error, error.reply
            except (OSError, termios.error):
                if not self._line_sent:
                    self._report_unrequested(actual, asked)
                raise
            actual = self._last_move_heard() or actual
            if not asked and moves_dish(text):
                actual = None  # its own answer, in a form that is not known
            if not asked or not actual or actual.command == asked.command:
                self._report_unrequested(actual, asked)
                if failure:
                    raise failure
                return reply
            if self._out_of_sync:
                break
        self._report_unrequested(actual, asked)
        raise CommandTimeout(f"the dish runs {actual.command} instead of {asked.command}",
                             reply)

    def _exchange_or_resync(self, text, timeout):
        """CommandTimeout then carries what bringing the console back has shown."""
        try:
            return self._exchange(text, timeout)
        except CommandTimeout as error:
            try:
                error.reply = self._resync(RESYNC_TIMEOUT)
            except CommandTimeout as failed:
                error.reply = failed.reply
            raise error

    def _last_move_heard(self):
        """The last move in the unexpected output since the previous call."""
        moves, end = moves_heard(self._heard)
        self._heard = self._heard[end:]
        return moves[-1] if moves else None

    def _report_unrequested(self, move, asked=None):
        if move and (not asked or move.command != asked.command):
            log.warning("the dish has started a move nobody asked for: %s", move.command)
            self._on_loop(setattr, self, "unrequested_move", move)

    def _exchange(self, text, timeout):
        self._line_sent = False
        self._take_idle_output()
        self._heard = ""
        self._show("tx", text)
        self._out_of_sync = True
        word_end = len(text.split(" ", 1)[0]) if moves_dish(text) else len(text) + 1
        # Without its only digit a move would run as 0, so that one is typed again.
        last = text[-1:] if text[-2:-1] == " " else ""
        for index, char in enumerate(text, 1):
            if index >= word_end:
                self._rest_of_move = text[index:] or last
            self._hear(self._type(char))
        self._write("\r")
        self._line_open = False
        self._line_sent = True
        self._rest_of_move = ""
        reply = self._read_until(_PROMPT, timeout, abandon=True)
        self._out_of_sync = False
        self._show("rx", reply)
        self._heard += reply
        return reply

    def _resync(self, timeout):
        """Send CR until the console answers with nothing but a fresh prompt.

        Returns what it printed before that; CommandTimeout carries it on failure. A
        late reply, or the answer to a line that was cut short, is recognised by its
        text; the prompts of several CRs sent while the dish was busy arrive together.
        """
        end = time.monotonic() + timeout
        abandon = not self._line_open
        try:
            if rest := self._rest_of_move:
                self._show("tx", rest)
            while self._rest_of_move:
                self._hear(self._type(self._rest_of_move[0]))
                self._rest_of_move = self._rest_of_move[1:]
            self._hear(self._take_received())
            while True:
                self._show("tx", "\r")
                self._write("\r")
                reply = self._read_until(_PROMPT, end - time.monotonic(), abandon)
                if not re.fullmatch(r"[\r\n]*GO>", reply):
                    self._hear(reply)
                    reply = ""
                rest = self._read_until_silent(end, abandon)
                if reply and not rest.strip("\r\n"):
                    self._show("rx", reply + rest)
                    self._out_of_sync = self._line_open = False
                    return self._heard
                self._hear(rest)
                if time.monotonic() >= end:
                    raise CommandTimeout("the console does not come back to its prompt")
        except CommandTimeout as error:
            self._hear(self._take_received())
            error.reply = self._heard
            raise

    def _hear(self, text):
        """Keep and show output that no command has asked for."""
        self._heard += text
        if text.strip("\r\n"):
            self._show("rx", text)

    def _take_idle_output(self):
        """Output since the last command: line ends, and rarely a notice."""
        self._hear(self._take_received())
        self._report_unrequested(self._last_move_heard(), self._asked)

    def _type(self, char):
        """Send one character and wait for its echo; returns what arrived before it."""
        self._line_open = True
        self._write(char)
        return self._read_until(char.encode(), ECHO_TIMEOUT)[:-1]

    def _write(self, char):
        try:
            self._serial.write(char.encode())
        except serial.SerialTimeoutException as error:
            raise CommandTimeout("the dish does not accept data") from error
        self._last_traffic = time.monotonic()

    def _read_available(self):
        """Whatever arrives within _POLL seconds is added to the received data."""
        data = self._serial.read(self._serial.in_waiting or 1)
        if data:
            self._received += data
            self._last_traffic = time.monotonic()

    def _check_wait(self, end, abandon, problem):
        if abandon and self._closing.is_set():
            raise LinkDown("the connection was closed")
        if time.monotonic() >= end:
            raise CommandTimeout(problem)

    def _read_until(self, token, timeout, abandon=False):
        """Everything up to and including `token`. Closing ends the wait only with
        `abandon`, since a line must not be left half typed."""
        end = time.monotonic() + timeout
        while token not in self._received:
            self._read_available()
            if token not in self._received:
                self._check_wait(end, abandon, f"no {token.decode()!r} from the dish in time")
        head, token, self._received = self._received.partition(token)
        return (head + token).decode("latin-1")

    def _read_until_silent(self, end, abandon):
        while time.monotonic() - self._last_traffic < _SILENCE:
            before = len(self._received)
            self._read_available()
            if len(self._received) > before:
                self._check_wait(end, abandon, "the dish keeps sending")
        return self._take_received()

    def _take_received(self):
        """Everything that has arrived so far."""
        if waiting := self._serial.in_waiting:
            self._received += self._serial.read(waiting)
            self._last_traffic = time.monotonic()
        data, self._received = self._received, b""
        return data.decode("latin-1")

    def _wait_for_silence(self, seconds, timeout):
        end = time.monotonic() + seconds + timeout
        while seconds > 0:
            self._take_idle_output()
            left = self._last_traffic + seconds - time.monotonic()
            if left <= 0:
                return
            if time.monotonic() >= end:
                raise CommandTimeout("the dish keeps sending")
            if self._closing.wait(left):
                raise LinkDown("the connection was closed")

    def _show(self, direction, text):
        if self.on_console:
            self._on_loop(self.on_console, direction, text)

    def _on_loop(self, function, *args):
        """Run a function on the event loop, before the result of the current job."""
        with contextlib.suppress(RuntimeError):  # the loop has ended
            self._loop.call_soon_threadsafe(function, *args)
