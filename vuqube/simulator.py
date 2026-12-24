"""A simulated dish console with the interface of SerialTransport.

Reply texts are copied from docs/dish/captures/, motion follows docs/dish/limits.md.
The RF scene is invented. So are the reply to a found blind scan channel, the empty
replies of commands never sent to the dish, and the azimuth end positions.
"""
import asyncio
import contextlib
import math
import random
import re
import time
from typing import NamedTuple

from .protocol import (az_from_counts, az_to_counts, block_seconds, el_from_counts,
                       el_to_counts, moves_dish, moves_heard, requested_move)
from .transport import ECHO_TIMEOUT, CommandTimeout, LinkDown, check_text

FAULTS = frozenset({"unplug", "stall", "tuner_dead", "no_reply", "lost_character", "stray"})

_END = "\r\n\r\r\nGO>"        # after text that ends in \r\n
_END2 = "\r\r\n\r\r\nGO>"     # after text that ends in \r\r\n
_DURATION = "\r\nPlease specify a duration (in seconds)" + _END2
_UNKNOWN = "\r\nUnknown command, sorry..." + _END2

_HELP = [
    ("help", "Prints this command list"),
    ("ver", "Prints console version number"),
    ("elev", "Raise / lower dish to target elevation"),
    ("elevmt", "Raise / lower dish to target elevation, and maintain"),
    ("elevwatch", "Monitor the reported elevation"),
    ("elangle", "Move to given elevation angle"),
    ("azim", "Rotate dish to target heading"),
    ("azimwatch", "Monitor the reported heading"),
    ("reset", "Reset the system"),
    ("cal", "Calibrate tilt sensor"),
    ("rfwatch", "Monitor reported rf signal strength"),
    ("scan", "Starts or stops a scan for RF at current elevation"),
    ("elnudge", "Nudge the elevation up or down by approx 0.2 deg"),
    ("aznudge", "Nudge the azimuth motor clockwise or counterclockwise by approx 0.2 deg"),
    ("gps", "Store terrestrial location"),
    ("loc", "Move to stored location (0 to 2)"),
    ("azangle", "Move to given azimuth angle"),
    ("ir", "Read from an I2C device+register"),
    ("iw", "Write to an I2C device+register"),
    ("nvramwrite", "Writes and prints NVRAM contents."),
    ("nvramread", "Reads and prints NVRAM contents."),
    ("spitest", "Reads/writes CPLD over SPI, prints results."),
    ("adctest", "Reads a given channel (0,1,2,3) over SPI from MCP3204 ADC, prints results."),
    ("i2cmax", "Reads/writes values to MAX2112 chip."),
    ("tune", "Attempts to tune in a specified transponder/data rate/standard."),
    ("lnbh23", "Debug control over LNBH23 power supply."),
    ("bs", "Exceute blind scan function."),
    ("bsnc", "After bs command, bsnc finds next channel"),
    ("bsend", "End blind scan function."),
    ("dsqdebug", "Show or hide diseqc debug stream"),
    ("lc", "Perform location calculation"),
]

_NVRAM = [
    ("satelliteConfig", "1"),
    ("elevCalibLowAngle", "26.399999"),
    ("elevCalibHighAngle", "44.599998"),
    ("storedLocation[0].azimuth", "11744"),
    ("storedLocation[0].elevation", "879"),
    ("storedLocation[0].data", "0"),
    ("storedLocation[1].azimuth", "11982"),
    ("storedLocation[1].elevation", "862"),
    ("storedLocation[1].data", "1"),
    ("storedLocation[2].azimuth", "8209"),
    ("storedLocation[2].elevation", "1015"),
    ("storedLocation[2].data", "1"),
    ("storedLocation[3].azimuth", "3800"),
    ("storedLocation[3].elevation", "1000"),
    ("storedLocation[3].data", "1"),
    ("locationLat", "1000"),
    ("locationLong", "1000"),
]

_LNB_USAGE = ("\r\nFirst parameter not {0,3,4,8,9,l,h}.\r\n0=Off, 3=13V, 4=14V, 8=18V, "
              "9=19V l=13V with tone, h=18V with tone." + _END)
