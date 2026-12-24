import asyncio
import datetime
import math
import struct
import time
from types import SimpleNamespace

import pytest

from vuqube import imu as module
from vuqube.config import Config
from vuqube.declination import declination
from vuqube.imu import Framer, Imu, choose_port, frame, parse_mtdata, parse_mtdata2
from vuqube.imu_sim import SimulatedImu


def packet(xdi, layout, *values):
    data = struct.pack("!" + layout, *values)
    return struct.pack("!HB", xdi, len(data)) + data


def pvt(flags=1, valid=7):
    return packet(0x7010, "IHBBBBBBIiBBBBiiiiIIiiiiiIIiHHHHHHH", 1000, 2026, 12, 22, 9, 30,
                  15, valid, 0, 0, 3, flags, 9, 0, 87654321, 501234567, 412500, 365000, 2500,
                  3100, 0, 0, 0, 120, -4500000, 0, 0, 0, *[0] * 7)


# Lying flat with its x axis to the magnetic east: north is on its left, y.
INERTIAL = (packet(0xE020, "I", 7) + packet(0x2038, "3f", 1.5, -2.25, -93)
            + packet(0x4020, "3f", 0, 0, 9.81) + packet(0x8020, "3f", 0, 0, math.pi / 2)
            + packet(0xC020, "3f", 0, 0.4, -0.9))


async def until(condition, seconds=5):
    async with asyncio.timeout(seconds):
        while not condition():
            await asyncio.sleep(0.01)


def test_messages_are_found_in_a_damaged_stream():
    good = [(0x36, INERTIAL), (0x36, bytes(300)), (0x31, b"")]
    damaged = bytearray(frame(0x36, INERTIAL))
    damaged[20] ^= 1
    stream = (b"\x00\xfa\xff" + frame(*good[0]) + frame(0x36, INERTIAL)[:30] + bytes(damaged)
              + frame(*good[1]) + b"\xfa" + frame(*good[2]))
    for size in (1, 7, len(stream)):
        framer, found = Framer(), []
        for at in range(0, len(stream), size):
            found += framer.feed(stream[at:at + size])
        assert found == good


def test_mtdata2_is_converted_to_the_units_and_signs_of_a_sample():
    sample, gnss = parse_mtdata2(packet(0x1234, "3B", 1, 2, 3) + INERTIAL + pvt()
                                 + packet(0x7020, "IBBBB8B", 0, 2, 0, 0, 0,
                                          0, 5, 44, 0x0F, 6, 12, 20, 0x04)
                                 + packet(0x3010, "I", 95461))
    assert (sample["pitch"], sample["roll"], sample["filter_heading"]) == (2.25, 1.5, 93)
    assert sample["heading"] == pytest.approx(90)
    assert sample["gyr"] == pytest.approx((0, 0, 90))
    assert sample["filter_valid"] and sample["pressure"] == 954.61
    assert (gnss["fix"], gnss["sats"], gnss["utc"]) == ("3d", 9, "2026-12-22T09:30:15Z")
    assert (gnss["lat"], gnss["lon"], gnss["alt"]) == pytest.approx((50.1234567, 8.7654321, 412.5))
    assert (gnss["hacc"], gnss["speed"]) == (2.5, 0.12)
    assert gnss["satellites"] == ({"system": "GPS", "id": 5, "cn0": 44, "used": True},
                                  {"system": "GLONASS", "id": 12, "cn0": 20, "used": False})
    assert parse_mtdata2(pvt(flags=0))[1]["lat"] is None  # outside the accuracy masks
    assert parse_mtdata2(INERTIAL[:-3])[0].get("mag") is None  # cut short


def legacy_payload():
    return (struct.pack("!HBIiiiiiiIIIB", 48000, 1, 0, 501234567, 87654321, 412500, 30, 40, 0,
                        2500, 3100, 0, 1)
            + struct.pack("!f3f3f3f3fB", 24.5, 0, 0, 9.81, 0, 0, 0.1, 0, 0.4, -0.9,
                          1.5, -2.25, -93, 7)
            + struct.pack("!IHBBBBBB", 0, 2026, 12, 22, 9, 30, 15, 7))


