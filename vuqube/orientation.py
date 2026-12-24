"""Where the dish stands and which way it faces: from the motion sensor, or by hand.

The one source of the site and the alignment for the lock, tracking and satellite scans.

Vectors are (north, west, up) in the world; in the base x points to the dish's azimuth 0
and z along its axis; in the turntable x points to where the dish looks, level with the
base; in the dish x is the boresight. All are right-handed, like the axes on the sensor.
The dish's azimuth runs clockwise from above, which is the negative sense about z.
"""
import asyncio
import contextlib
import datetime
import functools
import json
import logging
import math
import os
import time
from collections import deque
from typing import NamedTuple

from .errors import Busy, ControllerError, LeaseEnded
from .imu import level, magnetic_heading
from .protocol import ProtocolError, to_compass, to_dish
from .transport import TransportError

log = logging.getLogger(__name__)

NO_SITE = "No site is set: enter site.latitude and site.longitude in the configuration."
NOT_ALIGNED = "Not aligned: align the dish with a satellite scan first."
_NO_FIELD = ("The compass feels almost no horizontal field: it is disturbed too much. Fix the "
             "sensor further from motors, magnets and steel.")
MOVED = "the unit was moved, so its direction is no longer known; start again"

LIVE_ACCURACY = 15.0     # deg, with the disturbance by motors and steel in it
BASE_ACCURACY = 10.0     # deg, sensor on the base: that disturbance cannot be removed
BEST_ACCURACY = 2.0      # deg, what the compass is good for at best
REFINED_ACCURACY = 1.0   # deg, after a satellite: the dish takes whole degrees

CALIBRATED_ACCURACY = 6.0  # deg, of the compass by itself after a calibration, at best

_MIDDLE = 30.0           # deg of elevation at which `el_offset` is meant
_LEAST_RISE = 12         # deg of elevation that a calibration needs
_STEEPEST = 0.3          # share by which the dish may misjudge its elevation
_POSITIONS = 8           # azimuths of an orientation run
_FULL_SPAN = 300         # deg of travel from which an oval field can be told from a circle
_LEAST_SPAN = 120        # deg of travel that a run needs
_SETTLE = 1.0            # s at rest before measuring
_SILENCE = 5.0           # s without a sample that end a run
_SCATTER = 0.15          # of the field: more means that it changed during the run. Steel near by
                         # gave 0.09 on a dish, and the result was still right within 3 deg
_WEAK = 0.05             # horizontal field, against about 0.4 undisturbed in Europe
_TILT_TELLS = 0.7        # deg of tilt that show what the dish's elevation refers to

_AFTER_MOVE = 3.0        # s after a move of the dish in which motion is its own
_TILTED, _TURNED, _HEADED = 1.5, 5.0, 12.0  # deg that mean the unit was moved
_NEAR_RUN = 20.0         # deg between the compass and what the run predicts for it
_STEADY = 1.0            # s without turning or shaking until the compass can be trusted
_REST = 30               # samples in which nothing may turn to show the zero of the gyroscope
_AT_REST = 0.5           # deg that gravity and the field may turn meanwhile
_FIXES = 30              # positions that are averaged
_FIRST_FIXES = 5
_NEW_PLACE = 50.0        # m
_FIX_AGE = 60.0          # s without a 3D position until that is mentioned


class NotReady(ControllerError):
    """What is missing before the dish can find its orientation."""
    code = "not_ready"


# Vectors and rotations

def _dot(a, b):
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _cross(a, b):
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def _unit(a):
    size = math.sqrt(_dot(a, a))
    if not size:
        raise ValueError("a vector without a length has no direction")
    return a[0] / size, a[1] / size, a[2] / size


def _apply(m, v):
    return _dot(m[0], v), _dot(m[1], v), _dot(m[2], v)


def _transpose(m):
    return tuple(zip(*m))


def _times(a, b):
    columns = _transpose(b)
    return tuple(tuple(_dot(row, column) for column in columns) for row in a)


def _about_x(deg):
    c, s = math.cos(math.radians(deg)), math.sin(math.radians(deg))
    return (1, 0, 0), (0, c, -s), (0, s, c)


def _about_y(deg):
    c, s = math.cos(math.radians(deg)), math.sin(math.radians(deg))
    return (c, 0, s), (0, 1, 0), (-s, 0, c)


def _about_z(deg):
    c, s = math.cos(math.radians(deg)), math.sin(math.radians(deg))
    return (c, -s, 0), (s, c, 0), (0, 0, 1)


@functools.lru_cache(4)
def _mounting(yaw, pitch, roll):
    """From the axes of the sensor to those of the part it is fixed to."""
    return _times(_times(_about_z(-yaw), _about_y(-pitch)), _about_x(roll))


@functools.lru_cache(8)
def _base_to_world(heading_offset, tilt, tilt_az):
    lean = _times(_times(_about_z(-tilt_az), _about_y(tilt)), _about_z(tilt_az))
    return _times(lean, _about_z(-heading_offset))


def _half_turn(deg):
    """The angle from -180 to 180."""
    return (deg + 180) % 360 - 180


def _sine(value):
    return math.degrees(math.asin(max(-1.0, min(1.0, value))))


def _level(field, up):
    """North and west by the compass, for a sensor that feels `up`."""
    along = _dot(field, up)
    north = _unit(tuple(f - along * u for f, u in zip(field, up)))
    return north, _cross(up, north)