_LNB_STATES = {"0": (0, False), "3": (13, False), "4": (14, False), "8": (18, False),
               "9": (14, False), "l": (13, True), "h": (18, True)}
_LNB_BY_POLARITY = [(18, False), (13, False), (18, True), (13, True)]
_STANDARDS = {2: "DVB-S", 3: "DVB-S2", 6: "DSS"}


class Peak(NamedTuple):
    """An RF source at a dish angle, `amplitude` in ADC units above the background."""
    az: float
    el: float
    amplitude: float


# The geostationary arc as seen from SITE, for a dish whose heading offset is
# HEADING_OFFSET: longitude in deg east and amplitude of each source.
SITE = (50.0, 10.0)
HEADING_OFFSET = 60.0
SATELLITES = {28.2: 260, 23.5: 180, 19.2: 320, 13.0: 350, 9.0: 200, 4.8: 160, -5.0: 220}


def _on_arc(longitude, amplitude):
    latitude, east = math.radians(SITE[0]), math.radians(longitude - SITE[1])
    central = math.acos(math.cos(latitude) * math.cos(east))
    elevation = math.atan((math.cos(central) - 0.15127) / math.sin(central))
    compass = 180 - math.degrees(math.atan2(math.tan(east), math.sin(latitude)))
    return Peak((compass - HEADING_OFFSET) % 360, math.degrees(elevation), amplitude)


ARC = [_on_arc(longitude, amplitude) for longitude, amplitude in SATELLITES.items()]
PEAK = Peak(230.0, 28.0, 700)  # stands clear of the arc
_BEAM_SIGMA = 1.3  # a beam about 3 deg wide

# deg that elevation stays low under full serial traffic. With constant polling moves
# ended 1.5-2.9 deg low (elev_load.txt), with 0.12 s between readings about 0.6 deg low
# (elev_motion.txt), and the dish crept up once the polling had ended.
_STEERING_ERROR = 2.7


class _Axis:
    """One motor: limited speed and acceleration, slowing down towards its target."""

    STEP = 0.01
    START_DELAY = 0.12  # measured in azimuth, assumed for elevation

    def __init__(self, position, low, high, speed, gain, brake_up, brake_down, creep=None):
        self.position = self._target = position
        self._delay = 0.0
        self.low, self.high = low, high
        self.velocity = 0.0
        self._speed, self._gain = speed, gain
        self._brake_up, self._brake_down = brake_up, brake_down
        self._creep = creep or speed  # speed limit on the last 5 deg

    @property
    def target(self):
        return self._target

    @target.setter
    def target(self, value):
        if not self.moving:
            self._delay = self.START_DELAY
        self._target = value

    @property
    def moving(self):
        error = self.target - self.position
        if self.position == self.high and error > 0 or self.position == self.low and error < 0:
            return False  # pressed against a stop
        return abs(error) > 0.02 or abs(self.velocity) > 0.05

    def advance(self, seconds, error_at=lambda passed: 0.0):
        """`error_at` is how far too high the axis believes itself to be, by the time
        passed. Only an axis on its way steers by it, not one at rest."""
        passed = 0.0
        if self.moving:
            waited = min(self._delay, seconds)
            self._delay -= waited
            seconds -= waited
            passed = waited
        while seconds > 1e-9 and self.moving:
            step = min(self.STEP, seconds)
            seconds -= step
            passed += step
            error = self.target - self.position - error_at(passed)
            limit = self._creep if abs(error) < 5 else self._speed
            wanted = math.copysign(min(limit, self._gain * abs(error)), error)
            upwards = self.velocity > 0 or (self.velocity == 0 and wanted > 0)
            change = (self._brake_up if upwards else self._brake_down) * step
            self.velocity += max(-change, min(change, wanted - self.velocity))
            position = self.position + self.velocity * step
            self.position = max(self.low, min(self.high, position))
            if position != self.position:
                self.velocity = 0.0