def test_legacy_mtdata():
    sample, gnss = parse_mtdata(legacy_payload())
    assert (sample["pitch"], sample["roll"], sample["temperature"]) == (2.25, 1.5, 24.5)
    assert sample["heading"] == pytest.approx(90) and sample["pressure"] == 960
    assert gnss["fix"] == "3d" and gnss["speed"] == 0.5
    assert gnss["lat"] == pytest.approx(50.1234567) and gnss["utc"] == "2026-12-22T09:30:15Z"
    assert parse_mtdata(legacy_payload()[:-1]) == ({}, {})


def port(device, vid, pid):
    return SimpleNamespace(device=device, vid=vid, pid=pid)


def test_the_port_is_chosen_by_its_usb_numbers_and_is_never_the_dish():
    dish, xsens = port("/dev/ttyACM0", 0x04D8, 0x000A), port("/dev/ttyUSB0", 0x2639, 0x0017)
    ftdi, other = port("/dev/ttyUSB1", 0x0403, 0xD38B), port("/dev/ttyUSB2", 0x0403, 0x6001)
    config = Config()
    assert choose_port(config, [dish, other]) == (None, None)
    assert choose_port(config, [dish, other, xsens]) == ("/dev/ttyUSB0", True)
    assert choose_port(config, [dish, ftdi]) == ("/dev/ttyUSB1", False)
    assert choose_port(config, [xsens, ftdi])[0] is None
    for name in ("/dev/ttyACM0", "/dev/../dev/ttyACM0"):
        assert choose_port(config.update({"imu.port": name}), [dish])[0] is None
    moved = config.update({"imu.port": "/dev/ttyACM1"})
    assert choose_port(moved, [port("/dev/ttyACM1", 0x04D8, 0x000A)])[0] is None
    assert choose_port(config.update({"imu.port": "/dev/ttyUSB2"}), [other, xsens]) == \
        ("/dev/ttyUSB2", False)


class Device:
    """A scripted sensor that measures from the start and speaks at one speed."""

    def __init__(self, product=b"MTi-G-710-2A8G4", baud=115200):
        self.product, self.baud = product, baud
        self.legacy = b"710" not in product
        self.settings = {}
        self.written = []       # settings that were stored
        self.measuring = True
        self.mute = self.gone = False
        self.opened = 0

    def open(self, _port, baud):
        if self.gone:
            raise OSError("no such port")
        self.opened += 1
        return Port(self, baud)

    def answer(self, mid, data):
        if mid == 0x30:
            self.measuring = False
        elif self.measuring and mid != 0xA6:
            return b""  # as the MTi-G-710 does
        elif mid == 0x10:
            self.measuring = True
        replies = {0x1C: self.product, 0x12: b"\x01\x0a\x00", 0x64: b"\x00\x03",
                   0xA6: b"\x01" + struct.pack("!BBBbb", 0, 14, 1, 7, 41)}
        if mid in (0xC0, 0xD0, 0xD2, 0x04, 0xD4):
            if data:
                self.settings[mid] = data
                self.written.append(mid)
            return frame(mid + 1, self.settings.get(mid, b""))
        return frame(mid + 1, replies.get(mid, b""))


class Port:
    def __init__(self, device, baud):
        self._device, self._right = device, baud == device.baud
        self._buffer, self._framer = bytearray(), Framer()
        self._next = time.monotonic()

    def write(self, data):
        if self._right and not self._device.mute:
            for mid, payload in self._framer.feed(data):
                self._buffer += self._device.answer(mid, payload)

    @property
    def in_waiting(self):
        device = self._device
        if device.gone:
            raise OSError("unplugged")
        if self._right and device.measuring and not device.mute \
                and time.monotonic() >= self._next:
            self._next = time.monotonic() + 0.02
            self._buffer += frame(0x32, legacy_payload()) if device.legacy \
                else frame(0x36, INERTIAL) + frame(0x36, pvt())
        return len(self._buffer)

    def read(self, size):
        if not self.in_waiting:
            time.sleep(0.01)
        data = bytes(self._buffer[:size])
        del self._buffer[:size]
        return data

    def close(self):
        pass


@pytest.fixture
def quick(monkeypatch):
    for name, value in (("_SILENT_S", 0.2), ("_REOPEN_S", 2.0), ("_RETRY_S", 0.05)):
        monkeypatch.setattr(module, name, value)


