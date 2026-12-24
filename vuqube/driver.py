"""Typed dish operations on top of a transport, and the interfaces they fulfil.

This is the last check before a command reaches the motors: only whole degrees
within the confirmed travel are ever sent. See docs/dish/limits.md.
"""
import asyncio
import contextlib
import re
import statistics
from collections import namedtuple
from typing import AsyncIterator, NamedTuple, Protocol

from . import protocol
from .protocol import ProtocolError, blocks_console, moves_dish  # noqa: F401 (exported)
from .transport import TransportError

AZ_TRAVEL = (5, 355)
EL_TRAVEL = (17, 44)
# Beyond the stops, about 0-360 and 14.7-45.6 deg, with room for reading errors.
PHYSICAL_TRAVEL = {"az": (-3, 363), "el": (12, 48)}
# These commands answer within 0.1 s. A stop has to wait behind one that does not.
REPLY_TIMEOUT = 1.0
EL_SILENCE = 0.2  # serial traffic disturbs the elevation reading
_EL_AGREEMENT = 0.5  # deg; single readings at rest are up to 5 counts, 0.3 deg, high
_EL_SAMPLES = 8

SPEED = {"az": 25, "el": 7.5}  # deg/s
_FASTEST = 1.3                 # times that speed, for whatever has to be on the safe side
_NOISE = {"az": 1.0, "el": 1.5}  # deg between two readings
_RECENT = 0.5  # s; an older reading says little about where an axis is now
_READ_ATTEMPTS = 4

_LNB = {(0, False): "0", (13, False): "3", (14, False): "4", (18, False): "8",
        (13, True): "l", (18, True): "h"}
_NUDGES = {("az", "cw"): "aznudge cw", ("az", "ccw"): "aznudge ccw",
           ("el", "up"): "elnudge up", ("el", "down"): "elnudge down"}
_NEED_NUMBER = {"azangle", "elangle", "elevmt", "loc"}
_STANDARDS = (2, 3, 6)  # DVB-S, DVB-S2, DSS

_Reading = namedtuple("_Reading", "value started ended connection")


class Channel(NamedTuple):
    """A channel found by the blind scan. Its format is unknown, so it is kept as is."""
    raw: str


class Attitude(NamedTuple):
    heading: float
    pitch: float
    roll: float


class Positioner(Protocol):
    async def read_az(self) -> float: ...

    async def read_el(self) -> float: ...

    async def move_az(self, deg: float) -> tuple[int, int]: ...

    async def move_el(self, deg: float) -> tuple[int, int]: ...

    async def nudge(self, axis: str, direction: str) -> None: ...


class SignalSource(Protocol):
    async def read_rf(self) -> int: ...


class Receiver(Protocol):
    async def tune(self, mhz: int, sr: int, std: int, pol: int) -> None: ...

    def blind_scan(self) -> AsyncIterator[Channel]: ...


class AttitudeSensor(Protocol):
    async def read_attitude(self) -> Attitude: ...


def reach(axis, seconds):
    """How far an axis can move in that time at most, in deg."""
    return _FASTEST * SPEED[axis] * seconds


def _whole_degrees(deg, travel):
    if isinstance(deg, bool) or not isinstance(deg, (int, float)):
        raise ValueError("the target angle must be a number")
    low, high = travel
    if not low <= deg <= high:  # also refuses NaN
        raise ValueError(f"the target angle must be within {low}-{high} deg")
    return round(deg)