def _number(words, index=1):
    """An argument as the firmware is believed to read it: 0 if missing or no number."""
    match = re.match(r"-?\d+", words[index]) if len(words) > index else None
    return int(match[0]) if match else 0


class SimTransport:
    """See Transport. `speed` runs the dish's clock faster than real time.

    `log` lists the lines received, without the CRs that bring the console back.
    `faults` can be changed with set_fault(). Without `steering_error`, serial traffic
    does not make elevation stop too low.
    """

    def __init__(self, speed=1.0, faults=("tuner_dead",), on_console=None,
                 steering_error=True):
        self.connected = False
        self.connection = 0
        self.unrequested_move = None
        self.log = []
        self.faults = set()
        self._speed = speed
        self._steering_error = _STEERING_ERROR if steering_error else 0.0
        self.on_console = on_console
        self._open = False
        self._started = time.monotonic()
        self._lock = asyncio.Lock()
        self._unplugged = asyncio.Event()
        self._random = random.Random(1)
        self._az = _Axis(82.0, 0.0, 360.0, 25, 2.7, 75, 75)
        self._el = _Axis(32.0, 14.7, 45.0, 7.5, 3, 12.8, 31, creep=3.5)
        self._moved_until = 0.0
        self._last_traffic = 0.0
        self._busy_until = 0.0  # when the console takes the next line
        self._losses_left = None
        self._load = 0.0
        self._loaded_at = 0.0
        self._lnb = (18, False)
        self._diseqc_debug = False
        self._channels_left = 0
        for name in faults:
            self.set_fault(name)

    def now(self):
        return (time.monotonic() - self._started) * self._speed

    async def sleep(self, seconds):
        await asyncio.sleep(seconds / self._speed)

    @property
    def position(self):
        """The true (azimuth, elevation) in degrees."""
        self._advance(self.now())
        return self._az.position, self._el.position

    def set_fault(self, name, active=True, times=None):
        """Switch a fault on or off while running.

        `unplug` cuts the link, `stall` the motors, `tuner_dead` the receiver.
        `no_reply`: the console runs one more command and then no longer answers.
        `lost_character`: the last character of a line is lost, `times` times or until
        switched off, so the dish runs the shortened line.
        `stray`: once, at that moment, both motors start for places nobody has asked for,
        and the console says nothing about it.
        """
        if name not in FAULTS:
            raise ValueError(f"unknown fault {name!r}")
        if name == "lost_character":
            self._losses_left = times
        if name == "no_reply" and not active:
            self._busy_until = 0.0
        self._advance(self.now())
        (self.faults.add if active else self.faults.discard)(name)
        if name == "stray" and active:
            self._az.target = self._random.uniform(5, 355)
            self._el.target = self._random.uniform(17, 44)
        self._update_link()

    def _update_link(self):
        connected = self._open and "unplug" not in self.faults
        if connected and not self.connected:
            self.connection += 1
            self._unplugged.clear()
            self._busy_until = 0.0  # the link only counts as up once the console answers
        elif not connected:
            self._unplugged.set()
        self.connected = connected

    async def open(self):
        self._open = True
        self._update_link()

    async def close(self):
        self._open = False
        self._update_link()

    async def command(self, text, timeout=5.0, quiet=0.0):
        check_text(text)
        connection = self.connection
        self._check_link(connection)
        await self._lock.acquire()
        # Once started, a command finishes even if the caller is cancelled.
        task = asyncio.ensure_future(self._run(text, timeout, quiet, connection))
        task.add_done_callback(self._ended)
        return await asyncio.shield(task)

    def _ended(self, task):
        self._lock.release()
        if not task.cancelled():
            task.exception()  # its caller may be gone

    async def finished(self):
        async with self._lock:
            pass

    def _check_link(self, connection):
        if not self.connected or connection != self.connection:
            raise LinkDown("the simulated dish is not connected")

    async def _pass(self, seconds, connection):
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(seconds / self._speed):
                await self._unplugged.wait()
        self._check_link(connection)

    async def _run(self, text, timeout, quiet, connection):
        self._check_link(connection)
        busy = self._busy_until - self.now()
        if busy > 0:  # an earlier reply was abandoned
            await self._pass(min(busy, timeout), connection)
            if busy > timeout:
                raise CommandTimeout("the simulated console is busy")
        silent = self.now() - self._last_traffic
        if silent < quiet:
            await self._pass(quiet - silent, connection)
        # As in SerialTransport: a move cut short is replaced by the full one, once.
        asked = requested_move(text)
        for _ in range(2):
            if not self._loses_character(text):
                return await self._execute(text, timeout, connection)
            await self._pass(ECHO_TIMEOUT, connection)
            retyped = moves_dish(text) and text[-2:-1] == " "  # a single character
            reply = await self._execute(text if retyped else text[:-1], timeout, connection)
            moves, _ = moves_heard(reply)
            if not asked or not moves or moves[-1] == asked:
                raise CommandTimeout("a character was not echoed", reply)
        self.unrequested_move = moves[-1]
        raise CommandTimeout(
            f"the dish runs {moves[-1].command} instead of {asked.command}", reply)

    def _loses_character(self, text):
        if "lost_character" not in self.faults or not text:
            return False
        if self._losses_left is not None:
            self._losses_left -= 1
            if self._losses_left <= 0:
                self.faults.discard("lost_character")
        return True

    async def _execute(self, text, timeout, connection):
        self.log.append(text)
        self._show("tx", text)
        start = self.now()
        self._advance(start)
        reply = self._reply(text, start)
        needed = math.inf if "no_reply" in self.faults else 0.02 + self._duration(text)
        self._busy_until = start + needed
        limit = timeout + block_seconds(text)
        await self._pass(min(needed, limit), connection)
        self._last_traffic = self.now()
        if needed > limit:
            raise CommandTimeout("no prompt from the simulated dish in time")
        if callable(reply):  # samples taken while the command ran
            reply = reply()
        self._add_traffic()
        self._show("rx", reply)
        return reply

    def _show(self, direction, text):
        if self.on_console:
            self.on_console(direction, text)

    def _duration(self, text):
        if "tuner_dead" not in self.faults and text.split()[:1] in (["bsnc"], ["ir"],
                                                                    ["i2cmax"]):
            return 0.5  # the long times are those of failing
        return block_seconds(text)

    # Motion and measurements

    def _advance(self, to):
        start = self._moved_until
        seconds, self._moved_until = to - start, max(to, start)
        if "stall" in self.faults:
            self._az.velocity = self._el.velocity = 0.0
            return
        self._az.advance(seconds)
        self._el.advance(seconds, lambda passed:
                         self._steering_error * self._load_at(start + passed))

    def _load_at(self, time_):
        """How much recent serial traffic still disturbs the elevation reading, 0 to 1."""
        return self._load * math.exp(min(0, self._loaded_at - time_) / 0.09)

    def _add_traffic(self):
        now = self.now()
        self._load, self._loaded_at = min(1, self._load_at(now) + 0.17), now

    def _az_count(self):
        return az_to_counts(self._az.position) + self._random.choice((-1, 0, 0, 1))

    def _el_count(self):
        # Serial traffic raises the reading, most at low elevation.
        disturbance = self._load_at(self._moved_until) * max(10, 160 - 6 * (self._el.position - 17))
        noise = self._random.choice((0, 0, 0, 0, 0, 0, 1, 1, -1, 4))
        return el_to_counts(self._el.position) + noise + int(disturbance)

    def _rf_level(self):
        if self._lnb[0] == 0:
            return self._random.randint(830, 1215)
        az, el = self._az.position, self._el.position
        level = 2140 + 10 * math.sin(az / 9) + 5 * math.cos(el / 4)
        for peak in (PEAK, *ARC):
            across = (az - peak.az) * math.cos(math.radians(el))
            distance = across ** 2 + (el - peak.el) ** 2
            level += peak.amplitude * math.exp(-distance / (2 * _BEAM_SIGMA ** 2))
        return round(level) + self._random.randint(-1, 1)

    def _adc(self, channel):
        if channel == 1:
            return round(self._az_count() / 4)
        if channel == 2:
            return self._rf_level()
        if channel == 0:  # cycles between three levels, two of which follow elevation
            el = self._el.position
            return round(self._random.choice((4072, 1174 + 30 * (el - 17),
                                              2536 - 30 * (el - 17))))
        return 0

    # Replies

    def _reply(self, text, start):
        words = text.split()
        if not words:
            return "\r\r\nGO>"
        handler = getattr(self, "_do_" + words[0], None)
        if handler:
            return handler(words, start)
        if words[0] in dict(_HELP):
            return "\r\n\r\r\nGO>"
        return _UNKNOWN

    def _do_help(self, words, start):
        lines = "".join(f"{name:>21}    {purpose}\r\r\n" for name, purpose in _HELP)
        return "\r\n\r\r\n" + lines + "\r\r\n\r\r\nGO>"

    def _do_ver(self, words, start):
        return ("\r\nFirmware: $Id: perosa.h 648 2013-03-24 15:22:28Z rudrava $\r\r\n"
                "CPLD: 2" + _END2)

    def _do_nvramread(self, words, start):
        lines = "\r\n".join(f"{name:<27} = {value}" for name, value in _NVRAM)
        return "\r\nPrinting current config data from RAM:\r\r\n" + lines + _END

    def _do_adctest(self, words, start):
        channel = _number(words)
        return f"\r\nCh{channel} = {self._adc(channel)}" + _END

    def _do_elev(self, words, start):
        if len(words) == 1:
            return f"\r\nCurrent elevation: {self._el_count():04}" + _END2
        count, current = _number(words), self._el_count()
        self._el.target = el_from_counts(count)
        return f"\r\ntarget: {count:04}    current: {current:04}" + _END2

    def _do_azim(self, words, start):
        current = self._az_count()
        if len(words) == 1:
            degrees = math.ceil(az_from_counts(current))
            return f"\r\nCurrent heading:{current:>11} ({degrees:03} deg.)" + _END2
        count = _number(words)
        self._az.target = az_from_counts(count)
        return f"\r\ntarget:{count:>11}    current:{current:>11}" + _END2

    def _do_elangle(self, words, start):
        degrees = _number(words)
        self._el.target = degrees + self._random.uniform(-0.3, 0.3)
        return self._destination(degrees, round(364.4 + 16.496 * degrees))

    def _do_azangle(self, words, start):
        degrees = _number(words)
        self._az.target = degrees + self._random.uniform(-0.2, 0.2)
        return self._destination(degrees, az_to_counts(degrees))

    @staticmethod
    def _destination(degrees, count):
        return f"\r\nDest Angle:{degrees:>5}    Dest Count:{count:>11}" + _END2

    def _do_elnudge(self, words, start):
        self._el.target = self._el.position + (0.5 if words[1:] == ["up"] else -0.2)
        return "\r\n\r\r\nGO>"

    def _do_aznudge(self, words, start):
        self._az.target = self._az.position + (0.1 if words[1:] == ["cw"] else -0.4)
        return "\r\n\r\r\nGO>"

    def _watch(self, words, start, header, sample):
        """Samples 20 times per second, evaluated once the time has passed."""
        if len(words) == 1:
            return _DURATION

        def reply():
            texts, values = [], []
            for index in range(20 * _number(words)):
                self._advance(start + index / 20)
                text, value = sample()
                texts.append(text)
                values.append(value)
            if not values:
                return "\r\n\r\r\nGO>"
            return "\r\n" + header + "".join(texts) + self._summary(values)
        return reply

    @staticmethod
    def _summary(values):
        mean = sum(values) / len(values)
        spread = math.sqrt(sum((value - mean) ** 2 for value in values) / len(values))
        return (f"\r\r\nAverage: {mean:.2f}, SD: {spread:.2f}, Max: {max(values)}, "
                f"Min: {min(values)}" + _END2)

    def _do_elevwatch(self, words, start):
        def sample():
            count, mark = self._el_count(), "*" if self._el.moving else " "
            return f"\x1b[21D{count:05} [{mark}] {{{el_from_counts(count):.2f} deg}}", count
        return self._watch(words, start, "Current elevation:" + " " * 23, sample)

    def _do_azimwatch(self, words, start):
        def sample():
            count, mark = self._az_count(), "*" if self._az.moving else " "
            degrees = math.ceil(az_from_counts(count))
            return f"\x1b[19D{count:05} [{mark}] {{{degrees:03} deg}}", count
        return self._watch(words, start, "Current azimuth:" + " " * 20, sample)

    def _do_rfwatch(self, words, start):
        if len(words) == 1:
            return _DURATION

        def reply():
            samples = []
            for index in range(20 * _number(words)):
                self._advance(start + index / 20)
                samples.append(f"\x1b[5D{self._rf_level()} ")
            return "\r\nCurrent rfss:" + " " * 11 + "".join(samples) + _END2
        return reply

    def _do_scan(self, words, start):
        if len(words) == 1:
            return ("\r\nPlease specify an action (dump, reset, fine, center or start)"
                    + _END)
        return "\r\n\r\r\nGO>"

    def _do_lnbh23(self, words, start):
        if len(words) == 1:
            volts, tone = self._lnb
            return (f"\r\nLNB output set to {volts} V\r\r\n Tone output is turned "
                    f"{'on' if tone else 'off'}" + _END2)
        if words[1] not in _LNB_STATES:
            return _LNB_USAGE
        self._lnb = _LNB_STATES[words[1]]
        return "\r\n\r\r\nGO>"

    def _do_dsqdebug(self, words, start):
        if len(words) == 1:
            return f"\r\nDiseqc debug is {'on' if self._diseqc_debug else 'off'}" + _END2
        self._diseqc_debug = {"1": True, "off": False}.get(words[1], self._diseqc_debug)
        return "\r\n\r\r\nGO>"

    # Receiver

    def _do_tune(self, words, start):
        mhz, rate, standard, polarity = (_number(words, index) for index in range(1, 5))
        if standard not in _STANDARDS or polarity not in range(4):
            return "\r\nUsage: tune <channel freq in MHz> <SR in kbits/s> " \
                   "<encoding standard> <polarization>" + _END
        self._lnb = _LNB_BY_POLARITY[polarity]
        return (f"\r\nTuning freq {mhz} at {rate} kbits/sec with "
                f"{_STANDARDS[standard]}..." + _END)

    def _do_ir(self, words, start):
        if len(words) == 1:
            return "\r\nPlease specify device <address> and <register>" + _END
        return "\r\nRead failed" + _END

    def _do_i2cmax(self, words, start):
        failed = "I2C read failed\r\n" if "tuner_dead" in self.faults else ""
        texts = {"ndiv": failed + "N-Divider = 0x0000", "fdiv": failed + "F-Divider = 0x0000",
                 "cpwidth": "Charge Pump Width = 0", "cplin": "Charge Pump Linearity = 0"}
        if words[1:2] == ["r"] and words[2:3] and words[2] in texts:
            return "\r\n" + texts[words[2]] + _END
        return ("\r\nFirst paramter is 'r' or 'w'. Next is 'ndiv', 'fdiv', 'cpwidth', "
                "'cplin'. If 'w', third is value (dec)." + _END)

    def _do_bs(self, words, start):
        if len(words) == 1:
            return ("\r\nUsage: bs <MinRF_MHz> <MaxRF_MHz> <SawBW_kHz> <MinSR_BaudKSPS> "
                    "<MaxSR_BaudKSPS>" + _END)
        self._channels_left = 0 if "tuner_dead" in self.faults else 2
        return "\r\n++Set_LPF() limiting frequency to 40MHz" + _END2

    def _do_bsnc(self, words, start):
        if self._channels_left:
            self._channels_left -= 1
            return "\r\n\r\nSimulated channel, real format unknown" + _END
        return "\r\n\r\nNo more channels" + _END

    def _do_bsend(self, words, start):
        self._channels_left = 0
        return "\r\n\r\r\nGO>"
