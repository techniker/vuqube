"""A simulated sensor on the simulated dish, with the interface of Imu."""
import asyncio
import contextlib
import datetime
import math
import random
import time

from .declination import field
from .imu import RATE_HZ, GnssFix, Imu, ImuSample, level, magnetic_heading
from .simulator import HEADING_OFFSET, SITE

_GRAVITY = 9.81


def _rotation(axis, degrees):
    """The matrix that turns vectors about a unit axis by the right-hand rule."""
    x, y, z = axis
    c, s = math.cos(math.radians(degrees)), math.sin(math.radians(degrees))
    t = 1 - c
    return ((t * x * x + c, t * x * y - s * z, t * x * z + s * y),
            (t * x * y + s * z, t * y * y + c, t * y * z - s * x),
            (t * x * z - s * y, t * y * z + s * x, t * z * z + c))


def _product(first, *others):
    for other in others:
        first = tuple(tuple(sum(row[k] * other[k][j] for k in range(3)) for j in range(3))
                      for row in first)
    return first


def _into_box(matrix, vector):
    return tuple(sum(matrix[k][j] * vector[k] for k in range(3)) for j in range(3))


_X, _Y, _Z = (1, 0, 0), (0, 1, 0), (0, 0, 1)


class SimulatedImu(Imu):
    """`dish` has a `position` of (azimuth, elevation) in deg, like SimTransport.

    All attributes can be changed while running:
    `heading_offset`  TRUE compass direction of the dish's azimuth 0, in deg
    `el_offset`       dish elevation minus the elevation above the base
    `el_slope`        by how much more the dish shows for every deg above 30
    `tilt`, `tilt_az` the base leans by `tilt` deg down towards that compass direction
    `hard_iron`       a disturbance that turns with the box, in box axes (the field is 1)
    `drift`           what the gyroscope shows at rest, deg/s in box axes
    `noise`           scale of all noise, 0 for none
    `site`            (latitude, longitude), or None for no GNSS fix
    """

    def __init__(self, config, clock=time.time, dish=None, *, heading_offset=HEADING_OFFSET,
                 el_offset=0.0, tilt=0.0, tilt_az=0.0, hard_iron=(0.04, -0.03, 0.02),
                 noise=1.0, drift=(-0.73, 0.23, 1.65), site=SITE,
                 el_slope=0.0):
        super().__init__(config, clock)
        self.dish = dish
        self.heading_offset = heading_offset
        self.el_offset = el_offset
        self.el_slope = el_slope
        self.tilt = tilt
        self.tilt_az = tilt_az
        self.hard_iron = hard_iron
        self.noise = noise
        self.drift = drift  # as measured on an MTi-G
        self.site = site
        self._random = random.Random(1)
        self._task = None
        self._last = None  # (time, attitude) of the latest sample
        self._field = None  # (site, direction of the field)

    async def start(self):
        self._task = asyncio.create_task(self._simulate())

    async def close(self):
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        await super().close()

    def attitude(self):
        """The matrix from box axes to north, west, up."""
        az, el = self.dish.position if self.dish else (0.0, 30.0)
        lean = math.radians(self.tilt_az)
        # up x (direction of the lean), so that "up" tips towards it
        axis = (math.sin(lean), math.cos(lean), 0)
        matrix = _product(_rotation(axis, self.tilt), _rotation(_Z, -self.heading_offset))
        place = self._config.get("imu.place")
        if place != "base":
            matrix = _product(matrix, _rotation(_Z, -az))
        if place == "reflector":
            el = (el - self.el_offset + 30 * self.el_slope) / (1 + self.el_slope)
            matrix = _product(matrix, _rotation(_Y, -el))
        return _product(matrix, _rotation(_Z, -self._config.get("imu.mount_yaw")),
                        _rotation(_Y, -self._config.get("imu.mount_pitch")),
                        _rotation(_X, self._config.get("imu.mount_roll")))

    def measure(self):
        """The ImuSample of this moment."""
        now, matrix = time.monotonic(), self.attitude()

        def noisy(vector, deviation):
            return tuple(value + self._random.gauss(0, deviation) * self.noise
                         for value in vector)

        turn = (0.0, 0.0, 0.0)
        if self._last and now > self._last[0]:
            step = _product(tuple(zip(*self._last[1])), matrix)
            scale = math.degrees(1) / 2 / (now - self._last[0])
            turn = ((step[2][1] - step[1][2]) * scale, (step[0][2] - step[2][0]) * scale,
                    (step[1][0] - step[0][1]) * scale)
        self._last = now, matrix
        acc = noisy(_into_box(matrix, (0, 0, _GRAVITY)), 0.01)
        mag = noisy(map(sum, zip(_into_box(matrix, self._magnetic()), self.hard_iron)), 0.001)
        pitch, roll = level(acc)
        heading = magnetic_heading(mag, acc)
        return ImuSample(ts=self._clock(), heading=heading, pitch=pitch, roll=roll, acc=acc,
                         gyr=noisy(map(sum, zip(turn, self.drift)), 0.4), mag=mag, filter_valid=True, temperature=24.0,
                         pressure=970.0, filter_heading=heading)

    def _magnetic(self):
        """The direction of the Earth's field at the site, in north, west, up."""
        site = self.site or SITE
        if not self._field or self._field[0] != site:
            north, east, down = field(*site, datetime.date.today())
            size = math.hypot(north, east, down)
            self._field = site, (north / size, -east / size, -down / size)
        return self._field[1]

    def receive(self):
        """The GnssFix of this moment."""
        used = self.site is not None
        satellites = tuple({"system": system, "id": number, "cn0": cn0, "used": used}
                           for system, number, cn0 in (
                               ("GPS", 5, 44), ("GPS", 13, 41), ("GPS", 15, 38),
                               ("GPS", 18, 35), ("GPS", 23, 29), ("GLONASS", 2, 40),
                               ("GLONASS", 17, 33), ("SBAS", 123, 36)))
        utc = datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        if not used:
            return GnssFix(ts=self._clock(), sats=0, utc=utc, satellites=satellites)
        spread = 1e-5 * self.noise
        return GnssFix(
            ts=self._clock(), fix="3d", lat=self.site[0] + self._random.gauss(0, spread),
            lon=self.site[1] + self._random.gauss(0, spread), alt=350.0, hacc=2.1, vacc=3.4,
            sats=len(satellites), speed=0.02, utc=utc, satellites=satellites)

    async def _simulate(self):
        count = 0
        while True:
            if self._config.get("imu.enabled"):
                if self.info["link"] != "up":
                    self._set_info(model="Simulated MTi-G-710", firmware="1.10.0",
                                   profile="GeneralMag", port="simulated", link="up")
                self._publish(sample=self.measure())
                if count % RATE_HZ == 0:
                    self._publish(gnss=self.receive())
                count += 1
            elif self.info["link"] != "off":
                self._set_info(link="off", port=None)
                self._publish(sample=None, gnss=None)
            await asyncio.sleep(1 / RATE_HZ)