class Pose(NamedTuple):
    """How the unit stands. `tilt` leans the axis of the base towards the compass direction
    `tilt_az`, which is the low side. `el_reference` is what the dish measures its elevation
    against: "gravity", "base", or None if that is not known, taken as gravity. `el_offset`
    holds at 30 deg, and grows by `el_slope` for every deg above that."""
    heading_offset: float
    el_offset: float
    tilt: float = 0.0
    tilt_az: float = 0.0
    el_reference: str | None = None
    el_slope: float = 0.0

    def dish_el(self, el):
        """What the dish shows at an elevation."""
        return el + self.el_offset + self.el_slope * (el - _MIDDLE)

    def real_el(self, dish_el):
        return (dish_el - self.el_offset + self.el_slope * _MIDDLE) / (1 + self.el_slope)

    def to_dish(self, compass_az, el):
        """(az, el) that the dish must be sent to."""
        if not self.tilt:
            return to_dish(compass_az, self.heading_offset), self.dish_el(el)
        a, e = math.radians(compass_az), math.radians(el)
        place = _apply(_transpose(_base_to_world(self.heading_offset, self.tilt, self.tilt_az)),
                       (math.cos(e) * math.cos(a), -math.cos(e) * math.sin(a), math.sin(e)))
        if self.el_reference == "base":
            el = _sine(place[2])
        return -math.degrees(math.atan2(place[1], place[0])) % 360, self.dish_el(el)

    def to_compass(self, dish_az, dish_el):
        """The true (azimuth, elevation) the dish looks at."""
        el = self.real_el(dish_el)
        if not self.tilt:
            return to_compass(dish_az, self.heading_offset), el
        matrix, a = _base_to_world(self.heading_offset, self.tilt, self.tilt_az), \
            math.radians(-dish_az)
        if self.el_reference != "base":  # the elevation above the base that gives this one
            up = matrix[2]
            forward = math.cos(a) * up[0] + math.sin(a) * up[1]
            el = _sine(math.sin(math.radians(el)) / math.hypot(forward, up[2])) \
                - math.degrees(math.atan2(forward, up[2]))
        e = math.radians(el)
        north, west, up = _apply(matrix, (math.cos(e) * math.cos(a), math.cos(e) * math.sin(a),
                                          math.sin(e)))
        return math.degrees(math.atan2(-west, north)) % 360, _sine(up)

    def turned(self, deg):
        """The same with the world turned: from magnetic to true directions."""
        return self._replace(heading_offset=round((self.heading_offset + deg) % 360, 2) % 360,
                             tilt_az=round((self.tilt_az + deg) % 360, 1) % 360)


# The evaluation of an orientation run

class Reading(NamedTuple):
    """The means at one azimuth; `up` and `field` in the axes of the dish or turntable."""
    az: float
    el: float
    up: tuple
    field: tuple


class Fit(NamedTuple):
    pose: Pose              # with magnetic directions
    accuracy: float         # deg
    north: complex          # field in the base, level with it
    turning: complex        # disturbance that turns with the dish
    oval: complex
    lean: tuple             # what the sensor feels of the tilt across the beam: the parts
                            # that go with cosine and sine of the azimuth, and a constant;
                            # for a sensor on the base the direction of "up"


def _least_squares(rows, values):
    """(solution, root mean square of what is left, variance factor of the first unknown),
    of complex numbers."""
    size = len(rows[0])
    matrix = [[sum(complex(row[i]).conjugate() * row[j] for row in rows) for j in range(size)]
              + [sum(complex(row[i]).conjugate() * v for row, v in zip(rows, values)),
                 1.0 if i == 0 else 0.0] for i in range(size)]
    for i in range(size):
        pivot = max(range(i, size), key=lambda k: abs(matrix[k][i]))
        matrix[i], matrix[pivot] = matrix[pivot], matrix[i]
        matrix[i] = [v / matrix[i][i] for v in matrix[i]]
        for k in range(size):
            if k != i:
                factor = matrix[k][i]
                matrix[k] = [a - factor * b for a, b in zip(matrix[k], matrix[i])]
    solution = [row[size] for row in matrix]
    rest = sum(abs(sum(a * x for a, x in zip(row, solution)) - v) ** 2
               for row, v in zip(rows, values))
    return solution, math.sqrt(rest / len(rows)), abs(matrix[0][size + 1])


def _stance(readings, on_dish):
    """How the base leans, from Readings all round: (the lean in the axes of the base, what
    the sensor feels across the beam besides, up in the axes of the base, the elevations of
    the dish above the base)."""
    turns = [_turn(r) for r in readings]
    ups = [_unit(r.up) for r in readings]
    # The axis of the base against gravity. Along the beam it cannot be told from the
    # elevation, so on the dish only the part across the beam counts.
    rows, values = [], []
    for turn, up in zip(turns, ups):
        rows.append((turn.imag, turn.real, 1, 0))
        values.append(up[1])
        if not on_dish:
            rows.append((turn.real, -turn.imag, 0, 1))
            values.append(up[0])
    if on_dish:
        rows = [row[:3] for row in rows]
    *lean, across = (x.real for x in _least_squares(rows, values)[0][:3])
    up = *lean, math.sqrt(max(0.0, 1 - lean[0] ** 2 - lean[1] ** 2))
    above = [math.degrees(math.atan2(felt[0], felt[2])
                          - math.atan2(turn.real * up[0] - turn.imag * up[1], up[2]))
             for turn, felt in zip(turns, ups)] if on_dish else []
    return lean, across, up, above


def _turn(reading):
    a = math.radians(reading.az)
    return complex(math.cos(a), math.sin(a))


class Calibration(NamedTuple):
    """What belongs to the sensor and the dish, wherever the unit stands."""
    iron: tuple             # what the compass shows besides the earth, in the sensor's axes
    el_slope: float         # see Pose
    before: float           # deg, how far off the compass is without and with it
    after: float
    ts: float
    mounting: tuple         # the settings it was made with


def calibrate(readings):
    """(disturbance in the axes of the dish, slope of the elevation, error of the compass
    before and after in deg), from Readings all round at several elevations.

    The azimuth of the dish says how the field of the earth must turn, so what does not turn
    is a disturbance that goes with the reflector. Only at several elevations does that show
    in all three axes.
    """
    above = _stance(readings, True)[3]
    rows, values, turned = [], [], []
    for reading, el in zip(readings, above):
        turn = _times(_about_y(el), _about_z(reading.az))  # from the base to the dish
        turned.append(turn)
        for axis in range(3):
            rows.append((*turn[axis], *(float(axis == i) for i in range(3))))
            values.append(reading.field[axis])
    solution = [x.real for x in _least_squares(rows, values)[0]]
    earth, iron = solution[:3], tuple(solution[3:])
    if math.hypot(*earth[:2]) < _WEAK:
        raise NotReady(_NO_FIELD)

    def error(iron):
        squares = 0.0
        for reading, turn in zip(readings, turned):
            north, west, _ = _apply(_transpose(turn),
                                    tuple(f - i for f, i in zip(reading.field, iron)))
            squares += _half_turn(math.degrees(math.atan2(west, north)
                                               - math.atan2(earth[1], earth[0]))) ** 2
        return math.sqrt(squares / len(readings))

    real = [_sine(_unit(r.up)[0]) for r in readings]
    middle, shown = sum(real) / len(real), sum(r.el for r in readings) / len(readings)
    slope = sum((e - middle) * (r.el - shown) for e, r in zip(real, readings)) \
        / sum((e - middle) ** 2 for e in real) - 1
    if abs(slope) > _STEEPEST:
        raise NotReady("The motion sensor and the dish do not agree about the elevation at all: "
                       "check imu.place and the imu.mount angles.")
    return iron, slope, error((0.0, 0.0, 0.0)), error(iron)


