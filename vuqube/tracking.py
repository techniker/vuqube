"""Where a satellite is, when it passes, and following it with the dish.

Angles of the site are true ones: compass azimuth from north, clockwise, and elevation.
Those of the dish follow from the alignment, see satscan.py. Refraction, the height of
the site and the difference between UT1 and UTC are left out: together below 0.1 deg.

What counts as a pass is the time above the horizon; `reachable` are the parts of it
within the limits of the dish.
"""
import asyncio
import contextlib
import logging
import math
import os
import threading
import time
from typing import NamedTuple

from .catalog import Catalog, CatalogError, epoch_seconds, summary
from .errors import Busy, ControllerError, LeaseEnded, Stopped
from .feeds import Signal
from .orientation import MOVED, Orientation, Pose
from .protocol import ProtocolError
from .transport import LinkDown, TransportError

log = logging.getLogger(__name__)

DAY = 86400
OLD, TOO_OLD = 7 * DAY, 30 * DAY  # age of the elements
MAX_WAIT = DAY
HORIZON = DAY            # how far ahead a pass is looked for
GAP = 600                # s out of reach after which a pass counts as over
LEAD = 30                # s before the reachable part begins that the dish moves there
PERIOD = 1.5             # s between two targets
DELAY = 0.3              # s until the dish has made a step of 1 deg
TICK = 0.5               # s
MAX_WORK = 4             # requests that may wait for a download or a calculation

_EARTH, _FLATTENING = 6378.137, 1 / 298.257223563  # WGS84, km
_UNIX_EPOCH = 2440587.5  # Julian date


class TrackingError(ControllerError):
    code = "not_trackable"


class Look(NamedTuple):
    az: float
    el: float
    range_km: float


class Frame(NamedTuple):
    """The site, the alignment and the limits. The offsets are None if not aligned."""
    lat: float
    lon: float
    heading_offset: float | None
    el_offset: float | None
    limits: tuple  # az_min, az_max, el_min, el_max
    tilt: float = 0.0
    tilt_az: float = 0.0
    el_reference: str | None = None
    el_slope: float = 0.0

    @classmethod
    def of(cls, config, site, pose):
        """The Frame for a Site and a Pose, which may be None; None without a site."""
        if site is None:
            return None
        limits = tuple(config.get(f"limits.{key}")
                       for key in ("az_min", "az_max", "el_min", "el_max"))
        pose = pose or Pose(None, None)
        return cls(site.lat, site.lon, *pose[:2], limits, *pose[2:])

    def dish(self, look):
        """(az, el) of the dish, or None if it is not aligned."""
        if self.heading_offset is None:
            return None
        return Pose(self.heading_offset, self.el_offset, self.tilt, self.tilt_az,
                    self.el_reference, self.el_slope).to_dish(look.az, look.el)

    def reaches(self, look):
        if self.heading_offset is None:
            return False
        az, el = self.dish(look)
        return self.limits[0] <= az <= self.limits[1] and self.limits[2] <= el <= self.limits[3]


def sidereal_angle(t):
    """Greenwich mean sidereal time (IAU 1982) in radians, at Unix time `t`."""
    centuries = (t / DAY + _UNIX_EPOCH - 2451545.0) / 36525
    seconds = (67310.54841 + (876600 * 3600 + 8640184.812866) * centuries
               + 0.093104 * centuries ** 2 - 6.2e-6 * centuries ** 3)
    return math.radians(seconds % DAY / 240)