class Dish:
    """The dish as a Positioner, SignalSource and Receiver."""

    def __init__(self, transport):
        self.transport = transport
        self._accepted = {}
        self._ending = set()

    async def version(self):
        return protocol.parse_version(await self.transport.command("ver"))

    async def nvram(self):
        return protocol.parse_nvram(await self.transport.command("nvramread"))

    async def raw(self, text):
        """Send any console line, except moves that would probably run as 0.

        That is what the firmware is believed to make of a missing or non-numeric
        argument. Targets are not checked against the travel.
        """
        word, *arguments = text.lower().split() or [""]
        if word in _NEED_NUMBER or word in ("azim", "elev") and arguments:
            if len(arguments) != 1 or not re.fullmatch("[0-9]+", arguments[0]):
                raise ValueError(f"{word} takes exactly one whole number")
        if word in ("aznudge", "elnudge") and not arguments:
            raise ValueError(f"{word} needs a direction")
        return await self.transport.command(text)

    async def read_az(self):
        return await self._plausible("az", self._sample_az)

    async def read_el(self):
        """The median of three successive samples that agree within 0.5 deg.

        At rest that takes about 0.7 s, because of the 0.2 s of silence before each.
        After sustained serial traffic the first samples are too high, by up to 8 deg
        at 17 deg, and more are taken until three agree.

        From the captures: how far off readings are (elev_load.txt), and that they come
        back within about 0.4 s of `elevwatch`, falling by a factor of e in 0.09 s.
        Assumed: that they fall at least as fast in the silence between `elev`
        commands. Agreement does not depend on the speed, unless it is so slow that
        three samples differ by less than 0.5 deg while still far off.

        While elevation moves, samples do not agree. After eight, about 1.8 s, the
        median of the last three is returned.
        """
        samples = []
        while len(samples) < _EL_SAMPLES:
            samples.append(await self._plausible("el", self._sample_el))
            latest = samples[-3:]
            if len(latest) == 3 and max(latest) - min(latest) <= _EL_AGREEMENT:
                break
        return statistics.median(latest)

    async def read_rf(self):
        return protocol.parse_adc(await self.transport.command("adctest 2", REPLY_TIMEOUT),
                                  channel=2)

    async def _sample_az(self):
        raw = await self.transport.command("adctest 1", REPLY_TIMEOUT)
        return protocol.az_from_counts(4 * protocol.parse_adc(raw, channel=1))

    async def locate(self, axis, expected):
        """Where an axis is, for telling it to stay there.

        A single sample if `expected(value)` or if it agrees with a recent reading, else
        the newer one of two successive samples that agree, wherever they are. A sample
        takes 0.02 s in azimuth, and 0.2 s in elevation because of the silence before it.
        """
        sample = self._sample_az if axis == "az" else self._sample_el
        return await self._plausible(axis, sample, expected)

    async def _sample_el(self):
        raw = await self.transport.command("elev", REPLY_TIMEOUT, EL_SILENCE)
        return protocol.el_from_counts(protocol.parse_elev_count(raw))

    async def _plausible(self, axis, sample, expected=None):
        """A sample the axis can have reached since the last accepted one.

        A digit that changed into another one leaves a valid reply. A sample that
        does not fit, and the first one on a connection, must therefore be confirmed
        by the one after it.
        """
        previous = self._accepted.get(axis)
        if expected and previous and self.transport.now() - previous.ended > _RECENT:
            previous = None
        values = []
        for _ in range(_READ_ATTEMPTS):
            connection = self.transport.connection
            started = self.transport.now()
            value = await sample()
            reading = _Reading(value, started, self.transport.now(), connection)
            values.append(round(value, 2))
            low, high = PHYSICAL_TRAVEL[axis]
            if not low <= value <= high:
                continue
            agrees = False
            if previous and previous.connection == connection:
                # At least the time between the two samples, however long they queued.
                elapsed = reading.ended - previous.started
                agrees = abs(value - previous.value) <= reach(axis, elapsed) + _NOISE[axis]
            if agrees or expected and expected(value):
                self._accepted[axis] = reading
                return value
            previous = reading
        raise ProtocolError(f"{axis} readings that do not agree or are impossible: {values}")

    async def move_az(self, deg):
        """Start a move; returns the destination in whole degrees and in counts."""
        return await self._move("azangle", _whole_degrees(deg, AZ_TRAVEL))

    async def move_el(self, deg):
        """Start a move; returns the destination in whole degrees and in counts."""
        return await self._move("elangle", _whole_degrees(deg, EL_TRAVEL))

    async def _move(self, command, deg):
        raw = await self.transport.command(f"{command} {deg}", REPLY_TIMEOUT)
        angle, count = protocol.parse_dest(raw)
        if angle != deg:
            raise ProtocolError(raw)
        return angle, count

    async def nudge(self, axis, direction):
        """One small, inexact step: axis "az" with "cw" or "ccw", "el" with "up" or "down"."""
        text = _NUDGES.get((axis, direction))
        if not text:
            raise ValueError("nudge takes az with cw or ccw, or el with up or down")
        self._expect_empty(await self.transport.command(text))

    async def read_lnb(self):
        """(volts, tone on), as set; the voltage is not measured."""
        return protocol.parse_lnb(await self.transport.command("lnbh23"))

    async def set_lnb(self, volts, tone):
        """0, 13, 14 or 18 V; the 22 kHz tone only with 13 or 18 V."""
        argument = _LNB.get((volts, tone))
        if argument is None:
            raise ValueError("the LNB supply takes 0, 13, 14 or 18 V, and the tone "
                             "only with 13 or 18 V")
        await self.transport.command(f"lnbh23 {argument}")
        state = await self.read_lnb()
        if state != (volts, tone):
            raise ProtocolError(f"LNB supply reported as {state} after setting {argument}")

    async def tune(self, mhz, sr, std, pol):
        """Tune the receiver. This also sets the LNB supply, and no lock is reported."""
        if any(type(value) is not int or value < 0 for value in (mhz, sr, std, pol)) \
                or not mhz or not sr or std not in _STANDARDS or pol > 3:
            raise ValueError("tune takes whole numbers: MHz, kbit/s, standard 2, 3 or 6, "
                             "polarity 0-3")
        raw = await self.transport.command(f"tune {mhz} {sr} {std} {pol}")
        if f"Tuning freq {mhz} at {sr} " not in raw:
            raise ProtocolError(raw)

    async def blind_scan(self, min_mhz=950, max_mhz=2150, saw_khz=40000,
                         min_sr=1000, max_sr=45000):
        """Yield each channel the receiver finds. Every step can block for 30 s.

        Only one narrower range has been tried on the dish, without a signal.
        """
        try:
            raw = await self.transport.command(
                f"bs {min_mhz} {max_mhz} {saw_khz} {min_sr} {max_sr}")
            if "Usage:" in raw or "Unknown command" in raw:
                raise ProtocolError(raw)
            while True:
                raw = await self.transport.command("bsnc")
                if "No more channels" in raw:
                    break
                if not raw.replace("GO>", "").strip() or "Unknown command" in raw:
                    raise ProtocolError(raw)
                yield Channel(raw)
        except BaseException:
            with contextlib.suppress(TransportError, ProtocolError):
                await self._end_blind_scan()
            raise
        await self._end_blind_scan()

    async def _end_blind_scan(self):
        # Waits behind a running search, and survives the caller being cancelled again.
        ending = asyncio.ensure_future(self.transport.command("bsend"))
        self._ending.add(ending)
        ending.add_done_callback(self._ending.discard)
        await asyncio.shield(ending)

    @staticmethod
    def _expect_empty(raw):
        if not re.fullmatch(r"[\r\n]*GO>[\r\n]*", raw):
            raise ProtocolError(raw)