def fit(readings, on_dish, el_offset=0.0, dip=None, el_slope=0.0):
    """How the base stands, from Readings all round. `on_dish`: the sensor tilts with the
    dish; otherwise it cannot tell the elevation, and `el_offset` is taken over. `dip` is
    how steeply the field of the earth points down at the site, in deg.

    A disturbance that turns with the dish moves the centre of the circle that the field
    describes, one that is fixed to the base cannot be told from the field of the earth.
    """
    turns = [_turn(r) for r in readings]
    ups = [_unit(r.up) for r in readings]
    lean, across, up, above_base = _stance(readings, on_dish)
    # Everything into the axes of the turntable.
    fields = [_apply(_about_y(-el), r.field) for r, el in zip(readings, above_base)] \
        if on_dish else [r.field for r in readings]
    azimuths = sorted(r.az for r in readings)
    full = azimuths[-1] - azimuths[0] >= _FULL_SPAN
    (north, turning, *oval), rest, factor = _least_squares(
        [(turn, 1, turn.conjugate()) if full else (turn, 1) for turn in turns],
        [complex(f[0], f[1]) for f in fields])
    size = abs(north)
    if size < _WEAK:
        raise NotReady(_NO_FIELD)
    if rest > _SCATTER * size:
        raise NotReady("The compass readings do not fit a turning dish: the unit was moved, "
                       "or something magnetic was near. Keep away from it and start again.")
    vertical = sum(f[2] for f in fields) / len(fields)
    if dip is not None and abs(dip) < 80:
        # A tilt mixes the vertical field into the compass, and turning shows no
        # disturbance of that one. The field of the earth is known better.
        for _ in range(5):
            field = north.real, north.imag, vertical
            flat = math.sqrt(max(0.0, _dot(field, field) - _dot(field, up) ** 2))
            vertical = -(math.tan(math.radians(dip)) * flat + north.real * up[0]
                         + north.imag * up[1]) / up[2]
    toward_north, west = _level((north.real, north.imag, vertical), up)

    leaning = toward_north[2], west[2]
    tilt = math.degrees(math.atan2(math.hypot(*leaning), up[2]))
    tilt_az = math.degrees(math.atan2(-leaning[1], leaning[0])) % 360
    lean_back = _transpose(_base_to_world(0.0, tilt, tilt_az))
    flat = _times(lean_back, (toward_north, west, up))
    heading_offset = -math.degrees(math.atan2(flat[1][0], flat[0][0])) % 360

    reference = None
    if on_dish:
        def differences_to(elevations):
            return [r.el - e - el_slope * (e - _MIDDLE) for r, e in zip(readings, elevations)]
        against = {"gravity": differences_to([_sine(u[0]) for u in ups]),
                   "base": differences_to(above_base)}
        spread = {name: math.sqrt(sum((v - sum(d) / len(d)) ** 2 for v in d) / len(d))
                  for name, d in against.items()}
        best, other = sorted(spread, key=spread.get)
        if tilt >= _TILT_TELLS and spread[best] < 0.5 * spread[other]:
            reference = best
        differences = against[reference or "gravity"]
        el_offset = sum(differences) / len(differences)

    # What does not fit shows only part of a disturbance: the rest looks like a turn.
    accuracy = math.degrees(math.hypot(3 * rest / size * math.sqrt(len(readings) * factor),
                                       0.03 * abs(turning) / size, math.radians(BEST_ACCURACY),
                                       (0.5 if dip is None else 0.1) * math.radians(tilt)))
    return Fit(Pose(round(heading_offset, 2), round(el_offset, 2), round(tilt, 2),
                    round(tilt_az, 1), reference, round(el_slope, 4)),
               round(accuracy, 1), north, turning,
               oval[0] if oval else 0j, (lean[1], lean[0], across))


def _less(vector, other):
    return tuple(v - o for v, o in zip(vector, other))


class _Run(NamedTuple):
    fit: Fit
    mounting: tuple         # the settings it was made with
    ts: float
    el: float


class Site(NamedTuple):
    lat: float
    lon: float
    source: str


