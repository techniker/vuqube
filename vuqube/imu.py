"""The attitude and position sensor on the dish: an Xsens MTi-G-710 or MTi-G.

`Imu` finds the sensor's serial port, reads it in a thread and offers the latest
values. It only ever measures; nothing here moves the dish. See docs/imu.md.
"""
import asyncio
import contextlib
import dataclasses
import datetime
import logging
import math
import os
import struct
import threading
import time

import serial
from serial.tools import list_ports

from .transport import find_port

log = logging.getLogger(__name__)

RATE_HZ = 10

_SILENT_S = 2.0        # without a sample for this long the values are gone
_REOPEN_S = 10.0       # and after this long the port is opened again
_GNSS_AGE_S = 5.0
_RETRY_S = 3.0
_BAUDS = (115200, 230400, 460800, 921600, 57600)
_MAX_PAYLOAD = 2048    # longest that the devices send is about 300 bytes

_XSENS_VID = 0x2639
_FTDI_VID, _FTDI_PIDS = 0x0403, range(0xD388, 0xD390)  # Xsens' own numbers at FTDI
_DISH_ID = (0x04D8, 0x000A)

# Message numbers; a reply has the number of its request plus one.
_REQ_DEVICE_ID, _REQ_PRODUCT, _REQ_FIRMWARE = 0x00, 0x1C, 0x12
_GOTO_CONFIG, _GOTO_MEASUREMENT = 0x30, 0x10
_SCENARIO, _ERROR = 0x64, 0x42
_OUTPUT_CONFIGURATION = 0xC0                                       # Mark IV
_PERIOD, _SKIP, _MODE, _SETTINGS = 0x04, 0xD4, 0xD0, 0xD2          # Mark III
_REQ_GPS_STATUS, _GPS_STATUS = 0xA6, 0xA7
_MTDATA, _MTDATA2 = 0x32, 0x36

_PROFILES = {1: "General", 2: "GeneralNoBaro", 3: "GeneralMag", 4: "Automotive",
             9: "HighPerformanceEDR"}
_SYSTEMS = {0: "GPS", 1: "SBAS", 2: "Galileo", 3: "BeiDou", 4: "IMES", 5: "QZSS",
            6: "GLONASS"}


@dataclasses.dataclass(frozen=True, slots=True)
class ImuSample:
    """One set of values; a field the sensor did not send is None.

    Box axes are as printed on the sensor: x forward, y left, z up. A box at rest reads
    about +9.8 m/s2 on the axis that points up.
    """
    ts: float                      # time of day, s
    # deg clockwise from MAGNETIC north, 0-360, of box x. Worked out from `mag` and `acc`,
    # so it holds while the box is at rest; see docs/imu.md for why not from the filter.
    heading: float | None = None
    pitch: float | None = None     # deg, box x above the horizon is positive
    roll: float | None = None      # deg, right side down is positive
    acc: tuple | None = None       # m/s2, box axes
    gyr: tuple | None = None       # deg/s, box axes
    mag: tuple | None = None       # box axes, about 1 in an undisturbed field
    filter_valid: bool | None = None
    temperature: float | None = None  # deg C
    pressure: float | None = None     # hPa
    # The filter's own heading, deg clockwise. From the MTi-G-710 it turns from magnetic
    # to true north at some time after the first GNSS fix. For display only.
    filter_heading: float | None = None


@dataclasses.dataclass(frozen=True, slots=True)
class GnssFix:
    ts: float
    fix: str = "none"              # "none", "2d" or "3d"
    lat: float | None = None       # deg, north positive
    lon: float | None = None       # deg, east positive
    alt: float | None = None       # m above the ellipsoid
    sats: int | None = None        # used in the fix
    hacc: float | None = None      # m
    vacc: float | None = None      # m
    speed: float | None = None     # m/s over ground
    utc: str | None = None         # ISO 8601, once the receiver knows the time
    satellites: tuple = ()         # dicts: system, id, cn0 (dBHz), used