class Orbit:
    """One satellite, from a record of the catalogue."""

    def __init__(self, record):
        try:
            from sgp4 import omm
            from sgp4.api import Satrec
        except ImportError:
            raise TrackingError("the package python3-sgp4 is not installed") from None
        epoch = record["EPOCH"]
        self._satellite = Satrec()
        # The number is of no use to SGP4, which would refuse large ones.
        omm.initialize(self._satellite, {name: record[name] for name in record} | {
            "NORAD_CAT_ID": "0", "OBJECT_ID": "", "CLASSIFICATION_TYPE": "U",
            "EPHEMERIS_TYPE": "0", "ELEMENT_SET_NO": "0", "REV_AT_EPOCH": "0",
            "EPOCH": epoch if "." in epoch else epoch + ".0"})
        self.info = summary(record)
        self.epoch = epoch_seconds(epoch)
        self.period = DAY / float(record["MEAN_MOTION"])

    def look(self, t, frame):
        days = math.floor(t / DAY)
        error, position, _ = self._satellite.sgp4(_UNIX_EPOCH + days, t / DAY - days)
        if error:
            raise TrackingError("the orbital data cannot be used for this time: the satellite "
                                "may have come down")
        # From the frame of SGP4 (TEME) to the one that turns with the earth, then east,
        # north and up at the site.
        angle = sidereal_angle(t)
        c, s = math.cos(angle), math.sin(angle)
        lat, lon = math.radians(frame.lat), math.radians(frame.lon)
        sin_lat, cos_lat, sin_lon, cos_lon = (math.sin(lat), math.cos(lat), math.sin(lon),
                                              math.cos(lon))
        squared = _FLATTENING * (2 - _FLATTENING)
        n = _EARTH / math.sqrt(1 - squared * sin_lat ** 2)
        x = c * position[0] + s * position[1] - n * cos_lat * cos_lon
        y = c * position[1] - s * position[0] - n * cos_lat * sin_lon
        z = position[2] - n * (1 - squared) * sin_lat
        flat = cos_lon * x + sin_lon * y
        east = cos_lon * y - sin_lon * x
        north = cos_lat * z - sin_lat * flat
        up = cos_lat * flat + sin_lat * z
        distance = math.sqrt(x * x + y * y + z * z)
        return Look(math.degrees(math.atan2(east, north)) % 360,
                    math.degrees(math.asin(max(-1.0, min(1.0, up / distance)))), distance)

    def age_problem(self, now):
        """(why it cannot be tracked, warning), both None with fresh elements."""
        age = abs(now - self.epoch)
        text = f"The orbital data is {age / DAY:.0f} days old"
        if age > TOO_OLD:
            return (f"{text}, too old to find the satellite: download it again, and check "
                    "the clock."), None
        return None, f"{text}, so the position may be off." if age > OLD else None


def _edge(is_in, inside, outside):
    """The last time that is still inside, to about 0.1 s."""
    while abs(outside - inside) > 0.1:
        middle = (inside + outside) / 2
        if is_in(middle):
            inside = middle
        else:
            outside = middle
    return inside


def passes(orbit, frame, start, end):
    """Yield {"start", "end", "samples": [(t, Look)], "reachable": [(t, t)]}.

    A pass under way begins at `start`, and one that goes on ends at `end`.
    """
    # Higher satellites move more slowly.
    scale = min(16, max(1, orbit.period / 5400))
    coarse, fine = 60 * scale, 5 * scale

    def is_up(t):
        return orbit.look(t, frame).el > 0

    def is_reachable(t):
        return frame.reaches(orbit.look(t, frame))

    t, before = start, None
    while t < end:
        if not is_up(t):
            before, t = t, t + coarse
            continue
        first = t if before is None else _edge(is_up, t, before)
        samples, t = [], first
        while True:
            look = orbit.look(t, frame)
            if look.el <= 0:
                last = _edge(is_up, samples[-1][0], t) if samples else t
                samples.append((last, orbit.look(last, frame)))
                break
            samples.append((t, look))
            if t >= end:
                last = end
                break
            t = min(end, t + fine)
        reachable, since, previous = [], None, None
        for moment, look in samples:
            if frame.reaches(look):
                if since is None:
                    since = moment if previous is None else \
                        _edge(is_reachable, moment, previous[0])
                elif abs(frame.dish(look)[0] - frame.dish(previous[1])[0]) > 180:
                    # Across the dead zone from one sample to the next.
                    reachable.append((since, previous[0]))
                    since = moment
            elif since is not None:
                reachable.append((since, _edge(is_reachable, previous[0], moment)))
                since = None
            previous = moment, look
        if since is not None:
            reachable.append((since, last))
        yield {"start": first, "end": last, "samples": samples, "reachable": reachable}
        before, t = last, max(t, last) + 1


def next_window(orbit, frame, start, end):
    """The next (from, to) within reach, None if there is none."""
    for found in passes(orbit, frame, start, end):
        for window in found["reachable"]:
            if window[1] > start:
                return window
    return None