def sensor(device):
    return Imu(Config(), ports=lambda: [port("/dev/ttyUSB0", 0x0403, 0xD38B)],
               open_port=device.open)


def test_the_sensor_is_set_up_once_and_read_at_10_hz(quick):
    async def run():
        device = Device()
        imu = sensor(device)
        await imu.start()
        samples = []
        async with asyncio.timeout(10):
            async for sample in imu.subscribe():
                samples.append(sample)
                if len(samples) == 11:
                    break
        assert samples[-1].heading == pytest.approx(90)
        assert samples[-1].ts - samples[0].ts > 0.8  # the device sends 50 Hz
        await until(lambda: imu.gnss)
        assert imu.gnss.fix == "3d"
        assert imu.info == {"model": "MTi-G-710-2A8G4", "firmware": "1.10.0", "error": None,
                            "profile": "GeneralMag", "port": "/dev/ttyUSB0", "link": "up"}
        reader = asyncio.create_task(anext(imu.subscribe(), "ended"))
        await imu.close()
        assert imu.sample is None and imu.info["link"] == "off" and device.measuring
        await reader
        again = sensor(device)
        await again.start()
        await until(lambda: again.sample)
        await again.close()
        assert device.written == [0xC0]
    asyncio.run(run())


def test_silence_and_reconnection(quick):
    async def run():
        device = Device(b"MTi-G-28A53G35", baud=230400)
        imu = sensor(device)
        await imu.start()
        await until(lambda: imu.sample and imu.gnss and imu.gnss.satellites, 10)
        assert imu.gnss.satellites[0]["cn0"] == 41
        device.mute = True
        await until(lambda: imu.info["link"] == "silent")
        assert imu.sample is None
        device.mute = False
        await until(lambda: imu.sample)
        device.gone = True
        await until(lambda: imu.info["link"] == "searching" and imu.info["error"])
        assert imu.sample is None and imu.gnss is None
        opened, device.gone = device.opened, False
        await until(lambda: imu.sample, 10)
        assert device.opened > opened
        imu.configure(Config().update({"imu.enabled": False}))
        await until(lambda: imu.info["link"] == "off" and imu.sample is None)
        await imu.close()
    asyncio.run(run())


def test_without_a_sensor_the_search_goes_on_quietly(quick):
    async def run():
        imu = Imu(Config(), ports=lambda: [])
        await imu.start()
        await until(lambda: imu.info["link"] == "searching")
        assert imu.info["error"] is None and imu.sample is None
        await imu.close()
    asyncio.run(run())


def test_declination_matches_the_published_test_values():
    # From WMM2025_TestValues.txt: year, km, latitude, longitude, declination
    for year, alt, lat, lon, expected in ((2025.0, 28, 89, -121, -99.77),
                                          (2025.0, 65, 43, 93, 0.50),
                                          (2025.0, 39, -59, -8, -15.75),
                                          (2025.5, 6, -36, -137, 20.28),
                                          (2025.5, 63, 26, 81, 0.51)):
        assert declination(lat, lon, year, alt) == pytest.approx(expected, abs=0.0051)
    assert declination(50, 10, datetime.date(2026, 12, 22)) == pytest.approx(4.14, abs=0.01)


def test_simulated_pose():
    dish = SimpleNamespace(position=(80.0, 30.0))
    imu = SimulatedImu(Config(), dish=dish, heading_offset=300, noise=0, hard_iron=(0, 0, 0))
    sample = imu.measure()
    east = declination(50, 10, datetime.date.today())
    assert sample.heading == pytest.approx(20 - east, abs=0.01)
    assert (sample.pitch, sample.roll) == pytest.approx((30, 0), abs=1e-6)
    imu.tilt, imu.tilt_az = 5, 20  # down where the dish looks
    assert imu.measure().pitch == pytest.approx(25)
    imu.tilt_az = 110               # down to its right
    assert imu.measure().roll > 4
    imu._config = Config().update({"imu.place": "base", "imu.mount_yaw": 90})
    imu.tilt = 0
    sample = imu.measure()
    assert sample.heading == pytest.approx(30 - east, abs=0.01)
    assert sample.pitch == pytest.approx(0, abs=1e-6)