def level(acc):
    """(pitch, roll) in deg of a box at rest, from its accelerometer."""
    x, y, z = acc
    return math.degrees(math.atan2(x, math.hypot(y, z))), math.degrees(math.atan2(y, z))


def magnetic_heading(mag, acc):
    """Where box x points, in deg clockwise from magnetic north, for a box at rest.

    None if the field or gravity is missing, or x or the field is vertical.
    """
    size = math.hypot(*acc)
    if not size:
        return None
    ux, uy, uz = (value / size for value in acc)  # up
    mx, my, mz = mag
    north = mx - (mx * ux + my * uy + mz * uz) * ux
    east = my * uz - mz * uy
    if math.hypot(north, east) < 1e-6:
        return None
    return math.degrees(math.atan2(east, north)) % 360


# The messages of the sensor

def frame(mid, data=b""):
    """A message with preamble, length and checksum."""
    length = bytes([len(data)]) if len(data) < 255 else b"\xff" + struct.pack("!H", len(data))
    body = b"\xff" + bytes([mid]) + length + data
    return b"\xfa" + body + bytes([-sum(body) & 0xFF])


class Framer:
    """Finds messages in a stream that may be cut, garbled or joined in the middle."""

    def __init__(self):
        self._buffer = bytearray()

    def feed(self, data):
        """The (number, payload) of each message that is complete with `data`."""
        buffer = self._buffer
        buffer += data
        found, at = [], 0
        while True:
            at = buffer.find(b"\xfa\xff", at)
            if at < 0:
                at = len(buffer) - buffer.endswith(b"\xfa")
                break
            if len(buffer) < at + 5:
                break
            start, size = at + 4, buffer[at + 3]
            if size == 255:
                if len(buffer) < at + 7:
                    break
                start, size = at + 6, buffer[at + 4] << 8 | buffer[at + 5]
            end = start + size
            if size > _MAX_PAYLOAD:
                at += 1
            elif len(buffer) <= end:
                break
            elif sum(buffer[at + 1:end + 1]) & 0xFF:
                at += 1  # the next preamble may lie inside this false message
            else:
                found.append((buffer[at + 2], bytes(buffer[start:end])))
                at = end + 1
        del buffer[:at]
        return found


_F3 = struct.Struct("!3f")
_PVT = struct.Struct("!IHBBBBBBIiBBBBiiiiIIiiiiiIIiHHHHHHH")
_RAW_GPS = struct.Struct("!HBIiiiiiiIIIB")


def _reals(xdi, data):
    """The numbers of an MTData2 field in the format its identifier names."""
    kind = xdi & 3
    if kind == 0:
        return struct.unpack(f"!{len(data) // 4}f", data)
    if kind == 3:
        return struct.unpack(f"!{len(data) // 8}d", data)
    if kind == 1:
        return tuple(value / 2 ** 20 for value in struct.unpack(f"!{len(data) // 4}i", data))
    return tuple(whole + part / 2 ** 32 for part, whole in struct.iter_unpack("!Ih", data))


def _finite(values):
    return tuple(values) if len(values) == 3 and all(map(math.isfinite, values)) else None


def _motion(values, euler, acc, gyr, mag):
    """Fill the fields for a sample. The angles come as north-west-up Euler angles, in
    which a positive pitch is nose down and yaw counts counterclockwise. While the filter
    is not valid, as after its start, the accelerometer gives pitch and roll."""
    acc, gyr, mag, euler = (part and _finite(part) for part in (acc, gyr, mag, euler))
    if euler and values.get("filter_valid", True):
        values.update(roll=euler[0], pitch=-euler[1], filter_heading=-euler[2] % 360)
    elif acc:
        values["pitch"], values["roll"] = level(acc)
    if acc:
        values["acc"] = acc
    if gyr:
        values["gyr"] = tuple(map(math.degrees, gyr))
    if mag:
        values["mag"] = mag
        if acc:
            values["heading"] = magnetic_heading(mag, acc)