def _place(look, frame):
    dish = frame.dish(look)
    return {"compass_az": round(look.az, 2), "el": round(look.el, 2),
            "range_km": round(look.range_km),
            "dish_az": dish and round(dish[0], 2), "dish_el": dish and round(dish[1], 2)}


def _pass_entry(found, frame, points=60):
    samples = found["samples"]
    step = max(1, math.ceil(len(samples) / points))
    path = samples[::step]
    if path[-1] is not samples[-1]:
        path.append(samples[-1])

    def point(t, look):
        place = _place(look, frame)
        return [round(t), *(place[k] for k in ("compass_az", "el", "dish_az", "dish_el"))]
    return {"start": round(found["start"]), "end": round(found["end"]),
            "max_el": round(max(look.el for _, look in samples), 1),
            "reachable": [[round(a, 1), round(b, 1)] for a, b in found["reachable"]],
            "path": [point(*sample) for sample in path]}


def clock_warning(root="/run/systemd/timesync"):
    """What is doubtful about the system clock, or None. A Pi has no clock of its own."""
    if os.path.exists(os.path.join(root, "synchronized")):
        return None
    if os.path.isdir(root):
        return "The clock is not synchronised, so the position may be wrong."
    return "It is not known whether the clock is synchronised."


def travel_time(az, el):
    """s for a move by these angles, see docs/dish/limits.md."""
    az, el = abs(az), abs(el)
    return max(az / 25, max(0, el - 5) / 7.5 + min(el, 5) / 3.5)


async def in_thread(function, *args):
    """Like asyncio.to_thread, but it neither takes a place in the pool that saves scans
    nor keeps the service from ending."""
    loop = asyncio.get_running_loop()
    future = loop.create_future()

    def finish(result, error):
        if future.cancelled():
            return
        if error:
            future.set_exception(error)
        else:
            future.set_result(result)

    def work():
        result = failure = None
        try:
            result = function(*args)
        except Exception as error:
            failure = error
        with contextlib.suppress(RuntimeError):  # the loop has ended meanwhile
            loop.call_soon_threadsafe(finish, result, failure)
    threading.Thread(target=work, daemon=True).start()
    return await future