class Orientation:
    """All methods belong to the controller's event loop. `imu` may be None.

    Only an orientation run moves the dish, and only when it is asked for: with start(),
    or with begin() and perform() by whoever was asked to point the dish.
    """

    samples = 8  # that are averaged at each azimuth

    def __init__(self, controller, imu=None, clock=time.time, path=None):
        """`path`: the file that keeps the calibration and the last run, None for none."""
        self._controller = controller
        self._imu = imu
        self._clock = clock
        self._path = path
        self._calibration = None
        self._kept = None           # the run from before the restart, until it is checked
        self._was_kept = False
        self._follower = self._task = self._lease = None
        self._run = None
        self._offer = None
        self.run = {"state": "idle", "step": 0, "steps": 0, "message": ""}
        self.moves = 0              # how often the unit was moved
        self.moved = None           # when, last
        self._moved_alignment = None  # the alignment by hand that it made wrong
        self._up = self._field = None  # smoothed, in the axes of the part it is fixed to
        self._fixes = deque(maxlen=_FIXES)
        self._place = None
        self._placed_at = None      # when the last 3D position came
        self._place_is_old = False  # from before the unit was moved
        self._declination = None, 0.0
        self._last_sample = self._last_linked = self._last_motion = -math.inf
        self._last_shaken = -math.inf
        self._recent = deque(maxlen=_REST)  # (up, field, turn rate), the first two smoothed
        self._drift = None                  # what the gyroscope shows at rest
        self._reference = None
        self._load()

    def _load(self):
        try:
            kept = json.loads(self._path.read_text()) if self._path else {}
            if found := kept.get("calibration"):
                self._calibration = Calibration(**found | {
                    "iron": tuple(map(float, found["iron"])),
                    "mounting": tuple(found["mounting"])})
            if found := kept.get("run"):
                values = found["fit"]
                self._kept = _Run(
                    Fit(Pose(*values[0]), values[1], *(complex(*v) for v in values[2:5]),
                        tuple(values[5])), tuple(found["mounting"]), found["ts"], found["el"])
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError):
            log.warning("the calibration in %s cannot be read, make a new one", self._path)

    def _save(self):
        if not self._path:
            return
        run = self._run or self._kept
        kept = {"calibration": self._calibration and self._calibration._asdict(),
                "run": run and {
                    "fit": [run.fit.pose, run.fit.accuracy,
                            *([v.real, v.imag] for v in run.fit[2:5]), run.fit.lean],
                    "mounting": run.mounting, "ts": run.ts, "el": run.el}}
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            new = self._path.with_suffix(".new")
            new.write_text(json.dumps(kept))
            os.replace(new, self._path)
        except OSError as error:
            log.warning("the calibration cannot be saved: %s", error)

    def calibration(self):
        """The Calibration in use, or None: it counts as long as the sensor sits as it did."""
        found = self._calibration
        return found if found and found.mounting == self._mounting() else None

    def _iron(self):
        found = self.calibration()
        return found.iron if found else (0.0, 0.0, 0.0)

    def live_accuracy(self):
        """deg, of the compass by itself."""
        found = self.calibration()
        return max(CALIBRATED_ACCURACY, round(2 * found.after, 1)) if found else LIVE_ACCURACY

    async def start(self):
        if self._imu:
            self._follower = asyncio.create_task(self._follow())

    async def close(self):
        """End a run; the controller holds what still moves."""
        tasks = {task for task in (self._follower, self._task) if task}
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks)

    def _get(self, key):
        return self._controller._config.get(key)

    # What is known

    def _automatic(self):
        return self._get("orientation.source") == "auto"

    def _usable(self):
        """Whether the sensor counts at all."""
        sample = self._imu and self._get("imu.enabled") and self._imu.sample
        return bool(sample and sample.acc and sample.mag and self._automatic())

    def uses_sensor(self):
        """Whether the sensor has the say, now or by its last run."""
        return self._usable() or self._valid_run() is not None

    def _mounting(self):
        return tuple(self._get(f"imu.{key}")
                     for key in ("place", "mount_yaw", "mount_pitch", "mount_roll"))

    def readings(self):
        """The latest sample in the axes of the part the sensor is fixed to, x where the dish
        looks, or None. However the sensor is mounted, pitch and roll are those of the dish."""
        sample = self._imu and self._imu.sample
        if not sample:
            return None
        turn = _mounting(*self._mounting()[1:])
        acc, gyr, mag = (value and _apply(turn, value)
                         for value in (sample.acc, sample.gyr, sample.mag and _less(
                             sample.mag, self._iron())))
        pitch, roll = level(acc) if acc else (None, None)
        turned = sample.filter_heading
        if turned is not None:  # exact as long as the sensor lies level
            turned = (turned - self._get("imu.mount_yaw")) % 360
        heading = magnetic_heading(mag, acc) if acc and mag else None
        return {"ts": sample.ts, "heading": heading,
                "true_heading": None if heading is None else (heading + self.declination()) % 360,
                "pitch": pitch, "roll": roll, "acc": acc, "gyr": gyr, "mag": mag,
                "filter_heading": turned}

    def _by_hand(self):
        """The alignment by hand as a Pose, or None."""
        if not self._get("orientation.aligned"):
            return None
        return Pose(self._get("orientation.heading_offset"), self._get("orientation.el_offset"))

    def _valid_run(self):
        run = self._run
        if run and self._automatic() and self._get("imu.enabled") \
                and run.mounting == self._mounting():
            return run
        return None

    def site(self):
        """The Site in use, or None."""
        if self._place and self._automatic() and self._get("imu.enabled"):
            return Site(*self._place, "gnss")
        lat, lon = self._get("site.latitude"), self._get("site.longitude")
        return None if lat is None or lon is None else Site(lat, lon, "manual")

    def _site_state(self):
        """The site for clients: `age` in s of the last 3D position, and a `note` on what is
        doubtful about it."""
        site = self.site()
        if site is None:
            return {"lat": None, "lon": None, "source": "none", "age": None, "note": None}
        age = note = None
        if site.source == "gnss":
            age = max(0.0, self._clock() - self._placed_at)
            if self._place_is_old:
                note = ("The position is from before the unit was moved: wait for a new 3D "
                        "position if it was taken to another place.")
            elif age > _FIX_AGE:
                note = f"There has been no 3D position for {age / 60:.0f} min; the last one is used."
            age = round(age, 1)
        return {**site._asdict(), "age": age, "note": note}

    def site_problem(self):
        if self.site():
            return None
        if self._usable():
            fix = self._imu.gnss
            text = f"fix: {fix.fix}, {fix.sats or 0} satellites" if fix else "no fix"
            return (f"The motion sensor has no 3D position yet ({text}). Give its antenna a free "
                    "view of the sky and wait, or enter site.latitude and site.longitude in "
                    "the configuration.")
        return NO_SITE

    def declination(self):
        """deg from magnetic to true north at the site, 0 without one."""
        site = self.site()
        if site is None:
            return 0.0
        if self._declination[0] != site:
            from .declination import declination
            self._declination = site, declination(site.lat, site.lon, self._today())
        return self._declination[1]

    def _dip(self):
        """deg by which the field of the earth points down here, None without a site."""
        site = self.site()
        if site is None:
            return None
        from .declination import field
        north, east, down = field(site.lat, site.lon, self._today())
        return math.degrees(math.atan2(down, math.hypot(north, east)))

    def _today(self):
        return datetime.datetime.fromtimestamp(self._clock(), datetime.UTC).date()

    def pointing(self):
        """The Pose that the dish may be pointed with, or None; `problem` says why."""
        if run := self._valid_run():
            return run.fit.pose.turned(self.declination())
        pose = self._by_hand()
        if pose and self._automatic() and (self.run_needed() or pose == self._moved_alignment):
            return None
        return pose

    def problem(self):
        """Why `pointing` has nothing."""
        if self.pointing():
            return None
        if self.moved and (self._usable() or self._by_hand()):
            text = "The unit was moved, so its direction is no longer known. "
        elif self._usable():
            text = "The direction is only known roughly, from the compass. "
        else:
            return NOT_ALIGNED
        return text + ("Start an orientation run, or a lock or tracking, which begins with one."
                       if self.run_needed() else "Start an orientation run, or align by hand.")

    def accuracy(self):
        """deg, 0 for an alignment by hand."""
        run = self._valid_run()
        return run.fit.accuracy if run else 0.0

    def best(self):
        """(Pose, quality) for display: "calibrated", "live", "manual"; or (None, None)."""
        if pose := self.pointing():
            return pose, "calibrated" if self._valid_run() else "manual"
        live = self.live() if self._usable() else None
        return (live["pose"], "live") if live and live["pose"] else (None, None)

    def settling(self):
        """Whether the sensor is or was just being turned or shaken: what live() says is
        then not to be relied on."""
        return self._last_sample - self._last_shaken < _STEADY

    def live(self):
        """What the sensor says now, with its disturbance. None if it is silent."""
        if self._up is None or not self._imu or not self._imu.sample:
            return None
        try:
            up = _unit(self._up)
            north, west = _level(self._field, up)
        except ValueError:
            return None
        values = self._controller.snapshot_angles()
        az, dish_el = values["az"], values["el"]
        place, el_offset = self._get("imu.place"), self._get("orientation.el_offset")

        def heading(axis):
            return (math.degrees(math.atan2(-_dot(axis, west), _dot(axis, north)))
                    + self.declination()) % 360
        x = heading((1, 0, 0))  # of the dish or turntable, or of the base's azimuth 0
        roll = math.degrees(math.atan2(up[1], up[2]))
        el = None if dish_el is None else dish_el - el_offset
        if place == "base":
            offset = x
            direction = None if az is None else (x + az) % 360
        else:
            offset = None if az is None else (x - az) % 360
            direction = x
        if place == "reflector":
            el = _sine(up[0])
            if dish_el is not None:
                el_offset = dish_el - el
            # Across the beam only: along it, tilt and elevation look the same.
            tilt, low = abs(_sine(up[1])), x + math.copysign(90, up[1])
        else:
            tilt = math.degrees(math.acos(max(-1.0, min(1.0, up[2]))))
            low = x + math.degrees(math.atan2(up[1], -up[0]))
        return {"heading": direction, "el": el, "roll": roll, "tilt": tilt,
                "tilt_az": low % 360, "partial": place == "reflector",
                "pose": None if offset is None else
                Pose(round(offset, 2) % 360, round(el_offset, 2))}

    def state(self):
        """The parts of GET /api/imu about the orientation."""
        live = self.live()
        pose, quality = self.best()
        run = self._valid_run()
        angles = self._controller.snapshot_angles()
        looks = None
        if pose and quality != "live" and None not in angles.values():
            looks = pose.to_compass(angles["az"], angles["el"])
        elif live:
            looks = live["heading"], live["el"]
        site = self._site_state()

        def digits(value, count=1):
            return None if value is None else round(value, count)
        level = pose if quality == "calibrated" else None
        return {
            "boresight": {"heading": digits(looks and looks[0]), "el": digits(looks and looks[1]),
                          "roll": digits(live and live["roll"])},
            "site": site,
            "orientation": {
                "source": {None: "none", "manual": "manual"}.get(quality, "imu"),
                "quality": quality if quality != "manual" else None,
                "heading_offset": digits(pose and pose.heading_offset),
                # As it is at the present elevation.
                "el_offset": digits(pose and (
                    pose.el_offset if angles["el"] is None else
                    angles["el"] - pose.real_el(angles["el"])), 2),
                "tilt": digits(level and level.tilt), "tilt_az": digits(level and level.tilt_az),
                "el_reference": level and level.el_reference,
                "accuracy": run.fit.accuracy if run else
                self.live_accuracy() if quality == "live" else None,
                "age": digits(max(0.0, self._clock() - run.ts)) if run else None,
                "problem": " ".join(filter(None, [self._remark(quality), site["note"]])) or None,
                "refinement": self.offer()},
            "calibration": self._calibration_state(),
            "run": dict(self.run), "moved": self.moved}

    def _calibration_state(self):
        found = self.calibration()
        return found and {
            "ts": found.ts, "iron": [round(v, 4) for v in found.iron],
            "before": round(found.before, 1), "after": round(found.after, 1),
            "el_slope": round(found.el_slope, 4)}

    def _remark(self, quality):
        if quality == "calibrated":
            if not self._usable():
                return "The motion sensor is silent, so it would go unnoticed if the unit is moved."
            if self._get("imu.place") == "base":
                return ("The sensor is on the base, so a disturbance of its compass cannot be "
                        "removed.")
            if self._was_kept and self.site():
                return ("Taken over from before the restart, as the compass agrees with it. If "
                        "the unit was turned a little meanwhile, start an orientation run.")
            return None if self.site() else ("No position yet: directions are magnetic. "
                                             + self.site_problem())
        if quality == "manual" and self._by_hand() == self._moved_alignment:
            return "The unit was moved since it was aligned by hand: align it again."
        return self.problem()

    # Requests

    def run_needed(self):
        """Whether whoever wants to point the dish must have an orientation run first."""
        return self._usable() and not self._valid_run() and (
            self._get("imu.auto_calibrate") or self._get("imu.place") == "base")

    def check_ready(self):
        """Raise NotReady if a run is impossible, with what to do."""
        if not self._imu or not self._get("imu.enabled"):
            raise NotReady("The motion sensor is switched off: set imu.enabled.")
        if not self._automatic():
            raise NotReady("The alignment by hand is in use: set orientation.source to auto.")
        if not self._usable():
            info = self._imu.info
            if info.get("error"):
                raise NotReady(f"The motion sensor cannot be used: {info['error']}")
            if info["link"] in ("off", "searching"):
                raise NotReady("The motion sensor was not found: connect it to a USB port of the "
                               "Pi, or set imu.port.")
            if self._imu.sample is None:
                raise NotReady("The motion sensor is silent: unplug it, plug it in again and "
                               "wait a few seconds.")
            raise NotReady("The motion sensor sends no compass or accelerometer values yet: "
                           "wait a few seconds.")
        if self._get("imu.place") != "base":
            span = self._get("limits.az_max") - self._get("limits.az_min")
            if span < _LEAST_SPAN:
                raise NotReady(f"The azimuth limits leave {span:g} deg of travel, and an "
                               f"orientation run needs {_LEAST_SPAN}: widen them.")

    def check_calibration(self):
        """Raise NotReady if a calibration is impossible."""
        self.check_ready()
        if self._get("imu.place") != "reflector":
            raise NotReady("A calibration needs the sensor on the reflector, as only there it "
                           "tilts with the dish: an orientation run does the rest.")
        self._elevations()

    def _elevations(self):
        low, high = self._get("limits.el_min") + 1, self._get("limits.el_max") - 2
        if high - low < _LEAST_RISE:
            raise NotReady(f"The elevation limits leave too little travel for a calibration, it "
                           f"needs {_LEAST_RISE + 3} deg: widen them.")
        return [math.ceil(low), round((low + high) / 2), math.floor(high)]

    def begin(self):
        """The lease for a run, for perform(). Not a coroutine. Moves nothing."""
        if self._lease and not self._lease._ended:
            raise Busy("an orientation run is under way")
        self.check_ready()
        self._lease = self._controller.acquire("orientation run")
        return self._lease

    def start_run(self, full=False):
        """Begin a run by itself, `full` with a calibration; raises if that is refused."""
        if full:
            self.check_calibration()
        lease = self.begin()
        self.run = {"state": "running", "step": 0, "steps": 0, "message": "beginning"}
        self._task = asyncio.create_task(self.perform(lease, full=full))
        self._task.add_done_callback(lambda task: task.cancelled() or task.exception())

    def cancel(self):
        """End a run. A move under way still ends."""
        if self._lease:
            self._lease.end("released", "the orientation run was cancelled")

    async def perform(self, lease, el=None, on_step=None, full=False):
        """The run, near the elevation `el` if given. Raises if it fails; `on_step` gets a
        text for every step. The dish stays at the last azimuth. `full`: at several elevations,
        which also calibrates the sensor."""
        def step(number, message):
            self.run = {"state": "running", "step": number, "steps": steps, "message": message}
            if on_step:
                on_step("orientation run: " + message)
        steps = 1 if self._get("imu.place") == "base" else _POSITIONS * (3 if full else 1)
        calibration = self.calibration()
        mounting, readings = self._mounting(), []
        try:
            with lease:
                lease.check()
                if steps == 1:
                    step(1, "measuring")
                    up, field = await self._measure(lease, 3 * self.samples)
                    found = self._stand(up, field)
                else:
                    places = await self._round(lease) if full else \
                        await self._plan(lease, el)
                    for number, (az, el) in enumerate(places, 1):
                        step(number, f"measuring at azimuth {az}, {number} of {steps}")
                        await lease.goto(az=az, el=el)
                        await lease.wait_idle()
                        lease.check()
                        await self._controller._transport.sleep(_SETTLE)
                        at = await lease.read_az(), await lease.read_el()
                        readings.append(Reading(*at, *await self._measure(
                            lease, self.samples, raw=full)))
                    if full:
                        iron, slope, before, after = calibrate(readings)
                        readings = [r._replace(field=_less(r.field, iron)) for r in readings]
                        calibration = Calibration(
                            _apply(_transpose(_mounting(*mounting[1:])), iron), slope, before,
                            after, self._clock(), mounting)
                    found = fit(readings, mounting[0] == "reflector",
                                self._get("orientation.el_offset"), self._dip(),
                                calibration.el_slope if calibration else 0.0)
                    if full:  # measured, at so many places that they need no guess
                        found = found._replace(
                            accuracy=round(math.hypot(BEST_ACCURACY, after), 1))
                lease.check()
                if mounting != self._mounting():
                    raise NotReady("The settings of the sensor were changed during the run: "
                                   "start again.")
                self._run = _Run(found, mounting, self._clock(),
                                 readings[-1].el if readings else 0.0)
                self._offer = self._reference = self._kept = None
                self._was_kept = False
                if full:
                    self._calibration = calibration
                    self._up = None  # smoothed with the old one
                self._save()
        except BaseException as error:
            self._ended(lease, steps, error)
            raise
        text = f"accurate to about {found.accuracy:g} deg"
        if full:
            text += (f"; compass calibrated, its error went from {before:.1f} to {after:.1f} deg")
        self.run = {"state": "done", "step": steps, "steps": steps, "message": text}
        self._controller.events.add("info", f"orientation run done, {text}")

    def _ended(self, lease, steps, error):
        try:
            lease.check()
        except LeaseEnded as ended:  # knows the reason better
            if isinstance(error, (ControllerError, TransportError, ProtocolError)) \
                    and ended.reason != "released":
                error = ended
        if isinstance(error, asyncio.CancelledError):
            text = "cancelled"
        elif isinstance(error, (ControllerError, TransportError, ProtocolError)):
            text = str(error) or type(error).__name__
        else:
            log.error("the orientation run failed", exc_info=error)
            text = f"internal error: {type(error).__name__}"
        self.run = self.run | {"state": "failed", "steps": steps, "message": text}
        self._controller.events.add("warning", f"orientation run failed: {text}")

    async def _plan(self, lease, el):
        """The azimuths, from the nearer end, each with the elevation or None to keep it."""
        low, high = math.ceil(self._get("limits.az_min")), math.floor(self._get("limits.az_max"))
        # Evenly round the circle if possible, so that no direction counts more.
        spacing = min(360 / _POSITIONS, (high - low) / (_POSITIONS - 1))
        first = (low + high - spacing * (_POSITIONS - 1)) / 2
        azimuths = [min(max(round(first + i * spacing), low), high) for i in range(_POSITIONS)]
        if await lease.read_az() > (low + high) / 2:
            azimuths.reverse()
        now = await lease.read_el()
        lowest, highest = self._get("limits.el_min"), self._get("limits.el_max")
        wanted = min(max(now if el is None else el, lowest), highest)
        first = None if abs(now - wanted) < 1 else wanted
        return [(az, None if i else first) for i, az in enumerate(azimuths)]

    async def _round(self, lease):
        """The places of a calibration: to and fro, one elevation after the other."""
        elevations = self._elevations()
        if await lease.read_el() > elevations[1]:
            elevations.reverse()
        azimuths, places = [az for az, _ in await self._plan(lease, None)], []
        for el in elevations:
            places += [(az, el) for az in azimuths]
            azimuths.reverse()
        return places

    async def _measure(self, lease, count, raw=False):
        """The means of `up` and `field` over some samples, in the axes of the part. `raw`:
        without the calibration."""
        iron = (0.0, 0.0, 0.0) if raw else self._iron()
        turn = _mounting(*self._mounting()[1:])
        sums, seen, first = [[0.0] * 3, [0.0] * 3], 0, True
        try:
            async with asyncio.timeout(_SILENCE + count / 5):
                async with contextlib.aclosing(self._imu.subscribe()) as samples:
                    async for sample in samples:
                        lease.check()
                        if first or not sample.acc or not sample.mag:
                            first = False  # it can be from before the dish was at rest
                            continue
                        for total, vector in zip(sums, (sample.acc, _less(sample.mag, iron))):
                            for axis in range(3):
                                total[axis] += vector[axis]
                        seen += 1
                        if seen == count:
                            break
        except TimeoutError:
            pass
        lease.check()
        if seen < count:
            raise NotReady("The motion sensor stopped sending during the run: check its cable, "
                           "then start again.")
        return [_apply(turn, tuple(v / count for v in total)) for total in sums]

    def _stand(self, up, field):
        """The Fit for a sensor on the base, from one reading."""
        up = _unit(up)
        level = complex(*field[:2])
        if abs(level) < _WEAK:
            raise NotReady(_NO_FIELD)
        north, west = _level(field, up)
        tilt = math.degrees(math.atan2(math.hypot(north[2], west[2]), up[2]))
        tilt_az = math.degrees(math.atan2(-west[2], north[2])) % 360
        flat = _times(_transpose(_base_to_world(0.0, tilt, tilt_az)), (north, west, up))
        offset = -math.degrees(math.atan2(flat[1][0], flat[0][0])) % 360
        return Fit(Pose(round(offset, 2), self._get("orientation.el_offset"), round(tilt, 2),
                        round(tilt_az, 1)), BASE_ACCURACY, level, 0j, 0j, up)

    # Refinement by a satellite

    def note_lock(self, name, pose, expected, peak):
        """After a lock: `expected` and `peak` are the dish's (az, el), the former worked
        out with `pose`."""
        if self._valid_run():
            turn = _half_turn(expected[0] - peak[0])
            self._offer = pose, {
                "name": name, "heading_offset": round((pose.heading_offset + turn) % 360, 2),
                "el_offset": round(pose.el_offset + peak[1] - expected[1], 2),
                "difference": round(turn, 1)}

    def drop_offer(self):
        self._offer = None

    def offer(self):
        """The better values that a locked satellite gives, or None. They count only as long
        as the pose is the one that the satellite was looked for with."""
        if not self._offer or not self._valid_run():
            return None
        pose, offer = self._offer
        return dict(offer) if pose == self.pointing() else None

    def refine(self):
        """Take over the offer, until the next run or move of the unit."""
        offer = self.offer()
        if not offer:
            raise NotReady("There is nothing to refine: lock onto a TV satellite first.")
        run = self._run
        pose = run.fit.pose._replace(
            heading_offset=round((offer["heading_offset"] - self.declination()) % 360, 2),
            el_offset=offer["el_offset"])
        self._run = run._replace(fit=run.fit._replace(pose=pose, accuracy=REFINED_ACCURACY))
        self._offer = None
        self._save()
        self._controller.events.add("info", f"orientation refined by {offer['name']}")

    # Watching the sensor

    async def _follow(self):
        while True:
            try:
                async with contextlib.aclosing(self._imu.subscribe()) as samples:
                    async for sample in samples:
                        self._note_fix(self._imu.gnss)
                        if sample.acc and sample.mag:
                            self._note(sample)
            except Exception:
                log.exception("following the motion sensor failed")
            await asyncio.sleep(1)

    def _note_fix(self, fix):
        if not fix or fix.fix != "3d" or fix.lat is None or fix.lon is None \
                or self._fixes and self._fixes[-1][0] == fix.ts:
            return
        self._placed_at = fix.ts
        near = max(_NEW_PLACE, 2 * (fix.hacc or 0))
        if self._fixes and self._metres(fix.lat, fix.lon, *self._mean_fix()) > near:
            self._fixes.clear()  # another place, not to be averaged with the old one
        self._fixes.append((fix.ts, fix.lat, fix.lon))
        if len(self._fixes) < _FIRST_FIXES:
            return
        self._place_is_old = False
        lat, lon = self._mean_fix()
        # A value that stays, since whatever uses it starts again with a new one.
        if not self._place or self._metres(lat, lon, *self._place) > near:
            self._place = round(lat, 5), round(lon, 5)

    def _mean_fix(self):
        # Relative to one of them, for places near the longitude of 180 deg.
        _, lat, lon = self._fixes[0]
        count = len(self._fixes)
        lat = sum(f[1] for f in self._fixes) / count
        return lat, _half_turn(lon + sum(_half_turn(f[2] - lon) for f in self._fixes) / count)

    @staticmethod
    def _metres(lat, lon, other_lat, other_lon):
        return math.hypot((lat - other_lat) * 111_000, _half_turn(lon - other_lon) * 111_000
                          * math.cos(math.radians(lat)))

    def _dish_moves(self, now):
        controller = self._controller
        if controller._connection is None:  # it may still end a move, but no more than that
            return now - self._last_linked < 2 * _AFTER_MOVE
        self._last_linked = now
        return bool(controller._stopping.task or controller._pending or controller._moving())

    def _note(self, sample):
        """Smooth the readings, and find out whether somebody moves the unit."""
        turn = _mounting(*self._mounting()[1:])
        up, field = _apply(turn, sample.acc), _apply(turn, _less(sample.mag, self._iron()))
        step, self._last_sample = sample.ts - self._last_sample, sample.ts
        if self._up is None or not 0 < step < 1:
            self._up, self._field = up, field
        else:
            self._up, self._field = (
                tuple(0.7 * old + 0.3 * new for old, new in zip(*pair))
                for pair in ((self._up, up), (self._field, field)))
        if not 0 < step < 1:
            self._recent.clear()
        rate = self._turn_rate(sample)
        if abs(math.hypot(*sample.acc) - 9.81) > 0.5 or math.hypot(*rate) > 2:
            self._last_shaken = sample.ts
        now = self._controller._transport.now()
        measuring = self._lease and not self._lease._ended
        if not 0 < step < 1 and self._reference and self._dish_has_moved():
            self._last_motion, self._reference = now, None  # while the sensor was silent
        if moving := self._dish_moves(now) or measuring:
            self._last_motion = now
        # A sensor on the base does not turn with the dish, and is watched all the time.
        base = self._get("imu.place") == "base" and not measuring
        if not base:
            if moving:
                self._reference = None
                return
            if now - self._last_motion < _AFTER_MOVE:
                return
        elif self._reference and self._reference["moving"] \
                and now - self._last_motion >= _AFTER_MOVE:
            self._reference = None  # the dish turned its steel, so the compass shows another value
        try:
            self._compare(rate, step, turn, now - self._last_motion < _AFTER_MOVE)
        except ValueError:
            self._reference = None  # free fall, or no field at all

    def _turn_rate(self, sample):
        """deg/s about the axes of the sensor, less what its gyroscope shows at rest: that is
        1.9 on an MTi-G. Zero until this is known."""
        if not sample.gyr:
            return 0.0, 0.0, 0.0
        recent = self._recent
        recent.append((self._up, self._field, sample.gyr))
        if len(recent) == _REST:
            with contextlib.suppress(ValueError):  # free fall, or no field at all
                if all(math.dist(_unit(old), _unit(new)) < math.radians(_AT_REST)
                       for old, new in zip(recent[0][:2], recent[-1][:2])):
                    self._drift = tuple(sum(r[2][i] for r in recent) / _REST for i in range(3))
        if self._drift is None:
            return 0.0, 0.0, 0.0
        latest = list(recent)[-5:]  # against the noise
        return tuple(sum(r[2][i] for r in latest) / len(latest) - self._drift[i]
                     for i in range(3))

    def _dish_has_moved(self):
        """Whether the dish stands elsewhere than when the reference was taken."""
        if self._get("imu.place") == "base":
            return False
        before, now = self._reference["angles"], self._controller.snapshot_angles()
        return None in (*before.values(), *now.values()) \
            or any(abs(now[axis] - before[axis]) > 0.5 for axis in now)

    def _compare(self, rate, step, turn, moving):
        """`moving`: the dish moves or has just done so, which only a sensor on the base sees."""
        seen = self._reference
        if seen is None:
            seen = self._reference = {"count": 0, "signs": 0, "headed": 0, "turned": (0.0,) * 3,
                                      "moving": False,
                                      "angles": self._controller.snapshot_angles()}
        seen["moving"] = seen["moving"] or moving
        seen["count"] += 1
        if seen["count"] < 10:
            return
        if self._kept and seen["count"] % 10 == 0:
            self._check_kept()
        if seen["count"] == 10:
            seen["up"] = _unit(self._up)
            seen["north"], seen["west"] = _level(self._field, seen["up"])
            if self._differs_from_run(self._valid_run()):
                self._unit_moved()
            return
        if 0 < step < 1:
            rate = _apply(turn, rate)
            if math.hypot(*rate) > 1:  # less is noise
                seen["turned"] = tuple(t + r * step for t, r in zip(seen["turned"], rate))
        tilted = math.degrees(math.acos(max(-1.0, min(1.0, _dot(_unit(self._up), seen["up"])))))
        headed = abs(math.degrees(math.atan2(_dot(self._field, seen["west"]),
                                             _dot(self._field, seen["north"]))))
        sign = tilted > _TILTED or math.hypot(*seen["turned"]) > _TURNED
        seen["signs"] = seen["signs"] + 1 if sign else 0
        # A slow turn shows in the compass only. Something magnetic nearby looks the same.
        seen["headed"] = seen["headed"] + 1 if headed > _HEADED and not seen["moving"] else 0
        if seen["signs"] >= 8 or seen["headed"] >= 30:  # not just a knock
            self._unit_moved()

    def _check_kept(self):
        """Take over the run from before the restart if tilt and compass agree with it. Only
        a calibrated compass is good enough to tell."""
        if None in self._controller.snapshot_angles().values():
            return  # asked again
        run, self._kept = self._kept, None
        if self._run or run.mounting != self._mounting() or not self.calibration():
            return
        if self._differs_from_run(run):
            self._save()
            self._controller.events.add("info", "the unit stands differently than before the "
                                        "restart: it needs an orientation run")
            return
        # A small turn meanwhile would not show.
        self._run = run._replace(fit=run.fit._replace(
            accuracy=max(run.fit.accuracy, self.live_accuracy())))
        self._was_kept = True
        self._controller.events.add("info", "orientation taken over from before the restart")

    def _differs_from_run(self, run):
        """Whether tilt or compass disagree with the run."""
        angles = self._controller.snapshot_angles()
        if not run:
            return False
        if run.mounting[0] == "base":
            tilt = math.degrees(math.acos(max(-1.0, min(1.0, _dot(_unit(self._up),
                                                                  run.fit.lean)))))
            ratio = complex(*self._field[:2]) / run.fit.north
            return tilt > _TILTED or \
                abs(math.degrees(math.atan2(ratio.imag, ratio.real))) > _NEAR_RUN
        if None in angles.values():
            return False
        # At another elevation the disturbance of the compass is another one, and a sensor
        # that is mounted askew feels the tilt a little differently.
        near = abs(angles["el"] - run.el) <= 3
        up, field = _unit(self._up), self._field
        if run.mounting[0] == "reflector":
            field = _apply(_about_y(-_sine(up[0])), field)
        a = math.radians(angles["az"])
        cosine, sine, constant = run.fit.lean
        if abs(_sine(up[1]) - _sine(cosine * math.cos(a) + sine * math.sin(a) + constant)) \
                > (_TILTED if near else 2 * _TILTED):
            return True
        calibrated = self.calibration()
        if not near and not calibrated:
            return False
        turn = complex(math.cos(a), math.sin(a))
        expected = run.fit.north * turn
        found = complex(field[0], field[1]) - run.fit.turning \
            - run.fit.oval * turn.conjugate()
        ratio = found / expected
        return abs(math.degrees(math.atan2(ratio.imag, ratio.real))) \
            > (_HEADED if calibrated and calibrated.after < _HEADED / 3 else _NEAR_RUN)

    def _unit_moved(self):
        self._reference = None
        self.moves += 1
        self.moved = self._clock()
        self._moved_alignment = self._by_hand()
        self._fixes.clear()
        self._place_is_old = self._place is not None
        if self._run:
            self._run = self._offer = None
            self._was_kept = False
            self._save()
            self._controller.events.add("warning", "the unit was moved: its orientation is no "
                                        "longer known")