def parse_mtdata2(payload):
    """What an MTData2 message holds: (sample fields, GNSS fields).

    Unknown fields are skipped, and so is all that follows one that is cut short.
    """
    sample, gnss, vectors = {}, {}, {}
    at, end = 0, len(payload)
    while at + 3 <= end:
        xdi, size = payload[at] << 8 | payload[at + 1], payload[at + 2]
        data = payload[at + 3:at + 3 + size]
        at += 3 + size
        if len(data) < size:
            break
        kind = xdi & 0xFFF0
        try:
            if kind in (0x4020, 0x8020, 0xC020):
                vectors[kind] = _reals(xdi, data)
            elif kind == 0x2030:
                if xdi & 0xC == 0x8:  # any other frame than the one asked for misleads
                    vectors[kind] = _reals(xdi, data)
            elif kind == 0xE020:
                sample["filter_valid"] = bool(data[3] & 2)
            elif kind == 0x3010:
                sample["pressure"] = struct.unpack("!I", data)[0] / 100
            elif kind == 0x0810:
                sample["temperature"] = _reals(xdi, data)[0]
            elif kind == 0x7010:
                gnss.update(_parse_pvt(data))
            elif kind == 0x7020:
                gnss["satellites"] = tuple(
                    {"system": _SYSTEMS.get(system, str(system)), "id": number, "cn0": cn0,
                     "used": bool(flags & 8)}
                    for system, number, cn0, flags in struct.iter_unpack(
                        "!4B", data[8:8 + 4 * data[4]]))
        except (struct.error, IndexError):
            continue
    if vectors:
        _motion(sample, *map(vectors.get, (0x2030, 0x4020, 0x8020, 0xC020)))
    return sample, gnss


def _parse_pvt(data):
    f = _PVT.unpack_from(data)
    # Dead reckoning and time only are no fix; neither is one outside the accuracy masks.
    fix = {2: "2d", 3: "3d", 4: "3d"}.get(f[10], "none") if f[11] & 1 else "none"
    values = {"fix": fix, "sats": f[12], "lat": None, "lon": None, "alt": None, "hacc": None,
              "vacc": None, "speed": None, "utc": _utc(*f[1:7]) if f[7] & 3 == 3 else None}
    if fix != "none":
        values.update(lon=f[14] * 1e-7, lat=f[15] * 1e-7, alt=f[16] / 1000, hacc=f[18] / 1000,
                      vacc=f[19] / 1000, speed=f[23] / 1000)
    return values


def _utc(*parts):
    with contextlib.suppress(ValueError):  # such as a leap second
        return datetime.datetime(*parts).isoformat() + "Z"
    return None


# What the MTi-G is asked for: raw GPS, status, orientation, calibrated values and the
# temperature; Euler angles, north-west-up, with UTC.
_LEGACY_MODE = 0x1000 | 0x0800 | 0x0004 | 0x0002 | 0x0001
_LEGACY_SETTINGS = 0x00000004 | 0x00000002
_LEGACY = struct.Struct("!f9f3fB")
_LEGACY_LENGTH = _RAW_GPS.size + _LEGACY.size + 12


def parse_mtdata(payload):
    """The same for an MTData message of an MTi-G with the output that is set here."""
    if len(payload) != _LEGACY_LENGTH:
        return {}, {}
    pressure, _, _, lat, lon, alt, north, east, _, hacc, vacc, _, _ = \
        _RAW_GPS.unpack_from(payload)
    temperature, *numbers, status = _LEGACY.unpack_from(payload, _RAW_GPS.size)
    sample = {"filter_valid": bool(status & 2), "temperature": temperature}
    if pressure:
        sample["pressure"] = pressure * 2 / 100
    _motion(sample, numbers[9:12], numbers[0:3], numbers[3:6], numbers[6:9])
    _, *utc, flags = struct.unpack("!IHBBBBBB", payload[-12:])
    gnss = {"fix": "3d" if status & 4 else "none", "utc": _utc(*utc) if flags & 4 else None,
            "lat": None, "lon": None, "alt": None, "hacc": None, "vacc": None, "speed": None}
    if status & 4:
        gnss.update(lat=lat * 1e-7, lon=lon * 1e-7, alt=alt / 1000, hacc=hacc / 1000,
                    vacc=vacc / 1000, speed=math.hypot(north, east) / 100)
    return sample, gnss