class Tracker:
    """Follows one satellite at a time. Never starts by itself."""

    def __init__(self, controller, data_dir, catalog=None, now=time.time,
                 clock_warning=clock_warning, orientation=None):
        self._orientation = orientation or Orientation(controller)
        self._moves = 0          # of the unit, when the orientation was taken
        self.catalog = catalog or Catalog(data_dir)
        self._controller = controller
        self._now = now
        self._clock_warning = clock_warning
        self._sleep = controller._transport.sleep
        self._changed = Signal()
        self._version = 0
        self._closed = False
        self._waiting = 0        # requests for a download or a calculation
        self._turn = asyncio.Lock()
        self._starting = False
        self._stops = 0          # how often stop() was called
        self._task = None
        self._lease = None
        self._orbit = None
        self._reset()

    def _reset(self):
        self._state, self._message = "idle", ""
        self._window = None
        self._target = self._error = self._rf = None
        self._seen = {}          # axis: (reading, its time, what the controller calls it)

    # Requests

    async def work(self, function, *args):
        """Run what takes long in a thread, one at a time."""
        if self._waiting >= MAX_WORK:
            raise Busy("too many requests are waiting for satellite data, try again")
        self._waiting += 1
        try:
            async with self._turn:
                return await in_thread(function, *args)
        finally:
            self._waiting -= 1

    def _frame(self, pose=None):
        return Frame.of(self._controller._config, self._orientation.site(),
                        pose or self._orientation.pointing())

    async def passes(self, number, hours=24):
        record, message = await self.work(self.catalog.elements, number)
        frame, orientation = self._frame(), self._orientation
        problem = orientation.site_problem() or orientation.problem()
        if frame and problem and orientation.run_needed():
            # Good enough to choose a pass; tracking begins with an orientation run.
            frame, problem = self._frame(orientation.best()[0]), None
            message = " ".join(filter(None, [message, "The times within reach are rough until "
                                             "the orientation run that tracking begins with."]))
        return await self.work(self._passes, record, message, frame, hours, problem)

    def _passes(self, record, message, frame, hours, missing):
        orbit, now = Orbit(record), self._now()
        problem, warning = orbit.age_problem(now)
        notes = [message, warning, self._clock_warning()]
        result = {"problem": problem or (missing if frame is None else None),
                  "message": " ".join(filter(None, notes)) or None,
                  "satellite": orbit.info, "now": None, "passes": []}
        if result["problem"]:
            return result
        result["problem"] = missing
        look = orbit.look(now, frame)
        result["now"] = _place(look, frame) | {
            "within_reach": None if frame.heading_offset is None else frame.reaches(look)}
        result["passes"] = [_pass_entry(found, frame)
                            for found in passes(orbit, frame, now, now + hours * 3600)]
        return result

    async def start(self, number):
        """Begin to track. Raises if that is impossible or the dish is in use now."""
        if self._starting or self._lease:
            raise Busy("a satellite is being tracked already: stop that first")
        self._starting = True
        stops, epoch = self._stops, self._controller._gate.epoch
        try:
            record, _ = await self.work(self.catalog.elements, number)
            run_first = self._orientation.run_needed()
            frame = None if run_first else self._usable_frame()
            if run_first:
                self._need_site()
                self._orientation.check_ready()
            orbit = await self.work(Orbit, record)
            problem, _ = orbit.age_problem(self._now())
            if problem:
                raise TrackingError(problem)
            window = None if run_first else await self._first_window(orbit, frame)
            await self._end()
            self._orbit = None
            self._reset()
            self._publish()
            if stops != self._stops or epoch != self._controller._gate.epoch:
                raise Stopped("stopped before the tracking began")
            lease = self._orientation.begin() if run_first else \
                self._controller.acquire("tracking")
            self._orbit, self._lease, self._window = orbit, lease, window
            self._set("slewing", "an orientation run comes first" if run_first else
                      "moving to where the satellite comes within reach")
            self._task = asyncio.create_task(self._run(orbit, frame, epoch))
        finally:
            self._starting = False

    async def stop(self):
        """End tracking or waiting. A small move under way still ends."""
        self._stops += 1
        active = self._task is not None
        await self._end()
        if active:
            self._orbit = None
            self._reset()
            self._set("idle", "tracking was stopped")

    async def close(self):
        await self._end()
        self._closed = True
        self._changed.fire()

    async def _end(self):
        task = self._task
        if task:
            task.cancel()
            await asyncio.wait({task})
        self._release()  # a task that never began has not done it
        self._task = None

    def _release(self):
        lease, self._lease = self._lease, None
        if lease:
            lease.release()

    # State

    def state(self):
        now, place = None, None
        orbit, frame, window = self._orbit, self._frame(), self._window
        active = self._state in ("waiting", "slewing", "tracking", "out_of_reach")
        if active and orbit and frame:
            now = self._now()
            with contextlib.suppress(TrackingError):
                place = _place(orbit.look(now, frame), frame)
        text = self._message
        notes = []
        if active:
            notes = [orbit.age_problem(self._now())[1], self._clock_warning()]
        return {"state": self._state, "satellite": orbit and dict(orbit.info), "now": place,
                "target": self._target and dict(self._target),
                "error_deg": self._error if active else None,
                "next_start": round(window[0], 1) if active and window
                and window[0] > self._now() else None,
                "ends": round(window[1], 1) if active and window else None,
                "rf": self._rf if active else None,
                "message": " ".join(filter(None, [text + "." if text and any(notes) else text,
                                                  *notes]))}

    async def path(self, points=60):
        """[[ts, compass_az, el]] of the satellite over the part it is followed on."""
        orbit, window, frame = self._orbit, self._window, self._frame()
        if not orbit or not window or not frame:
            return []
        start, end = window

        def work():
            looks = ((t, orbit.look(t, frame)) for t in (
                start + (end - start) * i / (points - 1) for i in range(points)))
            return [[round(t, 1), round(look.az, 2), round(look.el, 2)] for t, look in looks]
        return await self.work(work)

    async def subscribe(self):
        """The current state, then the latest one after every change."""
        seen = None
        while not self._closed:
            if seen == self._version:
                await self._changed.wait()
                continue
            seen = self._version
            yield self.state()

    def _publish(self):
        self._version += 1
        self._changed.fire()

    def _set(self, state, message):
        changed = state != self._state
        self._state, self._message = state, message
        if changed and self._orbit:
            self._controller.events.add("warning" if state == "failed" else "info",
                                        f"tracking {self._orbit.info['name']}: "
                                        f"{state.replace('_', ' ')}"
                                        + (f", {message}" if message else ""))
        self._publish()

    # Following

    def _need_site(self):
        if problem := self._orientation.site_problem():
            raise TrackingError(problem)

    def _usable_frame(self):
        self._need_site()
        frame = self._frame()
        if frame.heading_offset is None:
            raise TrackingError(self._orientation.problem())
        self._moves = self._orientation.moves
        return frame

    def _check_unmoved(self):
        if self._orientation.moves != self._moves:
            raise TrackingError(MOVED)

    async def _first_window(self, orbit, frame):
        now = self._now()
        window = await self.work(next_window, orbit, frame, now, now + HORIZON)
        if window is None:
            raise TrackingError(f"{orbit.info['name']} does not come within reach of the "
                                "dish in the next 24 hours")
        return window

    async def _find_orientation(self, orbit, epoch):
        """The orientation run, then what start() does if none is needed."""
        # At the elevation of the satellite, as the disturbance of the compass depends on it.
        look = await self.work(orbit.look, self._now(), self._frame())
        await self._orientation.perform(self._lease, look.el,
                                        on_step=lambda text: self._set("slewing", text))
        self._release()
        frame = self._usable_frame()
        self._window = await self._first_window(orbit, frame)
        self._check_epoch(epoch)
        self._lease = self._controller.acquire("tracking")
        return frame

    async def _run(self, orbit, frame, epoch):
        state, message = "failed", ""
        try:
            message = await self._follow(orbit, frame, epoch)
            state = "ended"
        except LeaseEnded as error:
            state = "ended" if error.reason == "stop" else "failed"
            message = str(error)
        except (ControllerError, TransportError, ProtocolError) as error:
            message = str(error) or type(error).__name__
            try:
                if self._lease:
                    self._lease.check()
            except LeaseEnded as ended:  # knows the reason better, unless it was given back
                state = "ended" if ended.reason == "stop" else "failed"
                if ended.reason != "released":
                    message = str(ended)
        except Exception as error:
            log.exception("tracking failed")
            message = f"internal error: {type(error).__name__}"
        finally:
            self._release()
        self._target = None
        self._task = None
        self._set(state, message)

    async def _follow(self, orbit, frame, epoch):
        """Wait for the satellite and follow it through one pass. Returns why it ended."""
        if frame is None:
            frame = await self._find_orientation(orbit, epoch)
        deadline, tracked = self._now() + MAX_WAIT, False
        if self._window[0] - LEAD > self._now():
            await self._move_ahead(orbit, frame)
        while True:
            if not tracked and not self._lease:
                await self._wait(frame, deadline, epoch)
            self._check_unmoved()
            if self._usable_frame() == frame:
                if not self._lease:
                    self._check_epoch(epoch)  # a stop can come during a calculation too
                    self._lease = self._controller.acquire("tracking")
                await self._track(orbit, frame, tracked)
                tracked = tracked or self._target is not None
            if not tracked:
                self._release()  # nobody needs it while it waits
            frame, now = self._usable_frame(), self._now()
            self._window = await in_thread(next_window, orbit, frame, now,
                                           now + (GAP if tracked else HORIZON))
            if self._window is None:
                if tracked:
                    return "the pass is over, the dish stays where it is"
                raise TrackingError("the satellite does not come within reach of the dish "
                                    "in the next 24 hours")

    async def _move_ahead(self, orbit, frame):
        """Go to where the satellite comes within reach, then leave the dish free."""
        az, el = frame.dish(orbit.look(self._window[0], frame))
        self._target = await self._lease.goto(az=self._whole(az, "az", frame),
                                              el=self._whole(el, "el", frame))
        self._publish()
        await self._lease.wait_idle()
        self._lease.check()
        self._target = None
        self._release()

    async def _wait(self, frame, deadline, epoch):
        """Until shortly before the reachable part begins, or the configuration changes."""
        while (left := self._window[0] - LEAD - self._now()) > 0:
            if self._now() > deadline:
                raise TrackingError("waited for 24 hours, that is the limit")
            self._set("waiting", "waiting for the satellite to come within reach")
            await self._sleep(min(left, 5))
            self._check_epoch(epoch)
            self._check_unmoved()
            if self._frame() != frame:
                return

    def _check_epoch(self, epoch):
        if self._controller._gate.epoch != epoch:
            raise TrackingError("a stop, a fault or a lost connection ended the wait")

    async def _track(self, orbit, frame, tracked):
        """Keep the dish on the satellite until the end of the window."""
        start, end = self._window
        az_min, az_max, el_min, el_max = frame.limits
        if not tracked:  # else the dish is still there, whatever the site or alignment is now
            self._target = None
        arrival, sent, published, failures = 0.0, -math.inf, -math.inf, 0
        aimed = start  # the time the last target was for; an earlier one would lead back
        while (now := self._now()) < end:
            self._lease.check()
            self._check_unmoved()
            if self._frame() != frame:
                return

            def aim(delay):
                at = min(max(now + delay, aimed), end)
                az, el = frame.dish(orbit.look(at, frame))
                return at, min(max(az, az_min), az_max), min(max(el, el_min), el_max)

            # A target is kept for a while, so it is best met in the middle of that.
            delay = DELAY + PERIOD / 2
            at, az, el = aim(delay)
            from_az, from_el = self._whereabouts()
            travel = travel_time(az - from_az, el - from_el)
            if travel > 1:
                delay += travel
                at, az, el = aim(delay)
            move = {name: self._whole(value, name, frame) for name, value in
                    (("az", az), ("el", el))
                    if not self._target or abs(value - self._target[name]) > 0.6}
            if move and now - sent >= PERIOD and arrival - now < 1:
                try:
                    sent = now
                    reply = await self._lease.goto(**move)
                    self._target = (self._target or {}) | reply
                    aimed = at
                    arrival = self._now() + DELAY + travel
                    failures = 0
                except LinkDown:
                    raise
                except (TransportError, ProtocolError):
                    self._lease.check()
                    failures += 1
                    if failures >= 3:
                        raise
                    self._target = None  # unknown, so it is sent again
            else:
                await self._read(now, arrival)
            self._note_readings(orbit, frame)
            now = self._now()
            if now < start:
                state = "out_of_reach" if tracked else "slewing"
                text = "moving to where the satellite comes within reach"
            elif self._state != "tracking" and now < arrival:
                state, text = "slewing", "moving to the satellite"
            else:
                state, text = "tracking", ""
            if state != self._state or now - published >= 1:
                published = now
                self._set(state, text)
            await self._sleep(TICK)

    @staticmethod
    def _whole(value, name, frame):
        low, high = frame.limits[:2] if name == "az" else frame.limits[2:]
        return min(max(round(value), math.ceil(low)), math.floor(high))

    def _whereabouts(self):
        """Where the dish is or is about to be."""
        if self._target:
            return self._target["az"], self._target["el"]
        values = self._controller.snapshot()
        return [180 if values[name]["value"] is None else values[name]["value"]
                for name in ("az", "el")]

    async def _read(self, now, arrival):
        """Read signal and position, but never while elevation moves: that would disturb
        the dish. The controller itself follows moves and reads where they end."""
        moving = self._controller.snapshot()["moving"]
        if moving["el"] or now < arrival:
            return
        try:
            self._rf = await self._lease.read_rf()
            if not moving["az"]:
                await self._lease.read_az()
                if now - self._seen.get("el", (0, -math.inf))[1] > 5:
                    await self._lease.read_el()
        except LinkDown:
            raise
        except (TransportError, ProtocolError):
            self._lease.check()

    def _note_readings(self, orbit, frame):
        """Compare the last readings of both axes with where the satellite was then."""
        values, now, errors = self._controller.snapshot(), self._now(), {}
        for name in ("az", "el"):
            entry = values[name]
            seen = self._seen.get(name)
            if entry["value"] is not None and (seen is None or seen[2] != entry["ts"]):
                # One from before the start has an unknown age.
                self._seen[name] = seen = (entry["value"], now if seen else -math.inf,
                                           entry["ts"])
            if entry["available"] and seen and now - seen[1] < 10:
                az, el = frame.dish(orbit.look(seen[1], frame))
                errors[name] = (seen[0] - az + 180) % 360 - 180 if name == "az" \
                    else seen[0] - el
                flat = math.cos(math.radians(el))
        self._error = round(math.hypot(errors["az"] * flat, errors["el"]), 2) \
            if len(errors) == 2 else None