def parse_gps_status(payload):
    """The satellites of an MTi-G's GPSStatus message."""
    satellites = []
    for at in range(1, min(len(payload) - 4, 5 * payload[0] + 1) if payload else 0, 5):
        _, number, flags, _, cn0 = struct.unpack_from("!BBBbb", payload, at)
        if number:
            satellites.append({"system": "SBAS" if number >= 120 else "GPS", "id": number,
                               "cn0": max(cn0, 0), "used": bool(flags & 1)})
    return {"satellites": tuple(satellites), "sats": sum(s["used"] for s in satellites)}


# identifier, rate; the device may choose a higher one. 0xFFFF: with every message
_OUTPUT = ((0xE020, 0xFFFF), (0x2038, RATE_HZ), (0x4020, RATE_HZ), (0x8020, RATE_HZ),
           (0xC020, RATE_HZ), (0x3010, 1), (0x0810, 1), (0x7010, 1), (0x7020, 1))


def _output_matches(current):
    """Whether a device's output configuration is the wanted one, so that its memory
    need not be written again."""
    pairs = dict(struct.iter_unpack("!HH", current[:len(current) // 4 * 4]))
    return pairs.keys() == dict(_OUTPUT).keys() and all(
        pairs[key] == rate for key, rate in _OUTPUT if rate == RATE_HZ)


# The port

class _Lost(Exception):
    """The sensor cannot be used at the moment; the text tells why."""


def choose_port(config, ports):
    """(device, is native USB) of the sensor among `ports`, as list_ports.comports()
    gives them, or (None, reason). Never the port of the dish."""
    wanted = config.get("imu.port")
    if wanted:
        real = os.path.realpath(wanted)
        dish = config.get("serial.port")
        if real in (os.path.realpath(dish), os.path.realpath(find_port(dish))):
            return None, "imu.port is the port of the dish"
        for port in ports:
            if os.path.realpath(port.device) == real:
                if (port.vid, port.pid) == _DISH_ID:
                    return None, "imu.port is the port of the dish"
                return wanted, port.vid == _XSENS_VID
        return None, "imu.port is not there"
    found = [port for port in ports if port.vid == _XSENS_VID
             or port.vid == _FTDI_VID and port.pid in _FTDI_PIDS]
    if len(found) > 1:
        return None, "more than one sensor is plugged in: set imu.port"
    if not found:
        return None, None
    return found[0].device, found[0].vid == _XSENS_VID


def _open(port, baud):
    return serial.Serial(port, baud, timeout=0.2, write_timeout=1, exclusive=True)


class Imu:
    """`sample` and `gnss` are the latest values, None once they are too old.

    `info` has model, firmware, port, link ("off", "searching", "up", "silent"), error,
    and profile, the filter profile that is active in the device. All three are replaced,
    never changed, and only on the event loop.
    """

    def __init__(self, config, clock=time.time, *, ports=list_ports.comports,
                 open_port=_open):
        self._config = config
        self._clock = clock
        self._list_ports = ports
        self._open_port = open_port
        self.sample = None
        self.gnss = None
        self.info = {"model": None, "firmware": None, "profile": None, "port": None,
                     "link": "off", "error": None}
        self._queues = set()
        self._loop = None
        self._thread = None
        self._closing = threading.Event()
        self._wake = threading.Event()

    async def start(self):
        self._loop = asyncio.get_running_loop()
        self._closing.clear()
        self._thread = threading.Thread(target=self._run, name="imu", daemon=True)
        self._thread.start()

    async def close(self):
        """Stop reading and end all subscriptions. The sensor is left measuring."""
        self._closing.set()
        self._wake.set()
        if self._thread:
            await asyncio.to_thread(self._thread.join, 5)
            self._thread = None
        self._set_info(link="off")
        self._publish(sample=None, gnss=None)
        for queue in self._queues:
            self._offer(queue, None)

    def configure(self, config):
        """Apply a changed configuration; call it on the event loop."""
        self._config = config
        self._wake.set()

    async def subscribe(self):
        """Yield new samples, at most 10 a second; ends with close().

        A slow reader misses samples and gets the latest.
        """
        queue = asyncio.Queue(1)
        self._queues.add(queue)
        try:
            while (sample := await queue.get()) is not None:
                yield sample
        finally:
            self._queues.discard(queue)

    @staticmethod
    def _offer(queue, item):
        if queue.full():
            queue.get_nowait()
        queue.put_nowait(item)

    def _publish(self, **values):
        for name, value in values.items():
            setattr(self, name, value)
        if values.get("sample"):
            for queue in self._queues:
                self._offer(queue, values["sample"])

    def _set_info(self, **values):
        self.info = {**self.info, **values}

    # Everything below runs in the reader thread.

    def _tell(self, call, **values):
        with contextlib.suppress(RuntimeError):  # the loop has been closed
            self._loop.call_soon_threadsafe(lambda: call(**values))

    def _wanted(self):
        get = self._config.get
        return get("imu.enabled"), get("imu.port"), get("serial.port")

    def _run(self):
        reason = None
        while not self._closing.is_set():
            self._wake.clear()
            wanted = self._wanted()
            error = None
            if wanted[0]:
                try:
                    self._use(wanted)
                except (_Lost, OSError, ValueError) as problem:  # SerialException too
                    error = str(problem) or None
                except Exception as problem:  # the sensor must not end the service
                    log.exception("reading the IMU failed")
                    error = f"internal error: {type(problem).__name__}"
            if error and error != reason:
                log.warning("IMU: %s", error)
            reason = error
            self._tell(self._publish, sample=None, gnss=None)
            self._tell(self._set_info, link="searching" if wanted[0] else "off", port=None,
                       error=error)
            self._wake.wait(_RETRY_S if wanted[0] else None)

    def _use(self, wanted):
        """Find, set up and read the sensor until it is lost or the settings change."""
        port, detail = choose_port(self._config, self._list_ports())
        if port is None:
            raise _Lost(detail or "")
        link = self._connect(port, (_BAUDS[0],) if detail else _BAUDS)
        try:
            legacy = self._set_up(link)
            self._tell(self._set_info, port=port, link="up", error=None)
            log.info("IMU found on %s", port)
            self._read(link, wanted, legacy)
        finally:
            with contextlib.suppress(OSError):
                link.port.close()

    def _connect(self, port, bauds):
        """Open the port at the speed the sensor uses: listen first, then ask."""
        for ask in (False, True):
            for baud in bauds:
                if self._closing.is_set():
                    raise _Lost
                link = _Link(self._open_port(port, baud))
                try:
                    if link.request(_GOTO_CONFIG, wait=0.5) is not None if ask \
                            else link.receive(0.4):
                        return link
                except BaseException:
                    link.port.close()
                    raise
                link.port.close()
        raise _Lost(f"the device on {port} does not answer")

    def _set_up(self, link):
        """Read what the sensor is and have it send what is needed; True for an MTi-G."""
        for _ in range(4):
            if link.request(_GOTO_CONFIG, wait=0.5) is not None:
                break
        else:
            raise _Lost("the sensor sends data but does not take commands")
        product = (link.request(_REQ_PRODUCT) or b"").decode("ascii", "replace").strip("\0 \r\n")
        firmware = link.request(_REQ_FIRMWARE) or b""
        # A Mark IV product name has the model number between dashes: MTi-G-710-2A8G4,
        # MTi-300-2A8G4, but MTi-G-28A53G35.
        legacy = not any(part.isdigit() for part in product.split("-"))
        profile = link.request(_SCENARIO)
        name = None
        if profile and len(profile) >= 2:
            name = str(profile[1]) if legacy else _PROFILES.get(profile[1], str(profile[1]))
        self._tell(self._set_info, model=product or None, profile=name,
                   firmware=".".join(map(str, firmware[:3])) or None)
        if legacy:
            self._set_up_legacy(link)
        else:
            self._set_up_output(link)
        if link.request(_GOTO_MEASUREMENT) is None:
            raise _Lost("the sensor does not start to measure")
        return legacy

    @staticmethod
    def _set_up_output(link):
        if _output_matches(link.request(_OUTPUT_CONFIGURATION) or b""):
            return
        # Firmware without the satellite list rejects the whole set.
        for output in _OUTPUT, _OUTPUT[:-1]:
            data = b"".join(struct.pack("!HH", *pair) for pair in output)
            if link.request(_OUTPUT_CONFIGURATION, data) is not None:
                return
        raise _Lost("the sensor rejects the output that is needed")

    @staticmethod
    def _set_up_legacy(link):
        # 115200 / 1152 = 100 Hz inside, of which every tenth is sent
        for mid, data in ((_MODE, struct.pack("!H", _LEGACY_MODE)),
                          (_SETTINGS, struct.pack("!I", _LEGACY_SETTINGS)),
                          (_PERIOD, struct.pack("!H", 1152)),
                          (_SKIP, struct.pack("!H", 100 // RATE_HZ - 1))):
            if link.request(mid) != data and link.request(mid, data) is None:
                raise _Lost("the sensor rejects the output that is needed")

    def _read(self, link, wanted, legacy):
        now = time.monotonic()
        heard = polled = due = gnss_at = now
        silent = False
        slow, gnss = {}, {}
        while not self._closing.is_set() and self._wanted() == wanted:
            messages = link.receive(0.5)
            now = time.monotonic()
            if legacy and now - polled >= 1:
                polled = now
                link.port.write(frame(_REQ_GPS_STATUS))
            for mid, payload in messages:
                if mid == _GPS_STATUS:
                    gnss.update(parse_gps_status(payload))
                    continue
                if mid not in (_MTDATA, _MTDATA2):
                    continue
                values, position = (parse_mtdata if mid == _MTDATA else parse_mtdata2)(payload)
                if position:
                    gnss.update(position)
                    # The MTi-G repeats its position with every sample.
                    if "fix" in position and now - gnss_at >= (0.9 if legacy else 0):
                        gnss_at = now
                        self._tell(self._publish, gnss=GnssFix(ts=self._clock(), **gnss))
                if "acc" not in values:
                    slow.update(values)
                    continue
                heard = now
                if silent:
                    silent = False
                    self._tell(self._set_info, link="up", error=None)
                slow.update((name, values[name]) for name in ("temperature", "pressure")
                            if name in values)
                if now < due - 0.5 / RATE_HZ:
                    continue
                due = max(due + 1 / RATE_HZ, now)
                sample = ImuSample(ts=self._clock(), **{**slow, **values})
                self._tell(self._publish, sample=sample)
            if gnss and now - gnss_at > _GNSS_AGE_S:
                gnss = {}
                self._tell(self._publish, gnss=None)
            if now - heard > _SILENT_S and not silent:
                silent = True
                self._tell(self._publish, sample=None)
                self._tell(self._set_info, link="silent", error="the sensor sends nothing")
            if now - heard > _REOPEN_S:
                raise _Lost("the sensor has stopped sending")


class _Link:
    """An open port and the messages that arrive on it."""

    def __init__(self, port):
        self.port = port
        self._framer = Framer()

    def receive(self, wait):
        """The messages that arrive within `wait` seconds; returns with the first ones."""
        end = time.monotonic() + wait
        while True:
            data = self.port.read(1)
            if data:
                time.sleep(0.02)  # let the rest arrive instead of waking for each piece
                messages = self._framer.feed(data + self.port.read(self.port.in_waiting))
                if messages:
                    return messages
            if time.monotonic() >= end:
                return []

    def request(self, mid, data=b"", wait=1.0):
        """Send a message; the payload of the answer, or None if refused or unanswered."""
        self.port.write(frame(mid, data))
        end = time.monotonic() + wait
        while (left := end - time.monotonic()) > 0:
            for answer, payload in self.receive(left):
                if answer == mid + 1:
                    return payload
                if answer == _ERROR:
                    return None
        return None
